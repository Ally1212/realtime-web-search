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


class DomainLabelsTests(unittest.TestCase):
    def setUp(self):
        import realtime

        root = Path(os.environ.get('AIAPP124_DOMAIN_ROOT', 'realtime'))
        self.modules = {}
        for name in ('google_serp_domains', 'middle_live_runtime', 'middle_direct'):
            spec = importlib.util.spec_from_file_location('realtime.' + name, root / (name + '.py'))
            module = importlib.util.module_from_spec(spec)
            self.enterContext(patch.dict(sys.modules, {spec.name: module}))
            self.enterContext(patch.object(realtime, name, module, create=True))
            spec.loader.exec_module(module)
            self.modules[name] = module
        self.domains = self.modules['google_serp_domains']
        self.runtime = self.modules['middle_live_runtime']
        self.direct = self.modules['middle_direct']
        self.clock = datetime.now(timezone.utc)
        self.snapshot = dict(source_as_of=self.clock.isoformat(), archive_sha256='a' * 64,
                             ranks={'reddit.com': 112})

    def test_annotation_accepts_one_pinned_snapshot_without_reloading(self):
        record = dict(occurrences=[dict(url=dict(normalized_url='https://old.reddit.com/thread'))])
        with patch.object(self.domains, 'load_snapshot', side_effect=AssertionError('snapshot reloaded')):
            self.domains.annotate(record, snapshot=self.snapshot, now=self.clock)
        labels = record['occurrences'][0]['domain_classification']
        self.assertEqual(labels['tranco_rank'], 112)
        self.assertTrue(labels['is_forum_or_ugc'])
        self.assertEqual(labels['tranco_archive_sha256'], 'a' * 64)
        self.assertEqual(labels['forum_list_version'], 'searchflow-ugc35-1')

    def test_missing_or_stale_snapshot_never_claims_a_low_authority_domain(self):
        for snapshot in (None, dict(self.snapshot, source_as_of=(self.clock - timedelta(days=3)).isoformat())):
            with self.subTest(snapshot=snapshot):
                record = dict(occurrences=[dict(url=dict(normalized_url='https://unknown.example/'))])
                with patch.object(self.domains, 'load_snapshot', side_effect=AssertionError('snapshot reloaded')):
                    self.domains.annotate(record, snapshot=snapshot, now=self.clock)
                self.assertIsNone(record['occurrences'][0]['domain_classification']['is_low_authority_domain'])

    def test_both_collectors_annotate_before_building_persisted_messages(self):
        item = dict(link='https://old.reddit.com/thread', title='Observed title', snippet='Observed snippet')
        row = dict(query='battery', source='google_web', page=1, completed_at=self.clock,
                   request_id=str(uuid4()), campaign_id=str(uuid4()), classification='results', http_status=200,
                   response={'organic_results': [item]})
        occurrence = dict(request_id=row['request_id'], source_record_hash=digest(item),
                          url=dict(normalized_url=item['link']))
        record = dict(source='google_web', occurrences=[occurrence], completed_at=self.clock.isoformat())
        config = replace(Config(), whale_source_platform='google_search')
        spec = dict(google_pages=11, max_items=1, page_size=10, options={}, keywords=['battery'], sources=['google_web'])

        class ReachedMessage(Exception):
            pass

        def reached(*args, **kwargs):
            labels = record['occurrences'][0].get('domain_classification', {})
            self.assertEqual(labels.get('tranco_rank'), 112)
            raise ReachedMessage()

        runner = object.__new__(self.runtime.LiveRunner)
        runner.source, runner.config = 'google_web', config
        runner.store, runner.links, runner.save = MagicMock(), MagicMock(), Mock()
        runner.store.base.connect.return_value.__enter__.return_value.execute.return_value.fetchone.return_value = dict(
            campaign_id=row['campaign_id'], status='running')
        runner.links.connect.return_value.__enter__.return_value.execute.return_value.fetchall.return_value = [row]
        job = dict(id='job', parameters={'query': 'battery'}, deadline_at=self.clock - timedelta(seconds=1))
        state = dict(task={'payload': {'max_items': 1, 'deadline_at': '2099-01-01T00:00:00Z'}}, platform_task_ids=['task'])
        with patch.object(self.runtime, 'task_spec', return_value=spec), \
             patch.object(self.runtime, 'selected_pages', return_value=[(row, [item], row)]), \
             patch.object(self.runtime, 'combined_observation', return_value=record), \
             patch.object(self.runtime, 'observation_quality', return_value={}), \
             patch.object(self.domains, 'load_snapshot', return_value=self.snapshot), \
             patch.object(self.runtime, 'link_message', side_effect=reached):
            with self.assertRaises(ReachedMessage):
                runner.collect(job, state)

        record['occurrences'][0].pop('domain_classification', None)
        direct = object.__new__(self.direct.DirectTasks)
        direct.source, direct.platform, direct.config = 'google_web', 'google_search', config
        direct.base, direct.save = MagicMock(), Mock()
        direct.base.connect.return_value.__enter__.return_value.execute.return_value.fetchall.return_value = [row]
        state = dict(task={'id': 'task', 'payload': {'live_query_id': 'lq_test', 'deadline_at': '2099-01-01T00:00:00Z'}},
                     web_hard_deadline_at=0, collection_deadline_at=0)
        with patch.object(self.direct, 'task_spec', return_value=spec), \
             patch.object(self.runtime, 'selected_pages', return_value=[(row, [item], row)]), \
             patch.object(self.runtime, 'observation_quality', return_value={}), \
             patch('realtime.customer_data.project', return_value=record), \
             patch.object(self.direct, 'load_snapshot', return_value=self.snapshot), \
             patch.object(self.direct, 'link_message', side_effect=reached):
            with self.assertRaises(ReachedMessage):
                direct.collect(state)

    def test_persisted_envelope_retains_labels_and_hash_after_snapshot_changes(self):
        record = dict(source='google_web', occurrences=[dict(url=dict(normalized_url='https://old.reddit.com/thread'))],
                      completed_at=self.clock.isoformat())
        self.domains.annotate(record, snapshot=self.snapshot, now=self.clock)
        message = dict(content=dict(external_content_id='test', body_text='Observed title\nold.reddit.com\nObserved snippet'),
                       source={})
        bound = self.runtime.bind_live_observation(message, query_id='lq_test', task_id='task', record=record)
        frozen = copy.deepcopy(bound)
        self.domains.annotate(copy.deepcopy(record), snapshot=dict(self.snapshot, ranks={'reddit.com': 113}), now=self.clock)
        self.assertEqual(bound, frozen)
        self.assertEqual(bound['source']['payload_hash'], 'sha256:' + digest(bound['content']['platform_payload']))
        self.assertEqual(bound['content']['platform_payload']['record']['occurrences'][0]['domain_classification']['tranco_rank'], 112)


if __name__ == '__main__':
    unittest.main(verbosity=2)
