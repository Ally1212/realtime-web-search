import hashlib
import json
import os
from contextlib import closing, contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Barrier, Thread
import unittest
from unittest.mock import ANY, Mock, patch
from urllib.parse import parse_qs, urlsplit

import requests

from scripts.keyword_monitor_acceptance import verify_document, verify_round_deliveries, verify_rounds
from realtime import serp_worker
from realtime.config import Config
from realtime.middle_ingest import canonical_hash
from realtime.middle_keyword import CURSOR_PREFIX, KeywordTask, KeywordTaskDeferred, KeywordTaskError, build_message, read_news, timestamp
from realtime.middle_keyword_publication import PublicationReader, outside_publication_period, publication_metadata
from realtime.middle_keyword_runtime import Client, Journal, Runner, Settings, main, settings
from realtime.discovery import GoogleBlocked, SearchDiscovery
from realtime.middle_keyword_sources import SourceScanner, matches
from realtime.product import now
from realtime.proxy_pool import ProxyPool, ProxyRecord

FIRST_SINCE = '2026-11-30T05:35:20.709041Z'
FIRST_UNTIL = '2026-11-30T05:37:50.708314394Z'
SECOND_UNTIL = '2026-11-30T05:39:00Z'
DATASET = 'validation_raw'
KEY = 'local-fixture-only'
AGENT = 'fixture-agent'


def web_discovery(count, *, deadline=None):
    discovery = SearchDiscovery(providers=('openserp',))
    discovery.live_collection_stop_at = deadline
    discovery.refresh_web_pages = range(1, 12)
    discovery._attempt = Mock()
    discovery._select_proxy = Mock(side_effect=GoogleBlocked('google_proxy_unavailable'))
    discovery.transport = Mock()
    discovery.transport.last_serp_response = {
        'upstream_metadata': {'organic_link_counts': {'observed': count, 'saved': count}},
    }
    return discovery


def task(task_id, since=FIRST_SINCE, until=FIRST_UNTIL, **payload):
    return dict(id=task_id, task_type='keyword_search', source_platform='google_news',
                dataset_id=DATASET, schedule_id='fixture-schedule', leased_by=AGENT,
                payload={'resource_kind': 'keyword', 'keyword': 'fixtures', 'since': since,
                         'until': until, 'max_items': 5, 'sync_mode': 'incremental', **payload})


def news(title, seconds, *, minute=37, path=None):
    return f'''<item><title>{title}</title><link>https://example.org/{path or title}</link>
        <pubDate>Mon, 30 Nov 2026 05:{minute:02d}:{seconds:02d} GMT</pubDate>
        <description>Observed snippet</description><source>Fixture publisher</source></item>'''


def rss(*items):
    return ('<rss version="2.0"><channel>' + ''.join(items) + '</channel></rss>').encode()


class Fixture:
    def __init__(self, tasks=(), *, dataset_id=DATASET):
        self.tasks = list(tasks)
        self.dataset_id = dataset_id
        self.lease = set()
        self.completed = {}
        self.failures = {}
        self.documents = {}
        self.events = {}
        self.versions = {}
        self.ingest_messages = {}
        self.submissions = []
        self.calls = []
        self.feed = rss()
        self.keep_pending = False
        self.hide_receipts = False
        self.pause = False
        self.platform = 'google_news'
        self.scope = dict(allowed_platforms=['google_news'], allowed_dataset_ids=[dataset_id],
                          allowed_task_types=['keyword_search'], purpose='validation')

    def route(self, path, body, auth):
        self.calls.append(path)
        if path.startswith('/rss'):
            return 200, self.feed
        if path in ('/v1/documents/batch-get', '/v1/versions/batch-get'):
            if auth != 'Bearer fixture-consumer':
                return 403, {}
            if path == '/v1/documents/batch-get':
                return 200, {'documents': [dict(document_id=identity, document=dict(
                    next(doc for doc in self.documents.values() if doc['id'] == identity),
                    dataset_id=self.dataset_id, source_platform=self.platform)) for identity in body['document_ids']]}
            versions = []
            for pair in body['items']:
                message = self.ingest_messages[pair['version_id']]
                versions.append(dict(pair, version=dict(pair, content_hash=canonical_hash(message['content']),
                    text_hash=hashlib.sha256(message['content'].get('body_text', '').encode()).hexdigest(),
                    raw_payload_hash=message['source']['payload_hash']),
                    body=message['content'].get('body_text', ''),
                    platform_payload=message['content'].get('platform_payload')))
            return 200, {'versions': versions}
        if path.startswith('/v1/documents/') and body is None:
            if auth != 'Bearer fixture-consumer':
                return 403, {}
            request = urlsplit(path)
            document_id, _, action = request.path.removeprefix('/v1/documents/').partition('/')
            document = next(doc for doc in self.documents.values() if doc['id'] == document_id)
            if not action:
                return 200, {'document': dict(document, source_platform=self.platform)}
            requested_version = parse_qs(request.query).get('version_id', [document['version_id']])[0]
            document = self.versions.get(requested_version, document)
            text = document.get('body_text', '')
            version = dict(document_id=document_id, version_id=document['version_id'],
                           content_hash='sha256:' + hashlib.sha256(json.dumps(document, sort_keys=True).encode()).hexdigest(),
                           text_hash='sha256:' + hashlib.sha256(text.encode()).hexdigest())
            if action == 'versions':
                return 200, {'versions': [version]}
            if action == 'content' and parse_qs(request.query).get('version_id') == [version['version_id']]:
                return 200, {'content': dict(version, body=text)}
            return 404, {}
        if auth != 'Bearer ' + KEY:
            return 401, {}
        if path == '/v1/collectors/me':
            return 200, self.scope
        if path == '/v1/ingest/backlog':
            return 200, dict(agent_id=AGENT, **{'class': 'normal'}, backlog={},
                             admission=dict(available=True, accepting=True), poll_after_seconds=5)
        if path == '/v1/documents/validate':
            return 200, dict(dry_run=True, valid=True, results=[dict(index=index, valid=True)
                                                             for index, message in enumerate(body)])
        if path == '/v1/collectors/register':
            assert body['supported_platforms'] == [self.platform]
            assert body['supported_task_types'] == ['keyword_search']
            return 200, {'agent': {'id': AGENT}}
        if path == '/v1/collectors/heartbeat':
            assert body['agent_id'] == AGENT
            return 200, {'agent': {'id': AGENT}}
        if path == '/v1/collection/tasks/claim':
            assert body['supported_dataset_ids'] == [self.dataset_id] and body['limit'] == 1
            assert body['supported_task_types'] == ['keyword_search']
            if not self.tasks:
                return 200, {'tasks': []}
            claimed = self.tasks.pop(0)
            self.lease.add(claimed['id'])
            return 200, {'tasks': [claimed]}
        if path == '/v1/ingest/receipts':
            receipts = []
            for query in body:
                document = self.events.get(query['source_record_key'])
                if not document or self.hide_receipts:
                    receipts.append(dict(query, status='unknown'))
                elif self.keep_pending or not document['delivered']:
                    document['delivered'] = True
                    receipts.append(dict(query, status='queued'))
                else:
                    receipts.append(dict(query, status=document['receipt_status'], document_id=document['id'],
                                         version_id=document['version_id']))
            return 200, {'receipts': receipts}
        if path == '/v1/documents/bulk':
            for message in body:
                source = message['source']
                assert source['collection_task_id'] in self.lease
                assert message['dataset_id'] == self.dataset_id and source['source_platform'] == self.platform
                record_key = source['source_record_key']
                if record_key not in self.events:
                    identity = (message['dataset_id'], source['source_platform'], message['content']['external_content_id'])
                    previous = self.documents.get(identity)
                    unchanged = previous is not None and all(previous.get(key) == value
                                                              for key, value in message['content'].items())
                    number = len(self.documents) + 1
                    document_id = previous['id'] if previous else f'doc-{number}'
                    version_id = previous['version_id'] if unchanged else f'version-{len(self.versions) + 1}'
                    document = dict(message['content'], id=document_id, version_id=version_id)
                    self.documents[identity] = document
                    self.versions[version_id] = document
                    self.ingest_messages[version_id] = json.loads(json.dumps(message))
                    self.events[record_key] = dict(document, delivered=False,
                                                   receipt_status='duplicate' if unchanged else 'accepted')
                self.submissions.append(message)
            return 200, [dict(receipt_status='queued', document_id='', version_id='',
                              outbox_event_created=True) for message in body]
        _, _, _, _, task_id, action = path.split('/')
        assert body['agent_id'] == AGENT
        if task_id not in self.lease:
            return 409, {'code': 'task_lease_lost'}
        if action == 'heartbeat':
            return 200, {'task_id': task_id, 'control_signal': 'pause' if self.pause else 'none'}
        self.lease.remove(task_id)
        if action == 'complete':
            assert all(self.events[row['source']['source_record_key']]['delivered']
                       for row in self.submissions if row['source']['collection_task_id'] == task_id)
            self.completed[task_id] = body
            return 200, {'task': {'id': task_id, 'status': 'succeeded'}}
        assert action == 'fail' and 'checkpoint' not in body and 'cursor' not in body
        self.failures[task_id] = body
        return 200, {'task': {'id': task_id, 'status': 'pending' if body['retry'] else 'failed'}}


@contextmanager
def fixture_server(fixture):
    class Handler(BaseHTTPRequestHandler):
        def handle_request(self, body):
            status, data = fixture.route(self.path, body, self.headers.get('Authorization'))
            content = data if isinstance(data, bytes) else json.dumps(data).encode()
            self.send_response(status)
            self.send_header('Content-Length', str(len(content)))
            self.end_headers()
            self.wfile.write(content)

        def do_GET(self):
            self.handle_request(None)

        def do_POST(self):
            self.handle_request(json.loads(self.rfile.read(int(self.headers['Content-Length']))))

        def log_message(self, message, *args):
            pass

    with ThreadingHTTPServer(('127.0.0.1', 0), Handler) as server:
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        base = f'http://127.0.0.1:{server.server_port}'
        try:
            yield base
        finally:
            server.shutdown()
            worker.join()


@contextmanager
def runtime(fixture, *, timeout=5):
    with fixture_server(fixture) as base, TemporaryDirectory() as directory:
        with requests.Session() as whale, requests.Session() as google:
            client = Client(Settings(DATASET, KEY, whale_source_platform=fixture.platform), session=whale)
            client.base_url = base
            if fixture.platform == 'google_search':
                from realtime.google_whale_readback import WhaleReadbackClient
                session = Mock()
                session.request.side_effect = lambda method, url, **kwargs: requests.request(
                    method, base + urlsplit(url).path, **kwargs)
                client.readback = WhaleReadbackClient('https://fixture.test', 'fixture-consumer', session=session)
            client.register()
            path = Path(directory) / 'journal'

            def fetch(term, locale):
                with patch('realtime.middle_keyword.SearchDiscovery._news_url', return_value=base + '/rss'):
                    return read_news(google, term, locale)

            db = sqlite3.connect(path)
            runner = Runner(client, Journal(db), fetch, persistence_timeout=timeout, wait=lambda seconds: None)
            try:
                yield runner, path, base
            finally:
                runner.journal.db.close()


class KeywordTests(unittest.TestCase):
    def test_news_single_attempt_task_survives_source_cooldown_and_journal_restart(self):
        incoming = task('news-source-recovery')
        incoming['max_attempts'] = 1
        platform = Fixture([incoming])
        feed = dict(news_results=[], feed_parse_issues=[], feed_item_count=0)
        limited = KeywordTaskError('google_news_rate_limited', retry=True, http_status=429, retry_after='120')
        with runtime(platform) as (runner, path, _):
            runner.fetch = SourceScanner('google_news', Mock(), defer_waits=True)
            with patch('realtime.middle_keyword_sources.read_news', side_effect=[limited, feed]) as fetch:
                with patch('realtime.middle_keyword_sources.time.time', return_value=1000), \
                        self.assertRaises(KeywordTaskDeferred) as deferred:
                    runner.tick()
                self.assertEqual(platform.failures, {})
                self.assertIsNotNone(runner.journal.active())
                runner.journal.db.close()
                runner.journal = Journal(sqlite3.connect(path))
                with patch('realtime.middle_keyword_sources.time.time', return_value=deferred.exception.retry_at + 1):
                    runner.tick()
                self.assertEqual(fetch.call_count, 2)
            self.assertIn('news-source-recovery', platform.completed)
            self.assertEqual(platform.failures, {})
            self.assertIsNone(runner.journal.active())

    def test_cooperative_captcha_persists_cooldown_without_blocking_existing_worker(self):
        from realtime.middle_keyword import KeywordTaskDeferred
        discovery = web_discovery(0)
        discovery._attempt.side_effect = GoogleBlocked('google_captcha', captcha=True)
        state, wait = {}, Mock()
        scanner = SourceScanner('google_search', Mock(), wait=wait, defer_waits=True)
        with patch('realtime.middle_keyword_sources.time.time', return_value=1000), \
                self.assertRaises(KeywordTaskDeferred) as deferred:
            scanner.web_page(discovery, 'fixtures', 2, state, 'fixtures:2', Mock(), Mock())
        self.assertEqual(deferred.exception.retry_at, 1060)
        self.assertEqual(state['web_failures']['fixtures:2']['retry_at'], 1060)
        wait.assert_not_called()
        self.assertEqual(discovery._attempt.call_count, 1)

    def test_cooperative_403_retries_remain_bounded_across_worker_steps(self):
        from realtime.middle_keyword import KeywordTaskDeferred
        discovery = web_discovery(0)
        discovery._attempt.side_effect = GoogleBlocked('google_http_403', 403)
        scanner = SourceScanner('google_search', Mock(), defer_waits=True)
        state = {}
        for current in (1000, 1060):
            with patch('realtime.middle_keyword_sources.time.time', return_value=current), \
                    self.assertRaises(KeywordTaskDeferred):
                scanner.web_page(discovery, 'fixtures', 2, state, 'fixtures:2', Mock(), Mock())
        with patch('realtime.middle_keyword_sources.time.time', return_value=1180), \
                self.assertRaises(KeywordTaskError) as rejected:
            scanner.web_page(discovery, 'fixtures', 2, state, 'fixtures:2', Mock(), Mock())
        self.assertTrue(rejected.exception.retry)
        self.assertEqual(discovery._attempt.call_count, 3)

    def test_once_runtime_polls_only_one_task_without_starting_a_loop(self):
        for handled in (False, True):
            with self.subTest(handled=handled), TemporaryDirectory() as directory:
                path = Path(directory) / 'journal.sqlite3'
                with patch('sys.argv', ['keyword', '--once', '--state', str(path)]), \
                        patch.dict(os.environ, {'MARSYOO_KEYWORD_MODE': 'validation'}), \
                        patch('realtime.middle_keyword_runtime.os.umask'), \
                        patch('realtime.middle_keyword_runtime.settings', return_value=Settings(DATASET, KEY)), \
                        patch('realtime.middle_keyword_runtime.Client') as client, \
                        patch('realtime.middle_keyword_runtime.Runner') as runner, \
                        patch('realtime.middle_keyword_runtime.sleep') as wait:
                    client.return_value.preflight.return_value = {'ready': True}
                    runner.return_value.tick.return_value = handled
                    main()
                    runner.return_value.tick.assert_called_once()
                    client.return_value.register.assert_called_once()
                    wait.assert_not_called()
                self.assertEqual(json.loads(path.with_suffix('.status.json').read_text())['reason'], 'once_finished')

    def test_once_runtime_does_not_retry_a_scope_failure(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / 'journal.sqlite3'
            with patch('sys.argv', ['keyword', '--once', '--state', str(path)]), \
                    patch.dict(os.environ, {'MARSYOO_KEYWORD_MODE': 'validation'}), \
                    patch('realtime.middle_keyword_runtime.os.umask'), \
                    patch('realtime.middle_keyword_runtime.settings', return_value=Settings(DATASET, KEY)), \
                    patch('realtime.middle_keyword_runtime.Client') as client, \
                    patch('realtime.middle_keyword_runtime.sleep') as wait:
                client.return_value.preflight.return_value = {'ready': False}
                with self.assertRaisesRegex(ValueError, 'keyword_scope_not_ready'):
                    main()
                client.return_value.register.assert_not_called()
                wait.assert_not_called()

    def test_keyword_payload_and_nanosecond_window(self):
        spec = KeywordTask.parse(task('terms', keywords=['other', 'fixtures']))
        self.assertEqual(spec.terms, ('fixtures', 'other'))
        self.assertLess(timestamp(FIRST_UNTIL), timestamp('2026-11-30T13:37:50.708314395+08:00'))

    def test_record_key_is_dataset_and_round_scoped_with_stable_same_round_identity(self):
        parsed = KeywordTask.parse(task('record-key'))
        item = dict(identity='stable-id', link='https://example.org/news',
                    canonical_url='https://example.org/news', date=FIRST_SINCE, matched_term='fixtures')
        sources = [build_message(item, parsed, dataset, AGENT)['source']
                   for dataset in (DATASET, 'social_media_raw', 'another_dataset')]
        keys = [source['source_record_key'] for source in sources]
        self.assertTrue(keys[0].startswith('news-keyword:observation-2:'))
        self.assertEqual(len(set(keys)), len(keys))
        self.assertNotEqual(keys[1], build_message(item, KeywordTask.parse(task('another-task')),
                                                'social_media_raw', 'another-agent')['source']['source_record_key'])
        self.assertEqual(keys[1], build_message(item, parsed, 'social_media_raw', 'another-agent')['source']['source_record_key'])
        invalid = task('query-only')
        del invalid['payload']['keyword']
        invalid['payload']['query'] = 'fixtures'
        with self.assertRaisesRegex(KeywordTaskError, 'invalid_keywords'):
            KeywordTask.parse(invalid)

    def test_new_round_updates_same_document_and_restart_preserves_original_batch(self):
        platform = Fixture([task('title-first')])
        platform.feed = rss(news('Original title', 40, path='same-content'))
        with runtime(platform) as (runner, path, base):
            runner.tick()
            first = platform.submissions[0]
            first_receipt = runner.journal.get('title-first')['receipts'][0]
            platform.tasks.append(task('title-update'))
            platform.feed = rss(news('Updated title', 40, path='same-content'))
            runner.tick()
            second = platform.submissions[1]
            second_receipt = runner.journal.get('title-update')['receipts'][0]
            self.assertNotEqual(first['source']['source_record_key'], second['source']['source_record_key'])
            self.assertEqual(first['content']['external_content_id'], second['content']['external_content_id'])
            self.assertEqual(first_receipt['document_id'], second_receipt['document_id'])
            self.assertNotEqual(first_receipt['version_id'], second_receipt['version_id'])
            self.assertEqual(len(platform.documents), 1)
            self.assertEqual(next(iter(platform.documents.values()))['title'], 'Updated title')
            platform.tasks.append(task('durable-batch'))
            state = runner.start(platform.tasks.pop())
            runner.plan(state, lambda: None)
            original_batch = json.loads(json.dumps(state['rows']))
            original_batch[0]['payload']['source']['source_record_key'] = 'legacy-key-preserved'
            state['rows'] = original_batch
            runner.journal.save(state)
            runner.journal.db.close()
            runner.journal = Journal(sqlite3.connect(path))
            restored = runner.start(task('durable-batch'))
            self.assertEqual(restored['rows'], original_batch)
            self.assertEqual(restored['rows'][0]['payload']['source']['received_at'],
                             original_batch[0]['payload']['source']['received_at'])

    def test_two_rounds_through_http_and_consumer_readback(self):
        platform = Fixture([task('round-one')])
        platform.feed = rss(news('before', 20, minute=35), news('included-edge', 50), news('late', 51))
        with runtime(platform) as (runner, path, base):
            self.assertTrue(runner.tick())
            first = platform.completed['round-one']
            self.assertEqual(first['checkpoint']['high_watermark'], FIRST_UNTIL)
            self.assertEqual((first['collected_count'], first['ingested_count'], first['duplicate_count']), (1, 1, 0))
            next_since = '2026-11-30T05:36:50.708314394Z'
            self.assertEqual(timestamp(next_since), timestamp(FIRST_UNTIL) - 60_000_000_000)
            platform.tasks.append(task('round-two', since=next_since, until=SECOND_UNTIL))
            platform.feed = rss(news('included-edge', 50), news('new', 15, minute=38), news('exclusive-end', 0, minute=39))
            runner.journal.db.close()
            runner.journal = Journal(sqlite3.connect(path))
            self.assertTrue(runner.tick())
            second = platform.completed['round-two']
            self.assertEqual((second['collected_count'], second['ingested_count'], second['duplicate_count']), (2, 1, 1))
            self.assertEqual([message['source']['collection_task_id'] for message in platform.submissions],
                             ['round-one', 'round-two', 'round-two'])
            self.assertEqual(len(platform.documents), 2)
            self.assertEqual(second['checkpoint']['high_watermark'], SECOND_UNTIL)
            doc_id = first['result']['document_ids'][0]
            readback = requests.get(base + '/v1/documents/' + doc_id,
                                    headers={'Authorization': 'Bearer fixture-consumer'}, timeout=5)
            self.assertEqual(readback.json()['document']['title'], 'included-edge')
            self.assertEqual(readback.json()['document']['published_at'], '2026-11-30T05:37:50+00:00')
            self.assertIn('/v1/collection/tasks/round-two/heartbeat', platform.calls)

    def test_partial_cursor_continues_equal_timestamps_and_preserves_new_overlap(self):
        first = task('partial')
        first['payload']['max_items'] = 1
        platform = Fixture([first])
        platform.feed = rss(news('tie-a', 15), news('tie-b', 15))
        with runtime(platform) as (runner, _, __):
            runner.tick()
            checkpoint = platform.completed['partial']['checkpoint']
            self.assertEqual(checkpoint['high_watermark'], '2026-11-30T05:37:15+00:00')
            self.assertEqual(checkpoint['cursor'], CURSOR_PREFIX + 'partial')
            platform.tasks.append(task('continuation', since='2026-11-30T05:36:15Z', cursor=checkpoint['cursor']))
            platform.feed = rss(news('tie-a', 15), news('tie-b', 15), news('late-to-index', 10))
            runner.tick()
            self.assertEqual(platform.completed['continuation']['ingested_count'], 2)
            self.assertEqual(platform.completed['continuation']['checkpoint']['high_watermark'], FIRST_UNTIL)
            self.assertEqual(len(platform.submissions), 3)

    def test_queued_upload_does_not_complete_and_reclaim_reuses_rows(self):
        item = task('pending')
        platform = Fixture([item])
        platform.feed = rss(news('entry', 45))
        with runtime(platform, timeout=0) as (runner, _, __):
            runner.tick()
            self.assertEqual(platform.completed, {})
            self.assertTrue(platform.failures['pending']['retry'])
            self.assertEqual(platform.failures['pending']['message'], 'keyword_ingest_unconfirmed')
            platform.tasks.append(item)
            runner.persistence_timeout = 5
            runner.tick()
            self.assertEqual(len(platform.submissions), 1)
            self.assertEqual(platform.completed['pending']['ingested_count'], 1)

    def test_normal_queue_waits_past_two_minutes_without_replaying_acknowledged_batch(self):
        platform = Fixture([task('slow-writer')])
        platform.keep_pending = True
        platform.feed = rss(news('entry', 45))
        clock = [0]
        with runtime(platform) as (runner, _, __):
            runner = Runner(runner.client, runner.journal, runner.fetch)
            with patch.object(runner.client.session, 'post', wraps=runner.client.session.post) as post:
                def wait(seconds):
                    clock[0] += seconds
                    platform.hide_receipts = clock[0] < 180
                    if clock[0] >= 180:
                        self.assertNotIn('slow-writer', platform.failures)
                        self.assertNotIn('slow-writer', platform.completed)
                        platform.keep_pending = False

                runner.wait = wait
                with patch('realtime.middle_keyword_runtime.monotonic', side_effect=lambda: clock[0]):
                    runner.tick()
                bulk = [call for call in post.call_args_list if call.args[0].endswith('/v1/documents/bulk')]
                self.assertEqual(len(bulk), 1)
                self.assertEqual(bulk[0].kwargs['headers'],
                                 {'Authorization': ANY, 'X-Ingest-Class': 'normal'})
            self.assertGreaterEqual(clock[0], 180)
            self.assertEqual(platform.completed['slow-writer']['checkpoint']['high_watermark'], FIRST_UNTIL)
            self.assertGreater(platform.calls.count('/v1/collection/tasks/slow-writer/heartbeat'), 12)

    def test_normal_queue_honors_retry_after_while_preserving_the_lease(self):
        platform = Fixture([task('admission-delay')])
        platform.feed = rss(news('entry', 45))
        clock = [0]
        with runtime(platform) as (runner, _, __):
            runner = Runner(runner.client, runner.journal, runner.fetch)
            runner.wait = lambda seconds: clock.__setitem__(0, clock[0] + seconds)
            post = runner.client.post
            bulk_attempts = []

            def limited_post(path, payload):
                if path == '/v1/documents/bulk':
                    bulk_attempts.append((clock[0], payload))
                    if len(bulk_attempts) == 1:
                        error = RuntimeError('Whale HTTP 429')
                        error.status_code = 429
                        error.retry_after = '45'
                        raise error
                return post(path, payload)

            with patch.object(runner.client, 'post', side_effect=limited_post), \
                    patch('realtime.middle_keyword_runtime.monotonic', side_effect=lambda: clock[0]):
                runner.tick()
            self.assertEqual(len(bulk_attempts), 2)
            self.assertGreaterEqual(bulk_attempts[1][0] - bulk_attempts[0][0], 45)
            self.assertEqual(bulk_attempts[0][1], bulk_attempts[1][1])
            self.assertEqual(len(platform.submissions), 1)
            self.assertIn('admission-delay', platform.completed)
            self.assertGreater(platform.calls.count('/v1/collection/tasks/admission-delay/heartbeat'), 4)

    def test_normal_queue_splits_413_before_replaying_the_same_events(self):
        platform = Fixture([task('split')])
        platform.feed = rss(news('first', 10), news('second', 20), news('third', 30))
        with runtime(platform) as (runner, _, __):
            post = runner.client.post
            attempted = []

            def limited(path, payload):
                if path.endswith('/bulk'):
                    attempted.append(json.loads(json.dumps(payload)))
                    if len(payload) > 1:
                        error = RuntimeError('Whale HTTP 413')
                        error.status_code = 413
                        raise error
                return post(path, payload)

            with patch.object(runner.client, 'post', side_effect=limited):
                runner.tick()
            self.assertEqual(len(attempted[0]), 3)
            self.assertEqual([len(batch) for batch in attempted], [3, 1, 2, 1, 1])
            self.assertEqual(platform.submissions, attempted[0])
            self.assertEqual(platform.completed['split']['ingested_count'], 3)
            self.assertNotIn('split', platform.failures)

    def test_normal_receipt_reads_ignore_payload_size_but_writes_remain_bounded(self):
        client = Mock()
        runner = Runner(client, Mock(), Mock())
        rows = []
        for index in range(6):
            source = dict(source_platform='google_news', source_name='fixture', source_record_key=str(index))
            payload = dict(dataset_id=DATASET, source=source, content={'text': 'x' * 400_000})
            rows.append(dict(dataset_id=DATASET, record_key=str(index), payload=payload))

        def post(path, payload):
            if path.endswith('/receipts'):
                return dict(receipts=[dict(query, status='unknown') for query in payload])
            self.assertLessEqual(len(json.dumps(payload).encode()), 1_000_000)
            return [dict(receipt_status='queued') for item in payload]

        client.post.side_effect = post
        runner.poll_receipts(dict(rows=rows), rows, Mock())
        calls = client.post.call_args_list
        self.assertEqual([len(call.args[1]) for call in calls if call.args[0].endswith('/receipts')], [6])
        self.assertEqual([len(call.args[1]) for call in calls if call.args[0].endswith('/bulk')], [2, 2, 2])
        self.assertTrue(all(row['admitted'] for row in rows))

    def test_partial_cursor_retains_results_that_disappear_from_upstream(self):
        platform = Fixture([task('snapshot-first', max_items=1)])
        platform.feed = rss(news('first', 10), news('disappeared', 20))
        with runtime(platform) as (runner, path, _):
            runner.tick()
            checkpoint = platform.completed['snapshot-first']['checkpoint']
            platform.tasks.append(task('snapshot-second', since='2026-11-30T05:36:10Z',
                                       cursor=checkpoint['cursor']))
            platform.feed = rss(news('fresh', 30))
            runner.journal.db.close()
            runner.journal = Journal(sqlite3.connect(path))
            runner.tick()
            self.assertEqual(platform.completed['snapshot-second']['collected_count'], 2)
            self.assertEqual({message['content']['title'] for message in platform.submissions},
                             {'first', 'disappeared', 'fresh'})

    def test_continuation_cannot_skip_pending_results_with_a_later_window(self):
        platform = Fixture([task('window-first', max_items=1)])
        platform.feed = rss(news('first', 10), news('pending', 20))
        with runtime(platform) as (runner, _, __):
            runner.tick()
            checkpoint = platform.completed['window-first']['checkpoint']
            platform.tasks.append(task('window-second', since='2026-11-30T05:37:25Z',
                                       cursor=checkpoint['cursor']))
            platform.feed = rss()
            runner.tick()
            self.assertNotIn('window-second', platform.completed)
            self.assertEqual(platform.failures['window-second']['message'],
                             'keyword_cursor_window_excludes_pending')

    def test_legacy_cursor_without_candidate_snapshot_cannot_advance_watermark(self):
        platform = Fixture([task('legacy-first', max_items=1)])
        platform.feed = rss(news('first', 10), news('pending', 20))
        with runtime(platform) as (runner, _, __):
            runner.tick()
            saved = runner.journal.get('legacy-first')
            del saved['pending_items']
            runner.journal.save(saved, 'succeeded')
            platform.tasks.append(task('legacy-next', cursor=platform.completed['legacy-first']['cursor']))
            runner.tick()
            self.assertNotIn('legacy-next', platform.completed)
            self.assertEqual(platform.failures['legacy-next']['message'], 'keyword_cursor_snapshot_missing')
            self.assertTrue(platform.failures['legacy-next']['retry'])

    def test_cursor_requires_confirmed_prior_completion(self):
        platform = Fixture([task('unconfirmed-first', max_items=1)])
        platform.feed = rss(news('first', 10), news('pending', 20))
        with runtime(platform) as (runner, _, __):
            runner.tick()
            runner.journal.save(runner.journal.get('unconfirmed-first'), 'released')
            platform.tasks.append(task('unconfirmed-next', cursor=platform.completed['unconfirmed-first']['cursor']))
            runner.tick()
            self.assertNotIn('unconfirmed-next', platform.completed)
            self.assertEqual(platform.failures['unconfirmed-next']['message'], 'keyword_cursor_state_missing')

    def test_restart_after_transport_failure_reuses_the_prepared_completion(self):
        platform = Fixture([task('retry-complete')])
        platform.feed = rss(news('entry', 45))
        with runtime(platform) as (runner, path, _):
            post = runner.client.task_post

            def interrupted(task_id, action, payload=None):
                if action == 'complete':
                    raise requests.ConnectionError('fixture transport')
                return post(task_id, action, payload)

            with patch.object(runner.client, 'task_post', side_effect=interrupted), self.assertRaises(requests.ConnectionError):
                runner.tick()
            saved = runner.journal.active()['completion']
            runner.journal.db.close()
            runner.journal = Journal(sqlite3.connect(path))
            runner.tick()
            self.assertEqual(platform.completed['retry-complete'], dict(saved, agent_id=AGENT))
            self.assertEqual(len(platform.submissions), 1)

    def test_reclaimed_lease_resumes_after_an_unconfirmed_retryable_failure(self):
        incoming = task('retry-failure-report')
        platform = Fixture([incoming])
        platform.feed = rss(news('recovered', 45))
        with runtime(platform) as (runner, path, _):
            fetch = runner.fetch
            runner.fetch = Mock()
            runner.fetch.scan.side_effect = KeywordTaskError('fixture_transient_failure', retry=True)
            post = runner.client.task_post

            def interrupted(task_id, action, payload=None):
                if action == 'fail':
                    platform.lease.remove(task_id)
                    platform.tasks.append(incoming)
                    raise requests.ConnectionError('fixture transport')
                return post(task_id, action, payload)

            with patch.object(runner.client, 'task_post', side_effect=interrupted), self.assertRaises(requests.ConnectionError):
                runner.tick()
            self.assertTrue(runner.journal.active()['failure']['retry'])
            runner.journal.db.close()
            runner.journal = Journal(sqlite3.connect(path))
            runner.fetch = fetch
            self.assertTrue(runner.tick())
            self.assertTrue(runner.tick())
            self.assertEqual(platform.failures, {})
            self.assertEqual(platform.completed[incoming['id']]['ingested_count'], 1)

    def test_unknown_publication_never_gets_watermark(self):
        platform = Fixture([task('unknown-date')])
        platform.feed = rss(news('entry', 45).replace('Mon, 30 Nov 2026 05:37:45 GMT', 'invalid'))
        with runtime(platform) as (runner, _, __):
            runner.tick()
            self.assertEqual(platform.submissions, [])
            self.assertEqual(platform.completed, {})
            self.assertEqual(platform.failures['unknown-date']['message'], 'google_news_publication_unknown')

    def test_paused_lease_performs_no_ingest_or_completion(self):
        platform = Fixture([task('paused')])
        platform.pause = True
        with runtime(platform) as (runner, _, __):
            runner.tick()
            self.assertIsNone(runner.journal.active())
            self.assertNotIn('/rss', platform.calls)
            self.assertEqual(platform.completed, {})
            self.assertEqual(platform.failures, {})

    def test_capped_feed_fails_without_watermark(self):
        platform = Fixture([task('cap')])
        platform.feed = rss(*(news(str(index), 20) for index in range(100)))
        with runtime(platform) as (runner, _, __):
            runner.tick()
            self.assertEqual(platform.failures['cap']['message'], 'google_news_feed_may_be_truncated')
            self.assertEqual(platform.completed, {})

    def test_unrecognized_cursor_does_not_restart_the_scan(self):
        platform = Fixture([task('foreign-cursor', cursor='page_4')])
        with runtime(platform) as (runner, _, __):
            runner.tick()
            self.assertNotIn('/rss', platform.calls)
            self.assertEqual(platform.failures['foreign-cursor']['message'], 'unsupported_keyword_cursor')
            self.assertEqual(platform.completed, {})

    def test_validation_settings_only_accept_dedicated_scope(self):
        with patch.dict(os.environ, {'WHALE_COLLECTOR_API_KEY': 'unrelated'}, clear=True):
            with self.assertRaises(ValueError):
                settings()
        with patch.dict(os.environ, dict(MARSYOO_KEYWORD_MODE='validation',
                                        MARSYOO_KEYWORD_DATASET='social_media_raw',
                                        MARSYOO_KEYWORD_COLLECTOR_KEY=KEY), clear=True):
            with self.assertRaises(ValueError):
                settings()
            os.environ['MARSYOO_KEYWORD_DATASET'] = DATASET
            self.assertEqual(settings().whale_dataset_id, DATASET)

    def test_web_and_trends_two_rounds_use_their_own_platform_identities(self):
        for platform in ('google_search', 'google_trends'):
            with self.subTest(platform=platform):
                first = task(platform + '-first')
                first['source_platform'] = platform
                fixture = Fixture([first])
                fixture.platform = platform
                fixture.feed = rss(news('entry', 45))
                with runtime(fixture) as (runner, _, __):
                    runner.tick()
                    second = task(platform + '-second', since='2026-11-30T05:36:50.708314394Z', until=SECOND_UNTIL)
                    second['source_platform'] = platform
                    fixture.tasks.append(second)
                    fixture.feed = rss(news('entry', 45), news('new-entry', 15, minute=38))
                    runner.tick()
                    self.assertEqual(fixture.completed[platform + '-second']['ingested_count'], 1)
                    self.assertEqual(fixture.completed[platform + '-second']['duplicate_count'], 1)
                    self.assertTrue(all(message['source']['source_platform'] == platform for message in fixture.submissions))

    def test_preflight_does_not_register_or_claim_with_production_key(self):
        fixture = Fixture()
        fixture.scope.update(purpose='production', allowed_dataset_ids=['social_media_raw'])
        with runtime(fixture) as (runner, _, __):
            fixture.calls.clear()
            result = runner.client.preflight('validation')
            self.assertFalse(result['ready'])
            self.assertEqual(result['missing'], ['allowed_dataset_ids', 'purpose'])
            self.assertEqual(fixture.calls, ['/v1/collectors/me'])

    def test_each_platform_scope_is_required(self):
        fixture = Fixture()
        with runtime(fixture) as (runner, _, __):
            self.assertTrue(runner.client.preflight('validation')['ready'])
            fixture.scope['allowed_task_types'] = ['live_query']
            self.assertEqual(runner.client.preflight('validation')['missing'], ['allowed_task_types'])
            fixture.scope['allowed_task_types'] = ['keyword_search', 'live_query']
            self.assertEqual(runner.client.preflight('validation')['missing'], ['dedicated_keyword_key'])

    def test_trends_uses_topic_publication_not_observation_or_numeric_points(self):
        body = b'''<rss xmlns:ht="https://trends.google.com/trending/rss"><channel>
            <item><title>OpenAI announcements</title><pubDate>Mon, 30 Nov 2026 05:37:45 GMT</pubDate>
            <ht:approx_traffic>1000+</ht:approx_traffic></item>
            <item><title>Other topic</title><pubDate>Mon, 30 Nov 2026 05:37:45 GMT</pubDate></item>
            </channel></rss>'''
        session = Mock()
        response = Mock()
        session.get.return_value = response
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        response.status_code = 200
        response.headers = {}
        response.iter_content.return_value = [body]
        result = SourceScanner('google_trends', session).trends('OpenAI', 'US:en')
        self.assertEqual(len(result['news_results']), 1)
        self.assertEqual(result['news_results'][0]['date'], '2026-11-30T05:37:45+00:00')
        self.assertEqual(result['news_results'][0]['content_type'], 'trend')
        self.assertFalse(matches('AI', 'chair'))
        self.assertTrue(matches('人工智能', '全球人工智能动态'))

    def test_web_scans_eleven_pages_and_reuses_durable_page_snapshots(self):
        incoming = task('web-pages')
        incoming['source_platform'] = 'google_search'
        parsed = KeywordTask.parse(incoming)
        discovery = web_discovery(1)
        discovery.refresh_web_pages = ()
        discovery.cache_get = Mock()
        observed = Mock(url='https://example.org/web',
                        serp_fields={'title': 'Web title', 'published_at': '2026-11-30T05:37:40Z'})
        discovery._attempt.return_value = [observed]
        store = Mock()
        store.connect.return_value.__enter__ = Mock(return_value=Mock())
        store.connect.return_value.__exit__ = Mock(return_value=False)
        store.campaign.return_value = {'id': 'fixture-campaign'}
        state = {'campaign_id': 'fixture-campaign'}
        with patch('realtime.config.Config') as config, patch('realtime.campaign_store.CampaignStore', return_value=store), \
                patch('realtime.serp_store.SerpStore'), \
                patch.object(serp_worker, 'make_discovery', return_value=discovery) as make_discovery:
            config.return_value.google_web_max_pages = 11
            scanner = SourceScanner('google_search', Mock())
            with patch('realtime.middle_keyword_sources.time.time', return_value=1000):
                items = scanner.web(parsed, Mock(), set(), state, Mock())
            self.assertTrue(make_discovery.call_args.kwargs['live_web_admission'])
            discovery.cache_get.assert_not_called()
            self.assertEqual(len(items), 1)
            self.assertEqual(discovery.live_collection_stop_at, 1900)
            self.assertEqual([call.args[2] for call in discovery._attempt.call_args_list], list(range(1, 12)))
            self.assertTrue(all(call.args[1] == 'fixtures' for call in discovery._attempt.call_args_list))
            scanner.web(parsed, Mock(), set(), state, Mock())
            self.assertEqual(discovery._attempt.call_count, 11)

    def test_web_retries_unresolved_targets_once_and_persists_verified_destinations(self):
        wrapper = 'https://www.google.com/goto?token=fixture'
        target = 'https://example.org/article'
        observation = dict(observed_url=wrapper, target_url=None, resolution_status='unresolved', link=None)
        rows = {'fixtures': [dict(observation), dict(observation)]}
        state = {'web_pages': {'fixtures:1': [dict(observation)]}}
        discovery = web_discovery(0)
        discovery._select_proxy = Mock(return_value=('http://relay:19001', 'exit'))
        discovery.transport._resolve_openserp_wrappers.return_value = ({wrapper: target}, 0)
        save = Mock()
        SourceScanner.retry_wrapped_targets(discovery, rows, state, save, Mock())
        self.assertEqual([item['link'] for item in rows['fixtures']], [target, target])
        self.assertEqual(state['web_pages']['fixtures:1'][0]['target_url'], target)
        self.assertEqual(state['web_target_resolutions'], {wrapper: target})
        discovery.transport._resolve_openserp_wrappers.assert_called_once()
        self.assertEqual(discovery.transport._resolve_openserp_wrappers.call_args.args[0], [wrapper])
        reopened = json.loads(json.dumps(state))
        retry_rows = {'fixtures': [dict(observation)]}
        SourceScanner.retry_wrapped_targets(discovery, retry_rows, reopened, save, Mock())
        self.assertEqual(retry_rows['fixtures'][0]['link'], target)
        discovery.transport._resolve_openserp_wrappers.assert_called_once()

    def test_web_target_retry_is_bounded_and_never_invents_a_destination(self):
        wrapper = 'https://www.google.com/goto?token=fixture'
        for destination in ('', 'http://127.0.0.1/private', 'https://www.google.com/sorry/index'):
            with self.subTest(destination=destination):
                row = dict(observed_url=wrapper, target_url=None, resolution_status='unresolved', link=None)
                rows = {'fixtures': [row]}
                state = {'web_pages': {}}
                discovery = web_discovery(0)
                discovery._select_proxy = Mock(return_value=('http://relay:19001', 'exit'))
                discovery.transport._resolve_openserp_wrappers.return_value = ({wrapper: destination}, 0)
                for _ in range(3):
                    SourceScanner.retry_wrapped_targets(discovery, rows, state, Mock(), Mock())
                self.assertIsNone(row['link'])
                self.assertEqual(discovery.transport._resolve_openserp_wrappers.call_count, 1)
                self.assertNotIn('checkpoint', state)

    def test_web_completed_pages_retry_targets_before_publication_verification(self):
        parsed = KeywordTask.parse(dict(task('web-target-retry'), source_platform='google_search'))
        wrapper = 'https://www.google.com/goto?token=fixture'
        target = 'https://example.org/article'
        discovery = web_discovery(0)
        discovery._attempt.return_value = []
        discovery.transport.last_serp_response = dict(
            upstream_metadata=dict(organic_link_counts=dict(observed=1, saved=0)),
            search_observations=[dict(observed_url=wrapper, target_url=None,
                                     resolution_status='unresolved', title='Recovered')])
        discovery._select_proxy = Mock(return_value=('http://relay:19001', 'exit'))
        discovery.transport._resolve_openserp_wrappers.return_value = ({wrapper: target}, 0)
        store = Mock()
        store.connect.return_value.__enter__ = Mock(return_value=Mock())
        store.connect.return_value.__exit__ = Mock(return_value=False)
        store.campaign.return_value = {'id': 'fixture-campaign'}
        state = {'campaign_id': 'fixture-campaign'}
        with patch('realtime.config.Config') as config, \
                patch('realtime.campaign_store.CampaignStore', return_value=store), \
                patch('realtime.serp_store.SerpStore'), \
                patch.object(serp_worker, 'make_discovery', return_value=discovery), \
                patch.object(PublicationReader, '__call__', return_value=(
                    '2026-11-30T05:37:30Z', 'publisher_article_jsonld')):
            config.return_value.google_web_max_pages = 11
            items = SourceScanner('google_search', Mock()).web(parsed, Mock(), set(), state, Mock())
        self.assertEqual([item['link'] for item in items], [target])
        self.assertIsNone(state['web_window_error'])
        self.assertEqual(state['web_window_coverage']['unresolved_targets'], 0)
        self.assertTrue(all(page[0]['target_url'] == target for page in state['web_pages'].values()))
        self.assertEqual(discovery._attempt.call_count, 11)

    def test_web_incomplete_pages_recover_targets_and_deliver_verified_items_without_checkpoint(self):
        incoming = dict(task('web-partial-target-retry'), source_platform='google_search')
        fixture = Fixture([incoming])
        fixture.platform = 'google_search'
        wrapper = 'https://www.google.com/goto?token=fixture'
        target = 'https://example.org/partial-article'
        discovery = web_discovery(0)
        discovery._attempt.side_effect = [[], GoogleBlocked('google_consent', 403)]
        discovery.transport.last_serp_response = dict(
            upstream_metadata=dict(organic_link_counts=dict(observed=1, saved=0)),
            search_observations=[dict(observed_url=wrapper, target_url=None,
                                     resolution_status='unresolved', title='Recovered partial')])
        discovery._select_proxy = Mock(return_value=('http://relay:19001', 'exit'))
        discovery.transport._resolve_openserp_wrappers.return_value = ({wrapper: target}, 0)
        store = Mock()
        store.connect.return_value.__enter__ = Mock(return_value=Mock())
        store.connect.return_value.__exit__ = Mock(return_value=False)
        store.campaign.return_value = {'id': 'fixture-campaign'}
        with patch('realtime.config.Config') as config, \
                patch('realtime.campaign_store.CampaignStore', return_value=store), \
                patch('realtime.serp_store.SerpStore'), \
                patch.object(serp_worker, 'make_discovery', return_value=discovery), \
                patch.object(PublicationReader, '__call__', return_value=(
                    '2026-11-30T05:37:30Z', 'publisher_article_jsonld')), \
                runtime(fixture) as (runner, _, __):
            config.return_value.google_web_max_pages = 11
            runner.fetch = SourceScanner('google_search', Mock())
            runner.tick()
            state = runner.journal.get(incoming['id'])
        failure = fixture.failures[incoming['id']]
        self.assertEqual(failure['message'], 'google_search_page_unconfirmed')
        self.assertEqual(failure['result']['ingested_count'], 1)
        self.assertTrue(failure['result']['partial'])
        self.assertEqual(len(failure['result']['document_versions']), 1)
        self.assertEqual(failure['result']['web_window_coverage']['missing_pages'], 10)
        self.assertEqual(failure['result']['web_window_coverage']['unresolved_targets'], 0)
        self.assertEqual(state['web_pages']['fixtures:1'][0]['target_url'], target)
        self.assertNotIn('checkpoint', state)
        self.assertNotIn(incoming['id'], fixture.completed)
        self.assertEqual(discovery._attempt.call_count, 2)
        discovery.transport._resolve_openserp_wrappers.assert_called_once()

    def test_web_link_discovery_requires_explicit_platform_enablement(self):
        incoming = dict(task('web-discovery-disabled', options={'web_mode': 'link_discovery'}),
                        source_platform='google_search', spec_id='fixture-spec')
        fixture = Fixture([incoming])
        fixture.platform = 'google_search'
        with patch.dict(os.environ, SEARCHFLOW_WEB_LINK_DISCOVERY_ENABLED='0'), \
                runtime(fixture) as (runner, _, _):
            runner.fetch = Mock()
            runner.tick()
            runner.fetch.scan.assert_not_called()
        self.assertEqual(fixture.failures[incoming['id']]['message'], 'web_link_discovery_disabled')
        self.assertEqual(fixture.submissions, [])

    def test_web_link_discovery_requires_unambiguous_subscription_scope(self):
        discovered = dict(task('web-discovery-mode', options={'web_mode': 'link_discovery'}),
                          source_platform='google_search', spec_id='fixture-spec')
        strict = dict(discovered, payload=dict(discovered['payload'], options=None, source_options=None))
        self.assertTrue(KeywordTask.parse(discovered).link_discovery)
        self.assertFalse(KeywordTask.parse(strict).link_discovery)
        self.assertNotEqual(KeywordTask.parse(discovered).scope, KeywordTask.parse(strict).scope)
        with self.assertRaisesRegex(KeywordTaskError, 'invalid_web_discovery_scope'):
            KeywordTask.parse(dict(discovered, schedule_id=None))
        with self.assertRaisesRegex(KeywordTaskError, 'conflicting_web_keyword_mode'):
            KeywordTask.parse(dict(discovered, payload=dict(discovered['payload'],
                                                            source_options={'web_mode': 'publication'})))

    def test_web_link_discovery_delivers_resolved_target_without_waiting_for_others(self):
        incoming = dict(task('web-discovery-target-recovery', max_items=1, options={'web_mode': 'link_discovery'}),
                        source_platform='google_search', spec_id='fixture-spec')
        first = 'https://www.google.com/goto?token=first'
        delayed = 'https://www.google.com/goto?token=delayed'
        discovery = web_discovery(2)
        discovery._attempt.return_value = []
        discovery.transport.last_serp_response['search_observations'] = [
            dict(observed_url=wrapper, target_url=None, resolution_status='unresolved', title=wrapper)
            for wrapper in (first, delayed)]
        discovery._select_proxy = Mock(return_value=('http://relay:19001', 'exit'))
        resolver = discovery.transport._resolve_openserp_wrappers
        resolver.return_value = ({first: 'https://example.org/first', delayed: ''}, 0)
        store = Mock()
        store.connect.return_value.__enter__ = Mock(return_value=Mock())
        store.connect.return_value.__exit__ = Mock(return_value=False)
        store.campaign.return_value = {'id': 'fixture-campaign'}
        fixture = Fixture([incoming])
        fixture.platform = 'google_search'
        wait = Mock()
        with patch.dict(os.environ, SEARCHFLOW_WEB_LINK_DISCOVERY_ENABLED='1'), \
                patch('realtime.config.Config') as config, \
                patch('realtime.campaign_store.CampaignStore', return_value=store), \
                patch('realtime.serp_store.SerpStore'), \
                patch.object(serp_worker, 'make_discovery', return_value=discovery), \
                runtime(fixture) as (runner, _, _):
            config.return_value.google_web_max_pages = 11
            runner.fetch = SourceScanner('google_search', Mock(), wait=wait, quantity_first=True)
            runner.tick()
        wait.assert_not_called()
        self.assertEqual(discovery._attempt.call_count, 11)
        self.assertEqual([call.args[0] for call in resolver.call_args_list], [[first, delayed]])
        result = fixture.completed[incoming['id']]['result']
        self.assertEqual(result['returned_count'], 1)
        self.assertTrue(result['quantity_fulfilled'])
        self.assertFalse(result['web_window_coverage']['snapshot_complete'])
        self.assertFalse(result['checkpoint_advanced'])

    def test_web_quantity_skips_wrapper_retry_only_for_new_deliverable_links(self):
        parsed = KeywordTask.parse(dict(task('web-link-limit', max_items=3,
                                             options={'web_mode': 'link_discovery'}),
                                        source_platform='google_search', spec_id='fixture-spec'))
        wrapper = 'https://www.google.com/goto?token=fixture'
        targets = [f'https://example.org/result-{index}' for index in range(3)]
        store = Mock()
        store.connect.return_value.__enter__ = Mock(return_value=Mock())
        store.connect.return_value.__exit__ = Mock(return_value=False)
        store.campaign.return_value = {'id': 'fixture-campaign'}

        def page_results(discovery, query, page, state, key, pulse, save):
            state['web_page_times'][key] = FIRST_SINCE
            if page != 1:
                return []
            return [dict(target_url=url) for url in targets] + [
                dict(observed_url=wrapper, target_url=None, resolution_status='unresolved')]

        for shortfall in (False, True):
            with self.subTest(shortfall=shortfall):
                scanner = SourceScanner('google_search', Mock(), defer_waits=True, quantity_first=True)
                scanner.web_page = Mock(side_effect=page_results)
                scanner.delivered_links = Mock(return_value={canonical_hash(targets[0])} if shortfall else set())
                consumed = {canonical_hash(targets[1])} if shortfall else set()
                state = {'web_target_followup_at': 1180}
                discovery = web_discovery(0)
                discovery._select_proxy = Mock(return_value=('http://relay:19001', 'exit'))
                resolver = discovery.transport._resolve_openserp_wrappers
                resolver.return_value = ({}, 0)
                with patch('realtime.config.Config') as config, \
                        patch('realtime.campaign_store.CampaignStore', return_value=store), \
                        patch('realtime.serp_store.SerpStore'), \
                        patch.object(serp_worker, 'make_discovery', return_value=discovery), \
                        patch('realtime.middle_keyword_sources.time.monotonic', return_value=1000):
                    config.return_value.google_web_max_pages = 11
                    items = scanner.web(parsed, Mock(), consumed, state, Mock())
                self.assertEqual(len(items), 3)
                self.assertFalse(state['web_window_coverage']['snapshot_complete'])
                self.assertEqual(state['web_window_coverage']['unresolved_targets'], 1)
                if shortfall:
                    self.assertEqual(scanner.web_page.call_count, 11)
                    resolver.assert_called_once_with([wrapper], 'http://relay:19001', deadline=1005, search_deadline=1005)
                    self.assertEqual(state['web_stop_reason'], 'unresolved_targets')
                else:
                    scanner.web_page.assert_called_once()
                    resolver.assert_not_called()
                    self.assertEqual(state['web_stop_reason'], 'max_items_reached')

    def test_receipt_first_recheck_is_fast_and_deferred_polling_backs_off(self):
        runner = Runner(Mock(), Mock(), Mock(), defer_waits=True)
        runner.poll_receipts = Mock()
        state = {'rows': [{}]}
        with patch('realtime.middle_keyword_runtime.time', return_value=1000):
            for delay in (1.5, 5, 10):
                with self.assertRaises(KeywordTaskDeferred) as deferred:
                    runner.persist(state, Mock())
                self.assertEqual(deferred.exception.retry_at, 1000 + delay)
                state = json.loads(json.dumps(state))
            throttled = RuntimeError('rate limited')
            throttled.status_code = 429
            throttled.retry_after = '60'
            runner.poll_receipts.side_effect = throttled
            with self.assertRaises(KeywordTaskDeferred) as deferred:
                runner.persist(state, Mock())
            self.assertGreaterEqual(deferred.exception.retry_at, 1060)
        runner.poll_receipts.side_effect = lambda *_: state['rows'][0].update(
            receipt=dict(status='duplicate', document_id='doc', version_id='version'))
        runner.persist(state, Mock())
        self.assertNotIn('receipt_poll_delay', state)

    def test_web_link_discovery_delivers_unknown_publications_and_deduplicates_across_restart(self):
        options = {'web_mode': 'link_discovery'}
        first = dict(task('web-discovery-first', options=options, max_items=1),
                     source_platform='google_search', spec_id='fixture-spec')
        second = dict(task('web-discovery-second', since=FIRST_UNTIL, until=SECOND_UNTIL,
                           source_options=options, cursor=CURSOR_PREFIX + first['id']),
                      source_platform='google_search', spec_id='fixture-spec')
        third = dict(task('web-discovery-incomplete', since=SECOND_UNTIL, until='2026-11-30T05:40:00Z',
                          options=options), source_platform='google_search', spec_id='fixture-spec')
        fourth = dict(task('web-discovery-no-new-links', since=SECOND_UNTIL, until='2026-11-30T05:41:00Z',
                           options=options), source_platform='google_search', spec_id='fixture-spec')
        fixture = Fixture([first])
        fixture.platform = 'google_search'
        discovery = web_discovery(0)
        link = 'https://example.org/first'
        alternate = link + '?srsltid=tracking'
        later = 'https://example.org/later'
        incomplete = False
        phase = 1

        def attempt(provider, query, page):
            urls = {1: [link, alternate], 11: [later] if phase == 1 else [link]}.get(page, [])
            if incomplete and page == 2:
                discovery.transport.last_serp_response = dict(
                    upstream_metadata=dict(organic_link_counts=dict(observed=1, saved=0)),
                    search_observations=[dict(observed_url='https://www.google.com/goto?token=fixture',
                                              target_url=None, resolution_status='unresolved')])
                return []
            discovery.transport.last_serp_response = dict(
                upstream_metadata=dict(organic_link_counts=dict(observed=len(urls), saved=len(urls))))
            return [Mock(url=url, serp_fields={'title': url}) for url in urls]

        discovery._attempt.side_effect = attempt
        store = Mock()
        store.connect.return_value.__enter__ = Mock(return_value=Mock())
        store.connect.return_value.__exit__ = Mock(return_value=False)
        store.campaign.return_value = {'id': 'fixture-campaign'}
        with patch.dict(os.environ, SEARCHFLOW_WEB_LINK_DISCOVERY_ENABLED='1'), \
                patch('realtime.config.Config') as config, \
                patch('realtime.campaign_store.CampaignStore', return_value=store), \
                patch('realtime.serp_store.SerpStore'), \
                patch.object(serp_worker, 'make_discovery', return_value=discovery), \
                patch.object(SourceScanner, 'web_publications') as publications, \
                runtime(fixture) as (runner, path, base):
            config.return_value.google_web_max_pages = 11
            runner.fetch = SourceScanner('google_search', Mock())
            runner.tick()
            result = fixture.completed[first['id']]
            self.assertEqual(result['collected_count'], 1)
            self.assertEqual(result['checkpoint']['high_watermark'], FIRST_UNTIL)
            self.assertEqual(result['cursor'], second['payload']['cursor'])
            self.assertTrue(result['result']['web_window_coverage']['snapshot_complete'])
            phase = 2
            fixture.tasks.extend([second, third])
            with closing(sqlite3.connect(path)) as db:
                restarted = Runner(runner.client, Journal(db), runner.fetch, wait=lambda delay: None)
                restarted.tick()
                incomplete = True
                restarted.tick()
                self.assertNotIn('checkpoint', restarted.journal.get(third['id']))
            publications.assert_not_called()
            self.assertEqual(fixture.completed[second['id']]['collected_count'], 1)
            self.assertEqual(fixture.completed[second['id']]['cursor'], '')
            self.assertEqual(fixture.failures[third['id']]['message'], 'google_search_target_unresolved')
            self.assertFalse(fixture.failures[third['id']]['result']['web_window_coverage']['snapshot_complete'])
            self.assertEqual(discovery._attempt.call_count, 22)
            continuation = fixture.completed[second['id']]['result']['link_discovery']
            self.assertEqual(continuation['snapshot_task_id'], first['id'])
            self.assertTrue(continuation['reused_snapshot'])
            self.assertEqual({row['content']['canonical_url'] for row in fixture.submissions}, {link, later})
            self.assertEqual(len(fixture.submissions), 2)
            incomplete = False
            fixture.tasks.append(fourth)
            runner.tick()
            self.assertEqual(fixture.completed[fourth['id']]['collected_count'], 0)
            self.assertTrue(fixture.completed[fourth['id']]['result']['web_window_coverage']['snapshot_complete'])
            self.assertEqual(len(fixture.submissions), 2)
            for message in fixture.submissions:
                self.assertNotIn('published_at', message['content'])
                metadata = message['content']['metadata']
                self.assertEqual(message['content']['platform_payload']['published_at'], None)
                self.assertEqual(metadata['publication_time_status'], 'unknown')
                self.assertEqual(metadata['first_observed_at'], message['discovery']['discovered_at'])
                document = fixture.events[message['source']['source_record_key']]
                endpoint = base + '/v1/documents/' + document['id']
                headers = {'Authorization': 'Bearer fixture-consumer'}
                saved = requests.get(endpoint, headers=headers, timeout=5).json()['document']
                self.assertNotIn('published_at', saved)
                self.assertEqual(saved['metadata'], metadata)
                readback = requests.get(endpoint + '/versions', headers=headers, timeout=5).json()
                version = readback['versions'][0]
                self.assertEqual(version['version_id'], document['version_id'])
                saved.pop('source_platform')
                expected_hash = hashlib.sha256(json.dumps(saved, sort_keys=True).encode()).hexdigest()
                self.assertEqual(version['content_hash'], 'sha256:' + expected_hash)

    @unittest.skipUnless(os.getenv('TEST_DATABASE_URL'), 'isolated PostgreSQL required')
    def test_web_link_discovery_ledger_is_scoped_and_survives_direct_runner_reopen(self):
        import psycopg
        from psycopg.conninfo import make_conninfo
        from uuid import uuid4
        from realtime.campaign_store import CampaignStore
        from realtime.config import Config
        from realtime.middle_direct import DirectTasks
        from realtime.middle_keyword_runtime import DirectJournal
        db_url = os.environ['TEST_DATABASE_URL']
        schema = 'web_discovery_' + uuid4().hex
        with psycopg.connect(db_url) as db:
            db.execute(psycopg.sql.SQL('CREATE SCHEMA {}').format(psycopg.sql.Identifier(schema)))

        def cleanup():
            with psycopg.connect(db_url) as db:
                db.execute(psycopg.sql.SQL('DROP SCHEMA {} CASCADE').format(psycopg.sql.Identifier(schema)))

        self.addCleanup(cleanup)
        base = CampaignStore(make_conninfo(db_url, options=f'-c search_path={schema}'))
        self.addCleanup(base.pool.close)
        config = Config(default_proxy_profile='direct')
        first = dict(task('ledger-first', options={'web_mode': 'link_discovery'}),
                     source_platform='google_search', spec_id='fixture-spec')
        second = dict(first, id='ledger-next')
        other = dict(second, schedule_id='second-schedule')
        with patch.dict(os.environ, SEARCHFLOW_WEB_LINK_DISCOVERY_ENABLED='1'):
            first = KeywordTask.parse(first)
            second = KeywordTask.parse(second)
            other = KeywordTask.parse(other)
            journal = DirectJournal(DirectTasks(base, Mock(), source='google_web', config=config), {})
            journal.record_links(first, ['known'])
            journal.record_links(first, ['known'])
            reopened = DirectJournal(DirectTasks(base, Mock(), source='google_web', config=config), {})
            self.assertEqual(reopened.delivered_links(second, ['known', 'fresh']), {'known'})
            self.assertEqual(reopened.delivered_links(first, ['known']), set())
            self.assertEqual(reopened.delivered_links(other, ['known']), set())

    def test_web_two_rounds_resume_a_partial_page_and_read_a_fixed_version(self):
        first = dict(task('web-resume-first'), source_platform='google_search')
        second_since = '2026-11-30T05:36:50.708314394Z'
        second = dict(task('web-resume-second', since=second_since, until=SECOND_UNTIL),
                      source_platform='google_search')
        fixture = Fixture([first])
        fixture.platform = 'google_search'
        discovery = web_discovery(0)
        previous = Mock(url='https://example.org/previous', serp_fields={
            'title': 'Previous', 'published_at': '2026-11-30T05:37:40Z'})
        fresh = Mock(url='https://example.org/fresh', serp_fields={
            'title': 'Fresh', 'published_at': '2026-11-30T05:38:15Z'})
        later_page = Mock(url='https://example.org/later', serp_fields={
            'title': 'Later page', 'published_at': '2026-11-30T05:37:45Z'})
        partial, second_round = True, False

        def attempt(provider, query, page):
            results = {1: [previous], 10: [later_page], 11: [fresh] if second_round else []}.get(page, [])
            discovery.transport.last_serp_response['upstream_metadata'] = {
                'partial': partial and page == 2,
                'organic_link_counts': {'saved': len(results), 'observed': len(results)},
            }
            return results

        def run_claim(runner):
            for _ in range(11):
                try:
                    return runner.tick()
                except KeywordTaskDeferred:
                    continue
            self.fail('Web scan did not finish after eleven ticks')

        discovery._attempt.side_effect = attempt
        store = Mock()
        store.connect.return_value.__enter__ = Mock(return_value=Mock())
        store.connect.return_value.__exit__ = Mock(return_value=False)
        store.campaign.return_value = {'id': 'fixture-campaign'}
        with patch('realtime.config.Config') as config, patch('realtime.campaign_store.CampaignStore', return_value=store), \
                patch('realtime.serp_store.SerpStore'), patch.object(serp_worker, 'make_discovery', return_value=discovery), \
                runtime(fixture) as (runner, path, base):
            config.return_value.google_web_max_pages = 11
            runner.fetch = SourceScanner('google_search', Mock(), defer_waits=True)
            self.assertTrue(run_claim(runner))
            saved = runner.journal.get(first['id'])
            self.assertEqual(list(saved['web_pages']), ['fixtures:1', *(f'fixtures:{page}' for page in range(3, 12))])
            self.assertNotIn('checkpoint', saved)
            self.assertNotIn(first['id'], fixture.completed)
            self.assertTrue(fixture.failures[first['id']]['retry'])
            self.assertEqual(fixture.failures[first['id']]['message'], 'google_search_page_unconfirmed')
            incomplete = fixture.failures[first['id']]['result']
            self.assertEqual(incomplete['search_snapshot']['missing_pages'], [{'keyword': 'fixtures', 'page': 2}])
            self.assertFalse(incomplete['web_window_coverage']['window_complete'])
            self.assertEqual(incomplete['web_window_coverage']['missing_pages'], 1)
            self.assertEqual(len(incomplete['document_versions']), 2)
            self.assertEqual({row['content']['source_url'] for row in fixture.submissions},
                             {previous.url, later_page.url})

            partial = False
            runner.journal.db.close()
            runner.journal = Journal(sqlite3.connect(path))
            fixture.tasks.append(first)
            self.assertTrue(run_claim(runner))
            first_state = runner.journal.get(first['id'])
            self.assertEqual(len(first_state['web_pages']), 11)
            self.assertEqual(len(first_state['receipts']), 2)
            self.assertEqual([call.args[2] for call in discovery._attempt.call_args_list], [*range(1, 12), 2])
            self.assertEqual(len(fixture.submissions), 2)

            second_round = True
            fixture.tasks.append(second)
            self.assertTrue(run_claim(runner))
            second_state = runner.journal.get(second['id'])
            self.assertEqual(len(second_state['web_pages']), 11)
            self.assertEqual(len(fixture.documents), 3)
            result = fixture.completed[second['id']]
            self.assertEqual((result['collected_count'], result['ingested_count'], result['duplicate_count']), (3, 1, 2))
            evidence = []
            for item in (first, second):
                result = fixture.completed[item['id']].copy()
                result.update(result.pop('result'))
                evidence.append(dict(item, status='succeeded', created_at=item['payload']['until'], result=result))
            rounds = verify_rounds(evidence)
            self.assertEqual(rounds['pairs'], [[first['id'], second['id']]])

            headers = {'Authorization': 'Bearer fixture-consumer'}
            readbacks = {}
            source_urls = set()
            for receipt in second_state['receipts']:
                endpoint = base + '/v1/documents/' + receipt['document_id']
                document = requests.get(endpoint, headers=headers, timeout=5).json()['document']
                version = requests.get(endpoint + '/versions', headers=headers, timeout=5).json()['versions'][0]
                content = requests.get(endpoint + '/content', params={'version_id': receipt['version_id']},
                                       headers=headers, timeout=5).json()['content']
                readback = verify_document(document, version, content)
                self.assertEqual(readback['source_platform'], 'google_search')
                readbacks[receipt['document_id']] = readback
                source_urls.add(document['source_url'])
            self.assertEqual(verify_round_deliveries(rounds, readbacks.values()), sorted(readbacks))
            self.assertEqual(source_urls, {previous.url, later_page.url, fresh.url})

    def test_web_publishes_confirmed_pages_without_requesting_past_a_refusal(self):
        incoming = dict(task('web-refused'), source_platform='google_search')
        fixture = Fixture([incoming])
        fixture.platform = 'google_search'
        discovery = web_discovery(1)
        result = Mock(url='https://example.org/confirmed', serp_fields={
            'title': 'Confirmed', 'published_at': '2026-11-30T05:37:40Z'})
        discovery._attempt.side_effect = [[result], GoogleBlocked('google_consent', 403)]
        store = Mock()
        store.connect.return_value.__enter__ = Mock(return_value=Mock())
        store.connect.return_value.__exit__ = Mock(return_value=False)
        store.campaign.return_value = {'id': 'fixture-campaign'}
        with patch('realtime.config.Config') as config, patch('realtime.campaign_store.CampaignStore', return_value=store), \
                patch('realtime.serp_store.SerpStore'), patch.object(serp_worker, 'make_discovery', return_value=discovery), \
                runtime(fixture) as (runner, _, _):
            config.return_value.google_web_max_pages = 11
            runner.fetch = SourceScanner('google_search', Mock())
            self.assertTrue(runner.tick())
            self.assertNotIn('checkpoint', runner.journal.get(incoming['id']))
        self.assertEqual([call.args[2] for call in discovery._attempt.call_args_list], [1, 2])
        failure = fixture.failures[incoming['id']]
        self.assertFalse(failure['retry'])
        self.assertEqual(failure['result']['search_snapshot']['failed_pages'],
                         [{'keyword': 'fixtures', 'page': 2, 'reason': 'google_consent'}])
        self.assertEqual(len(failure['result']['document_versions']), 1)
        self.assertEqual(fixture.submissions[0]['content']['source_url'], result.url)

    def test_web_scan_budget_survives_deferred_steps_and_journal_restart(self):
        incoming = dict(task('web-bounded-admission'), source_platform='google_search')
        fixture = Fixture([incoming])
        fixture.platform = 'google_search'
        discovery = web_discovery(1)
        pressure = GoogleBlocked('google_web_rate_wait')
        pressure.retry_after_seconds = 100
        result = Mock(url='https://example.org/confirmed', serp_fields={
            'title': 'Confirmed', 'published_at': '2026-11-30T05:37:40Z'})
        discovery._attempt.side_effect = [[result], pressure, pressure, []]
        store = Mock()
        store.connect.return_value.__enter__ = Mock(return_value=Mock())
        store.connect.return_value.__exit__ = Mock(return_value=False)
        store.campaign.return_value = {'id': 'fixture-campaign'}
        clock = [1000.]
        with patch('realtime.config.Config') as config, patch('realtime.campaign_store.CampaignStore', return_value=store), \
                patch('realtime.serp_store.SerpStore'), patch.object(serp_worker, 'make_discovery', return_value=discovery), \
                patch('realtime.middle_keyword_sources.time.time', side_effect=lambda: clock[0]), \
                runtime(fixture) as (runner, path, _):
            config.return_value.google_web_max_pages = 11
            runner.fetch = SourceScanner('google_search', Mock(), defer_waits=True)
            with self.assertRaises(KeywordTaskDeferred):
                runner.tick()
            clock[0] = 1700.
            with self.assertRaises(KeywordTaskDeferred) as waiting:
                runner.tick()
            self.assertEqual(waiting.exception.retry_at, 1800.)
            runner.journal.db.close()
            runner.journal = Journal(sqlite3.connect(path))
            clock[0] = 1800.
            self.assertTrue(runner.tick())
            saved = runner.journal.get(incoming['id'])
            self.assertNotIn('checkpoint', saved)
            self.assertNotIn(incoming['id'], fixture.completed)
            self.assertEqual(discovery._attempt.call_args_list[-1].args[2], 2)
            self.assertEqual(discovery._attempt.call_count, 3)
            failure = fixture.failures[incoming['id']]
            self.assertTrue(failure['retry'])
            self.assertEqual(failure['message'], 'google_search_page_unconfirmed')
            self.assertEqual(failure['result']['web_window_coverage']['missing_pages'], 10)
            self.assertEqual(len(failure['result']['document_versions']), 1)

            clock[0] = 1950.
            discovery.transport.last_serp_response['upstream_metadata']['organic_link_counts'] = {
                'observed': 0, 'saved': 0,
            }
            discovery._attempt.side_effect = None
            discovery._attempt.return_value = []
            fixture.tasks.append(incoming)
            for _ in range(9):
                with self.assertRaises(KeywordTaskDeferred):
                    runner.tick()
            self.assertTrue(runner.tick())
            self.assertEqual(fixture.completed[incoming['id']]['checkpoint']['high_watermark'], FIRST_UNTIL)
            self.assertEqual([call.args[2] for call in discovery._attempt.call_args_list],
                             [1, 2, 2, *range(2, 12)])
            self.assertEqual(len(fixture.submissions), 1)

    def test_web_query_version_discards_pages_from_the_old_date_operator_query(self):
        incoming = task('web-query-version')
        incoming['source_platform'] = 'google_search'
        parsed = KeywordTask.parse(incoming)
        discovery = web_discovery(1)
        discovery._attempt.return_value = [Mock(url='https://example.org/current',
            serp_fields={'title': 'Current', 'published_at': '2026-11-30T05:37:40Z'})]
        store = Mock()
        store.connect.return_value.__enter__ = Mock(return_value=Mock())
        store.connect.return_value.__exit__ = Mock(return_value=False)
        store.campaign.return_value = {'id': 'fixture-campaign'}
        state = {
            'campaign_id': 'fixture-campaign',
            'web_pages': {'fixtures:1': [{'link': 'https://example.org/stale'}]},
            'web_failures': {'fixtures:2': {'reason': 'google_http_403'}},
        }
        with patch('realtime.config.Config') as config, patch('realtime.campaign_store.CampaignStore', return_value=store), \
                patch('realtime.serp_store.SerpStore'), patch.object(serp_worker, 'make_discovery', return_value=discovery):
            config.return_value.google_web_max_pages = 11
            SourceScanner('google_search', Mock()).web(parsed, Mock(), set(), state, Mock())
        self.assertEqual(state['web_query_version'], 'plain-keyword-v2')
        self.assertEqual(discovery._attempt.call_count, 11)
        self.assertEqual(state['web_pages']['fixtures:1'][0]['link'], 'https://example.org/current')
        self.assertNotIn('web_failures', state)

    def test_web_page_retries_rate_limit_and_keeps_confirmed_pages(self):
        incoming = task('web-rate-limit')
        incoming['source_platform'] = 'google_search'
        parsed = KeywordTask.parse(incoming)
        discovery = web_discovery(1)
        calls = {}

        def attempt(provider, query, page):
            calls[page] = calls.get(page, 0) + 1
            if page == 2 and calls[page] == 1:
                raise GoogleBlocked('google_http_429', 429)
            return [Mock(url=f'https://example.org/{page}',
                         serp_fields={'title': str(page), 'published_at': '2026-11-30T05:37:40Z'})]

        discovery._attempt.side_effect = attempt
        store = Mock()
        store.connect.return_value.__enter__ = Mock(return_value=Mock())
        store.connect.return_value.__exit__ = Mock(return_value=False)
        store.campaign.return_value = {'id': 'fixture-campaign'}
        state = {'campaign_id': 'fixture-campaign'}
        clock = [1000.]
        wait = Mock(side_effect=lambda delay: clock.__setitem__(0, clock[0] + delay))
        with patch('realtime.config.Config') as config, patch('realtime.campaign_store.CampaignStore', return_value=store), \
                patch('realtime.serp_store.SerpStore'), patch.object(serp_worker, 'make_discovery', return_value=discovery), \
                patch('realtime.middle_keyword_sources.time.time', side_effect=lambda: clock[0]):
            config.return_value.google_web_max_pages = 11
            items = SourceScanner('google_search', Mock(), wait=wait).web(parsed, Mock(), set(), state, Mock())
        self.assertEqual(len(items), 11)
        self.assertEqual(calls[2], 2)
        self.assertEqual([call.args[0] for call in wait.call_args_list], [10] * 12)
        self.assertFalse(state['web_failures'])
        self.assertEqual(len(state['web_pages']), 11)

    def test_web_page_preserves_progress_and_stops_on_explicit_refusal(self):
        incoming = task('web-forbidden')
        incoming['source_platform'] = 'google_search'
        parsed = KeywordTask.parse(incoming)
        discovery = web_discovery(1)
        calls = {}

        def attempt(provider, query, page):
            calls[page] = calls.get(page, 0) + 1
            if page == 2:
                raise GoogleBlocked('google_consent', 403)
            return [Mock(url=f'https://example.org/{page}',
                         serp_fields={'title': str(page), 'published_at': '2026-11-30T05:37:40Z'})]

        discovery._attempt.side_effect = attempt
        store = Mock()
        store.connect.return_value.__enter__ = Mock(return_value=Mock())
        store.connect.return_value.__exit__ = Mock(return_value=False)
        store.campaign.return_value = {'id': 'fixture-campaign'}
        fixture = Fixture([incoming])
        fixture.platform = 'google_search'
        with patch('realtime.config.Config') as config, patch('realtime.campaign_store.CampaignStore', return_value=store), \
                patch('realtime.serp_store.SerpStore'), patch.object(serp_worker, 'make_discovery', return_value=discovery), \
                runtime(fixture) as (runner, _, _):
            config.return_value.google_web_max_pages = 11
            runner.fetch = SourceScanner('google_search', Mock(), wait=Mock())
            self.assertTrue(runner.tick())
            state = runner.journal.get(parsed.task_id)
        failure = fixture.failures[parsed.task_id]
        self.assertEqual(failure['message'], 'google_search_page_unconfirmed')
        self.assertFalse(failure['retry'])
        self.assertNotIn('checkpoint', state)
        self.assertEqual(failure['result']['search_snapshot']['failed_pages'],
                         [{'keyword': 'fixtures', 'page': 2, 'reason': 'google_consent'}])
        self.assertEqual(calls, {1: 1, 2: 1})
        self.assertEqual(state['web_failures']['fixtures:2']['attempts'], 1)
        self.assertEqual(state['web_pages']['fixtures:1'][0]['link'], 'https://example.org/1')
        self.assertNotIn('fixtures:2', state['web_pages'])

    def test_web_page_obeys_retry_after_beyond_default_delay(self):
        discovery = web_discovery(0, deadline=2000)
        discovery._attempt.side_effect = [GoogleBlocked('google_http_429', 429, retry_after=1275.5), []]
        clock = [1000.]
        wait = Mock(side_effect=lambda delay: clock.__setitem__(0, clock[0] + delay))
        with patch('realtime.middle_keyword_sources.time.time', side_effect=lambda: clock[0]):
            self.assertEqual(SourceScanner('google_search', Mock(), wait=wait).web_page(
                discovery, 'fixtures', 2, {}, 'fixtures:2', Mock(), Mock()), [])
        self.assertEqual(sum(call.args[0] for call in wait.call_args_list), 275.5)
        self.assertLessEqual(max(call.args[0] for call in wait.call_args_list), 10)

    def test_web_page_reuses_live_cooldown_for_consecutive_rate_limits(self):
        discovery = web_discovery(0, deadline=2000)
        discovery._attempt.side_effect = [
            GoogleBlocked('google_http_429', 429, retry_after=1010),
            GoogleBlocked('google_http_429', 429, retry_after=1140),
            [],
        ]
        clock = [1000.]
        attempt_times = []
        next_attempt = discovery._attempt.side_effect

        def attempt(*args):
            attempt_times.append(clock[0])
            outcome = next(next_attempt)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        discovery._attempt.side_effect = attempt
        wait = Mock(side_effect=lambda delay: clock.__setitem__(0, clock[0] + delay))
        with patch('realtime.middle_keyword_sources.time.time', side_effect=lambda: clock[0]):
            rows = SourceScanner('google_search', Mock(), wait=wait).web_page(
                discovery, 'fixtures', 2, {}, 'fixtures:2', Mock(), Mock())
        self.assertEqual(rows, [])
        self.assertEqual(attempt_times, [1000., 1120., 1360.])

    def test_web_403_reuses_continuous_page_backoff_and_preserves_completed_pages(self):
        discovery = web_discovery(0, deadline=2000)
        discovery._attempt.side_effect = [GoogleBlocked('google_http_403', 403), []]
        clock = [1000.]
        state = {'web_pages': {'fixtures:1': []}}
        pulse = Mock()
        wait = Mock(side_effect=lambda delay: clock.__setitem__(0, clock[0] + delay))
        with patch('realtime.middle_keyword_sources.time.time', side_effect=lambda: clock[0]):
            rows = SourceScanner('google_search', Mock(), wait=wait).web_page(
                discovery, 'fixtures', 2, state, 'fixtures:2', pulse, Mock())
        self.assertEqual(rows, [])
        self.assertEqual(clock[0], 1060.)
        self.assertEqual([call.args[2] for call in discovery._attempt.call_args_list], [2, 2])
        self.assertEqual(state['web_pages'], {'fixtures:1': []})
        self.assertFalse(state['web_failures'])
        self.assertGreater(pulse.call_count, 5)

    def test_web_403_attempts_are_bounded_and_save_the_next_retry_time(self):
        discovery = web_discovery(0, deadline=2000)
        discovery._attempt.side_effect = GoogleBlocked('google_http_403', 403)
        clock = [1000.]
        state = {}
        wait = Mock(side_effect=lambda delay: clock.__setitem__(0, clock[0] + delay))
        with patch('realtime.middle_keyword_sources.time.time', side_effect=lambda: clock[0]):
            with self.assertRaises(KeywordTaskError) as failure:
                SourceScanner('google_search', Mock(), wait=wait).web_page(
                    discovery, 'fixtures', 2, state, 'fixtures:2', Mock(), Mock())
        self.assertTrue(failure.exception.retry)
        self.assertEqual(discovery._attempt.call_count, 3)
        self.assertEqual(clock[0], 1180.)
        self.assertEqual(state['web_failures']['fixtures:2']['retry_at'], 1420.)
        self.assertEqual(state['web_failures']['fixtures:2']['request_failures'], 3)
        self.assertNotIn('refused', state['web_failures']['fixtures:2'])
        self.assertNotIn('checkpoint', state)

    def test_web_403_cooldown_and_backoff_survive_reopening_journal(self):
        discovery = web_discovery(0, deadline=1010)
        discovery._attempt.side_effect = GoogleBlocked('google_http_403', 403)
        clock = [1000.]
        wait = Mock(side_effect=lambda delay: clock.__setitem__(0, clock[0] + delay))
        scanner = SourceScanner('google_search', Mock(), wait=wait)
        with TemporaryDirectory() as directory, \
                patch('realtime.middle_keyword_sources.time.time', side_effect=lambda: clock[0]):
            path = Path(directory) / 'journal'
            with closing(sqlite3.connect(path)) as db:
                journal = Journal(db)
                state = {'task': task('web-403-restart'), 'web_pages': {'fixtures:1': []}}
                with self.assertRaises(KeywordTaskError) as failure:
                    scanner.web_page(discovery, 'fixtures', 2, state, 'fixtures:2', Mock(), journal.save)
                self.assertTrue(failure.exception.retry)
            with closing(sqlite3.connect(path)) as db:
                journal = Journal(db)
                state = journal.active()
                self.assertEqual(state['web_failures']['fixtures:2']['retry_at'], 1060.)
                discovery.live_collection_stop_at = 2000
                discovery._attempt.side_effect = [GoogleBlocked('google_http_403', 403), []]
                self.assertEqual(scanner.web_page(
                    discovery, 'fixtures', 2, state, 'fixtures:2', Mock(), journal.save), [])
                self.assertEqual(clock[0], 1180.)
                self.assertEqual(state['web_pages'], {'fixtures:1': []})

    def test_legacy_terminal_403_remains_terminal_without_resetting_task_state(self):
        discovery = web_discovery(0)
        state = {'web_failures': {'fixtures:11': {'reason': 'google_http_403', 'refused': True}}}
        with self.assertRaises(KeywordTaskError) as failure:
            SourceScanner('google_search', Mock()).web_page(
                discovery, 'fixtures', 11, state, 'fixtures:11', Mock(), Mock())
        self.assertFalse(failure.exception.retry)
        discovery._attempt.assert_not_called()

    def test_web_waits_for_shared_query_lease_and_reads_fresh_observations(self):
        discovery = web_discovery(0)
        discovery.singleflight_acquirer = Mock(side_effect=[None, 'lease'])
        discovery.singleflight_releaser = Mock()
        discovery.cache_get = Mock()
        discovery.cache_put = Mock()
        discovery._attempt.return_value = []
        clock = [1000.]
        wait = Mock(side_effect=lambda delay: clock.__setitem__(0, clock[0] + delay))
        with patch('realtime.middle_keyword_sources.time.time', side_effect=lambda: clock[0]):
            rows = SourceScanner('google_search', Mock(), wait=wait).web_page(
                discovery, 'fixtures', 2, {}, 'fixtures:2', Mock(), Mock())
        self.assertEqual(rows, [])
        wait.assert_called_once_with(3)
        self.assertEqual(discovery.singleflight_acquirer.call_count, 2)
        key = discovery.singleflight_acquirer.call_args.args[0]
        discovery.singleflight_releaser.assert_called_once_with(key, 'lease')
        discovery._attempt.assert_called_once_with('openserp', 'fixtures', 2)
        discovery.cache_get.assert_not_called()
        discovery.cache_put.assert_not_called()

    def test_web_waits_for_shared_admission(self):
        for reason in ('google_proxy_unavailable', 'google_web_circuit_open'):
            with self.subTest(reason=reason):
                discovery = web_discovery(0, deadline=1600)
                deferred = GoogleBlocked(reason)
                if reason == 'google_proxy_unavailable':
                    discovery._thread_state.proxy_wait_seconds = 300
                else:
                    deferred.retry_after_seconds = 300
                discovery._attempt.side_effect = [deferred, []]
                clock = [1000.]
                wait = Mock(side_effect=lambda delay: clock.__setitem__(0, clock[0] + delay))
                state = {}
                with patch('realtime.middle_keyword_sources.time.time', side_effect=lambda: clock[0]):
                    rows = SourceScanner('google_search', Mock(), wait=wait).web_page(
                        discovery, 'fixtures', 1, state, 'fixtures:1', Mock(), Mock())
                self.assertEqual(rows, [])
                self.assertEqual(clock[0], 1300.)
                self.assertEqual(discovery._attempt.call_count, 2)
                self.assertFalse(state['web_failures'])

    def test_web_retains_shared_admission_wait_beyond_scan_budget(self):
        discovery = web_discovery(0, deadline=1100)
        deferred = GoogleBlocked('google_provider_cooling')
        deferred.retry_after_seconds = 300
        discovery._attempt.side_effect = [deferred, []]
        clock = [1000.]
        wait = Mock(side_effect=lambda delay: clock.__setitem__(0, clock[0] + delay))
        state = {}
        with patch('realtime.middle_keyword_sources.time.time', side_effect=lambda: clock[0]):
            with self.assertRaises(KeywordTaskError) as failure:
                SourceScanner('google_search', Mock(), wait=wait).web_page(
                    discovery, 'fixtures', 1, state, 'fixtures:1', Mock(), Mock())
        self.assertTrue(failure.exception.retry)
        self.assertEqual(state['web_failures']['fixtures:1']['retry_at'], 1300.)
        discovery._attempt.assert_called_once()
        wait.assert_not_called()

    def test_web_capacity_waits_do_not_exhaust_request_retries(self):
        discovery = web_discovery(0, deadline=2000)
        deferred = GoogleBlocked('google_web_rate_wait')
        deferred.retry_after_seconds = 100
        discovery._attempt.side_effect = [deferred, deferred, deferred, []]
        clock = [1000.]
        pulse = Mock()
        wait = Mock(side_effect=lambda delay: clock.__setitem__(0, clock[0] + delay))
        with patch('realtime.middle_keyword_sources.time.time', side_effect=lambda: clock[0]):
            rows = SourceScanner('google_search', Mock(), wait=wait).web_page(
                discovery, 'fixtures', 1, {}, 'fixtures:1', pulse, Mock())
        self.assertEqual(rows, [])
        self.assertEqual(clock[0], 1300.)
        self.assertEqual(discovery._attempt.call_count, 4)
        self.assertGreater(pulse.call_count, 30)

    def test_web_proxy_failure_switches_egress_for_same_missing_page(self):
        for reason in ('openserp_proxy_connect', 'openserp_proxy_auth', 'openserp_proxy_timeout'):
            with self.subTest(reason=reason), TemporaryDirectory() as directory:
                pool = ProxyPool(Config(proxy_cache_dir=Path(directory)))
                proxies = [ProxyRecord(host, 1080, 'socks5', last_checked=now().isoformat())
                           for host in ('192.0.2.1', '192.0.2.2')]
                pool.cache.publish('private', proxies, None)
                pool.mark_success(proxies[0].key, 'www.google.com')
                discovery = SearchDiscovery(providers=('openserp',), proxy_pool=pool, proxy_profile='private')
                discovery.live_collection_stop_at = 2000
                discovery.refresh_web_pages = range(1, 12)
                discovery.live_web_reserver = Mock(return_value=(True, 0))
                discovery.transport = Mock(require_locale_evidence=False, openserp_request_timeout_seconds=60,
                                           last_evidence={}, last_serp_response={
                    'upstream_metadata': {'organic_link_counts': {'observed': 0, 'saved': 0}},
                })
                discovery.transport.fetch.side_effect = [GoogleBlocked(reason), []]
                state = {'web_pages': {'fixtures:1': []}}
                wait = Mock()
                scanner = SourceScanner('google_search', Mock(), wait=wait, defer_waits=True)
                with patch('realtime.middle_keyword_sources.time.time', return_value=1000):
                    rows = scanner.web_page(discovery, 'fixtures', 2, state, 'fixtures:2', Mock(), Mock())
                self.assertEqual(rows, [])
                self.assertEqual(state['web_pages'], {'fixtures:1': []})
                self.assertFalse(state['web_failures'])
                self.assertEqual([call.args[2] for call in discovery.transport.fetch.call_args_list], [2, 2])
                self.assertEqual([call.kwargs['proxy_key'] for call in discovery.transport.fetch.call_args_list],
                                 [proxy.key for proxy in proxies])
                self.assertEqual(discovery.live_web_reserver.call_count, 2)
                wait.assert_not_called()

    def test_web_proxy_auth_retries_remain_bounded(self):
        discovery = web_discovery(0, deadline=2000)
        discovery.proxy_profile = 'private'
        discovery.proxy_pool = Mock()
        discovery._attempt.side_effect = GoogleBlocked('openserp_proxy_auth')
        state = {}
        scanner = SourceScanner('google_search', Mock(), defer_waits=True)
        with patch('realtime.middle_keyword_sources.time.time', return_value=1000), \
                self.assertRaises(KeywordTaskError):
            scanner.web_page(discovery, 'fixtures', 2, state, 'fixtures:2', Mock(), Mock())
        self.assertEqual(discovery._attempt.call_count, 3)
        self.assertEqual(state['web_failures']['fixtures:2']['request_failures'], 3)
        self.assertEqual(state['web_failures']['fixtures:2']['retry_at'], 1240.)

    def test_web_transport_recovery_uses_existing_frontier_backoff(self):
        discovery = web_discovery(0, deadline=2000)
        discovery._attempt.side_effect = [GoogleBlocked('google_timeout'), []]
        clock = [1000.]
        wait = Mock(side_effect=lambda delay: clock.__setitem__(0, clock[0] + delay))
        with patch('realtime.middle_keyword_sources.time.time', side_effect=lambda: clock[0]):
            self.assertEqual(SourceScanner('google_search', Mock(), wait=wait).web_page(
                discovery, 'fixtures', 2, {}, 'fixtures:2', Mock(), Mock()), [])
        self.assertEqual(clock[0], 1060.)
        self.assertEqual(discovery._attempt.call_count, 2)

    def test_web_transport_backoff_survives_reopening_journal(self):
        discovery = web_discovery(0, deadline=1010)
        discovery._attempt.side_effect = GoogleBlocked('google_timeout')
        clock = [1000.]
        wait = Mock(side_effect=lambda delay: clock.__setitem__(0, clock[0] + delay))
        scanner = SourceScanner('google_search', Mock(), wait=wait)
        with TemporaryDirectory() as directory, \
                patch('realtime.middle_keyword_sources.time.time', side_effect=lambda: clock[0]):
            path = Path(directory) / 'journal'
            with closing(sqlite3.connect(path)) as db:
                journal = Journal(db)
                state = {'task': task('transport-restart')}
                with self.assertRaises(KeywordTaskError):
                    scanner.web_page(discovery, 'fixtures', 2, state, 'fixtures:2', Mock(), journal.save)
            with closing(sqlite3.connect(path)) as db:
                journal = Journal(db)
                state = journal.active()
                self.assertEqual(state['web_failures']['fixtures:2']['retry_at'], 1060.)
                self.assertEqual(state['web_failures']['fixtures:2']['request_failures'], 1)
                discovery.live_collection_stop_at = 2000
                discovery._attempt.side_effect = [GoogleBlocked('google_timeout'), []]
                self.assertEqual(scanner.web_page(
                    discovery, 'fixtures', 2, state, 'fixtures:2', Mock(), journal.save), [])
                self.assertEqual(clock[0], 1180.)
                self.assertFalse(state['web_failures'])

    def test_web_rate_limit_cooldown_survives_reopening_journal(self):
        discovery = web_discovery(0, deadline=1100)
        discovery._attempt.side_effect = GoogleBlocked('google_http_429', 429, retry_after=1010)
        clock = [1000.]
        wait = Mock(side_effect=lambda delay: clock.__setitem__(0, clock[0] + delay))
        scanner = SourceScanner('google_search', Mock(), wait=wait)
        with TemporaryDirectory() as directory, \
                patch('realtime.middle_keyword_sources.time.time', side_effect=lambda: clock[0]):
            journal_path = Path(directory) / 'journal'
            db = sqlite3.connect(journal_path)
            journal = Journal(db)
            state = {'task': task('web-rate-restart')}
            with self.assertRaises(KeywordTaskError):
                scanner.web_page(discovery, 'fixtures', 2, state, 'fixtures:2', Mock(), journal.save)
            db.close()
            reopened = sqlite3.connect(journal_path)
            try:
                journal = Journal(reopened)
                state = journal.active()
                self.assertEqual(state['web_failures']['fixtures:2']['rate_limits'], 1)
                self.assertEqual(state['web_failures']['fixtures:2']['retry_at'], 1120)
                discovery.live_collection_stop_at = 2000
                discovery._attempt.side_effect = [GoogleBlocked('google_http_429', 429, retry_after=1130), []]
                self.assertEqual(scanner.web_page(
                    discovery, 'fixtures', 2, state, 'fixtures:2', Mock(), journal.save), [])
                self.assertEqual(clock[0], 1360)
                self.assertNotIn('fixtures:2', state['web_failures'])
            finally:
                reopened.close()
        self.assertEqual(discovery._attempt.call_count, 3)

    def test_web_scan_budget_expired_during_heartbeat_does_not_search(self):
        discovery = web_discovery(0, deadline=1100)
        clock = [1000.]
        pulse = Mock(side_effect=lambda: clock.__setitem__(0, 1100.))
        with patch('realtime.middle_keyword_sources.time.time', side_effect=lambda: clock[0]):
            with self.assertRaises(KeywordTaskError) as failure:
                SourceScanner('google_search', Mock()).web_page(
                    discovery, 'fixtures', 2, {}, 'fixtures:2', pulse, Mock())
        self.assertTrue(failure.exception.retry)
        discovery._attempt.assert_not_called()

    def test_web_captcha_is_not_retried_as_rate_limit(self):
        discovery = web_discovery(0, deadline=2000)
        challenge = GoogleBlocked('google_http_429', 429, captcha=True, retry_after=1300)
        discovery._attempt.side_effect = [challenge, challenge]
        clock = [1000.]
        state = {}
        wait = Mock(side_effect=lambda delay: clock.__setitem__(0, clock[0] + delay))
        scanner = SourceScanner('google_search', Mock(), wait=wait)
        with patch('realtime.middle_keyword_sources.time.time', side_effect=lambda: clock[0]):
            with self.assertRaises(KeywordTaskError) as failure:
                scanner.web_page(discovery, 'fixtures', 2, state, 'fixtures:2', Mock(), Mock())
        self.assertTrue(failure.exception.retry)
        self.assertEqual(clock[0], 1300.)
        self.assertEqual(state['web_failures']['fixtures:2']['reason'], 'google_captcha')
        self.assertNotIn('refused', state['web_failures']['fixtures:2'])
        self.assertEqual(state['web_failures']['fixtures:2']['retry_at'], 1420.)
        self.assertNotIn('rate_limits', state['web_failures']['fixtures:2'])
        self.assertEqual(discovery._attempt.call_count, 2)

    def test_web_block_keeps_server_wait_beyond_the_scan_budget(self):
        for reason in ('google_captcha', 'google_http_403'):
            with self.subTest(reason=reason):
                discovery = web_discovery(0, deadline=1100)
                discovery._attempt.side_effect = GoogleBlocked(reason, retry_after=4600)
                state = {}
                wait = Mock()
                scanner = SourceScanner('google_search', Mock(), wait=wait, defer_waits=True)
                with patch('realtime.middle_keyword_sources.time.time', return_value=1000):
                    with self.assertRaises(KeywordTaskError) as failure:
                        scanner.web_page(discovery, 'fixtures', 2, state, 'fixtures:2', Mock(), Mock())
                self.assertTrue(failure.exception.retry)
                self.assertEqual(state['web_failures']['fixtures:2']['retry_at'], 4600)
                discovery._attempt.assert_called_once()
                wait.assert_not_called()

    def test_web_reclaimed_task_waits_for_long_retry_after_without_an_empty_attempt(self):
        for reason in ('google_http_403', 'google_http_429'):
            with self.subTest(reason=reason):
                incoming = dict(task('web-reclaimed-server-wait'), source_platform='google_search')
                fixture = Fixture([incoming])
                fixture.platform = 'google_search'
                discovery = web_discovery(0)
                discovery._attempt.side_effect = [[], GoogleBlocked(reason, retry_after=4600), *([[]] * 10)]
                store = Mock()
                store.connect.return_value.__enter__ = Mock(return_value=Mock())
                store.connect.return_value.__exit__ = Mock(return_value=False)
                store.campaign.return_value = {'id': 'fixture-campaign'}
                clock = [1000.]
                with patch('realtime.config.Config') as config, \
                        patch('realtime.campaign_store.CampaignStore', return_value=store), \
                        patch('realtime.serp_store.SerpStore'), \
                        patch.object(serp_worker, 'make_discovery', return_value=discovery), \
                        patch('realtime.middle_keyword_sources.time.time', side_effect=lambda: clock[0]), \
                        runtime(fixture) as (runner, journal_path, _):
                    config.return_value.google_web_max_pages = 11
                    runner.fetch = SourceScanner('google_search', Mock(), defer_waits=True)
                    with self.assertRaises(KeywordTaskDeferred):
                        runner.tick()
                    self.assertTrue(runner.tick())
                    self.assertTrue(fixture.failures[incoming['id']]['retry'])
                    fixture.tasks.append(incoming)
                    clock[0] = 1010.
                    with self.assertRaises(KeywordTaskDeferred) as waiting:
                        runner.tick()
                    self.assertEqual(waiting.exception.retry_at, 4600)
                    runner.journal.db.close()
                    runner.journal = Journal(sqlite3.connect(journal_path))
                    clock[0] = 4599.
                    with self.assertRaises(KeywordTaskDeferred):
                        runner.tick()
                    self.assertEqual(discovery._attempt.call_count, 2)
                    clock[0] = 4600.
                    for _ in range(9):
                        with self.assertRaises(KeywordTaskDeferred):
                            runner.tick()
                    self.assertTrue(runner.tick())
                    self.assertIn(incoming['id'], fixture.completed)
                    self.assertEqual(fixture.calls.count('/v1/collection/tasks/' + incoming['id'] + '/fail'), 1)
                    self.assertEqual([call.args[2] for call in discovery._attempt.call_args_list],
                                     [1, 2, *range(2, 12)])

    def test_web_resumes_from_captcha_cooldown_after_restart(self):
        from realtime.middle_keyword_runtime import LeaseLost
        incoming = dict(task('web-captcha-restart'), source_platform='google_search')
        parsed = KeywordTask.parse(incoming)
        discovery = web_discovery(0)
        discovery._attempt.side_effect = [[], GoogleBlocked('google_captcha', captcha=True),
                                         [], [], [], GoogleBlocked('google_captcha', captcha=True), *([[]] * 7)]
        store = Mock()
        store.connect.return_value.__enter__ = Mock(return_value=Mock())
        store.connect.return_value.__exit__ = Mock(return_value=False)
        store.campaign.return_value = {'id': 'fixture-campaign'}
        clock = [1000.]
        pulse = Mock()

        def wait(delay):
            clock[0] += delay
            pulse.side_effect = LeaseLost()

        with patch('realtime.config.Config') as config, patch('realtime.campaign_store.CampaignStore', return_value=store), \
                patch('realtime.serp_store.SerpStore'), patch.object(serp_worker, 'make_discovery', return_value=discovery), \
                patch('realtime.middle_keyword_sources.time.time', side_effect=lambda: clock[0]), TemporaryDirectory() as directory:
            config.return_value.google_web_max_pages = 11
            path = Path(directory) / 'journal'
            db = sqlite3.connect(path)
            journal = Journal(db)
            scanner = SourceScanner('google_search', Mock(), wait=wait)
            state = {'task': incoming}
            try:
                with self.assertRaises(LeaseLost):
                    scanner.web(parsed, pulse, set(), state, journal.save)
            finally:
                db.close()
            db = sqlite3.connect(path)
            try:
                journal = Journal(db)
                state = journal.active()
                self.assertEqual(list(state['web_pages']), ['fixtures:1'])
                self.assertEqual(state['web_failures']['fixtures:2']['retry_at'], 1060.)
                self.assertNotIn('checkpoint', state)
                self.assertEqual(discovery._attempt.call_count, 2)
                pulse.side_effect = None
                scanner = SourceScanner('google_search', Mock(), wait=lambda delay: clock.__setitem__(0, clock[0] + delay))
                self.assertEqual(scanner.web(parsed, pulse, set(), state, journal.save), [])
                self.assertEqual(clock[0], 1120.)
                self.assertEqual(len(state['web_pages']), 11)
                self.assertEqual([call.args[2] for call in discovery._attempt.call_args_list],
                                 [1, 2, 2, 3, 4, 5, *range(5, 12)])
                self.assertEqual(set(state['web_captcha_recoveries']), {'fixtures:2', 'fixtures:5'})
            finally:
                db.close()

    def test_web_captcha_recovery_is_scoped_to_each_page(self):
        discovery = web_discovery(0, deadline=2000)
        challenge = GoogleBlocked('google_captcha', captcha=True)
        discovery._attempt.side_effect = [challenge, [], challenge, []]
        clock = [1000.]
        state = {}
        wait = Mock(side_effect=lambda delay: clock.__setitem__(0, clock[0] + delay))
        scanner = SourceScanner('google_search', Mock(), wait=wait)
        with patch('realtime.middle_keyword_sources.time.time', side_effect=lambda: clock[0]):
            self.assertEqual(scanner.web_page(discovery, 'fixtures', 3, state, 'fixtures:3', Mock(), Mock()), [])
            self.assertEqual(scanner.web_page(discovery, 'fixtures', 5, state, 'fixtures:5', Mock(), Mock()), [])
        self.assertEqual(clock[0], 1120.)
        self.assertEqual(set(state['web_captcha_recoveries']), {'fixtures:3', 'fixtures:5'})
        self.assertEqual([call.args[2] for call in discovery._attempt.call_args_list], [3, 3, 5, 5])

    def test_web_captcha_recovery_migrates_legacy_page_without_blocking_other_pages(self):
        discovery = web_discovery(0, deadline=2000)
        discovery._attempt.side_effect = [GoogleBlocked('google_captcha', captcha=True), []]
        clock = [1000.]
        state = {'web_captcha_recovery': 'fixtures:3'}
        wait = Mock(side_effect=lambda delay: clock.__setitem__(0, clock[0] + delay))
        with patch('realtime.middle_keyword_sources.time.time', side_effect=lambda: clock[0]):
            self.assertEqual(SourceScanner('google_search', Mock(), wait=wait).web_page(
                discovery, 'fixtures', 5, state, 'fixtures:5', Mock(), Mock()), [])
        self.assertEqual(clock[0], 1060.)
        self.assertEqual(set(state['web_captcha_recoveries']), {'fixtures:3', 'fixtures:5'})

    def test_web_captcha_total_recovery_limit_does_not_issue_an_extra_request(self):
        discovery = web_discovery(0, deadline=2000)
        discovery._attempt.side_effect = GoogleBlocked('google_captcha', captcha=True)
        state = {'web_captcha_recoveries': {f'other:{page}': 1 for page in range(1, 12)}}
        wait = Mock(side_effect=AssertionError('must not wait beyond the recovery limit'))
        with patch('realtime.middle_keyword_sources.time.time', return_value=1000):
            with self.assertRaises(KeywordTaskError) as failure:
                SourceScanner('google_search', Mock(), wait=wait).web_page(
                    discovery, 'fixtures', 1, state, 'fixtures:1', Mock(), Mock())
        self.assertTrue(failure.exception.retry)
        self.assertNotIn('refused', state['web_failures']['fixtures:1'])
        self.assertEqual(state['web_failures']['fixtures:1']['retry_at'], 1060.)
        discovery._attempt.assert_called_once()
        wait.assert_not_called()
        discovery._attempt.side_effect = [[]]
        discovery.live_collection_stop_at = 4000.
        with patch('realtime.middle_keyword_sources.time.time', return_value=1060):
            self.assertEqual(SourceScanner('google_search', Mock(), defer_waits=True).web_page(
                discovery, 'fixtures', 1, state, 'fixtures:1', Mock(), Mock()), [])
        self.assertEqual(discovery._attempt.call_count, 2)

    def test_web_reclaimed_captcha_keeps_cooldown_and_confirmed_pages(self):
        from realtime.middle_keyword import KeywordTaskDeferred
        challenge = GoogleBlocked('google_captcha', captcha=True)
        discovery = web_discovery(0, deadline=2000)
        discovery._attempt.side_effect = [challenge, challenge, []]
        clock = [1000.]
        incoming = dict(task('web-retryable-captcha'), source_platform='google_search')
        state = {'task': incoming, 'web_pages': {'fixtures:1': []}}
        wait = lambda delay: clock.__setitem__(0, clock[0] + delay)
        with TemporaryDirectory() as directory, \
                patch('realtime.middle_keyword_sources.time.time', side_effect=lambda: clock[0]):
            path = Path(directory) / 'journal'
            with closing(sqlite3.connect(path)) as database:
                journal = Journal(database)
                with self.assertRaises(KeywordTaskError) as failure:
                    SourceScanner('google_search', Mock(), wait=wait).web_page(
                        discovery, 'fixtures', 2, state, 'fixtures:2', Mock(), journal.save)
                self.assertTrue(failure.exception.retry)
                journal.save(state, 'released')
            with closing(sqlite3.connect(path)) as database:
                journal = Journal(database)
                resumed = journal.get(incoming['id'])
                scanner = SourceScanner('google_search', Mock(), defer_waits=True)
                discovery.live_collection_stop_at = 5500.
                clock[0] = 1100.
                with self.assertRaises(KeywordTaskDeferred) as deferred:
                    scanner.web_page(discovery, 'fixtures', 2, resumed, 'fixtures:2', Mock(), journal.save)
                self.assertEqual(deferred.exception.retry_at, 1180.)
                self.assertEqual(discovery._attempt.call_count, 2)
                clock[0] = 1180.
                self.assertEqual(scanner.web_page(discovery, 'fixtures', 2, resumed,
                                                 'fixtures:2', Mock(), journal.save), [])
                self.assertEqual(discovery._attempt.call_count, 3)
                self.assertEqual(resumed['web_pages'], {'fixtures:1': []})
                self.assertNotIn('fixtures:2', resumed['web_failures'])
                self.assertNotIn('checkpoint', resumed)

    def test_cooperative_web_page_waits_again_after_a_second_captcha(self):
        discovery = web_discovery(0, deadline=1500)
        challenge = GoogleBlocked('google_captcha', captcha=True)
        second_challenge = GoogleBlocked('google_captcha', captcha=True, retry_after=1210)
        clock = [1000.]
        scanner = SourceScanner('google_search', Mock(), defer_waits=True)
        state = {'web_pages': {f'fixtures:{page}': [] for page in range(1, 8)}}
        for final_response in ([], challenge):
            with self.subTest(exhausted=bool(final_response)):
                clock[0] = 1000.
                discovery._attempt.reset_mock(side_effect=True)
                discovery._attempt.side_effect = [challenge, second_challenge, final_response]
                discovery.live_collection_stop_at = 1500
                current = json.loads(json.dumps(state))
                with patch('realtime.middle_keyword_sources.time.time', side_effect=lambda: clock[0]):
                    for retry_at in (1060., 1210.):
                        with self.assertRaises(KeywordTaskDeferred) as deferred:
                            scanner.web_page(discovery, 'fixtures', 8, current, 'fixtures:8', Mock(), Mock())
                        self.assertEqual(deferred.exception.retry_at, retry_at)
                        self.assertEqual(discovery.live_collection_stop_at, 1560)
                        current = json.loads(json.dumps(current))
                        clock[0] = retry_at - 1
                        call_count = discovery._attempt.call_count
                        with self.assertRaises(KeywordTaskDeferred):
                            scanner.web_page(discovery, 'fixtures', 8, current, 'fixtures:8', Mock(), Mock())
                        self.assertEqual(discovery._attempt.call_count, call_count)
                        clock[0] = retry_at
                    if final_response:
                        with self.assertRaises(KeywordTaskError) as failure:
                            scanner.web_page(discovery, 'fixtures', 8, current, 'fixtures:8', Mock(), Mock())
                        self.assertTrue(failure.exception.retry)
                        self.assertEqual(current['web_failures']['fixtures:8']['retry_at'], 1450.)
                    else:
                        self.assertEqual(scanner.web_page(
                            discovery, 'fixtures', 8, current, 'fixtures:8', Mock(), Mock()), [])
                        self.assertNotIn('fixtures:8', current['web_failures'])
                self.assertEqual([call.args[2] for call in discovery._attempt.call_args_list], [8, 8, 8])
                self.assertEqual(current['web_pages'], state['web_pages'])

    def test_web_does_not_repeat_persisted_refusal_after_reopening_journal(self):
        incoming = task('web-refusal-restart')
        incoming['source_platform'] = 'google_search'
        discovery = web_discovery(0)
        discovery._attempt.side_effect = GoogleBlocked('google_consent', 403)
        with TemporaryDirectory() as directory:
            path = Path(directory) / 'journal'
            db = sqlite3.connect(path)
            journal = Journal(db)
            state = {'task': incoming, 'web_pages': {'fixtures:1': []}}
            scanner = SourceScanner('google_search', Mock())
            with self.assertRaises(KeywordTaskError) as first:
                scanner.web_page(discovery, 'fixtures', 2, state, 'fixtures:2', Mock(), journal.save)
            self.assertFalse(first.exception.retry)
            db.close()
            reopened = sqlite3.connect(path)
            try:
                saved = Journal(reopened).active()
                with self.assertRaises(KeywordTaskError) as second:
                    scanner.web_page(discovery, 'fixtures', 2, saved, 'fixtures:2', Mock(), Mock())
                self.assertFalse(second.exception.retry)
                self.assertEqual(saved['web_pages'], {'fixtures:1': []})
            finally:
                reopened.close()
        discovery._attempt.assert_called_once_with('openserp', 'fixtures', 2)

    def test_web_rate_limit_wait_stops_promptly_if_the_lease_is_lost(self):
        from realtime.middle_keyword_runtime import LeaseLost
        discovery = web_discovery(0, deadline=2000)
        discovery._attempt.side_effect = GoogleBlocked('google_http_429', 429, retry_after=1300)
        clock = [1000.]
        wait = Mock(side_effect=lambda delay: clock.__setitem__(0, clock[0] + delay))
        pulse = Mock(side_effect=[None, None, LeaseLost()])
        scanner = SourceScanner('google_search', Mock(), wait=wait)
        state = {}
        with patch('realtime.middle_keyword_sources.time.time', side_effect=lambda: clock[0]):
            with self.assertRaises(LeaseLost):
                scanner.web_page(discovery, 'fixtures', 2, state, 'fixtures:2', pulse, Mock())
        wait.assert_called_once_with(10)
        self.assertEqual(state['web_failures']['fixtures:2']['retry_at'], 1300)
        discovery._attempt.assert_called_once_with('openserp', 'fixtures', 2)

    def test_web_page_keeps_retry_after_when_it_outlasts_the_scan(self):
        discovery = web_discovery(0, deadline=1100)
        discovery._attempt.side_effect = GoogleBlocked('google_http_429', 429, retry_after=1275.5)
        wait, state = Mock(), {}
        scanner = SourceScanner('google_search', Mock(), wait=wait)
        with patch('realtime.middle_keyword_sources.time.time', return_value=1000):
            for _ in range(2):
                with self.assertRaisesRegex(KeywordTaskError, 'google_search_page_unconfirmed'):
                    scanner.web_page(discovery, 'fixtures', 2, state, 'fixtures:2', Mock(), Mock())
        self.assertEqual(state['web_failures']['fixtures:2']['retry_at'], 1275.5)
        discovery._attempt.assert_called_once_with('openserp', 'fixtures', 2)
        wait.assert_not_called()

    def test_web_page_distinguishes_empty_from_partial_or_dropped_results(self):
        for metadata, fails in (
            ({'partial': False, 'organic_link_counts': {'observed': 0, 'saved': 0}}, False),
            ({'partial': True, 'organic_link_counts': {'observed': 0, 'saved': 0}}, True),
            ({'partial': False, 'organic_link_counts': {'observed': 1, 'saved': 0}}, True),
            ({}, True),
        ):
            with self.subTest(metadata=metadata):
                discovery = web_discovery(0)
                discovery.transport.last_serp_response = {'upstream_metadata': metadata}
                discovery._attempt.return_value = []
                state = {}
                scanner = SourceScanner('google_search', Mock())
                if fails:
                    with self.assertRaisesRegex(KeywordTaskError, 'google_search_page_unconfirmed'):
                        scanner.web_page(discovery, 'fixtures', 2, state, 'fixtures:2', Mock(), Mock())
                    self.assertEqual(state['web_failures']['fixtures:2']['reason'], 'openserp_incomplete_page')
                else:
                    self.assertEqual(scanner.web_page(discovery, 'fixtures', 2, state, 'fixtures:2', Mock(), Mock()), [])

    def test_web_page_keeps_all_eight_observations_with_only_seven_targets(self):
        discovery = web_discovery(8)
        response = discovery.transport.last_serp_response
        response['upstream_metadata']['organic_link_counts']['saved'] = 7
        response['search_observations'] = [
            dict(position=rank, title=f'Result {rank}', snippet='Observed', page=1,
                 observed_url=f'https://www.google.com/goto?token={rank}',
                 target_url=f'https://example.org/{rank}' if rank < 8 else None,
                 resolution_status='resolved' if rank < 8 else 'unresolved')
            for rank in range(1, 9)
        ]
        discovery._attempt.return_value = [
            Mock(url=row['target_url'], serp_fields={'title': row['title']})
            for row in response['search_observations'] if row['target_url']
        ]
        rows = SourceScanner('google_search', Mock()).web_page(
            discovery, 'fixtures', 1, {}, 'fixtures:1', Mock(), Mock())
        self.assertEqual(rows, response['search_observations'])
        self.assertIsNone(rows[-1]['target_url'])

    def test_web_unknown_publication_reports_snapshot_and_ingests_only_verified_rows(self):
        incoming = task('web-publication', max_items=1)
        incoming['source_platform'] = 'google_search'
        verified = Mock(url='https://example.org/dated', serp_fields={'title': 'Dated', 'published_at': '2026-11-30T05:37:40Z'})
        unknown = Mock(url='https://example.org/undated',
                       serp_fields={'title': 'Undated', 'date': '2026-11-30T05:37:40Z'})
        discovery = web_discovery(2)
        discovery._attempt.return_value = [verified, unknown]
        store = Mock()
        store.connect.return_value.__enter__ = Mock(return_value=Mock())
        store.connect.return_value.__exit__ = Mock(return_value=False)
        store.campaign.return_value = {'id': 'fixture-campaign'}
        fixture = Fixture([incoming])
        fixture.platform = 'google_search'
        publication_reader = Mock(return_value=None)
        with patch('realtime.config.Config') as config, patch('realtime.campaign_store.CampaignStore', return_value=store), \
                patch('realtime.serp_store.SerpStore'), patch.object(serp_worker, 'make_discovery', return_value=discovery), \
                patch('realtime.middle_keyword_sources.PublicationReader', return_value=publication_reader), \
                runtime(fixture) as (runner, _, _):
            config.return_value.google_web_max_pages = 11
            runner.fetch = SourceScanner('google_search', Mock())
            self.assertTrue(runner.tick())
            self.assertNotIn('checkpoint', runner.journal.get(incoming['id']))
            self.assertEqual(fixture.failures[incoming['id']]['message'], 'google_search_publication_unknown')
            self.assertEqual(fixture.completed, {})
            recovered = '2026-11-30T05:37:30Z'
            publication_reader.return_value = recovered, 'publisher_article_jsonld'
            fixture.tasks.append(incoming)
            self.assertTrue(runner.tick())
            completed = fixture.completed[incoming['id']]
            self.assertEqual(completed['checkpoint']['high_watermark'], FIRST_SINCE)
            self.assertEqual(completed['collected_count'], 1)
            self.assertEqual(len(runner.journal.get(incoming['id'])['pending_items']), 1)
            self.assertEqual(discovery._attempt.call_count, 11)
        self.assertEqual([row['content']['source_url'] for row in fixture.submissions], ['https://example.org/dated'])
        result = fixture.failures[incoming['id']]['result']
        self.assertEqual(len(result['document_ids']), 1)
        self.assertEqual(result['search_snapshot']['status'], 'complete')
        self.assertEqual(result['search_snapshot']['observed_count'], 22)
        self.assertEqual(len(result['search_snapshot']['pages']), 11)

    def test_web_publication_uses_publisher_dates_and_reuses_them_after_restart(self):
        link = 'https://example.org/news'
        date = '2026-11-30T13:37:15.123456789+08:00'
        body = f'''<html><head><link rel="canonical" href="/edition">
            <script type="application/ld+json">{{"@graph":[
                {{"@type":"NewsArticle","url":"/edition","datePublished":"{date}"}},
                {{"@type":"NewsArticle","url":"/other","datePublished":"2026-11-30T14:00:00Z"}}
            ]}}</script></head><body><time>Today</time></body></html>'''
        observed = publication_metadata(body, link)
        self.assertEqual(observed, (date, 'publisher_article_jsonld'))
        conflicting = body.replace('</head>',
                                   '<meta property="article:published_time" content="2026-11-30T05:37:12Z"></head>')
        self.assertIsNone(publication_metadata(conflicting, link))
        self.assertIsNone(publication_metadata('<body><time datetime="' + date + '">Today</time></body>', link))
        original = {'test': [{'link': link, 'date': '2026-11-30T05:30:00Z'}]}
        state = {}
        with patch('realtime.middle_keyword_sources.PublicationReader', return_value=Mock(return_value=observed)) as reader:
            first = dict(original)
            SourceScanner.web_publications(first, state, Mock(), Mock())
            after_restart = dict(original)
            SourceScanner.web_publications(after_restart, json.loads(json.dumps(state)), Mock(), Mock())
        self.assertEqual(first, after_restart)
        self.assertEqual(first['test'][0]['date'], date)
        self.assertEqual(reader.return_value.call_count, 1)

    def test_web_completes_with_provably_old_day_only_results_still_in_snapshot(self):
        incoming = dict(task('web-old-publication-day', max_items=3), source_platform='google_search')
        verified = Mock(url='https://example.org/dated',
                        serp_fields={'title': 'Dated', 'published_at': '2026-11-30T05:37:40Z'})
        old = Mock(url='https://example.org/old', serp_fields={'title': 'Older result'})
        discovery = web_discovery(2)
        discovery._attempt.return_value = [verified, old]
        store = Mock()
        store.connect.return_value.__enter__ = Mock(return_value=Mock())
        store.connect.return_value.__exit__ = Mock(return_value=False)
        store.campaign.return_value = {'id': 'fixture-campaign'}
        fixture = Fixture([incoming])
        fixture.platform = 'google_search'
        reader = Mock(return_value=('2025-11-20', 'publisher_article_published_time'))
        with patch('realtime.config.Config') as config, patch('realtime.campaign_store.CampaignStore', return_value=store), \
                patch('realtime.serp_store.SerpStore'), patch.object(serp_worker, 'make_discovery', return_value=discovery), \
                patch('realtime.middle_keyword_sources.PublicationReader', return_value=reader), \
                runtime(fixture) as (runner, _, _):
            config.return_value.google_web_max_pages = 11
            runner.fetch = SourceScanner('google_search', Mock())
            self.assertTrue(runner.tick())
        self.assertEqual(fixture.failures, {})
        completed = fixture.completed[incoming['id']]
        self.assertEqual(completed['checkpoint']['high_watermark'], incoming['payload']['until'])
        self.assertEqual(completed['result']['search_snapshot']['observed_count'], 22)
        self.assertEqual(completed['collected_count'], 1)
        self.assertEqual([row['content']['source_url'] for row in fixture.submissions], ['https://example.org/dated'])

    def test_web_publications_use_three_bounded_workers_without_reordering(self):
        together = Barrier(3, timeout=1)
        date_value = '2026-11-30T05:37:40Z'
        links = [f'https://example.org/{index}' for index in range(3)]
        rows = {'fixtures': [{'link': link} for link in [*links, links[0]]]}

        def read(link, deadline):
            together.wait()
            return date_value, 'publisher_article_jsonld'

        state, save, pulse = {}, Mock(), Mock()
        with patch('realtime.middle_keyword_sources.PublicationReader', return_value=Mock(side_effect=read)) as reader:
            SourceScanner.web_publications(rows, state, save, pulse)
        self.assertEqual(reader.return_value.call_count, 3)
        self.assertEqual([item['link'] for item in rows['fixtures']], [*links, links[0]])
        self.assertTrue(all(item['date'] == date_value for item in rows['fixtures']))
        self.assertEqual(set(state['web_publications']), set(links))

    def test_web_publication_retry_visits_unchecked_links_after_budget_exhaustion(self):
        from concurrent.futures import Future

        links = [f'https://example.org/publication-{index}' for index in range(12)]
        date_value = '2026-11-30T05:37:40Z'
        clock = [0]
        checked = []

        class SerialExecutor:
            def __init__(self, **kwargs):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *args):
                pass

            def submit(self, call, link):
                future = Future()
                future.set_result(call(link))
                return future

        def read(link, deadline):
            checked.append(link)
            clock[0] += 10
            if link == links[-1]:
                return date_value, 'publisher_article_jsonld'
            return None

        state = {}
        with patch('realtime.middle_keyword_sources.time.monotonic', side_effect=lambda: clock[0]), \
                patch('realtime.middle_keyword_sources.ThreadPoolExecutor', SerialExecutor), \
                patch('realtime.middle_keyword_sources.PublicationReader', return_value=read):
            first = {'fixtures': [{'link': link} for link in links]}
            SourceScanner.web_publications(first, state, Mock(), Mock())
            self.assertEqual(checked, links[:9])
            persisted = json.loads(json.dumps(state))
            restarted = {'fixtures': [{'link': link} for link in links]}
            SourceScanner.web_publications(restarted, persisted, Mock(), Mock())
        self.assertEqual(checked[9:12], links[9:])
        self.assertEqual([item['link'] for item in restarted['fixtures']], links)
        self.assertEqual(restarted['fixtures'][-1]['date'], date_value)
        self.assertTrue(all(item['date'] is None for item in restarted['fixtures'][:-1]))

    def test_web_defers_unchecked_publications_without_recollecting_pages(self):
        from concurrent.futures import Future
        from realtime.keyword_serp_snapshot import SNAPSHOT_VERSION
        from realtime.middle_keyword_sources import WEB_QUERY_VERSION

        parsed = KeywordTask.parse(dict(task('web-publication-budget'), source_platform='google_search'))
        links = [f'https://example.org/publication-{index}' for index in range(12)]
        state = dict(campaign_id='fixture-campaign', web_query_version=WEB_QUERY_VERSION,
                     web_snapshot_version=SNAPSHOT_VERSION,
                     web_pages={f'{term}:{page}': [] for term in parsed.terms for page in range(1, 12)})
        state['web_pages'][f'{parsed.terms[0]}:1'] = [dict(link=link, title='Budget fixture') for link in links]
        clock, checked = [0], []

        class SerialExecutor:
            def __init__(self, **kwargs):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *args):
                pass

            def submit(self, call, link):
                future = Future()
                future.set_result(call(link))
                return future

        def read(link, deadline):
            checked.append(link)
            clock[0] += 10
            if link == links[-1]:
                return '2026-11-30T05:37:40Z', 'publisher_article_jsonld'
            return None

        store = Mock()
        store.connect.return_value.__enter__ = Mock(return_value=Mock())
        store.connect.return_value.__exit__ = Mock(return_value=False)
        discovery = web_discovery(0)
        store.campaign.return_value = {'id': 'fixture-campaign'}
        with patch('realtime.config.Config') as config, \
                patch('realtime.campaign_store.CampaignStore', return_value=store), \
                patch('realtime.serp_store.SerpStore'), \
                patch.object(serp_worker, 'make_discovery', return_value=discovery), \
                patch('realtime.middle_keyword_sources.time.monotonic', side_effect=lambda: clock[0]), \
                patch('realtime.middle_keyword_sources.ThreadPoolExecutor', SerialExecutor), \
                patch('realtime.middle_keyword_sources.PublicationReader', return_value=read):
            config.return_value.google_web_max_pages = 11
            scanner = SourceScanner('google_search', Mock(), defer_waits=True)
            with self.assertRaises(KeywordTaskDeferred):
                scanner.web(parsed, Mock(), set(), state, Mock())
            self.assertEqual(checked, links[:9])
            self.assertNotIn('web_window_error', state)
            self.assertNotIn('checkpoint', state)
            restored = json.loads(json.dumps(state))
            items = scanner.web(parsed, Mock(), set(), restored, Mock())
        self.assertEqual(checked[9:12], links[9:])
        self.assertEqual([item['link'] for item in items], [links[-1]])
        self.assertEqual(restored['web_window_error'], 'google_search_publication_unknown')
        self.assertEqual(restored['web_window_coverage']['missing_pages'], 0)
        self.assertNotIn('checkpoint', restored)
        discovery._attempt.assert_not_called()

    def test_web_pilot_selection_uses_claimed_task_identity(self):
        store = Mock()
        store.connect.return_value.__enter__ = Mock(return_value=Mock())
        store.connect.return_value.__exit__ = Mock(return_value=False)
        store.campaign.return_value = {'id': 'fixture-campaign'}
        scanner = SourceScanner('google_search', Mock(), defer_waits=True)
        with TemporaryDirectory() as directory, \
                patch('realtime.config.Config') as config, \
                patch('realtime.campaign_store.CampaignStore', return_value=store), \
                patch('realtime.serp_store.SerpStore'), \
                patch.object(serp_worker, 'make_discovery') as discovery_factory:
            config.return_value.google_web_max_pages = 11
            flag = Path(directory) / 'pilot-task-id'
            flag.write_text('ctask_selected\n', encoding='ascii')
            with patch('realtime.middle_keyword_sources.WEB_PROXY_RETRY_TASK', flag):
                for task_id, enabled in (('ctask_selected', True), ('ctask_other', False)):
                    with self.subTest(task_id=task_id):
                        parsed = KeywordTask.parse(dict(task(task_id), source_platform='google_search'))
                        discovery = web_discovery(0)
                        discovery._attempt.return_value = []
                        discovery_factory.return_value = discovery
                        with self.assertRaises(KeywordTaskDeferred):
                            scanner.web(parsed, Mock(), set(), {'campaign_id': 'fixture-campaign'}, Mock())
                        self.assertIs(discovery.continuous_web_proxy_retry, enabled)

    def test_unchecked_publication_defer_does_not_release_the_platform_task(self):
        incoming = dict(task('web-publication-no-release'), source_platform='google_search')
        fixture = Fixture([incoming])
        fixture.platform = 'google_search'
        store = Mock()
        store.connect.return_value.__enter__ = Mock(return_value=Mock())
        store.connect.return_value.__exit__ = Mock(return_value=False)
        store.campaign.return_value = {'id': 'fixture-campaign'}
        discovery = web_discovery(0)
        discovery._attempt.return_value = []
        with runtime(fixture) as (runner, _, __), \
                patch('realtime.config.Config') as config, \
                patch('realtime.campaign_store.CampaignStore', return_value=store), \
                patch('realtime.serp_store.SerpStore'), \
                patch.object(serp_worker, 'make_discovery', return_value=discovery), \
                patch.object(SourceScanner, 'web_publications', return_value=True):
            config.return_value.google_web_max_pages = 11
            runner.fetch = SourceScanner('google_search', Mock(), defer_waits=True)
            state = runner.start(runner.client.claim())
            for step in range(11):
                with self.assertRaises(KeywordTaskDeferred):
                    runner.advance(state)
            retained = runner.journal.active()
        self.assertEqual(len(retained['web_pages']), 11)
        self.assertEqual(retained['task']['id'], incoming['id'])
        self.assertNotIn('failure', retained)
        self.assertNotIn('checkpoint', retained)
        self.assertEqual(fixture.failures, {})
        self.assertEqual(fixture.completed, {})
        self.assertFalse(any(path.endswith('/fail') for path in fixture.calls))
        self.assertEqual(discovery._attempt.call_count, 11)

    def test_publisher_day_can_exclude_old_results_without_inventing_a_timestamp(self):
        link = 'https://example.org/news'
        body = '<head><meta property="article:published_time" content="November 20, 2025"></head>'
        evidence = publication_metadata(body, link, allow_day=True)
        self.assertEqual(evidence, ('2025-11-20', 'publisher_article_published_time'))
        self.assertIsNone(publication_metadata(body, link))
        window = timestamp('2026-11-30T00:00:00Z'), timestamp('2026-12-01T00:00:00Z')
        dated = {'link': 'https://example.org/dated', 'published_at': '2026-11-30T05:37:40Z'}
        old = {'link': link}
        uncertain = {'link': 'https://example.org/timezone-unknown'}
        state = {'web_publications': {link: evidence,
                    uncertain['link']: ('2026-11-29', 'publisher_article_published_time')}}
        rows = {'fixtures': [old, uncertain, dated]}
        SourceScanner.web_publications(rows, state, Mock(), Mock(), window=window)
        self.assertEqual([row['link'] for row in rows['fixtures']], [uncertain['link'], dated['link']])
        self.assertEqual(rows['fixtures'][0]['date'], '2026-11-29')
        with self.assertRaises(ValueError):
            timestamp(rows['fixtures'][0]['date'])

    def test_publisher_day_exclusion_keeps_timezone_boundary_uncertainty(self):
        since = timestamp('2026-11-30T00:00:00Z')
        until = timestamp('2026-12-01T00:00:00Z')
        for value, excluded in [('2026-11-28', True), ('2026-11-29', False),
                                ('2026-11-30', False), ('2026-12-01', False),
                                ('2026-12-02', True), ('2026-02-30', False),
                                ('November 20, 2025', False), (None, False),
                                ('2026-11-30T05:37:40Z', False)]:
            with self.subTest(value=value):
                self.assertEqual(outside_publication_period(value, since, until), excluded)
        self.assertFalse(outside_publication_period('2026-11-28', since - 1, until))
        self.assertFalse(outside_publication_period('2026-12-02', since, until + 1))

    def test_publisher_day_evidence_is_reused_but_conflicts_are_rejected(self):
        link = 'https://example.org/news'
        body = '<head><meta property="article:published_time" content="2025-11-20"></head>'
        conflicting = body.replace('</head>',
                                  '<meta property="article:published_time" content="2026-11-30"></head>')
        self.assertIsNone(publication_metadata(conflicting, link, allow_day=True))
        self.assertIsNone(publication_metadata(body.replace('2025-11-20', '2025-02-30'), link, allow_day=True))
        evidence = publication_metadata(body, link, allow_day=True)
        window = timestamp('2026-11-30T00:00:00Z'), timestamp('2026-12-01T00:00:00Z')
        state = {}
        with patch('realtime.middle_keyword_sources.PublicationReader', return_value=Mock(return_value=evidence)) as reader:
            first = {'fixtures': [{'link': link}]}
            SourceScanner.web_publications(first, state, Mock(), Mock(), window=window)
            restored = {'fixtures': [{'link': link}]}
            SourceScanner.web_publications(restored, json.loads(json.dumps(state)), Mock(), Mock(), window=window)
            self.assertEqual(reader.return_value.call_count, 1)
            self.assertEqual(first, restored)
            self.assertEqual(restored['fixtures'], [])
            without_window = {'fixtures': [{'link': link}]}
            SourceScanner.web_publications(without_window, state, Mock(), Mock())
            self.assertEqual(without_window['fixtures'][0]['date'], '2025-11-20')

    def test_publisher_compact_offset_keeps_exact_publication_and_agrees_with_jsonld(self):
        link = 'https://example.org/article'
        compact = '2026-11-29T22:37:15.123456789-0700'
        equivalent = '2026-11-30T05:37:15.123456789Z'
        body = f'''<head><meta property="article:published_time" content="{compact}">
            <script type="application/ld+json">{{"@type":"Article","url":"{link}",
            "datePublished":"{equivalent}"}}</script></head>'''
        evidence = publication_metadata(body, link)
        self.assertEqual(evidence, ('2026-11-29T22:37:15.123456789-07:00', 'publisher_article_published_time'))
        self.assertEqual(timestamp(evidence[0]), timestamp(equivalent))
        self.assertIsNone(publication_metadata(body.replace('22:37:15', '22:37:16'), link))
        self.assertIsNone(publication_metadata(body.replace('-0700', '-2460'), link))

    def test_publisher_month_only_excludes_whole_periods_outside_the_window(self):
        link = 'https://example.org/article'
        body = '<head><meta property="article:published_time" content="2026-10"></head>'
        self.assertIsNone(publication_metadata(body, link))
        evidence = publication_metadata(body, link, allow_day=True)
        self.assertEqual(evidence, ('2026-10', 'publisher_article_published_time'))
        self.assertIsNone(publication_metadata(body.replace('2026-10', '2026-13'), link, allow_day=True))
        state = {'web_publications': {link: evidence}}
        end = timestamp('2026-11-27T00:00:00Z')
        for start, expected in [('2026-11-02T00:00:00Z', []),
                                ('2026-11-01T23:59:59.999999999Z', ['2026-10']),
                                ('2026-10-31T00:00:00Z', ['2026-10'])]:
            with self.subTest(start=start):
                rows = {'fixtures': [{'link': link}]}
                SourceScanner.web_publications(rows, state, Mock(), Mock(), window=(timestamp(start), end))
                self.assertEqual([row['date'] for row in rows['fixtures']], expected)
        with self.assertRaises(ValueError):
            timestamp(evidence[0])

    def test_web_publication_accepts_only_the_page_own_schema_publication(self):
        link = 'https://example.org/research/project/'
        date = '2026-11-27T08:27:35+00:00'
        body = f'''<head><script type="application/ld+json">{{"@graph":[
            {{"@type":"WebPage","url":"{link}","datePublished":"{date}"}},
            {{"@type":"WebPage","url":"https://example.org/unrelated","datePublished":"2026-11-29T08:00:00Z"}}
        ]}}</script></head>'''
        self.assertEqual(publication_metadata(body, link), (date, 'publisher_webpage_jsonld'))
        self.assertIsNone(publication_metadata(body.replace(date, '2026-11-27'), link))
        self.assertIsNone(publication_metadata(body.replace(link, 'https://example.org/another'), link))
        self.assertIsNone(publication_metadata(body.replace('datePublished', 'dateModified'), link))

    def test_web_publication_reads_explicit_page_article_microdata(self):
        link = 'https://example.org/research'
        date = '2026-11-27T08:27:35+00:00'
        related_date = '2026-11-29T08:00:00Z'
        body = f'''<html><head><link rel="canonical" href="/edition"></head><body>
            <article itemscope itemtype="https://schema.org/AnalysisNewsArticle" itemid="/edition">
                <time itemprop="datePublished" datetime="{date}"></time>
                <section itemscope itemtype="https://schema.org/Article" itemid="/related">
                    <meta itemprop="datePublished" content="{related_date}">
                </section>
            </article></body></html>'''
        self.assertEqual(publication_metadata(body, link), (date, 'publisher_article_microdata'))
        self.assertIsNone(publication_metadata(body.replace('itemid="/edition"', 'itemid="/other"'), link))
        ambiguous = body.replace('</head>',
            f'<meta property="article:published_time" content="{related_date}"></head>')
        self.assertIsNone(publication_metadata(ambiguous, link))

    def test_web_publication_reads_explicit_publisher_date_attributes(self):
        link = 'https://example.org/research'
        published = '2026-11-27T08:27:35+00:00'
        body = f'<head><meta name="pubdate" content="{published}"></head>'
        self.assertEqual(publication_metadata(body, link), (published, 'publisher_pubdate'))
        article_body = ('<article><h1>Research</h1><p class="article__authors-date">'
                        '<span class="article__date">November&nbsp;20,&nbsp;2025</span></p></article>')
        self.assertEqual(publication_metadata(article_body, link, allow_day=True),
                         ('2025-11-20', 'publisher_article_date'))
        with self.assertRaises(ValueError):
            timestamp(publication_metadata(article_body, link, allow_day=True)[0])
        self.assertIsNone(publication_metadata(article_body, link))
        unrelated = '<body><p class="article__date">November 20, 2025</p><h1>Research</h1></body>'
        self.assertIsNone(publication_metadata(unrelated, link, allow_day=True))
        ambiguous = body + article_body
        self.assertIsNone(publication_metadata(ambiguous, link, allow_day=True))

    def test_web_publication_accepts_named_news_article_subtypes(self):
        link = 'https://example.org/research'
        date = '2026-11-27T08:27:35+00:00'
        body = f'''<script type="application/ld+json">{{"@type":"https://schema.org/AnalysisNewsArticle",
            "url":"{link}","datePublished":"{date}"}}</script>'''
        self.assertEqual(publication_metadata(body, link), (date, 'publisher_article_jsonld'))

    def test_publisher_reader_rejects_non_public_resolution_before_connecting(self):
        mixed_addresses = [(None, None, None, None, (address, 443))
                           for address in ('93.184.216.34', '10.0.0.7')]
        with patch('realtime.middle_keyword_publication.socket.getaddrinfo', return_value=mixed_addresses), \
                patch('realtime.middle_keyword_publication.HTTPSConnectionPool') as pool:
            self.assertIsNone(PublicationReader()('https://publisher.example/news', 100))
            pool.assert_not_called()

    def test_publisher_reader_follows_same_origin_redirect_and_uses_final_page_identity(self):
        published = '2026-11-30T05:37:40Z'
        article = ('<head><script type="application/ld+json">'
                   '{"@type":"WebPage","url":"https://publisher.example/news/",'
                   f'"datePublished":"{published}"}}'
                   '</script></head>').encode()
        responses = []
        for status, headers, body in [(404, {}, b''),
                (301, {'Location': '/news/'}, b''),
                (200, {'Content-Type': 'text/html'}, article)]:
            response = Mock(status=status, headers=headers)
            response.read1.side_effect = [body, b'']
            response.__enter__ = Mock(return_value=response)
            response.__exit__ = Mock(return_value=False)
            responses.append(response)
        pool = Mock()
        pool.urlopen.side_effect = responses
        addresses = [(None, None, None, None, ('93.184.216.34', 443))]
        with patch('realtime.middle_keyword_publication.socket.getaddrinfo', return_value=addresses), \
                patch('realtime.middle_keyword_publication.HTTPSConnectionPool') as constructor, \
                patch('realtime.middle_keyword_publication.monotonic', return_value=1):
            constructor.return_value.__enter__.return_value = pool
            actual = PublicationReader()('https://publisher.example/news', 100)
        self.assertEqual(actual, (published, 'publisher_webpage_jsonld'))
        self.assertEqual([call.args[1] for call in pool.urlopen.call_args_list], ['/robots.txt', '/news', '/news/'])
        self.assertTrue(all(call.kwargs['redirect'] is False for call in pool.urlopen.call_args_list))

    def test_crossref_confirms_only_explicit_doi_publication_days(self):
        from realtime.middle_keyword_publication import crossref_publication_day, doi_from_publication_url

        doi = '10.1002/aenm.71689'
        for url in (
            f'https://doi.org/{doi}',
            f'https://advanced.onlinelibrary.wiley.com/doi/10.1002%2Faenm.71689',
        ):
            self.assertEqual(doi_from_publication_url(url), doi)
        self.assertEqual(doi_from_publication_url('https://iopscience.iop.org/article/10.1088/1742-6596/2310/1/012037/pdf'),
                         '10.1088/1742-6596/2310/1/012037')
        springer_doi = '10.1007/s41918-024-00215-y'
        self.assertEqual(doi_from_publication_url(f'https://link.springer.com/article/{springer_doi}'),
                         springer_doi)
        for url in (
            f'https://example.org/doi/{doi}', f'https://doi.org.evil.example/{doi}',
            'https://doi.org/10.1002/aenm.71689%2f..', f'https://user@doi.org/{doi}',
            f'https://link.springer.com/chapter/{springer_doi}',
            f'https://link.springer.com.example.org/article/{springer_doi}',
        ):
            self.assertIsNone(doi_from_publication_url(url))
        document = dict(source='Crossref', DOI=doi.upper(), type='journal-article',
                        issued={'date-parts': [[2026, 10, 14]]},
                        **{'published-online': {'date-parts': [[2026, 10, 14]]},
                           'published-print': {'date-parts': [[2026, 11]]}})
        self.assertEqual(crossref_publication_day({'message': document}, doi), '2026-10-14')
        for changes in (
            {'DOI': '10.1002/other'}, {'type': 'book'},
            {'issued': {'date-parts': [[2026, 10]]}},
            {'published-online': {'date-parts': [[2026, 10, 22]]}},
            {'source': 'other'},
        ):
            self.assertIsNone(crossref_publication_day({'message': document | changes}, doi))

    def test_crossref_only_removes_proven_older_rows(self):
        from realtime.middle_keyword_sources import SourceScanner

        old, in_window, later = ('https://doi.org/10.1000/old', 'https://doi.org/10.1000/new',
                                 'https://doi.org/10.1000/later')
        rows = {'batteries': [dict(link=link) for link in (old, in_window, later)]}
        state = {'web_publications': {old: ('2026-11-10', 'crossref_issued_day'),
                                      in_window: ('2026-11-29', 'crossref_issued_day'),
                                      later: ('2027-01-01', 'crossref_issued_day')}}
        window = timestamp('2026-11-26T00:00:00Z'), timestamp('2026-12-03T00:00:00Z')
        SourceScanner.web_publications(rows, state, Mock(), Mock(), window=window)
        self.assertEqual([row['link'] for row in rows['batteries']], [in_window, later])

    def test_crossref_reuses_bounded_reader_and_task_snapshot(self):
        from realtime.middle_keyword_publication import PublicationReader
        from realtime.middle_keyword_sources import SourceScanner

        doi = '10.1007/s41918-024-00215-y'
        link = f'https://link.springer.com/article/{doi}'
        rows = {'one': [dict(link=link)], 'two': [dict(link=link)]}
        old = {'date-parts': [[2026, 11, 10]]}
        response = {'message': {'DOI': doi, 'source': 'Crossref', 'type': 'journal-article',
                                'issued': old, 'published-online': old}}
        state = {}
        window = timestamp('2026-11-26T00:00:00Z'), timestamp('2026-12-03T00:00:00Z')
        with patch.object(PublicationReader, '__call__', return_value=None), \
             patch.object(PublicationReader, 'crossref_next_request', 0.0), \
             patch.object(PublicationReader, 'read', return_value=(200, 'application/json', json.dumps(response))) as read:
            SourceScanner.web_publications(rows, state, Mock(), Mock(), window=window)
        self.assertEqual(rows, {'one': [], 'two': []})
        self.assertEqual(state['web_publications'], {link: ('2026-11-10', 'crossref_issued_day')})
        read.assert_called_once()
        self.assertEqual(read.call_args.args[1:3], ('api.crossref.org', '/works/' + doi))
        self.assertEqual(read.call_args.kwargs['media_types'], ('application/json',))

    def test_publisher_reader_refuses_cross_origin_and_disallowed_redirects(self):
        for location, disallowed in [('https://elsewhere.example/news', False),
                                     ('/private/news', True), ('//elsewhere.example/news', False)]:
            with self.subTest(location=location):
                final = Mock(status=200, headers={'Content-Type': 'text/html'})
                final.read1.return_value = b''
                final.__enter__ = Mock(return_value=final)
                final.__exit__ = Mock(return_value=False)
                redirect = Mock(status=302, headers={'Location': location})
                redirect.__enter__ = Mock(return_value=redirect)
                redirect.__exit__ = Mock(return_value=False)
                robots = Mock(status=404, headers={})
                robots.read1.return_value = b''
                robots.__enter__ = Mock(return_value=robots)
                robots.__exit__ = Mock(return_value=False)
                pool = Mock()
                pool.urlopen.side_effect = [robots, redirect, final]
                addresses = [(None, None, None, None, ('93.184.216.34', 443))]
                with patch('realtime.middle_keyword_publication.socket.getaddrinfo', return_value=addresses), \
                        patch('realtime.middle_keyword_publication.HTTPSConnectionPool') as constructor, \
                        patch('realtime.middle_keyword_publication.RobotFileParser') as parser, \
                        patch('realtime.middle_keyword_publication.monotonic', return_value=1):
                    constructor.return_value.__enter__.return_value = pool
                    parser.return_value.can_fetch.side_effect = lambda agent, url: not (disallowed and url.endswith('/private/news'))
                    self.assertIsNone(PublicationReader()('https://publisher.example/news', 100))
                self.assertEqual(len(pool.urlopen.call_args_list), 2)
                self.assertEqual(pool.urlopen.call_args_list[-1].args[1], '/news')

    def test_canonical_primary_article_can_declare_a_visible_publication_day(self):
        link = 'https://www.surrey.ac.uk/news/battery-research'
        body = (f'<head><link rel="canonical" href="{link}"></head><main><article>'
                '<div><div class="date-publish text-dark-gray">Published: 21 October 2026</div>'
                '<h1>Battery research</h1></div></article></main>')
        self.assertEqual(publication_metadata(body, link, allow_day=True),
                         ('2026-10-21', 'publisher_visible_publication_day'))
        self.assertIsNone(publication_metadata(body, link))
        self.assertIsNone(publication_metadata(body.replace('Published:', 'Updated:'), link, allow_day=True))
        self.assertIsNone(publication_metadata(body.replace('www.surrey.ac.uk', 'example.com'), link, allow_day=True))
        self.assertIsNone(publication_metadata(body.replace('<h1>', '</div><div><h1>'), link, allow_day=True))
        self.assertIsNone(publication_metadata(body.replace('<h1>', '<h1>Other</h1><h1>'), link, allow_day=True))
        self.assertIsNone(publication_metadata(body.replace(link, 'https://www.surrey.ac.uk:invalid/'), link, allow_day=True))
        different = body.replace('<h1>', '<div class="date-publish">Published: 22 October 2026</div><h1>')
        self.assertIsNone(publication_metadata(different, link, allow_day=True))

    def test_publisher_reader_obeys_robots_and_https_only(self):
        addresses = [(None, None, None, None, ('93.184.216.34', 443))]
        with patch('realtime.middle_keyword_publication.socket.getaddrinfo', return_value=addresses), \
                patch('realtime.middle_keyword_publication.HTTPSConnectionPool') as constructor, \
                patch('realtime.middle_keyword_publication.RobotFileParser') as parser, \
                patch('realtime.middle_keyword_publication.monotonic', return_value=1):
            constructor.return_value.__enter__.return_value = pool = Mock()
            robots = Mock(status=404, headers={})
            robots.read1.return_value = b''
            robots.__enter__ = Mock(return_value=robots)
            robots.__exit__ = Mock(return_value=False)
            pool.urlopen.return_value = robots
            parser.return_value.can_fetch.return_value = False
            self.assertIsNone(PublicationReader()('https://publisher.example/news', 100))
            self.assertEqual(len(pool.urlopen.call_args_list), 1)
            self.assertIsNone(PublicationReader()('http://publisher.example/news', 100))
            self.assertIsNone(PublicationReader()('https://publisher.example:8443/news', 100))
