"""Maps leader ownership and idle availability are service invariants."""
import os
from concurrent.futures import ThreadPoolExecutor
import threading
import unittest
from unittest.mock import MagicMock, Mock, patch
from realtime import maps_worker


class MapsWorkerTests(unittest.TestCase):
    def exercise(self, acquired):
        store = MagicMock()
        schema, leader, load = MagicMock(), MagicMock(), MagicMock()
        leader.execute.return_value.fetchone.return_value = {'acquired': acquired}
        load.execute.return_value.fetchone.return_value = {'busy': False}
        store.base.connect.side_effect = [schema, leader, load, load]
        for connection in (schema, leader, load):
            connection.__enter__.return_value = connection
        with patch.dict(os.environ, {'DATABASE_URL': 'test-only'}), \
             patch.object(maps_worker, 'ProductStore', return_value=store), \
             patch.object(maps_worker, 'config', return_value={'middle_base_url': 'https://middle.example'}), \
             patch.object(maps_worker.Path, 'read_text', return_value='test-only'), \
             patch.object(maps_worker, 'MapsMiddlePlatformClient'), \
             patch.object(maps_worker, 'MapsCollector') as collector, \
             patch('realtime.middle_direct.DirectTasks') as direct, \
             patch.object(maps_worker, 'process_middle_pending') as process, \
             patch.object(maps_worker.time, 'sleep', side_effect=KeyboardInterrupt):
            direct.return_value.poll.return_value = False
            if acquired:
                with self.assertRaises(KeyboardInterrupt):
                    maps_worker.main()
                collector.return_value.register.assert_called_once()
                collector.return_value.heartbeat.assert_called_once_with(0)
                process.assert_called_once()
            else:
                with self.assertRaisesRegex(RuntimeError, 'already running'):
                    maps_worker.main()
                collector.return_value.register.assert_not_called()
                collector.return_value.heartbeat.assert_not_called()
                process.assert_not_called()

    def test_idle_leader_stays_available_to_middle(self):
        self.exercise(True)

    def test_second_worker_cannot_register_or_claim(self):
        self.exercise(False)

    def test_website_work_leaves_spare_maps_capacity_for_keyword_dispatch(self):
        for lanes, enable_keywords, keyword_running, expected in (
                (2, True, False, True), (1, True, False, False),
                (2, False, False, False), (3, True, True, False)):
            with self.subTest(lanes=lanes, enable_keywords=enable_keywords, keyword_running=keyword_running):
                base = MagicMock()
                connection = base.connect.return_value.__enter__.return_value
                running = [{'task_id': 'monitoring', 'keyword': True, 'retry_at': None}] if keyword_running else []
                connection.execute.return_value.fetchall.side_effect = [
                    [{'id': 'website', 'bound': True, 'retry_at': None}], running]
                connection.execute.return_value.fetchone.return_value = {'pending': False}
                collector = Mock(supported_task_types=('live_query', 'keyword_search') if enable_keywords else ('live_query',))
                direct = Mock()
                runner = maps_worker.ParallelMapsRunner(base, Mock(collector=collector), direct, lanes, Mock())
                runner.tick()
                collector.post.assert_not_called()
                if expected:
                    direct.claim.assert_called_once_with(['keyword_search'])
                else:
                    direct.claim.assert_not_called()

    def test_slow_binding_does_not_block_dispatcher_or_dispatch_same_job_twice(self):
        base = MagicMock()
        connection = base.connect.return_value.__enter__.return_value
        connection.execute.return_value.fetchall.side_effect = [
            [{'id': 'job', 'bound': False, 'retry_at': None}], [],
            [{'id': 'job', 'bound': False, 'retry_at': None}], []]
        connection.execute.return_value.fetchone.return_value = {'pending': False}
        entered, release, tick_done = threading.Event(), threading.Event(), threading.Event()

        def step(*args, **kwargs):
            entered.set()
            release.wait(3)

        with ThreadPoolExecutor(max_workers=2) as executor:
            phases = Mock(collector=Mock(supported_task_types=('live_query',)))
            runner = maps_worker.ParallelMapsRunner(base, phases, Mock(), 2, executor)
            runner.step = Mock(side_effect=step)
            dispatch = threading.Thread(target=lambda: (runner.tick(), tick_done.set()))
            dispatch.start()
            try:
                self.assertTrue(entered.wait(1))
                self.assertTrue(tick_done.wait(.5), 'Binding blocked the leader heartbeat loop')
                runner.tick()
                runner.step.assert_called_once_with('job', prepare_only=True)
            finally:
                release.set()
                dispatch.join(4)
