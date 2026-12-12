from datetime import datetime, timezone
from unittest.mock import Mock, patch

import pytest

from realtime.middle_collector import live_deadline
from realtime.middle_direct import DirectTasks
from realtime.product import ProductError


@pytest.mark.parametrize('platform_status', ['succeeded', 'partial'])
def test_completed_website_readback_is_not_cancelled_by_expired_collection_budget(platform_status):
    from realtime.middle_live_runtime import LiveRunner
    runner = LiveRunner.__new__(LiveRunner)
    runner.middle, runner.authorize_readback, runner.fail_collection = Mock(), Mock(), Mock()
    runner.middle.status.return_value = dict(platform_status=platform_status)
    state = live_state(1000)
    state.update(middle_query_id='lq_contract', receipts=[dict(document_id='doc_original')])
    job = dict(response=state, status='running')
    runner.advance(job)
    runner.authorize_readback.assert_called_once_with(job, state, defer_readback=False)
    runner.fail_collection.assert_not_called()
    runner.middle.cancel.assert_not_called()


def test_deferred_website_readback_survives_collection_expiry():
    from realtime.middle_live_runtime import LiveRunner
    runner = LiveRunner.__new__(LiveRunner)
    runner.finish_readback, runner.middle = Mock(), Mock()
    state = dict(stage='readback_pending')
    job = dict(response=state, status='running')
    runner.advance(job)
    runner.finish_readback.assert_called_once_with(job, state)
    runner.middle.cancel.assert_not_called()


def live_state(deadline=1100):
    return dict(task=dict(id='ctask_contract', task_type='live_query', payload=dict(
        live_query_id='lq_contract', deadline_at=datetime.fromtimestamp(deadline, timezone.utc).isoformat())))


@pytest.mark.parametrize('payload,code', [
    ({}, 'deadline_missing'),
    ({'deadline_at': None}, 'deadline_invalid'),
    ({'deadline_at': '2026-12-07T12:00:00'}, 'deadline_invalid'),
    ({'deadline_at': '2026-02-30T12:00:00Z'}, 'deadline_invalid'),
])
def test_claim_deadline_errors_are_terminal_contract_codes(payload, code):
    with pytest.raises(ProductError) as raised:
        live_deadline(payload)
    assert raised.value.code == code


def test_claim_deadline_is_not_recovered_or_shortened_by_consumer_lookup():
    runner = DirectTasks.__new__(DirectTasks)
    runner.deadline_lookup = Mock(side_effect=AssertionError('Consumer lookup is forbidden'))
    state = live_state(5000)
    with patch('realtime.middle_direct.time.time', return_value=1000):
        assert runner.web_deadline(state) == 5000
    runner.deadline_lookup.assert_not_called()


@pytest.mark.parametrize('deadline,code', [(None, 'deadline_missing'), (999, 'deadline_exceeded')])
def test_maps_rejects_invalid_claim_before_geocoding_or_search(deadline, code):
    runner = DirectTasks.__new__(DirectTasks)
    runner.platform = 'google_maps'
    runner.save, runner.search = Mock(), Mock()
    runner.deadline_lookup = Mock(return_value=None)
    state = live_state(deadline or 1100)
    if deadline is None:
        state['task']['payload'].pop('deadline_at')
    with patch('realtime.middle_direct.time.time', return_value=1000), \
            patch('realtime.middle_direct.maps_parameters', return_value=dict(query='coffee in London', language='en', max_places=3)), \
            patch('realtime.maps_location.resolve') as resolve:
        with pytest.raises(ProductError) as raised:
            runner.collect(state)
    assert raised.value.code == code
    resolve.assert_not_called()
    runner.search.assert_not_called()
    runner.save.assert_not_called()


def test_maps_geocoder_and_provider_receive_the_same_claim_budget():
    runner = DirectTasks.__new__(DirectTasks)
    runner.platform = 'google_maps'
    runner.save = Mock()
    runner.deadline_lookup = Mock(return_value=None)
    runner.search = Mock(return_value={})
    state = live_state()
    deadline = live_deadline(state['task']['payload'])
    with patch('realtime.middle_direct.time.time', return_value=1000), \
            patch('realtime.middle_direct.maps_parameters', return_value=dict(query='coffee in London', language='en', max_places=3)), \
            patch('realtime.maps_location.resolve', return_value={'location': {'lat': 1, 'lng': 2}}) as resolve, \
            patch('realtime.middle_maps_contract.query_snapshot', return_value={}), \
            patch('realtime.middle_maps_contract.place_delivery', return_value=({}, [])):
        assert runner.collect(state) == []
    assert resolve.call_args.kwargs['deadline_at'] == deadline
    assert runner.search.call_args.kwargs['deadline_at'] == deadline


def test_submitted_batch_can_confirm_after_collection_deadline_without_recollecting():
    runner = DirectTasks.__new__(DirectTasks)
    runner.platform = 'google_search'
    runner.save, runner.stop, runner.pulse, runner.collect = Mock(), Mock(), Mock(), Mock()
    runner.collector = Mock(agent_id='agent', base_url='https://middle.test')
    state = live_state(1000)
    state.update(ingest_started_at=990, persistence_deadline_at=1120, messages=[dict(
        dataset_id='social_media_raw', source=dict(source_platform='google_search', source_name='fixture',
                                                source_record_key='original-event'), content={})])
    state['web_hard_deadline_at'] = 1000
    receipts = [dict(status='accepted', document_id='doc_original', version_id='ver_original')]
    with patch('realtime.middle_direct.time.time', return_value=1001), \
            patch('realtime.middle_ingest.processing_receipts', return_value=receipts):
        runner.advance(state)
    runner.collect.assert_not_called()
    runner.collector.session.post.assert_not_called()
    completion = next(call.args[1] for call in runner.collector.post.call_args_list
                      if call.args[0].endswith('/complete'))
    assert completion['result']['document_ids'] == ['doc_original']
    assert state['persistence_deadline_at'] == 1120


def test_receipt_grace_is_not_renewed_after_restart():
    runner = DirectTasks.__new__(DirectTasks)
    runner.platform = 'google_search'
    runner.pulse, runner.collector, runner.save = Mock(), Mock(), Mock()
    state = live_state(1000)
    state.update(ingest_started_at=990, persistence_deadline_at=1120, messages=[])
    with patch('realtime.middle_direct.time.time', return_value=1120):
        with pytest.raises(ProductError) as raised:
            runner.advance(state)
    assert raised.value.code == 'deadline_exceeded'
    runner.collector.post.assert_not_called()
    assert state['persistence_deadline_at'] == 1120


def test_unknown_receipt_after_deadline_does_not_create_a_new_submission():
    runner = DirectTasks.__new__(DirectTasks)
    runner.platform = 'google_search'
    runner.save, runner.pulse, runner.collector = Mock(), Mock(), Mock()
    runner.collector.base_url = 'https://middle.test'
    runner.config = Mock(whale_collector_api_key='fixture')
    state = live_state(1000)
    state.update(ingest_started_at=990, persistence_deadline_at=1120, messages=[dict(
        dataset_id='social_media_raw', source=dict(source_platform='google_search', source_name='fixture',
                                                source_record_key='original-event'), content={})])
    state['web_hard_deadline_at'] = 1000
    with patch('realtime.middle_direct.time.time', return_value=1001), \
            patch('realtime.middle_ingest.processing_receipts', return_value=[{'status': 'unknown'}]):
        runner.advance(state)
    runner.collector.session.post.assert_not_called()
    assert not any(call.args[0].endswith('/complete') for call in runner.collector.post.call_args_list)


@pytest.mark.parametrize('platform', ['google_search', 'google_news', 'google_trends', 'google_maps'])
def test_keyword_observation_identity_changes_by_round_not_by_content(platform):
    from realtime.middle_keyword import KeywordTask, build_message
    from tests.test_middle_keyword import AGENT, FIRST_SINCE, task
    first_task = KeywordTask.parse(task('round_one'))
    second_task = KeywordTask.parse(task('round_two'))
    from dataclasses import replace
    first_task, second_task = replace(first_task, platform=platform), replace(second_task, platform=platform)
    item = dict(identity='stable', link='https://example.org/one', canonical_url='https://example.org/one',
                date=FIRST_SINCE, matched_term='fixtures', title='First')
    first = build_message(item, first_task, 'validation_raw', AGENT, FIRST_SINCE)
    replay = build_message(item, first_task, 'validation_raw', AGENT, FIRST_SINCE)
    updated = build_message(dict(item, title='Updated'), second_task, 'validation_raw', AGENT, FIRST_SINCE)
    other_dataset = build_message(item, first_task, 'social_media_raw', AGENT, FIRST_SINCE)
    assert replay == first
    assert first['content']['external_content_id'] == updated['content']['external_content_id']
    assert first['source']['source_record_key'] != updated['source']['source_record_key']
    assert first['source']['source_record_key'] != other_dataset['source']['source_record_key']
    assert updated['source']['collection_task_id'] == 'round_two'
