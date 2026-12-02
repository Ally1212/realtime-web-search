from tests.product_job_fixture import legacy_private_job
import io
import json
import os
import threading
import tempfile
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
import unittest
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from uuid import uuid4

import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo

from realtime.campaign_store import CampaignStore
from realtime.config import Config
from realtime.product import ProductError, ProductStore, ProductService, compare_snapshots, domain_name, parameters, provision_admin_key, admin_secret
from realtime.product_http import data_openapi, handle, openapi
from realtime.serp_console import ConsoleStore


class ProductUnitTests(unittest.TestCase):
    def test_data_api_catalog_opens_with_history_and_excludes_analysis(self):
        document = data_openapi()
        paths = document['paths']
        self.assertEqual(next(iter(paths)), '/v1/data/requests')
        for path in ('/v1/search', '/v1/jobs/{id}/status', '/v1/google/local/jobs',
                     '/v1/data/requests/{id}/export', '/v1/data/subscriptions'):
            self.assertIn(path, paths)
        self.assertFalse(any(p.startswith(('/v1/analytics/', '/v1/monitors')) for p in paths))
        self.assertEqual(len(paths), 17)
        self.assertNotIn('/v1/keys', paths)
        self.assertNotIn('/v1/data/quality', paths)
        self.assertIn('/v1/keys', openapi()['paths'])
        self.assertEqual(set(paths['/v1/data/subscriptions']), {'post'})
        pull = paths['/v1/data/subscriptions/{id}/pull']['post']['requestBody']
        self.assertTrue(pull['required'])
        self.assertEqual(pull['content']['application/json']['example'], {})
        self.assertIn('/v1/analytics/summary', openapi()['paths'])
        sources = paths['/v1/search']['post']['requestBody']['content']['application/json']['schema']['properties']['source']
        self.assertNotIn('google_images', sources['enum'])
        self.assertIn('google_images_retired', sources['description'])
        self.assertEqual(document['security'], [{'bearerAuth': []}])
        self.assertEqual(set(document['components']['securitySchemes']), {'bearerAuth'})
        for path, operations in paths.items():
            expected = [] if path in ('/v1/docs', '/v1/capabilities') else [{'bearerAuth': []}]
            for operation in operations.values():
                self.assertEqual(operation['security'], expected, path)

    def test_admin_key_provision_is_private_and_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ,{'SEARCHFLOW_ADMIN_KEY_FILE':tmp+'/private/key','SEARCHFLOW_ADMIN_KEY':''}):
            p=provision_admin_key();first=p.read_text()
            self.assertTrue(first.startswith('sf_admin_'))
            self.assertEqual(p.stat().st_mode & 0o777,0o600)
            provision_admin_key();self.assertEqual(p.read_text(),first)
            self.assertEqual(admin_secret(),first.strip())

    def test_domain_and_search_scope(self):
        self.assertEqual(domain_name('https://www.Example.com/path'),'example.com')
        for host in ('127.0.0.1','https://user:pass@example.com','localhost','bad_domain.com','example.com:80'):
            with self.assertRaises(ProductError):domain_name(host)
        for p in ({'query':'q','device':'mobile'}, {'query':'q','source':'google_news','region':'JP'}, {'query':''}):
            with self.assertRaises(ProductError):parameters(p)
        self.assertEqual(parameters({'query':' q '})['query'],'q')
        self.assertIn('/v1/search',openapi()['paths'])

    def test_changes_cache_dedup_and_unknown_ranks(self):
        def snap(i,rs):return dict(id=str(i),completed_at=f'2026-10-{i:02d}',provider='test',response={'organic_results':rs})
        latest=snap(2,[dict(link='https://a.com/?utm_source=x',position=2),dict(link='https://unknown.com')])
        old=snap(1,[dict(link='https://a.com/',position=5),dict(link='https://b.com/',position=1)])
        d=compare_snapshots([latest,latest,old],['a.com','b.com','unknown.com'])
        self.assertEqual(d['samples'],2)
        self.assertEqual(next(x for x in d['changes'] if x['kind']=='moved')['delta'],3)
        self.assertEqual(d['domains'][1]['eligible_samples'],1) # unknown ranks cannot prove absence
        self.assertEqual(d['domains'][2]['latest_rank'],None)
        self.assertEqual(d['result_overlap'],0.3333)


@unittest.skipUnless(os.getenv('TEST_DATABASE_URL'),'requires isolated PostgreSQL')
class ProductIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.root=os.environ['TEST_DATABASE_URL'];self.schema='product_'+uuid4().hex
        with psycopg.connect(self.root) as db:db.execute(sql.SQL('CREATE SCHEMA {}').format(sql.Identifier(self.schema)))
        self.dsn=make_conninfo(self.root,options=f'-c search_path={self.schema}')
        self.base=CampaignStore(self.dsn)
        self.config=Config(database_url=self.dsn,default_proxy_profile='direct')
        self.console=ConsoleStore(self.dsn);self.console.initialize();self.console.initialize_console(self.config)
        self.store=ProductStore(self.dsn);self.store.initialize();self.store.initialize()
        self.env=patch.dict(os.environ,{'SEARCHFLOW_PRODUCT_ENABLED':'true','SEARCHFLOW_ADMIN_KEY':'test-admin'});self.env.start()
        self.account=self.store.create_account(dict(name='one',monthly_limit=2,concurrency=2))
        self.owner=self.store.authenticate(self.account['api_key'],rate_limit=False)
        self.other=self.store.create_account(dict(name='two',monthly_limit=5))

    def tearDown(self):
        self.env.stop();self.base.pool.close()
        with psycopg.connect(self.root) as db:db.execute(sql.SQL('DROP SCHEMA {} CASCADE').format(sql.Identifier(self.schema)))

    def submit(self,key='one',p=None):return self.store.submit(self.owner,p or {'query':'private query'},key,self.config)[0]

    def test_shared_website_key_accepts_100_and_keeps_status_responsive(self):
        from realtime.quick_request_http import handle as quick_handle
        key = self.store.create_account(dict(name='shared website', monthly_limit=200, concurrency=100))

        def request(index, job=None):
            raw = json.dumps({'query': f'load test {index}'}).encode()
            replies = []
            path = '/api/quick-request'
            headers = {'X-SearchFlow-Quick': '1', 'Host': 'test.local', 'Content-Type': 'application/json',
                       'Content-Length': str(len(raw)), 'Idempotency-Key': f'load-{index}'}
            if job:
                path += '/' + job['id']
                headers['X-Quick-Token'] = job['token']
            handler = SimpleNamespace(
                path=path, headers=headers, config=self.config, rfile=io.BytesIO(raw),
                client_address=('127.0.0.1', 0),
                send_json=lambda data, status=200: replies.append((status, data)))
            quick_handle(handler, 'GET' if job else 'POST')
            return replies[0]

        with patch('realtime.quick_request_http.secret', return_value=key['api_key']), ThreadPoolExecutor(max_workers=32) as pool:
            accepted = list(pool.map(request, range(100)))
            self.assertEqual({status for status, _ in accepted}, {202})
            jobs = [data for _, data in accepted]
            self.assertEqual(len({job['id'] for job in jobs}), 100)
            self.assertEqual(request(100)[1]['code'], 'concurrency_limit')
            self.assertTrue(request(0)[1]['reused'])
            checks = list(pool.map(lambda job: request(0, job), jobs * 3))
            self.assertEqual({(status, result['status']) for status, result in checks}, {(200, 'queued')})
            self.assertEqual(self.store.usage(key['account_id'])['reserved'], 100)
            self.assertTrue(self.store.finish(jobs[0]['id'], 'cancelled'))
            self.assertEqual(request(100)[0], 202)

    def test_site_search_deadline_starts_on_dispatch_after_wait(self):
        from realtime.middle_live_runtime import LiveRunner
        job_id, _ = self.store.submit(self.owner, {'query':'queued', 'max_items':10},
                                      'queued-then-run', self.config, site_queue=True)
        with self.store.base.connect() as db:
            job = db.execute("""UPDATE sf_jobs SET created_at=now()-interval '1 hour',
                deadline_at=now()-interval '45 minutes' WHERE id=%s RETURNING *""", (job_id,)).fetchone()
        runner = object.__new__(LiveRunner)
        runner.source = 'google_web'
        runner.store, runner.middle, runner.collector = self.store, Mock(), Mock()
        runner.middle.create.return_value = {'middle_query_id': 'queued-live'}
        runner.advance(job, admission_only=True)
        with self.store.base.connect() as db:
            dispatched = db.execute('SELECT * FROM sf_jobs WHERE id=%s', (job_id,)).fetchone()
        self.assertEqual(dispatched['status'], 'running')
        self.assertGreater(dispatched['deadline_at'], dispatched['enqueued_at'])
        self.assertEqual((dispatched['deadline_at'] - dispatched['enqueued_at']).total_seconds(), 1020)

    def test_website_progress_distinguishes_waiting_from_running(self):
        first, _ = self.store.submit(self.owner, {'query': 'first'}, 'progress-first',
                                     self.config, site_queue=True)
        second, _ = self.store.submit(self.owner, {'query': 'second'}, 'progress-second',
                                      self.config, site_queue=True)
        queued = self.store.quick_status(self.owner['id'], second, detail=True)
        self.assertEqual(queued['progress']['queue_ahead'], 1)
        self.assertIsNone(queued['progress']['running_seconds'])
        self.assertNotIn('recent_timing', queued['progress'])
        self.assertNotIn('progress_campaign', queued)
        self.assertNotIn('progress', self.store.quick_status(self.owner['id'], second))
        with self.store.base.connect() as db:
            db.execute("UPDATE sf_jobs SET status='running',enqueued_at=now() WHERE id=%s", (first,))
        self.assertEqual(self.store.quick_status(self.owner['id'], second, detail=True)['progress']['queue_ahead'], 0)
        self.assertIsNotNone(self.store.quick_status(self.owner['id'], first, detail=True)['progress']['running_seconds'])

    def test_internal_submission_rejects_old_providers_before_reserving(self):
        for provider in ('openserp', 'serper'):
            with self.assertRaises(ProductError) as error:
                self.store.submit(self.owner, {'query': 'retired', 'provider': provider}, 'old-'+provider, self.config)
            self.assertEqual(error.exception.status, 410)
        self.assertEqual(self.store.jobs(self.owner['id']), [])
        self.assertEqual(self.store.usage(self.owner['id'])['reserved'], 0)

    def test_retired_images_single_and_mixed_batch_never_reserve_quota_or_budget(self):
        image = dict(query='retired images', source='google_images')
        with patch.dict(os.environ, SEARCHFLOW_MIDDLE_IMAGES_ENABLED='true'):
            for request in (lambda: self.store.submit(self.owner, image, 'retired', self.config),
                            lambda: self.store.submit_batch(self.owner, {'searches': [
                                {'query': 'valid web'}, image]}, 'retired-batch', self.config)):
                with self.assertRaises(ProductError) as failure:
                    request()
                self.assertEqual((failure.exception.code, failure.exception.status), ('google_images_retired', 410))
        self.assertEqual(self.store.jobs(self.owner['id']), [])
        usage = self.store.usage(self.owner['id'])
        self.assertEqual((usage['used'], usage['reserved']), (0, 0))
        with self.store.base.connect() as db:
            self.assertEqual(db.execute('SELECT count(*) n FROM sf_platform_months').fetchone()['n'], 0)

    def test_legacy_image_job_can_pause_but_cannot_resume(self):
        job_id, campaign_id = legacy_private_job(self.store, self.owner,
            dict(query='old images', source='google_images'), 'legacy-pause', self.config)
        self.assertEqual(self.store.job_action(self.owner['id'], job_id, 'pause')['execution_state'], 'paused')
        with self.assertRaises(ProductError) as failure:
            self.store.job_action(self.owner['id'], job_id, 'resume')
        self.assertEqual((failure.exception.code, failure.exception.status), ('google_images_retired', 410))
        self.assertEqual(self.base.campaign(campaign_id)['status'], 'paused')

    def test_retired_image_pinned_history_remains_readable_and_exportable(self):
        from tests.test_middle_images import row
        from realtime.middle_live_runtime import selected_observation
        from realtime.customer_data import CustomerDataStore, project
        from realtime.customer_export import export_record
        from psycopg.types.json import Jsonb
        job_id = self.submit('historic-middle-image')
        _, raw = selected_observation(row(), 'google_images', 20)
        record = project(raw)
        record.update(readback_verified=True, middle_versions=[dict(document_id='doc_old', version_id='ver_old')])
        with self.store.base.connect() as db:
            db.execute("UPDATE sf_jobs SET parameters=parameters||%s WHERE id=%s", (Jsonb(dict(source='google_images')), job_id))
        self.store.finish(job_id, 'succeeded', dict(readback_verified=True, middle_record=record))
        saved = CustomerDataStore(self.store, self.owner['id']).job_data(job_id)
        self.assertEqual(saved, record)
        with self.assertRaises(ProductError):
            CustomerDataStore(self.store, self.other['account_id']).job_data(job_id)
        handler = Mock()
        export_record(handler, saved, 'jsonl')
        self.assertEqual(json.loads(handler.send_body.call_args.args[0]), record)
        export_record(handler, saved, 'csv')
        import csv
        rows = list(csv.DictReader(io.StringIO(handler.send_body.call_args.args[0].decode('utf-8-sig'))))
        self.assertEqual([json.loads(value['record_json']) for value in rows if value['record_type'] == 'result'], record['occurrences'])

    def test_middle_job_preserves_quota_isolation_and_cancel_binding(self):
        from realtime.customer_data import CustomerDataStore
        jid=self.submit('middle-one',dict(query='battery',provider='middle'))
        with self.store.base.connect() as db:
            row=db.execute('SELECT campaign_id FROM sf_jobs WHERE id=%s',(jid,)).fetchone()
            self.assertIsNone(row['campaign_id'])
            db.execute('UPDATE sf_jobs SET response=%s WHERE id=%s',
                       (psycopg.types.json.Jsonb(dict(middle_query_id='lq_bound',stage='collecting')),jid))
        self.assertEqual(self.store.usage(self.owner['id'])['reserved'],1)
        with self.assertRaises(ProductError):
            self.store.job(self.other['account_id'],jid)
        with self.assertRaises(ProductError):
            CustomerDataStore(self.store,self.owner['id']).job_data(jid)
        cancelled=self.store.cancel(self.owner['id'],jid)
        self.assertEqual(cancelled['response']['middle_query_id'],'lq_bound')
        self.assertEqual(self.store.usage(self.owner['id'])['reserved'],0)
        self.assertEqual(self.store.usage(self.owner['id'])['used'],0)

    def test_customer_cancel_keeps_middle_binding_written_after_owner_read(self):
        job_id = self.submit('cancel-race', dict(query='battery', provider='middle'))
        read_job = self.store.job

        def bind_after_read(account_id, requested_job_id):
            current = read_job(account_id, requested_job_id)
            if current['status'] == 'queued':
                with self.store.base.connect() as db:
                    db.execute("UPDATE sf_jobs SET status='running',response=%s WHERE id=%s",
                               (psycopg.types.json.Jsonb({'middle_query_id': 'lq_bound'}), job_id))
            return current

        with patch.object(self.store, 'job', side_effect=bind_after_read):
            cancelled = self.store.cancel(self.owner['id'], job_id)
        self.assertEqual(cancelled['status'], 'cancelled')
        self.assertEqual(cancelled['response']['middle_query_id'], 'lq_bound')
        usage = self.store.usage(self.owner['id'])
        self.assertEqual((usage['reserved'], usage['used']), (0, 0))

    def test_cancel_quick_submission_resolves_without_creating_or_charging(self):
        key = 'quick-' + str(uuid4())
        with self.assertRaises(ProductError) as missing:
            self.store.cancel_quick_submission(self.owner, key)
        self.assertEqual(missing.exception.code, 'submission_unconfirmed')
        self.assertEqual(self.store.jobs(self.owner['id']), [])
        jid = self.submit(key, {'query': 'battery', 'provider': 'middle'})
        other_key = self.store.issue_key(self.owner['id'], 'other credential')
        other = self.store.authenticate(other_key['api_key'], rate_limit=False)
        with self.assertRaises(ProductError):
            self.store.cancel_quick_submission(other, key)
        self.assertEqual(self.store.job(self.owner['id'], jid)['status'], 'queued')
        for _ in range(2):
            cancelled = self.store.cancel_quick_submission(self.owner, key)
            self.assertEqual(cancelled['status'], 'cancelled')
        usage = self.store.usage(self.owner['id'])
        self.assertEqual((usage['reserved'], usage['used']), (0, 0))
        self.assertEqual(len(self.store.jobs(self.owner['id'])), 1)

    def test_atomic_quota_and_idempotency(self):
        with ThreadPoolExecutor(max_workers=2) as pool:ids=list(pool.map(lambda _:self.submit(),range(2)))
        self.assertEqual(ids[0],ids[1]);self.assertEqual(self.store.usage(self.owner['id'])['reserved'],1)
        with self.assertRaises(ProductError) as err:self.submit(p={'query':'different'})
        self.assertEqual(err.exception.code,'idempotency_conflict')
        second=self.submit('second')
        with self.assertRaises(ProductError):self.submit('third')
        self.store.finish(ids[0],'succeeded',{'data':{},'fetched_at':'2026-10-27','provider':'test'})
        self.assertFalse(self.store.finish(ids[0],'succeeded',{}))
        self.store.finish(second,'failed',error='upstream_unavailable')
        u=self.store.usage(self.owner['id']);self.assertEqual((u['used'],u['reserved'],u['remaining']),(1,0,1))
        self.submit('after-refund')

    def test_page_one_failure_refunds_once_and_preserves_failed_state(self):
        from realtime.middle_live_runtime import LiveRunner

        job_id = self.submit('blocked-first-page', dict(query='battery', provider='middle'))
        job = self.store.job(self.owner['id'], job_id)
        runner = object.__new__(LiveRunner)
        runner.store = self.store
        runner.collector, runner.middle, runner.stop_campaign = Mock(), Mock(), Mock()
        state = dict(middle_query_id='lq_blocked', platform_task_ids=['task_blocked'], messages=[])

        runner.fail_collection(job, state, 'serp_page1_blocked')
        runner.fail_collection(job, state, 'serp_page1_blocked')

        failed = self.store.job(self.owner['id'], job_id)
        self.assertEqual((failed['status'], failed['charged'], failed['error_code']),
                         ('failed', 0, 'serp_page1_blocked'))
        usage = self.store.usage(self.owner['id'])
        self.assertEqual((usage['used'], usage['reserved'], usage['remaining']), (0, 0, 2))

    def test_ownership_revocation_and_public_task_isolation(self):
        jid=self.submit()
        for operation in (lambda:self.store.job(self.other['account_id'],jid),lambda:self.store.cancel(self.other['account_id'],jid)):
            with self.assertRaises(ProductError) as err:operation()
            self.assertEqual(err.exception.status,404)
        self.assertEqual(self.console.tasks(kind='all')['tasks'],[])
        key=self.store.issue_key(self.owner['id'],'app');self.store.revoke(self.owner['id'],key['id'])
        with self.assertRaises(ProductError):self.store.authenticate(key['api_key'])
        self.assertEqual(self.store.job(self.owner['id'],jid)['status'],'queued')

    def test_monitor_paused_default_and_stop_pending(self):
        m=self.store.create_monitor(self.owner['id'],dict(query='test',domain='example.com',competitors=['other.com']))
        self.assertFalse(m['enabled'])
        self.assertEqual(self.store.monitors(self.owner['id'])[0]['parameters']['provider'], 'middle')
        # A saved pre-migration monitor must schedule through middle too.
        with self.base.connect() as db:
            db.execute("UPDATE sf_monitors SET parameters=jsonb_set(parameters,'{provider}','\"openserp\"'::jsonb) WHERE id=%s", (m['id'],))
        service=ProductService(self.config,Mock());service.tick()
        self.assertEqual(self.store.jobs(self.owner['id']),[])
        self.store.monitor_action(self.owner['id'],m['id'],True);service.tick()
        self.assertEqual(len(self.store.jobs(self.owner['id'])),1)
        self.assertEqual(self.store.jobs(self.owner['id'])[0]['parameters']['provider'], 'middle')
        self.store.monitor_action(self.owner['id'],m['id'],False)
        self.assertEqual(self.store.jobs(self.owner['id'])[0]['status'],'cancelled')
        p=self.store.monitors(self.owner['id'])[0]['parameters']
        with self.assertRaises(ProductError):self.store.submit(self.owner,p,'stale-scheduler',self.config,m['id'])
        self.assertEqual(self.store.usage(self.owner['id'])['reserved'],0)

    def test_retired_local_job_cannot_succeed_from_saved_collector_result(self):
        jid, _ = legacy_private_job(self.store, self.owner, {'query': 'private query'}, 'legacy-'+str(uuid4()), self.config)
        with self.base.connect() as db:cid=db.execute('SELECT campaign_id FROM sf_jobs WHERE id=%s',(jid,)).fetchone()['campaign_id']
        self.console.record(str(cid),source='google_web',provider='openserp',query='private query',page=1,language='en',response={'organic_results':[{'title':'Private','link':'https://example.com/','position':2}]},elapsed_seconds=.1,classification='results',http_status=200)
        ProductService(self.config,Mock()).tick()
        result=self.store.job(self.owner['id'],jid)
        self.assertEqual(result['status'], 'failed')
        self.assertEqual(result['error_code'], 'provider_retired')
        self.assertEqual(result['charged'], 0)
        self.assertIsNone(result['response'])
        self.assertEqual(self.store.usage(self.owner['id'])['reserved'], 0)
        self.assertEqual(self.console.browse({},'requests')['rows'],[])
        self.assertEqual(self.store.history_analysis()['samples'],0)

    def test_finished_collector_failure_releases_quota_immediately(self):
        jid, _ = legacy_private_job(self.store, self.owner, {'query': 'private query'}, 'legacy-'+str(uuid4()), self.config)
        with self.base.connect() as db:
            cid=db.execute('SELECT campaign_id FROM sf_jobs WHERE id=%s',(jid,)).fetchone()['campaign_id']
            db.execute("UPDATE campaigns SET status='completed' WHERE id=%s",(cid,))
        ProductService(self.config,Mock()).tick()
        self.assertEqual(self.store.job(self.owner['id'],jid)['status'],'failed')
        self.assertEqual(self.store.usage(self.owner['id'])['reserved'],0)

    def test_platform_request_cap_counts_failures_but_not_idempotent_replay(self):
        jid=self.submit()
        self.store.finish(jid,'failed',error='test_failure')
        with self.base.connect() as db:
            db.execute('UPDATE sf_platform_months SET accepted=100000')
        self.assertEqual(self.submit(),jid)
        with self.assertRaises(ProductError) as err:self.submit('over-platform-cap')
        self.assertEqual(err.exception.code,'platform_request_budget')
        self.assertEqual(self.store.usage(self.owner['id'])['reserved'],0)

    def test_platform_budget_and_rate_limit(self):
        with self.assertRaises(ProductError):self.store.create_account(dict(name='over',monthly_limit=100000))
        # PostgreSQL now() stays fixed within this transaction, so a wall-clock
        # minute rollover cannot split the 61 requests into different windows.
        with self.store.base.connect() as db:
            db.execute("SELECT now()")

            @contextmanager
            def fixed_window():
                yield db

            with patch.object(self.store.base, "connect", fixed_window):
                for _ in range(60):
                    self.store.authenticate(self.account['api_key'])
                with self.assertRaises(ProductError) as err:
                    self.store.authenticate(self.account['api_key'])
                self.assertEqual(err.exception.status, 429)
            count = db.execute(
                "SELECT requests FROM sf_rate_windows WHERE account_id=%s",
                (self.owner['id'],)).fetchone()['requests']
            self.assertEqual(count, 61)
            db.execute(
                "UPDATE sf_rate_windows SET minute=minute-interval '2 minutes' "
                "WHERE account_id=%s", (self.owner['id'],))
        self.store.authenticate(self.account['api_key'])
        with self.store.base.connect() as db:
            windows = db.execute(
                "SELECT requests FROM sf_rate_windows WHERE account_id=%s ORDER BY minute DESC",
                (self.owner['id'],)).fetchall()
        self.assertEqual([row['requests'] for row in windows], [1, 61])

    def test_http_search_export_errors_and_transport(self):
        config=self.config
        class Handler(BaseHTTPRequestHandler):
            def send_body(self,b,ctype,status=200):
                self.send_response(status);self.send_header('Content-Type',ctype);self.send_header('Content-Length',str(len(b)));self.end_headers();self.wfile.write(b)
            def send_json(self,p,status=200):self.send_body(json.dumps(p,default=str).encode(),'application/json',status)
            def do_GET(self):handle(self,'GET')
            def do_POST(self):handle(self,'POST')
            def log_message(self,*args):pass
        Handler.config=config
        server=ThreadingHTTPServer(('127.0.0.1',0),Handler);thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
        def req(path,p=None,key=None,headers=None):
            h={'Authorization':'Bearer '+(key or self.account['api_key']),'Content-Type':'application/json',**(headers or {})}
            r=Request(f'http://127.0.0.1:{server.server_port}'+path,data=json.dumps(p).encode() if p is not None else None,headers=h)
            try:
                with urlopen(r,timeout=10) as response:return response.status,response.read()
            except HTTPError as e:return e.code,e.read()
        try:
            status,raw=req('/v1/search',{'query':'q'},headers={'Idempotency-Key':'http-one'})
            self.assertEqual(status,202);jid=json.loads(raw)['id']
            self.assertEqual(json.loads(raw)['poll_url'], '/v1/jobs/'+jid+'/status')
            status,raw=req('/v1/jobs/'+jid+'/status')
            self.assertEqual(status,200)
            job=json.loads(raw)
            self.assertEqual(job['status'],'queued')
            self.assertFalse(job['result_ready'])
            self.assertNotIn('data_url', job)
            self.assertNotIn('export_url', job)
            self.assertIsNone(job['deadline_at'])
            self.assertIsNotNone(job['queue_expires_at'])
            self.assertEqual(req('/v1/jobs/'+jid+'/status',key=self.other['api_key'])[0],404)
            self.assertEqual(req('/v1/jobs/'+jid,key=self.other['api_key'])[0],404)
            self.assertEqual(req('/v1/jobs/'+jid+'/export')[0],409)
            self.assertEqual(req('/v1/usage',headers={'X-Forwarded-For':'1.2.3.4','X-Forwarded-Proto':'http'})[0],403)
            self.assertEqual(req('/v1/usage',headers={'X-Forwarded-For':'1.2.3.4','X-Forwarded-Proto':'https'})[0],200)
            self.assertEqual(req('/api/product/admin/accounts',{},key=self.account['api_key'])[0],401)
            self.assertEqual(req('/v1/search',{'query':'q'})[0],400)
            self.assertEqual(req('/api/collector-settings',{'continuous_enabled':True})[0],401)
            self.assertEqual(req('/api/stats')[0],410)
            self.store.finish(jid, 'succeeded', {
                'fetched_at': '2026-10-27', 'provider': 'middle', 'readback_verified': True,
                'middle_record': {'request_id': jid, 'occurrences': [
                    {'title': '=1+1', 'ordinal': 1, 'url': {'original_url': 'https://example.com'}},
                ]},
            })
            job = json.loads(req('/v1/jobs/'+jid+'/status')[1])
            self.assertTrue(job['result_ready'])
            self.assertEqual(job['data_url'], f'/v1/jobs/{jid}/data?field_contract=prd-v1')
            self.assertEqual(job['export_url'], f'/v1/jobs/{jid}/export?profile=full&format=jsonl')
            self.assertEqual(req(job['data_url'])[0], 200)
            self.assertEqual(req(job['export_url'])[0], 200)
            status,raw=req('/v1/jobs/'+jid+'/export?format=csv');self.assertEqual(status,200);self.assertIn(b"'=1+1",raw)
            status,raw=req('/api/serp/requests');self.assertEqual(status,200)
        finally:server.shutdown();server.server_close();thread.join()


class MiddleExportTests(unittest.TestCase):
    def test_compact_export_uses_pinned_occurrences_when_no_raw_envelope_exists(self):
        import io
        from realtime.product_http import export

        class Handler:
            headers = {"Accept-Encoding": "identity"}
            def send_body(self, body, content_type):
                self.body, self.content_type = body, content_type

        job = dict(parameters=dict(query="q", source="google_web"),
                   response=dict(middle_record=dict(completed_at="2026-11-23T00:00:00Z", occurrences=[
                       dict(title="A", ordinal=1, snippet="s", url=dict(original_url="https://e.org/a")),
                       dict(title="B", ordinal=2, snippet="t", url=dict(original_url="https://e.org/b")),
                   ])))
        handler = Handler()
        export(handler, job, "csv")
        text = handler.body.decode("utf-8-sig")
        self.assertEqual(len(text.strip().splitlines()), 3)
        self.assertIn("https://e.org/a", text)
        self.assertIn("https://e.org/b", text)
