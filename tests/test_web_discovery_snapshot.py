from copy import deepcopy
import os
import unittest
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

from realtime.middle_keyword import KeywordTask, build_message
from realtime.web_discovery_snapshot import snapshot_matches, with_observation_snapshot
from realtime.google_domain import DomainError
from realtime.google_whale_readback import ReadbackTarget, WhaleReadbackClient
from realtime.middle_ingest import canonical_hash
from scripts.export_web_link_discovery import export_rows
from tests.test_middle_keyword import AGENT, DATASET, runtime
from tests.test_web_discovery_delivery import ContentVersionFixture, discovery_task, observation
from tests import test_web_discovery_delivery as delivery


class SnapshotVersionFixture(ContentVersionFixture):
    def __init__(self):
        super().__init__([])
        self.snapshots = {}

    def route(self, path, body, auth):
        if path.startswith('/v1/snapshots'):
            if auth != 'Bearer fixture-consumer':
                return 403, {}
            return 200, dict(snapshots=[deepcopy(item) for item in self.snapshots.values()])
        response = super().route(path, body, auth)
        if path == '/v1/documents/bulk':
            for message in body:
                if 'metrics' not in message:
                    continue
                source = message['source']
                key = source['source_record_key']
                if key not in self.snapshots:
                    document = self.events[key]
                    self.snapshots[key] = dict(id=f'snapshot-{len(self.snapshots) + 1}',
                        document_id=document['id'], version_id=document['version_id'],
                        dataset_id=message['dataset_id'], payload_hash='', metrics=deepcopy(message['metrics']),
                        snapshot_at=message['metrics']['snapshot_at'],
                        **{name: source[name] for name in ('source_platform', 'source_name', 'source_record_key')})
        return response


class WebObservationSnapshotTests(unittest.TestCase):
    run_round = delivery.WebDiscoveryDeliveryTests.run_round

    def message(self, task_id='snapshot-task'):
        return build_message(observation(), KeywordTask.parse(discovery_task(task_id)), DATASET, AGENT)

    def snapshot(self, message):
        source = message['source']
        return dict(id='snapshot-id', dataset_id=message['dataset_id'], document_id='document-id',
                    version_id='version-id', snapshot_at=message['metrics']['snapshot_at'],
                    metrics=deepcopy(message['metrics']),
                    **{name: source[name] for name in ('source_platform', 'source_name',
                                                       'source_record_key', 'payload_hash')})

    def test_snapshot_preserves_text_identity_and_actual_observation_time(self):
        original = self.message()
        before = deepcopy(original)
        result = with_observation_snapshot(original)
        self.assertEqual(original, before)
        self.assertEqual(result['content'], original['content'])
        self.assertEqual(result['metrics']['snapshot_at'], observation()['first_observed_at'])
        recorded = result['metrics']['platform_metrics']['searchflow_observation']
        self.assertEqual(recorded['observation'], original['content']['platform_payload'])
        self.assertEqual(recorded['original_source'], original['source'])
        self.assertEqual(recorded['discovery'], original['discovery'])
        self.assertNotIn('rank_absolute', result['metrics']['platform_metrics'])
        self.assertIn('metrics', result['provided_capabilities'])

    def test_new_task_needs_distinct_snapshot_but_not_new_body_or_document(self):
        first = with_observation_snapshot(self.message('first'))
        second = with_observation_snapshot(self.message('second'))
        self.assertEqual(first['content']['body_text'], second['content']['body_text'])
        self.assertEqual(first['content']['external_content_id'], second['content']['external_content_id'])
        self.assertNotEqual(first['source']['source_record_key'], second['source']['source_record_key'])
        self.assertFalse(snapshot_matches(self.snapshot(first), second, 'document-id', 'version-id'))
        self.assertTrue(snapshot_matches(self.snapshot(second), second, 'document-id', 'version-id'))

    def test_snapshot_binds_all_source_and_version_fields_and_full_observation(self):
        message = with_observation_snapshot(self.message())
        original = self.snapshot(message)
        self.assertTrue(snapshot_matches(original, message, 'document-id', 'version-id'))
        for name in ('id', 'dataset_id', 'document_id', 'version_id', 'source_platform',
                     'source_name', 'source_record_key', 'payload_hash', 'snapshot_at', 'metrics'):
            with self.subTest(name=name):
                changed = deepcopy(original)
                changed[name] = {} if name == 'metrics' else 'wrong' if name == 'payload_hash' else ''
                self.assertFalse(snapshot_matches(changed, message, 'document-id', 'version-id'))
        changed = deepcopy(original)
        changed['metrics']['platform_metrics']['searchflow_observation']['observation']['task_id'] = 'old-task'
        self.assertFalse(snapshot_matches(changed, message, 'document-id', 'version-id'))

    def test_retries_preserve_event_and_real_rank_only(self):
        original = self.message()
        original['discovery']['metadata'].update(page=2, position=3, rank_absolute=13)
        first = with_observation_snapshot(original)
        self.assertEqual(first, with_observation_snapshot(deepcopy(original)))
        self.assertEqual({name: first['metrics']['platform_metrics'][name]
                          for name in ('page', 'position', 'rank_absolute')},
                         dict(page=2, position=3, rank_absolute=13))
        with self.assertRaises(ValueError):
            with_observation_snapshot(first)

    def test_archived_push_does_not_impersonate_a_live_task_lease(self):
        original = self.message()
        result = with_observation_snapshot(original, archived=True)
        self.assertNotIn('collection_task_id', result['source'])
        recorded = result['metrics']['platform_metrics']['searchflow_observation']
        self.assertEqual(recorded['original_source']['collection_task_id'], original['source']['collection_task_id'])
        self.assertEqual(result['discovery']['acquisition_type'], 'metrics_snapshot')
        self.assertEqual(result['content'], original['content'])
        self.assertNotEqual(result['source']['source_record_key'],
                            with_observation_snapshot(original)['source']['source_record_key'])
        self.assertEqual(result, with_observation_snapshot(original, archived=True))

    def test_nonobject_snapshot_metrics_cannot_pass_or_crash(self):
        message = with_observation_snapshot(self.message())
        for value in ('invalid', [1], True, 1):
            with self.subTest(value=value):
                snapshot = self.snapshot(message)
                snapshot['metrics'] = value
                self.assertFalse(snapshot_matches(snapshot, message, 'document-id', 'version-id'))

    def test_empty_transport_hash_requires_exact_full_metrics_and_original_precision(self):
        original = self.message()
        original['content']['platform_payload']['first_observed_at'] = '2026-12-08T03:35:16.871102Z'
        message = with_observation_snapshot(original)
        snapshot = self.snapshot(message)
        snapshot.update(payload_hash='', snapshot_at='2026-12-08T03:35:16.871Z')
        self.assertTrue(snapshot_matches(snapshot, message, 'document-id', 'version-id'))
        snapshot['metrics']['snapshot_at'] = '2026-12-08T03:35:16.871Z'
        self.assertFalse(snapshot_matches(snapshot, message, 'document-id', 'version-id'))
        snapshot['metrics'] = deepcopy(message['metrics'])
        snapshot['metrics']['platform_metrics']['searchflow_observation']['original_source']['payload_hash'] = 'wrong'
        self.assertFalse(snapshot_matches(snapshot, message, 'document-id', 'version-id'))

    def test_unchanged_summary_delivers_distinct_observation_references(self):
        fixture = SnapshotVersionFixture()
        with patch.dict(os.environ, SEARCHFLOW_WEB_LINK_DISCOVERY_ENABLED='1',
                        SEARCHFLOW_WEB_OBSERVATION_SNAPSHOTS_ENABLED='1'), runtime(fixture) as (runner, _, __):
            first = self.run_round(runner, fixture, discovery_task('snapshot-first'), observation())
            incoming = dict(discovery_task('snapshot-second'), spec_id='other-subscription')
            second = self.run_round(runner, fixture, incoming, observation())
            self.assertIn(incoming['id'], fixture.completed)
            self.assertEqual(len(fixture.versions), 1)
            self.assertEqual(len(fixture.snapshots), 2)
            evidence = second['delivery_evidence'][0]
            self.assertEqual(evidence['verification'], {})
            first_discovery = first['completion']['result']['link_discovery']
            second_discovery = second['completion']['result']['link_discovery']
            self.assertEqual(second_discovery['observation_snapshots'], [])
            first_reference, = first_discovery['observation_references']
            second_reference, = second_discovery['observation_references']
            self.assertNotEqual(first_reference['source_record_key'], second_reference['source_record_key'])
            message = evidence['payload']
            target = ReadbackTarget(evidence['receipt']['document_id'], evidence['receipt']['version_id'], DATASET, 'google_search')
            verified = runner.readback.read_observation_snapshot(target, message)
            self.assertEqual(verified['snapshot']['id'], fixture.snapshots[second_reference['source_record_key']]['id'])
            fixture.snapshots.pop(message['source']['source_record_key'])
            with self.assertRaises(DomainError):
                runner.readback.read_observation_snapshot(target, message)

    def test_export_reads_distinct_same_scope_snapshots_and_rejects_duplicate_reference(self):
        fixture = SnapshotVersionFixture()
        with runtime(fixture) as (runner, _, __):
            entries = []
            for task_id in ('first-export', 'second-export'):
                message = with_observation_snapshot(self.message(task_id), archived=True)
                fixture.route('/v1/documents/bulk', [message], 'Bearer local-fixture-only')
                snapshot = fixture.snapshots[message['source']['source_record_key']]
                entries.append(dict(target=dict(document_id=snapshot['document_id'], version_id=snapshot['version_id'],
                    dataset_id=DATASET, source_platform='google_search',
                    expected_platform_payload_hash=canonical_hash(message['content']['platform_payload'])),
                    expected_payload=message['content']['platform_payload'], snapshot_id=snapshot['id'],
                    outbound_message=message))
            entries[1].pop('snapshot_id')
            rows = export_rows(runner.readback, entries)
            self.assertEqual([row['task_id'] for row in rows], ['first-export', 'second-export'])
            self.assertEqual(rows[0]['scope'], rows[1]['scope'])
            self.assertNotEqual(rows[0]['snapshot_id'], rows[1]['snapshot_id'])
            with self.assertRaises(ValueError):
                export_rows(runner.readback, [entries[0], entries[0]])

    def test_missing_snapshot_cannot_be_replaced_by_old_version_or_current_metadata(self):
        fixture = SnapshotVersionFixture()
        original_route = fixture.route

        def route(path, body, auth):
            status, payload = original_route(path, body, auth)
            if path.startswith('/v1/snapshots'):
                payload['snapshots'] = []
            return status, payload

        fixture.route = route
        with patch.dict(os.environ, SEARCHFLOW_WEB_LINK_DISCOVERY_ENABLED='1',
                        SEARCHFLOW_WEB_OBSERVATION_SNAPSHOTS_ENABLED='1'), runtime(fixture) as (runner, _, __):
            incoming = discovery_task('missing-snapshot')
            state = self.run_round(runner, fixture, incoming, observation())
            result = fixture.completed[incoming['id']]['result']
            self.assertEqual(result['delivery_status'], 'complete')
            self.assertEqual(result['link_discovery']['verification']['observation_matched_count'], 0)
            evidence, = state['delivery_evidence']
            target = ReadbackTarget(evidence['receipt']['document_id'], evidence['receipt']['version_id'],
                                    DATASET, 'google_search')
            with self.assertRaises(DomainError):
                runner.readback.read_observation_snapshot(target, evidence['payload'])

    def test_changed_summary_still_requires_new_pinned_body_and_its_snapshot(self):
        fixture = SnapshotVersionFixture()
        with patch.dict(os.environ, SEARCHFLOW_WEB_LINK_DISCOVERY_ENABLED='1',
                        SEARCHFLOW_WEB_OBSERVATION_SNAPSHOTS_ENABLED='1'), runtime(fixture) as (runner, _, __):
            first = self.run_round(runner, fixture, discovery_task('changed-first'), observation('First snippet'))
            incoming = dict(discovery_task('changed-second'), spec_id='other-subscription')
            second = self.run_round(runner, fixture, incoming, observation('Changed snippet'))
            self.assertIn(incoming['id'], fixture.completed)
            self.assertEqual(len(fixture.versions), 2)
            self.assertNotEqual(first['receipts'][0]['version_id'], second['receipts'][0]['version_id'])
            self.assertEqual(second['delivery_evidence'][0]['payload']['content']['body_text'], 'Changed snippet')

    def test_exact_snapshot_window_paginates_without_changing_filters_and_rejects_cursor_loop(self):
        message = with_observation_snapshot(self.message())
        snapshot = self.snapshot(message)
        target = ReadbackTarget('document-id', 'version-id', DATASET, 'google_search')
        reader = WhaleReadbackClient('https://example.test', 'fixture-only')
        reader.read_pinned_many = Mock(return_value=[dict(proof={}, version=dict(body=message['content']['body_text']))])
        reader._request = Mock(side_effect=[dict(snapshots=[], next_cursor='page-two'), dict(snapshots=[snapshot])])
        result = reader.read_observation_snapshot(target, message, snapshot_id=snapshot['id'])
        self.assertEqual(result['snapshot']['id'], snapshot['id'])
        queries = [parse_qs(urlsplit(call.args[1]).query) for call in reader._request.call_args_list]
        self.assertEqual(queries[1].pop('cursor'), ['page-two'])
        self.assertEqual(queries[0], queries[1])
        self.assertEqual(queries[0]['source_name'], [message['source']['source_name']])
        reader._request = Mock(return_value=dict(snapshots=[], next_cursor='repeated'))
        with self.assertRaises(DomainError):
            reader.read_observation_snapshot(target, message)


if __name__ == '__main__':
    unittest.main()
