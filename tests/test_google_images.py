import copy
import os
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo

from realtime.google_images import fetch_page, image_result, image_rate_evidence
from realtime.free_google import GoogleTransport, GoogleBlocked
from realtime.google_data import normalize_request
from realtime.serp_console import ConsoleStore
from realtime.campaign_store import CampaignStore, _INITIALIZED_DSNS, _POOLS
from realtime.config import Config
from realtime.google_legacy import read_public_requests as browse, read_public_request as detail
from realtime.google_data_export import export_public_data, verify_bundle as verify_export
from realtime.product import parameters, ProductError
from realtime.serp_presentation import user_result_rows


def item():
    return dict(id='i_a',engine='google',type='image',rank=2,title='Actual image',
                image=dict(url='https://cdn.example.com/a.jpg?w=100&utm_source=content',
                    thumbnail='https://cdn.example.com/t.jpg',width=1200,height=800),
                source=dict(page_url='https://example.com/article',domain='example.com'))


class ImagesTests(unittest.TestCase):
    def test_image_throttling_preserves_safe_upstream_origin_and_retry_after(self):
        at = datetime.fromtimestamp(1000, timezone.utc)
        self.assertEqual(image_rate_evidence({'Retry-After': '300'}, {'meta': {'upstream_status': 429}},
                                             received_at=at), {'origin': 'google', 'retry_at': 1300})
        self.assertEqual(image_rate_evidence({'Retry-After': 'Thu, 01 Jan 1970 00:21:40 GMT'}, {},
                                             received_at=at), {'origin': 'openserp_or_unknown', 'retry_at': 1300})
        self.assertIsNone(image_rate_evidence({'Retry-After': 'not a date'}, {}, received_at=at)['retry_at'])

    def transport(self):
        return GoogleTransport(10,'en','',openserp_url='http://example.test:7000')

    def test_saved_nested_contract_and_duplicate_occurrences(self):
        a=item();b=copy.deepcopy(a);b['source']['page_url']='https://example.org/other'
        rows = [image_result(value, rank=index) for index, value in enumerate((a, b), 1)]
        self.assertEqual([value['observed_order'] for value in rows], [1, 2])
        self.assertNotEqual(rows[0]['source_url'], rows[1]['source_url'])
        self.assertEqual(rows[0]['width'],1200)
        self.assertIsNone(rows[0]['rank_absolute'])
        self.assertEqual([value['source_fields'] for value in rows], [a, b])

    def test_saved_invalid_urls_and_missing_fields_stay_unknown(self):
        bad=item();bad['image']['url']='http://127.0.0.1/private'
        self.assertIsNone(image_result(bad)['image_url'])
        raw=item();raw['image'].pop('width');raw['image'].pop('height')
        mapped=image_result(raw);self.assertIsNone(mapped['width']);self.assertIsNone(mapped['mime_type'])

    def test_image_identity_and_api_keep_source_page_separate(self):
        mapped=image_result(item())
        row=dict(request_id=str(uuid4()),source='google_images',query='cats',page=1,
                 classification='results',completed_at=datetime.now(timezone.utc),
                 response={'image_results':[mapped]})
        result=normalize_request(row)['occurrences'][0]
        self.assertIsNone(result['article_url'])
        self.assertEqual(result['source_page_url'],'https://example.com/article')
        self.assertEqual(result['url']['normalized_url'],item()['image']['url'])
        with self.assertRaises(ProductError):
            parameters({'query':'cats','source':'google_images'})
        csvrow=next(user_result_rows(dict(data=mapped,source='google_images')))
        self.assertEqual(csvrow['图片来源网页'],'https://example.com/article')
        self.assertIsNone(csvrow['自然排名'])

    def test_public_url_encoding_preserved_and_secret_queries_rejected(self):
        raw=item();raw['image']['url']='https://cdn.example.com/a.jpg?label=red%20panda&w=100'
        self.assertEqual(image_result(raw)['image_url'],raw['image']['url'])
        raw['image']['url']='https://cdn.example.com/a.jpg?access_token=private-secret'
        mapped=image_result(raw)
        self.assertIsNone(mapped['image_url'])
        self.assertNotIn('private-secret',str(mapped))

    def test_retired_image_adapter_never_opens_network_even_for_deep_or_later_pages(self):
        transport = self.transport()
        with patch('requests.sessions.Session.request') as network:
            for page, limit in ((1, 20), (1, 100), (2, 20)):
                with self.subTest(page=page, limit=limit), self.assertRaises(GoogleBlocked) as failure:
                    fetch_page(transport, 'cats', page, None, '', limit=limit)
                self.assertEqual(failure.exception.reason, 'google_images_retired')
        network.assert_not_called()


@unittest.skipUnless(os.getenv('TEST_DATABASE_URL'),'requires isolated PostgreSQL')
class ImagesDatabaseTests(unittest.TestCase):
    def setUp(self):
        self.root=os.environ['TEST_DATABASE_URL'];self.schema='images_'+uuid4().hex
        with psycopg.connect(self.root) as db:db.execute(sql.SQL('CREATE SCHEMA {}').format(sql.Identifier(self.schema)))
        self.dsn=make_conninfo(self.root,options=f'-c search_path={self.schema}')
        self.base=CampaignStore(self.dsn);self.console=ConsoleStore(self.dsn)
        self.console.initialize();self.console.initialize_console(Config(database_url=self.dsn))

    def tearDown(self):
        _INITIALIZED_DSNS.discard(self.dsn)
        for key in list(_POOLS):
            if key[0]==self.dsn:_POOLS.pop(key).close()
        with psycopg.connect(self.root) as db:db.execute(sql.SQL('DROP SCHEMA {} CASCADE').format(sql.Identifier(self.schema)))

    def legacy_campaign(self, status='active'):
        campaign_id = str(uuid4())
        with self.base.connect() as db:
            db.execute("INSERT INTO campaigns(id,query,aliases,daily_target,proxy_profile,sources,status) VALUES(%s,'cats','[]',10,'direct','[\"google_images\"]',%s)",
                       (campaign_id, status))
            db.execute("INSERT INTO serp_task_options(campaign_id,mode,options) VALUES(%s,'once','{\"retry_window_seconds\":3600}')",
                       (campaign_id,))
        return campaign_id

    def test_persistence_browse_exports_and_private_isolation(self):
        cid = self.legacy_campaign('paused')
        mapped=image_result(item())
        response={'image_results':[mapped,copy.deepcopy(mapped)],'organic_results':[]}
        rid=self.console.record(cid,source='google_images',provider='openserp',query='cats',page=1,
            language='en',region='US',classification='results',http_status=200,elapsed_seconds=1,response=response)
        saved=self.console.request(rid)
        self.assertEqual(saved['new_unique_links'],1)
        self.assertEqual([r['is_new_url'] for r in saved['image_results']],[True,False])
        self.assertEqual(saved['image_results'][0]['normalized_link'],item()['image']['url'])
        for exact in ('true','false'):
            data=self.console.browse({'source':'google_images','count_total':exact})
            self.assertEqual(len(data['rows']),2)
        legacy=browse(self.dsn,{'source':'google_images'})
        self.assertEqual(legacy['requests'][0]['items'][0]['kind'],'image')
        self.assertEqual(detail(self.dsn,rid)['request']['source'],'google_images')
        from realtime.analytics import initialize_projection, sync_projection
        with self.base.connect() as db:initialize_projection(db)
        self.assertEqual(sync_projection(self.base),0)  # Not a Web ranking observation.
        with tempfile.TemporaryDirectory() as tmp:
            export_public_data(self.dsn,Path(tmp)/'bundle',filters={'source':'google_images'})
            verify_export(Path(tmp)/'bundle')
        with self.base.connect() as db:
            db.execute("UPDATE serp_task_options SET options=options || '{\"customer_private\":true}'::jsonb WHERE campaign_id=%s",(cid,))
        self.assertEqual(self.console.browse({'source':'google_images'})['rows'],[])
        self.assertEqual(browse(self.dsn,{'source':'google_images'})['requests'],[])

    def test_worker_stops_legacy_image_campaign_without_fetch_or_cache_reuse(self):
        from realtime.serp_worker import run_serp_campaign
        config=Config(database_url=self.dsn,default_proxy_profile='direct',google_web_query_cache_seconds=300)
        cid = self.legacy_campaign()
        with patch('realtime.serp_worker.make_discovery') as make_discovery:
            self.assertEqual(run_serp_campaign(cid, config, self.base, self.console), ('google_images_retired',))
            self.assertEqual(run_serp_campaign(cid, config, self.base, self.console), ())
        make_discovery.assert_not_called()
        self.assertEqual(self.base.campaign(cid)['status'], 'stopped')
        with self.base.connect() as db:
            self.assertEqual(db.execute('SELECT count(*) n FROM serp_requests').fetchone()['n'], 0)

    def test_enabled_image_worker_persists_bounded_source_results(self):
        from datetime import timedelta
        from unittest.mock import Mock
        from realtime.search_budget import SearchBudget
        from realtime.serp_worker import run_serp_campaign
        config = Config(database_url=self.dsn, default_proxy_profile='direct', google_web_query_cache_seconds=300)
        campaign_id = self.legacy_campaign()
        budget = SearchBudget(self.base)
        budget.configure(daily_limit='50', daily_fixed_cost='0', approval_ref='fixture:isolated-only')
        budget.quote('google_images', 'openserp', maximum_cost='1', approval_ref='fixture:complete-invocation',
                     expires_at=datetime.now(timezone.utc) + timedelta(hours=1))
        with self.base.connect() as db:
            db.execute("UPDATE serp_task_options SET options=options || '{\"image_max_items\":3}'::jsonb WHERE campaign_id=%s",
                       (campaign_id,))

        def respond(endpoint, **request):
            self.assertTrue(endpoint.endswith('/google/image'))
            self.assertEqual(request['params']['limit'], 3)
            request_id = request['headers']['X-Request-ID']
            response = Mock(status_code=200, content=b'{}', headers={'X-Request-ID': request_id})
            response.json.return_value = dict(query=dict(text='cats', engines_requested=['google']),
                meta=dict(engines_failed=[], request_id=request_id, version='test'), pagination={}, results=[item()])
            return response

        with patch.dict(os.environ, {'SEARCHFLOW_IMAGES_ENABLED': 'true'}), \
             patch('realtime.google_images.requests.Session') as session:
            session.return_value.get.side_effect = respond
            self.assertEqual(run_serp_campaign(campaign_id, config, self.base, self.console), ())
        self.assertEqual(session.return_value.get.call_count, 1)
        with self.base.connect() as db:
            saved = db.execute('SELECT * FROM serp_requests WHERE campaign_id=%s', (campaign_id,)).fetchall()
        self.assertEqual(len(saved), 1)
        self.assertEqual(saved[0]['source'], 'google_images')
        self.assertEqual(saved[0]['classification'], 'results')
        self.assertEqual(saved[0]['response']['image_results'][0]['image_url'], item()['image']['url'])
        self.assertEqual(saved[0]['response']['image_results'][0]['source_url'], item()['source']['page_url'])
        self.assertFalse(saved[0]['response']['image_results'][0]['media_downloaded'])
        with self.base.connect() as db:
            calls = db.execute('SELECT channel,state FROM sf_search_budget_calls').fetchall()
        self.assertEqual(calls, [dict(channel='google_images', state='returned')])

    def test_new_image_campaigns_and_reactivation_are_rejected(self):
        config=Config(database_url=self.dsn,default_proxy_profile='direct')
        for selected in (['google_images'], ['google_web', 'google_images']):
            with self.assertRaisesRegex(ValueError, 'google_images_retired'):
                self.console.create_task(dict(query='cats', sources=selected), config)
        with self.assertRaises(ProductError) as failure:
            self.base.create_campaign('cats', [], 10, 'direct', ['google_images'])
        self.assertEqual((failure.exception.code, failure.exception.status), ('google_images_retired', 410))
        cid = self.legacy_campaign('paused')
        for operation in ('start', 'resume'):
            with self.assertRaisesRegex(ValueError, 'google_images_retired'):
                self.console.action(cid, operation)
        with self.assertRaises(ProductError):
            self.base.set_status(cid, 'active')
        self.assertEqual(self.base.campaign(cid)['status'], 'paused')
        with self.assertRaisesRegex(ValueError, 'google_images_retired'):
            self.console.save_settings({'continuous_sources': ['google_web', 'google_images']}, config)

    def test_delayed_legacy_image_lease_is_failed_without_waiting_for_old_retry(self):
        from datetime import timedelta
        from unittest.mock import Mock
        from realtime.middle_direct import DirectTasks
        from realtime.middle_collector import image_conditions
        collector = Mock(agent_id='image-test-agent')
        runner = DirectTasks(self.base, collector, source='google_web',
                             config=Config(database_url=self.dsn, default_proxy_profile='direct'))
        state = dict(task={'id': 'ctask_old', 'payload': {'conditions': image_conditions()}},
                     retry_at=(datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
                     messages=[{'previously_collected': True}])
        runner.save(state)
        self.assertTrue(runner.has_ready())
        self.assertTrue(runner.poll(allow_claim=False, report_load=False))
        collector.post.assert_called_once_with('/v1/collection/tasks/ctask_old/fail',
            dict(agent_id=collector.agent_id, message='google_images_retired', retry=False))
        collector.session.post.assert_not_called()
        self.assertFalse(runner.has_ready())
        with self.base.connect() as db:
            self.assertEqual(db.execute("SELECT status FROM sf_middle_direct_tasks WHERE task_id='ctask_old'").fetchone()['status'], 'failed')

    def test_enabled_image_cooldown_does_not_hide_ready_web_task(self):
        from datetime import timedelta
        from unittest.mock import Mock
        from realtime.middle_collector import image_conditions
        from realtime.middle_direct import DirectTasks
        runner = DirectTasks(self.base, Mock(agent_id='image-test-agent'), source='google_web',
                             config=Config(database_url=self.dsn, default_proxy_profile='direct'))
        delayed = dict(task={'id': 'ctask_image', 'payload': {'conditions': image_conditions()}},
                       retry_at=(datetime.now(timezone.utc) + timedelta(hours=1)).isoformat())
        ready = dict(task={'id': 'ctask_web', 'payload': {}})
        runner.save(delayed)
        runner.save(ready)
        with patch.dict(os.environ, {'SEARCHFLOW_IMAGES_ENABLED': 'true'}), self.base.connect() as db:
            self.assertEqual(runner.ready_task(db)['state']['task']['id'], 'ctask_web')
            db.execute("UPDATE sf_middle_direct_tasks SET status='succeeded' WHERE task_id='ctask_web'")
            self.assertIsNone(runner.ready_task(db))

    def test_legacy_whale_image_campaign_cannot_be_created_or_reactivated(self):
        from realtime.middle_collector import image_conditions
        arguments = dict(task_id='old-image-task', dataset_id='social_media_raw', source_platform='google_search',
                         task_type='live_query', query='cats', aliases=[], daily_target=10,
                         proxy_profile='direct', task_payload={})
        for payload in ({'conditions': image_conditions()}, {'sources': ['google_web', 'google_images']}):
            with self.assertRaises(ProductError):
                self.base.create_whale_campaign(**dict(arguments, task_payload=payload))
        with self.assertRaises(ProductError):
            self.base.create_whale_campaign(**dict(arguments, source_platform='google_images'))
        cid = self.legacy_campaign('paused')
        with self.base.connect() as db:
            db.execute("INSERT INTO whale_task_runs(task_id,campaign_id,dataset_id,source_platform,task_type,payload,status) VALUES(%s,%s,'social_media_raw','google_search','live_query','{}','running')",
                       (arguments['task_id'], cid))
        self.assertEqual(self.base.create_whale_campaign(**arguments), cid)
        with self.assertRaises(ProductError):
            self.base.create_whale_campaign(**arguments, reactivate_existing=True)
        self.assertEqual(self.base.campaign(cid)['status'], 'paused')
