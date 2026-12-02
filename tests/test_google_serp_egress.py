from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
import threading
import time

import pytest

from realtime.discovery import GoogleBlocked
from realtime.google_serp_egress import PROBE_URL, _cache, bind_observation, verify_exit


@pytest.fixture(autouse=True)
def empty_probe_cache():
    _cache.clear()
    yield
    _cache.clear()


def client_response(payload):
    factory = MagicMock()
    client = factory.return_value.__enter__.return_value
    response = client.get.return_value.__enter__.return_value
    response.status_code = 200
    response.iter_content.return_value = [json.dumps(payload).encode()]
    return factory, client, response


def test_same_proxy_is_probed_once_and_cached_without_credentials_or_clear_ip():
    factory, client, _ = client_response({'ip': '8.8.8.8', 'country': 'US'})
    proxy = 'http://user:secret@proxy.test:1234'
    with ThreadPoolExecutor(max_workers=4) as pool:
        evidence = list(pool.map(lambda _: verify_exit(proxy, 'US', session_factory=factory), range(4)))
    assert all(record == evidence[0] for record in evidence)
    client.get.assert_called_once_with(PROBE_URL, proxies={'http': proxy, 'https': proxy},
                                       timeout=(2, 2), allow_redirects=False, stream=True)
    assert client.trust_env is False
    assert evidence[0]['egress_ref'] == hashlib.sha256(b'8.8.8.8').hexdigest()
    assert 'secret' not in str(_cache) and '8.8.8.8' not in str(evidence)
    with pytest.raises(GoogleBlocked, match='google_region_mismatch'):
        verify_exit(proxy, 'SG', session_factory=factory)
    assert client.get.call_count == 1


@pytest.mark.parametrize('payload', [dict(ip='127.0.0.1', country='US'),
                                    dict(ip='8.8.8.8', country='US-requested'),
                                    dict(country='US'), [], None])
def test_invalid_probe_never_becomes_verified_country(payload):
    factory, _, _ = client_response(payload)
    with pytest.raises(GoogleBlocked, match='serp_locale_unverified'):
        verify_exit(None, 'US', session_factory=factory)
    assert not _cache


def test_expiry_and_independent_proxy_identity_require_a_new_probe():
    factory, client, _ = client_response({'ip': '8.8.8.8', 'country': 'US'})
    verify_exit('http://proxy.test:1', 'US', session_factory=factory, clock=lambda: 0)
    verify_exit('http://proxy.test:1', 'US', session_factory=factory, clock=lambda: 3601)
    verify_exit('http://proxy.test:2', 'US', session_factory=factory, clock=lambda: 3601)
    assert client.get.call_count == 3


def test_http_redirects_and_oversized_country_responses_fail_closed():
    factory, _, response = client_response({})
    for status in (302, 429):
        response.status_code = status
        with pytest.raises(GoogleBlocked, match='serp_locale_unverified'):
            verify_exit(None, 'US', session_factory=factory)
    response.status_code = 200
    response.iter_content.return_value = [b'x' * 4097]
    with pytest.raises(GoogleBlocked, match='serp_locale_unverified'):
        verify_exit(None, 'US', session_factory=factory)


def test_binding_refuses_request_echo_instead_of_observed_search_url():
    for payload in ({'query': {'url': 'https://www.google.com/search?q=test'}},
                    {'meta': {'search_observation': {'final_url': ''}}}):
        with pytest.raises(GoogleBlocked, match='serp_locale_unverified'):
            bind_observation(payload, {'exit_country': 'US'})
    payload = {'meta': {'search_observation': {'final_url': 'https://www.google.com.hk/search'}}}
    bind_observation(payload, {'exit_country': 'US'})
    assert payload['meta']['serp_locale']['final_url'] == 'https://www.google.com.hk/search'


def test_inventory_filters_country_and_expiry_and_stops_with_runner():
    from realtime.google_serp_egress import exit_inventory, verified_proxy_keys

    pool = MagicMock()
    pool.cache.load.return_value = (None, [SimpleNamespace(key='us'), SimpleNamespace(key='jp')])
    pool.openserp_proxy_url.side_effect = lambda _, key: 'http://relay/' + key
    now = time.monotonic()
    for key, country in (('us', 'US'), ('jp', 'JP')):
        _cache[hashlib.sha256(('http://relay/' + key).encode()).hexdigest()] = (now + 3600, {'exit_country': country})
    assert verified_proxy_keys(pool, 'private', 'US') == {'us'}
    with patch('realtime.google_serp_egress.time.monotonic', return_value=now + 3601):
        assert verified_proxy_keys(pool, 'private', 'US') == set()
    entered = threading.Event()
    finished = threading.Event()

    def work(_pool, _profile, stop):
        entered.set()
        stop.wait(2)
        finished.set()

    with patch('realtime.google_serp_egress.maintain_inventory', side_effect=work):
        with exit_inventory(pool, 'private'):
            assert entered.wait(1)
        assert finished.is_set()
