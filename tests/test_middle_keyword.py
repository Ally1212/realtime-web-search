import hashlib
import json
import os
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Barrier, Thread
import unittest
from unittest.mock import ANY, Mock, patch
from urllib.parse import parse_qs, urlsplit

import requests

from scripts.keyword_monitor_acceptance import verify_document, verify_rounds
from realtime.middle_keyword import CURSOR_PREFIX, KeywordTask, KeywordTaskError, build_message, read_news, timestamp
from realtime.middle_keyword_publication import PublicationReader, publication_metadata
from realtime.middle_keyword_runtime import Client, Journal, Runner, Settings, settings
from realtime.discovery import GoogleBlocked
from realtime.middle_keyword_sources import SourceScanner, matches

FIRST_SINCE = '2026-11-30T05:35:20.709041Z'
FIRST_UNTIL = '2026-11-30T05:37:50.708314394Z'
SECOND_UNTIL = '2026-11-30T05:39:00Z'
DATASET = 'validation_raw'
KEY = 'local-fixture-only'
AGENT = 'fixture-agent'


def web_discovery(count, *, deadline=None):
    discovery = Mock(live_collection_stop_at=deadline)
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
    def __init__(self, tasks=()):
        self.tasks = list(tasks)
        self.lease = set()
        self.completed = {}
        self.failures = {}
        self.documents = {}
        self.submissions = []
        self.calls = []
        self.feed = rss()
        self.keep_pending = False
        self.hide_receipts = False
        self.pause = False
        self.platform = 'google_news'
        self.scope = dict(allowed_platforms=['google_news'], allowed_dataset_ids=[DATASET],
                          allowed_task_types=['keyword_search'], purpose='validation')

    def route(self, path, body, auth):
        self.calls.append(path)
        if path.startswith('/rss'):
            return 200, self.feed
        if path.startswith('/v1/documents/') and body is None:
            if auth != 'Bearer fixture-consumer':
                return 403, {}
            request = urlsplit(path)
            document_id, _, action = request.path.removeprefix('/v1/documents/').partition('/')
            document = next(doc for doc in self.documents.values() if doc['id'] == document_id)
            if not action:
                return 200, {'document': dict(document, source_platform=self.platform)}
            version = dict(document_id=document_id, version_id=document['version_id'],
                           content_hash='sha256:' + hashlib.sha256(json.dumps(document, sort_keys=True).encode()).hexdigest(),
                           text_hash='sha256:' + hashlib.sha256(b'').hexdigest())
            if action == 'versions':
                return 200, {'versions': [version]}
            if action == 'content' and parse_qs(request.query).get('version_id') == [version['version_id']]:
                return 200, {'content': dict(version, body='')}
            return 404, {}
        if auth != 'Bearer ' + KEY:
            return 401, {}
        if path == '/v1/collectors/me':
            return 200, self.scope
        if path == '/v1/collectors/register':
            assert body['supported_platforms'] == [self.platform]
            assert body['supported_task_types'] == ['keyword_search']
            return 200, {'agent': {'id': AGENT}}
        if path == '/v1/collectors/heartbeat':
            assert body['agent_id'] == AGENT
            return 200, {'agent': {'id': AGENT}}
        if path == '/v1/collection/tasks/claim':
            assert body['supported_dataset_ids'] == [DATASET] and body['limit'] == 1
            assert body['supported_task_types'] == ['keyword_search']
            if not self.tasks:
                return 200, {'tasks': []}
            claimed = self.tasks.pop(0)
            self.lease.add(claimed['id'])
            return 200, {'tasks': [claimed]}
        if path == '/v1/ingest/receipts':
            receipts = []
            for query in body:
                document = self.documents.get(query['source_record_key'])
                if not document or self.hide_receipts:
                    receipts.append(dict(query, status='unknown'))
                elif self.keep_pending or not document['delivered']:
                    document['delivered'] = True
                    receipts.append(dict(query, status='queued'))
                else:
                    receipts.append(dict(query, status='accepted', document_id=document['id'],
                                         version_id=document['version_id']))
            return 200, {'receipts': receipts}
        if path == '/v1/documents/bulk':
            for message in body:
                source = message['source']
                assert source['collection_task_id'] in self.lease
                assert message['dataset_id'] == DATASET and source['source_platform'] == self.platform
                record_key = source['source_record_key']
                if record_key not in self.documents:
                    number = len(self.documents) + 1
                    self.documents[record_key] = dict(message['content'], id=f'doc-{number}',
                                                      version_id=f'version-{number}', delivered=False)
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
            assert all(self.documents[row['source']['source_record_key']]['delivered']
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
    def test_keyword_payload_and_nanosecond_window(self):
        spec = KeywordTask.parse(task('terms', keywords=['other', 'fixtures']))
        self.assertEqual(spec.terms, ('fixtures', 'other'))
        self.assertLess(timestamp(FIRST_UNTIL), timestamp('2026-11-30T13:37:50.708314395+08:00'))

    def test_production_record_key_is_dataset_scoped_and_validation_key_is_stable(self):
        parsed = KeywordTask.parse(task('record-key'))
        item = dict(identity='stable-id', link='https://example.org/news',
                    canonical_url='https://example.org/news', date=FIRST_SINCE, matched_term='fixtures')
        sources = [build_message(item, parsed, dataset, AGENT)['source']
                   for dataset in (DATASET, 'social_media_raw', 'another_dataset')]
        keys = [source['source_record_key'] for source in sources]
        self.assertEqual(keys[0], 'news-keyword:stable-id')
        self.assertEqual(len(set(keys)), len(keys))
        self.assertEqual(keys[1], build_message(item, KeywordTask.parse(task('another-task')),
                                                'social_media_raw', 'another-agent')['source']['source_record_key'])
        invalid = task('query-only')
        del invalid['payload']['keyword']
        invalid['payload']['query'] = 'fixtures'
        with self.assertRaisesRegex(KeywordTaskError, 'invalid_keywords'):
            KeywordTask.parse(invalid)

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
                             ['round-one', 'round-two'])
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
        observed = Mock(url='https://example.org/web',
                        serp_fields={'title': 'Web title', 'published_at': '2026-11-30T05:37:40Z'})
        discovery._attempt.return_value = [observed]
        store = Mock()
        store.connect.return_value.__enter__ = Mock(return_value=Mock())
        store.connect.return_value.__exit__ = Mock(return_value=False)
        store.campaign.return_value = {'id': 'fixture-campaign'}
        state = {'campaign_id': 'fixture-campaign'}
        with patch('realtime.config.Config') as config, patch('realtime.campaign_store.CampaignStore', return_value=store), \
                patch('realtime.serp_store.SerpStore'), patch('realtime.serp_worker.make_discovery', return_value=discovery):
            config.return_value.google_web_max_pages = 11
            scanner = SourceScanner('google_search', Mock())
            with patch('realtime.middle_keyword_sources.time.time', return_value=1000):
                items = scanner.web(parsed, Mock(), set(), state, Mock())
            self.assertEqual(len(items), 1)
            self.assertEqual(discovery.live_collection_stop_at, 1900)
            self.assertEqual([call.args[2] for call in discovery._attempt.call_args_list], list(range(1, 12)))
            self.assertTrue(all(call.args[1] == 'fixtures' for call in discovery._attempt.call_args_list))
            scanner.web(parsed, Mock(), set(), state, Mock())
            self.assertEqual(discovery._attempt.call_count, 11)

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
        partial, second_round = True, False

        def attempt(provider, query, page):
            results = [previous] if page == 1 else [fresh] if page == 11 and second_round else []
            discovery.transport.last_serp_response['upstream_metadata'] = {
                'partial': partial and page == 2,
                'organic_link_counts': {'saved': len(results), 'observed': len(results)},
            }
            return results

        discovery._attempt.side_effect = attempt
        store = Mock()
        store.connect.return_value.__enter__ = Mock(return_value=Mock())
        store.connect.return_value.__exit__ = Mock(return_value=False)
        store.campaign.return_value = {'id': 'fixture-campaign'}
        with patch('realtime.config.Config') as config, patch('realtime.campaign_store.CampaignStore', return_value=store), \
                patch('realtime.serp_store.SerpStore'), patch('realtime.serp_worker.make_discovery', return_value=discovery), \
                runtime(fixture) as (runner, path, base):
            config.return_value.google_web_max_pages = 11
            runner.fetch = SourceScanner('google_search', Mock())
            self.assertTrue(runner.tick())
            saved = runner.journal.get(first['id'])
            self.assertEqual(list(saved['web_pages']), ['fixtures:1'])
            self.assertNotIn('checkpoint', saved)
            self.assertEqual(fixture.submissions, [])
            self.assertTrue(fixture.failures[first['id']]['retry'])

            partial = False
            runner.journal.db.close()
            runner.journal = Journal(sqlite3.connect(path))
            fixture.tasks.append(first)
            self.assertTrue(runner.tick())
            first_state = runner.journal.get(first['id'])
            self.assertEqual(len(first_state['web_pages']), 11)
            self.assertEqual(len(first_state['receipts']), 1)
            self.assertEqual([call.args[2] for call in discovery._attempt.call_args_list], [1, 2, *range(2, 12)])

            second_round = True
            fixture.tasks.append(second)
            self.assertTrue(runner.tick())
            second_state = runner.journal.get(second['id'])
            self.assertEqual(len(second_state['web_pages']), 11)
            self.assertEqual(len(fixture.documents), 2)
            result = fixture.completed[second['id']]
            self.assertEqual((result['collected_count'], result['ingested_count'], result['duplicate_count']), (2, 1, 1))
            evidence = [dict(item, status='succeeded', created_at=item['payload']['until'],
                             result=fixture.completed[item['id']]) for item in (first, second)]
            self.assertEqual(verify_rounds(evidence)['pairs'], [[first['id'], second['id']]])

            receipt = first_state['receipts'][0]
            endpoint = base + '/v1/documents/' + receipt['document_id']
            headers = {'Authorization': 'Bearer fixture-consumer'}
            document = requests.get(endpoint, headers=headers, timeout=5).json()['document']
            version = requests.get(endpoint + '/versions', headers=headers, timeout=5).json()['versions'][0]
            content = requests.get(endpoint + '/content', params={'version_id': receipt['version_id']},
                                   headers=headers, timeout=5).json()['content']
            self.assertEqual(verify_document(document, version, content)['source_platform'], 'google_search')
            self.assertEqual(document['source_url'], previous.url)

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
                patch('realtime.serp_store.SerpStore'), patch('realtime.serp_worker.make_discovery', return_value=discovery):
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
                patch('realtime.serp_store.SerpStore'), patch('realtime.serp_worker.make_discovery', return_value=discovery), \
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
                raise GoogleBlocked('google_http_403', 403)
            return [Mock(url=f'https://example.org/{page}',
                         serp_fields={'title': str(page), 'published_at': '2026-11-30T05:37:40Z'})]

        discovery._attempt.side_effect = attempt
        store = Mock()
        store.connect.return_value.__enter__ = Mock(return_value=Mock())
        store.connect.return_value.__exit__ = Mock(return_value=False)
        store.campaign.return_value = {'id': 'fixture-campaign'}
        state = {'campaign_id': 'fixture-campaign'}
        with patch('realtime.config.Config') as config, patch('realtime.campaign_store.CampaignStore', return_value=store), \
                patch('realtime.serp_store.SerpStore'), patch('realtime.serp_worker.make_discovery', return_value=discovery):
            config.return_value.google_web_max_pages = 11
            with self.assertRaisesRegex(KeywordTaskError, 'google_search_page_unconfirmed') as failure:
                SourceScanner('google_search', Mock(), wait=Mock()).web(parsed, Mock(), set(), state, Mock())
        self.assertFalse(failure.exception.retry)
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

    def test_web_does_not_repeat_persisted_refusal_after_reopening_journal(self):
        incoming = task('web-refusal-restart')
        incoming['source_platform'] = 'google_search'
        discovery = web_discovery(0)
        discovery._attempt.side_effect = GoogleBlocked('google_http_403', 403)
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
        discovery = Mock(live_collection_stop_at=1100)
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
                discovery = Mock(live_collection_stop_at=None)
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
                patch('realtime.serp_store.SerpStore'), patch('realtime.serp_worker.make_discovery', return_value=discovery), \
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

    def test_publisher_reader_rejects_non_public_resolution_before_connecting(self):
        mixed_addresses = [(None, None, None, None, (address, 443))
                           for address in ('93.184.216.34', '10.0.0.7')]
        with patch('realtime.middle_keyword_publication.socket.getaddrinfo', return_value=mixed_addresses), \
                patch('realtime.middle_keyword_publication.HTTPSConnectionPool') as pool:
            self.assertIsNone(PublicationReader()('https://publisher.example/news', 100))
            pool.assert_not_called()
