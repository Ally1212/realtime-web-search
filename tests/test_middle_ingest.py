import json
import unittest
from datetime import datetime, timezone
from uuid import uuid4
from unittest.mock import Mock, patch
from realtime.config import Config
from realtime.middle_ingest import WhaleLinkClient, link_message, task_spec
class MessageTests(unittest.TestCase):
    def test_retry_after_seconds_http_date_and_invalid_headers(self):
        from realtime.middle_ingest import retry_delay
        now=datetime(2026,11,6,0,0,tzinfo=timezone.utc)
        with patch('realtime.middle_ingest.random.uniform',return_value=0):
            self.assertEqual(retry_delay(1,'120',now=now),120)
            self.assertEqual(retry_delay(1,'Fri, 06 Nov 2026 00:02:00 GMT',now=now),120)
            for value in ('invalid','nan','inf','-10'):
                self.assertEqual(retry_delay(1,value,now=now),2)
            self.assertEqual(retry_delay(1,minimum=5),5)

    def test_run_event_identity_is_separate_from_url_and_payload(self):
        row=dict(query='same query',source='google_web',page=1,completed_at=datetime.now(timezone.utc),
                 request_id=str(uuid4()),campaign_id=str(uuid4()),response={'search_parameters':{'gl':'us'}})
        item=dict(link='https://example.org/a',title='Same title',snippet='Same snippet',position=1)
        key,message=link_message(row,item,Config())
        self.assertEqual(link_message(dict(row),dict(item),Config()),(key,message))
        newer={**row,'request_id':str(uuid4())}
        next_key,next_message=link_message(newer,item,Config())
        self.assertNotEqual(next_key,key)
        self.assertEqual(next_message['content']['external_content_id'],message['content']['external_content_id'])
        changed_key,changed_message=link_message(row,{**item,'snippet':'changed'},Config())
        self.assertEqual(changed_key,key)
        self.assertNotEqual(changed_message['source']['payload_hash'],message['source']['payload_hash'])

    def test_search_result_preserves_fields_without_invented_body_or_publication(self):
        row=dict(query='research',source='google_web',page=1,completed_at=datetime.now(timezone.utc),
                 request_id=str(uuid4()),campaign_id=str(uuid4()),response={'search_parameters':{'q':'research'}})
        item=dict(link='https://example.org/a?srsltid=x',title='Real title',snippet='Actual snippet',position=2)
        key,msg=link_message(row,item,Config(),'ctask_1')
        self.assertEqual(msg['content']['canonical_url'],'https://example.org/a')
        self.assertEqual(msg['content']['content_type'],'search_result')
        self.assertEqual(msg['source']['collection_task_id'],'ctask_1')
        self.assertNotIn('body_text',msg['content']);self.assertNotIn('published_at',msg['content'])
        self.assertEqual(msg['discovery']['metadata']['result']['snippet'],'Actual snippet')
        self.assertEqual(msg['provided_capabilities'],['identity','title'])
        self.assertEqual(link_message(row,item,Config(),'ctask_1')[0],key)
        row.update(request_id=str(uuid4()),campaign_id=str(uuid4()),completed_at=datetime.now(timezone.utc))
        self.assertNotEqual(link_message(row,item,Config(),'ctask_1')[0],key)
        self.assertNotEqual(link_message(row,item,Config(),'ctask_2')[0],key)
        item['date']='2026-10-01T00:00:00Z'
        self.assertEqual(link_message(row,item,Config())[1]['content']['published_at'],'2026-10-01T00:00:00+00:00')

    def test_live_web_snapshot_text_requires_observed_title_domain_and_snippet(self):
        from realtime.middle_live_runtime import bind_live_observation

        row = dict(query='research', source='google_web', page=1, completed_at=datetime.now(timezone.utc),
                   request_id=str(uuid4()), campaign_id=str(uuid4()), response={})
        item = dict(link='https://example.org/a', title='Real title', snippet='Actual snippet')
        old_key, _ = link_message(row, item, Config())
        key, message = link_message(row, item, Config(), search_snapshot=True)
        self.assertNotEqual(key, old_key)
        self.assertEqual(message['content']['body_text'], 'Real title\nexample.org\nActual snippet')
        self.assertIn('body', message['provided_capabilities'])
        self.assertEqual(message['discovery']['metadata']['text_role'], 'serp_title_domain_snippet')
        bound = bind_live_observation(message, query_id='query', task_id='task',
                                      record=dict(occurrences=[item], completed_at='observed'))
        self.assertEqual(bound['content']['platform_payload']['search_snapshot_text'],
                         bound['content']['body_text'])

        _, incomplete = link_message(row, dict(item, snippet=' '), Config(), search_snapshot=True)
        self.assertNotIn('body_text', incomplete['content'])
        self.assertNotIn('body', incomplete['provided_capabilities'])

    def test_explicit_https_endpoint_and_redirect_refusal(self):
        from realtime.middle_ingest import collector_endpoint
        config=Config(whale_collector_api_key='test-secret')
        with patch('realtime.middle_ingest.Path.exists',return_value=True), patch('realtime.middle_ingest.Path.read_text',return_value='{"base_url":"https://www.marsyoo.com"}'):
            self.assertEqual(collector_endpoint(config),'https://www.marsyoo.com')
            session=Mock()
            session.post.return_value=Mock(status_code=302,headers={})
            client=WhaleLinkClient(config,session=session)
            with self.assertRaisesRegex(RuntimeError,'Whale HTTP 302'):client.post('/v1/documents/validate',[])
            self.assertFalse(session.post.call_args.kwargs['allow_redirects'])
            self.assertEqual(session.post.call_args.args[0],'https://www.marsyoo.com/v1/documents/validate')
        for value in ('http://example.com','https://user:secret@example.com','https://example.com/?key=x'):
            with self.subTest(value=value), patch('realtime.middle_ingest.Path.exists',return_value=True), patch('realtime.middle_ingest.Path.read_text',return_value=json.dumps({'base_url':value})), self.assertRaises(ValueError):collector_endpoint(config)

    def test_legacy_tasks_rejected_even_if_old_config_names_them(self):
        c = Config(whale_supported_task_types=('keyword_search', 'backfill', 'content_detail', 'live_query'))
        for kind in ('keyword_search', 'backfill', 'content_detail'):
            with self.subTest(kind=kind), self.assertRaises(ValueError):
                task_spec(dict(dataset_id=c.whale_dataset_id, source_platform=c.whale_source_platform,
                               task_type=kind, payload={'keyword': 'one'}), c)

    def test_existing_collector_can_explicitly_advertise_keyword_monitoring(self):
        config = Config(whale_collector_api_key='fixture',
                        whale_supported_task_types=('live_query', 'keyword_search'))
        session = Mock()
        session.post.return_value = Mock(status_code=200, json=lambda: {'agent_id': 'existing-agent'})
        collector = WhaleLinkClient(config, session=session)
        collector.register()
        registration = session.post.call_args.kwargs['json']
        self.assertEqual(registration['supported_task_types'], ['live_query', 'keyword_search'])
        self.assertEqual(collector.agent_id, 'existing-agent')

    def test_one_registration_unions_capabilities_for_the_configured_sources(self):
        config = Config(whale_collector_api_key='fixture', whale_agent_id='existing-agent',
                        whale_source_platform='google_search', whale_dataset_id='social_media_raw',
                        whale_supported_task_types=('live_query', 'keyword_search'))
        session = Mock()
        scope = dict(agent_id='existing-agent', purpose='production', allowed_dataset_ids=['social_media_raw'],
                     allowed_platforms=['google_search', 'google_news', 'google_trends'],
                     allowed_task_types=['live_query', 'keyword_search'])
        session.get.return_value = Mock(status_code=200, json=lambda: scope)
        session.post.return_value = Mock(status_code=200, json=lambda: {'agent_id': 'existing-agent'})
        collector = WhaleLinkClient(config, session=session, source='google_web', search_snapshots=True,
                                    additional_sources=('google_news', 'google_trends'))
        collector.register()
        session.post.assert_called_once()
        registration = session.post.call_args.kwargs['json']
        self.assertEqual(registration['supported_platforms'], ['google_search', 'google_news', 'google_trends'])
        self.assertEqual(registration['supported_task_types'], ['live_query', 'keyword_search'])
        self.assertIn('body', registration['declared_capabilities'])
        self.assertIn('condition:other', registration['declared_capabilities'])
        self.assertEqual(collector.agent_id, 'existing-agent')
        session.post.reset_mock()
        scope['allowed_platforms'].remove('google_news')
        with self.assertRaisesRegex(ValueError, 'lack the explicit multi-source scope'):
            collector.register()
        session.post.assert_not_called()

    def test_maps_scope_requires_the_routed_dataset_before_registration(self):
        session = Mock()
        for dataset, maps_dataset, live in (
                ('social_media_raw', 'google_maps_raw', True), ('validation_raw', 'validation_raw', False)):
            with self.subTest(dataset=dataset):
                session.reset_mock()
                task_types = ('live_query', 'keyword_search') if live else ('keyword_search',)
                config = Config(whale_collector_api_key='fixture', whale_agent_id='existing-agent',
                                whale_source_platform='google_search', whale_dataset_id=dataset,
                                whale_supported_task_types=task_types)
                scope = dict(agent_id='existing-agent', purpose='production' if live else 'validation',
                             allowed_dataset_ids=sorted({dataset, maps_dataset}), allowed_platforms=['google_search', 'google_maps'],
                             allowed_task_types=list(task_types))
                session.get.return_value = Mock(status_code=200, json=lambda: scope)
                session.post.return_value = Mock(status_code=200, json=lambda: {'agent_id': 'existing-agent'})
                collector = WhaleLinkClient(config, session=session, source='google_web', additional_sources=('google_maps',))
                collector.register()
                registration = session.post.call_args.kwargs['json']
                self.assertEqual(registration['supported_platforms'], ['google_search', 'google_maps'])
                self.assertIn('condition:location', registration['declared_capabilities'])
                self.assertEqual(collector.agent_id, 'existing-agent')
                session.post.reset_mock()
                scope['allowed_dataset_ids'].remove(maps_dataset)
                with self.assertRaisesRegex(ValueError, 'lack the explicit multi-source scope'):
                    collector.register()
                session.post.assert_not_called()

    def test_live_task_scope_is_verified_even_without_query_dataset_echo(self):
        config = Config(whale_supported_task_types=('live_query',))
        task = dict(task_type='live_query', dataset_id=config.whale_dataset_id,
                    source_platform=config.whale_source_platform)
        for mismatch in (dict(dataset_id='other'), dict(source_platform='reddit')):
            with self.subTest(mismatch=mismatch), self.assertRaisesRegex(ValueError, '任务数据集或来源'):
                task_spec({**task, **mismatch}, config)


class IngestBatchTests(unittest.TestCase):
    def test_large_batch_is_split_by_count_and_bytes(self):
        from realtime.middle_ingest import ingest_batches
        items=[{'n':i} for i in range(120)]
        chunks=list(ingest_batches(items, 50))
        self.assertEqual([len(c) for c in chunks], [50, 50, 20])
        self.assertEqual([i for c in chunks for i in c], items)
        big=[{'n':i,'blob':'x'*400_000} for i in range(5)]
        chunks=list(ingest_batches(big, 50, max_bytes=1_000_000))
        self.assertGreater(len(chunks), 1)
        self.assertEqual([i for c in chunks for i in c], big)
        self.assertEqual(list(ingest_batches([], 50)), [])
