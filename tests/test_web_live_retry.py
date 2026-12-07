from unittest.mock import Mock, patch
from datetime import datetime, timezone

import pytest

from realtime.live_collection import WebRateWait, needs_collection, recover_web_pages, retry_after_timestamp, web_rate_retry_at, web_rate_retry_time
from realtime.discovery import GoogleBlocked, SearchDiscovery
from realtime.live_collection import check_collection
from realtime.product import ProductError


def observation(page, urls=(), status=200):
    return dict(page=page, http_status=status, classification='results' if status == 200 else 'error',
                response={'organic_results': [{'link': url} for url in urls]})


def recover(rows, run, *, remaining=300, errors=(), page_size=20):
    state = {}
    with patch('realtime.live_collection.time.sleep') as wait:
        recover_web_pages(rows, errors, spec={'google_pages': 4, 'max_items': 100, 'page_size': page_size},
                          state=state, save=Mock(), run=run, read=lambda: list(rows),
                          can_start=lambda: True, remaining=lambda: remaining)
    return state, wait


@pytest.mark.parametrize('first_page', [
    [],
    [GoogleBlocked('google_captcha', 429, captcha=True)],
])
def test_live_discovery_stops_before_fetching_page_two(first_page):
    discovery = SearchDiscovery(google_web_max_pages=11)
    discovery.require_web_first_page = True
    discovery.continue_on_page_error = True
    discovery._attempt = Mock(side_effect=first_page or [[]])

    results, errors = discovery.discover('battery', 11)

    assert results == []
    discovery._attempt.assert_called_once_with('openserp', 'battery', 1)
    with pytest.raises(ProductError) as failure:
        check_collection('google_web', [observation(2, ['https://example.org/second'])], errors, 11)
    assert failure.value.code == 'serp_page1_blocked'


def test_successful_first_page_allows_later_pages_with_their_own_scope():
    rows = [observation(1, ['https://example.org/first']),
            observation(2, ['https://example.org/second'])]
    assert check_collection('google_web', rows, (), 11, deliver_saved=True) == rows


def test_new_links_allow_up_to_ten_recovery_rounds():
    rows = [observation(1, ['https://example.org/initial']), observation(2, status=403),
            observation(3, status=404), {**observation(4, status=429), 'classification': 'captcha'}]

    def run(**kwargs):
        assert kwargs['skip_web_pages'] == {2, 3, 4}
        assert kwargs['refresh_web_pages'] == {1}
        rows.append(observation(1, [f'https://example.org/{len(rows)}']))
        return ()

    state, wait = recover(rows, run)
    assert state['web_recovery_rounds'] == wait.call_count == 10
    assert state['web_recovery_stop_reason'] == 'round_limit'


def test_duplicate_links_stop_recovery_after_two_stalled_rounds():
    row = observation(1, ['https://example.org/same'])
    rows = [row]

    def run(**kwargs):
        rows.append(row)
        return ()

    state, _ = recover(rows, run)
    assert state['web_recovery_rounds'] == 2
    assert state['web_recovery_stop_reason'] == 'no_new_links'


def test_page_that_yielded_new_links_can_be_refreshed_after_reaching_page_size():
    first = observation(1, [f'https://example.org/{i}' for i in range(4)])
    second = observation(1, [f'https://example.org/{i}' for i in range(4, 11)])
    rows = [first, second] + [observation(page, status=403) for page in (2, 3, 4)]

    def run(**kwargs):
        assert kwargs['skip_web_pages'] == {2, 3, 4}
        assert kwargs['refresh_web_pages'] == {1}
        if len(rows) == 5:
            rows.append(observation(1, ['https://example.org/new']))
        return ()

    mocked_run = Mock(side_effect=run)
    state, _ = recover(rows, mocked_run, page_size=10)
    assert state['web_recovery_rounds'] == 3
    assert state['web_recovery_stop_reason'] == 'no_new_links'


def test_recovery_leaves_time_for_delivery():
    run = Mock()
    state, wait = recover([observation(1, ['https://example.org/initial'])], run, remaining=5)
    run.assert_not_called()
    wait.assert_not_called()
    assert state['web_recovery_stop_reason'] == 'delivery_reserve'


def test_web_coverage_resumes_unvisited_pages_after_filling_result_quota():
    rows = [observation(1, ['https://example.org/result'])]
    def run(**kwargs):
        assert kwargs['skip_web_pages'] == {1}
        assert kwargs['refresh_web_pages'] == set()
        rows.extend(observation(page) for page in (2, 3, 4))
        return ()
    mock_run = Mock(side_effect=run)
    with patch('realtime.live_collection.time.sleep'):
        recover_web_pages(rows, (), spec={'google_pages':4, 'max_items':1, 'page_size':10},
                          state={}, save=Mock(), run=mock_run, read=lambda: list(rows),
                          can_start=lambda: True, remaining=lambda: 300, prioritize_coverage=True)
    mock_run.assert_called_once()


def test_transient_wait_preserves_coverage_after_filling_result_quota():
    from realtime.live_collection import wait_for_web_capacity
    from realtime.product import ProductError

    with pytest.raises(ProductError) as exc:
        wait_for_web_capacity(('page 2: google web google_web_rate_wait',), state={}, count=10,
                              requested=10, remaining=90, coverage_pending=True)
    assert exc.value.code == 'google_web_rate_wait'


def test_upstream_rate_limit_waits_then_visits_untried_pages_first():
    run = Mock()
    limited = {**observation(2, status=429), 'completed_at': datetime.fromtimestamp(1000, timezone.utc),
               'response': {'web_rate_limit': {'retry_at': 1240}}}
    rows = [observation(1, ['https://example.org/initial']), limited,
            {**observation(3, status=429), 'classification': 'captcha'}]
    assert not needs_collection('google_web', rows, 4)
    with patch('realtime.live_collection.time.time', return_value=1100):
        with pytest.raises(WebRateWait) as failure:
            recover(rows, run, errors=('page 2: google web google_http_429',))
        assert failure.value.retry_at == 1240
        run.assert_not_called()
        state, _ = recover(rows, run, remaining=169)
    assert state['web_recovery_stop_reason'] == 'upstream_rate_limited'
    run.assert_not_called()
    with patch('realtime.live_collection.time.time', return_value=1240):
        run.return_value = ()
        recover(rows, run)
    assert run.call_args_list[0].kwargs['skip_web_pages'] == {1, 2, 3}


def test_retry_after_parses_seconds_and_http_date():
    assert retry_after_timestamp('240', 1000) == 1240
    assert retry_after_timestamp('Thu, 01 Jan 1970 00:20:40 GMT', 1000) == 1240
    assert retry_after_timestamp('invalid', 1000) is None


def test_repeated_rate_limits_extend_cooldown_without_counting_captcha():
    first = {**observation(2, status=429), 'completed_at': datetime.fromtimestamp(1000, timezone.utc)}
    second = {**first, 'page': 4, 'completed_at': datetime.fromtimestamp(1120, timezone.utc)}
    captcha = {**second, 'page': 3, 'classification': 'captcha'}
    assert web_rate_retry_at([first, captcha]) == 1120
    assert web_rate_retry_at([first, captcha, second]) == 1360


@pytest.mark.parametrize('hint', [None, True, '1600', float('nan'), float('inf'), -float('inf')])
def test_shared_rate_cooldown_ignores_invalid_retry_hints(hint):
    assert web_rate_retry_time(1000, 1, hint) == 1120


@pytest.mark.parametrize('rate_limits,expected', [(1, 1120), (2, 1240), (3, 1480), (10, 1480)])
def test_shared_rate_cooldown_is_bounded_and_preserves_longer_hint(rate_limits, expected):
    assert web_rate_retry_time(1000, rate_limits, 1010) == expected
    assert web_rate_retry_time(1000, rate_limits, 1600) == 1600


def test_initial_pass_respects_rate_limit_after_other_request_finishes():
    limited = {**observation(1, status=429), 'completed_at': datetime.fromtimestamp(1000, timezone.utc)}
    success = {**observation(2, ['https://example.org/result']),
               'completed_at': datetime.fromtimestamp(1001, timezone.utc)}
    with patch('realtime.live_collection.time.time', return_value=1100):
        assert not needs_collection('google_web', [limited, success], 4)
    with patch('realtime.live_collection.time.time', return_value=1120):
        assert needs_collection('google_web', [limited, success], 4)


def test_shorter_rate_limit_hint_does_not_shorten_outstanding_wait():
    first = {**observation(1, status=429), 'completed_at': datetime.fromtimestamp(1000, timezone.utc),
             'response': {'web_rate_limit': {'retry_at': 1600}}}
    second = {**observation(2, status=429), 'completed_at': datetime.fromtimestamp(1050, timezone.utc),
              'response': {'web_rate_limit': {'retry_at': 1080}}}
    assert web_rate_retry_at([first, second]) == 1600


def test_direct_wait_preserves_task_and_pulses_lease_without_searching():
    from realtime.middle_direct import DirectTasks

    runner = DirectTasks.__new__(DirectTasks)
    runner.platform = 'google_search'
    runner.pulse, runner.save = Mock(), Mock()
    runner.collect = Mock(side_effect=WebRateWait(1300))
    state = {'task': {'id': 'ctask_web', 'payload': {'deadline_at': '1970-01-01T00:30:00Z'}}}
    with patch('realtime.middle_direct.time.time', return_value=1100):
        runner.advance(state)
        runner.advance(state)
    runner.collect.assert_called_once()
    assert runner.pulse.call_count == 2
    assert state['web_rate_waits'] == 1 and state['web_rate_retry_at'] == 1300
    assert 'messages' not in state
