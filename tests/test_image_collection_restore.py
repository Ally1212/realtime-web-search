import copy
from dataclasses import replace
from unittest.mock import MagicMock, Mock, patch

import pytest

from realtime.config import Config
from realtime.free_google import GoogleBlocked, GoogleTransport
from realtime.google_images import fetch_page
from realtime.image_collection_config import image_max_items, require_image_collection
from realtime.middle_collector import image_conditions
from realtime.middle_direct import DirectTasks
from realtime.middle_ingest import WhaleLinkClient, task_spec
from realtime.middle_platform_client import search_request
from realtime.product import ProductError, capability_payload, parameters


@pytest.fixture
def enabled(monkeypatch):
    monkeypatch.setenv('SEARCHFLOW_IMAGES_ENABLED', 'true')


def response_for(request, *, status=200):
    request_id = request['headers']['X-Request-ID']
    response = Mock(status_code=status, content=b'{}')
    response.headers = {'X-Request-ID': request_id}
    response.json.return_value = dict(
        query=dict(text=request['params']['text'], engines_requested=['google']),
        meta=dict(engines_failed=[], request_id=request_id, version='test'), pagination={},
        results=[dict(engine='google', type='image', title='battery',
                      image=dict(url='https://example.org/battery.jpg?width=100', width=640),
                      source=dict(page_url='https://example.org/article'))])
    return response


def test_explicit_opt_in_admits_only_bounded_image_requests(enabled):
    require_image_collection()
    assert parameters(dict(query='battery', source='google_images', max_items=5))['source'] == 'google_images'
    assert image_max_items() == 20
    with pytest.raises(ProductError):
        parameters(dict(query='battery', source='google_images', max_items=21))
    image = next(source for source in capability_payload()['sources'] if source['id'] == 'google_images')
    assert image['new_requests_enabled'] and image['history_available']
    assert image['unavailable_reason'] is None and image['media_download'] is False


def test_enabled_image_fetch_uses_image_endpoint_and_preserves_asset_identity(enabled):
    transport = GoogleTransport(10, 'en', '', openserp_url='http://source.test:7000')
    with patch('realtime.google_images.requests.Session') as session:
        client = session.return_value
        client.get.side_effect = lambda endpoint, **request: response_for(request)
        results = fetch_page(transport, 'battery', 1, None, '', limit=5)
    assert len(results) == 1
    assert results[0].url == 'https://example.org/battery.jpg?width=100'
    assert transport.last_serp_response['image_results'][0]['source_url'] == 'https://example.org/article'
    assert transport.last_serp_response['image_results'][0]['media_downloaded'] is False
    assert client.get.call_count == 1
    assert client.get.call_args.args[0] == 'http://source.test:7000/google/image'
    assert client.get.call_args.kwargs['params']['limit'] == 5
    assert client.get.call_args.kwargs['allow_redirects'] is False
    client.close.assert_called_once()


def test_enabled_image_fetch_rejects_web_results_and_bad_request_identity(enabled):
    for corruption in ('type', 'request_id'):
        transport = GoogleTransport(10, 'en', '', openserp_url='http://source.test:7000')
        def respond(endpoint, **request):
            response = response_for(request)
            data = copy.deepcopy(response.json.return_value)
            if corruption == 'type':
                data['results'][0]['type'] = 'organic'
            else:
                data['meta']['request_id'] = 'wrong'
            response.json.return_value = data
            return response
        with patch('realtime.google_images.requests.Session') as session:
            session.return_value.get.side_effect = respond
            with pytest.raises(GoogleBlocked):
                fetch_page(transport, 'battery', 1, None, '')


def test_enabled_registration_and_claim_share_the_existing_google_platform(enabled):
    config = replace(Config(), whale_collector_api_key='test', whale_source_platform='google_search',
                     whale_dataset_id='social_media_raw', whale_supported_task_types=('live_query',))
    collector = WhaleLinkClient(config, source='google_web')
    collector.post = Mock(return_value=dict(agent_id='test'))
    collector.register()
    registration = collector.post.call_args.args[1]
    assert registration['supported_platforms'] == ['google_search']
    assert {'assets', 'condition:other'}.issubset(registration['declared_capabilities'])
    runner = DirectTasks.__new__(DirectTasks)
    runner.base, runner.collector = MagicMock(), collector
    runner.platform, runner.source = 'google_search', 'google_web'
    runner.config = config
    runner.ready_task = Mock(return_value=None)
    runner.base.connect.return_value.__enter__.return_value.execute.return_value.fetchone.return_value = None
    collector.post.return_value = {'tasks': []}
    assert not runner.poll(allow_claim=True)
    assert {'assets', 'condition:other'}.issubset(collector.post.call_args.args[1]['declared_capabilities'])
    request = search_request(dict(query='battery', source='google_images', max_items=5))
    assert request['source_platforms'] == ['google_search'] and request['conditions'] == image_conditions()
    task = dict(task_type='live_query', dataset_id='social_media_raw', source_platform='google_search',
                required_capabilities=['assets', 'condition:other'],
                payload={key: value for key, value in request.items() if key not in ('source_platforms', 'dataset_id', 'deadline_seconds')})
    task['payload']['live_query_id'] = 'lq_test'
    task['payload']['deadline_at'] = '2099-12-07T00:00:00Z'
    assert task_spec(task, config, source='google_images')['sources'] == ['google_images']
    with pytest.raises(ValueError):
        task_spec(task, config, source='google_web')


def test_enabled_api_catalog_matches_admission(enabled):
    from realtime.product_http import openapi
    from realtime.api_guide import guide_text
    schema = openapi()['paths']['/v1/search']['post']
    assert 'google_images' in schema['requestBody']['content']['application/json']['schema']['properties']['source']['enum']
    assert '410' not in schema['responses']
    assert '每笔最多 20 张' in guide_text()


def test_enabled_image_job_does_not_take_retirement_cancellation_path(enabled):
    from datetime import timedelta
    from realtime.middle_live_runtime import LiveRunner
    from realtime.product import now
    runner = LiveRunner.__new__(LiveRunner)
    runner.source = 'google_images'
    runner.middle, runner.store, runner.collector = Mock(), Mock(), Mock()
    runner.stop_campaign = Mock()
    runner.save = Mock()
    runner.middle.create.return_value = dict(middle_query_id='lq_test')
    job = dict(id='test', status='queued', response={}, account_id='test', idempotency_key='test',
               deadline_at=now() + timedelta(minutes=5), parameters=dict(query='battery', source='google_images'))
    runner.advance(job, admission_only=True)
    runner.middle.cancel.assert_not_called()
    runner.middle.create.assert_called_once()
    runner.store.finish.assert_not_called()


def test_enabled_images_still_reject_unsupported_depth_without_network(enabled):
    transport = GoogleTransport(10, 'en', '', openserp_url='http://source.test:7000')
    with patch('realtime.google_images.requests.Session') as session:
        for page, limit in ((2, 20), (1, 21), (1, True)):
            with pytest.raises(GoogleBlocked):
                fetch_page(transport, 'battery', page, None, '', limit=limit)
    session.assert_not_called()


def test_enabled_images_respect_shared_budget_before_opening_network(enabled):
    transport = GoogleTransport(10, 'en', '', openserp_url='http://source.test:7000')
    transport.local.last_serp_response = {'image_results': ['previous_request']}
    transport.local.last_evidence = {'http_status': 200}
    transport.search_budget = Mock()
    transport.search_budget_owner_ref = 'test'
    transport.search_budget.call.side_effect = ProductError('search_cost_unverified', '报价未核验')
    with patch('realtime.google_images.requests.Session') as session, pytest.raises(ProductError) as failure:
        fetch_page(transport, 'battery', 1, None, '', limit=3)
    assert failure.value.code == 'search_cost_unverified'
    transport.search_budget.call.assert_called_once_with('google_images', 'openserp', 'test')
    assert transport.last_serp_response == {} and transport.last_evidence == {}
    session.assert_not_called()


def test_operator_file_is_fail_closed_and_environment_can_disable_it(tmp_path, monkeypatch):
    from realtime.image_collection_config import image_collection_enabled
    config = tmp_path / 'images.json'
    monkeypatch.delenv('SEARCHFLOW_IMAGES_ENABLED', raising=False)
    monkeypatch.setenv('SEARCHFLOW_IMAGES_ENABLE_CONFIG', str(config))
    assert not image_collection_enabled()
    for content in ('{', '[]', '{"enabled":"true"}', '{"enabled":false}'):
        config.write_text(content)
        assert not image_collection_enabled()
    config.write_text('{"enabled":true}')
    assert image_collection_enabled()
    monkeypatch.setenv('SEARCHFLOW_IMAGES_ENABLED', 'false')
    assert not image_collection_enabled()


def test_enabled_discovery_passes_image_guard_but_respects_campaign_control(enabled):
    from realtime.discovery import SearchDiscovery
    discovery = SearchDiscovery.__new__(SearchDiscovery)
    discovery.should_continue = lambda: False
    with pytest.raises(GoogleBlocked) as failure:
        discovery._attempt('openserp', 'battery', 1, vertical='images')
    assert failure.value.reason == 'campaign_inactive'
