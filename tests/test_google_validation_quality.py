"""Synthetic oracle tests, not a real GEN-14 acceptance sample."""
import copy
import io
import json
from pathlib import Path
import tempfile
import unittest
from datetime import datetime, timezone
from unittest.mock import Mock, patch
from uuid import NAMESPACE_URL, uuid5

from realtime.config import Config
from realtime.google_domain import DomainError
from realtime.google_validation_quality import audit_validation, quality_target, validation_manifest
from realtime.middle_ingest import link_message
from realtime.middle_live_runtime import bind_live_observation
from scripts.google_validation_quality import main, run


NOW = datetime(2026, 11, 28, 12, tzinfo=timezone.utc)
BODY_POINTER = '/body'


def sample(total=1000, *, empty_bodies=0):
    manifest = dict(schema_version='google-search-quality-1', environment='validation_raw',
                    dataset_id='staging-dataset', source_platform='google_search',
                    window_start='2026-11-28T10:00:00Z', window_end='2026-11-28T11:00:00Z', records=[])
    readbacks = []
    config = Config(whale_dataset_id=manifest['dataset_id'], whale_source_platform='google_search')
    for index in range(total):
        rank = index % 20 + 1
        query_id = str(uuid5(NAMESPACE_URL, f'quality-query-{index // 20}'))
        request_id = str(uuid5(NAMESPACE_URL, f'{query_id}-page-{(rank - 1) // 10 + 1}'))
        row = dict(query=f'query {index // 20}', source='google_web', page=(rank - 1) // 10 + 1,
                   completed_at=datetime(2026, 11, 28, 10, 30, tzinfo=timezone.utc),
                   request_id=request_id, campaign_id=query_id, response={})
        item = dict(title=f'Title {rank}', snippet=f'Snippet {rank}',
                    link=f'https://example.org/result/{rank}', position=rank)
        if index < empty_bodies:
            item['snippet'] = ''
        record_key, message = link_message(row, item, config, search_snapshot=True)
        message = bind_live_observation(message, query_id=query_id, task_id=query_id,
                                        record=dict(occurrences=[item], completed_at=row['completed_at'].isoformat()))
        receipt = dict(status='accepted', document_id=f'doc-{index}', version_id=f'version-{index}')
        manifest['records'].append(dict(message=message, receipt=receipt, cache_hit=False))
        version = dict(document_id=receipt['document_id'], version_id=receipt['version_id'],
                       version=dict(document_id=receipt['document_id'], version_id=receipt['version_id'],
                                    raw_payload_hash=message['source']['payload_hash']),
                       body=message['content'].get('body_text', ''),
                       platform_payload=message['content']['platform_payload'])
        proof = dict(document_id=receipt['document_id'], version_id=receipt['version_id'],
                     dataset_id=manifest['dataset_id'], source_platform=manifest['source_platform'],
                     version_readable=True)
        readbacks.append(dict(proof=proof, version=version))
    return manifest, readbacks


class ValidationQualityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.manifest, cls.readbacks = sample()

    def audit(self, manifest=None, readbacks=None):
        return audit_validation(self.manifest if manifest is None else manifest,
                                self.readbacks if readbacks is None else readbacks,
                                version_body_pointer=BODY_POINTER, now=NOW)

    def test_complete_synthetic_oracle_passes_without_production_or_authenticity_claim(self):
        report = self.audit()
        self.assertEqual(report['status'], 'quality_pass')
        self.assertFalse(report['production_acceptance'])
        self.assertEqual(report['new_unique_observations'], 1000)
        self.assertEqual(report['queries'], 50)
        self.assertEqual(report['missing_top20_positions'], 0)
        self.assertEqual(report['metrics']['published_time_unknown']['count'], 1000)
        self.assertIn('independent_provenance', report['source_authenticity'])
        serialized = json.dumps(report)
        for private in ('Title 1', 'Snippet 1', 'example.org', 'doc-0', 'query 0'):
            self.assertNotIn(private, serialized)

    def test_empty_and_small_samples_never_pass(self):
        for count in (0, 20, 999):
            with self.subTest(count=count):
                manifest, readbacks = sample(count)
                report = self.audit(manifest, readbacks)
                self.assertEqual(report['status'], 'quality_failed')
                self.assertFalse(report['checks']['sample_size'])

    def test_same_urls_across_real_new_queries_are_not_duplicates(self):
        report = self.audit()
        self.assertEqual(report['metrics']['duplicates']['count'], 0)

    def test_duplicate_rows_cannot_inflate_thousand_record_minimum(self):
        manifest, readbacks = sample(20)
        manifest['records'] *= 50
        readbacks *= 50
        report = self.audit(manifest, readbacks)
        self.assertEqual(report['sample_rows'], 1000)
        self.assertEqual(report['new_unique_observations'], 20)
        self.assertEqual(report['metrics']['duplicates']['count'], 980)
        self.assertFalse(report['checks']['sample_size'])
        self.assertFalse(report['checks']['duplicate_below_three_percent'])

    def test_exact_duplicate_and_empty_body_thresholds_are_strict(self):
        for duplicates, passed in ((29, True), (30, False)):
            with self.subTest(duplicates=duplicates):
                manifest = copy.deepcopy(self.manifest)
                manifest['records'][-duplicates:] = [manifest['records'][0]] * duplicates
                readbacks = self.readbacks[:-duplicates] + [self.readbacks[0]] * duplicates
                report = self.audit(manifest, readbacks)
                self.assertEqual(report['checks']['duplicate_below_three_percent'], passed)
        for empty, passed in ((9, True), (10, False)):
            with self.subTest(empty=empty):
                readbacks = copy.deepcopy(self.readbacks)
                for row in readbacks[:empty]:
                    row['version']['body'] = ' '
                report = self.audit(readbacks=readbacks)
                self.assertEqual(report['checks']['empty_body_below_one_percent'], passed)
                self.assertEqual(report['status'], 'quality_failed')

    def test_fields_threshold_and_actual_body_projection_are_separate(self):
        for missing, passed in ((20, True), (21, False)):
            with self.subTest(missing=missing):
                manifest = copy.deepcopy(self.manifest)
                for row in manifest['records'][:missing]:
                    row['message']['discovery']['metadata']['result']['snippet'] = ''
                report = self.audit(manifest)
                self.assertEqual(report['checks']['top20_fields_at_least_98_percent'], passed)
                self.assertEqual(report['metrics']['snippet_missing']['count'], missing)

    def test_permitted_empty_body_margin_does_not_require_fabricated_source_text(self):
        for empty, passed in ((9, True), (10, False)):
            with self.subTest(empty=empty):
                manifest, readbacks = sample(empty_bodies=empty)
                report = self.audit(manifest, readbacks)
                self.assertEqual(report['checks']['empty_body_below_one_percent'], passed)
                self.assertEqual(report['status'], 'quality_pass' if passed else 'quality_failed')
                self.assertEqual(report['metrics']['pinned_projection_mismatch']['count'], 0)

    def test_missing_pinned_body_cannot_use_payload_snapshot_or_current_document(self):
        readbacks = copy.deepcopy(self.readbacks)
        del readbacks[0]['version']['body']
        report = self.audit(readbacks=readbacks)
        self.assertEqual(report['metrics']['pinned_body_unknown']['count'], 1)
        self.assertFalse(report['checks']['pinned_readback'])
        self.assertFalse(report['checks']['empty_body_below_one_percent'])
        for pointer in ('/platform_payload/search_snapshot_text', '/document/body_text', '', '/version/~1body'):
            with self.subTest(pointer=pointer), self.assertRaises(DomainError):
                audit_validation(self.manifest, readbacks, version_body_pointer=pointer, now=NOW)

    def test_wrong_pinned_scope_hash_payload_and_body_all_fail(self):
        mutations = (
            lambda row: row['proof'].update(dataset_id='production'),
            lambda row: row['version'].update(version_id='wrong'),
            lambda row: row['version']['version'].update(raw_payload_hash='sha256:' + '0' * 64),
            lambda row: row['version']['platform_payload'].update(search_snapshot_text='fabricated'),
            lambda row: row['version'].update(body='fabricated'),
        )
        for mutate in mutations:
            with self.subTest(mutate=mutate):
                readbacks = copy.deepcopy(self.readbacks)
                mutate(readbacks[0])
                self.assertEqual(self.audit(readbacks=readbacks)['status'], 'quality_failed')

    def test_future_time_unknown_publication_and_timezone_semantics(self):
        manifest = copy.deepcopy(self.manifest)
        content = manifest['records'][0]['message']['content']
        content['published_at'] = '2026-11-28T18:30:00+08:00'
        self.assertEqual(self.audit(manifest)['metrics']['future_times']['count'], 0)
        content['published_at'] = '2026-11-28T10:30:01Z'
        self.assertEqual(self.audit(manifest)['metrics']['future_times']['count'], 1)
        self.assertFalse(self.audit(manifest)['checks']['no_future_times'])
        content['published_at'] = '2026-11-28T10:30:00'
        self.assertFalse(self.audit(manifest)['checks']['valid_records'])

    def test_cached_unknown_out_of_window_and_truncated_queries_fail(self):
        for cache_hit in (True, None, 0, 'false'):
            with self.subTest(cache_hit=cache_hit):
                manifest = copy.deepcopy(self.manifest)
                manifest['records'][0]['cache_hit'] = cache_hit
                self.assertFalse(self.audit(manifest)['checks']['new_capture_only'])
        manifest = copy.deepcopy(self.manifest)
        manifest['records'][0]['message']['source']['received_at'] = manifest['window_end']
        self.assertFalse(self.audit(manifest)['checks']['new_capture_only'])
        self.assertEqual(self.audit(manifest)['metrics']['future_times']['count'], 0)
        manifest = copy.deepcopy(self.manifest)
        del manifest['records'][0]
        report = self.audit(manifest, self.readbacks[1:])
        self.assertFalse(report['checks']['top20_complete_queries'])
        self.assertEqual(report['missing_top20_positions'], 1)

    def test_invalid_rows_not_filtered_out_of_denominator(self):
        for bad in (None, {}, dict(self.manifest['records'][0], message={})):
            with self.subTest(bad=bad):
                manifest = copy.deepcopy(self.manifest)
                manifest['records'][0] = bad
                report = self.audit(manifest)
                self.assertEqual(report['sample_rows'], 1000)
                self.assertFalse(report['checks']['valid_records'])
                self.assertEqual(report['errors']['invalid_sample_record'], 1)

    def test_manifest_scope_window_and_target_hash_are_strict(self):
        for field, value in (('environment', 'production'), ('source_platform', 'google_images'),
                             ('window_end', '2026-11-28T13:00:00Z'), ('window_start', 'invalid')):
            with self.subTest(field=field), self.assertRaises(DomainError):
                validation_manifest(dict(self.manifest, **{field: value}), now=NOW)
        for field, value in (('dataset_id', 'production'), ('source', {})):
            record = copy.deepcopy(self.manifest['records'][0])
            record['message'][field] = value
            with self.subTest(field=field), self.assertRaises(DomainError):
                quality_target(record, self.manifest)
        with self.assertRaises(DomainError):
            self.audit(readbacks=[])

    def test_readback_driver_batches_at_100_and_preserves_order(self):
        client = Mock()
        client.read_pinned_many.side_effect = [self.readbacks[offset:offset + 100] for offset in range(0, 1000, 100)]
        report = run(self.manifest, client=client, version_body_pointer=BODY_POINTER, now=NOW)
        self.assertEqual(report['status'], 'quality_pass')
        self.assertEqual(report['readback_attempted'], 1000)
        self.assertEqual(client.read_pinned_many.call_count, 10)
        for call in client.read_pinned_many.call_args_list:
            self.assertEqual(len(call.args[0]), 100)
            self.assertTrue(call.kwargs['include_body'])

    def test_conflicting_ranks_in_one_query_do_not_create_extra_sample_capacity(self):
        manifest = copy.deepcopy(self.manifest)
        row = copy.deepcopy(manifest['records'][0])
        row['message']['discovery']['metadata']['request_id'] = 'another-source-request'
        row['message']['source']['source_record_key'] = 'another-source-record'
        row['receipt'] = dict(status='accepted', document_id='another-doc', version_id='another-version')
        manifest['records'].append(row)
        report = self.audit(manifest, self.readbacks + [dict(error='not_covered')])
        self.assertEqual(report['metrics']['conflicting_ranks']['count'], 1)
        self.assertFalse(report['checks']['top20_complete_queries'])

    def test_driver_stops_on_auth_rate_limit_and_transport_errors(self):
        for code in ('not_authorized', 'rate_limited', 'source_error'):
            with self.subTest(code=code):
                client = Mock()
                client.read_pinned_many.side_effect = DomainError(code, 'private details')
                report = run(self.manifest, client=client, version_body_pointer=BODY_POINTER, now=NOW)
                self.assertEqual(client.read_pinned_many.call_count, 1)
                self.assertEqual(report['readback_attempted'], 100)
                self.assertEqual(report['metrics']['readback_unavailable']['count'], 1000)
                self.assertEqual(report['status'], 'quality_failed')
                self.assertNotIn('private details', json.dumps(report))

    def test_no_readback_is_explicit_failure_and_never_makes_requests(self):
        report = run(self.manifest, version_body_pointer=BODY_POINTER, now=NOW)
        self.assertEqual(report['status'], 'quality_failed')
        self.assertEqual(report['readback_attempted'], 0)
        self.assertEqual(report['readback_mode'], 'not_requested')
        self.assertIsNone(report['metrics']['empty_bodies']['rate'])

    def test_cli_missing_key_fails_without_network_or_secret_output(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'manifest.json'
            path.write_text(json.dumps(self.manifest))
            output = io.StringIO()
            with patch.dict('os.environ', {}, clear=True), patch(
                'scripts.google_validation_quality.WhaleReadbackClient',
            ) as client, patch('sys.stdout', output):
                code = main([str(path), '--version-body-pointer', BODY_POINTER, '--readback'])
            self.assertEqual(code, 2)
            client.assert_not_called()
            self.assertEqual(json.loads(output.getvalue())['status'], 'blocked_missing_consumer_key')

    def test_cli_offline_and_invalid_input_exit_nonzero_without_network(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'manifest.json'
            for raw, status in ((json.dumps(self.manifest), 'quality_failed'),
                                ('{"secret":"do not print"}', 'blocked_invalid_input')):
                with self.subTest(status=status):
                    path.write_text(raw)
                    output = io.StringIO()
                    with patch('scripts.google_validation_quality.WhaleReadbackClient') as client, patch('sys.stdout', output):
                        code = main([str(path), '--version-body-pointer', BODY_POINTER])
                    self.assertEqual(code, 2)
                    client.assert_not_called()
                    self.assertEqual(json.loads(output.getvalue())['status'], status)
                    self.assertNotIn('do not print', output.getvalue())


if __name__ == '__main__':
    unittest.main()
