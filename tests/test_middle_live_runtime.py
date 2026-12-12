import copy
from datetime import timedelta
from threading import Event
import time
import unittest
from unittest.mock import MagicMock, Mock, patch

from realtime.google_data import digest
from realtime.google_domain import DomainError
from realtime.google_whale_readback import WhaleReadbackClient
from realtime.middle_live_runtime import LiveRunner, verified_record, bind_live_observation
from realtime.product import now, parameters, ProductError


def test_keyword_trends_counts_documents_and_points_separately():
    from realtime.middle_live_runtime import collection_coverage

    rows = [dict(page=1, classification='results', response={'keyword_trends': {'point_count': 93}})]
    coverage = collection_coverage(rows, 100, 1, 1)
    assert coverage['entity_unit'] == 'trend_series'
    assert coverage['delivered_entities'] == 1
    assert coverage['point_count'] == 93
    assert coverage['stop_reason'] == 'trend_series_collected'


def sample():
    record=dict(request_id='request-1',source='google_web',query='battery',occurrences=[{'occurrence_id':'one'}],topics=[])
    payload=dict(schema_version='searchflow-live-links-1',middle_query_id='lq_1',collection_task_id='task_1',record=record)
    message=dict(dataset_id='social_media_raw',source=dict(source_platform='google_search',source_name='live',source_record_key='event'),content=dict(platform_payload=payload,external_content_id='url:one'))
    state=dict(middle_query_id='lq_1',platform_task_ids=['task_1'],messages=[message],receipts=[dict(status='accepted',document_id='doc_1',version_id='ver_1')])
    doc=dict(id='doc_1',dataset_id='social_media_raw',source_platform='google_search',current_version_id='newer',external_content_id='url:one')
    ver=dict(document_id='doc_1',version_id='ver_1',version=dict(document_id='doc_1',version_id='ver_1'),platform_payload=payload)
    reader=WhaleReadbackClient('https://middle.test','test')
    reader._read_pair=Mock(return_value=(doc,ver))
    return state,reader,doc,ver


class MiddleLiveTests(unittest.TestCase):
    def setUp(self):
        wakeup = patch('realtime.middle_live_runtime.wait_for_web_queue',
                       side_effect=lambda _, delay: time.sleep(delay))
        wakeup.start()
        self.addCleanup(wakeup.stop)

    def test_realtime_admission_cannot_reserve_middle_credits_before_local_snapshot(self):
        runner = object.__new__(LiveRunner)
        runner.source = 'google_web'
        runner.middle, runner.collector = Mock(), Mock()
        job = dict(status='running', response={'stage': 'collecting_realtime'}, serp_run=True)
        runner.advance(job)
        runner.middle.create.assert_not_called()
        runner.collector.register.assert_not_called()

    def test_precollection_shutdown_joins_before_releasing_leader(self):
        runner = object.__new__(LiveRunner)
        with patch('realtime.middle_live_runtime.threading.Thread') as thread:
            with runner.realtime_precollection():
                stop = thread.call_args.kwargs['args'][0]
                self.assertFalse(stop.is_set())
                thread.return_value.start.assert_called_once()
            self.assertTrue(stop.is_set())
            thread.return_value.join.assert_called_once_with()

    def test_multi_result_readback_batches_and_checks_exact_pinned_payloads(self):
        state, reader, doc, version = sample()
        second = copy.deepcopy(version)
        second.update(document_id='doc_2', version_id='ver_2',
                      version=dict(document_id='doc_2', version_id='ver_2'))
        second['platform_payload']['record']['occurrences'][0]['occurrence_id'] = 'two'
        doc2 = dict(doc, id='doc_2', external_content_id='url:two')
        second_msg = copy.deepcopy(state['messages'][0])
        second_msg['content'] = dict(external_content_id='url:two', platform_payload=second['platform_payload'])
        state['messages'].append(second_msg)
        state['receipts'].append(dict(status='accepted', document_id='doc_2', version_id='ver_2'))
        reader._request = Mock(side_effect=[
            {'documents': [{'document_id':'doc_2','document':doc2}, {'document_id':'doc_1','document':doc}]},
            {'versions': [second, version]},
        ])
        result = verified_record(reader, state, 'social_media_raw', batch=True)
        self.assertEqual([x['occurrence_id'] for x in result['occurrences']], ['one', 'two'])
        self.assertEqual([c.args[1] for c in reader._request.call_args_list],
                         ['/v1/documents/batch-get', '/v1/versions/batch-get'])
        reader._read_pair.assert_not_called()

    def test_web_readback_uses_one_pinned_batch_for_more_than_25_results(self):
        state, reader, doc, version = sample()
        template = state['messages'][0]
        pairs = [(doc, version)]
        for index in range(1, 26):
            document_id, version_id, external_id = f'doc-{index}', f'ver-{index}', f'url:{index}'
            item = copy.deepcopy(template)
            item['content']['external_content_id'] = external_id
            payload = item['content']['platform_payload']
            payload['record']['occurrences'][0]['occurrence_id'] = f'occ-{index}'
            state['messages'].append(item)
            state['receipts'].append(dict(status='accepted', document_id=document_id, version_id=version_id))
            pairs.append((dict(doc,id=document_id,external_content_id=external_id),
                          dict(version,document_id=document_id,version_id=version_id,
                               version=dict(document_id=document_id,version_id=version_id),
                               platform_payload=payload)))
        reader.read_pairs = Mock(return_value=pairs)
        result = verified_record(reader, state, 'social_media_raw', batch=True)
        self.assertEqual(len(result['occurrences']), 26)
        reader.read_pairs.assert_called_once()
        self.assertEqual(len(reader.read_pairs.call_args.args[0]), 26)

    def test_intake_advances_while_previous_readback_is_blocked(self):
        self.check_readback_dispatch(now() + timedelta(minutes=5))

    def test_expired_collection_does_not_strand_a_confirmed_readback(self):
        self.check_readback_dispatch(now() - timedelta(seconds=1))

    def check_readback_dispatch(self, deadline):
        runner = object.__new__(LiveRunner)
        runner.source = 'google_news'
        runner.config, runner.collector, runner.store, runner.middle = Mock(), Mock(), Mock(), Mock()
        connection = runner.store.base.connect = MagicMock()
        db = connection.return_value.__enter__.return_value
        db.execute.return_value.fetchone.return_value = {'acquired': True}
        old = dict(id='old', status='running', parameters=dict(source='google_news'),
                   deadline_at=deadline, response=dict(stage='readback_pending'))
        new = dict(id='new', status='queued', parameters=dict(source='google_news'),
                   deadline_at=now()+timedelta(minutes=5), response=None)
        db.execute.return_value.fetchall.side_effect = [[old], [old, new]]
        started, release = Event(), Event()
        def readback(*_):
            started.set()
            release.wait(2)
        runner.finish_readback = Mock(side_effect=readback)
        admitted_during_readback = []
        def admit(*_, **__):
            admitted_during_readback.append(started.wait(1) and not release.is_set())
        runner.advance = Mock(side_effect=admit)
        with patch('realtime.middle_direct.DirectTasks') as tasks, patch('realtime.middle_live_runtime.time.sleep') as sleep:
            tasks.return_value.poll.return_value = False
            calls = []
            def stop_after_two(_):
                if calls:
                    release.set()
                    raise StopIteration
                calls.append(True)
            sleep.side_effect = stop_after_two
            with self.assertRaises(StopIteration):
                runner.run()
        runner.advance.assert_called_once_with(new, admission_only=True, defer_readback=True)
        runner.finish_readback.assert_called_once_with(old, old['response'])
        self.assertEqual(admitted_during_readback, [True])

    def test_failed_final_readback_never_charges_or_cancels_completed_query(self):
        runner = object.__new__(LiveRunner)
        runner.config = Mock(whale_dataset_id='social_media_raw', whale_source_platform='google_search')
        runner.store, runner.middle, runner.stop_campaign = Mock(), Mock(), Mock()
        state, runner.reader, _, _ = sample()
        state['stage'] = 'readback_pending'
        runner.reader._read_pair.side_effect = DomainError('source_error', 'sensitive payload', 503)
        job = dict(id='job', response=state, status='running', deadline_at=now() + timedelta(minutes=1))
        with self.assertRaises(DomainError):
            runner.advance(job)
        runner.store.finish.assert_not_called()
        job['deadline_at'] = now() - timedelta(seconds=1)
        runner.advance(job)
        runner.store.finish.assert_called_once_with('job', 'failed', state, 'middle_readback_failed')
        runner.middle.cancel.assert_not_called()
        self.assertFalse(state['download_ready'])
        self.assertFalse(state['readback_verified'])
        self.assertNotIn('sensitive payload', str(state))

    def test_single_oversize_message_fails_before_writing_to_middle(self):
        runner = object.__new__(LiveRunner)
        runner.config, runner.collector = Mock(whale_ingest_batch_size=50), Mock()
        with self.assertRaises(ProductError) as failed:
            runner.upload({'messages':[{'content':'中文'*100_000}]})
        self.assertEqual(failed.exception.code,'middle_ingest_rejected')
        runner.collector.session.post.assert_not_called()

    def test_two_owned_jobs_execute_together_while_third_stays_queued(self):
        self.check_owned_jobs(settling=False)

    def test_receipt_grace_keeps_parallel_dispatch_after_collection_deadline(self):
        self.check_owned_jobs(settling=True)

    def check_owned_jobs(self, *, settling):
        runner = object.__new__(LiveRunner)
        runner.source = 'google_web'
        runner.config, runner.collector, runner.store, runner.middle = Mock(), Mock(), Mock(), Mock()
        db = MagicMock()
        runner.store.base.connect.return_value.__enter__ = Mock(return_value=db)
        runner.store.base.connect.return_value.__exit__ = Mock(return_value=False)
        db.execute.return_value.fetchone.return_value = {'acquired': True, 'load': 2}
        deadline = now() + timedelta(minutes=15)
        jobs = [dict(id=i,status='running',parameters=dict(source='google_web'),deadline_at=deadline,
                     response={'task': {'id': i}}) for i in ('a', 'b')]
        if settling:
            jobs[0].update(deadline_at=now() - timedelta(seconds=1), payload_deferred=True)
            jobs[0]['response'].update(ingest_started_at=time.time() - 10, persistence_deadline_at=time.time() + 60)
        jobs.append(dict(id='c',status='queued',parameters=dict(source='google_web'),deadline_at=deadline,response=None))
        db.execute.return_value.fetchall.return_value = jobs
        both = {job['id']: Event() for job in jobs[:2]}
        release = Event()
        def run(job):
            both[job['id']].set()
            release.wait(2)
        runner.advance_owned = Mock(side_effect=run)
        runner.advance = Mock()
        def verify(_):
            try:
                self.assertTrue(all(event.wait(1) for event in both.values()))
            finally:
                release.set()
            raise StopIteration
        with (patch.dict('os.environ', SEARCHFLOW_WEB_COLLECTION_SLOTS='2'),
              patch('realtime.middle_direct.DirectTasks') as direct,
              patch('realtime.middle_live_runtime.SearchMiddlePlatformClient'),
              patch('realtime.middle_live_runtime.time.sleep', side_effect=verify)):
            direct.return_value.poll.return_value = False
            direct.return_value.has_ready.return_value = False
            with self.assertRaises(StopIteration):
                runner.run()
        self.assertEqual(runner.collector.max_concurrency, 2)
        runner.collector.heartbeat.assert_called_once_with(2)
        runner.advance.assert_not_called()

    def test_worker_finishing_during_queue_read_is_not_dispatched_twice(self):
        runner = object.__new__(LiveRunner)
        runner.source = 'google_web'
        runner.config, runner.collector, runner.store, runner.middle = Mock(), Mock(), MagicMock(), Mock()
        db = runner.store.base.connect.return_value.__enter__.return_value
        db.execute.return_value.fetchone.return_value = {'acquired': True, 'load': 1}
        job = dict(id='a', status='running', parameters={'source':'google_web'},
                   deadline_at=now()+timedelta(minutes=5), response={'task':{'id':'a'}})
        future = Mock()
        future.done.return_value = False
        reads = []
        def fetch():
            reads.append(True)
            if len(reads) == 2:
                future.done.return_value = True
            return [job]  # The second read captured state before the worker wrote it.
        db.execute.return_value.fetchall.side_effect = fetch
        readback_pool, collection_pool = MagicMock(), MagicMock()
        readback_pool.__enter__.return_value = readback_pool
        collection_pool.__enter__.return_value = collection_pool
        collection_pool.submit.return_value = future
        with (patch.dict('os.environ', SEARCHFLOW_WEB_COLLECTION_SLOTS='2'),
              patch('realtime.middle_direct.DirectTasks') as direct,
              patch('realtime.middle_live_runtime.SearchMiddlePlatformClient'),
              patch.object(runner, 'realtime_precollection'),
              patch('realtime.middle_live_runtime.ThreadPoolExecutor', side_effect=[readback_pool, collection_pool]),
              patch('realtime.middle_live_runtime.time.sleep', side_effect=[None, StopIteration])):
            direct.return_value.poll.return_value = False
            direct.return_value.has_ready.return_value = False
            with self.assertRaises(StopIteration):
                runner.run()
        collection_pool.submit.assert_called_once_with(runner.advance_owned, job)
        runner.collector.heartbeat.assert_called_once_with(1)

    def test_claimed_direct_task_runs_while_a_website_collector_is_busy(self):
        runner = object.__new__(LiveRunner)
        runner.source = 'google_web'
        runner.config, runner.collector, runner.store, runner.middle = Mock(), Mock(), MagicMock(), Mock()
        db = runner.store.base.connect.return_value.__enter__.return_value
        db.execute.return_value.fetchone.return_value = {'acquired': True, 'load': 2}
        job = dict(id='web', status='running', parameters={'source':'google_web'},
                   deadline_at=now()+timedelta(minutes=5), response={'task':{'id':'web'}})
        db.execute.return_value.fetchall.return_value = [job]
        web_started, direct_started, release = Event(), Event(), Event()

        def collect_website(_):
            web_started.set()
            release.wait(3)

        def collect_direct(*, allow_claim, report_load):
            self.assertFalse(allow_claim)
            self.assertFalse(report_load)
            direct_started.set()

        def after_tick(_):
            if not web_started.is_set():
                self.assertTrue(web_started.wait(1))
            if direct.return_value.has_ready.call_count > 1:
                try:
                    self.assertTrue(direct_started.wait(1))
                finally:
                    release.set()
                raise StopIteration
            if after_tick.called:
                release.set()
                raise AssertionError('the runner did not schedule the direct task while the website task was active')
            after_tick.called = True

        after_tick.called = False
        runner.advance_owned = Mock(side_effect=collect_website)
        with (patch.dict('os.environ', SEARCHFLOW_WEB_COLLECTION_SLOTS='2'),
              patch('realtime.middle_direct.DirectTasks') as direct,
              patch('realtime.middle_live_runtime.SearchMiddlePlatformClient'),
              patch('realtime.middle_live_runtime.time.sleep', side_effect=after_tick)):
            direct.return_value.has_ready.side_effect = [False, True]
            direct.return_value.poll.side_effect = collect_direct
            with self.assertRaises(StopIteration):
                runner.run()
        runner.collector.heartbeat.assert_called_once_with(2)

    def test_large_queue_limits_intake_work_before_next_dispatch_tick(self):
        runner = object.__new__(LiveRunner)
        runner.source = 'google_web'
        runner.config, runner.collector, runner.store, runner.middle = Mock(), Mock(), MagicMock(), Mock()
        runner.advance = Mock()
        db = runner.store.base.connect.return_value.__enter__.return_value
        db.execute.return_value.fetchone.return_value = {'acquired': True, 'load': 0}
        deadline = now() + timedelta(minutes=15)
        jobs = [dict(id=i,status='queued',parameters=dict(source='google_web'),
                     deadline_at=deadline,response=None) for i in range(100)]
        db.execute.return_value.fetchall.return_value = jobs
        with (patch.dict('os.environ', SEARCHFLOW_WEB_COLLECTION_SLOTS='100'),
              patch('realtime.middle_direct.DirectTasks') as direct,
              patch('realtime.middle_live_runtime.SearchMiddlePlatformClient'),
              patch('realtime.middle_live_runtime.time.sleep',side_effect=StopIteration)):
            direct.return_value.poll.return_value = False
            direct.return_value.has_ready.return_value = False
            with self.assertRaises(StopIteration):
                runner.run()
        self.assertEqual([call.args[0]['id'] for call in runner.advance.call_args_list], list(range(4)))
        self.assertTrue(all(call.kwargs['prepare_only'] for call in runner.advance.call_args_list))
        runner.collector.heartbeat.assert_called_once_with(0)

    def test_download_uses_pinned_payload_even_when_current_version_changes(self):
        state,reader,_,_=sample()
        record=verified_record(reader,state,'social_media_raw')
        self.assertTrue(record['readback_verified'])
        self.assertEqual(record['provenance'],'middle_consumer_pinned_versions')
        self.assertEqual(record['middle_versions'][0]['version_id'],'ver_1')
        self.assertEqual(record['middle_versions'][0]['verified_hashes'],['platform_payload_hash'])
        self.assertFalse(record['middle_versions'][0]['current_document_version_matches'])
        self.assertNotIn('provenance',state['messages'][0]['content']['platform_payload']['record'])

    def test_queued_mismatch_tamper_or_missing_payload_never_unlocks_download(self):
        for mutate in (lambda s,r,d,v:s['receipts'][0].update(status='queued'),
                       lambda s,r,d,v:v['platform_payload'].update(collection_task_id='other'),
                       lambda s,r,d,v:d.update(dataset_id='other'),
                       lambda s,r,d,v:d.update(external_content_id='url:other'),
                       lambda s,r,d,v:v.update(version_id='other'),
                       lambda s,r,d,v:v.pop('platform_payload')):
            state,reader,doc,version=sample()
            # Deep copy to prevent a tampered Consumer payload also changing expected upload.
            version=copy.deepcopy(version);reader._read_pair.return_value=(doc,version)
            mutate(state,reader,doc,version)
            with self.assertRaises((ValueError,KeyError,DomainError)):
                verified_record(reader,state,'social_media_raw')

    def test_realtime_upload_is_scoped_and_does_not_touch_global_switches(self):
        runner=object.__new__(LiveRunner);runner.config=Mock(whale_collector_api_key='private')
        runner.collector=Mock(base_url='https://middle.test')
        runner.collector.session.post.return_value=Mock(status_code=202,json=lambda:[{'receipt_status': 'queued'}])
        state,*_=sample();runner.upload(state)
        call=runner.collector.session.post.call_args
        self.assertEqual(call.kwargs['headers']['X-Ingest-Class'],'realtime')
        self.assertEqual(call.kwargs['json'],state['messages'])
        self.assertFalse(call.kwargs['allow_redirects'])

    def test_middle_provider_cannot_silently_drop_other_sources(self):
        self.assertEqual(parameters(dict(query='battery',provider='middle'))['provider'],'middle')
        for source in ('google_news', 'google_trends'):
            self.assertEqual(parameters(dict(query='battery', provider='middle', source=source, **({'trends_mode': 'regional_hotlist'} if source == 'google_trends' else {})))['source'], source)
        with self.assertRaises(ProductError):
            parameters(dict(query='battery', provider='middle', source='google_images'))

    def test_cancellation_and_deadline_cancel_upstream_before_any_collection(self):
        for status,deadline in [('cancelled',now()+timedelta(minutes=1)),('running',now()-timedelta(seconds=1))]:
            runner=object.__new__(LiveRunner)
            runner.source = 'google_web'
            runner.store=Mock();runner.middle=Mock();runner.stop_campaign=Mock()
            runner.store.base.connect.return_value.__enter__=Mock(return_value=Mock())
            runner.store.base.connect.return_value.__exit__=Mock()
            job=dict(id='job',account_id='owner',status=status,deadline_at=deadline,response={'middle_query_id':'lq_1'})
            runner.advance(job)
            runner.middle.cancel.assert_called_once_with('lq_1')
            runner.stop_campaign.assert_called_once()

    def test_retry_never_sleeps_until_the_delivery_deadline(self):
        runner=object.__new__(LiveRunner)
        runner.store=Mock();runner.store.base.connect.return_value.__enter__=Mock(return_value=Mock())
        runner.store.base.connect.return_value.__exit__=Mock();runner.middle=Mock();runner.save=Mock()
        runner.heartbeat=Mock();runner.collector=Mock();runner.source='google_web';runner.config=Mock()
        runner.fail_collection=Mock()
        state={'middle_query_id':'lq_1','platform_task_ids':['task_1'],'task':{'id':'task_1', 'payload': {'deadline_at': '2099-12-07T00:00:00Z'}},'platform_status':'pending',
               'messages':[]}
        job=dict(id='job',account_id='owner',status='running',deadline_at=now()+timedelta(seconds=20),response=state)
        runner.middle.status=Mock(return_value={'platform_status':'pending'})
        runner.collect=Mock(side_effect=ProductError('google_query_inflight','busy',503))
        runner.advance(job)
        runner.fail_collection.assert_called_once_with(job,state,'google_query_inflight')

    def test_blocked_first_page_reports_terminal_failure_before_ingest(self):
        runner = object.__new__(LiveRunner)
        runner.store = MagicMock()
        runner.middle, runner.collector = Mock(), Mock()
        runner.heartbeat, runner.save, runner.stop_campaign = Mock(), Mock(), Mock()
        runner.source = 'google_web'
        runner.middle.status.return_value = {'platform_status': 'pending'}
        runner.collect = Mock(side_effect=ProductError('serp_page1_blocked', 'blocked', 503))
        state = dict(middle_query_id='lq_1', platform_task_ids=['task_1'],
                     task={'id': 'task_1', 'payload': {'deadline_at': '2099-12-07T00:00:00Z'}}, platform_status='pending', messages=[])
        job = dict(id='job', account_id='owner', status='running',
                   deadline_at=now() + timedelta(minutes=5), response=state)

        runner.advance(job)

        runner.collector.post.assert_called_once_with(
            '/v1/collection/tasks/task_1/fail',
            dict(agent_id=runner.collector.agent_id, message='serp_page1_blocked', retry=False))
        runner.store.finish.assert_called_once_with('job', 'failed', state, 'serp_page1_blocked')
        self.assertEqual(state['messages'], [])

    def test_retry_stays_before_deadline_when_time_remains(self):
        runner=object.__new__(LiveRunner)
        runner.store=Mock();runner.store.base.connect.return_value.__enter__=Mock(return_value=Mock())
        runner.store.base.connect.return_value.__exit__=Mock();runner.middle=Mock();runner.save=Mock()
        runner.heartbeat=Mock();runner.collector=Mock();runner.source='google_web';runner.config=Mock()
        state={'middle_query_id':'lq_1','platform_task_ids':['task_1'],'task':{'id':'task_1', 'payload': {'deadline_at': '2099-12-07T00:00:00Z'}},'platform_status':'pending','messages':[]}
        job=dict(id='job',account_id='owner',status='running',deadline_at=now()+timedelta(minutes=5),response=state)
        runner.middle.status=Mock(return_value={'platform_status':'pending'})
        runner.collect=Mock(side_effect=ProductError('google_query_inflight','busy',503))
        runner.advance(job)
        retry_at=state['collection_retry_at']
        self.assertLess(retry_at,job['deadline_at'].timestamp())
        self.assertGreater(retry_at,time.time())

    def test_create_retry_keeps_tenant_and_original_idempotency(self):
        runner=object.__new__(LiveRunner);runner.collector=Mock();runner.middle=Mock();runner.store=Mock();runner.save=Mock()
        runner.source = 'google_web'
        runner.middle.create.side_effect=ProductError('middle_transport_unknown','unknown',503)
        job=dict(id='job',account_id='owner',status='queued',deadline_at=now()+timedelta(minutes=1),response=None,
                 idempotency_key='same',parameters=dict(query='battery',source='google_web',region='US',language='en',provider='middle',depth=10))
        for _ in range(2):
            with self.assertRaises(ProductError):runner.advance(job)
        for call in runner.middle.create.call_args_list:
            self.assertEqual(call.args,('owner',dict(query='battery',source='google_web',region='US',language='en'),'same'))

    def test_web_claim_reuses_validated_create_identity_until_reconciliation(self):
        runner = object.__new__(LiveRunner)
        runner.source = 'google_web'
        runner.middle, runner.collector, runner.config, runner.save = Mock(), Mock(), Mock(), Mock()
        runner.collector.source = 'google_web'
        deadline = now() + timedelta(minutes=5)
        state = dict(middle_query_id='query', platform_task_ids=['task'],
                     platform_status='pending', deadline_at=deadline.isoformat())
        job = dict(status='running', deadline_at=deadline, response=state)
        runner.collector.post.return_value = {'tasks': []}
        runner.advance(job, prepare_only=True)
        runner.middle.status.assert_not_called()
        runner.collector.register.assert_not_called()
        self.assertTrue(state['middle_claim_waiting'])
        runner.advance(job, prepare_only=True)
        self.assertEqual(runner.collector.post.call_count, 1)
        state['middle_status_check_at'] = 0
        runner.middle.status.return_value = dict(platform_status='pending', deadline_at=deadline.isoformat())
        runner.collector.post.return_value = {'tasks':[{'id':'task','payload':{'live_query_id':'query', 'deadline_at': deadline.isoformat()}}]}
        runner.advance(job, prepare_only=True)
        runner.middle.status.assert_called_once_with('query')
        self.assertEqual(state['task']['id'], 'task')
        self.assertNotIn('middle_claim_waiting', state)


class LiveObservationIdentityTests(unittest.TestCase):
    def test_same_url_new_query_has_distinct_document_and_retry_is_stable(self):
        source = dict(content=dict(external_content_id='url:same', canonical_url='https://example.org'), source={})
        first = bind_live_observation(source, query_id='lq_first', task_id='task_first', record={'query': 'a', 'occurrences': [], 'completed_at': '2026-11-13T00:00:00Z'})
        retry = bind_live_observation(source, query_id='lq_first', task_id='task_first', record={'query': 'a', 'occurrences': [], 'completed_at': '2026-11-13T00:00:00Z'})
        other = bind_live_observation(source, query_id='lq_other', task_id='task_other', record={'query': 'b', 'occurrences': [], 'completed_at': '2026-11-13T00:00:00Z'})
        self.assertEqual(first, retry)
        self.assertNotEqual(first['content']['external_content_id'], other['content']['external_content_id'])
        self.assertEqual(first['content']['canonical_url'], source['content']['canonical_url'])
        self.assertEqual(source['content']['external_content_id'], 'url:same')


class FeedReadbackScopeTests(unittest.TestCase):
    def test_feed_document_cannot_be_verified_as_web(self):
        state, reader, document, version = sample()
        document['source_platform'] = 'google_news'
        version['platform_payload']['record']['source'] = 'google_news'
        with self.assertRaises(DomainError):
            verified_record(reader, state, 'social_media_raw')
        record = verified_record(reader, state, 'social_media_raw', 'google_news')
        self.assertTrue(record['readback_verified'])
        self.assertEqual(record['source'], 'google_news')


class LiveServiceAvailabilityTests(unittest.TestCase):
    def test_idle_registration_heartbeat_and_single_leader(self):
        from unittest.mock import MagicMock
        for acquired in (True, False):
            with self.subTest(acquired=acquired):
                runner = object.__new__(LiveRunner)
                runner.source = 'google_news'
                runner.store, runner.collector, runner.advance = MagicMock(), Mock(), Mock()
                runner.config = Mock()
                leader, db = MagicMock(), MagicMock()
                leader.__enter__.return_value = leader
                db.__enter__.return_value = db
                leader.execute.return_value.fetchone.return_value = {'acquired': acquired}
                db.execute.return_value.fetchall.return_value = []
                runner.store.base.connect.side_effect = [leader, db]
                with patch('realtime.middle_live_runtime.time.sleep', side_effect=KeyboardInterrupt), patch('realtime.middle_direct.DirectTasks'):
                    with self.assertRaises(KeyboardInterrupt if acquired else RuntimeError):
                        runner.run()
                if acquired:
                    runner.collector.register.assert_called_once()
                    runner.collector.heartbeat.assert_called_once_with(0)
                else:
                    runner.collector.register.assert_not_called()
                    runner.collector.heartbeat.assert_not_called()
                runner.advance.assert_not_called()

class TrendsSelectedLinksTests(unittest.TestCase):
    def test_repeated_article_across_topics_has_one_delivered_observation(self):
        from types import SimpleNamespace
        from unittest.mock import MagicMock
        runner = object.__new__(LiveRunner)
        runner.source = 'google_trends'
        runner.config = SimpleNamespace()
        runner.store, runner.links, runner.save = MagicMock(), MagicMock(), Mock()
        runner.collector = SimpleNamespace(agent_id='collector')
        owned = runner.store.base.connect.return_value.__enter__.return_value
        owned.execute.return_value.fetchone.return_value = dict(campaign_id='campaign',status='running')
        article = dict(title='Shared article',link='https://example.org/shared')
        row=dict(request_id='00000000-0000-0000-0000-000000000001',source='google_trends',
                 query='current trends',page=1,provider='google_trends_rss',classification='results',completed_at=now(),
                 response=dict(trending_searches=[dict(keyword='Topic one',articles=[article]),
                                                  dict(keyword='Topic two',articles=[dict(article),dict(title='Other',link='https://example.org/other')])]))
        runner.links.connect.return_value.__enter__.return_value.execute.return_value.fetchall.return_value=[row]
        state=dict(middle_query_id='lq_test',platform_task_ids=['task'],task=dict(payload=dict(max_items=10, deadline_at='2099-12-07T00:00:00Z')))
        def message(row,item,config,task,*,search_snapshot=False):
            return None,dict(content=dict(external_content_id=item['link']),source={},discovery={})
        with patch('realtime.middle_live_runtime.task_spec',return_value=dict(max_items=10,google_pages=1)),patch('realtime.middle_live_runtime.link_message',side_effect=message):
            runner.collect(dict(id='job',deadline_at=now()+timedelta(minutes=5)),state)
        self.assertEqual(len(state['messages']),2)
        record=state['messages'][0]['content']['platform_payload']['record']
        self.assertEqual(len(record['occurrences']),2)
        self.assertEqual(len(record['topics']),2)  # Keep actual topic metadata.
        self.assertEqual(len(row['response']['trending_searches'][1]['articles']),2)  # Raw response remains intact.


class ObservationPartTests(unittest.TestCase):
    def test_pinned_direct_web_page_records_merge_only_the_delivered_link(self):
        pages = []
        for page, names in ((1, ('one', 'two')), (2, ('three',))):
            pages.append(dict(source='google_web', delivery_scope='selected_link_observations',
                page=page, completed_at='2026-12-03T12:00:00Z', occurrences=[
                    dict(occurrence_id=name, request_id=f'request_{page}',
                         url=dict(original_url=f'https://example.org/{name}')) for name in names]))
        sources = ('one', 'two', 'three')
        records = (pages[0], pages[0], pages[1])
        messages, receipts = [], []
        reader = Mock()
        pairs = []
        for name, record in zip(sources, records, strict=True):
            external_id = f'external_{name}'
            payload = dict(schema_version='searchflow-live-links-1', middle_query_id='lq',
                           collection_task_id='task', record=record)
            messages.append(dict(content=dict(external_content_id=external_id,
                source_url=f'https://example.org/{name}', platform_payload=payload)))
            receipts.append(dict(status='accepted', document_id=f'doc_{name}', version_id=f'ver_{name}'))
            pairs.append((dict(external_content_id=external_id), dict(platform_payload=payload)))
        reader._read_pair.side_effect = pairs
        reader._proof.side_effect = [{}, {}, {}]
        state = dict(middle_query_id='lq', platform_task_ids=['task'], messages=messages, receipts=receipts)
        result = verified_record(reader, state, 'social_media_raw')
        self.assertEqual([item['occurrence_id'] for item in result['occurrences']], list(sources))
        self.assertEqual(len(result['middle_versions']), 3)
        self.assertEqual(result['platform_metrics']['result_count'], 3)
        messages[1]['content']['source_url'] = 'https://example.org/not-on-this-page'
        reader._read_pair.side_effect = pairs
        reader._proof.side_effect = [{}, {}, {}]
        with self.assertRaisesRegex(ValueError, 'does not contain its delivered link'):
            verified_record(reader, state, 'social_media_raw')

    def test_per_link_parts_merge_back_without_duplicating_the_query_record(self):
        from realtime.middle_live_runtime import observation_part, verified_record
        occurrences = [dict(occurrence_id=f'occ_{i}', url=dict(original_url=f'https://e.org/{i}'),
                            article_url=f'https://e.org/{i}') for i in range(3)]
        record = dict(query='q', completed_at='2026-11-23T00:00:00Z', page_observations=[{'big': 'x'}],
                      platform_metrics={'result_count': 3}, occurrences=occurrences)
        parts = [observation_part(record, f'https://e.org/{i}') for i in range(3)]
        self.assertEqual([len(p['occurrences']) for p in parts], [1, 1, 1])
        self.assertNotIn('page_observations', parts[0])
        self.assertIsNone(observation_part(record, 'https://e.org/missing'))
        envelopes = [{'schema_version': 'searchflow-live-links-1', 'middle_query_id': 'lq',
                      'collection_task_id': 'task', 'record': p} for p in parts]
        state = dict(middle_query_id='lq', platform_task_ids=['task'],
                     messages=[{'content': {'external_content_id': f'url:{i}', 'platform_payload': e}}
                               for i, e in enumerate(envelopes)],
                     receipts=[{'status': 'accepted', 'document_id': f'doc_{i}', 'version_id': f'v_{i}'}
                               for i in range(3)])
        reader = Mock()
        reader._read_pair.side_effect = [({'external_content_id': f'url:{i}'}, {'platform_payload': e})
                                         for i, e in enumerate(envelopes)]
        reader._proof.side_effect = [{'ok': True} for _ in parts]
        merged = verified_record(reader, state, 'social_media_raw')
        self.assertEqual([o['occurrence_id'] for o in merged['occurrences']], ['occ_0', 'occ_1', 'occ_2'])
        self.assertEqual(merged['platform_metrics']['result_count'], 3)
        self.assertTrue(merged['readback_verified'])
