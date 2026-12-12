import copy
import json
from dataclasses import replace
from datetime import datetime, timezone
from unittest.mock import MagicMock, Mock
from uuid import uuid4

import pytest
from realtime.config import Config
from realtime.middle_platform_client import search_request
from realtime.middle_ingest import task_spec, link_message
from realtime.middle_live_runtime import selected_observation
from realtime.customer_data import project


def test_missing_task_on_heartbeat_releases_the_local_claim():
    from realtime.middle_direct import DirectTasks

    runner = DirectTasks.__new__(DirectTasks)
    runner.base, runner.collector = MagicMock(), Mock()
    runner.platform = 'google_search'
    state = {'task': {'id': 'ctask_old', 'payload': {'deadline_at': '2099-01-01T00:00:00Z'}}, 'stage': 'claimed'}
    runner.ready_task = Mock(return_value={'state': state})
    runner.save = Mock()
    missing = RuntimeError('task no longer exists')
    missing.status_code = 404
    runner.collector.post.side_effect = missing
    runner.collect = Mock()

    assert runner.poll(allow_claim=False, report_load=False)
    runner.collect.assert_not_called()
    runner.save.assert_called_once_with(state, 'lease_lost')
    assert state['stage'] == 'lease_lost'
    assert 'retry_at' not in state


def config():
    return replace(Config(), whale_dataset_id='social_media_raw', whale_source_platform='google_search',
                   whale_supported_task_types=('live_query',))


def row():
    images = [dict(type='image', link=f'https://example.org/image.jpg?srsltid={i}',
                   image_url=f'https://example.org/image.jpg?srsltid={i}',
                   source_url='https://example.org/article', thumbnail='https://example.org/thumb.jpg',
                   width=640, height=480, title='battery', observed_order=i+1,
                   media_downloaded=False) for i in range(3)]
    return dict(request_id=str(uuid4()), campaign_id=str(uuid4()), source='google_images',
                query='battery', page=1, provider='openserp', classification='results',
                completed_at='2026-11-13T00:00:00Z', response=dict(image_results=images, organic_results=[],
                search_parameters=dict(q='battery', gl='us', hl='en')))


def test_image_request_and_task_keep_distinct_platform_and_bounded_depth():
    request = search_request(dict(source='google_images',query='battery',region='US',language='en'))
    assert request['dataset_id'] == 'social_media_raw'
    assert request['source_platforms'] == ['google_search']
    assert request['max_items'] == 20
    payload = dict(query='battery',region='US',language='en',max_items=20,
                   live_query_id='lq_abc',resource_kind='content',deadline_at='2099-01-01T00:00:00Z',
                   conditions=[dict(fact_type='other',name='searchflow_vertical',op='eq',value='images')])
    task = dict(dataset_id='social_media_raw',source_platform='google_search',task_type='live_query',payload=payload)
    spec = task_spec(task, config(), source='google_images')
    assert spec['sources'] == ['google_images']
    assert spec['max_items'] == 20
    assert spec['google_pages'] == 1
    task['payload']['max_items'] = 21
    from realtime.product import ProductError
    with pytest.raises(ProductError) as error:
        task_spec(task, config(), source='google_images')
    assert error.value.code == 'image_max_items_exceeded'


def test_images_preserve_exact_urls_and_payload_has_only_selected_occurrences():
    original = row()
    saved = copy.deepcopy(original)
    selected, raw = selected_observation(original, 'google_images', 2)
    assert original == saved
    assert len(selected) == 2
    assert [i['image_url'] for i in selected] == [i['image_url'] for i in saved['response']['image_results'][:2]]
    record = project(raw)
    assert len(record['occurrences']) == 2
    keys = []
    for item in selected:
        key, message = link_message(original,item,config(),'task_images')
        keys.append(key)
        assert message['source']['source_platform'] == 'google_search'
        assert message['content']['canonical_url'] == item['image_url']
        assert message['discovery']['metadata']['result']['source_url'] == 'https://example.org/article'
    assert len(set(keys)) == 2
    assert record['occurrences'][0]['source_fields']['width'] == 640


def test_configured_deep_image_request_and_pinned_delivery(tmp_path, monkeypatch):
    from realtime.image_delivery import image_records, merge_image_records, image_upload_batch
    from realtime.middle_collector import image_conditions
    from realtime.middle_live_runtime import bind_live_observation, combined_observation, selected_pages

    path = tmp_path / 'images.json'
    path.write_text(json.dumps({'openserp_url': 'http://images-provider:7000'}))
    monkeypatch.setenv('SEARCHFLOW_IMAGES_CONFIG', str(path))
    request = search_request(dict(source='google_images', query='battery', region='US', language='en', max_items=100))
    assert request['deadline_seconds'] == 600
    assert request['max_items'] == 100
    task = dict(dataset_id='social_media_raw', source_platform='google_search', task_type='live_query',
                payload=dict(query='battery', region='US', language='en', max_items=100,
                             live_query_id='lq_abc', resource_kind='content', conditions=image_conditions(),
                             deadline_at='2099-01-01T00:00:00Z'))
    assert task_spec(task, config(), source='google_images')['options']['image_max_items'] == 100

    original = row()
    sample = original['response']['image_results'][0]
    original['response']['image_results'] = [
        {**sample, 'link': f'https://example.org/{i}.jpg', 'image_url': f'https://example.org/{i}.jpg',
         'observed_order': i + 1} for i in range(110)]
    selections = selected_pages([original], 'google_images', 100)
    record = combined_observation(selections)
    messages = []
    for item, (part, marker) in zip(selections[0][1], image_records(record), strict=True):
        _, message = link_message(original, item, config(), 'task_images')
        messages.append(bind_live_observation(message, query_id='lq_abc', task_id='task_images',
                                              record=part, image_slice=marker))
    payloads = [m['content']['platform_payload'] for m in messages]
    assert len(payloads) == 100 and merge_image_records(payloads) == record
    assert len({m['content']['external_content_id'] for m in messages}) == 100
    with pytest.raises(ValueError):
        merge_image_records(payloads[:-1])
    changed = copy.deepcopy(payloads)
    changed[40]['record']['occurrences'][0]['image_url'] = 'https://example.org/changed.jpg'
    with pytest.raises(ValueError):
        merge_image_records(changed)
    receipts = [{'status': 'accepted'}] * 14 + [{'status': 'unknown'}] * 86
    batch = image_upload_batch(messages, receipts)
    assert batch == messages[14:39]
    assert len(json.dumps(batch)) < 700_000


def test_image_retry_respects_prior_challenge_deadline_and_retry_after():
    from realtime.image_backoff import ImageRateWait, check_image_backoff
    from realtime.live_collection import needs_collection
    from realtime.product import ProductError

    limited = dict(http_status=429, error_code='google_http_429', classification='error',
                   completed_at=datetime.fromtimestamp(1000, timezone.utc),
                   response={'image_rate_limit': {'origin': 'google', 'retry_at': 1300}})
    challenge = dict(limited, classification='captcha', error_code='google_captcha')
    assert not needs_collection('google_images', [challenge], 1)
    with pytest.raises(ImageRateWait) as waiting:
        check_image_backoff([limited], deadline=1600, requested=100, now=1250)
    assert waiting.value.retry_at == 1300
    check_image_backoff([limited], deadline=1600, requested=100, now=1300)
    for rows, deadline, code in (([limited], 1390, 'upstream_rate_limited'),
                                  ([limited, limited], 1600, 'upstream_rate_limited'),
                                  ([limited, challenge], 1600, 'google_captcha')):
        with pytest.raises(ProductError) as failure:
            check_image_backoff(rows, deadline=deadline, requested=100, now=1300)
        assert type(failure.value) is ProductError
        assert failure.value.code == code


@pytest.mark.parametrize('saved', [{}, {'image_retry_at': 9999999999}, {'messages': [{'saved': True}]}])
def test_direct_legacy_images_fail_without_collection_upload_or_renewal(saved):
    from realtime.middle_direct import DirectTasks
    from realtime.middle_collector import image_conditions

    runner = DirectTasks.__new__(DirectTasks)
    runner.base, runner.collector = MagicMock(), Mock()
    runner.platform, runner.source = 'google_search', 'google_web'
    runner.collect = Mock()
    runner.pulse = Mock()
    runner.save = Mock()
    state = dict(task={'id': 'ctask_images', 'payload': {'conditions': image_conditions()}}, **saved)
    runner.ready_task = Mock(return_value={'state': state})
    assert runner.poll(allow_claim=False, report_load=False)
    runner.collect.assert_not_called()
    runner.pulse.assert_not_called()
    runner.collector.session.post.assert_not_called()
    runner.collector.post.assert_called_once_with('/v1/collection/tasks/ctask_images/fail',
        dict(agent_id=runner.collector.agent_id, message='google_images_retired', retry=False))
    runner.save.assert_called_with(state, 'failed')


def test_web_direct_claim_does_not_advertise_image_capabilities():
    from realtime.middle_direct import DirectTasks
    runner = DirectTasks.__new__(DirectTasks)
    runner.base, runner.collector = MagicMock(), Mock()
    runner.platform, runner.source = 'google_search', 'google_web'
    runner.config = None
    runner.ready_task = Mock(return_value=None)
    runner.base.connect.return_value.__enter__.return_value.execute.return_value.fetchone.return_value = None
    runner.collector.post.return_value = {'tasks': []}
    assert not runner.poll(allow_claim=True)
    capabilities = runner.collector.post.call_args.args[1]['declared_capabilities']
    assert set(capabilities) == {'identity', 'title', 'body'}


@pytest.mark.parametrize('bound', [False, True])
@pytest.mark.parametrize('stage', ['queued', 'collecting'])
@pytest.mark.parametrize('upstream_status', ['canceled', 'succeeded'])
def test_live_legacy_images_only_cancel_and_fail_without_new_collection(bound, stage, upstream_status):
    from realtime.middle_live_runtime import LiveRunner
    runner = object.__new__(LiveRunner)
    runner.source = 'google_images'
    runner.store, runner.middle, runner.collector = Mock(), Mock(), Mock()
    runner.stop_campaign, runner.collect = Mock(), Mock()
    runner.middle.cancel.return_value = {'platform_status': upstream_status}
    state = {'stage': stage, **({'middle_query_id': 'lq_old'} if bound else {})}
    runner.advance(dict(id='old', status='running', response=state))
    runner.collect.assert_not_called()
    runner.middle.create.assert_not_called()
    runner.collector.register.assert_not_called()
    if bound:
        runner.middle.cancel.assert_called_once_with('lq_old')
        assert 'credit_reservation' not in state
        assert state['retirement_middle_status'] == upstream_status
    else:
        runner.middle.cancel.assert_not_called()
        assert state['credit_reservation'] == 'not_requested'
    runner.stop_campaign.assert_called_once_with(state, 'failed')
    runner.store.finish.assert_called_once_with('old', 'failed', state, 'google_images_retired')


@pytest.mark.parametrize('outcome', ['unknown', 'pending'])
def test_live_image_retirement_keeps_binding_until_cancellation_confirmed(outcome):
    from realtime.middle_live_runtime import LiveRunner
    from realtime.product import ProductError
    runner = object.__new__(LiveRunner)
    runner.source = 'google_images'
    runner.store, runner.middle = Mock(), Mock()
    runner.stop_campaign, runner.collect = Mock(), Mock()
    if outcome == 'unknown':
        runner.middle.cancel.side_effect = ProductError('middle_transport_unknown', 'unknown', 503)
    else:
        runner.middle.cancel.return_value = {'platform_status': 'collecting'}
    state = dict(middle_query_id='lq_old', platform_task_ids=['task_old'])
    original = copy.deepcopy(state)
    with pytest.raises(ProductError):
        runner.advance(dict(id='old', status='running', response=state))
    assert state == original
    runner.store.finish.assert_not_called()
    runner.stop_campaign.assert_not_called()
    runner.collect.assert_not_called()
    runner.middle.create.assert_not_called()


def test_image_fixed_version_preserves_fields_and_rejects_changed_payload():
    from unittest.mock import Mock
    from realtime.middle_live_runtime import bind_live_observation, verified_record
    from realtime.google_whale_readback import WhaleReadbackClient
    from realtime.google_domain import DomainError
    original = row()
    selected, raw = selected_observation(original, 'google_images', 1)
    record = project(raw)
    _, message = link_message(original, selected[0], config(), 'task_images')
    message = bind_live_observation(message, query_id='lq_images', task_id='task_images', record=record)
    state = dict(middle_query_id='lq_images', platform_task_ids=['task_images'], messages=[message],
                 receipts=[dict(status='accepted',document_id='doc_images',version_id='ver_images')])
    document = dict(id='doc_images', dataset_id='social_media_raw', source_platform='google_search',
                    current_version_id='ver_images', external_content_id=message['content']['external_content_id'])
    version = dict(document_id='doc_images', version_id='ver_images',
                   version=dict(document_id='doc_images',version_id='ver_images'),
                   platform_payload=copy.deepcopy(message['content']['platform_payload']))
    reader = WhaleReadbackClient('https://middle.test','test')
    reader._read_pair = Mock(return_value=(document,version))
    verified = verified_record(reader,state,'social_media_raw','google_search')
    assert verified['occurrences'] == record['occurrences']
    assert verified['readback_verified'] is True
    assert version['platform_payload']['assets'] == message['assets']
    from realtime.customer_export import export_record
    import csv, io, json
    handler = Mock()
    export_record(handler,verified,'jsonl')
    assert json.loads(handler.send_body.call_args.args[0])['occurrences'] == record['occurrences']
    export_record(handler,verified,'csv')
    rows = list(csv.DictReader(io.StringIO(handler.send_body.call_args.args[0].decode('utf-8-sig'))))
    assert [json.loads(r['record_json']) for r in rows if r['record_type'] == 'result'] == record['occurrences']
    version['platform_payload']['assets'][0]['width'] = 999
    with pytest.raises(DomainError):
        verified_record(reader,state,'social_media_raw','google_search')
    version['platform_payload']['assets'] = copy.deepcopy(message['assets'])
    version['platform_payload']['record']['occurrences'][0]['image_url'] = 'https://example.org/tampered.jpg'
    with pytest.raises(DomainError):
        verified_record(reader,state,'social_media_raw','google_search')


def test_images_use_existing_assets_and_declare_capability():
    original = row()
    item = original['response']['image_results'][0]
    _, message = link_message(original, item, config())
    assert message['assets'] == [dict(media_type='image', role='media', url=item['image_url'],
                                     preview_url=item['thumbnail'], width=640, height=480)]
    assert 'assets' in message['provided_capabilities']
    assert 'cover' not in message and 'cover_url' not in message


def test_missing_image_metadata_is_not_invented():
    original = row()
    item = dict(link='https://example.org/photo', image_url='https://example.org/photo',
                width=True, height=-1, thumbnail='javascript:alert(1)')
    _, message = link_message(original, item, config())
    assert message['assets'] == [dict(media_type='image', role='media', url='https://example.org/photo')]


def test_image_collector_can_accept_asset_task_but_web_cannot():
    task = dict(dataset_id='social_media_raw',source_platform='google_search',task_type='live_query',
                required_capabilities=['identity','assets'], payload=dict(query='battery',region='US',language='en',
                max_items=20,live_query_id='lq_abc',resource_kind='content',deadline_at='2099-01-01T00:00:00Z',
                   conditions=[dict(fact_type='other',name='searchflow_vertical',op='eq',value='images')]))
    assert task_spec(task,config(), source='google_images')['sources'] == ['google_images']
    task['source_platform'] = 'google_search'
    with pytest.raises(ValueError):
        task_spec(task,replace(config(),whale_source_platform='google_search'))


def test_images_reuse_google_platform_with_explicit_vertical_condition():
    request = search_request(dict(source='google_images', query='battery'))
    assert request['source_platforms'] == ['google_search']
    assert request['conditions'] == [dict(fact_type='other', name='searchflow_vertical', op='eq', value='images')]


def test_image_task_cannot_lose_vertical_or_run_as_web():
    from realtime.middle_collector import live_payload
    payload = dict(query='battery', max_items=20,live_query_id='lq_abc',resource_kind='content',
                   deadline_at='2099-01-01T00:00:00Z',
                   conditions=[dict(fact_type='other',name='searchflow_vertical',op='eq',value='images')])
    assert live_payload(payload,source='google_images')['sources'] == ['google_images']
    with pytest.raises(ValueError):
        live_payload(payload,source='google_web')
    payload.pop('conditions')
    with pytest.raises(ValueError):
        live_payload(payload,source='google_images')


def test_middle_response_must_echo_image_condition():
    from unittest.mock import Mock
    from realtime.middle_platform_client import SearchMiddlePlatformClient
    from realtime.product import ProductError
    request = search_request(dict(source='google_images',query='battery'))
    data = dict(live_query={**request,'id':'lq_images','status':'pending'},
                runs=[dict(id='run_images',live_query_id='lq_images',source_platform='google_search',
                           collection_task_id='task_images',status='pending')])
    client = SearchMiddlePlatformClient('https://middle.test','test',source='google_images',session=Mock())
    assert client._live(data,expected_request=request)['middle_query_id'] == 'lq_images'
    data['live_query'].pop('conditions')
    with pytest.raises(ProductError):
        client._live(data,expected_request=request)


def test_retired_image_registration_cannot_advertise_or_register():
    from unittest.mock import Mock
    from realtime.middle_ingest import WhaleLinkClient
    c=WhaleLinkClient(replace(config(),whale_collector_api_key='test'),source='google_images')
    c.post=Mock(return_value={'agent_id':'agent_images'})
    from realtime.product import ProductError
    with pytest.raises(ProductError) as failure:
        c.register()
    assert (failure.value.code, failure.value.status) == ('google_images_retired', 410)
    c.post.assert_not_called()


def test_web_registration_preserves_body_without_advertising_images():
    from realtime.middle_ingest import WhaleLinkClient
    client = WhaleLinkClient(replace(config(), whale_collector_api_key='test'), source='google_web', search_snapshots=True)
    client.post = Mock(return_value={'agent_id': 'agent_web'})
    client.register()
    payload = client.post.call_args.args[1]
    assert set(payload['declared_capabilities']) == {'identity', 'title', 'body'}
    assert payload['supported_platforms'] == ['google_search']
    assert payload['metadata']['body'] is True


def test_shared_google_claim_routes_by_owned_task_not_iteration_order():
    from realtime.middle_live_runtime import owned_claim_job
    task=dict(id='task_images',dataset_id='social_media_raw',source_platform='google_search',task_type='live_query',
              required_capabilities=['identity','title','condition:other'],payload=dict(query='battery',region='US',language='en',
              max_items=20,live_query_id='lq_images',resource_kind='content',deadline_at='2099-01-01T00:00:00Z',
              conditions=[dict(fact_type='other',name='searchflow_vertical',op='eq',value='images')]))
    web=dict(id='web',parameters=dict(source='google_web',query='battery',region='US',language='en'),response=dict(middle_query_id='lq_web',platform_task_ids=['task_web']))
    images=dict(id='images',parameters=dict(source='google_images',query='battery',region='US',language='en'),response=dict(middle_query_id='lq_images',platform_task_ids=['task_images']))
    assert owned_claim_job(task,[web,images],config()) is images
    assert owned_claim_job(task,[web],config()) is None
    wrong=copy.deepcopy(task);wrong['payload']['conditions']=[]
    with pytest.raises(ValueError):owned_claim_job(wrong,[web,images],config())


def test_retired_image_customer_route_cannot_be_reenabled_by_old_rollout_flag(monkeypatch):
    from realtime.product import parameters, middle_search_payload, capability_payload
    from realtime.product import ProductError
    monkeypatch.setenv('SEARCHFLOW_MIDDLE_IMAGES_ENABLED','true')
    for normalize in (parameters, middle_search_payload):
        with pytest.raises(ProductError) as failure:
            normalize(dict(query='battery', source='google_images'))
        assert (failure.value.code, failure.value.status) == ('google_images_retired', 410)
    source=next(s for s in capability_payload()['sources'] if s['id']=='google_images')
    assert source['new_requests_enabled'] is False
    assert source['unavailable_reason'] == 'google_images_retired'
    assert source['history_available'] is True


def test_claimed_image_is_persisted_for_image_job_when_web_iteration_claims_it():
    from unittest.mock import Mock, MagicMock
    from datetime import timedelta
    from realtime.middle_live_runtime import LiveRunner
    from realtime.product import now
    p=dict(source='google_images',query='battery',region='US',language='en')
    task=dict(id='task_images',dataset_id='social_media_raw',source_platform='google_search',task_type='live_query',
              payload=dict(query='battery',region='US',language='en',max_items=20,live_query_id='lq_images',resource_kind='content',
              deadline_at='2099-01-01T00:00:00Z',
              conditions=[dict(fact_type='other',name='searchflow_vertical',op='eq',value='images')]))
    target=dict(id='images',parameters=p,response=dict(middle_query_id='lq_images',platform_task_ids=['task_images']))
    runner=object.__new__(LiveRunner);runner.source='google_web';runner.config=config()
    runner.store=MagicMock();runner.save=Mock();runner.middle=Mock();runner.collector=Mock(source='google_images')
    runner.middle.status.return_value=dict(platform_status='pending')
    runner.collector.post.return_value={'tasks':[task]}
    runner.store.base.connect.return_value.__enter__.return_value.execute.return_value.fetchall.return_value=[target]
    runner.advance(dict(id='web',status='running',deadline_at=now()+timedelta(minutes=5),
                        response=dict(middle_query_id='lq_web',platform_task_ids=['task_web'])))
    assert runner.save.call_args.args[0]['id']=='images'
    assert runner.save.call_args.args[1]['task']==task
    runner.collector.fail.assert_not_called()
    runner.save.reset_mock()
    runner.direct=Mock()
    runner.store.base.connect.return_value.__enter__.return_value.execute.return_value.fetchall.return_value=[]
    runner.advance(dict(id='web',status='running',deadline_at=now()+timedelta(minutes=5),
                        response=dict(middle_query_id='lq_web',platform_task_ids=['task_web'])))
    runner.direct.accept.assert_called_once_with(task)
    runner.collector.fail.assert_not_called()
    runner.save.assert_not_called()


def test_web_and_images_share_one_leader_and_poll_both_modes(monkeypatch):
    from unittest.mock import Mock, MagicMock, patch
    from realtime.middle_live_runtime import LiveRunner
    from realtime.middle_platform_client import SearchMiddlePlatformClient
    monkeypatch.setenv('SEARCHFLOW_WEB_COLLECTION_SLOTS', '1')
    for source in ('google_web','google_images'):
        runner=object.__new__(LiveRunner);runner.source=source;runner.config=config()
        runner.proxy_pool = Mock()
        runner.middle=SearchMiddlePlatformClient('https://middle.test','test',source=source)
        runner.store=MagicMock();runner.collector=Mock(source='google_images')
        leader,db=MagicMock(),MagicMock()
        leader.__enter__.return_value=leader;db.__enter__.return_value=db
        leader.execute.return_value.fetchone.return_value={'acquired':True}
        db.execute.return_value.fetchall.return_value=[]
        runner.store.base.connect.side_effect=[leader,db]
        with patch('realtime.middle_direct.DirectTasks') as direct, \
             patch('realtime.google_serp_egress.exit_inventory') as inventory, \
             patch('realtime.middle_live_runtime.web_queue_listener'), \
             patch('realtime.middle_live_runtime.wait_for_web_queue',side_effect=KeyboardInterrupt), \
             patch.object(runner, 'realtime_precollection') as precollection, \
             patch('realtime.middle_live_runtime.time.sleep',side_effect=KeyboardInterrupt),pytest.raises(KeyboardInterrupt):
            direct.return_value.poll.return_value = False
            runner.run()
        assert inventory.call_count == int(source == 'google_web')
        assert precollection.call_count == int(source == 'google_web')
        assert leader.execute.call_args.args[1]==(11,)
        assert db.execute.call_args.args[1][0]==['google_web','google_images']
        assert direct.call_args.kwargs['source'] == 'google_web'
