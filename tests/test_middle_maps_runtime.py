from copy import deepcopy
import hashlib
import json
import unittest
from unittest.mock import Mock, patch
from realtime.maps_provider import normalize
from realtime.middle_maps_contract import maps_request
from realtime.middle_maps_runtime import MapsPhases
from realtime.product import ProductError


class MapsPhasesTests(unittest.TestCase):
    def test_daily_quota_finishes_without_retry_or_reserved_credit(self):
        from datetime import datetime, timezone
        from realtime.middle_maps_runtime import process_middle_pending
        phases = Mock()
        phases.advance.side_effect = ProductError('middle_daily_quota_exceeded', 'quota exhausted', 429)
        job = dict(id='job', created_at=datetime.now(timezone.utc), middle_state={})
        with patch('realtime.google_local_jobs.LocalJobStore') as store, \
             patch('realtime.middle_maps_runtime.store_middle_state', return_value={}):
            process_middle_pending(Mock(), phases, rows=[job])
        store.return_value.finish.assert_called_once_with(job, error='middle_daily_quota_exceeded')
        store.return_value.save_middle_state.assert_not_called()
        phases.middle.cancel.assert_not_called()

    def fixture(self):
        middle, collector, save, search = Mock(), Mock(), Mock(), Mock()
        runtime = MapsPhases(middle=middle, collector=collector, save=save, search=search)
        job = dict(id='job', account_id='tenant', parameters={}, idempotency_key='retry')
        message = dict(dataset_id='google_maps_raw', source=dict(source_platform='google_maps',
                       source_name='searchflow.maps.query', source_record_key='maps-query:job', payload_hash='hash'),
                       content=dict(platform_payload={'places': []}))
        receipt = dict(dataset_id='google_maps_raw', source_platform='google_maps',
                       source_name='searchflow.maps.query', source_record_key='maps-query:job',
                       status='accepted', document_id='doc', version_id='ver')
        state = dict(middle_query_id='lq', platform_task_ids=['task'], task={}, message=message)
        state['task'] = {'id': 'task', 'payload': {'deadline_at': '2099-12-07T00:00:00Z'}}
        middle.status_for_request.return_value = dict(platform_status='collecting')
        collector.post.return_value = dict(receipts=[receipt])
        return runtime, job, state, receipt

    def test_place_run_resumes_and_verifies_all_fixed_versions_in_rank_order(self):
        for count in (0, 20, 100):
            with self.subTest(count=count):
                self.check_place_run(count)

    def check_place_run(self, count):
        runtime, job, state, _ = self.fixture()
        state.pop('message')
        job.update(id='00000000-0000-0000-0000-000000000001', parameters=dict(
            mode='text', query='coffee near Seattle', region='US', language='en', radius_m=1500,
            location=dict(lat=47.6, lng=-122.3), max_places=count or 20))
        state.update(middle_query_id='lq_test', platform_task_ids=['ctask_test'])
        request = maps_request(job['parameters'])
        state['task'] = dict(id='ctask_test', task_type='live_query', dataset_id='google_maps_raw',
                             source_platform='google_maps', payload=dict(live_query_id='lq_test', deadline_at='2099-12-07T00:00:00Z', **request))
        raw = [dict(title=f'Cafe {i}', data_id=f'id:{i}', latitude=47.6+i*.00001, longitude=-122.3)
               for i in range(count)]
        places = normalize(raw, job['parameters'])
        runtime.search.return_value = dict(
            raw_response=raw, places=places, provider='gosom', provider_version='test', ordering='distance',
            response_hash=hashlib.sha256(json.dumps(raw, ensure_ascii=False, sort_keys=True).encode()).hexdigest())

        uploaded, completions = {}, []
        restart_state = state

        def save(_job, new_state):
            nonlocal restart_state
            restart_state = deepcopy(new_state)

        def upload(messages, *, before_submit):
            before_submit()
            self.assertLessEqual(len(messages), 25)
            self.assertEqual(len(restart_state['messages']), count)
            for message in messages:
                key = message['source']['source_record_key']
                self.assertNotIn(key, uploaded)
                uploaded[key] = message['content']['platform_payload']

        def post(path, payload):
            if path == '/v1/ingest/receipts':
                return {'receipts': [
                    dict(q, status='accepted', document_id=f'doc_{i}', version_id=f'ver_{i}')
                    if q['source_record_key'] in uploaded else dict(q, status='unknown')
                    for i, q in enumerate(payload)]}
            if path.endswith('/complete'):
                self.assertEqual(len(restart_state['receipts']), count)
                completions.append(payload)
            return {}

        runtime.save.side_effect = save
        runtime.collector.post.side_effect = post
        runtime.collector.upload_realtime.side_effect = upload
        for _ in range(6):
            self.assertIsNone(runtime.advance(job, restart_state))
            if completions:
                break
        self.assertEqual(len(completions), 1)
        ids = [f'doc_{i}' for i in range(count)]
        self.assertEqual(completions[0]['result']['document_ids'], ids)
        self.assertEqual(completions[0]['ingested_count'], count)
        self.assertEqual(completions[0]['result']['collection_coverage']['returned_count'], count)
        self.assertEqual(len(uploaded), count)
        runtime.search.assert_called_once()

        runtime.middle.status_for_request.return_value = dict(platform_status='succeeded')
        items = [dict(document=dict(ID=id_)) for id_ in reversed(ids)]
        runtime.middle.results_page.side_effect = lambda _query, cursor, limit: (
            dict(items=items[:10], next_cursor='next') if count and cursor is None
            else dict(items=items[10:] if count else []))
        read_indices = []

        def read_snapshot(doc_id, version_id, *, expected_payload, expected_hash):
            from realtime.google_data import digest
            index = int(doc_id.split('_')[1])
            self.assertEqual(version_id, f'ver_{index}')
            self.assertEqual(expected_payload['place'], places[index])
            self.assertEqual(expected_hash, 'sha256:' + digest(expected_payload))
            read_indices.append(index)
            return expected_payload

        batch_calls = []

        def read_place_versions(batch):
            self.assertLessEqual(len(batch), 25)
            batch_calls.append(batch)
            if len(batch_calls) == (2 if count > 25 else 1):
                raise ProductError('middle_rate_limited', 'retry readback', 429)
            return [read_snapshot(item['document_id'], item['version_id'],
                                  expected_payload=item['expected_payload'], expected_hash=item['expected_hash'])
                    for item in batch]

        runtime.middle.read_place_versions.side_effect = read_place_versions
        if count:
            with self.assertRaises(ProductError):
                runtime.advance(job, restart_state)
            self.assertEqual(restart_state.get('verified_place_count', 0), 25 if count > 25 else 0)
        result = runtime.advance(job, restart_state)
        self.assertTrue(result['middle_verified'])
        self.assertEqual(result['payload']['places'], places)
        self.assertEqual(read_indices, list(range(count)))
        runtime.middle.read_snapshot.assert_not_called()

    def test_receipt_is_saved_before_complete_and_restart_does_not_recollect(self):
        runtime, job, state, receipt = self.fixture()
        saved = []
        runtime.save.side_effect = lambda j, s: saved.append(dict(s))
        self.assertIsNone(runtime.advance(job, state))
        self.assertEqual(saved[0]['receipt'], receipt)
        runtime.search.assert_not_called()
        runtime.collector.upload_realtime.assert_not_called()
        runtime.middle.status_for_request.return_value = dict(platform_status='succeeded')
        runtime.middle.results_page.return_value = dict(items=[dict(document=dict(id='doc'))])
        runtime.middle.read_snapshot.return_value = {'places': []}
        result = runtime.advance(job, saved[0])
        self.assertTrue(result['middle_verified'])
        runtime.middle.read_snapshot.assert_called_once_with('doc', 'ver', expected_payload={'places': []}, expected_hash='hash')

    def test_queued_never_completes_or_reads(self):
        runtime, job, state, receipt = self.fixture()
        receipt['status'] = 'queued'
        self.assertIsNone(runtime.advance(job, state))
        runtime.save.assert_not_called()
        runtime.middle.read_snapshot.assert_not_called()
        self.assertEqual(runtime.collector.post.call_count, 2)

    def test_saved_snapshot_is_repacked_after_explicit_size_rejection(self):
        runtime, job, state, receipt = self.fixture()
        receipt['status'] = 'pending'
        receipt.pop('document_id')
        receipt.pop('version_id')
        state['message']['content']['platform_payload']['schema_version'] = 'searchflow-maps-query-2'
        failed = ProductError('middle_collector_failed', 'too large', 503)
        failed.status_code = 413
        runtime.collector.upload_realtime.side_effect = failed
        compact = dict(state['message'], source=dict(state['message']['source'], payload_hash='compact'))
        with patch('realtime.middle_maps_runtime.snapshot_message', return_value=compact), \
             patch('realtime.middle_maps_runtime.MAPS_MESSAGE_BUDGET', 0):
            self.assertIsNone(runtime.advance(job, state))
        saved = runtime.save.call_args.args[1]
        self.assertEqual(saved['message'], compact)
        self.assertTrue(saved['repacked_after_413'])
        runtime.collector.upload_realtime.side_effect = None
        self.assertIsNone(runtime.advance(job, saved))
        self.assertEqual(runtime.collector.upload_realtime.call_args.args, ([compact],))
        self.assertNotIn('repacked_after_413', runtime.save.call_args.args[1])
        runtime.search.assert_not_called()

    def test_wrong_result_never_unlocks(self):
        runtime, job, state, receipt = self.fixture()
        state['receipt'] = receipt
        runtime.middle.status_for_request.return_value = dict(platform_status='succeeded')
        runtime.middle.results_page.return_value = dict(items=[dict(document=dict(id='other'))])
        with self.assertRaises(ProductError):
            runtime.advance(job, state)
        runtime.middle.read_snapshot.assert_not_called()

    def test_initial_control_signal_prevents_collection_and_upload(self):
        for signal in ('cancel', 'stop', 'pause'):
            with self.subTest(signal=signal):
                runtime, job, state, _ = self.fixture()
                state.pop('message')
                runtime.collector.post.return_value = {'control_signal': signal}
                with patch('realtime.middle_maps_runtime.task_parameters', return_value={'location': {'lat': 1, 'lng': 2}}):
                    with self.assertRaises(ProductError) as error:
                        runtime.advance(job, state)
                self.assertEqual(error.exception.code, 'middle_controlled')
                runtime.search.assert_not_called()
                runtime.collector.upload_realtime.assert_not_called()
                runtime.save.assert_not_called()

    def test_provider_failure_is_durable_and_reported_without_zero_snapshot(self):
        for code in ('maps_timeout', 'maps_invalid_response'):
            with self.subTest(code=code):
                runtime, job, state, _ = self.fixture()
                state.pop('message')
                runtime.collector.post.return_value = {}
                runtime.search.side_effect = ProductError(code, 'provider failure', 502)
                with patch('realtime.middle_maps_runtime.task_parameters', return_value={'location': {'lat': 1, 'lng': 2}}):
                    self.assertIsNone(runtime.advance(job, state))
                saved = runtime.save.call_args.args[1]
                self.assertEqual(saved['collection_error'], code)
                self.assertNotIn('message', saved)
                # Unknown delivery of /fail preserves the durable failure and
                # never repeats the source search or submits a zero snapshot.
                runtime.collector.post.side_effect = ProductError('middle_transport_unknown', 'unknown', 503)
                with self.assertRaises(ProductError):
                    runtime.advance(job, saved)
                runtime.collector.post.side_effect = None
                with self.assertRaises(ProductError) as error:
                    runtime.advance(job, saved)
                self.assertEqual(error.exception.code, code)
                self.assertTrue(runtime.collector.post.call_args.args[0].endswith('/task/fail'))
                self.assertFalse(runtime.collector.post.call_args.args[1]['retry'])
                runtime.search.assert_called_once()
                runtime.collector.upload_realtime.assert_not_called()
