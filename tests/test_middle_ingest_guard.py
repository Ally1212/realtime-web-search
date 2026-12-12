from unittest.mock import Mock, patch

import pytest

from realtime.middle_ingest_guard import IngestGuard
from realtime.product import ProductError


def response(data, status=200):
    return Mock(status_code=status, headers={}, json=Mock(return_value=data))


def admission(ingest_class='normal', *, available=True, accepting=True):
    return dict(**{'class': ingest_class}, admission=dict(available=available, accepting=accepting))


def test_preflight_checks_identical_messages_and_class_without_following_redirects():
    guard, session = IngestGuard(), Mock()
    session.get.return_value = response(admission())
    session.post.return_value = response({'valid': True})
    messages = [{'source': {'source_record_key': 'original', 'received_at': '2026-12-07T00:00:00Z'}}]
    guard.check(session, 'https://middle.test', 'fixture-key', messages, 'normal')
    assert session.post.call_args.kwargs['json'] is messages
    assert session.post.call_args.kwargs['headers']['X-Ingest-Class'] == 'normal'
    assert session.get.call_args.kwargs['allow_redirects'] is False
    assert session.post.call_args.kwargs['allow_redirects'] is False


@pytest.mark.parametrize('available,accepting', [(False, False), (False, True), (True, False)])
def test_backpressure_or_unknown_monitoring_prevents_submission(available, accepting):
    guard, session = IngestGuard(), Mock()
    session.get.return_value = response(admission(available=available, accepting=accepting))
    with pytest.raises(ProductError) as error:
        guard.check(session, 'https://middle.test', 'fixture-key', [{}], 'normal')
    assert error.value.code == 'middle_ingest_backpressure'
    session.post.assert_not_called()


def test_backlog_cache_is_class_isolated_and_obeys_five_second_minimum():
    guard, session = IngestGuard(), Mock()
    session.get.side_effect = [response(admission()), response(admission('realtime')), response(admission())]
    session.post.return_value = response({'valid': True})
    with patch('realtime.middle_ingest_guard.time.monotonic', return_value=100):
        guard.check(session, 'https://middle.test', 'fixture-key', [{}], 'normal')
        guard.check(session, 'https://middle.test', 'fixture-key', [{}], 'normal')
        guard.check(session, 'https://middle.test', 'fixture-key', [{}], 'realtime')
    assert session.get.call_count == 2
    with patch('realtime.middle_ingest_guard.time.monotonic', return_value=105):
        guard.check(session, 'https://middle.test', 'fixture-key', [{}], 'normal')
    assert session.get.call_count == 3


def test_http_200_invalid_batch_never_reaches_bulk():
    guard, session = IngestGuard(), Mock()
    session.get.return_value = response(admission())
    session.post.return_value = response({'valid': False, 'results': [{'index': 0, 'code': 'invalid_message'}]})
    with pytest.raises(ProductError) as error:
        guard.check(session, 'https://middle.test', 'fixture-key', [{}], 'normal')
    assert error.value.code == 'middle_ingest_rejected'
    assert all(not call.args[0].endswith('/bulk') for call in session.post.call_args_list)


def test_unavailable_backlog_does_not_trigger_fast_polling():
    guard, session = IngestGuard(), Mock()
    session.get.return_value = response({}, 503)
    with patch('realtime.middle_ingest_guard.time.monotonic', return_value=100):
        for attempt in range(2):
            with pytest.raises(ProductError):
                guard.check(session, 'https://middle.test', 'fixture-key', [{}], 'normal')
    session.get.assert_called_once()
    session.post.assert_not_called()


@pytest.mark.parametrize('failure', ['backlog', 'validation'])
def test_retry_after_keeps_other_workers_out_of_only_the_affected_class(failure):
    guard, session = IngestGuard(), Mock()
    busy = response({}, 429)
    busy.headers['Retry-After'] = '45'
    normal = response(admission())
    session.get.side_effect = [busy if failure == 'backlog' else normal, response(admission('realtime')), normal]
    valid = response({'valid': True})
    session.post.side_effect = [busy, valid, valid] if failure == 'validation' else [valid, valid]
    with patch('realtime.middle_ingest_guard.time.monotonic', return_value=100) as clock:
        with pytest.raises(ProductError):
            guard.check(session, 'https://middle.test', 'fixture-key', [{}], 'normal')
        clock.return_value = 110
        with pytest.raises(ProductError) as error:
            guard.check(session, 'https://middle.test', 'fixture-key', [{}], 'normal')
        assert error.value.code == 'middle_ingest_backpressure'
        assert error.value.retry_after >= 35
        assert session.get.call_count == 1
        guard.check(session, 'https://middle.test', 'fixture-key', [{}], 'realtime')
        clock.return_value = 151
        guard.check(session, 'https://middle.test', 'fixture-key', [{}], 'normal')
    assert session.get.call_count == 3


def test_rejection_preserves_safe_indices_codes_and_fields_without_echoing_values():
    guard, session = IngestGuard(), Mock()
    session.get.return_value = response(admission())
    session.post.return_value = response(dict(valid=False, results=[dict(index=2, valid=False,
        code='validation_failed', violations=[dict(code='required', field='content.title',
        message='secret-value')])]))
    with pytest.raises(ProductError) as error:
        guard.check(session, 'https://middle.test', 'fixture-key', [{}], 'normal')
    assert 'validation_failed' in str(error.value)
    assert 'content.title' in str(error.value)
    assert '"index": 2' in str(error.value)
    assert 'secret-value' not in str(error.value)
    assert 'fixture-key' not in str(error.value)


def test_http_retry_after_is_numeric_for_the_maps_persistent_scheduler():
    from datetime import timedelta
    reply = response({}, 503)
    reply.headers['Retry-After'] = '13'
    with pytest.raises(ProductError) as error:
        IngestGuard.response(reply)
    assert timedelta(seconds=error.value.retry_after).total_seconds() >= 13


def test_website_worker_copies_share_the_same_collector_admission_cache():
    import copy
    from realtime.config import Config
    from realtime.middle_ingest import WhaleLinkClient
    client = WhaleLinkClient(Config(whale_collector_api_key='fixture-only'))
    first, second = copy.copy(client), copy.copy(client)
    assert first._ingest_guard is client._ingest_guard
    assert second._ingest_guard is client._ingest_guard
    for worker in (first, second):
        worker.session = Mock()
        worker.session.get.return_value = response(admission())
        worker.session.post.return_value = response({'valid': True})
    with patch('realtime.middle_ingest_guard.time.monotonic', return_value=100):
        first.preflight_ingest([{}], ingest_class='normal')
        second.preflight_ingest([{}], ingest_class='normal')
    first.session.get.assert_called_once()
    second.session.get.assert_not_called()
