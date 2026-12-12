import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, Mock, call, patch

from realtime.middle_live_runtime import LiveRunner


class IdleDispatchTests(unittest.TestCase):
    def test_maps_attachment_cannot_overlap_the_original_maps_worker(self):
        runner = object.__new__(LiveRunner)
        runner.source = 'google_web'
        runner.additional_sources = {'google_maps': ('maps-consumer', 'maps-source')}
        runner.store, runner.collector = MagicMock(), Mock()
        leader = runner.store.base.connect.return_value.__enter__.return_value
        leader.execute.return_value.fetchone.side_effect = [{'acquired': True}, {'acquired': False}]
        with patch.dict('os.environ', SEARCHFLOW_WEB_COLLECTION_SLOTS='1'):
            with self.assertRaisesRegex(RuntimeError, 'already running'):
                runner.run()
        self.assertEqual([call.args[1] for call in leader.execute.call_args_list
                          if 'pg_try_advisory_lock' in call.args[0]], [(11,), (21,)])
        runner.collector.register.assert_not_called()

    def test_whale_dispatch_is_polled_without_website_jobs(self):
        runner = object.__new__(LiveRunner)
        runner.source = 'google_news'
        runner.store, runner.collector = MagicMock(), Mock()
        runner.config = Mock()
        leader, db = MagicMock(), MagicMock()
        leader.__enter__.return_value = leader
        db.__enter__.return_value = db
        leader.execute.return_value.fetchone.return_value = {'acquired': True}
        db.execute.return_value.fetchall.return_value = []
        runner.store.base.connect.side_effect = [leader, db]
        direct = Mock()
        direct.poll.return_value = False
        with patch('realtime.middle_live_runtime.time.sleep', side_effect=KeyboardInterrupt), \
             patch('realtime.middle_direct.DirectTasks', return_value=direct, create=True):
            with self.assertRaises(KeyboardInterrupt):
                runner.run()
        direct.poll.assert_called_once_with(allow_claim=True)

    def test_multi_source_runner_cannot_overlap_an_existing_platform_runner(self):
        runner = object.__new__(LiveRunner)
        runner.source = 'google_web'
        runner.additional_sources = {'google_trends': ('consumer', 'existing-trends-source')}
        runner.store, runner.collector = MagicMock(), Mock()
        leader = runner.store.base.connect.return_value.__enter__.return_value
        leader.execute.return_value.fetchone.side_effect = [{'acquired': True}, {'acquired': False}]
        with self.assertRaisesRegex(RuntimeError, 'already running'):
            runner.run()
        self.assertEqual([call.args[1] for call in leader.execute.call_args_list
                          if 'pg_try_advisory_lock' in call.args[0]], [(11,), (13,)])
        runner.collector.register.assert_not_called()

    def test_web_website_work_does_not_block_other_platform_claims(self):
        runner = object.__new__(LiveRunner)
        runner.source = 'google_web'
        runner.additional_sources = {'google_news': ('news-key', 'news-source'),
                                     'google_trends': ('trends-key', 'trends-source')}
        runner.store, runner.collector, runner.config = MagicMock(), Mock(), Mock(default_proxy_profile='direct')
        runner.realtime_precollection = MagicMock()
        runner.advance = Mock()
        leader, database = MagicMock(), MagicMock()
        leader.__enter__.return_value = leader
        database.__enter__.return_value = database
        leader.execute.return_value.fetchone.return_value = {'acquired': True}
        job = dict(id='web', parameters={'source': 'google_web'}, status='running', response={},
                   deadline_at=datetime.now(timezone.utc) + timedelta(minutes=1))
        database.execute.return_value.fetchall.return_value = [job]
        runner.store.base.connect.side_effect = [leader, database, database, database]
        dispatch = {source: Mock() for source in ('google_web', 'google_news', 'google_trends')}
        for queue in dispatch.values():
            queue.poll.return_value = False
        runner.source_runners = Mock(return_value=({'google_web': runner}, dispatch))
        with patch.dict('os.environ', SEARCHFLOW_WEB_COLLECTION_SLOTS='1'), \
             patch('realtime.middle_live_runtime.wait_for_web_queue', side_effect=[None, None, KeyboardInterrupt]):
            with self.assertRaises(KeyboardInterrupt):
                runner.run()
        dispatch['google_web'].poll.assert_called_once_with(allow_claim=False)
        dispatch['google_news'].poll.assert_called_once_with(allow_claim=True)
        dispatch['google_trends'].poll.assert_called_once_with(allow_claim=True)
        self.assertEqual(runner.advance.call_count, 3)

    def test_keyword_only_run_never_reads_or_advances_website_jobs(self):
        runner = object.__new__(LiveRunner)
        runner.source, runner.live_enabled = 'google_web', False
        runner.store, runner.collector, runner.config = MagicMock(), Mock(), Mock(default_proxy_profile='direct')
        runner.realtime_precollection = Mock()
        leader, database = MagicMock(), MagicMock()
        leader.__enter__.return_value = leader
        database.__enter__.return_value = database
        leader.execute.return_value.fetchone.return_value = {'acquired': True}
        runner.store.base.connect.side_effect = [leader, database]
        queue = Mock()
        queue.poll.return_value = False
        runner.source_runners = Mock(return_value=({'google_web': runner}, {'google_web': queue}))
        with patch.dict('os.environ', SEARCHFLOW_WEB_COLLECTION_SLOTS='1'), \
             patch('realtime.middle_live_runtime.wait_for_web_queue', side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                runner.run()
        queue.poll.assert_called_once_with(allow_claim=True)
        database.execute.assert_not_called()
        runner.realtime_precollection.assert_not_called()

from realtime.middle_direct import DirectTasks, maps_parameters
from realtime.product import ProductError


class DirectStateTests(unittest.TestCase):
    def test_collectors_require_the_original_task_and_expected_control_or_terminal_state(self):
        from realtime.config import Config
        from realtime.middle_ingest import WhaleLinkClient
        from realtime.middle_maps_collector import MapsCollector

        session = Mock()
        clients = [WhaleLinkClient(Config(whale_collector_api_key='test'), session=session),
                   MapsCollector('https://middle.test', 'test', session=session)]
        for client in clients:
            for action, body in (
                    ('heartbeat', {'task_id': 'other', 'control_signal': 'none'}),
                    ('heartbeat', {'task_id': 'task', 'control_signal': 'unknown'}),
                    ('complete', {}),
                    ('complete', {'task': {'id': 'other', 'status': 'succeeded'}}),
                    ('complete', {'task': {'id': 'task', 'status': 'running'}}),
                    ('fail', {'task': {'id': 'other', 'status': 'failed'}})):
                with self.subTest(client=type(client).__name__, action=action, body=body):
                    session.post.reset_mock()
                    session.post.return_value = Mock(status_code=200, json=Mock(return_value=body))
                    with self.assertRaises(ProductError) as raised:
                        client.post('/v1/collection/tasks/task/' + action, {})
                    self.assertEqual(raised.exception.code, 'middle_transport_unknown')
                    session.post.assert_called_once()
            session.post.return_value = Mock(status_code=200, json=Mock(side_effect=ValueError('private')))
            with self.assertRaises(ProductError) as malformed:
                client.post('/v1/collection/tasks/task/complete', {})
            self.assertEqual(malformed.exception.code, 'middle_transport_unknown')
            self.assertNotIn('private', str(malformed.exception))

    def test_collector_transports_preserve_documented_conflict_and_retry_after(self):
        from realtime.config import Config
        from realtime.middle_ingest import WhaleLinkClient
        from realtime.middle_maps_collector import MapsCollector

        session = Mock()
        clients = [
            WhaleLinkClient(Config(whale_collector_api_key='test'), session=session),
            MapsCollector('https://middle.test', 'test', session=session),
        ]
        for client in clients:
            for body, expected in [
                ({'error': 'live_results_pending'}, 'live_results_pending'),
                ({'error': {'code': 'task_lease_lost'}}, 'task_lease_lost'),
                ({'code': 'some_internal_detail'}, ''),
            ]:
                with self.subTest(client=type(client).__name__, expected=expected):
                    session.post.return_value = Mock(status_code=409, headers={'Retry-After': '12'},
                                                     json=Mock(return_value=body))
                    with self.assertRaises((RuntimeError, ProductError)) as raised:
                        client.post('/v1/collection/tasks/ctask_abc/complete', {})
                    self.assertEqual(raised.exception.status_code, 409)
                    self.assertEqual(raised.exception.whale_code, expected)
                    self.assertEqual(raised.exception.whale_retry_after, '12')

    def runner(self):
        r = object.__new__(DirectTasks)
        r.source = 'google_maps'
        r.platform = 'google_maps'
        r.collector = Mock(agent_id='agent')
        r.collector.post.return_value = {}
        r.save, r.stop, r.collect = Mock(), Mock(), Mock()
        return r

    def state(self):
        return dict(task=dict(id='ctask_abc', payload={'live_query_id':'lq_abc', 'deadline_at':'2099-12-07T00:00:00Z'}), messages=[dict(dataset_id='google_maps_raw', source=dict(source_platform='google_maps', source_name='test',source_record_key='event'),content={})])

    def receipt(self, status):
        return dict(dataset_id='google_maps_raw',source_platform='google_maps',source_name='test',source_record_key='event',status=status,document_id='doc',version_id='ver')

    def test_web_completion_reports_why_a_hundred_item_query_returned_less(self):
        runtime = self.runner()
        runtime.platform = 'google_search'
        state = self.state()
        state['web_partial'] = True
        state['messages'][0]['content']['platform_payload'] = {'record': {'collection_coverage': {
            'requested_max_items': 100, 'entity_unit': 'links', 'delivered_entities': 1,
            'stop_reason': 'partial_failure', 'interruption_code': 'google_captcha',
            'page_budget': 11, 'failed_pages': [3, 7, 11], 'missing_pages': [3, 7, 11],
        }}}
        with patch('realtime.middle_ingest.processing_receipts', return_value=[self.receipt('accepted')]):
            runtime.advance(state)
        result = next(c.args[1]['result'] for c in runtime.collector.post.call_args_list
                      if c.args[0].endswith('/complete'))
        self.assertEqual(result['document_ids'], ['doc'])
        self.assertEqual(result['returned_count'], 1)
        self.assertTrue(result['partial'])
        self.assertFalse(result['scope_complete'])
        self.assertEqual(result['collection_coverage']['requested_max_items'], 100)
        self.assertEqual(result['collection_coverage']['failed_pages'], [3, 7, 11])
        self.assertEqual(result['collection_coverage']['interruption_code'], 'google_captcha')

    def test_maps_direct_reports_the_provider_error_code(self):
        runtime = self.runner()
        runtime.base = MagicMock()
        state = self.state()
        state.pop('messages')
        db = runtime.base.connect.return_value.__enter__.return_value
        db.execute.return_value.fetchone.return_value = {'state': state}
        with patch.object(runtime, 'advance', side_effect=ProductError('maps_invalid_response', 'provider detail', 502)):
            runtime.poll(allow_claim=False)
        report = next(c.args[1] for c in runtime.collector.post.call_args_list if c.args[0].endswith('/fail'))
        self.assertEqual(report['message'], 'maps_invalid_response: provider detail')
        self.assertEqual(state['failure_code'], 'maps_invalid_response')

    def test_keyword_trends_completion_keeps_document_and_point_counts_distinct(self):
        runtime = self.runner()
        runtime.platform = 'google_trends'
        state = self.state()
        coverage = dict(requested_max_items=100, entity_unit='trend_series', delivered_entities=1,
                        point_count=93, stop_reason='trend_series_collected')
        state['messages'][0]['content']['platform_payload'] = {'record': {'collection_coverage': coverage}}
        with patch('realtime.middle_ingest.processing_receipts', return_value=[self.receipt('accepted')]):
            runtime.advance(state)
        completion = next(c.args[1] for c in runtime.collector.post.call_args_list if c.args[0].endswith('/complete'))
        self.assertEqual(completion['collected_count'], 1)
        self.assertEqual(completion['result']['document_ids'], ['doc'])
        self.assertEqual(completion['result']['collection_coverage'], coverage)

    def test_invalid_trends_conditions_are_reported_without_contacting_google(self):
        from realtime.config import Config

        runtime = self.runner()
        runtime.source = runtime.platform = 'google_trends'
        runtime.config = Config(whale_supported_task_types=('live_query',),
                                whale_source_platform='google_trends', whale_dataset_id='social_media_raw')
        runtime.base = MagicMock()
        state = {'task': dict(id='ctask_abc', task_type='live_query', dataset_id='social_media_raw',
                              source_platform='google_trends', payload=dict(resource_kind='content',
                              live_query_id='lq_abc', query='OpenAI', conditions=[dict(name='unknown')], deadline_at='2099-12-07T00:00:00Z'))}
        db = runtime.base.connect.return_value.__enter__.return_value
        db.execute.return_value.fetchone.return_value = {'state': state}
        with patch.object(runtime, 'collect', wraps=DirectTasks.collect.__get__(runtime)), \
             patch('realtime.serp_worker.run_serp_campaign') as collect:
            runtime.poll(allow_claim=False)
        collect.assert_not_called()
        report = next(c.args[1] for c in runtime.collector.post.call_args_list if c.args[0].endswith('/fail'))
        self.assertEqual(report['message'], 'invalid_trends_conditions')
        self.assertEqual(state['failure_code'], 'invalid_trends_conditions')

    def test_queued_receipts_never_complete_and_restart_does_not_recollect(self):
        r=self.runner();state=self.state()
        r.collector.post.side_effect=[{},dict(receipts=[self.receipt('queued')])]
        r.advance(state)
        r.collect.assert_not_called()
        self.assertFalse(any(call.args[0].endswith('/complete') for call in r.collector.post.call_args_list))
        r.collector.post.side_effect=[{},dict(receipts=[self.receipt('accepted')]),{},{}]
        r.advance(state)
        r.collect.assert_not_called()
        self.assertEqual(state['stage'],'succeeded')
        self.assertEqual(r.save.call_args.args[1],'succeeded')
        self.assertEqual(r.collector.post.call_args.args[1]['result']['document_ids'],['doc'])

    def test_collection_is_saved_before_upload_and_uses_realtime(self):
        r=self.runner(); state=self.state(); messages=state.pop('messages')
        r.collect.return_value=messages
        r.collector.post.side_effect=[{},dict(receipts=[self.receipt('unknown')])]
        r.advance(state)
        r.collector.upload_realtime.assert_called_once()
        self.assertEqual(r.collector.upload_realtime.call_args.args, (messages,))
        r.collector.upload_realtime.call_args.kwargs['before_submit']()
        self.assertIn('ingest_started_at', state)
        self.assertEqual(r.save.call_args.args[0]['messages'],messages)

    def test_pending_completion_keeps_heartbeating_until_retry_after(self):
        r = self.runner()
        state = self.state()
        r.base = MagicMock()
        r.base.connect.return_value.__enter__.return_value.execute.return_value.fetchone.return_value = {'state': state}
        completed = []

        def post(path, payload):
            if path.endswith('/receipts'):
                return {'receipts': [self.receipt('accepted')]}
            if path.endswith('/complete'):
                completed.append(payload)
                if len(completed) == 1:
                    error = RuntimeError('Whale HTTP 409')
                    error.status_code = 409
                    error.whale_code = 'live_results_pending'
                    error.whale_retry_after = '30'
                    raise error
            return {}

        r.collector.post.side_effect = post
        started = datetime(2026, 11, 18, tzinfo=timezone.utc)
        with patch('realtime.middle_direct.datetime', wraps=datetime) as clock:
            clock.now.return_value = started
            r.poll(allow_claim=False)
            self.assertEqual(state['stage'], 'completion_pending')
            heartbeats = r.collector.post.call_count
            clock.now.return_value = started + timedelta(seconds=10)
            r.poll(allow_claim=False)
            self.assertEqual(r.collector.post.call_count, heartbeats + 1)
            self.assertTrue(r.collector.post.call_args.args[0].endswith('/heartbeat'))
            self.assertEqual(len(completed), 1)
            clock.now.return_value = started + timedelta(seconds=34)
            r.poll(allow_claim=False)

        self.assertEqual(completed[0], completed[1])
        self.assertEqual(r.save.call_args.args[1], 'succeeded')
        r.collect.assert_not_called()
        r.collector.upload_realtime.assert_not_called()

    def test_explicit_lease_loss_stops_completion(self):
        r = self.runner()
        state = self.state()
        r.base = MagicMock()
        r.base.connect.return_value.__enter__.return_value.execute.return_value.fetchone.return_value = {'state': state}
        error = RuntimeError('Whale HTTP 409')
        error.status_code = 409
        error.whale_code = 'task_lease_lost'
        r.collector.post.side_effect = [{}, {'receipts': [self.receipt('accepted')]}, {}, error]
        r.poll(allow_claim=False)
        self.assertEqual(r.save.call_args.args[1], 'lease_lost')

    def test_canceled_news_or_trends_task_with_missing_heartbeat_stops_retrying(self):
        for platform in ('google_news', 'google_trends'):
            with self.subTest(platform=platform):
                runtime = self.runner()
                runtime.source = runtime.platform = platform
                runtime.base = MagicMock()
                state = dict(task=dict(id='ctask_cancelled', task_type='live_query', payload={'deadline_at': '2099-12-07T00:00:00Z'}),
                             stage='waiting_for_collection')
                db = runtime.base.connect.return_value.__enter__.return_value
                db.execute.return_value.fetchone.return_value = {'state': state}
                error = RuntimeError('Whale HTTP 404')
                error.status_code = 404
                runtime.collector.post.side_effect = error
                self.assertTrue(runtime.poll(allow_claim=False))
                runtime.collector.post.assert_called_once_with(
                    '/v1/collection/tasks/ctask_cancelled/heartbeat', {'agent_id': runtime.collector.agent_id})
                self.assertEqual(state['stage'], 'lease_lost')
                runtime.save.assert_called_once_with(state, 'lease_lost')
                self.assertNotIn('retry_at', state)
                runtime.collect.assert_not_called()

    def test_deferred_feed_renews_lease_without_retrying_upstream_early(self):
        runtime = self.runner()
        runtime.source = runtime.platform = 'google_trends'
        state = dict(task=dict(id='ctask_wait', task_type='live_query', payload={'deadline_at': '2099-12-07T00:00:00Z'}),
                     stage='waiting_for_collection', retry_at='2026-12-03T12:02:00+00:00')
        runtime.base = MagicMock()
        runtime.ready_task = Mock(return_value={'state': state})
        started = datetime(2026, 12, 3, 12, tzinfo=timezone.utc)
        with patch('realtime.middle_direct.datetime', wraps=datetime) as clock:
            clock.now.return_value = started
            self.assertFalse(runtime.poll(allow_claim=False))
            clock.now.return_value = started + timedelta(seconds=5)
            self.assertFalse(runtime.poll(allow_claim=False))
            clock.now.return_value = started + timedelta(seconds=15)
            self.assertFalse(runtime.poll(allow_claim=False))

        path = '/v1/collection/tasks/ctask_wait/heartbeat'
        self.assertEqual([call.args[0] for call in runtime.collector.post.call_args_list], [path, path])
        self.assertEqual(state['retry_at'], '2026-12-03T12:02:00+00:00')
        runtime.collect.assert_not_called()

    def test_cancel_prevents_collection_and_upload(self):
        r=self.runner();state=self.state();state.pop('messages')
        r.collector.post.return_value={'control_signal':'cancel'}
        with self.assertRaises(ProductError):r.advance(state)
        r.collect.assert_not_called()
        r.collector.upload_realtime.assert_not_called()

    def test_maps_started_without_saved_response_is_not_repeated(self):
        r=self.runner();r.search=Mock()
        from realtime.middle_maps_contract import maps_request
        p=dict(mode='text',query='coffee',city='Singapore',region='SG',language='en',radius_m=1500)
        request=maps_request(p)
        task=dict(id='ctask_abc',task_type='live_query',dataset_id='google_maps_raw',source_platform='google_maps',payload={k:v for k,v in request.items() if k not in ('dataset_id','source_platforms','deadline_seconds')})
        task['payload']['live_query_id']='lq_abc'
        task['payload']['deadline_at']='2099-12-07T00:00:00Z'
        state=dict(task=task,collection_started=True)
        self.assertEqual(maps_parameters(task)['radius_m'],1500)
        with self.assertRaises(ValueError):DirectTasks.collect(r,state)
        r.search.assert_not_called()
        task['payload']['conditions'].append(dict(fact_type='other',name='ignored',op='eq',value='x'))
        with self.assertRaises((ProductError,KeyError,ValueError)):maps_parameters(task)

import os
from dataclasses import replace
from tests.search_database_fixture import SearchDatabaseFixture


@unittest.skipUnless(os.environ.get('TEST_DATABASE_URL'), 'isolated PostgreSQL required')
class DirectDatabaseTests(SearchDatabaseFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        from realtime.product import ProductStore
        from realtime.google_local_jobs import SCHEMA
        ProductStore(self.dsn).initialize()
        with self.base.connect() as db:db.execute(SCHEMA)
        self.collector=Mock(agent_id='agent',base_url='https://middle.test')
        self.collector.post.return_value={}
        self.runtime=DirectTasks(self.base,self.collector,source='google_web',config=replace(self.config,whale_supported_task_types=('live_query',),whale_dataset_id='social_media_raw',whale_source_platform='google_search'))

    def task(self):
        return dict(id='ctask_direct',task_type='live_query',dataset_id='social_media_raw',source_platform='google_search',required_capabilities=['identity','title'],payload=dict(resource_kind='content',live_query_id='lq_direct',query='energy',region='US',language='en',max_items=2,deadline_at=(datetime.now(timezone.utc)+timedelta(minutes=5)).isoformat()))

    def test_partial_http_admission_recovers_from_sql_and_verifies_both_versions(self):
        import requests
        from realtime.google_whale_readback import WhaleReadbackClient
        from realtime.middle_ingest import WhaleLinkClient
        from realtime.middle_live_runtime import verified_record
        from tests.test_middle_keyword import fixture_server

        config = replace(self.runtime.config, whale_collector_api_key='fixture-writer', whale_agent_id='agent')
        submissions, persisted, completions, access = [], {}, [], []

        def route(path, body, auth):
            access.append((path, auth))
            if path == '/v1/ingest/backlog':
                return 200, {'class': 'realtime', 'admission': dict(available=True, accepting=True)}
            if path == '/v1/documents/validate':
                return 200, dict(valid=True, results=[dict(index=index, valid=True) for index in range(len(body))])
            if path == '/v1/ingest/receipts':
                return 200, dict(receipts=[dict(query, **persisted.get(query['source_record_key'], dict(status='unknown')))
                                           for query in body])
            if path == '/v1/documents/bulk':
                submissions.append(body)
                index = len(submissions)
                persisted[body[0]['source']['source_record_key']] = dict(
                    status='accepted', document_id=f'doc-{index}', version_id=f'version-{index}')
                if index == 1:
                    return 429, dict(code='ingest_overloaded')
                return 200, [dict(receipt_status='queued', document_id='provisional', version_id='provisional')]
            if path.endswith('/complete'):
                completions.append(body)
                return 200, {'task': {'id': 'ctask_direct', 'status': 'succeeded'}}
            if path.endswith('/heartbeat'):
                return 200, {'task_id': 'ctask_direct', 'control_signal': 'none'}
            if path == '/v1/documents/batch-get':
                return 200, dict(documents=[dict(document_id=identity, document=dict(
                    id=identity, dataset_id=config.whale_dataset_id, source_platform='google_search',
                    current_version_id='newer', external_content_id=message['content']['external_content_id']))
                    for identity, message in zip(body['document_ids'], submissions[0], strict=True)])
            if path == '/v1/versions/batch-get':
                return 200, dict(versions=[dict(pair, version=pair, platform_payload=message['content']['platform_payload'])
                                            for pair, message in zip(body['items'], submissions[0], strict=True)])
            return 404, {}

        def collect(campaign_id, config, **options):
            self.console.record(campaign_id, source='google_web', provider='openserp', query='energy', page=1,
                language='en', elapsed_seconds=.1, classification='results', http_status=200,
                response=dict(organic_results=[dict(link=f'https://example.org/{index}', title=f'Title {index}',
                                                    position=index) for index in (1, 2)]))
            return ()

        def saved():
            with self.base.connect() as database:
                return database.execute('SELECT status,state FROM sf_middle_direct_tasks').fetchone()

        with fixture_server(Mock(route=route)) as base, requests.Session() as session:
            def start():
                collector = WhaleLinkClient(config, session=session, source='google_web')
                collector.base_url = base
                return DirectTasks(self.base, collector, source='google_web', config=config)

            runtime = start()
            self.assertTrue(runtime.accept(self.task()))
            with patch('realtime.serp_worker.run_serp_campaign', side_effect=collect) as search:
                runtime.poll(allow_claim=False)
                checkpoint = saved()['state']
                self.assertIn('ingest_started_at', checkpoint)
                resume_at = datetime.fromisoformat(checkpoint['delivery_retry_at'])
                restarted = start()
                restarted.poll(allow_claim=False)
                self.assertEqual(len(submissions), 1)
                with patch('realtime.middle_direct.datetime', wraps=datetime) as clock:
                    clock.now.return_value = resume_at + timedelta(seconds=1)
                    restarted.poll(allow_claim=False)
                    self.assertEqual(submissions, [checkpoint['messages'], checkpoint['messages'][1:]])
                    self.assertEqual(completions, [])
                    restarted.poll(allow_claim=False)
                search.assert_called_once()
            final = saved()
            self.assertEqual(final['status'], 'succeeded')
            self.assertEqual(len(completions), 1)
            self.assertEqual(completions[0]['result']['document_ids'], ['doc-1', 'doc-2'])
            state = dict(final['state'], middle_query_id='lq_direct', platform_task_ids=['ctask_direct'])
            reader = WhaleReadbackClient('https://fixture.test', 'fixture-reader', session=session)
            reader.base_url = base
            verified = verified_record(reader, state, config.whale_dataset_id, batch=True)
            self.assertEqual([proof['version_id'] for proof in verified['middle_versions']], ['version-1', 'version-2'])
            self.assertTrue(all('platform_payload_hash' in proof['verified_hashes'] for proof in verified['middle_versions']))
            self.assertTrue(all(auth == ('Bearer fixture-reader' if path.endswith('/batch-get') else 'Bearer fixture-writer')
                                for path, auth in access))

    def test_revoked_authorization_stops_io_until_a_new_valid_claim(self):
        task = self.task()
        self.runtime.accept(task)
        denied = RuntimeError('sensitive')
        denied.status_code = 403
        self.collector.post.side_effect = denied
        self.runtime.poll(allow_claim=False)
        self.runtime.poll(allow_claim=False)
        self.collector.post.assert_called_once()
        with self.base.connect() as database:
            stored = database.execute('SELECT status,state FROM sf_middle_direct_tasks').fetchone()
        self.assertEqual(stored['status'], 'authorization_denied')
        self.assertNotIn('sensitive', str(stored))
        with self.assertRaisesRegex(ValueError, 'agent'):
            self.runtime.accept(dict(task, leased_by='another-agent'))
        self.assertFalse(self.runtime.has_ready())
        self.assertTrue(self.runtime.accept(task))
        self.assertTrue(self.runtime.has_ready())

    def test_other_agent_tasks_neither_run_nor_block_local_claims_after_restart(self):
        foreign = dict(self.task(), leased_by='other-agent')
        self.runtime.save(dict(task=foreign, stage='ingest_pending'))
        self.assertFalse(self.runtime.has_ready())
        self.assertFalse(self.runtime.poll(allow_claim=False, task_id=foreign['id']))
        self.collector.post.assert_not_called()
        self.collector.heartbeat.assert_not_called()
        self.assertFalse(self.runtime.poll(allow_claim=True))
        self.collector.post.assert_called_once()
        self.assertEqual(self.collector.post.call_args.args[0], '/v1/collection/tasks/claim')
        self.assertEqual(self.collector.post.call_args.args[1]['agent_id'], 'agent')
        with self.base.connect() as database:
            stored = database.execute('SELECT state, status FROM sf_middle_direct_tasks').fetchone()
        self.assertEqual(stored, dict(state=dict(task=foreign, stage='ingest_pending'), status='running'))
        self.assertTrue(self.runtime.accept(dict(foreign, leased_by='agent')))
        self.assertTrue(self.runtime.has_ready())

    def test_late_live_worker_cannot_overwrite_a_reclaimed_task(self):
        from realtime.middle_keyword_runtime import LeaseLost
        until = datetime.now(timezone.utc) + timedelta(minutes=1)
        task = dict(self.task(), leased_by='agent', leased_until=until.isoformat())
        self.runtime.accept(task)
        replacement = dict(task, leased_until=(until + timedelta(minutes=1)).isoformat())
        self.assertTrue(self.runtime.accept(replacement))
        with self.assertRaises(LeaseLost):
            self.runtime.save(dict(task=task, stage='failed'), 'failed')
        with self.base.connect() as database:
            self.assertEqual(self.runtime.ready_task(database)['state']['task'], replacement)

    def test_delivery_cooldown_keeps_other_live_tasks_schedulable(self):
        first = self.task()
        second = dict(self.task(), id='ctask_next')
        self.runtime.save(dict(task=first, stage='ingest_pending',
                               delivery_retry_at=(datetime.now(timezone.utc) + timedelta(minutes=1)).isoformat()))
        self.runtime.save(dict(task=second, stage='claimed'))
        self.collector.post.return_value = {}
        self.runtime.poll(allow_claim=False)
        self.collector.post.assert_called_once_with('/v1/collection/tasks/ctask_direct/heartbeat', {'agent_id': 'agent'})
        with self.base.connect() as database:
            self.assertEqual(self.runtime.ready_task(database)['state']['task']['id'], second['id'])

    def keyword_runtime(self):
        config = replace(self.runtime.config, whale_source_platform='google_news',
                         whale_supported_task_types=('live_query', 'keyword_search'))
        runtime = DirectTasks(self.base, self.collector, source='google_news', config=config)
        incoming = dict(id='ctask_keyword', task_type='keyword_search',
                        dataset_id='social_media_raw', source_platform='google_news',
                        required_capabilities=['identity', 'title'], leased_by='agent',
                        payload=dict(keyword='energy', resource_kind='keyword', max_items=3,
                                     since='2026-11-30T05:35:00Z', until='2026-11-30T05:38:00Z'))
        return runtime, incoming

    def test_feed_lease_check_is_due_independently_of_the_next_source_attempt(self):
        runtime, incoming = self.keyword_runtime()
        incoming['task_type'] = 'live_query'
        incoming['payload']['deadline_at'] = (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat()
        future = (datetime.now(timezone.utc) + timedelta(minutes=2)).isoformat()
        state = dict(task=incoming, stage='waiting_for_collection', retry_at=future)
        runtime.save(state)
        self.assertTrue(runtime.has_ready())
        runtime.poll(allow_claim=False)
        self.assertFalse(runtime.has_ready())
        self.collector.post.assert_called_once_with(
            '/v1/collection/tasks/ctask_keyword/heartbeat', {'agent_id': 'agent'})
        with self.base.connect() as db:
            stored = db.execute('SELECT state FROM sf_middle_direct_tasks WHERE task_id=%s',
                                (incoming['id'],)).fetchone()['state']
        self.assertEqual(stored['retry_at'], future)
        self.assertIn('feed_lease_renew_at', stored)

    def test_one_live_runner_routes_news_and_trends_through_the_original_dispatch(self):
        config = replace(self.runtime.config, whale_collector_api_key='fixture',
                         whale_agent_id='agent', whale_base_url='https://middle.test',
                         whale_supported_task_types=('live_query', 'keyword_search'))
        runner = LiveRunner(config, 'web-consumer', additional_sources={
            'google_news': ('news-consumer', 'existing-news-source'),
            'google_trends': ('trends-consumer', 'existing-trends-source'),
        })
        with patch.object(runner.collector, 'post', return_value={'tasks': []}) as post:
            website, dispatch = runner.source_runners()
            self.assertIs(website['google_images'].direct, dispatch['google_web'])
            for source, platform, name, consumer in (
                ('google_news', 'google_news', 'existing-news-source', 'news-consumer'),
                ('google_trends', 'google_trends', 'existing-trends-source', 'trends-consumer'),
            ):
                with self.subTest(source=source):
                    self.assertIs(website[source].collector, runner.collector)
                    self.assertIs(dispatch[source].collector, runner.collector)
                    self.assertEqual(website[source].middle._key, consumer)
                    self.assertEqual(dispatch[source].config.whale_source_name, name)
                    dispatch[source].poll(allow_claim=True)
                    self.assertEqual(post.call_args.args[1]['supported_platforms'], [platform])
                    self.assertEqual(post.call_args.args[1]['supported_dataset_ids'], ['social_media_raw'])
                    self.assertEqual(post.call_args.args[1]['supported_task_types'], ['live_query', 'keyword_search'])
                    self.assertEqual(post.call_args.args[1]['agent_id'], 'agent')
            self.assertEqual(post.call_count, 2)

    def test_move_legacy_news_cursor_to_existing_postgres_journal_without_rebinding_old_task(self):
        import sqlite3
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from realtime.middle_keyword import CURSOR_PREFIX, KeywordTask
        from realtime.middle_keyword_runtime import DirectJournal, Journal
        from scripts.migrate_keyword_checkpoints import migrate

        runtime, incoming = self.keyword_runtime()
        incoming.update(schedule_id='csched_news', spec_id='cspec_news')
        parsed = KeywordTask.parse(incoming)
        cursor = CURSOR_PREFIX + incoming['id']
        pending = {'identity': 'pending', 'date': '2026-11-30T05:37:30Z'}
        legacy = dict(task=incoming, agent_id='legacy-news-agent', scope=parsed.scope,
                      consumed=['saved'], pending_items=[pending],
                      completion={'cursor': cursor, 'checkpoint': {'cursor': cursor}})
        next_task = {**incoming, 'id': 'ctask_next',
                     'payload': {**incoming['payload'], 'cursor': cursor, 'since': '2026-11-30T05:36:00Z'}}
        continuation = KeywordTask.parse(next_task)
        with TemporaryDirectory() as directory:
            path = Path(directory) / 'journal.sqlite3'
            with sqlite3.connect(path) as db:
                Journal(db).save(legacy, 'succeeded')
            scope = dict(platform='google_news', dataset='social_media_raw', agent='legacy-news-agent')
            journal = DirectJournal(runtime, {'task': next_task})
            self.assertEqual(migrate(self.base, path, **scope)['would_import'], [incoming['id']])
            self.assertIsNone(journal.get(incoming['id']))
            self.assertEqual(migrate(self.base, path, apply=True, **scope)['imported'], [incoming['id']])
            self.assertEqual(journal.continuation(continuation), ({'saved'}, [pending]))
            self.assertEqual(journal.get(incoming['id'])['agent_id'], 'legacy-news-agent')
            self.assertEqual(migrate(self.base, path, apply=True, **scope)['already_imported'], [incoming['id']])
            with sqlite3.connect(path) as db:
                Journal(db).save({**legacy, 'task': next_task})
            with self.assertRaisesRegex(ValueError, 'active lease'):
                migrate(self.base, path, apply=True, **scope)

    def test_multisource_keyword_pulse_renews_other_platform_and_isolates_its_lease_loss(self):
        from realtime.middle_keyword_runtime import BoundClient, LeaseLost

        config = replace(self.runtime.config, whale_collector_api_key='fixture', whale_agent_id='agent',
                         whale_base_url='https://middle.test', whale_supported_task_types=('live_query', 'keyword_search'))
        runner = LiveRunner(config, 'web-consumer', additional_sources={'google_news': ('news-consumer', 'news-source')})
        _, dispatch = runner.source_runners()
        web_task = {**self.task(), 'id': 'ctask_cooling_web', 'task_type': 'keyword_search', 'leased_by': 'agent',
                    'payload': dict(keyword='energy', resource_kind='keyword', max_items=1,
                                    since='2026-11-30T05:35:00Z', until='2026-11-30T05:38:00Z')}
        _, news_task = self.keyword_runtime()
        dispatch['google_web'].save(dict(task=web_task, retry_at='2099-01-01T00:00:00+00:00'))
        dispatch['google_news'].save(dict(task=news_task))
        for lost in (False, True):
            called = []

            def post(path, payload, **kwargs):
                task_id = path.split('/')[-2]
                called.append(task_id)
                if lost and task_id == web_task['id']:
                    raise LeaseLost()
                return dict(task_id=task_id, control_signal='none')

            with self.subTest(peer_lease_lost=lost), patch.object(runner.collector, 'post', side_effect=post):
                client = BoundClient(runner.collector, news_task, renew_keywords=dispatch['google_news'].renew_other_keywords)
                client.pulse(news_task['id'])
                self.assertIn(web_task['id'], called)
                self.assertIn(news_task['id'], called)
                with self.base.connect() as db:
                    web_row = db.execute('SELECT status,source_platform FROM sf_middle_direct_tasks WHERE task_id=%s',
                                         (web_task['id'],)).fetchone()
                    news_row = db.execute('SELECT status,source_platform FROM sf_middle_direct_tasks WHERE task_id=%s',
                                          (news_task['id'],)).fetchone()
                self.assertEqual(web_row, dict(status='lease_lost' if lost else 'running', source_platform='google_search'))
                self.assertEqual(news_row, dict(status='running', source_platform='google_news'))

    def test_keyword_only_authorization_does_not_advertise_or_claim_live_queries(self):
        config = replace(self.runtime.config, whale_collector_api_key='fixture', whale_agent_id='agent',
                         whale_base_url='https://middle.test', whale_supported_task_types=('keyword_search',))
        runner = LiveRunner(config, 'consumer-not-used', additional_sources={'google_news': ('news-not-used', 'news')})
        self.assertEqual(runner.config.whale_supported_task_types, ('keyword_search',))
        self.assertIsNone(runner.middle)
        self.assertIsNone(runner.reader)
        _, dispatch = runner.source_runners()
        with patch.object(runner.collector, 'post', return_value={'tasks': []}) as post:
            dispatch['google_news'].poll(allow_claim=True)
        self.assertEqual(post.call_args.args[1]['supported_task_types'], ['keyword_search'])

    def test_maps_keyword_dispatch_reuses_the_original_identity_and_validation_dataset(self):
        config = replace(self.runtime.config, whale_collector_api_key='fixture', whale_agent_id='agent',
                         whale_base_url='https://middle.test', whale_dataset_id='validation_raw',
                         whale_supported_task_types=('keyword_search',))
        runner = LiveRunner(config, '', additional_sources={'google_maps': ('', 'existing-maps-source')})
        website, dispatch = runner.source_runners()
        maps = dispatch['google_maps']
        self.assertNotIn('google_maps', website)
        self.assertIs(maps.collector, runner.collector)
        self.assertIn(maps, dispatch['google_web'].keyword_peers)
        with patch.object(runner.collector, 'post', return_value={'tasks': []}) as post:
            maps.poll(allow_claim=True)
        self.assertEqual(post.call_args.args[1]['supported_dataset_ids'], ['validation_raw'])
        self.assertEqual(post.call_args.args[1]['supported_platforms'], ['google_maps'])
        self.assertEqual(post.call_args.args[1]['supported_task_types'], ['keyword_search'])
        self.assertEqual(post.call_args.args[1]['agent_id'], 'agent')

    def test_live_maps_uses_the_existing_phase_runner_and_bound_agent(self):
        config = replace(self.runtime.config, whale_collector_api_key='fixture', whale_agent_id='agent',
                         whale_base_url='https://middle.test',
                         whale_supported_task_types=('live_query', 'keyword_search'))
        runner = LiveRunner(config, 'web-consumer',
                            additional_sources={'google_maps': ('maps-consumer', 'existing-maps-source')})
        website, dispatch = runner.source_runners()
        with patch('realtime.maps_worker.config', return_value={'execution_concurrency': 2}), \
             patch('realtime.maps_worker.ParallelMapsRunner') as parallel:
            maps = runner.attach_maps(dispatch['google_maps'], MagicMock())
        self.assertNotIn('google_maps', website)
        phases = parallel.call_args.args[1]
        self.assertIs(maps, parallel.return_value)
        self.assertIs(phases.direct, dispatch['google_maps'])
        self.assertIs(phases.collector, phases.direct.collector)
        self.assertEqual(phases.collector.agent_id, runner.collector.agent_id)
        self.assertEqual(phases.middle._key, 'maps-consumer')
        self.assertEqual(phases.direct.config.whale_dataset_id, 'google_maps_raw')
        self.assertFalse(phases.manage_agent)
        self.assertNotIn(phases.direct, dispatch['google_web'].keyword_peers)
        self.assertEqual(phases.direct.keyword_peers, ())

    def test_combined_maps_records_a_keyword_claim_while_a_website_task_is_running(self):
        from uuid import UUID
        from realtime.google_local_jobs import LocalJobStore
        from realtime.maps_worker import ParallelMapsRunner
        from realtime.product import ProductStore

        config = replace(self.runtime.config, whale_collector_api_key='fixture',
                         whale_agent_id='agent', whale_base_url='https://middle.test',
                         whale_supported_task_types=('live_query', 'keyword_search'))
        runner = LiveRunner(config, 'web-consumer',
                            additional_sources={'google_maps': ('maps-consumer', 'existing-maps-source')})
        _, dispatch = runner.source_runners()
        direct = dispatch['google_maps']
        account = ProductStore(self.dsn).create_account({'name': 'Maps coexistence', 'monthly_limit': 10})
        with patch('realtime.google_local_jobs.availability', return_value={'enabled': True, 'global_active_limit': 4}):
            website_id, _ = LocalJobStore(self.base).submit({'id': account['account_id']},
                                                          {'query': 'website query'}, 'website')
        with self.base.connect() as db:
            db.execute("""UPDATE sf_google_local_jobs SET status='running',
                middle_state='{"task":{"id":"ctask_maps_website"}}'::jsonb WHERE id=%s""", (website_id,))
        _, incoming = self.keyword_runtime()
        incoming.update(id='ctask_maps_keyword', source_platform='google_maps', dataset_id='google_maps_raw')
        incoming['payload']['source_options'] = {'city': 'Seattle'}
        phases = Mock(collector=direct.collector)
        executor = Mock()
        scheduler = ParallelMapsRunner(self.base, phases, direct, 2, executor)
        with patch.object(direct.collector, 'post', return_value={'tasks': [incoming]}) as post:
            scheduler.tick()
        post.assert_called_once()
        path, claim = post.call_args.args
        self.assertEqual(path, '/v1/collection/tasks/claim')
        self.assertEqual(claim['supported_task_types'], ['keyword_search'])
        self.assertEqual(claim['supported_platforms'], ['google_maps'])
        self.assertEqual(claim['supported_dataset_ids'], ['google_maps_raw'])
        self.assertEqual(claim['agent_id'], runner.collector.agent_id)
        with self.base.connect() as db:
            record = db.execute('SELECT state,status FROM sf_middle_direct_tasks WHERE task_id=%s',
                                (incoming['id'],)).fetchone()
            self.assertEqual(record, dict(state=dict(task=incoming, stage='claimed'), status='running'))
        executor.submit.assert_called_once_with(scheduler.step, UUID(website_id))

    def test_bound_maps_keyword_lease_loss_uses_the_shared_failure_path(self):
        from realtime.middle_keyword_runtime import BoundClient, LeaseLost
        from realtime.middle_maps_collector import MapsCollector

        session = Mock()
        session.post.return_value = Mock(status_code=409, headers={}, json=lambda: {'code': 'task_lease_lost'})
        collector = MapsCollector('https://middle.test', 'fixture', agent_id='agent', session=session,
                                  manage_agent=False, supported_task_types=('keyword_search',))
        client = BoundClient(collector, {'dataset_id': 'google_maps_raw', 'source_platform': 'google_maps'})
        client.heartbeat(1)
        session.post.assert_not_called()
        with self.assertRaises(LeaseLost):
            client.pulse('ctask_lost')
        session.post.assert_called_once()

    def test_keyword_uses_existing_collector_and_postgres_task_journal(self):
        runtime, incoming = self.keyword_runtime()
        documents = []

        def post(path, payload, **kwargs):
            if path.endswith('/receipts'):
                return {'receipts': [{**entry, 'status': 'accepted' if documents else 'unknown', 'document_id': 'doc_keyword',
                                      'version_id': 'ver_keyword'} for entry in payload]}
            if path.endswith('/complete'):
                return {'task': {'id': incoming['id'], 'status': 'succeeded'}}
            if path.endswith('/bulk'):
                documents.extend(payload)
                self.assertEqual(kwargs, {'ingest_class': 'normal'})
                return [{'receipt_status': 'accepted'} for entry in payload]
            return {'task_id': incoming['id'], 'control_signal': 'none'}

        self.collector.post.side_effect = post
        runtime.accept(incoming)
        feed = dict(news_results=[dict(link='https://example.org/energy', title='Energy',
                                     date='2026-11-30T05:37:10Z')], feed_parse_issues=[])
        with patch('realtime.middle_keyword_sources.read_news', return_value=feed), \
                patch('realtime.middle_keyword_runtime.sqlite3.connect', side_effect=AssertionError('parallel journal')):
            self.assertFalse(runtime.poll(allow_claim=False))
            with self.base.connect() as db:
                state = db.execute('SELECT state FROM sf_middle_direct_tasks').fetchone()['state']
            state.pop('retry_at')
            runtime.save(state)
            self.assertTrue(runtime.poll(allow_claim=False))
        with self.base.connect() as db:
            row = db.execute('SELECT status,state FROM sf_middle_direct_tasks').fetchone()
        self.assertEqual(row['status'], 'succeeded')
        self.assertEqual(row['state']['keyword']['checkpoint']['high_watermark'], incoming['payload']['until'])
        self.assertEqual(row['state']['keyword']['agent_id'], 'agent')
        self.assertEqual(len(documents), 1)
        self.assertEqual(documents[0]['source']['collection_task_id'], incoming['id'])
        self.collector.register.assert_not_called()
        self.assertFalse(any(call.args[0].endswith('/fail') for call in self.collector.post.call_args_list))

    def test_keyword_waiting_task_keeps_lease_without_claiming_or_fetching(self):
        runtime, incoming = self.keyword_runtime()
        runtime.accept(incoming)
        runtime.save(dict(task=incoming, stage='waiting_for_keyword',
                          retry_at='2099-01-01T00:00:00+00:00'))
        self.collector.post.return_value = {'task_id': incoming['id'], 'control_signal': 'none'}
        with patch('realtime.middle_keyword_sources.SourceScanner.scan') as scan:
            self.assertFalse(runtime.poll(allow_claim=False))
        scan.assert_not_called()
        self.assertTrue(any(call.args[0].endswith('/heartbeat') for call in self.collector.post.call_args_list))
        self.assertFalse(any(call.args[0].endswith('/claim') for call in self.collector.post.call_args_list))

    def parallel_keywords(self, limit=2):
        from realtime.middle_direct import CollectorLeaseCapacity
        network = patch('requests.sessions.Session.send', side_effect=AssertionError('fixture must stay offline'))
        network.start()
        self.addCleanup(network.stop)
        self.collector.max_concurrency = limit
        _, incoming = self.keyword_runtime()
        incoming['source_platform'] = 'google_search'
        runtime = DirectTasks(self.base, self.collector, source='google_web',
                              config=replace(self.runtime.config, whale_supported_task_types=('live_query', 'keyword_search')))
        if limit > 1:
            runtime.lease_capacity = CollectorLeaseCapacity(self.base, self.collector, limit,
                                                            {'google_search', 'google_news'})
        incoming.update(attempt_count=1, max_attempts=2)
        state = dict(task=incoming, stage='waiting_for_keyword', retry_at='2099-01-01T00:00:00+00:00',
                     keyword=dict(web_pages={'energy:1': [dict(link='https://example.org/saved')]},
                                  web_failures={'energy:2': dict(reason='google_captcha', retry_at=4070908800)}))
        runtime.save(state)
        second = {**incoming, 'id': 'ctask_keyword_second'}

        def post(path, payload, **kwargs):
            if path.endswith('/claim'):
                return {'tasks': [second]}
            return dict(task_id=path.split('/')[-2], control_signal='none')

        self.collector.post.side_effect = post
        return runtime, state, second

    def test_registered_spare_capacity_claims_second_keyword_without_releasing_first(self):
        runtime, original, second = self.parallel_keywords()
        self.assertFalse(runtime.poll(allow_claim=True))
        claims = [call.args[1] for call in self.collector.post.call_args_list if call.args[0].endswith('/claim')]
        self.assertEqual(len(claims), 1)
        self.assertEqual(claims[0]['supported_task_types'], ['live_query', 'keyword_search'])
        self.assertEqual(claims[0]['limit'], 1)
        with self.base.connect() as db:
            rows = db.execute('SELECT task_id,state,status FROM sf_middle_direct_tasks ORDER BY task_id').fetchall()
        self.assertEqual({row['task_id'] for row in rows}, {original['task']['id'], second['id']})
        self.assertEqual(next(row for row in rows if row['task_id'] == original['task']['id'])['state'], original)
        self.assertTrue(all(row['status'] == 'running' for row in rows))
        with patch.object(runtime, 'advance', return_value=True) as advance:
            self.assertTrue(runtime.poll(allow_claim=True))
        self.assertEqual(advance.call_args.args[0]['task']['id'], second['id'])
        self.assertFalse(any(call.args[0].endswith(('/fail', '/complete', '/pause'))
                             for call in self.collector.post.call_args_list))

    def test_capacity_includes_other_platform_and_website_leases(self):
        from psycopg.types.json import Jsonb
        from realtime.product import ProductStore
        runtime, original, second = self.parallel_keywords()
        for occupancy in ('peer', 'website'):
            with self.subTest(occupancy=occupancy):
                if occupancy == 'peer':
                    peer, _ = self.keyword_runtime()
                    peer.save(dict(task={**self.task(), 'id': 'ctask_peer', 'source_platform': 'google_news'}))
                else:
                    store = ProductStore(self.dsn)
                    account = store.create_account(dict(name='capacity', monthly_limit=5))
                    owner = store.authenticate(account['api_key'], rate_limit=False)
                    job_id, _ = store.submit(owner, dict(query='energy', provider='middle'), 'capacity', runtime.config)
                    with self.base.connect() as db:
                        db.execute("UPDATE sf_jobs SET status='running',response=%s WHERE id=%s",
                                   (Jsonb(dict(task={**self.task(), 'id': 'ctask_site'}, stage='collecting')), job_id))
                self.collector.post.reset_mock()
                with patch.object(runtime, 'advance_keyword', wraps=runtime.advance_keyword) as advance:
                    runtime.poll(allow_claim=True)
                self.assertEqual(advance.call_args.args[0]['task']['id'], original['task']['id'])
                self.assertFalse(any(call.args[0].endswith('/claim') for call in self.collector.post.call_args_list))
                website = object.__new__(LiveRunner)
                website.lease_capacity = runtime.lease_capacity
                self.assertFalse(website.claim_website_task({}, {}, False))
                with self.base.connect() as db:
                    db.execute("UPDATE sf_middle_direct_tasks SET status='succeeded' WHERE task_id='ctask_peer'")

    def test_keyword_claim_failure_keeps_the_original_checkpoint_and_cooldown(self):
        import requests
        runtime, original, second = self.parallel_keywords()
        error = requests.Timeout('claim acknowledgement unknown')

        def post(path, payload, **kwargs):
            if path.endswith('/claim'):
                raise error
            return dict(task_id=path.split('/')[-2], control_signal='none')

        self.collector.post.side_effect = post
        runtime.poll(allow_claim=True)
        runtime.poll(allow_claim=True)
        self.assertEqual(sum(request.args[0].endswith('/claim') for request in self.collector.post.call_args_list), 1)
        with self.base.connect() as db:
            row = db.execute('SELECT state,status FROM sf_middle_direct_tasks WHERE task_id=%s',
                             (original['task']['id'],)).fetchone()
        self.assertEqual(row, dict(state=original, status='running'))
        self.assertFalse(any(call.args[0].endswith('/fail') for call in self.collector.post.call_args_list))

    def test_website_and_keyword_claims_cannot_both_take_the_last_slot(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier
        from time import sleep

        from realtime.product import ProductStore
        runtime, original, second = self.parallel_keywords()
        store = ProductStore(self.dsn)
        account = store.create_account(dict(name='capacity race', monthly_limit=5))
        owner = store.authenticate(account['api_key'], rate_limit=False)
        job_id, _ = store.submit(owner, dict(query='energy', provider='middle'), 'capacity-race', runtime.config)
        live = self.task()
        state = dict(middle_query_id=live['payload']['live_query_id'], platform_task_ids=[live['id']])
        website = object.__new__(LiveRunner)
        website.source, website.config = 'google_web', runtime.config
        website.store, website.collector, website.lease_capacity = store, self.collector, runtime.lease_capacity
        website.direct = runtime
        self.collector.source = 'google_web'
        start = Barrier(2)

        def post(path, payload):
            sleep(.05)
            return dict(tasks=[second if payload['supported_task_types'] == ['keyword_search'] else live])

        def claim_website():
            start.wait(timeout=5)
            return website.claim_website_task({'id': job_id}, state, True)

        def claim_keyword():
            start.wait(timeout=5)
            return runtime.claim(['keyword_search'])

        self.collector.post.side_effect = post
        with ThreadPoolExecutor(max_workers=2) as pool:
            website_claim = pool.submit(claim_website)
            keyword_claim = pool.submit(claim_keyword)
            self.assertEqual(sum(map(bool, (website_claim.result(timeout=5), keyword_claim.result(timeout=5)))), 1)
        self.collector.post.assert_called_once()
        self.assertEqual(runtime.lease_capacity.load(), 2)

    def test_same_platform_keyword_pulses_renew_peers_once_and_isolate_controls(self):
        from realtime.middle_keyword_runtime import Runner
        runtime, original, second = self.parallel_keywords()
        runtime.accept(second)
        calls = []

        def post(path, payload, **kwargs):
            task_id = path.split('/')[-2]
            calls.append(task_id)
            return dict(task_id=task_id, control_signal='pause' if task_id == original['task']['id'] else 'none')

        def advance(runner, state):
            runner.client.pulse(second['id'])

        self.collector.post.side_effect = post
        with patch.object(Runner, 'advance', advance):
            self.assertTrue(runtime.poll(allow_claim=False))
        self.assertEqual(calls.count(original['task']['id']), 1)
        self.assertEqual(calls.count(second['id']), 1)
        with self.base.connect() as db:
            statuses = {row['task_id']: row['status'] for row in db.execute(
                'SELECT task_id,status FROM sf_middle_direct_tasks').fetchall()}
        self.assertEqual(statuses, {original['task']['id']: 'lease_lost', second['id']: 'running'})
        calls.clear()
        self.collector.post.side_effect = lambda path, payload, **kwargs: dict(task_id=path.split('/')[-2], control_signal='cancel')
        with patch.object(Runner, 'advance', advance):
            runtime.poll(allow_claim=False)
        with self.base.connect() as db:
            self.assertEqual(db.execute('SELECT status FROM sf_middle_direct_tasks WHERE task_id=%s',
                                        (second['id'],)).fetchone()['status'], 'lease_lost')

    def test_website_renewal_skips_the_keyword_being_advanced(self):
        from realtime.middle_keyword_runtime import Runner
        runtime, original, second = self.parallel_keywords()
        runtime.accept(second)
        self.collector.post.side_effect = lambda path, payload: dict(
            task_id=path.split('/')[-2], control_signal='none')

        def advance(runner, state):
            runtime.renew_keywords()

        with patch.object(Runner, 'advance', advance):
            runtime.poll(allow_claim=False)
        self.assertEqual([call.args[0] for call in self.collector.post.call_args_list],
                         [f"/v1/collection/tasks/{original['task']['id']}/heartbeat"])

    def test_confirmed_keyword_completion_wins_over_in_flight_renewal_loss(self):
        from realtime.middle_keyword_runtime import Runner
        runtime, original, second = self.parallel_keywords()
        runtime.accept(second)

        def plan(runner, state, pulse):
            state.update(rows=[], checkpoint=dict(version=1, cursor='', high_watermark=second['payload']['until']))

        def post(path, payload):
            if path.endswith('/complete'):
                with self.base.connect() as db:
                    db.execute("""UPDATE sf_middle_direct_tasks SET status='lease_lost',
                        state=jsonb_set(state,'{stage}','"lease_lost"') WHERE task_id=%s""", (second['id'],))
                return dict(task=dict(id=second['id'], status='succeeded'))
            return dict(task_id=path.split('/')[-2], control_signal='none')

        self.collector.post.side_effect = post
        with patch.object(Runner, 'plan', plan):
            runtime.poll(allow_claim=False)
        with self.base.connect() as db:
            row = db.execute('SELECT status,state FROM sf_middle_direct_tasks WHERE task_id=%s',
                             (second['id'],)).fetchone()
        self.assertEqual(row['status'], 'succeeded')
        self.assertIn('completion', row['state']['keyword'])
        self.assertEqual(row['state']['task']['attempt_count'], second['attempt_count'])
        self.assertFalse(any(call.args[0].endswith('/fail') for call in self.collector.post.call_args_list))

    def test_cooling_keyword_rotation_and_due_checkpoint_survive_dispatch_restart(self):
        runtime, original, second = self.parallel_keywords()
        runtime.save(dict(task=second, retry_at='2099-01-01T00:00:00+00:00'))
        with self.base.connect() as db:
            db.execute("UPDATE sf_middle_direct_tasks SET updated_at=now()-interval '1 hour' WHERE task_id=%s",
                       (original['task']['id'],))
        runtime.poll(allow_claim=False)
        with self.base.connect() as db:
            self.assertEqual(runtime.ready_task(db)['state']['task']['id'], second['id'])
            db.execute("""UPDATE sf_middle_direct_tasks SET state=jsonb_set(state,'{retry_at}',
                '"2000-01-01T00:00:00+00:00"') WHERE task_id=%s""", (original['task']['id'],))
        resumed = DirectTasks(self.base, self.collector, source=runtime.source, config=runtime.config)
        resumed.lease_capacity = runtime.lease_capacity
        with patch.object(resumed, 'advance', return_value=True) as advance:
            resumed.poll(allow_claim=False)
        self.assertEqual(advance.call_args.args[0]['task']['id'], original['task']['id'])
        self.assertEqual(advance.call_args.args[0]['keyword'], original['keyword'])

    def test_shared_collector_reports_all_leases_even_when_bound_client_reports_one(self):
        from realtime.middle_keyword_runtime import Runner
        runtime, original, second = self.parallel_keywords()
        runtime.accept(second)
        runner = object.__new__(LiveRunner)
        runner.source, runner.live_enabled = 'google_web', False
        runner.store, runner.collector, runner.config = Mock(base=self.base), self.collector, runtime.config
        runner.source_runners = Mock(return_value=({'google_web': runner}, {'google_web': runtime}))

        def advance(keyword_runner, state):
            keyword_runner.client.heartbeat(1)

        with patch.object(Runner, 'advance', advance), \
                patch.dict('os.environ', SEARCHFLOW_WEB_COLLECTION_SLOTS='24'), \
                patch('realtime.middle_live_runtime.wait_for_web_queue', side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                runner.run()
        self.assertEqual(self.collector.max_concurrency, 24)
        self.collector.heartbeat.assert_called_once_with(2)
        self.assertIs(runtime.lease_capacity, runner.lease_capacity)
        self.assertEqual(runner.lease_capacity.limit, 24)

    def test_shared_direct_live_heartbeat_renews_task_without_overwriting_agent_load(self):
        runtime, original, second = self.parallel_keywords()
        live = self.task()
        runtime.accept(live)
        stopped = Mock()
        stopped.wait.side_effect = [False, True]

        def thread(*, target, daemon):
            return Mock(start=target)

        with patch('realtime.middle_direct.threading.Event', return_value=stopped), \
                patch('realtime.middle_direct.threading.Thread', side_effect=thread), \
                patch.object(runtime, 'collect', side_effect=RuntimeError('stop after renewal')):
            with self.assertRaisesRegex(RuntimeError, 'stop after renewal'):
                runtime.advance(dict(task=live))
        self.collector.heartbeat.assert_not_called()
        pulses = [call.args[0] for call in self.collector.post.call_args_list if call.args[0].endswith('/heartbeat')]
        self.assertEqual(pulses.count(f"/v1/collection/tasks/{live['id']}/heartbeat"), 2)

    def test_registered_runner_reports_restored_load_before_its_first_claim(self):
        runtime, original, second = self.parallel_keywords()
        runner = object.__new__(LiveRunner)
        runner.source, runner.live_enabled = 'google_web', False
        runner.store, runner.collector, runner.config = Mock(base=self.base), self.collector, runtime.config
        runner.source_runners = Mock(return_value=({'google_web': runner}, {'google_web': runtime}))
        with patch.dict('os.environ', SEARCHFLOW_WEB_COLLECTION_SLOTS='24'), \
                patch('realtime.middle_live_runtime.wait_for_web_queue', side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                runner.run()
        calls = self.collector.mock_calls
        self.assertLess(calls.index(call.register()), calls.index(call.heartbeat(1)))
        claim = next(index for index, request in enumerate(calls)
                     if request[0] == 'post' and request.args[0].endswith('/claim'))
        self.assertLess(calls.index(call.heartbeat(1)), claim)
        self.assertEqual(runner.lease_capacity.load(), 2)

    def test_registered_single_slot_retains_serial_keyword_claiming(self):
        runtime, original, second = self.parallel_keywords(limit=1)
        runtime.poll(allow_claim=True)
        claims = [call.args[1] for call in self.collector.post.call_args_list if call.args[0].endswith('/claim')]
        self.assertEqual([claim['supported_task_types'] for claim in claims], [['live_query']])

    def test_keyword_pending_failure_survives_restart_without_recollecting(self):
        import requests
        from realtime.middle_keyword import KeywordTaskError
        runtime, incoming = self.keyword_runtime()
        attempts = []

        def post(path, payload):
            if path.endswith('/fail'):
                attempts.append(dict(payload))
                if len(attempts) == 1:
                    raise requests.Timeout('failure acknowledgement lost')
                return {'task': {'id': incoming['id'], 'status': 'pending'}}
            return {'task_id': incoming['id'], 'control_signal': 'none'}

        self.collector.post.side_effect = post
        runtime.accept(incoming)
        with patch('realtime.middle_keyword_sources.SourceScanner.scan',
                   side_effect=KeywordTaskError('google_search_page_unconfirmed', retry=True)) as scan:
            self.assertTrue(runtime.poll(allow_claim=False))
            scan.assert_called_once()
        with self.base.connect() as db:
            row = db.execute('SELECT status,state FROM sf_middle_direct_tasks WHERE task_id=%s',
                             (incoming['id'],)).fetchone()
        self.assertEqual(row['status'], 'running')
        self.assertEqual(row['state']['keyword']['failure'],
                         dict(message='google_search_page_unconfirmed', retry=True))
        row['state'].pop('retry_at')
        runtime.save(row['state'])
        resumed = DirectTasks(self.base, self.collector, source=runtime.source, config=runtime.config)
        with patch('realtime.middle_keyword_sources.SourceScanner.scan',
                   side_effect=AssertionError('must resend the durable failure before collecting')) as scan:
            self.assertTrue(resumed.poll(allow_claim=False))
            scan.assert_not_called()
        with self.base.connect() as db:
            row = db.execute('SELECT status,state FROM sf_middle_direct_tasks WHERE task_id=%s',
                             (incoming['id'],)).fetchone()
        self.assertEqual(row['status'], 'failed')
        self.assertEqual(attempts, [attempts[0], attempts[0]])
        self.assertNotIn('checkpoint', row['state']['keyword'])
        self.assertFalse(any(call.args[0].endswith(('/bulk', '/complete', '/claim'))
                             for call in self.collector.post.call_args_list))

    def test_keyword_cooldown_claims_only_live_tasks_without_blocking_them(self):
        runtime, incoming = self.keyword_runtime()
        runtime.accept(incoming)
        runtime.save(dict(task=incoming, stage='waiting_for_keyword', retry_at='2099-01-01T00:00:00+00:00'))
        live = dict(self.task(), source_platform='google_news')
        self.collector.post.side_effect = lambda path, payload: (
            {'tasks': [live]} if path.endswith('/claim')
            else {'task_id': incoming['id'], 'control_signal': 'none'})
        self.assertFalse(runtime.poll(allow_claim=True))
        claims = [call.args[1] for call in self.collector.post.call_args_list if call.args[0].endswith('/claim')]
        self.assertEqual(len(claims), 1)
        self.assertEqual(claims[0]['supported_task_types'], ['live_query'])
        self.assertEqual(claims[0]['supported_dataset_ids'], ['social_media_raw'])
        with patch.object(runtime, 'advance') as advance:
            self.assertTrue(runtime.poll(allow_claim=True))
        self.assertEqual(advance.call_args.args[0]['task']['id'], live['id'])
        with self.base.connect() as db:
            row = db.execute('SELECT status FROM sf_middle_direct_tasks WHERE task_id=%s', (incoming['id'],)).fetchone()
        self.assertEqual(row['status'], 'running')

    def test_live_heartbeat_also_renews_cooling_keyword_lease(self):
        runtime, incoming = self.keyword_runtime()
        runtime.accept(incoming)
        runtime.save(dict(task=incoming, stage='waiting_for_keyword', retry_at='2099-01-01T00:00:00+00:00'))
        self.collector.post.side_effect = lambda path, payload: dict(
            task_id=path.split('/')[-2], control_signal='none')
        runtime.pulse(dict(task=dict(self.task(), source_platform='google_news')))
        heartbeats = [call.args[0] for call in self.collector.post.call_args_list if call.args[0].endswith('/heartbeat')]
        self.assertIn('/v1/collection/tasks/ctask_keyword/heartbeat', heartbeats)
        self.assertIn('/v1/collection/tasks/ctask_direct/heartbeat', heartbeats)

    def test_live_claim_failure_preserves_keyword_cooldown(self):
        runtime, incoming = self.keyword_runtime()
        runtime.accept(incoming)
        retry_at = '2099-01-01T00:00:00+00:00'
        runtime.save(dict(task=incoming, stage='waiting_for_keyword', retry_at=retry_at))

        def post(path, payload):
            if path.endswith('/claim'):
                raise RuntimeError('Whale HTTP 429')
            return dict(task_id=incoming['id'], control_signal='none')

        self.collector.post.side_effect = post
        self.assertFalse(runtime.poll(allow_claim=True))
        with self.base.connect() as db:
            row = db.execute('SELECT status,state FROM sf_middle_direct_tasks WHERE task_id=%s', (incoming['id'],)).fetchone()
        self.assertEqual(row['status'], 'running')
        self.assertEqual(row['state']['retry_at'], retry_at)
        self.assertFalse(any(call.args[0].endswith('/fail') for call in self.collector.post.call_args_list))

    def test_cooling_keyword_lease_loss_does_not_fail_live_task(self):
        from realtime.middle_keyword_runtime import LeaseLost
        runtime, incoming = self.keyword_runtime()
        runtime.accept(incoming)
        runtime.save(dict(task=incoming, stage='waiting_for_keyword', retry_at='2099-01-01T00:00:00+00:00'))

        def post(path, payload):
            if incoming['id'] in path:
                raise LeaseLost()
            return dict(task_id=path.split('/')[-2], control_signal='none')

        self.collector.post.side_effect = post
        runtime.pulse(dict(task=dict(self.task(), source_platform='google_news')))
        with self.base.connect() as db:
            row = db.execute('SELECT status FROM sf_middle_direct_tasks WHERE task_id=%s', (incoming['id'],)).fetchone()
        self.assertEqual(row['status'], 'lease_lost')
        self.assertFalse(any(call.args[0].endswith('/fail') for call in self.collector.post.call_args_list))

    def test_keyword_web_pages_resume_through_original_dispatch_without_new_identity(self):
        runtime, incoming = self.keyword_runtime()
        incoming['source_platform'] = 'google_search'
        incoming['payload']['max_items'] = 1
        runtime.config = replace(runtime.config, whale_source_platform='google_search', google_web_max_pages=11)
        runtime.source, runtime.platform = 'google_web', 'google_search'
        runtime.accept(incoming)
        discovery = Mock()
        discovery._discover_google_page.return_value = []
        discovery.transport.last_serp_response = {'upstream_metadata': {'organic_link_counts': {'observed': 0, 'saved': 0}}}

        def post(path, payload, **kwargs):
            if path.endswith('/complete'):
                return {'task': {'id': incoming['id'], 'status': 'succeeded'}}
            return {'task_id': incoming['id'], 'control_signal': 'none'}

        self.collector.post.side_effect = post
        with patch('realtime.config.Config', return_value=runtime.config), \
                patch('realtime.serp_worker.make_discovery', return_value=discovery):
            for page in range(1, 12):
                self.assertEqual(runtime.poll(allow_claim=False), page == 11)
        self.assertEqual([call.args[1] for call in discovery._discover_google_page.call_args_list], list(range(1, 12)))
        self.collector.register.assert_not_called()
        with self.base.connect() as db:
            row = db.execute('SELECT state,status FROM sf_middle_direct_tasks').fetchone()
        self.assertEqual(row['status'], 'succeeded')
        self.assertEqual(len(row['state']['keyword']['web_pages']), 11)

    def test_keyword_web_cooldown_resumes_same_page_after_dispatcher_restart(self):
        from realtime.discovery import GoogleBlocked
        runtime, incoming = self.keyword_runtime()
        incoming['source_platform'] = 'google_search'
        runtime.config = replace(runtime.config, whale_source_platform='google_search', google_web_max_pages=11)
        runtime.source, runtime.platform = 'google_web', 'google_search'
        runtime.accept(incoming)
        discovery = Mock()
        discovery._discover_google_page.side_effect = [[], GoogleBlocked('google_captcha', captcha=True), []]
        discovery.transport.last_serp_response = {'upstream_metadata': {'organic_link_counts': {'observed': 0, 'saved': 0}}}
        self.collector.post.side_effect = lambda path, payload: dict(task_id=incoming['id'], control_signal='none')
        clock = [1000.]
        with patch('realtime.config.Config', return_value=runtime.config), \
                patch('realtime.serp_worker.make_discovery', return_value=discovery), \
                patch('realtime.middle_keyword_sources.time.time', side_effect=lambda: clock[0]):
            self.assertFalse(runtime.poll(allow_claim=False))
            self.assertFalse(runtime.poll(allow_claim=False))
            with self.base.connect() as db:
                before = db.execute('SELECT state FROM sf_middle_direct_tasks').fetchone()['state']
            self.assertEqual(list(before['keyword']['web_pages']), ['energy:1'])
            self.assertEqual(before['keyword']['web_failures']['energy:2']['retry_at'], 1060.)
            resumed = DirectTasks(self.base, self.collector, source=runtime.source, config=runtime.config)
            with patch('realtime.middle_direct.datetime', wraps=datetime) as wall:
                clock[0] = 1059.
                wall.now.return_value = datetime.fromtimestamp(clock[0], timezone.utc)
                self.assertFalse(resumed.poll(allow_claim=False))
                self.assertEqual(discovery._discover_google_page.call_count, 2)
                clock[0] = 1060.
                wall.now.return_value = datetime.fromtimestamp(clock[0], timezone.utc)
                self.assertFalse(resumed.poll(allow_claim=False))
        with self.base.connect() as db:
            after = db.execute('SELECT state,status FROM sf_middle_direct_tasks').fetchone()
        self.assertEqual(after['status'], 'running')
        self.assertEqual(set(after['state']['keyword']['web_pages']), {'energy:1', 'energy:2'})
        self.assertEqual(after['state']['keyword']['agent_id'], before['keyword']['agent_id'])
        self.assertEqual(after['state']['keyword']['campaign_id'], before['keyword']['campaign_id'])
        self.assertNotIn('checkpoint', after['state']['keyword'])
        self.assertEqual([call.args[1] for call in discovery._discover_google_page.call_args_list], [1, 2, 2])
        self.assertFalse(any(call.args[0].endswith(('/bulk', '/complete', '/claim'))
                             for call in self.collector.post.call_args_list))
        self.collector.register.assert_not_called()

    def test_keyword_cooldown_lease_loss_does_not_resume_or_recollect(self):
        runtime, incoming = self.keyword_runtime()
        runtime.accept(incoming)
        runtime.save(dict(task=incoming, stage='waiting_for_keyword', retry_at='2099-01-01T00:00:00+00:00'))
        error = RuntimeError('Whale HTTP 409')
        error.status_code, error.whale_code = 409, 'task_lease_lost'
        self.collector.post.side_effect = error
        with patch('realtime.middle_keyword_sources.SourceScanner.scan') as scan:
            self.assertTrue(runtime.poll(allow_claim=False, report_load=False))
        with self.base.connect() as db:
            self.assertEqual(db.execute('SELECT status FROM sf_middle_direct_tasks').fetchone()['status'], 'lease_lost')
        scan.assert_not_called()

    def test_keyword_repeated_captcha_is_reclaimed_without_early_source_retry(self):
        from realtime.discovery import GoogleBlocked
        runtime, incoming = self.keyword_runtime()
        incoming['source_platform'] = 'google_search'
        runtime.config = replace(runtime.config, whale_source_platform='google_search', google_web_max_pages=11)
        runtime.source, runtime.platform = 'google_web', 'google_search'
        challenge = GoogleBlocked('google_captcha', captcha=True)
        discovery = Mock()
        discovery._discover_google_page.side_effect = [challenge, challenge, challenge, []]
        discovery.transport.last_serp_response = {'upstream_metadata': {'organic_link_counts': {'observed': 0, 'saved': 0}}}

        def post(path, payload):
            if path.endswith('/fail'):
                self.assertTrue(payload['retry'])
                self.assertNotIn('checkpoint', payload)
                return dict(task=dict(id=incoming['id'], status='pending'))
            return dict(task_id=incoming['id'], control_signal='none')

        self.collector.post.side_effect = post
        runtime.accept(incoming)
        clock = [1000.]
        with patch('realtime.config.Config', return_value=runtime.config), \
                patch('realtime.serp_worker.make_discovery', return_value=discovery), \
                patch('realtime.middle_keyword_sources.time.time', side_effect=lambda: clock[0]), \
                patch('realtime.middle_direct.datetime', wraps=datetime) as wall:
            wall.now.side_effect = lambda *args: datetime.fromtimestamp(clock[0], timezone.utc)
            self.assertFalse(runtime.poll(allow_claim=False))
            clock[0] = 1060.
            self.assertFalse(runtime.poll(allow_claim=False))
            self.assertFalse(any(call.args[0].endswith('/fail') for call in self.collector.post.call_args_list))
            clock[0] = 1179.
            self.assertFalse(runtime.poll(allow_claim=False))
            self.assertEqual(discovery._discover_google_page.call_count, 2)
            clock[0] = 1180.
            self.assertTrue(runtime.poll(allow_claim=False))
            with self.base.connect() as db:
                row = db.execute('SELECT state,status FROM sf_middle_direct_tasks').fetchone()
            self.assertEqual(row['status'], 'failed')
            failure = row['state']['keyword']['web_failures']['energy:1']
            self.assertEqual(failure['retry_at'], 1420.)
            self.assertNotIn('refused', failure)
            self.assertTrue(runtime.accept(incoming))
            self.assertFalse(runtime.poll(allow_claim=False))
            self.assertEqual(discovery._discover_google_page.call_count, 3)
            clock[0] = 1420.
            self.assertFalse(runtime.poll(allow_claim=False))
            self.assertEqual(discovery._discover_google_page.call_count, 4)
        with self.base.connect() as db:
            row = db.execute('SELECT state,status FROM sf_middle_direct_tasks').fetchone()
        self.assertEqual(row['status'], 'running')
        self.assertEqual(row['state']['keyword']['web_pages'], {'energy:1': []})
        self.assertNotIn('checkpoint', row['state']['keyword'])
        self.assertFalse(any(call.args[0].endswith(('/bulk', '/complete'))
                             for call in self.collector.post.call_args_list))
        self.collector.register.assert_not_called()

    def test_original_claim_accepts_both_task_modes_with_dataset_scope(self):
        runtime, incoming = self.keyword_runtime()
        self.collector.post.return_value = {'tasks': []}
        self.assertFalse(runtime.poll(allow_claim=True))
        claim = self.collector.post.call_args.args[1]
        self.assertEqual(claim['agent_id'], 'agent')
        self.assertEqual(claim['supported_task_types'], ['live_query', 'keyword_search'])
        self.assertEqual(claim['supported_dataset_ids'], ['social_media_raw'])

    def test_keyword_is_not_accepted_when_existing_collector_has_not_enabled_it(self):
        runtime, incoming = self.keyword_runtime()
        runtime.config = replace(runtime.config, whale_supported_task_types=('live_query',))
        with self.assertRaises(ValueError):
            runtime.accept(incoming)
        with self.base.connect() as db:
            self.assertIsNone(db.execute('SELECT 1 FROM sf_middle_direct_tasks').fetchone())

    def test_invalid_keyword_payload_is_reported_through_existing_lease(self):
        runtime, incoming = self.keyword_runtime()
        incoming['required_capabilities'] = ['body']
        self.collector.post.side_effect = lambda path, payload: (
            {'task': {'id': incoming['id']}} if path.endswith('/fail')
            else {'task_id': incoming['id'], 'control_signal': 'none'})
        runtime.accept(incoming)
        with patch('realtime.middle_keyword_sources.SourceScanner.scan') as scan:
            self.assertTrue(runtime.poll(allow_claim=False))
        scan.assert_not_called()
        failure = next(call.args[1] for call in self.collector.post.call_args_list if call.args[0].endswith('/fail'))
        self.assertEqual(failure['message'], 'unsupported_keyword_capability')
        self.assertFalse(failure['retry'])

    def test_generic_trends_claim_completes_with_one_keyword_series(self):
        config = replace(self.runtime.config, whale_source_platform='google_trends')
        runtime = DirectTasks(self.base, self.collector, source='google_trends', config=config)
        task = dict(self.task(), source_platform='google_trends')
        task['payload']['max_items'] = 5
        runtime.accept(task)

        def record(cid, config, **kwargs):
            with self.base.connect() as db:
                options = db.execute('SELECT options FROM serp_task_options WHERE campaign_id=%s',
                                     (cid,)).fetchone()['options']
            self.assertEqual(options['trends_mode'], 'keyword')
            self.assertEqual(options['trends_time_range'], 'today 3-m')
            series = dict(point_count=1, points=[dict(timestamp='2026-11-20T00:00:00Z', value=42)])
            item = dict(link='https://trends.google.com/trends/explore?q=energy', title='Energy trend')
            self.console.record(cid, source='google_trends', provider='google_trends_explore',
                                query='energy', page=1, language='en', elapsed_seconds=.1,
                                classification='results', response=dict(keyword_trends=series,
                                trending_searches=[dict(keyword='energy', numeric_trend_series=series,
                                                        articles=[item])]))
            return ()

        def post(path, payload):
            if path.endswith('/receipts'):
                return {'receipts': [{**key, 'status':'accepted', 'document_id':'doc_trends',
                                      'version_id':'ver_trends'} for key in payload]}
            return {}

        self.collector.post.side_effect = post
        with patch('realtime.serp_worker.run_serp_campaign', side_effect=record):
            self.assertTrue(runtime.poll(allow_claim=False))
        result = next(c.args[1]['result'] for c in self.collector.post.call_args_list
                      if c.args[0].endswith('/complete'))
        self.assertEqual(result['document_ids'], ['doc_trends'])
        self.assertEqual(result['collection_coverage']['entity_unit'], 'trend_series')
        self.assertEqual(result['collection_coverage']['point_count'], 1)
        with self.base.connect() as db:
            status = db.execute('SELECT status FROM sf_middle_direct_tasks').fetchone()['status']
        self.assertEqual(status, 'succeeded')

    def test_proxy_recovery_resumes_all_eleven_pages_under_same_direct_task(self):
        task = self.task()
        task['payload']['max_items'] = 11
        self.runtime.accept(task)

        def save_pages(cid, pages):
            for page in pages:
                self.console.record(cid, source='google_web', provider='openserp', query='energy',
                    page=page, language='en', elapsed_seconds=.1, classification='results', http_status=200,
                    response=dict(organic_results=[dict(link=f'https://example.org/{page}',
                                                        title=f'Page {page}', position=1)]))

        def fail_after_page_one(cid, config, **kwargs):
            self.assertEqual(config.google_web_max_pages, 11)
            save_pages(cid, [1])
            return ('energy: page 2: google web google_proxy_unavailable',)

        with patch('realtime.serp_worker.run_serp_campaign', side_effect=fail_after_page_one) as run:
            self.assertFalse(self.runtime.poll(allow_claim=False))
            self.assertFalse(self.runtime.poll(allow_claim=True))
            run.assert_called_once()
        with self.base.connect() as db:
            row = db.execute('SELECT state,status FROM sf_middle_direct_tasks').fetchone()
        self.assertEqual(row['status'], 'running')
        state = row['state']
        self.assertEqual(state['stage'], 'waiting_for_collection')
        self.assertEqual(state['collection_retry_code'], 'proxy_pool_unavailable')
        self.assertFalse(any(c.args[0].endswith('/fail') for c in self.collector.post.call_args_list))
        self.assertFalse(any(c.args[0].endswith('/claim') for c in self.collector.post.call_args_list))

        state['retry_at'] = '2000-01-01T00:00:00+00:00'
        self.runtime.save(state)
        restarted = DirectTasks(self.base, self.collector, source='google_web', config=self.runtime.config)
        def recover(cid, config, *, should_continue, skip_web_pages, collection_stop_at):
            self.assertEqual(cid, state['campaign_id'])
            self.assertEqual(skip_web_pages, {1})
            self.assertEqual(collection_stop_at, state['collection_deadline_at'])
            save_pages(cid, range(2, 12))
            return ()
        receipts = [dict(status='accepted', document_id=f'doc_{page}', version_id=f'ver_{page}')
                    for page in range(1, 12)]
        with patch('realtime.serp_worker.run_serp_campaign', side_effect=recover) as run, \
             patch('realtime.middle_ingest.processing_receipts', return_value=receipts):
            self.assertTrue(restarted.poll(allow_claim=False))
            run.assert_called_once()
        with self.base.connect() as db:
            final = db.execute('SELECT state,status FROM sf_middle_direct_tasks').fetchone()
            pages = db.execute('SELECT page FROM serp_requests WHERE campaign_id=%s ORDER BY page',
                               (state['campaign_id'],)).fetchall()
        self.assertEqual(final['status'], 'succeeded')
        self.assertEqual([r['page'] for r in pages], list(range(1, 12)))
        self.assertEqual(len(final['state']['messages']), 11)
        self.assertEqual(self.collector.post.call_args.args[0], '/v1/collection/tasks/ctask_direct/complete')

    def test_web_underfilled_round_recovers_gaps_then_refreshes_sparse_pages(self):
        task = self.task()
        task['payload']['max_items'] = 100
        self.runtime.accept(task)
        passes = []

        def run(cid, config, **kwargs):
            skipped = set(kwargs.get('skip_web_pages', ()))
            refreshed = set(kwargs.get('refresh_web_pages', ()))
            passes.append((skipped, refreshed))
            number = len(passes)
            for page in sorted(set(range(1, 12)) - skipped):
                if number == 1 and page in (3, 6):
                    self.console.record(cid, source='google_web', provider='openserp', query='energy',
                                        page=page, language='en', elapsed_seconds=.1,
                                        classification='error', http_status=502, error_code='openserp_engine_error',
                                        response={})
                    continue
                links = [dict(link=f'https://example.org/{number}-{page}-{i}', title='link', position=i + 1)
                         for i in range(2 if number == 1 else 10)]
                self.console.record(cid, source='google_web', provider='openserp', query='energy',
                                    page=page, language='en', elapsed_seconds=.1, classification='results',
                                    response=dict(organic_results=links))
            return ('page 3: google web openserp_engine_error',) if number == 1 else ()

        receipts = [dict(status='accepted', document_id=f'doc_{i}', version_id=f'ver_{i}') for i in range(100)]
        with patch('realtime.serp_worker.run_serp_campaign', side_effect=run), \
             patch('realtime.middle_ingest.processing_receipts', return_value=receipts), \
             patch('realtime.live_collection.time.sleep'):
            self.runtime.poll(allow_claim=False)
        self.assertEqual(len(passes), 3)
        self.assertEqual(set(range(1, 12)) - passes[1][0], {3, 6})
        self.assertEqual(passes[2][1], set(range(1, 12)) - {3, 6})
        with self.base.connect() as db:
            final = db.execute('SELECT state,status FROM sf_middle_direct_tasks').fetchone()
        self.assertEqual(final['status'], 'succeeded')
        self.assertEqual(len(final['state']['messages']), 100)
        self.assertFalse(final['state']['web_partial'])

    def test_expired_proxy_wait_reports_the_specific_reason_once(self):
        task = self.task()
        self.runtime.accept(task)
        self.runtime.save(dict(task=task, stage='waiting_for_collection', collection_deadline_at=1,
                               collection_retry_code='proxy_pool_unavailable'))
        with patch.object(self.runtime, 'collect') as collect:
            self.assertTrue(self.runtime.poll(allow_claim=False))
            self.assertFalse(self.runtime.poll(allow_claim=False))
            collect.assert_not_called()
        failures = [c.args[1] for c in self.collector.post.call_args_list if c.args[0].endswith('/fail')]
        self.assertEqual(failures, [{'agent_id': 'agent', 'message': 'proxy_pool_unavailable', 'retry': False}])
        with self.base.connect() as db:
            self.assertEqual(db.execute('SELECT status FROM sf_middle_direct_tasks').fetchone()['status'], 'failed')

    def test_web_delivers_saved_links_when_upstream_blocks_and_pool_runs_out(self):
        from realtime.live_collection import WEB_DELIVERY_RESERVE_SECONDS
        self.runtime.deadline_lookup = Mock(return_value=datetime.now(timezone.utc) +
                                            timedelta(seconds=WEB_DELIVERY_RESERVE_SECONDS + 5))
        task = self.task()
        task['payload']['deadline_at'] = self.runtime.deadline_lookup.return_value.isoformat()
        task['payload']['max_items'] = 20
        self.runtime.accept(task)
        def sample(cid, config, **kwargs):
            self.console.record(cid, source='google_web', provider='openserp', query='energy',
                page=1, language='en', elapsed_seconds=.1, classification='rate_limited',
                http_status=429, error_code='google_http_429', response={})
            self.record(cid, 'google_web', 'https://example.org/saved', 'Saved link')
            return ('energy: page 3: google web google_proxy_unavailable',)
        receipts = [dict(status='accepted', document_id='doc_saved', version_id='ver_saved')]
        with patch('realtime.serp_worker.run_serp_campaign', side_effect=sample), \
             patch('realtime.middle_ingest.processing_receipts', return_value=receipts):
            self.assertTrue(self.runtime.poll(allow_claim=False))
        completion = next(c.args[1] for c in self.collector.post.call_args_list
                          if c.args[0].endswith('/complete'))
        self.assertEqual(completion['result']['document_ids'], ['doc_saved'])
        self.assertEqual(completion['result']['returned_count'], 1)
        self.assertTrue(completion['result']['partial'])
        with self.base.connect() as db:
            final = db.execute('SELECT state,status FROM sf_middle_direct_tasks').fetchone()
        self.assertEqual(final['status'], 'succeeded')
        coverage = final['state']['messages'][0]['content']['platform_payload']['record']['collection_coverage']
        self.assertEqual(coverage['interruption_code'], 'proxy_pool_unavailable')

    def test_web_uses_delivery_reserve_to_send_saved_page_without_new_search(self):
        from realtime.live_collection import WEB_DELIVERY_RESERVE_SECONDS
        from uuid import NAMESPACE_URL, uuid5
        task = self.task()
        task['payload']['max_items'] = 20
        cid = str(uuid5(NAMESPACE_URL, 'whale-direct:'+task['id']))
        with self.base.connect() as db:
            db.execute("INSERT INTO campaigns(id,query,aliases,sources,daily_target,proxy_profile,status) "
                       "VALUES(%s,'energy','[]','[\"google_web\"]',10,'direct','active')",(cid,))
        self.record(cid, 'google_web', 'https://example.org/cutoff', 'Saved before cutoff')
        from realtime.product import now
        deadline = now()+timedelta(seconds=WEB_DELIVERY_RESERVE_SECONDS-5)
        self.runtime.deadline_lookup = Mock(return_value=deadline)
        task['payload']['deadline_at'] = deadline.isoformat()
        self.runtime.accept(task)
        receipts = [dict(status='accepted', document_id='doc_saved', version_id='ver_saved')]
        with patch('realtime.serp_worker.run_serp_campaign') as run, \
             patch('realtime.middle_ingest.processing_receipts', return_value=receipts):
            self.assertTrue(self.runtime.poll(allow_claim=False))
            run.assert_not_called()
        self.runtime.deadline_lookup.assert_not_called()
        with self.base.connect() as db:
            final = db.execute('SELECT state,status FROM sf_middle_direct_tasks').fetchone()
        self.assertEqual(final['status'], 'succeeded')
        self.assertEqual(final['state']['web_hard_deadline_at'], deadline.timestamp())
        self.assertTrue(final['state']['web_partial'])

    def test_news_resumes_after_proxy_cache_is_refreshed(self):
        import tempfile
        from pathlib import Path
        from realtime.proxy_pool import ProxyRecord
        from tests.search_budget_fixture import configure_fixture_live_search_budget

        configure_fixture_live_search_budget(self.base, ('google_http',))

        directory = self.enterContext(tempfile.TemporaryDirectory())
        config = replace(self.runtime.config, default_proxy_profile='private',
                         proxy_cache_dir=Path(directory), whale_source_platform='google_news')
        runtime = DirectTasks(self.base, self.collector, source='google_news', config=config)
        task = self.task()
        task['source_platform'] = 'google_news'
        runtime.accept(task)
        with patch('requests.Session.get') as get:
            self.assertFalse(runtime.poll(allow_claim=False))
            get.assert_not_called()
        with self.base.connect() as db:
            state = db.execute('SELECT state FROM sf_middle_direct_tasks').fetchone()['state']
        self.assertEqual(state['collection_retry_code'], 'proxy_pool_unavailable')
        state['retry_at'] = '2000-01-01T00:00:00+00:00'
        runtime.save(state)
        runtime.proxy_pool.cache.publish('private', [
            ProxyRecord('192.0.2.1', 8080, 'http', last_checked=datetime.now(timezone.utc).isoformat()),
        ], None)
        response = Mock(status_code=200, headers={})
        response.iter_content.return_value = [
            b'<rss><channel><item><title>Energy</title><link>https://example.org/recovery</link></item></channel></rss>',
        ]
        receipts = [dict(status='accepted', document_id='doc_news', version_id='ver_news')]
        with patch('requests.Session.get', return_value=response) as get, \
             patch('realtime.middle_ingest.processing_receipts', return_value=receipts):
            self.assertTrue(runtime.poll(allow_claim=False))
            get.assert_called_once()
        with self.base.connect() as db:
            final = db.execute('SELECT status FROM sf_middle_direct_tasks').fetchone()['status']
            attempts = db.execute('SELECT error_code,http_status FROM serp_requests WHERE campaign_id=%s '
                                  'ORDER BY completed_at', (state['campaign_id'],)).fetchall()
        self.assertEqual(final, 'succeeded')
        self.assertEqual(attempts, [
            {'error_code': 'proxy_pool_unavailable', 'http_status': None},
            {'error_code': None, 'http_status': 200},
        ])

    def test_direct_claim_is_durable_and_does_not_create_website_job(self):
        task=self.task()
        task['payload']['max_items'] = 1
        self.assertTrue(self.runtime.accept(task))
        with self.base.connect() as db:
            state=db.execute('SELECT state FROM sf_middle_direct_tasks').fetchone()['state']
            self.assertEqual(db.execute('SELECT count(*) n FROM sf_jobs').fetchone()['n'],0)
        with patch('realtime.serp_worker.run_serp_campaign') as run:
            def record(cid,config,*,should_continue,collection_stop_at):
                self.assertTrue(should_continue())
                self.record(cid,'google_web','https://example.org/direct','Direct result')
                for page in range(2, 12):
                    self.console.record(cid, source='google_web', provider='openserp', query='energy',
                        page=page, language='en', elapsed_seconds=.1, classification='empty', http_status=200,
                        response=dict(organic_results=[]))
            run.side_effect=record
            messages=self.runtime.collect(state)
        self.assertEqual(len(messages),1)
        self.assertEqual(messages[0]['source']['collection_task_id'],'ctask_direct')
        self.assertIn('platform_payload',messages[0]['content'])
        self.assertTrue(self.runtime.accept(task))
        changed=self.task();changed['payload']['query']='other'
        with self.assertRaises(ValueError):self.runtime.accept(changed)

    def test_idle_claim_then_saved_receipt_recovery(self):
        self.runtime.collect=Mock(return_value=[])
        def post(path,payload):
            if path.endswith('/claim'):return {'tasks':[self.task()]}
            return {}
        self.collector.post.side_effect=post
        self.assertTrue(self.runtime.poll(allow_claim=True))
        with self.base.connect() as db:
            row=db.execute('SELECT status,state FROM sf_middle_direct_tasks').fetchone()
        self.assertEqual(row['status'],'succeeded')
        self.assertEqual(row['state']['receipts'],[])
        self.runtime.collect.assert_called_once()

    def test_image_dispatch_does_not_claim_retired_asset_tasks(self):
        from realtime.middle_collector import image_conditions

        task = self.task()
        task['required_capabilities'] += ['condition:other', 'assets']
        task['payload']['conditions'] = image_conditions()
        def post(path, payload):
            if path.endswith('/claim'):
                capable = set(task['required_capabilities']) <= set(payload['declared_capabilities'])
                return {'tasks': [task] if capable else []}
            if path.endswith('/receipts'):
                return {'receipts': [{**key, 'status': 'accepted', 'document_id': 'doc_image',
                                      'version_id': 'ver_image'} for key in payload]}
            return {}

        def record(cid, config, *, should_continue):
            assert should_continue()
            with self.base.connect() as db:
                assert db.execute('SELECT sources FROM campaigns WHERE id=%s', (cid,)).fetchone()['sources'] == ['google_images']
            image_url = 'https://example.org/butterfly.jpg'
            self.console.record(cid, source='google_images', provider='openserp', query='energy',
                                page=1, language='en', classification='results', elapsed_seconds=.1,
                                response={'image_results': [{'link': image_url, 'image_url': image_url,
                                                            'title': 'Butterfly', 'position': 1}]})

        self.collector.post.side_effect = post
        with patch('realtime.serp_worker.run_serp_campaign', side_effect=record) as driver:
            self.assertFalse(self.runtime.poll(allow_claim=True))
        driver.assert_not_called()
        claim = next(call for call in self.collector.post.call_args_list if call.args[0].endswith('/claim'))
        self.assertNotIn('assets', claim.args[1]['declared_capabilities'])
        self.assertNotIn('condition:other', claim.args[1]['declared_capabilities'])
        with self.base.connect() as db:
            self.assertEqual(db.execute('SELECT count(*) AS count FROM sf_middle_direct_tasks').fetchone()['count'], 0)

    def test_transient_product_error_is_deferred_without_failing_task(self):
        self.runtime.accept(self.task())
        self.runtime.advance=Mock(side_effect=ProductError('middle_rate_limited','retry',429))
        self.runtime.poll(allow_claim=False)
        self.assertFalse(any(c.args[0].endswith('/fail') for c in self.collector.post.call_args_list))
        with self.base.connect() as db:
            row=db.execute('SELECT status,state FROM sf_middle_direct_tasks').fetchone()
        self.assertEqual(row['status'],'running')
        self.assertIn('retry_at',row['state'])
        self.runtime.advance.reset_mock()
        self.runtime.poll(allow_claim=False)
        self.runtime.advance.assert_not_called()

    def test_claim_for_website_keeps_original_owner_and_reserved_quota(self):
        from realtime.product import ProductStore
        from psycopg.types.json import Jsonb
        store=ProductStore(self.dsn)
        account=store.create_account(dict(name='website',monthly_limit=5))
        owner=store.authenticate(account['api_key'],rate_limit=False)
        jid,_=store.submit(owner,dict(query='energy',provider='middle'), 'website-owned', self.runtime.config)
        task=self.task()
        state=dict(middle_query_id='lq_direct',platform_task_ids=['ctask_direct'])
        with self.base.connect() as db:db.execute('UPDATE sf_jobs SET response=%s WHERE id=%s',(Jsonb(state),jid))
        self.assertFalse(self.runtime.accept(task))
        with self.base.connect() as db:
            row=db.execute('SELECT account_id,response,status FROM sf_jobs WHERE id=%s',(jid,)).fetchone()
            direct=db.execute('SELECT count(*) n FROM sf_middle_direct_tasks').fetchone()['n']
        self.assertEqual(str(row['account_id']),account['account_id'])
        self.assertEqual(row['response']['task']['id'],'ctask_direct')
        self.assertEqual(direct,0)
        self.assertEqual(store.usage(account['account_id'])['reserved'],1)

    def test_cancelled_website_query_cannot_become_a_direct_task(self):
        from realtime.product import ProductStore
        from psycopg.types.json import Jsonb

        store = ProductStore(self.dsn)
        account = store.create_account(dict(name='cancelled website', monthly_limit=5))
        owner = store.authenticate(account['api_key'], rate_limit=False)
        job_id, _ = store.submit(owner, dict(query='energy', provider='middle'),
                                  'cancelled-website-owned', self.runtime.config)
        state = dict(middle_query_id='lq_direct', platform_task_ids=['ctask_direct'])
        with self.base.connect() as connection:
            connection.execute('UPDATE sf_jobs SET response=%s WHERE id=%s', (Jsonb(state), job_id))
        store.cancel(account['account_id'], job_id)
        self.assertFalse(self.runtime.accept(self.task()))
        self.collector.post.assert_called_once_with('/v1/collection/tasks/ctask_direct/fail',
            dict(agent_id='agent', message='website_job_already_terminal', retry=False))
        with self.base.connect() as connection:
            direct = connection.execute('SELECT count(*) count FROM sf_middle_direct_tasks').fetchone()['count']
            saved = connection.execute('SELECT status,response FROM sf_jobs WHERE id=%s', (job_id,)).fetchone()
        self.assertEqual(direct, 0)
        self.assertEqual(saved['status'], 'cancelled')
        self.assertEqual(saved['response'], state)
        usage = store.usage(account['account_id'])
        self.assertEqual((usage['used'], usage['reserved']), (0, 0))

    def test_customer_cancellation_during_preflight_fences_the_next_upload(self):
        from realtime.product import ProductStore
        store = ProductStore(self.dsn)
        account = store.create_account(dict(name='cancel before upload', monthly_limit=5))
        owner = store.authenticate(account['api_key'], rate_limit=False)
        job_id, _ = store.submit(owner, dict(query='energy', provider='middle'), 'cancel-during-validation',
                                 self.runtime.config)
        runner = object.__new__(LiveRunner)
        runner.source, runner.store, runner.config = 'google_web', store, self.runtime.config
        runner.middle, runner.collector = Mock(), self.collector
        runner.middle.status.return_value = dict(platform_status='collecting')
        message = dict(dataset_id='social_media_raw', source=dict(
            source_platform='google_search', source_name='fixture', source_record_key='event'))
        state = dict(task=self.task(), middle_query_id='lq_direct', platform_task_ids=['ctask_direct'],
                     messages=[message], stage='ingest_pending')
        job = runner.load_step_job(dict(id=job_id))
        runner.save(job, state)
        job = runner.load_step_job(job)
        runner.collector.post.side_effect = lambda path, payload: (
            dict(receipts=[dict(payload[0], status='unknown')]) if path.endswith('/receipts') else {})
        runner.collector.preflight_ingest.side_effect = lambda *args, **kwargs: store.cancel(owner['id'], job_id)
        runner.collector.session.post.return_value = Mock(status_code=200, json=lambda: [dict(receipt_status='queued')])
        with self.assertRaises(ProductError) as cancelled:
            runner.advance(job)
        self.assertEqual(cancelled.exception.code, 'cancelled')
        runner.collector.preflight_ingest.assert_called_once()
        runner.collector.session.post.assert_not_called()
        current = runner.load_step_job(job)
        self.assertEqual(current['status'], 'cancelled')
        self.assertEqual(current['response'], state)
        runner.advance(current)
        runner.middle.cancel.assert_called_once_with('lq_direct')
        self.assertEqual(runner.load_step_job(job)['response']['stage'], 'cancelled_synced')
        usage = store.usage(owner['id'])
        self.assertEqual((usage['used'], usage['reserved']), (0, 0))

    def test_missing_proxy_inventory_releases_website_quota_without_middle_query(self):
        import tempfile
        from pathlib import Path
        from realtime.product import ProductStore
        from realtime.proxy_pool import ProxyPool

        store = ProductStore(self.dsn)
        account = store.create_account(dict(name='proxy admission', monthly_limit=5))
        owner = store.authenticate(account['api_key'], rate_limit=False)
        job_id, _ = store.submit(owner, dict(query='energy', provider='middle'),
                                 'proxy-admission-test', self.runtime.config)
        self.assertEqual(store.usage(account['account_id'])['reserved'], 1)
        runner = object.__new__(LiveRunner)
        runner.store, runner.middle, runner.collector = store, Mock(), Mock()
        runner.source = 'google_web'
        with tempfile.TemporaryDirectory() as temporary:
            runner.config = replace(self.runtime.config, default_proxy_profile='private',
                                    proxy_cache_dir=Path(temporary))
            runner.proxy_pool = ProxyPool(runner.config)
            with self.base.connect() as connection:
                job = connection.execute('SELECT * FROM sf_jobs WHERE id=%s', (job_id,)).fetchone()
            runner.advance(job, admission_only=True)
            runner.advance(job, admission_only=True)
        runner.middle.create.assert_not_called()
        runner.collector.register.assert_not_called()
        with self.base.connect() as connection:
            saved = connection.execute('SELECT status,charged,campaign_id,response,error_code FROM sf_jobs WHERE id=%s',
                                       (job_id,)).fetchone()
        self.assertEqual(saved['status'], 'failed')
        self.assertEqual(saved['charged'], 0)
        self.assertIsNone(saved['campaign_id'])
        self.assertEqual(saved['response']['credit_reservation'], 'not_requested')
        self.assertNotIn('middle_query_id', saved['response'])
        self.assertEqual(saved['error_code'], 'proxy_pool_unavailable')
        usage = store.usage(account['account_id'])
        self.assertEqual((usage['used'], usage['reserved']), (0, 0))

    def test_unknown_middle_submission_is_durable_before_retry_with_expired_inventory(self):
        import tempfile
        from pathlib import Path
        from realtime.product import ProductStore
        from realtime.proxy_pool import ProxyPool, ProxyRecord

        store = ProductStore(self.dsn)
        account = store.create_account(dict(name='unknown submission', monthly_limit=5))
        owner = store.authenticate(account['api_key'], rate_limit=False)
        job_id, _ = store.submit(owner, dict(query='energy', provider='middle'),
                                 'unknown-proxy-admission-test', self.runtime.config)
        runner = object.__new__(LiveRunner)
        runner.store, runner.middle, runner.collector = store, Mock(), Mock()
        runner.source = 'google_web'

        def read_job():
            with self.base.connect() as connection:
                return connection.execute('SELECT * FROM sf_jobs WHERE id=%s', (job_id,)).fetchone()

        def unknown(*args, **kwargs):
            self.assertTrue(read_job()['response']['middle_submission_started'])
            raise ProductError('middle_transport_unknown', 'unknown', 503)

        with tempfile.TemporaryDirectory() as temporary:
            runner.config = replace(self.runtime.config, default_proxy_profile='private',
                                    proxy_cache_dir=Path(temporary))
            runner.proxy_pool = ProxyPool(runner.config)
            runner.proxy_pool.cache.publish('private', [ProxyRecord('192.0.2.1', 8080, 'http',
                last_checked=datetime.now(timezone.utc).isoformat())], None)
            runner.middle.create.side_effect = unknown
            with self.assertRaises(ProductError):
                runner.advance(read_job(), admission_only=True)
            runner.proxy_pool.cache.publish('private', [], None)
            runner.middle.create.side_effect = None
            runner.middle.create.return_value = dict(middle_query_id='lq_recovered', platform_task_ids=['ctask_recovered'])
            runner.advance(read_job(), admission_only=True)
        saved = read_job()
        self.assertEqual(saved['status'], 'running')
        self.assertEqual(saved['response']['middle_query_id'], 'lq_recovered')
        self.assertEqual(runner.middle.create.call_count, 2)
        self.assertEqual(runner.middle.create.call_args_list[0], runner.middle.create.call_args_list[1])
        usage = store.usage(account['account_id'])
        self.assertEqual((usage['used'], usage['reserved']), (0, 1))

    def test_filled_quantity_stops_without_claiming_unsearched_pages(self):
        task = self.task()
        task['payload']['max_items'] = 3
        self.runtime.accept(task)
        with self.base.connect() as db:
            state = db.execute('SELECT state FROM sf_middle_direct_tasks').fetchone()['state']
        attempts = []

        def collect_pages(cid, config, *, should_continue, skip_web_pages=(), refresh_web_pages=(), collection_stop_at=None):
            self.assertEqual(config.google_web_max_pages, 11)
            self.assertTrue(should_continue())
            attempts.append((set(skip_web_pages), set(refresh_web_pages)))
            source_pages = ([(page, []) for page in range(3, 12)] if skip_web_pages
                            else [(1, ['a', 'b']), (2, ['b', 'c'])])
            for page, links in source_pages:
                self.console.record(cid, source='google_web', provider='openserp', query='energy',
                    page=page, language='en', elapsed_seconds=.1,
                    classification='results' if links else 'empty', http_status=200,
                    response=dict(organic_results=[dict(link='https://example.org/'+link,
                        title=link, position=rank) for rank, link in enumerate(links, 1)]))

        with patch('realtime.serp_worker.run_serp_campaign', side_effect=collect_pages), \
             patch('realtime.live_collection.time.sleep'):
            messages = self.runtime.collect(state)
        self.assertEqual(attempts, [(set(), set())])
        self.assertEqual(len(messages), 3)
        records = [m['content']['platform_payload']['record'] for m in messages]
        self.assertEqual([r['page'] for r in records], [1, 1, 2])
        for record in records:
            coverage = record['collection_coverage']
            self.assertEqual(coverage['pages_searched'], [1, 2])
            self.assertEqual(coverage['missing_pages'], list(range(3, 12)))
            self.assertEqual(coverage['stop_reason'], 'max_items_reached')
            self.assertFalse(coverage['scope_complete'])
        self.assertTrue(all(r['collection_coverage']['delivered_entities'] == 3 for r in records))
