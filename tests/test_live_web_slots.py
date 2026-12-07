import threading
import time
from unittest.mock import MagicMock, Mock, patch

import pytest

from realtime.discovery import GoogleBlocked, SearchDiscovery, SearchResult


def discovery():
    instance = SearchDiscovery(proxy_profile='direct')
    instance._reserve_source = Mock()
    instance.transport = Mock(last_evidence={}, last_serp_response={})
    instance.transport.fetch.return_value = [SearchResult('https://example.org/saved', 'Saved', ('google_web',))]
    instance.serp_response_recorder = Mock()
    instance.source_result_recorder = Mock()
    return instance


@pytest.mark.parametrize('private_proxy', [False, True])
def test_live_slot_contention_stops_at_collection_deadline_without_a_network_attempt(private_proxy):
    instance = discovery()
    if private_proxy:
        instance.proxy_profile = 'private'
        instance.proxy_pool = Mock()
        instance._select_proxy = Mock(return_value=('http://fixture-relay', 'fixture-exit'))
    limiter = threading.BoundedSemaphore(1)
    limiter.acquire()
    instance.global_limiter = limiter
    instance.live_collection_stop_at = time.time() + 0.2
    completed = threading.Event()
    failures = []

    def attempt():
        try:
            instance._attempt('openserp', 'battery', 2)
        except GoogleBlocked as error:
            failures.append(error.reason)
        finally:
            completed.set()

    worker = threading.Thread(target=attempt, daemon=True)
    worker.start()
    try:
        assert completed.wait(2), 'Waiting for a shared slot consumed the delivery reserve'
        assert failures == ['search_deadline_exceeded']
        instance.transport.fetch.assert_not_called()
        instance.serp_response_recorder.assert_not_called()
        instance.source_result_recorder.assert_not_called()
        if private_proxy:
            instance.proxy_pool.defer.assert_not_called()
            instance.proxy_pool.mark_success.assert_not_called()
        assert not limiter.acquire(blocking=False)
    finally:
        limiter.release()
        worker.join(timeout=2)
    assert not worker.is_alive()


def test_live_slot_is_rechecked_after_acquisition_and_released_if_expired():
    instance = discovery()
    instance.live_collection_stop_at = 1100
    clock = [1000]
    limiter = Mock()

    def acquire(**options):
        clock[0] = 1100
        return True

    limiter.acquire.side_effect = acquire
    limiter.__enter__ = Mock(side_effect=lambda: acquire())
    limiter.__exit__ = Mock()
    instance.global_limiter = limiter
    with patch('realtime.discovery.time.time', side_effect=lambda: clock[0]):
        with pytest.raises(GoogleBlocked, match='^search_deadline_exceeded$'):
            instance._attempt('openserp', 'battery', 2)
    limiter.release.assert_called_once()
    instance.transport.fetch.assert_not_called()
    instance.serp_response_recorder.assert_not_called()


@pytest.mark.parametrize('failed', [False, True])
@pytest.mark.parametrize('live', [False, True])
def test_request_slot_is_released_after_transport_success_or_failure(failed, live):
    instance = discovery()
    limiter = threading.BoundedSemaphore(1)
    instance.global_limiter = limiter
    if live:
        instance.live_collection_stop_at = time.time() + 60
    if failed:
        instance.transport.fetch.side_effect = GoogleBlocked('google_timeout')
        with pytest.raises(GoogleBlocked, match='^google_timeout$'):
            instance._attempt('openserp', 'battery', 1)
    else:
        assert instance._attempt('openserp', 'battery', 1)[0].url == 'https://example.org/saved'
    assert limiter.acquire(blocking=False)
    limiter.release()
    instance.serp_response_recorder.assert_called_once()


def test_live_slot_wait_stops_when_the_campaign_is_cancelled():
    instance = discovery()
    instance.live_collection_stop_at = 1100
    active = [True]
    instance.should_continue = lambda: active[0]
    limiter = Mock()

    def acquire(**options):
        active[0] = False
        return False

    limiter.acquire.side_effect = acquire
    instance.global_limiter = limiter
    with patch('realtime.discovery.time.time', return_value=1000):
        with pytest.raises(GoogleBlocked, match='^campaign_inactive$'):
            instance._attempt('openserp', 'battery', 2)
    limiter.acquire.assert_called_once()
    limiter.release.assert_not_called()
    instance.transport.fetch.assert_not_called()


def test_cancellation_after_slot_acquisition_releases_the_slot():
    instance = discovery()
    instance.live_collection_stop_at = 1100
    active = [True]
    instance.should_continue = lambda: active[0]
    limiter = Mock()

    def acquire(**options):
        active[0] = False
        return True

    limiter.acquire.side_effect = acquire
    instance.global_limiter = limiter
    with patch('realtime.discovery.time.time', return_value=1000):
        with pytest.raises(GoogleBlocked, match='^campaign_inactive$'):
            instance._attempt('openserp', 'battery', 2)
    limiter.release.assert_called_once()
    instance.transport.fetch.assert_not_called()


def test_backwards_wall_clock_does_not_extend_the_slot_wait():
    instance = discovery()
    instance.live_collection_stop_at = 1100
    wall_clock, monotonic_clock = [1000], [0]
    limiter = Mock()

    def acquire(**options):
        wall_clock[0] = 900
        monotonic_clock[0] = 100
        return False

    limiter.acquire.side_effect = acquire
    instance.global_limiter = limiter
    with patch('realtime.discovery.time.time', side_effect=lambda: wall_clock[0]), \
            patch('realtime.discovery.time.monotonic', side_effect=lambda: monotonic_clock[0]):
        with pytest.raises(GoogleBlocked, match='^search_deadline_exceeded$'):
            instance._attempt('openserp', 'battery', 2)
    limiter.acquire.assert_called_once()
    limiter.release.assert_not_called()
    instance.transport.fetch.assert_not_called()


def test_direct_collection_delivers_saved_first_page_when_next_page_expires_in_the_slot_queue():
    from realtime.config import Config
    from realtime.middle_direct import DirectTasks

    runner = DirectTasks.__new__(DirectTasks)
    runner.platform, runner.source = 'google_search', 'google_web'
    runner.config = Config()
    runner.base = MagicMock()
    runner.save = Mock()
    runner.collector = Mock(agent_id='fixture-agent')
    rows = [dict(request_id='saved-request', page=1, classification='results', http_status=200,
                 response=dict(organic_results=[dict(link='https://example.org/saved')]))]
    runner.base.connect.return_value.__enter__.return_value.execute.return_value.fetchall.return_value = rows
    state = dict(campaign_id='fixture-campaign', task=dict(id='fixture-task', payload=dict(
        query='battery', live_query_id='lq_fixture', deadline_at='1970-01-01T00:18:20Z')))
    clock = [1000]
    instance = discovery()
    instance.global_limiter = Mock()
    instance.continue_on_page_error = True
    instance.pause_on_proxy_unavailable = True

    def acquire(**options):
        clock[0] = instance.live_collection_stop_at
        return False

    instance.global_limiter.acquire.side_effect = acquire

    def collect(campaign, config, **options):
        instance.live_collection_stop_at = options['collection_stop_at']
        instance.completed_web_pages = options.get('skip_web_pages', ())
        instance.should_continue = options['should_continue']
        return instance.discover('battery', 11)[1]

    with patch('realtime.discovery.time.time', side_effect=lambda: clock[0]), \
            patch('realtime.middle_direct.task_spec', return_value=dict(keywords=['battery'],
                sources=['google_web'], options={}, google_pages=11, max_items=10, page_size=10)), \
            patch('realtime.serp_worker.run_serp_campaign', side_effect=collect) as run, \
            patch('realtime.customer_data.project', side_effect=lambda raw: dict(page=raw['page'], occurrences=[])), \
            patch('realtime.middle_direct.link_message', return_value=('key', dict(discovery={}))), \
            patch('realtime.middle_live_runtime.bind_live_observation',
                side_effect=lambda message, **options: dict(message, record=options['record'])):
        messages = runner.collect(state)
    assert len(messages) == 1
    coverage = messages[0]['record']['collection_coverage']
    assert coverage['successful_pages'] == [1]
    assert coverage['missing_pages'] == list(range(2, 12))
    assert coverage['deadline_exceeded'] is True
    assert coverage['scope_complete'] is False
    assert state['web_partial'] is True
    assert state['collection_deadline_at'] == 1075
    assert state['web_hard_deadline_at'] == 1100
    instance.transport.fetch.assert_not_called()
    instance.serp_response_recorder.assert_not_called()
    run.assert_called_once()
