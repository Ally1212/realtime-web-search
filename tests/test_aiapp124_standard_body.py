import copy
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import importlib.util
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import MagicMock, Mock, patch
from uuid import uuid4

from realtime.config import Config
from realtime.google_data import digest


class BodyReached(Exception):
    pass


class StandardBodyTests(unittest.TestCase):
    def setUp(self):
        import realtime

        root = Path(os.environ.get('AIAPP124_STANDARD_BODY_ROOT', 'realtime'))
        self.modules = {}
        for name in ('middle_ingest', 'middle_live_runtime', 'middle_direct'):
            spec = importlib.util.spec_from_file_location('realtime.' + name, root / (name + '.py'))
            module = importlib.util.module_from_spec(spec)
            self.enterContext(patch.dict(sys.modules, {spec.name: module}))
            self.enterContext(patch.object(realtime, name, module, create=True))
            spec.loader.exec_module(module)
            self.modules[name] = module
        self.ingest = self.modules['middle_ingest']
        self.runtime = self.modules['middle_live_runtime']
        self.direct = self.modules['middle_direct']
        self.row = dict(query='battery', source='google_web', page=1, completed_at=datetime.now(timezone.utc),
                        request_id=str(uuid4()), campaign_id=str(uuid4()), response={})
        self.item = dict(link='https://example.org/a?srsltid=tracking', title='Observed title', snippet='Observed snippet')
        self.config = replace(Config(), whale_supported_task_types=('live_query',),
                              whale_source_platform='google_search', whale_collector_api_key='test-only')

    def message(self, item=None, **changes):
        row = dict(self.row, **changes)
        return self.ingest.link_message(row, item or self.item, self.config, 'ctask_test', search_snapshot=True)

    def test_body_uses_only_observed_title_host_and_snippet(self):
        _, message = self.message()
        self.assertEqual(message['content']['body_text'], 'Observed title\nexample.org\nObserved snippet')
        self.assertEqual(message['content']['body_format'], 'plain')
        self.assertIn('body', message['provided_capabilities'])
        self.assertEqual(message['discovery']['metadata']['text_role'], 'serp_title_domain_snippet')

    def test_missing_fields_do_not_generate_body_or_advertise_completeness(self):
        for field in ('title', 'snippet'):
            for value in (None, '', ' ', 123):
                with self.subTest(field=field, value=value):
                    _, message = self.message(dict(self.item, **{field: value}))
                    self.assertNotIn('body_text', message['content'])
                    self.assertNotIn('body', message['provided_capabilities'])

    def test_legacy_and_non_web_messages_keep_their_old_semantics(self):
        _, legacy = self.ingest.link_message(self.row, self.item, self.config, 'ctask_test')
        self.assertNotIn('body_text', legacy['content'])
        for source in ('google_news', 'google_trends'):
            _, message = self.message(source=source)
            self.assertNotIn('body_text', message['content'])
            self.assertNotIn('body', message['provided_capabilities'])

    def test_new_body_identity_is_stable_and_does_not_reuse_bodyless_event(self):
        old, _ = self.ingest.link_message(self.row, self.item, self.config, 'ctask_test')
        first, message = self.message()
        second, repeated = self.message()
        self.assertNotEqual(first, old)
        self.assertEqual(first, second)
        self.assertEqual(message, repeated)

    def test_bound_payload_hash_includes_the_exact_body_without_mutating_input(self):
        _, message = self.message()
        before = copy.deepcopy(message)
        record = dict(occurrences=[self.item], completed_at=self.row['completed_at'].isoformat())
        bound = self.runtime.bind_live_observation(message, query_id='lq_test', task_id='ctask_test', record=record)
        envelope = bound['content']['platform_payload']
        self.assertEqual(envelope['search_snapshot_text'], bound['content']['body_text'])
        self.assertEqual(bound['source']['payload_hash'], 'sha256:' + digest(envelope))
        self.assertEqual(message, before)

    def test_registration_advertises_body_only_for_explicit_web_snapshot_mode(self):
        for source, enabled in (('google_web', True), ('google_web', False), ('google_news', False), ('google_news', True)):
            with self.subTest(source=source, enabled=enabled):
                with patch.object(self.ingest, 'collector_endpoint', return_value='https://middle.test'):
                    client = self.ingest.WhaleLinkClient(self.config, source=source, search_snapshots=enabled)
                client.post = Mock(return_value={'agent_id': 'test-agent'})
                client.register()
                payload = client.post.call_args.args[1]
                expected = enabled and source == 'google_web'
                self.assertEqual('body' in payload['declared_capabilities'], expected)
                self.assertEqual(payload['metadata']['body'], expected)
        self.assertNotIn('body', self.ingest.collector_capabilities('google_web'))

    def test_web_task_contract_accepts_body_but_news_does_not(self):
        task = dict(task_type='live_query', dataset_id=self.config.whale_dataset_id,
                    source_platform='google_search', required_capabilities=['identity', 'title', 'body'],
                    payload=dict(query='battery', region='US', language='en', max_items=20,
                                 live_query_id='lq_test', resource_kind='content', deadline_at='2099-01-01T00:00:00Z'))
        result = self.ingest.task_spec(task, self.config, source='google_web')
        self.assertEqual(result['google_pages'], 11)
        task['source_platform'] = 'google_news'
        with self.assertRaises(ValueError):
            self.ingest.task_spec(task, replace(self.config, whale_source_platform='google_news'), source='google_news')

    def test_live_runner_explicitly_enables_snapshot_registration(self):
        with patch.object(self.runtime, 'ProductStore'), patch.object(self.runtime, 'CampaignStore'), \
             patch.object(self.runtime, 'ProxyPool'), patch.object(self.runtime, 'WhaleLinkClient') as client, \
             patch.object(self.runtime, 'SearchMiddlePlatformClient'), patch.object(self.runtime, 'WhaleReadbackClient'):
            self.runtime.LiveRunner(self.config, 'test-only', source='google_web')
        self.assertTrue(client.call_args.kwargs.get('search_snapshots'))

    def test_payload_readback_does_not_claim_standard_body_readback(self):
        runner = object.__new__(self.runtime.LiveRunner)
        runner.source, runner.config, runner.store, runner.stop_campaign = 'google_web', self.config, Mock(), Mock()
        runner.reader = Mock()
        with patch.object(self.runtime, 'verified_record', return_value=dict(completed_at='observed')):
            runner.finish_readback({'id': 'job'}, dict(middle_query_id='lq_test', platform_task_ids=['task'], receipts=[]))
        response = runner.store.finish.call_args.args[2]
        self.assertIs(response.get('standard_body_readback_verified'), False)

    def test_both_collection_entrypoints_explicitly_build_standard_body(self):
        row = dict(self.row, classification='results', http_status=200,
                   response={'organic_results': [self.item]})
        spec = dict(google_pages=11, max_items=1, page_size=10, options={}, keywords=['battery'], sources=['google_web'])
        record = dict(occurrences=[], completed_at=row['completed_at'].isoformat())

        def build(*args, **kwargs):
            self.assertIs(kwargs.get('search_snapshot'), True)
            raise BodyReached()

        runner = object.__new__(self.runtime.LiveRunner)
        runner.source, runner.config = 'google_web', self.config
        runner.store, runner.links, runner.save = MagicMock(), MagicMock(), Mock()
        runner.store.base.connect.return_value.__enter__.return_value.execute.return_value.fetchone.return_value = dict(
            campaign_id=row['campaign_id'], status='running')
        runner.links.connect.return_value.__enter__.return_value.execute.return_value.fetchall.return_value = [row]
        job = dict(id='job', parameters={'query': 'battery'}, deadline_at=datetime.now(timezone.utc) - timedelta(seconds=1))
        state = dict(task={'payload': {'max_items': 1, 'deadline_at': '2099-01-01T00:00:00Z'}}, platform_task_ids=['task'])
        with patch.object(self.runtime, 'task_spec', return_value=spec), \
             patch.object(self.runtime, 'selected_pages', return_value=[(row, [self.item], row)]), \
             patch.object(self.runtime, 'combined_observation', return_value=record), \
             patch.object(self.runtime, 'observation_quality', return_value={}), \
             patch.object(self.runtime, 'link_message', side_effect=build):
            with self.assertRaises(BodyReached):
                runner.collect(job, state)

        direct = object.__new__(self.direct.DirectTasks)
        direct.source, direct.platform, direct.config = 'google_web', 'google_search', self.config
        direct.base, direct.save = MagicMock(), Mock()
        direct.base.connect.return_value.__enter__.return_value.execute.return_value.fetchall.return_value = [row]
        state = dict(task={'id': 'task', 'payload': {'live_query_id': 'lq_test', 'deadline_at': '2099-01-01T00:00:00Z'}},
                     web_hard_deadline_at=0, collection_deadline_at=0)
        with patch.object(self.direct, 'task_spec', return_value=spec), \
             patch.object(self.runtime, 'selected_pages', return_value=[(row, [self.item], row)]), \
             patch.object(self.runtime, 'observation_quality', return_value={}), \
             patch('realtime.customer_data.project', return_value=dict(record)), \
             patch.object(self.direct, 'link_message', side_effect=build):
            with self.assertRaises(BodyReached):
                direct.collect(state)


if __name__ == '__main__':
    unittest.main(verbosity=2)
