from dataclasses import replace
from datetime import datetime, timedelta, timezone
import importlib.util
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock

from realtime.config import Config
from realtime.proxy_pool import ProxyPool, ProxyRecord
from realtime.product import ProductError


class ProxyAdmissionTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        root = Path(os.environ.get('AIAPP124_ADMISSION_ROOT', 'realtime'))
        spec = importlib.util.spec_from_file_location('realtime.admission_candidate', root / 'middle_live_runtime.py')
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        self.runner = object.__new__(module.LiveRunner)
        self.runner.source = 'google_web'
        self.runner.config = replace(Config(), proxy_cache_dir=self.directory, default_proxy_profile='private')
        self.runner.proxy_pool = ProxyPool(self.runner.config)
        self.runner.store, self.runner.middle, self.runner.collector = Mock(), Mock(), Mock()
        self.runner.save = Mock()
        self.runner.middle.create.return_value = dict(middle_query_id='lq_test', platform_task_ids=['ctask_test'])
        self.job = dict(id='job-test', account_id='account-test', idempotency_key='admission-test',
                        status='queued', response={}, deadline_at=datetime.now(timezone.utc) + timedelta(minutes=10),
                        parameters=dict(source='google_web', query='battery', region='US', language='en', max_items=20))

    def publish(self, protocol='http', age_minutes=0):
        record = ProxyRecord(host='192.0.2.1', port=8080, protocol=protocol,
                             last_checked=(datetime.now(timezone.utc) - timedelta(minutes=age_minutes)).isoformat())
        self.runner.proxy_pool.cache.publish('private', [record], None)
        return record

    def assert_rejected_before_credit_reservation(self):
        self.runner.advance(self.job, admission_only=True)
        self.runner.middle.create.assert_not_called()
        self.runner.collector.register.assert_not_called()
        self.runner.store.finish.assert_called_once_with(
            self.job['id'], 'failed', dict(credit_reservation='not_requested', stage='proxy_pool_unavailable'),
            'proxy_pool_unavailable')
        self.runner.save.assert_not_called()

    def test_missing_cache_fails_before_middle_request(self):
        self.assert_rejected_before_credit_reservation()

    def test_stale_entries_fail_before_middle_request(self):
        self.publish(age_minutes=121)
        self.assert_rejected_before_credit_reservation()

    def test_expired_sync_with_fresh_entries_fails_before_middle_request(self):
        self.publish()
        path = self.runner.proxy_pool.cache.path('private')
        payload = json.loads(path.read_text())
        payload['synced_at'] = (datetime.now(timezone.utc) - timedelta(hours=3)).isoformat()
        path.write_text(json.dumps(payload))
        self.assert_rejected_before_credit_reservation()

    def test_corrupt_cache_fails_before_middle_request(self):
        self.runner.proxy_pool.cache.path('private').write_text('{broken')
        self.assert_rejected_before_credit_reservation()

    def test_fresh_http_and_socks5_inventory_allows_admission_without_allocating(self):
        for protocol in ('http', 'socks5'):
            with self.subTest(protocol=protocol):
                self.publish(protocol)
                self.runner.advance(self.job, admission_only=True)
                self.runner.middle.create.assert_called_once()
                self.runner.store.finish.assert_not_called()
                self.assertEqual(self.runner.proxy_pool._last_used, {})
                self.runner.middle.reset_mock()
                self.job['response'] = {}

    def test_local_cooldown_is_not_missing_inventory(self):
        record = self.publish()
        self.runner.proxy_pool.defer(record.key, 'www.google.com', 60)
        self.runner.advance(self.job, admission_only=True)
        self.runner.middle.create.assert_called_once()
        self.runner.store.finish.assert_not_called()

    def test_new_request_uses_recovered_inventory_without_restart(self):
        self.assert_rejected_before_credit_reservation()
        self.runner.store.reset_mock()
        self.publish()
        self.runner.advance(self.job, admission_only=True)
        self.runner.middle.create.assert_called_once()
        self.runner.store.finish.assert_not_called()

    def test_existing_query_is_not_rejected_by_new_inventory_check(self):
        self.job['response'] = dict(middle_query_id='lq_existing')
        self.runner.advance(self.job, admission_only=True)
        self.runner.middle.create.assert_not_called()
        self.runner.store.finish.assert_not_called()

    def test_unknown_submission_is_reconciled_with_same_identity_when_inventory_expires(self):
        self.publish()

        def unknown(*args, **kwargs):
            self.assertTrue(self.runner.save.call_args.args[1]['middle_submission_started'])
            raise ProductError('middle_transport_unknown', 'unknown', 503)

        self.runner.middle.create.side_effect = unknown
        with self.assertRaises(ProductError):
            self.runner.advance(self.job, admission_only=True)
        self.job['response'] = dict(self.runner.save.call_args.args[1])
        self.publish(age_minutes=121)
        self.runner.middle.create.side_effect = None
        self.runner.advance(self.job, admission_only=True)
        self.assertEqual(self.runner.middle.create.call_count, 2)
        for call in self.runner.middle.create.call_args_list:
            self.assertEqual(call.args[0], self.job['account_id'])
            self.assertEqual(call.args[2], self.job['idempotency_key'])
        self.runner.store.finish.assert_not_called()

    def test_already_collected_snapshot_can_upload_without_proxy(self):
        self.job['response'] = dict(realtime_prepared=True)
        self.runner.advance(self.job, admission_only=True)
        self.runner.middle.create.assert_called_once()
        self.runner.store.finish.assert_not_called()

    def test_non_web_sources_keep_their_own_admission_policy(self):
        self.runner.source = 'google_news'
        self.job['parameters']['source'] = 'google_news'
        self.runner.advance(self.job, admission_only=True)
        self.runner.middle.create.assert_called_once()
        self.runner.store.finish.assert_not_called()

    def test_direct_configuration_does_not_read_proxy_inventory(self):
        self.runner.config = replace(self.runner.config, default_proxy_profile='direct')
        self.runner.proxy_pool = None
        self.runner.advance(self.job, admission_only=True)
        self.runner.middle.create.assert_called_once()
        self.runner.store.finish.assert_not_called()


if __name__ == '__main__':
    unittest.main(verbosity=2)
