from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from realtime.discovery import GoogleBlocked, SearchDiscovery, SearchResult
from realtime.live_collection import check_web_first_page, web_rate_retry_at
from realtime.proxy_pool import ProxyCache, ProxyPool, ProxyRecord


def discovery():
    instance = SearchDiscovery(proxy_profile='private', proxy_pool=Mock(), google_web_max_pages=11)
    instance.require_web_first_page = True
    instance.continue_on_page_error = True
    instance.live_web_failover = True
    instance.live_collection_stop_at = 1090
    instance.proxy_provider_attempts = 3
    instance._attempt = Mock()
    return instance


@pytest.mark.parametrize('failure', [
    GoogleBlocked('google_captcha', 429, captcha=True),
    GoogleBlocked('google_http_403', 403),
    GoogleBlocked('google_http_429', 429),
])
def test_live_first_page_recovers_before_advancing(failure):
    instance = discovery()
    result = SearchResult('https://example.org/new', 'New', ('google',))
    instance._attempt.side_effect = [failure, [result]]
    with patch('realtime.discovery.time.time', return_value=1000):
        rows = instance._discover_google_page('OpenAI', 1)
    assert rows == [result]
    assert instance._attempt.call_count == 2
    assert all(call.args == ('openserp', 'OpenAI', 1) for call in instance._attempt.call_args_list)


def test_live_failover_is_bounded_on_repeated_blocks():
    instance = discovery()
    instance._attempt.side_effect = GoogleBlocked('google_captcha', 429, captcha=True)
    with patch('realtime.discovery.time.time', return_value=1000):
        results, errors = instance.discover('OpenAI', 11)
    assert results == []
    assert instance._attempt.call_count == 3
    assert errors == ['page 1: google web google_captcha']


@pytest.mark.parametrize('failure', [
    GoogleBlocked('google_http_429', 429, retry_after=1120),
    GoogleBlocked('openserp_unavailable', 503),
    GoogleBlocked('google_web_circuit_open'),
    GoogleBlocked('google_region_mismatch'),
])
def test_live_failover_does_not_bypass_source_wait_or_contract_errors(failure):
    instance = discovery()
    instance._attempt.side_effect = failure
    with patch('realtime.discovery.time.time', return_value=1000):
        with pytest.raises(GoogleBlocked) as raised:
            instance._discover_google_page('OpenAI', 1)
    assert raised.value.reason == failure.reason
    assert instance._attempt.call_count == 1


@pytest.mark.parametrize('reason', ['google_captcha', 'google_http_429', 'openserp_proxy_timeout'])
def test_live_failover_leaves_delivery_time_and_does_not_extend_deadline(reason):
    instance = discovery()
    instance.live_collection_stop_at = 1004
    instance._attempt.side_effect = GoogleBlocked(reason)
    with patch('realtime.discovery.time.time', return_value=1000):
        with pytest.raises(GoogleBlocked):
            instance._discover_google_page('OpenAI', 1)
    assert instance._attempt.call_count == 1
    assert instance.live_collection_stop_at == 1004


def test_recovered_first_page_retains_failure_evidence_without_rejecting_success():
    failed = dict(page=1, classification='captcha', http_status=429, error_code='google_captcha')
    succeeded = dict(page=1, classification='results', http_status=200, error_code=None)
    check_web_first_page([failed, succeeded], ('page 1: google web google_captcha',), before_delivery=True)


def test_recovered_rate_limited_page_does_not_cool_the_successful_task():
    limited = dict(page=1, classification='error', http_status=429, error_code='google_http_429',
                   completed_at=datetime.fromtimestamp(1000, timezone.utc), response={})
    succeeded = dict(page=1, classification='results', http_status=200, error_code=None,
                    completed_at=datetime.fromtimestamp(1005, timezone.utc), response={})
    assert web_rate_retry_at([limited, succeeded]) is None
    assert web_rate_retry_at([limited]) == 1120


def test_real_selection_uses_a_distinct_host_and_keeps_failed_observation(tmp_path):
    records = [ProxyRecord('192.0.2.1', 8080, 'http'), ProxyRecord('192.0.2.1', 1080, 'socks5'),
               ProxyRecord('192.0.2.2', 8080, 'http')]
    config = SimpleNamespace(proxy_cache_dir=Path(tmp_path), proxy_sort='quality',
                             proxy_selection_window=10, proxy_sticky_seconds=0,
                             proxy_username='', proxy_password='')
    ProxyCache(tmp_path).publish('private', records, None)
    pool = ProxyPool(config)
    pool.mark_success(records[0].key, 'www.google.com')
    instance = SearchDiscovery(proxy_profile='private', proxy_pool=pool)
    instance.live_web_failover = True
    instance.live_collection_stop_at = 1090
    instance.require_web_first_page = True
    instance.serp_response_recorder = Mock()
    instance.source_result_recorder = Mock()
    instance.transport = Mock(last_evidence={}, last_serp_response={}, require_locale_evidence=False)
    instance.transport.fetch = Mock(side_effect=[
        GoogleBlocked('google_captcha', 429, captcha=True),
        [SearchResult('https://example.org/new', 'New', ('google',))],
    ])
    with patch.object(ProxyRecord, 'fresh', return_value=True), \
         patch('realtime.discovery.time.time', return_value=1000), \
         patch.object(instance, '_reserve_source'):
        results = instance._discover_google_page('OpenAI', 1)
    assert results[0].url == 'https://example.org/new'
    keys = [call.kwargs['proxy_key'] for call in instance.transport.fetch.call_args_list]
    assert keys == [records[0].key, records[2].key]
    assert [call.kwargs['classification'] for call in instance.serp_response_recorder.call_args_list] == [
        'captcha', 'results']
    assert all(call.kwargs['shared_exit'] is False for call in instance.source_result_recorder.call_args_list)
    assert not hasattr(instance._thread_state, 'live_web_attempted_hosts')


def test_recent_successes_are_loaded_using_stable_provider_hashes(tmp_path):
    from realtime.live_web_failover import prefer_recent_successes

    instance = discovery()
    instance.proxy_pool.google_retry_candidates.return_value = {'192.0.2.1:8080/http': 'host'}
    store = Mock()
    connection = store.connect.return_value.__enter__ = Mock(return_value=Mock())
    store.connect.return_value.__exit__ = Mock(return_value=False)
    digest = instance._proxy_hash('openserp', '192.0.2.1:8080/http')
    connection.return_value.execute.return_value.fetchall.return_value = [{'proxy_key_hash': digest, 'valid_for': 300}]
    prefer_recent_successes(instance, store)
    instance.proxy_pool.mark_success.assert_called_once_with('192.0.2.1:8080/http', 'www.google.com', valid_for=300)


def test_explicit_rate_limit_hint_is_retained_even_with_later_success():
    rows = [dict(page=1, classification='error', http_status=429,
                 completed_at=datetime.fromtimestamp(1000, timezone.utc),
                 response={'web_rate_limit': {'retry_at': 1300}}),
            dict(page=1, classification='results', http_status=200,
                 completed_at=datetime.fromtimestamp(1005, timezone.utc), response={})]
    assert web_rate_retry_at(rows) == 1300


def test_later_first_page_failure_is_not_hidden_by_earlier_success():
    from realtime.product import ProductError

    rows = [dict(page=1, classification='results', http_status=200),
            dict(page=1, classification='captcha', http_status=429, error_code='google_captcha')]
    with pytest.raises(ProductError) as failure:
        check_web_first_page(rows, (), before_delivery=True)
    assert failure.value.code == 'serp_page1_blocked'


def test_expired_success_does_not_keep_an_exit_permanently_preferred(tmp_path):
    records = [ProxyRecord('192.0.2.1', 8080, 'http'), ProxyRecord('192.0.2.2', 8080, 'http')]
    ProxyCache(tmp_path).publish('private', records, None)
    config = SimpleNamespace(proxy_cache_dir=Path(tmp_path), proxy_sort='quality',
                             proxy_selection_window=10, proxy_sticky_seconds=0,
                             proxy_username='', proxy_password='')
    pool = ProxyPool(config)
    with patch.object(ProxyRecord, 'fresh', return_value=True), \
         patch('realtime.proxy_pool.time.monotonic', return_value=1000):
        pool.mark_success(records[0].key, 'www.google.com', valid_for=10)
        assert pool.choose('private', 'www.google.com', full_pool=True)[1] == records[0].key
    with patch.object(ProxyRecord, 'fresh', return_value=True), \
         patch('realtime.proxy_pool.time.monotonic', return_value=1011):
        assert pool.choose('private', 'www.google.com', full_pool=True)[1] == records[1].key


def test_worker_enables_live_recovery_only_inside_the_original_deadline():
    from realtime.config import Config
    from realtime.serp_worker import run_serp_campaign

    worker = Mock(require_web_first_page=False)
    worker.discover_many.return_value = ([], [])
    store, serp = Mock(), Mock()
    store.campaign.return_value = dict(id='campaign', status='active', query='OpenAI', sources=['google_web'],
                                      aliases=[], proxy_profile='private',
                                      serp_options={'customer_private': True, 'web_pages': 11})
    store.whale_task_for_campaign.return_value = None
    with patch('realtime.serp_worker.make_discovery', return_value=worker), \
         patch('realtime.live_web_failover.prefer_recent_successes') as seed:
        run_serp_campaign('campaign', Config(), store, serp, collection_stop_at=1090)
    assert worker.live_web_failover is True
    assert worker.live_collection_stop_at == 1090
    assert worker.query_concurrency == 1
    assert worker.require_web_first_page is True
    assert worker.serp_attempt_recorder is store.record_google_serp_attempt
    seed.assert_called_once_with(worker, store)
