"""Maps leader ownership and idle availability are service invariants."""
import os
from concurrent.futures import ThreadPoolExecutor
import threading
import unittest
from unittest.mock import MagicMock, Mock, patch
from uuid import uuid4

import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo
import requests

from realtime import maps_worker
from realtime.campaign_store import CampaignStore
from realtime.config import Config
from realtime.middle_direct import DirectTasks
from realtime.middle_maps_collector import MapsCollector
from realtime.product import SCHEMA as PRODUCT_SCHEMA
from scripts.keyword_monitor_acceptance import verify_document, verify_round_deliveries, verify_rounds
from tests.test_middle_keyword import AGENT, KEY, SECOND_UNTIL, fixture_server, Fixture
from tests.test_middle_maps_keyword import maps_task, observation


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
                self.assertEqual(direct.call_args.kwargs['config'].default_proxy_profile, 'direct')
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

    def test_idle_maps_claims_at_most_one_review_task_and_reserves_its_lane(self):
        base = MagicMock()
        connection = base.connect.return_value.__enter__.return_value
        connection.execute.return_value.fetchall.side_effect = [[], [], [], []]
        connection.execute.return_value.fetchone.return_value = {'pending': False}
        collector = Mock(supported_task_types=('live_query', 'keyword_search'))
        collector.post.return_value = {'tasks': []}
        direct = Mock()
        direct.claim.return_value = 'review-task'
        runner = maps_worker.ParallelMapsRunner(base, Mock(collector=collector), direct, 3, Mock())
        with patch.object(maps_worker.time, 'monotonic', side_effect=[100, 102]):
            runner.tick()
            runner.tick()
        direct.claim.assert_called_once_with(['keyword_search'])
        self.assertEqual([call.args[1]['supported_task_types'] for call in collector.post.call_args_list],
                         [['live_query'], ['live_query']])
        self.assertEqual([call.args[1]['limit'] for call in collector.post.call_args_list], [2, 3])

    def test_maps_reviews_without_coverage_dependencies_fail_before_registration(self):
        with patch.dict(os.environ, {'DATABASE_URL': 'test-only'}), \
             patch.object(maps_worker, 'ProductStore'), \
             patch.object(maps_worker, 'config', return_value={
                 'middle_base_url': 'https://middle.example', 'keyword_monitoring_enabled': True,
             }), patch.object(maps_worker.Path, 'read_text', return_value='test-only'), \
             patch.object(maps_worker, 'MapsMiddlePlatformClient'), \
             patch.object(maps_worker, 'MapsCollector') as collector:
            with self.assertRaisesRegex(ValueError, '地图评论采集依赖'):
                maps_worker.main()
        collector.return_value.register.assert_not_called()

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


@unittest.skipUnless(os.getenv('TEST_DATABASE_URL'), 'isolated PostgreSQL required')
class MapsSubscriptionFlowTests(unittest.TestCase):
    def setUp(self):
        self.database = os.environ['TEST_DATABASE_URL']
        self.schema = 'maps_dispatch_' + uuid4().hex
        with psycopg.connect(self.database) as db:
            db.execute(sql.SQL('CREATE SCHEMA {}').format(sql.Identifier(self.schema)))
        self.addCleanup(self.drop_schema)
        self.base = CampaignStore(make_conninfo(self.database, options=f'-c search_path={self.schema}'))
        self.addCleanup(self.base.pool.close)
        with self.base.connect() as db:
            db.execute(PRODUCT_SCHEMA)
            db.execute(maps_worker.SCHEMA)

    def drop_schema(self):
        with psycopg.connect(self.database) as db:
            db.execute(sql.SQL('DROP SCHEMA {} CASCADE').format(sql.Identifier(self.schema)))

    def test_foreign_maps_lease_does_not_consume_local_capacity(self):
        collector = Mock(agent_id=AGENT, supported_task_types=('live_query',))
        collector.post.return_value = {'tasks': []}
        direct = DirectTasks(self.base, collector, source='google_maps')
        direct.save(dict(task=dict(id='foreign', task_type='live_query', leased_by='another-agent')))
        executor = Mock()
        runner = maps_worker.ParallelMapsRunner(self.base, Mock(collector=collector), direct, 2, executor)
        runner.tick()
        executor.submit.assert_not_called()
        self.assertEqual(collector.post.call_args.args[1]['limit'], 2)
        self.assertEqual(maps_worker.active_maps_load(self.base, agent_id=AGENT), 0)
        direct.save(dict(task=dict(id='legacy', task_type='live_query')))
        self.assertEqual(maps_worker.active_maps_load(self.base, agent_id=AGENT), 1)

    def test_two_rounds_through_maps_dispatch_and_fixed_version_readback(self):
        class MapsPlatform(Fixture):
            def route(self, path, body, auth):
                if path == '/v1/collectors/register':
                    assert auth == 'Bearer ' + KEY
                    assert body['supported_task_types'] == ['live_query', 'keyword_search']
                    return 200, {'agent_id': AGENT}
                if path == '/v1/collection/tasks/claim' and body['supported_task_types'] == ['live_query']:
                    assert auth == 'Bearer ' + KEY
                    return 200, {'tasks': []}
                if path == '/v1/collection/subscriptions/fixture-schedule/tasks':
                    assert auth == 'Bearer fixture-consumer'
                    tasks = []
                    for task in (first, second):
                        completion = self.completed[task['id']]
                        result = {**completion['result'], **{name: completion[name] for name in (
                            'collected_count', 'ingested_count', 'duplicate_count', 'checkpoint', 'cursor')}}
                        tasks.append(dict(task, status='succeeded', result=result))
                    return 200, {'tasks': tasks}
                return super().route(path, body, auth)

        first = maps_task()
        first.update(dataset_id='google_maps_raw', created_at='2026-12-01T00:00:00Z')
        second = maps_task()
        second.update(id='maps-reviews-next', dataset_id=first['dataset_id'], created_at='2026-12-01T00:05:00Z')
        second['payload'].update(since='2026-11-30T05:36:50.708314394Z', until=SECOND_UNTIL)
        platform = MapsPlatform([first], dataset_id=first['dataset_id'])
        platform.platform = 'google_maps'
        platform.scope.update(agent_id=AGENT, allowed_platforms=['google_maps'],
                              allowed_task_types=['live_query', 'keyword_search'])
        config = Config(default_proxy_profile='direct', whale_source_platform='google_maps',
                        whale_dataset_id=first['dataset_id'],
                        whale_supported_task_types=('live_query', 'keyword_search'))
        with fixture_server(platform) as url, ThreadPoolExecutor(max_workers=2) as executor:
            collector = MapsCollector('https://middle.example', KEY, supported_task_types=config.whale_supported_task_types)
            collector.base_url = url
            collector.register()
            with patch('realtime.maps_provider.search_reviews', return_value=observation()) as search, \
                 patch('realtime.middle_keyword_runtime.time', return_value=1):
                for incoming in (first, second):
                    if incoming is second:
                        platform.tasks.append(second)
                    direct = DirectTasks(self.base, collector, source='google_maps', config=config)
                    runner = maps_worker.ParallelMapsRunner(self.base, Mock(collector=collector), direct, 2, executor)
                    for _ in range(6):
                        runner.tick()
                        for future in list(runner.direct_jobs.values()):
                            future.result(timeout=5)
                        if incoming['id'] in platform.completed:
                            break
                    self.assertIn(incoming['id'], platform.completed)
            self.assertEqual(search.call_count, 2)
            proofs = []
            with requests.Session() as consumer:
                consumer.headers['Authorization'] = 'Bearer fixture-consumer'
                deliveries = consumer.get(url + '/v1/collection/subscriptions/fixture-schedule/tasks',
                                          timeout=5).json()['tasks']
                rounds = verify_rounds(deliveries)
                next_result = deliveries[-1]['result']
                self.assertEqual((next_result['collected_count'], next_result['ingested_count'],
                                  next_result['duplicate_count']), (2, 1, 1))
                for document in platform.documents.values():
                    endpoint = url + '/v1/documents/' + document['id']
                    record = consumer.get(endpoint, timeout=5).json()['document']
                    version = consumer.get(endpoint + '/versions', timeout=5).json()['versions'][0]
                    content = consumer.get(endpoint + '/content', params={'version_id': version['version_id']},
                                           timeout=5).json()['content']
                    self.assertEqual(content['body'], document.get('body_text', ''))
                    proofs.append(verify_document(record, version, content))
            self.assertEqual(len(verify_round_deliveries(rounds, proofs)), 2)
            self.assertEqual(sorted(proof['body_chars'] for proof in proofs), [0, len('Actual review')])
