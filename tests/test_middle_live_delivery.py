from datetime import datetime, timedelta
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from realtime.middle_direct import DirectTasks
from realtime.middle_ingest import processing_receipts, task_conflict
from realtime.middle_live_runtime import LiveRunner
from realtime.product import ProductError, now


def delivery(route, statuses, *, batch_size=50):
    runner_type = DirectTasks if route == 'direct' else LiveRunner
    runner = runner_type.__new__(runner_type)
    runner.source, runner.platform = 'google_web', 'google_search'
    runner.config = SimpleNamespace(whale_ingest_batch_size=batch_size, whale_collector_api_key='fixture',
                                    whale_supported_task_types=('live_query',))
    runner.collector = Mock(agent_id='agent', base_url='https://middle.test')
    runner.middle, runner.store, runner.save, runner.heartbeat = Mock(), Mock(), Mock(), Mock()
    runner.middle.status.return_value = {'platform_status': 'collecting'}
    deadline = now() + timedelta(minutes=5)
    messages = [dict(dataset_id='social_media_raw', content={}, source=dict(
        source_platform='google_search', source_name='test', source_record_key=f'event-{index}',
        received_at='2026-12-01T00:00:00Z')) for index in range(len(statuses))]
    state = dict(middle_query_id='lq_test', platform_task_ids=['task'], local_campaign_id='campaign',
                 task=dict(id='task', task_type='live_query', payload=dict(deadline_at=deadline.isoformat())),
                 messages=messages)
    job = dict(id='job', account_id='account', status='running', deadline_at=deadline, response=state)

    def post(path, payload):
        if path.endswith('/receipts'):
            receipts = []
            for query in payload:
                index = int(query['source_record_key'].split('-')[-1])
                receipts.append(dict(query, status=statuses[index], document_id=f'doc-{index}',
                                     version_id=f'version-{index}'))
            return dict(receipts=receipts)
        return {}

    runner.collector.post.side_effect = post
    runner.collector.session.post.side_effect = lambda url, **args: Mock(
        status_code=200, json=lambda: [dict(receipt_status='queued') for message in args['json']])
    return runner, state, lambda: runner.advance(state if route == 'direct' else job)


@pytest.mark.parametrize('route', ['direct', 'website'])
def test_mixed_receipts_only_submit_unknown_events_and_keep_original_order(route):
    statuses = ['accepted', 'unknown', 'queued', 'retrying', 'unknown', 'pending', 'duplicate', 'unknown']
    runner, state, advance = delivery(route, statuses, batch_size=2)
    original = list(state['messages'])
    advance()
    expected = [[original[1], original[4]], [original[7]]]
    assert [call.kwargs['json'] for call in runner.collector.session.post.call_args_list] == expected
    assert [call.args[0] for call in runner.collector.preflight_ingest.call_args_list] == expected
    assert state['messages'] == original
    assert 'ingest_started_at' in state
    assert not any(call.args[0].endswith('/complete') for call in runner.collector.post.call_args_list)
    statuses[:] = ['accepted'] * len(statuses)
    advance()
    assert runner.collector.session.post.call_count == 2
    assert [item['document_id'] for item in state['receipts']] == [f'doc-{index}' for index in range(8)]


@pytest.mark.parametrize('route', ['direct', 'website'])
def test_oversize_bulk_splits_with_new_preflight_and_same_event_identity(route):
    runner, state, advance = delivery(route, ['unknown'] * 2)
    single = Mock(status_code=200, json=lambda: [dict(receipt_status='queued')])
    runner.collector.session.post.side_effect = [Mock(status_code=413), single, single]
    advance()
    messages = state['messages']
    expected = [messages, messages[:1], messages[1:]]
    assert [call.kwargs['json'] for call in runner.collector.session.post.call_args_list] == expected
    assert [call.args[0] for call in runner.collector.preflight_ingest.call_args_list] == expected
    assert all(not call.kwargs['allow_redirects'] and call.kwargs['headers']['X-Ingest-Class'] == 'realtime'
               for call in runner.collector.session.post.call_args_list)


@pytest.mark.parametrize('route', ['direct', 'website'])
def test_rejected_item_on_http_success_stops_remaining_batches(route):
    runner, state, advance = delivery(route, ['unknown'] * 3, batch_size=2)
    runner.collector.session.post.side_effect = [Mock(status_code=200, json=lambda: [
        dict(receipt_status='queued'), dict(receipt_status='rejected', message='private-value')])]
    with pytest.raises(ProductError) as problem:
        advance()
    assert problem.value.code == 'middle_ingest_rejected'
    assert 'private-value' not in str(problem.value)
    assert runner.collector.session.post.call_count == 1
    assert 'receipts' not in state


def test_provisional_receipt_ids_do_not_override_persisted_identity():
    source = dict(source_name='test', source_platform='google_search', source_record_key='event')
    row = dict(dataset_id='dataset', record_key='event', payload=dict(dataset_id='dataset', source=source),
               receipt=dict(status='queued', document_id='predicted', version_id='provisional'))
    actual = dict(source, dataset_id='dataset', status='duplicate', document_id='saved', version_id='fixed')
    assert processing_receipts([row], dict(receipts=[actual])) == [actual]
    row['receipt'] = actual
    with pytest.raises(ValueError, match='identity differs'):
        processing_receipts([row], dict(receipts=[dict(actual, version_id='changed')]))


@pytest.mark.parametrize('route', ['direct', 'website'])
@pytest.mark.parametrize('changed', ['unknown', 'version', 'event'])
def test_partially_confirmed_versions_survive_restart(route, changed):
    runner, state, advance = delivery(route, ['accepted', 'queued'])
    advance()
    assert 'receipts' not in state
    runner.save.assert_called()
    restarted, restored, resume = delivery(route, ['unknown' if changed == 'unknown' else 'accepted', 'accepted'])
    restored.update(json.loads(json.dumps(state)))
    if changed == 'event':
        restored['messages'].reverse()
    if changed == 'version':
        post = restarted.collector.post.side_effect

        def replaced(path, payload):
            response = post(path, payload)
            if path.endswith('/receipts'):
                response['receipts'][0]['version_id'] = 'other'
            return response

        restarted.collector.post.side_effect = replaced
    with pytest.raises(ValueError, match='identity differs'):
        resume()
    restarted.collector.session.post.assert_not_called()
    assert not any(call.args[0].endswith('/complete') for call in restarted.collector.post.call_args_list)


@pytest.mark.parametrize('route', ['direct', 'website'])
def test_confirmations_before_later_receipt_timeout_are_not_lost(route):
    import requests
    runner, state, advance = delivery(route, ['accepted', 'queued'], batch_size=1)
    post = runner.collector.post.side_effect

    def interrupted(path, payload):
        if path.endswith('/receipts') and payload[0]['source_record_key'] == 'event-1':
            raise requests.Timeout()
        return post(path, payload)

    runner.collector.post.side_effect = interrupted
    advance()
    assert 'delivery_retry_at' in state
    restarted, restored, resume = delivery(route, ['unknown', 'accepted'])
    restored.update(json.loads(json.dumps(state)))
    restored['delivery_retry_at'] = now().isoformat()
    with pytest.raises(ValueError, match='identity differs'):
        resume()
    restarted.collector.session.post.assert_not_called()


def result_item(index):
    return dict(document=dict(id=f'doc-{index}', current_version_id='newer'),
                current_version=dict(document_id=f'doc-{index}', version_id=f'version-{index}'))


def readback(count):
    runner, state, advance = delivery('website', ['accepted'] * count)
    state['receipts'] = [dict(status='accepted', document_id=f'doc-{index}', version_id=f'version-{index}')
                         for index in range(count)]
    runner.middle.status.return_value = dict(platform_status='succeeded')
    runner.finish_readback = Mock()
    return runner, state, advance


def test_website_consumes_all_pages_before_verifying_pinned_payloads():
    runner, state, advance = readback(2)
    runner.middle.results_page.side_effect = [
        dict(version_binding='pinned', items=[result_item(1)], next_cursor='second'),
        dict(version_binding='pinned', items=[dict(document=dict(ID='doc-0'),
             current_version=dict(DocumentID='doc-0', VersionID='version-0'))]),
    ]
    advance()
    assert runner.middle.results_page.call_count == 2
    assert runner.middle.results_page.call_args.kwargs['cursor'] == 'second'
    assert [item['document_id'] for item in state['receipts']] == ['doc-0', 'doc-1']
    runner.finish_readback.assert_called_once()


@pytest.mark.parametrize('pages', [
    [dict(items=[result_item(0), result_item(0)])],
    [dict(items=[result_item(0)], next_cursor='again'), dict(items=[result_item(0)])],
    [dict(items=[result_item(0)], next_cursor='more'), dict(items=[result_item(1)])],
    [dict(items=[result_item(0)], version_binding='legacy_current')],
    [dict(items=[dict(result_item(0), current_version=dict(document_id='doc-0', version_id='newer'))],
          version_binding='pinned')],
    [dict(items=[dict(result_item(0), current_version=dict(document_id='other', version_id='version-0'))],
          version_binding='pinned')],
    [dict(items=[], next_cursor='again')],
    [dict(items=[])],
])
def test_website_does_not_release_mismatched_delivery(pages):
    runner, _, advance = readback(1)
    runner.middle.results_page.side_effect = pages
    with pytest.raises(ProductError) as problem:
        advance()
    assert problem.value.code == 'middle_snapshot_mismatch'
    runner.finish_readback.assert_not_called()
    runner.store.finish.assert_not_called()


def test_repeated_cursor_is_rejected_without_another_request():
    runner, _, advance = readback(3)
    runner.middle.results_page.side_effect = [dict(items=[result_item(index)], next_cursor='loop')
                                              for index in range(2)]
    with pytest.raises(ProductError, match='分页'):
        advance()
    assert runner.middle.results_page.call_count == 2
    runner.finish_readback.assert_not_called()


@pytest.mark.parametrize('field', ['version_id', 'document_id'])
@pytest.mark.parametrize('route', ['website', 'direct'])
def test_terminal_receipt_without_fixed_identity_cannot_complete(route, field):
    runner, state, advance = delivery(route, ['accepted'])
    post = runner.collector.post.side_effect

    def missing(path, payload):
        response = post(path, payload)
        if path.endswith('/receipts'):
            response['receipts'][0].pop(field)
        return response

    runner.collector.post.side_effect = missing
    advance()
    assert 'receipts' not in state
    assert not any(call.args[0].endswith('/complete') for call in runner.collector.post.call_args_list)
    runner.collector.session.post.assert_not_called()


@pytest.mark.parametrize('route', ['website', 'direct'])
def test_receipt_lookups_are_batched_by_query_size_only(route):
    runner, state, advance = delivery(route, ['queued'] * 10)
    for message in state['messages']:
        message['content']['snapshot'] = 'x' * 300_000
    advance()
    queries = [call.args[1] for call in runner.collector.post.call_args_list if call.args[0].endswith('/receipts')]
    assert len(queries) == 1 and len(queries[0]) == 10
    assert all('content' not in query for query in queries[0])


@pytest.mark.parametrize('route', ['website', 'direct'])
@pytest.mark.parametrize('status', [429, 503])
def test_admission_cooldown_survives_restart_and_renews_lease(route, status):
    runner, state, advance = delivery(route, ['unknown'])
    runner.collector.session.post.side_effect = [Mock(status_code=status, headers={'Retry-After': '45'})]
    started = now()
    advance()
    assert datetime.fromisoformat(state['delivery_retry_at']) >= started + timedelta(seconds=45)
    assert 'ingest_started_at' in state
    runner.save.assert_called()
    restarted, restored, resume = delivery(route, ['accepted'])
    restored.update(json.loads(json.dumps(state)))
    resume()
    assert not any(call.args[0].endswith(('/receipts', '/complete')) for call in restarted.collector.post.call_args_list)
    if route == 'website':
        restarted.heartbeat.assert_called_once()
    else:
        assert any(call.args[0].endswith('/heartbeat') for call in restarted.collector.post.call_args_list)
    restored['delivery_retry_at'] = started.isoformat()
    resume()
    assert any(call.args[0].endswith('/complete') for call in restarted.collector.post.call_args_list)
    restarted.collector.session.post.assert_not_called()


@pytest.mark.parametrize('route', ['website', 'direct'])
def test_completion_pending_keeps_receipts_and_honors_retry_after(route):
    runner, state, advance = delivery(route, ['accepted'])
    post = runner.collector.post.side_effect
    attempts = []

    def pending(path, payload):
        if path.endswith('/complete'):
            attempts.append(payload)
            if len(attempts) == 1:
                raise task_conflict(Mock(headers={'Retry-After': '30'}, json=lambda: dict(code='live_results_pending')))
        return post(path, payload)

    runner.collector.post.side_effect = pending
    started = now()
    advance()
    assert datetime.fromisoformat(state['completion_retry_at']) >= started + timedelta(seconds=30)
    assert state['receipts'][0]['version_id'] == 'version-0'
    advance()
    assert len(attempts) == 1
    state['completion_retry_at'] = started.isoformat()
    advance()
    assert len(attempts) == 2 and attempts[0] == attempts[1]
    runner.collector.session.post.assert_not_called()


@pytest.mark.parametrize('route', ['website', 'direct'])
def test_invalid_version_evidence_does_not_enter_pending_loop(route):
    runner, state, advance = delivery(route, ['accepted'])
    post = runner.collector.post.side_effect

    def invalid(path, payload):
        if path.endswith('/complete'):
            raise task_conflict(Mock(headers={}, json=lambda: dict(error={'code': 'live_results_evidence_invalid'})))
        return post(path, payload)

    runner.collector.post.side_effect = invalid
    with pytest.raises(ProductError) as problem:
        advance()
    assert problem.value.code == 'live_results_evidence_invalid'
    assert 'completion_retry_at' not in state
    assert state['receipts'][0]['version_id'] == 'version-0'


@pytest.mark.parametrize('route', ['website', 'direct'])
def test_saved_terminal_receipt_never_reverts_to_unknown(route):
    runner, state, advance = delivery(route, ['unknown'])
    state['receipts'] = [dict(status='accepted', document_id='doc-0', version_id='version-0')]
    with pytest.raises(ValueError, match='identity differs'):
        advance()
    runner.collector.session.post.assert_not_called()


@pytest.mark.parametrize('status', [401, 403])
@pytest.mark.parametrize('route', ['website', 'direct'])
def test_denied_receipt_lookup_is_not_retried(route, status):
    runner, state, advance = delivery(route, ['unknown'])
    post = runner.collector.post.side_effect

    def denied(path, payload):
        if path.endswith('/receipts'):
            error = RuntimeError('private authorization details')
            error.status_code = status
            raise error
        return post(path, payload)

    runner.collector.post.side_effect = denied
    with pytest.raises(ProductError) as problem:
        advance()
    assert problem.value.code == 'middle_entitlement_denied'
    assert 'private' not in str(problem.value)
    assert 'delivery_retry_at' not in state
    runner.collector.session.post.assert_not_called()


def test_success_after_unconfirmed_completion_skips_second_status_call():
    runner, state, advance = delivery('website', ['queued'])
    state['receipts'] = [dict(status='accepted', document_id='doc-0', version_id='version-0')]
    runner.collector.post.side_effect = lambda path, payload: (
        dict(receipts=[dict(payload[0], status='accepted', document_id='doc-0', version_id='version-0')])
        if path.endswith('/receipts') else {})
    runner.middle.status.side_effect = [dict(platform_status='collecting'), dict(platform_status='succeeded')]
    runner.middle.results_page.return_value = dict(items=[result_item(0)], version_binding='pinned')
    runner.finish_readback = Mock()
    advance()
    assert runner.middle.status.call_count == 2
    runner.finish_readback.assert_called_once()


@pytest.mark.parametrize('code', ['middle_rate_limited', 'middle_unavailable'])
def test_consumer_backoff_preserves_active_website_lease(code):
    runner, state, advance = delivery('website', ['accepted'])
    error = ProductError(code, 'temporary', 429 if code == 'middle_rate_limited' else 503)
    error.retry_after = 60
    runner.middle.status.side_effect = error
    advance()
    runner.heartbeat.assert_called_once()
    runner.collector.post.assert_not_called()
    runner.store.finish.assert_not_called()
    assert 'receipts' not in state


def test_other_task_status_cannot_authorize_readback_or_upload():
    runner, state, advance = readback(1)
    runner.middle.status.return_value = dict(platform_status='succeeded', platform_task_ids=['another-task'])
    runner.middle.results_page.return_value = dict(items=[result_item(0)])
    with pytest.raises(ProductError) as problem:
        advance()
    assert problem.value.code == 'middle_snapshot_mismatch'
    runner.middle.results_page.assert_not_called()
    runner.finish_readback.assert_not_called()
    runner.collector.session.post.assert_not_called()


def test_website_completion_losing_lease_retains_receipts_for_reclaim():
    runner, state, advance = delivery('website', ['accepted'])
    post = runner.collector.post.side_effect

    def lost(path, payload):
        if path.endswith('/complete'):
            raise task_conflict(Mock(headers={}, json=lambda: {'code': 'task_lease_lost'}))
        return post(path, payload)

    runner.collector.post.side_effect = lost
    advance()
    assert 'task' not in state
    assert state['receipts'][0]['version_id'] == 'version-0'
    runner.config.whale_source_platform = 'google_search'
    runner.collector.source = 'google_web'
    advance()
    claims = [call.args[1] for call in runner.collector.post.call_args_list if call.args[0].endswith('/claim')]
    assert len(claims) == 1 and claims[0]['agent_id'] == 'agent'
    assert claims[0]['supported_platforms'] == ['google_search']
    assert sum(call.args[0].endswith('/complete') for call in runner.collector.post.call_args_list) == 1
    runner.store.finish.assert_not_called()


@pytest.mark.parametrize('route', ['direct', 'website'])
def test_single_message_preflight_413_is_terminal_and_does_not_submit(route):
    runner, state, advance = delivery(route, ['unknown'])
    refused = ProductError('middle_ingest_rejected', 'oversized', 503)
    refused.status_code = 413
    runner.collector.preflight_ingest.side_effect = refused
    with pytest.raises(ProductError) as problem:
        advance()
    assert problem.value.code == 'middle_ingest_rejected'
    assert 'delivery_retry_at' not in state
    runner.collector.session.post.assert_not_called()
