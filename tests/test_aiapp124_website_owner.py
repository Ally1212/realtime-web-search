from dataclasses import replace
import importlib.util
import os
from pathlib import Path
import unittest
from unittest.mock import MagicMock, Mock

from realtime.config import Config


class WebsiteOwnershipTests(unittest.TestCase):
    def setUp(self):
        root = Path(os.environ.get('AIAPP124_OWNER_ROOT', 'realtime'))
        spec = importlib.util.spec_from_file_location('realtime.owner_candidate', root / 'middle_direct.py')
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        self.runner = object.__new__(module.DirectTasks)
        self.runner.base, self.runner.collector, self.runner.save = MagicMock(), Mock(agent_id='agent'), Mock()
        self.runner.source, self.runner.platform = 'google_web', 'google_search'
        self.runner.config = replace(Config(), whale_source_platform='google_search',
                                     whale_supported_task_types=('live_query',))
        self.connection = self.runner.base.connect.return_value.__enter__.return_value
        self.task = dict(id='task', task_type='live_query', dataset_id=self.runner.config.whale_dataset_id,
                         source_platform='google_search', required_capabilities=['identity', 'title'],
                         payload=dict(query='battery', region='US', language='en', max_items=20,
                                      live_query_id='lq_test', resource_kind='content', deadline_at='2099-01-01T00:00:00Z'))

    def row(self, status):
        return dict(id='website-job', status=status, response=dict(middle_query_id='lq_test'),
                    parameters=dict(source='google_web'))

    def test_terminal_website_jobs_are_not_adopted_or_researched(self):
        for status in ('cancelled', 'failed', 'succeeded', 'expired'):
            with self.subTest(status=status):
                self.connection.execute.return_value.fetchall.return_value = [self.row(status)]
                self.runner.collector.reset_mock()
                self.assertFalse(self.runner.accept(self.task))
                self.runner.collector.post.assert_called_once_with('/v1/collection/tasks/task/fail',
                    dict(agent_id='agent', message='website_job_already_terminal', retry=False))
                self.runner.save.assert_not_called()
                statements = [call.args[0] for call in self.connection.execute.call_args_list]
                self.assertFalse(any(statement.startswith('UPDATE sf_jobs') for statement in statements))

    def test_active_website_job_stays_owned_by_the_website(self):
        self.connection.execute.return_value.fetchall.return_value = [self.row('running')]
        self.assertFalse(self.runner.accept(self.task))
        self.runner.collector.post.assert_not_called()
        self.runner.save.assert_not_called()
        self.assertTrue(any(call.args[0].startswith('UPDATE sf_jobs')
                            for call in self.connection.execute.call_args_list))

    def test_unrelated_query_is_rejected_without_failing_a_platform_task(self):
        row = self.row('cancelled')
        row['response']['middle_query_id'] = 'lq_unrelated'
        self.connection.execute.return_value.fetchall.return_value = [row]
        with self.assertRaises(ValueError):
            self.runner.accept(self.task)
        self.runner.collector.post.assert_not_called()
        self.runner.save.assert_not_called()


if __name__ == '__main__':
    unittest.main(verbosity=2)
