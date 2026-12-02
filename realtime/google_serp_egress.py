"""Bounded country probe over the exact search proxy; no query or credentials are sent as data."""
from datetime import datetime, timezone
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from functools import lru_cache
import hashlib
import ipaddress
import json
import re
import threading
import time

import requests

from .discovery import GoogleBlocked

PROBE_URL = 'https://api.country.is/'
CACHE_SECONDS = 3600
_cache = {}


@lru_cache(maxsize=1024)
def _probe_lock(key):
    return threading.Lock()


def verify_exit(proxy_url, region, *, session_factory=requests.Session, clock=time.monotonic):
    key = hashlib.sha256((proxy_url or 'direct').encode()).hexdigest()
    with _probe_lock(key):
        cached = _cache.get(key)
        if cached is not None and clock() < cached[0]:
            evidence = dict(cached[1])
        else:
            try:
                with session_factory() as client:
                    client.trust_env = False
                    proxies = {'http': proxy_url, 'https': proxy_url} if proxy_url else {}
                    with client.get(PROBE_URL, proxies=proxies, timeout=(2, 2),
                                    allow_redirects=False, stream=True) as response:
                        if response.status_code != 200:
                            raise ValueError('country probe failed')
                        content = bytearray()
                        for chunk in response.iter_content(1024):
                            content.extend(chunk)
                            if len(content) > 4096:
                                raise ValueError('country probe exceeded byte limit')
                        payload = json.loads(content)
                    address = ipaddress.ip_address(payload['ip'])
                    country = payload['country']
                    if not address.is_global or not isinstance(country, str) or not re.fullmatch('[A-Z]{2}', country):
                        raise ValueError('invalid country observation')
                    evidence = dict(exit_country=country, verification_method='provider_exit_probe',
                                    exit_verified_at=datetime.now(timezone.utc).isoformat(),
                                    egress_ref=hashlib.sha256(address.compressed.encode()).hexdigest(),
                                    verification_source=PROBE_URL)
                    _cache[key] = (clock() + CACHE_SECONDS, evidence)
                    if len(_cache) > 1024:
                        oldest = min(list(_cache), key=lambda entry: _cache.get(entry, (float('inf'),))[0])
                        _cache.pop(oldest, None)
            except (OSError, requests.RequestException, ValueError, TypeError, KeyError):
                raise GoogleBlocked('serp_locale_unverified') from None
    if region is not None and evidence['exit_country'] != region:
        raise GoogleBlocked('google_region_mismatch')
    return dict(evidence)


def verified_proxy_keys(pool, profile, region):
    _, records = pool.cache.load(profile)
    keys = set()
    clock = time.monotonic()
    for record in records:
        relay = pool.openserp_proxy_url(profile, record.key)
        if relay:
            cached = _cache.get(hashlib.sha256(relay.encode()).hexdigest())
            if cached and clock < cached[0] and cached[1]['exit_country'] == region:
                keys.add(record.key)
    return keys


def maintain_inventory(pool, profile, stop):
    def probe(record):
        if stop.is_set():
            return
        relay = pool.openserp_proxy_url(profile, record.key)
        if relay:
            try:
                verify_exit(relay, None)
            except GoogleBlocked:
                pass

    with ThreadPoolExecutor(max_workers=6, thread_name_prefix='serp-exit-probe') as workers:
        while not stop.is_set():
            try:
                _, records = pool.cache.load(profile)
                list(workers.map(probe, records))
            except OSError:
                pass
            if stop.wait(3300):
                return


@contextmanager
def exit_inventory(pool, profile):
    stop = threading.Event()
    thread = threading.Thread(target=maintain_inventory, args=(pool, profile, stop),
                              daemon=True, name='serp-exit-inventory')
    thread.start()
    try:
        yield
    finally:
        stop.set()
        thread.join(timeout=6)


def bind_observation(payload, exit_evidence):
    try:
        final_url = payload['meta']['search_observation']['final_url']
        if not isinstance(final_url, str) or not final_url:
            raise ValueError()
        payload['meta']['serp_locale'] = dict(exit_evidence, version='google-serp-locale-1', final_url=final_url)
    except (KeyError, TypeError, ValueError):
        raise GoogleBlocked('serp_locale_unverified') from None
