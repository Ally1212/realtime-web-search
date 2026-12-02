import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, Mock, patch

from realtime.config import Config
from realtime.middle_collector import image_conditions
from realtime.middle_direct import DirectTasks
from realtime.middle_ingest import WhaleLinkClient, collector_capabilities
from realtime.middle_live_runtime import LiveRunner
from realtime.product import ProductError


class ImageRuntimeRetirementTests(unittest.TestCase):
    def test_live_image_collection_rejects_before_task_binding(self):
        runner = object.__new__(LiveRunner)
        runner.source = 'google_images'
        runner.store = Mock()
        with self.assertRaises(ProductError) as error:
            runner.collect({}, {})
        self.assertEqual(error.exception.code, 'google_images_retired')
        runner.store.assert_not_called()
        self.assertEqual(runner.store.mock_calls, [])

    def test_unbound_image_job_fails_without_requesting_middle_credits(self):
        runner = object.__new__(LiveRunner)
        runner.source = 'google_images'
        runner.middle, runner.store, runner.stop_campaign = Mock(), Mock(), Mock()
        job = dict(id='synthetic', status='queued', response={})
        runner.advance(job)
        self.assertEqual(runner.middle.mock_calls, [])
        runner.store.finish.assert_called_once_with('synthetic', 'failed',
            dict(credit_reservation='not_requested', stage='google_images_retired'), 'google_images_retired')

    def test_bound_image_job_waits_for_middle_cancellation_before_finishing(self):
        runner = object.__new__(LiveRunner)
        runner.source = 'google_images'
        runner.middle, runner.store, runner.stop_campaign = Mock(), Mock(), Mock()
        job = dict(id='synthetic', status='running', response=dict(middle_query_id='lq_synthetic'))
        runner.middle.cancel.return_value = dict(platform_status='running')
        with self.assertRaises(ProductError) as error:
            runner.advance(job)
        self.assertEqual(error.exception.code, 'middle_cancellation_pending')
        runner.store.finish.assert_not_called()
        runner.stop_campaign.assert_not_called()
        runner.middle.cancel.return_value = dict(platform_status='canceled')
        runner.advance(job)
        self.assertEqual(job['response']['retirement_middle_status'], 'canceled')
        runner.stop_campaign.assert_called_once_with(job['response'], 'failed')
        runner.store.finish.assert_called_once_with('synthetic', 'failed', job['response'],
                                                   'google_images_retired')

    def test_direct_saved_image_rejects_before_heartbeat_or_ingest(self):
        runner = object.__new__(DirectTasks)
        runner.platform = 'google_search'
        runner.collector, runner.pulse = Mock(), Mock()
        state = dict(task=dict(id='ctask_old', payload=dict(conditions=image_conditions())))
        with self.assertRaises(ProductError) as error:
            runner.advance(state)
        self.assertEqual(error.exception.code, 'google_images_retired')
        runner.pulse.assert_not_called()
        self.assertEqual(runner.collector.mock_calls, [])

    def test_image_registration_is_denied_before_capabilities_are_published(self):
        client = WhaleLinkClient(Config(whale_collector_api_key='synthetic'), source='google_images')
        client.post = Mock()
        with self.assertRaises(ProductError) as error:
            client.register()
        self.assertEqual(error.exception.code, 'google_images_retired')
        client.post.assert_not_called()

    def test_dedicated_retired_direct_runner_does_not_claim_new_tasks(self):
        runner = object.__new__(DirectTasks)
        runner.source = runner.platform = 'google_images'
        runner.base, runner.collector = MagicMock(), Mock()
        runner.collector.post.return_value = dict(tasks=[])
        runner.ready_task = Mock(return_value=None)
        runner.base.connect.return_value.__enter__.return_value.execute.return_value.fetchone.return_value = None
        self.assertFalse(runner.poll(allow_claim=True))
        runner.collector.post.assert_not_called()

    def test_existing_image_retry_is_failed_without_recollection(self):
        runner = object.__new__(DirectTasks)
        runner.source, runner.platform = 'google_web', 'google_search'
        runner.base, runner.collector = MagicMock(), Mock(agent_id='synthetic')
        runner.save, runner.stop = Mock(), Mock()
        runner.collect = Mock()
        state = dict(task=dict(id='ctask_old', payload=dict(conditions=image_conditions())),
                     retry_at=(datetime.now(timezone.utc) + timedelta(hours=1)).isoformat())
        runner.ready_task = Mock(return_value=dict(state=state))
        self.assertTrue(runner.poll(allow_claim=False, report_load=False))
        runner.collect.assert_not_called()
        runner.collector.post.assert_called_once_with('/v1/collection/tasks/ctask_old/fail',
            dict(agent_id='synthetic', message='google_images_retired', retry=False))
        runner.save.assert_called_with(state, 'failed')

    def test_live_web_registration_uses_web_capabilities_not_assets(self):
        config = replace(Config(), whale_source_platform='google_search', default_proxy_profile='direct')
        with patch('realtime.middle_live_runtime.ProductStore'), \
             patch('realtime.middle_live_runtime.CampaignStore'), \
             patch('realtime.middle_live_runtime.WhaleLinkClient') as collector, \
             patch('realtime.middle_live_runtime.SearchMiddlePlatformClient'), \
             patch('realtime.middle_live_runtime.WhaleReadbackClient'):
            LiveRunner(config, 'synthetic')
        self.assertEqual(collector.call_args.kwargs['source'], 'google_web')
        self.assertNotIn('assets', collector_capabilities('google_web'))
        self.assertNotIn('condition:other', collector_capabilities('google_web'))

if __name__ == '__main__':
    unittest.main()
