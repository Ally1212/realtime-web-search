from copy import deepcopy
import csv
from dataclasses import replace
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from realtime.middle_ingest import canonical_hash
from realtime.middle_keyword import KeywordTask, build_message
from realtime.middle_keyword_runtime import Runner, settings
from realtime.google_domain import DomainError
from realtime.web_discovery_delivery import observation_verified, verification_summary
from scripts.export_web_link_discovery import export_rows, write_exports
from tests.search_database_fixture import SearchDatabaseFixture
from tests.test_middle_keyword import AGENT, DATASET, Fixture, runtime, task


def discovery_task(identity):
    return dict(task(identity, options={'web_mode': 'link_discovery'}),
                source_platform='google_search', spec_id='fixture-spec')


def observation(snippet='Real Google summary'):
    return dict(identity='a' * 64, title='Observed title', snippet=snippet,
                link='https://example.org/article', canonical_url='https://example.org/article',
                first_observed_at='2026-11-30T05:37:30Z', matched_term='fixtures')


class ContentVersionFixture(Fixture):
    def __init__(self, tasks):
        super().__init__(tasks)
        self.platform = 'google_search'
        self.ingest_messages = {}

    def route(self, path, body, auth):
        if path.startswith('/v1/documents/doc-') and body is None:
            status, response = super().route(path, body, auth)
            if status == 200:
                response['document']['dataset_id'] = self.dataset_id
            return status, response
        if path == '/v1/documents/bulk':
            for message in body:
                source, content = message['source'], message['content']
                record_key = source['source_record_key']
                if record_key not in self.events:
                    identity = (message['dataset_id'], source['source_platform'], content['external_content_id'])
                    previous = self.documents.get(identity)
                    unchanged = previous and all(previous.get(key) == content.get(key)
                                                 for key in ('title', 'body_text', 'body_format'))
                    document_id = previous['id'] if previous else f'doc-{len(self.documents) + 1}'
                    version_id = previous['version_id'] if unchanged else f'version-{len(self.versions) + 1}'
                    document = dict(content, id=document_id, version_id=version_id)
                    self.documents[identity] = document
                    if not unchanged:
                        self.versions[version_id] = deepcopy(document)
                        self.ingest_messages[version_id] = deepcopy(message)
                    self.events[record_key] = dict(document, delivered=False, receipt_status='accepted')
                self.submissions.append(deepcopy(message))
            return 200, [dict(receipt_status='queued') for message in body]
        return super().route(path, body, auth)


class WebDiscoveryDeliveryTests(unittest.TestCase):
    def test_real_summary_is_content_not_fake_article_or_task_marker(self):
        incoming = discovery_task('summary-mapping')
        message = build_message(observation(), KeywordTask.parse(incoming), DATASET, AGENT)
        self.assertEqual(message['content'].get('body_text'), 'Real Google summary')
        self.assertEqual(message['content']['body_format'], 'plain')
        self.assertIn('body', message['provided_capabilities'])
        metadata = message['content']['metadata']
        self.assertEqual(metadata['body_source'], 'google_search_snippet')
        self.assertEqual(metadata['body_description'], 'Google搜索摘要，非网页全文')
        self.assertIs(metadata['is_full_page_body'], False)
        self.assertNotIn('published_at', message['content'])
        retried = build_message(observation(), KeywordTask.parse(incoming), DATASET, AGENT,
                                seen_at='2026-12-08T02:00:00Z')
        self.assertEqual(message['source']['source_record_key'], retried['source']['source_record_key'])
        self.assertEqual(message['source']['payload_hash'], retried['source']['payload_hash'])
        for snippet in (None, '', '  ', 123, {'text': 'not a string'}):
            with self.subTest(snippet=snippet):
                empty = build_message(observation(snippet), KeywordTask.parse(incoming), DATASET, AGENT)
                self.assertNotIn('body_text', empty['content'])
                self.assertNotIn('body', empty['provided_capabilities'])

    def run_round(self, runner, fixture, incoming, item):
        fixture.tasks.append(incoming)

        def scan(spec, pulse, consumed, state, save):
            state['web_window_coverage'] = {'snapshot_complete': True}
            return [item]

        runner.fetch = Mock()
        runner.fetch.scan.side_effect = scan
        runner.tick()
        return runner.journal.get(incoming['id'])

    def test_changed_summary_pins_new_content_and_preserves_outbound_evidence(self):
        fixture = ContentVersionFixture([])
        with patch.dict(os.environ, SEARCHFLOW_WEB_LINK_DISCOVERY_ENABLED='1'), runtime(fixture) as (runner, _, __):
            first = self.run_round(runner, fixture, discovery_task('summary-first'), observation('First summary'))
            second_task = dict(discovery_task('summary-second'), spec_id='other-subscription')
            second = self.run_round(runner, fixture, second_task, observation('Changed summary'))
            self.assertEqual(len(fixture.documents), 1)
            self.assertEqual(len(fixture.versions), 2)
            self.assertIn(second_task['id'], fixture.completed)
            proof = second['completion']['result']['link_discovery']['verification']
            self.assertEqual(proof['observation_matched_count'], 1)
            self.assertEqual(proof['content_matched_count'], 1)
            self.assertEqual(proof['receipt_saved_count'], 1)
            self.assertTrue(second['delivery_evidence'][0]['verification']['observation_match'])
            self.assertEqual(second['delivery_evidence'][0]['outbound_message_hash'],
                             canonical_hash(fixture.submissions[-1]))
            self.assertEqual(second['delivery_evidence'][0]['payload'], fixture.submissions[-1])
            self.assertNotEqual(first['receipts'][0]['version_id'], second['receipts'][0]['version_id'])
            entries = []
            for state in (first, second):
                evidence = state['delivery_evidence'][0]
                entries.append(dict(target=dict(document_id=evidence['receipt']['document_id'],
                    version_id=evidence['receipt']['version_id'], dataset_id=DATASET,
                    source_platform='google_search',
                    expected_raw_payload_hash=evidence['payload']['source']['payload_hash'],
                    expected_platform_payload_hash=canonical_hash(evidence['payload']['content']['platform_payload'])),
                    expected_payload=evidence['payload']['content']['platform_payload']))
            rows = export_rows(runner.readback, entries)
            self.assertEqual([row['snippet'] for row in rows], ['First summary', 'Changed summary'])
            with TemporaryDirectory() as directory:
                prefix = Path(directory) / 'pinned'
                write_exports(rows, prefix)
                self.assertEqual([json.loads(line) for line in prefix.with_suffix('.jsonl').read_text().splitlines()], rows)
                with prefix.with_suffix('.csv').open(newline='') as exported:
                    self.assertEqual([row['snippet'] for row in csv.DictReader(exported)],
                                     ['First summary', 'Changed summary'])

    def test_metadata_only_new_event_reusing_old_version_is_not_complete(self):
        fixture = ContentVersionFixture([])
        with patch.dict(os.environ, SEARCHFLOW_WEB_LINK_DISCOVERY_ENABLED='1'), runtime(fixture) as (runner, _, __):
            self.run_round(runner, fixture, discovery_task('same-first'), observation())
            incoming = dict(discovery_task('same-second'), spec_id='other-subscription')
            state = self.run_round(runner, fixture, incoming, observation())
            self.assertEqual(len(fixture.documents), 1)
            self.assertEqual(len(fixture.versions), 1)
            self.assertNotIn(incoming['id'], fixture.completed)
            failure = fixture.failures[incoming['id']]
            self.assertEqual(failure['message'], 'keyword_discovery_version_mismatch')
            verification = failure['result']['link_discovery']['verification']
            self.assertEqual(verification['receipt_saved_count'], 1)
            self.assertEqual(verification['content_matched_count'], 1)
            self.assertEqual(verification['observation_matched_count'], 0)
            self.assertEqual(failure['result']['delivery_status'], 'none')
            self.assertEqual(failure['result']['ingested_count'], 1)
            self.assertNotIn(observation()['identity'], runner.journal.delivered_links(
                KeywordTask.parse(dict(incoming, id='later-round')), [observation()['identity']]))
            self.assertIn('rows', state)

    def test_missing_reader_cannot_complete_or_mark_links_delivered(self):
        fixture = ContentVersionFixture([])
        with patch.dict(os.environ, SEARCHFLOW_WEB_LINK_DISCOVERY_ENABLED='1'), runtime(fixture) as (runner, _, __):
            runner.readback = None
            incoming = discovery_task('no-reader')
            self.run_round(runner, fixture, incoming, observation())
            self.assertNotIn(incoming['id'], fixture.completed)
            self.assertEqual(fixture.failures[incoming['id']]['message'], 'keyword_discovery_readback_unconfigured')
            runner.fetch.scan.assert_not_called()
            self.assertEqual(fixture.submissions, [])

    def test_proof_cannot_be_reused_for_changed_message_or_receipt(self):
        fixture = ContentVersionFixture([])
        with patch.dict(os.environ, SEARCHFLOW_WEB_LINK_DISCOVERY_ENABLED='1'), runtime(fixture) as (runner, _, __):
            state = self.run_round(runner, fixture, discovery_task('proof-binding'), observation())
            original = state['delivery_evidence'][0]
            self.assertTrue(observation_verified(original))
            for field in ('message', 'receipt', 'status'):
                row = deepcopy(original)
                if field == 'message':
                    row['payload']['content']['body_text'] = 'changed'
                elif field == 'receipt':
                    row['receipt']['version_id'] = 'other-version'
                else:
                    row['receipt']['status'] = 'queued'
                self.assertFalse(observation_verified(row))
                self.assertEqual(verification_summary([row])['content_matched_count'], 0)

    def test_registered_and_claimed_capabilities_include_optional_summary_body(self):
        fixture = ContentVersionFixture([])
        original = fixture.route
        declarations = []

        def route(path, body, auth):
            if path in ('/v1/collectors/register', '/v1/collection/tasks/claim'):
                declarations.append(body['declared_capabilities'])
            return original(path, body, auth)

        fixture.route = route
        with runtime(fixture) as (runner, _, __):
            runner.tick()
        self.assertEqual(len(declarations), 2)
        self.assertTrue(all('body' in capabilities for capabilities in declarations))

    def test_required_body_without_real_summary_is_not_uploaded(self):
        fixture = ContentVersionFixture([])
        with patch.dict(os.environ, SEARCHFLOW_WEB_LINK_DISCOVERY_ENABLED='1'), runtime(fixture) as (runner, _, __):
            incoming = dict(discovery_task('required-body'), required_capabilities=['identity', 'body'])
            self.run_round(runner, fixture, incoming, observation('  '))
            self.assertEqual(fixture.submissions, [])
            self.assertNotIn(incoming['id'], fixture.completed)
            self.assertEqual(fixture.failures[incoming['id']]['message'], 'keyword_body_missing')

    def test_pinned_body_raw_hash_and_observation_payload_are_independent_gates(self):
        for field in ('body', 'raw_hash', 'payload'):
            with self.subTest(field=field):
                fixture = ContentVersionFixture([])
                with patch.dict(os.environ, SEARCHFLOW_WEB_LINK_DISCOVERY_ENABLED='1'), runtime(fixture) as (runner, _, __):
                    read = runner.readback.read_pinned_many

                    def corrupt(*args, **kwargs):
                        outcomes = read(*args, **kwargs)
                        version = outcomes[0]['version']
                        if field == 'body':
                            version['body'] = 'Old summary'
                        elif field == 'raw_hash':
                            version['version']['raw_payload_hash'] = 'sha256:' + '0' * 64
                        else:
                            version['platform_payload']['task_id'] = 'old-task'
                        return outcomes

                    runner.readback.read_pinned_many = corrupt
                    incoming = discovery_task('mismatch-' + field)
                    state = self.run_round(runner, fixture, incoming, observation())
                    self.assertNotIn(incoming['id'], fixture.completed)
                    self.assertFalse(state['rows'][0]['verification']['observation_match'])
                    self.assertEqual(fixture.failures[incoming['id']]['message'], 'keyword_discovery_version_mismatch')

    def test_readback_timeout_resumes_exact_saved_message_without_recollecting_or_resubmitting(self):
        fixture = ContentVersionFixture([])
        with patch.dict(os.environ, SEARCHFLOW_WEB_LINK_DISCOVERY_ENABLED='1'), runtime(fixture) as (runner, _, __):
            reader = runner.readback
            runner.readback = Mock()
            runner.readback.read_pinned_many.side_effect = DomainError('source_error', 'timeout', 503)
            incoming = discovery_task('retry-readback')
            original = self.run_round(runner, fixture, incoming, observation())
            self.assertNotIn(incoming['id'], fixture.completed)
            self.assertTrue(fixture.failures[incoming['id']]['retry'])
            outbound = deepcopy(original['rows'][0]['payload'])
            fixture.tasks.append(incoming)
            restarted = Runner(runner.client, runner.journal, runner.fetch, wait=lambda seconds: None,
                               readback=reader)
            runner.fetch.scan.reset_mock()
            restarted.tick()
            runner.fetch.scan.assert_not_called()
            self.assertEqual(len(fixture.submissions), 1)
            final = runner.journal.get(incoming['id'])
            self.assertEqual(final['delivery_evidence'][0]['payload'], outbound)
            self.assertIn(incoming['id'], fixture.completed)

    def test_same_event_replay_keeps_original_message_and_version(self):
        fixture = ContentVersionFixture([])
        with patch.dict(os.environ, SEARCHFLOW_WEB_LINK_DISCOVERY_ENABLED='1'), runtime(fixture) as (runner, _, __):
            incoming = discovery_task('same-event')
            state = self.run_round(runner, fixture, incoming, observation())
            message = deepcopy(state['delivery_evidence'][0]['payload'])
            fixture.lease.add(incoming['id'])
            fixture.route('/v1/documents/bulk', [message], 'Bearer fixture')
            self.assertEqual(len(fixture.events), 1)
            self.assertEqual(len(fixture.versions), 1)
            self.assertEqual(fixture.submissions[0], fixture.submissions[1])

    def test_consumer_key_is_private_separate_and_not_in_settings_repr(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / 'consumer'
            path.write_text('consumer-fixture-secret')
            path.chmod(0o600)
            environment = dict(MARSYOO_KEYWORD_MODE='validation', MARSYOO_KEYWORD_DATASET=DATASET,
                               MARSYOO_KEYWORD_COLLECTOR_KEY='collector-fixture-secret',
                               MARSYOO_KEYWORD_CONSUMER_KEY_FILE=str(path))
            with patch.dict(os.environ, environment, clear=True):
                config = settings()
                self.assertEqual(config.consumer_key, 'consumer-fixture-secret')
                self.assertNotIn('consumer-fixture-secret', repr(config))
                path.chmod(0o644)
                with self.assertRaises(ValueError):
                    settings()
                path.chmod(0o600)
                path.write_text('collector-fixture-secret')
                with self.assertRaises(ValueError):
                    settings()


@unittest.skipUnless(os.getenv('TEST_DATABASE_URL'), 'isolated PostgreSQL required')
class DirectWebDiscoveryDeliveryTests(SearchDatabaseFixture, unittest.TestCase):
    def test_original_dispatch_persists_pinned_proof_and_outbound_message_in_postgres(self):
        from realtime.middle_direct import DirectTasks
        from realtime.middle_keyword_runtime import DirectJournal
        fixture = ContentVersionFixture([])
        incoming = discovery_task('direct-summary')

        def scan(spec, pulse, consumed, state, save):
            state['web_window_coverage'] = {'snapshot_complete': True}
            return [observation()]

        with patch.dict(os.environ, SEARCHFLOW_WEB_LINK_DISCOVERY_ENABLED='1'), runtime(fixture) as (runner, _, __):
            config = replace(self.config, whale_source_platform='google_search', whale_dataset_id=DATASET,
                             whale_supported_task_types=('keyword_search',))
            collector = Mock(agent_id=runner.client.agent_id)
            collector.post.side_effect = lambda path, payload, **kwargs: runner.client.post(path, payload)
            collector.heartbeat.side_effect = runner.client.heartbeat
            direct = DirectTasks(self.base, collector, source='google_web', config=config, readback=runner.readback)
            fixture.lease.add(incoming['id'])
            direct.accept(incoming)
            with patch('realtime.middle_keyword_sources.SourceScanner.scan', side_effect=scan) as scanner:
                for attempt in range(3):
                    direct.poll(allow_claim=False)
                    if incoming['id'] in fixture.completed:
                        break
                    with self.base.connect() as database:
                        pending = database.execute('SELECT state FROM sf_middle_direct_tasks WHERE task_id=%s',
                                                   (incoming['id'],)).fetchone()['state']
                    pending.pop('retry_at', None)
                    direct.save(pending)
                scanner.assert_called_once()
            reopened = DirectTasks(self.base, collector, source='google_web', config=config, readback=runner.readback)
            journal = DirectJournal(reopened, {})
            state = journal.get(incoming['id'])
            self.assertIn(incoming['id'], fixture.completed, (fixture.failures, state))
            self.assertTrue(state['delivery_evidence'][0]['verification']['observation_match'])
            self.assertEqual(state['delivery_evidence'][0]['payload'], fixture.submissions[0])
            self.assertEqual(journal.delivered_links(KeywordTask.parse(dict(incoming, id='later-round')),
                [observation()['identity']]), {observation()['identity']})
            self.assertIn(incoming['id'], fixture.completed)


if __name__ == '__main__':
    unittest.main()
