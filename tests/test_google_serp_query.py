import io
import json
import os
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timezone
from http.server import ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from uuid import uuid4

import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo
from psycopg.types.json import Jsonb

from realtime.campaign_store import CampaignStore
from realtime.config import Config
from realtime.google_serp_http import handle
from realtime.google_serp_query import SerpQueries, publish_collected_result, realtime_page_budget, search_parameters
from realtime.product import ProductError, ProductStore
from realtime.serp_console import ConsoleStore


def test_realtime_scope_is_explicit_and_cannot_request_deep_collection():
    assert search_parameters({'query': ' battery '}) == dict(query='battery', region='US', language='en', max_items=20)
    for payload in ({'query': 'q', 'max_items': 21}, {'query': 'q', 'max_items': True},
                    {'query': 'q', 'provider': 'direct'}, {'query': 'q', 'source': 'google_images'}):
        with unittest.TestCase().assertRaises(ProductError):
            search_parameters(payload)


def test_realtime_openapi_distinguishes_results_from_persistence_and_documents_limits():
    from realtime.google_serp_schema import openapi

    schema = openapi()
    query = schema['paths']['/v1/google/serp/query']['post']
    assert set(query['responses']) >= {'200', '202', '401', '429'}
    assert query['requestBody']['content']['application/json']['schema']['properties']['max_items']['maximum'] == 20
    batch = schema['paths']['/v1/google/serp/batch']['post']
    assert batch['requestBody']['content']['application/json']['schema']['properties']['searches']['maxItems'] == 100
    result = query['responses']['200']['content']['application/json']['schema']['properties']
    assert result['credits_charged']['nullable']
    assert result['persistence_status']['enum'] == ['pending', 'verified', 'failed', 'cancelled']


@unittest.skipUnless(os.getenv('TEST_DATABASE_URL'), 'requires isolated PostgreSQL')
class SerpQueryIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.root = os.environ['TEST_DATABASE_URL']
        self.schema = 'serp_query_' + uuid4().hex
        with psycopg.connect(self.root) as db:
            db.execute(sql.SQL('CREATE SCHEMA {}').format(sql.Identifier(self.schema)))
        self.dsn = make_conninfo(self.root, options=f'-c search_path={self.schema}')
        self.base = CampaignStore(self.dsn)
        self.config = Config(database_url=self.dsn, default_proxy_profile='direct')
        console = ConsoleStore(self.dsn)
        console.initialize()
        console.initialize_console(self.config)
        self.store = ProductStore(self.dsn)
        self.store.initialize()
        self.queries = SerpQueries(self.store)
        self.key = self.store.create_account(dict(name='serp', monthly_limit=200, concurrency=100))
        self.account = self.store.authenticate(self.key['api_key'], rate_limit=False)
        other_key = self.store.create_account(dict(name='other', monthly_limit=10))
        self.other = self.store.authenticate(other_key['api_key'], rate_limit=False)

    def tearDown(self):
        self.base.pool.close()
        with psycopg.connect(self.root) as db:
            db.execute(sql.SQL('DROP SCHEMA {} CASCADE').format(sql.Identifier(self.schema)))

    def submit(self, payload=None, key='query'):
        return self.queries.submit(self.account, payload or {'query': 'battery'}, key, self.config)[0]

    def request(self, method, path, raw, key='http'):
        replies = []
        handler = SimpleNamespace(
            path=path, config=self.config, client_address=('127.0.0.1', 123),
            headers={'Authorization': 'Bearer ' + self.key['api_key'], 'Content-Type': 'application/json',
                     'Content-Length': str(len(raw)), 'Idempotency-Key': key},
            rfile=io.BytesIO(raw), send_json=lambda result, status=200: replies.append((result, status)))
        with patch.dict(os.environ, {'SEARCHFLOW_PRODUCT_ENABLED': 'true'}):
            assert handle(handler, method)
        return replies[0]

    def test_persisted_result_is_available_before_middle_readback_and_after_new_service_instance(self):
        run_id = self.submit()
        result, status = self.queries.status(self.account['id'], run_id)
        self.assertEqual(status, 202)
        self.assertFalse(result['result_ready'])
        snapshot = dict(query='battery', occurrences=[dict(title='Real title', snippet='Saved snippet')])
        publish_collected_result(self.base, run_id, snapshot)
        result, status = SerpQueries(ProductStore(self.dsn)).status(self.account['id'], run_id)
        self.assertEqual(status, 200)
        self.assertEqual(result['result'], snapshot)
        self.assertEqual(result['persistence_status'], 'pending')
        self.assertFalse(result['readback_verified'])
        self.assertEqual(self.store.job(self.account['id'], run_id)['status'], 'queued')
        self.assertEqual(result['usage_units_charged'], 0)
        self.assertIsNone(result['credits_charged'])

    def test_realtime_tables_coexist_with_the_existing_analysis_projection(self):
        from realtime.google_api import GoogleDomainService
        from realtime.google_projection import ObservationProjection

        service = GoogleDomainService(self.dsn)
        service.initialize()
        ObservationProjection(self.dsn, registry=service.registry).initialize()
        self.store.initialize()
        run_id = self.submit()
        self.assertEqual(self.queries.status(self.account['id'], run_id)[1], 202)
        with self.base.connect() as db:
            columns = db.execute("SELECT column_name FROM information_schema.columns "
                                 "WHERE table_schema=current_schema() AND table_name='sf_google_serp_runs'").fetchall()
        self.assertIn('tenant_id', [column['column_name'] for column in columns])
        self.assertNotIn('job_id', [column['column_name'] for column in columns])

    def test_concurrent_idempotency_creates_only_one_quota_reservation(self):
        with ThreadPoolExecutor(max_workers=5) as pool:
            identifiers = list(pool.map(lambda _: self.submit(), range(5)))
        self.assertEqual(len(set(identifiers)), 1)
        self.assertEqual(self.store.usage(self.account['id'])['reserved'], 1)
        with self.assertRaises(ProductError) as error:
            self.submit({'query': 'different'})
        self.assertEqual(error.exception.code, 'idempotency_conflict')

    def test_run_and_batch_are_private_to_the_exact_owner(self):
        run_id = self.submit()
        batch = self.queries.batch(self.account, {'searches': [{'query': 'batch'}]}, 'batch', self.config)
        for operation in (lambda: self.queries.status(self.other['id'], run_id),
                          lambda: self.queries.batch_status(self.other['id'], batch['batch_id'])):
            with self.assertRaises(ProductError) as error:
                operation()
            self.assertEqual(error.exception.status, 404)

    def test_hundred_word_batch_is_durable_idempotent_and_keeps_item_order(self):
        payload = {'searches': [{'query': f'word {index}'} for index in range(100)]}
        first = self.queries.batch(self.account, payload, 'hundred', self.config)
        second = self.queries.batch(self.account, payload, 'hundred', self.config)
        self.assertEqual(len(set(first['run_ids'])), 100)
        self.assertEqual(first['run_ids'], second['run_ids'])
        self.assertEqual(first['batch_id'], second['batch_id'])
        self.assertTrue(second['reused'])
        self.assertEqual(self.store.usage(self.account['id'])['reserved'], 100)
        for index in (0, 50, 99):
            self.assertEqual(self.store.job(self.account['id'], first['run_ids'][index])['parameters']['query'],
                             f'word {index}')
        with self.assertRaises(ProductError) as error:
            self.queries.batch(self.account, {'searches': [{'query': 'changed'}]}, 'hundred', self.config)
        self.assertEqual(error.exception.code, 'idempotency_conflict')

    def test_batch_failure_rolls_back_jobs_and_reservations(self):
        with self.assertRaises(ProductError):
            self.queries.batch(self.other, {'searches': [{'query': str(index)} for index in range(4)]},
                               'too-many', self.config)
        self.assertEqual(self.store.jobs(self.other['id']), [])
        self.assertEqual(self.store.usage(self.other['id'])['reserved'], 0)

    def test_collector_marks_only_explicit_realtime_jobs_with_a_smaller_page_budget(self):
        from realtime.middle_live_runtime import LiveRunner

        run_id = self.submit()
        runner = object.__new__(LiveRunner)
        runner.store = self.store
        self.assertTrue(runner.load_step_job({'id': run_id})['serp_run'])
        self.assertEqual(realtime_page_budget(self.base, run_id), 2)
        regular, _ = self.store.submit(self.account, {'query': 'deep default'}, 'regular', self.config)
        self.assertFalse(runner.load_step_job({'id': regular})['serp_run'])
        self.assertIsNone(realtime_page_budget(self.base, regular))

    def test_failure_and_cancel_cannot_publish_or_expose_new_results(self):
        for state in ('failed', 'cancelled'):
            run_id = self.submit(key=state)
            self.store.finish(run_id, state, error='serp_page1_blocked')
            publish_collected_result(self.base, run_id, {'occurrences': ['must not publish']})
            result, status = self.queries.status(self.account['id'], run_id)
            self.assertEqual(status, 200)
            self.assertEqual(result['status'], state)
            self.assertFalse(result['result_ready'])
            self.assertEqual(result['usage_units_charged'], 0)

    def test_result_is_immutable_and_persistence_failure_does_not_hide_collected_data(self):
        run_id = self.submit()
        publish_collected_result(self.base, run_id, {'occurrences': ['original']})
        publish_collected_result(self.base, run_id, {'occurrences': ['replacement']})
        self.store.finish(run_id, 'failed', error='middle_ingest_rejected')
        result, _ = self.queries.status(self.account['id'], run_id)
        self.assertEqual(result['result']['occurrences'], ['original'])
        self.assertEqual(result['status'], 'succeeded')
        self.assertEqual(result['persistence_status'], 'failed')
        self.assertEqual(result['persistence_error_code'], 'middle_ingest_rejected')

    def test_collection_and_recovery_envelope_are_committed_together(self):
        from realtime.middle_live_runtime import LiveRunner

        run_id = self.submit()
        runner = object.__new__(LiveRunner)
        runner.store = self.store
        job = self.store.job(self.account['id'], run_id)
        snapshot = {'occurrences': ['observed']}
        with patch('realtime.google_serp_query.publish_collected_result', side_effect=RuntimeError('interrupted')):
            with self.assertRaises(RuntimeError):
                runner.save(job, {'messages': ['never committed']}, collected_record=snapshot)
        self.assertIsNone(self.store.job(self.account['id'], run_id)['response'])
        self.assertFalse(self.queries.status(self.account['id'], run_id)[0]['result_ready'])
        state = {'messages': ['durable payload'], 'stage': 'ingest_pending'}
        runner.save(job, state, collected_record=snapshot)
        self.assertEqual(self.store.job(self.account['id'], run_id)['response'], state)
        self.assertEqual(self.queries.status(self.account['id'], run_id)[0]['result'], snapshot)

    def test_wait_returns_collected_result_without_waiting_for_billing_or_readback(self):
        run_id = self.submit()

        def collect():
            time.sleep(0.02)
            publish_collected_result(self.base, run_id, {'occurrences': ['observed']})

        thread = threading.Thread(target=collect)
        thread.start()
        try:
            result, status = self.queries.wait(self.account['id'], run_id, deadline=time.monotonic() + 2)
        finally:
            thread.join()
        self.assertEqual(status, 200)
        self.assertTrue(result['result_ready'])
        self.assertEqual(result['persistence_status'], 'pending')

    def test_http_fallback_returns_pollable_run_and_rejects_ambiguous_json(self):
        with patch('realtime.google_serp_http.SYNC_WAIT_SECONDS', 0.02):
            result, status = self.request('POST', '/v1/google/serp/query', b'{"query":"battery"}')
        self.assertEqual(status, 202)
        run_id = result['run_id']
        result, status = self.request('GET', '/v1/google/serp/' + run_id, b'')
        self.assertEqual(status, 202)
        self.assertEqual(result['run_id'], run_id)
        _, status = self.request('POST', '/v1/google/serp/query', b'{"query":"one","query":"two"}')
        self.assertEqual(status, 400)
        result, status = self.request('POST', '/v1/google/serp/batch', b'{"searches":[{"query":"batch"}]}')
        self.assertEqual(status, 202)
        result, status = self.request('GET', result['poll_url'], b'')
        self.assertEqual(status, 200)
        self.assertEqual(len(result['runs']), 1)

    def test_google_namespace_routes_realtime_requests_without_enabling_research_metadata(self):
        from realtime.google_http import handle as google_handle

        replies = []
        handler = SimpleNamespace(path='/v1/google/serp/openapi.json', config=self.config,
                                  client_address=('127.0.0.1', 123),
                                  headers={'Authorization': 'Bearer ' + self.key['api_key']},
                                  send_json=lambda result, status=200: replies.append((result, status)))
        with patch.dict(os.environ, {'SEARCHFLOW_PRODUCT_ENABLED': 'true',
                                     'SEARCHFLOW_GOOGLE_DOMAIN_ENABLED': 'false'}):
            self.assertTrue(google_handle(handler, 'GET'))
        self.assertEqual(replies[0][1], 200)
        self.assertIn('/v1/google/serp/query', replies[0][0]['paths'])

    def test_feature_endpoints_read_only_the_owned_saved_observation(self):
        run_id = self.submit()
        snapshot = {'field_adaptation': {'features': [dict(feature_id='feature', request_id='request',
            feature_type='ai_summary', citation_availability='available', citations_partial=False,
            citation_urls=['https://example.org/article'])]}}
        publish_collected_result(self.base, run_id, snapshot)
        result, status = self.request('GET', '/v1/google/aio/citations?run_id=' + run_id, b'')
        self.assertEqual(status, 200)
        self.assertEqual(result['feature']['items'][0]['domain'], 'example.org')
        self.assertEqual(self.store.usage(self.account['id'])['reserved'], 1)
        _, status = self.request('GET', '/v1/google/paa?run_id=' + run_id + '&run_id=' + run_id, b'')
        self.assertEqual(status, 400)

    def test_autocomplete_collection_is_durable_single_attempt_and_tenant_private(self):
        from realtime.google_autocomplete import collect_for_run, recover_interrupted
        from tests.test_google_autocomplete import saved
        run_id = self.submit()
        publish_collected_result(self.base, run_id, {'occurrences': ['observed']})
        with patch('realtime.google_autocomplete.collect', return_value=saved()) as source:
            collect_for_run(self.base, run_id, self.config)
            collect_for_run(self.base, run_id, self.config)
        source.assert_called_once()
        result, status = self.request('GET', '/v1/google/autocomplete?run_id=' + run_id, b'')
        self.assertEqual(status, 200)
        self.assertEqual(result['feature']['observations'][0]['items'][0]['suggestion'], 'battery life')
        self.assertEqual(SerpQueries(ProductStore(self.dsn)).autocomplete_status(self.account['id'], run_id)[0]['feature'], result['feature'])
        with self.assertRaises(ProductError) as error:
            self.queries.autocomplete_status(self.other['id'], run_id)
        self.assertEqual(error.exception.status, 404)
        other_run = self.submit(key='interrupted')
        publish_collected_result(self.base, other_run, {'occurrences': []})
        with self.base.connect() as db:
            db.execute('UPDATE sf_google_realtime_serp_runs SET autocomplete=%s WHERE job_id=%s',
                       (Jsonb(dict(status='running')), other_run))
        recover_interrupted(self.base)
        with patch('realtime.google_autocomplete.collect') as source:
            collect_for_run(self.base, other_run, self.config)
        source.assert_not_called()
        result, status = self.queries.autocomplete_status(self.account['id'], other_run)
        self.assertEqual(status, 200)
        self.assertEqual(result['feature']['error_code'], 'autocomplete_transport_unknown')

    def test_slow_autocomplete_does_not_hide_serp_results_and_get_never_collects(self):
        from realtime.google_autocomplete import collect_for_run
        from tests.test_google_autocomplete import saved
        run_id = self.submit()
        publish_collected_result(self.base, run_id, {'occurrences': ['observed']})
        started, release = threading.Event(), threading.Event()

        def slow(*_, **__):
            started.set()
            if not release.wait(2):
                raise RuntimeError('test collection was not released')
            return saved()

        with patch('realtime.google_autocomplete.collect', side_effect=slow) as source:
            worker = threading.Thread(target=collect_for_run, args=(self.base, run_id, self.config))
            worker.start()
            try:
                self.assertTrue(started.wait(1))
                self.assertTrue(self.queries.status(self.account['id'], run_id)[0]['result_ready'])
                result, status = self.request('GET', '/v1/google/autocomplete?run_id=' + run_id, b'')
                self.assertEqual(status, 202)
                self.assertFalse(result['result_ready'])
                self.assertEqual(result['autocomplete_status'], 'running')
                source.assert_called_once()
            finally:
                release.set()
                worker.join(3)
            self.assertFalse(worker.is_alive())
        self.assertTrue(self.queries.autocomplete_status(self.account['id'], run_id)[0]['result_ready'])

    def test_cancelled_run_cannot_start_autocomplete_or_leave_an_unfinished_module_poll(self):
        from realtime.google_autocomplete import collect_for_run
        run_id = self.submit()
        publish_collected_result(self.base, run_id, {'occurrences': ['observed']})
        self.store.finish(run_id, 'cancelled')
        with patch('realtime.google_autocomplete.collect') as source:
            collect_for_run(self.base, run_id, self.config)
        source.assert_not_called()
        result, status = self.queries.autocomplete_status(self.account['id'], run_id)
        self.assertEqual(status, 200)
        self.assertFalse(result['result_ready'])
        self.assertEqual(result['status'], 'cancelled')

    def test_exhausted_global_budget_fails_real_precollection_without_google_middle_or_customer_debit(self):
        from realtime.middle_live_runtime import LiveRunner
        from realtime.search_budget import SearchBudget
        budget = SearchBudget(self.base)
        budget.configure(daily_limit='50', daily_fixed_cost='50', approval_ref='fixture:fully-allocated')
        budget.quote('google_web', 'openserp', maximum_cost='1', approval_ref='fixture:bounded-attempt',
                     expires_at=datetime(2099, 1, 1, tzinfo=timezone.utc))
        run_id = self.submit()
        runner = object.__new__(LiveRunner)
        runner.config, runner.store, runner.links = self.config, self.store, self.base
        runner.source = 'google_web'
        runner.middle, runner.collector = Mock(), Mock()
        with patch('realtime.free_google.GoogleTransport._fetch') as upstream:
            runner.precollect_realtime(runner.load_step_job({'id': run_id}))
        upstream.assert_not_called()
        runner.middle.create.assert_not_called()
        runner.collector.post.assert_not_called()
        result, status = self.request('GET', '/v1/google/serp/' + run_id, b'')
        self.assertEqual(status, 200)
        self.assertEqual(result['status'], 'failed')
        self.assertEqual(result['error_code'], 'search_daily_budget_exceeded')
        self.assertEqual(result['credits_charged'], 0)
        self.assertEqual(self.store.usage(self.account['id'])['reserved'], 0)
        self.assertEqual(self.store.usage(self.account['id'])['used'], 0)
        with self.base.connect() as db:
            self.assertEqual(db.execute('SELECT count(*) AS count FROM sf_search_budget_calls').fetchone()['count'], 0)

    def test_saved_trends_endpoint_uses_actual_owned_request_and_retains_legacy_routing(self):
        from tests.product_job_fixture import legacy_private_job
        from realtime.google_search_module_views import trends_series_view
        from realtime.customer_data import CustomerDataStore
        from tests.test_google_search_module_views import record
        original = record()
        series = original['topics'][0]['numeric_trend_series']
        job_id, campaign_id = legacy_private_job(self.store, self.account,
            dict(query='battery', source='google_trends'), 'saved-series', self.config)
        console = ConsoleStore(self.dsn)
        request_id = console.record(campaign_id, source='google_trends', provider='google_trends_explore',
            query='battery', page=1, language='en', classification='results', http_status=200, elapsed_seconds=.1,
            response=dict(search_parameters=dict(q='battery', geo='US', hl='en', time='today 3-m', mode='keyword'),
                trending_searches=[dict(keyword='battery', data_kind='keyword_interest_over_time',
                                       numeric_trend_series=series, articles=[])]))
        self.store.finish(job_id, 'succeeded', {'origin_request_id': request_id})
        saved = CustomerDataStore(self.store, self.account['id']).request(request_id)
        for identity in ('job_id=' + job_id, 'request_id=' + request_id):
            result, status = self.request('GET', '/v1/google/trends/series?' + identity, b'')
            self.assertEqual(status, 200)
            self.assertEqual(result['feature'], trends_series_view(saved))
            self.assertEqual(result['feature']['series'][0]['points'][1]['value'], 42)
        result, status = self.request('GET', '/v1/google/trends/series?job_id=' + job_id + '&request_id=' + request_id, b'')
        self.assertEqual(status, 400)
        self.assertFalse(handle(SimpleNamespace(path='/v1/google/trends/series?term=battery&geo=US'), 'GET'))
        with self.assertRaises(ProductError):
            CustomerDataStore(self.store, self.other['id']).request(request_id)

    def test_http_worker_and_pinned_readback_keep_the_same_observation(self):
        from tests.test_google_autocomplete import saved as saved_autocomplete
        from realtime.middle_live_runtime import LiveRunner
        from realtime.serp_store import SerpStore
        from realtime.web import Handler

        config = replace(self.config, whale_source_platform='google_search',
                         whale_supported_task_types=('live_query',))
        runner = object.__new__(LiveRunner)
        runner.config, runner.store, runner.source = config, self.store, 'google_web'
        runner.links = self.base
        runner.collector = Mock(agent_id='acceptance-collector')
        runner.middle, runner.reader, runner.heartbeat = Mock(), Mock(), Mock()
        observations = SerpStore(self.dsn)

        class ApiHandler(Handler):
            def log_message(self, *_):
                pass

        ApiHandler.config = config
        server = ThreadingHTTPServer(('127.0.0.1', 0), ApiHandler)
        serving = threading.Thread(target=server.serve_forever, daemon=True)
        serving.start()
        base_url = f'http://127.0.0.1:{server.server_port}'
        headers = {'Authorization': 'Bearer ' + self.key['api_key'], 'Content-Type': 'application/json'}

        def request(path, *, query=None):
            payload = json.dumps({'query': query, 'max_items': 10}).encode() if query else None
            request_headers = dict(headers, **({'Idempotency-Key': query} if query else {}))
            with urlopen(Request(base_url + path, data=payload, headers=request_headers), timeout=10) as response:
                return response.status, json.load(response)

        def collect(campaign_id, _config, **_options):
            with self.base.connect() as db:
                query = db.execute('SELECT query FROM campaigns WHERE id=%s', (campaign_id,)).fetchone()['query']
            clock = datetime.now(timezone.utc).isoformat()
            params = urlencode({'q': query, 'gl': 'us', 'hl': 'en'})
            source = dict(query={'text': query, 'region': 'US', 'lang': 'en'},
                          meta={'serp_locale': dict(version='google-serp-locale-1',
                              final_url='https://www.google.com/search?' + params, exit_country='US',
                              exit_verified_at=clock, verification_method='provider_exit_probe', egress_ref='a' * 64)})
            results = [dict(link='https://www.reddit.com/r/example', title='Observed title',
                            snippet='Observed snippet', position=1)]
            outcome = dict(page=1, classification='results', http_status=200,
                           response=dict(organic_results=results, upstream_response=source))
            if query == 'blocked':
                observations.record(campaign_id, query=query, language='en', provider='openserp',
                                    elapsed_seconds=0.1, **dict(outcome, page=2))
                outcome = dict(page=1, classification='captcha', http_status=429, error_code='google_captcha')
            observations.record(campaign_id, query=query, language='en', provider='openserp',
                                elapsed_seconds=0.1, **outcome)
            return ('google_captcha',) if query == 'blocked' else ()

        try:
            with patch.dict(os.environ, {'SEARCHFLOW_PRODUCT_ENABLED': 'true'}), \
                 patch('realtime.middle_live_runtime.run_serp_campaign', side_effect=collect) as upstream, \
                 patch('realtime.google_autocomplete.collect', return_value=saved_autocomplete(query='observed')) as suggestions, \
                 runner.realtime_precollection():
                started = time.monotonic()
                status, result = request('/v1/google/serp/query', query='observed')
                self.assertLess(time.monotonic() - started, 8)
                self.assertEqual(status, 200)
                self.assertEqual(result['persistence_status'], 'pending')
                runner.middle.create.assert_not_called()
                runner.collector.post.assert_not_called()
                item = result['result']['organic_items'][0]
                self.assertEqual((item['organic_position'], item['domain'], item['is_forum_or_ugc']),
                                 (1, 'www.reddit.com', True))
                job = runner.load_step_job({'id': result['run_id']})
                with self.base.connect() as db:
                    self.assertFalse(db.execute('SELECT 1 FROM whale_task_runs').fetchone())
                self.assertEqual(job['response']['stage'], 'realtime_prepared')
                deadline = time.monotonic() + 2
                while self.queries.autocomplete_status(self.account['id'], result['run_id'])[1] == 202:
                    self.assertLess(time.monotonic(), deadline)
                    time.sleep(.01)
                runner.middle.create.return_value = dict(
                    middle_query_id='lq_observed', platform_task_ids=['task-observed'], platform_status='collecting')
                runner.collector.post.return_value = {'tasks': [
                    dict(id='task-observed', task_type='live_query', source_platform='google_search',
                         dataset_id=config.whale_dataset_id, required_capabilities=['body'],
                         payload=dict(query='observed', region='US', language='en', max_items=10,
                                      resource_kind='content', live_query_id='lq_observed',
                                      deadline_at=job['deadline_at'].isoformat()))]}
                runner.advance(job, prepare_only=True)
                job = runner.load_step_job(job)
                runner.advance(job, owned_only=True)
                job = runner.load_step_job(job)
                upstream.assert_called_once()
                state = job['response']
                message = state['messages'][0]
                contents = message['content']
                self.assertEqual(contents['body_text'], 'Observed title\nwww.reddit.com\nObserved snippet')
                self.assertEqual(contents['platform_payload']['record']['occurrences'][0],
                                 result['result']['occurrences'][0])
                self.assertEqual(contents['platform_payload']['record']['autocomplete_collection']['status'], 'succeeded')
                suggestions.assert_called_once()
                relaunched = SerpQueries(ProductStore(self.dsn))
                self.assertEqual(relaunched.status(self.account['id'], result['run_id'])[0]['result'],
                                 result['result'])

                from realtime.google_whale_readback import WhaleReadbackClient

                runner.reader = WhaleReadbackClient('https://middle.test', 'mock')
                version = dict(document_id='doc-1', version_id='ver-1',
                               version=dict(document_id='doc-1', version_id='ver-1'),
                               platform_payload=contents['platform_payload'])
                document = dict(id='doc-1', dataset_id=config.whale_dataset_id, source_platform='google_search',
                                external_content_id=contents['external_content_id'])
                runner.reader._read_pair = Mock(return_value=(document, version))
                state['receipts'] = [dict(status='accepted', document_id='doc-1', version_id='ver-1')]
                runner.finish_readback(job, state)
                _, verified = request(result['poll_url'])
                self.assertEqual(verified['persistence_status'], 'verified')
                self.assertEqual(verified['result'], result['result'])

                runner.middle.create.reset_mock()
                runner.collector.post.reset_mock()
                started = time.monotonic()
                status, failed = request('/v1/google/serp/query', query='blocked')
                self.assertLess(time.monotonic() - started, 5)
                self.assertEqual((status, failed['status'], failed['error_code']),
                                 (200, 'failed', 'serp_page1_blocked'))
                self.assertNotIn('result', failed)
                self.assertEqual(failed['usage_units_charged'], 0)
                self.assertEqual(failed['credits_charged'], 0)
                runner.middle.create.assert_not_called()
                runner.collector.post.assert_not_called()
                self.assertEqual(self.store.usage(self.account['id'])['reserved'], 0)
        finally:
            server.shutdown()
            server.server_close()
            serving.join()
