from __future__ import annotations

import base64
import concurrent.futures
from contextlib import nullcontext
import hashlib
import re
import json
import threading
import time
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import Any, Callable
from urllib.parse import parse_qs, quote, urlsplit
from xml.etree import ElementTree

import requests
from bs4 import BeautifulSoup

from .proxy_pool import ProxyPool, request_with_failover
from .discovery_audit import DiscoveryAudit


_DISCOVERY_LIMITERS: dict[int, threading.BoundedSemaphore] = {}
_DISCOVERY_LIMITERS_LOCK = threading.Lock()
_OPENSERP_PROXY_PROTOCOLS = frozenset({'http', 'socks5'})


def _discovery_limiter(limit: int) -> threading.BoundedSemaphore:
    bounded = max(1, limit)
    with _DISCOVERY_LIMITERS_LOCK:
        return _DISCOVERY_LIMITERS.setdefault(bounded, threading.BoundedSemaphore(bounded))


@dataclass(frozen=True)
class SearchResult:
    url: str
    title: str
    engines: tuple[str, ...]
    serp_fields: dict[str, Any] = field(default_factory=dict, compare=False)


class GoogleBlocked(RuntimeError):
    def __init__(self, reason: str, status: int | None = None, *, captcha: bool = False,
                 retry_after: float | None = None):
        super().__init__(reason)
        self.reason = reason
        self.status = status
        self.captcha = captcha
        self.retry_after = retry_after


class ProviderCooldownRegistry:
    """Process-wide provider cooldowns shared by thread-local discovery clients."""

    def __init__(self):
        self._deadlines: dict[str, float] = {}
        self._lock = threading.Lock()

    def cooling(self, provider: str) -> bool:
        with self._lock:
            return self._deadlines.get(provider, 0.0) > time.monotonic()

    def cool(self, provider: str, seconds: int | float) -> None:
        deadline = time.monotonic() + max(1.0, float(seconds))
        with self._lock:
            self._deadlines[provider] = max(deadline, self._deadlines.get(provider, 0.0))


MAX_FEED_BYTES = 5_000_000

_NEWS_RESOLUTION_PENDING: set[str] = set()
_NEWS_RESOLUTION_LOCK = threading.Lock()
_NEWS_RESOLUTION_LIMIT = 32
_NEWS_RESOLUTION_WORKERS = threading.BoundedSemaphore(8)


class SearchDiscovery:
    """Google-only discovery with durable caching and cross-process throttling hooks."""

    def __init__(
        self,
        timeout: int = 20,
        session: requests.Session | None = None,
        proxy_pool: ProxyPool | None = None,
        proxy_profile: str = "direct",
        language: str = "en",
        global_concurrency: int = 24,
        query_concurrency: int = 4,
        proxy_usage_recorder: Callable[[list[tuple[str, str, int]]], None] | None = None,
        *,
        google_web_enabled: bool = True,
        google_web_initial_rps: float = 0.5,
        google_web_max_rps: float = 2.0,
        google_web_max_pages: int = 11,
        google_web_pages_per_batch: int = 3,
        query_cache_seconds: int = 21600,
        proxy_min_interval_seconds: int = 30,
        proxy_sticky_seconds: int = 120,
        proxy_cooldown_seconds: int = 300,
        check_local_proxy_readiness: bool = False,
        source_cooldown_seconds: int = 1800,
        captcha_threshold: float = 0.02,
        web_query_eligible: bool = True,
        cache_get: Callable[..., dict[str, Any] | None] | None = None,
        cache_put: Callable[..., None] | None = None,
        source_slot_acquirer: Callable[[str, float], dict[str, Any]] | None = None,
        source_result_recorder: Callable[..., None] | None = None,
        proxy_reserver: Callable[[str, str, int], tuple[bool, float]] | None = None,
        proxy_group_reserver: Callable[..., tuple[bool, float]] | None = None,
        proxy_result_recorder: Callable[..., None] | None = None,
        novelty_counter: Callable[[list[str]], int] | None = None,
        page_batch_acquirer: Callable[..., dict[str, Any] | None] | None = None,
        page_result_recorder: Callable[..., bool] | None = None,
        page_batch_releaser: Callable[[dict], bool] | None = None,
        providers: tuple[str, ...] = ("openserp",),
        openserp_url: str = "http://127.0.0.1:7000",
        openserp_request_timeout_seconds: int = 25,
        searxng_url: str = "http://127.0.0.1:8092",
        deep_cache_seconds: int = 86400,
        singleflight_acquirer: Callable[..., str | None] | None = None,
        singleflight_releaser: Callable[..., None] | None = None,
        persistent_browser_enabled: bool = False,
        persistent_browser_profile_root: str = "state/browser-profiles",
        persistent_browser_max_contexts: int = 4,
        persistent_browser_request_interval_seconds: int = 30,
        persistent_browser_max_requests_per_context: int = 100,
        persistent_browser_max_context_lifetime_seconds: int = 21600,
        persistent_browser_failure_threshold: int = 3,
        google_serp_save_html: bool = False,
        google_serp_evidence_dir: str = "state/serp-evidence",
        serp_attempt_recorder: Callable[..., None] | None = None,
        serp_response_recorder: Callable[..., None] | None = None,
        serp_features_enabled: bool = False,
        validate_target_dns: bool = True,
        auxiliary_audit_recorder: Callable[..., None] | None = None,
        search_budget=None,
        search_budget_owner_ref: str = 'operator-diagnostic',
        proxy_provider_attempts: int = 1,
        max_curl_sessions: int = 24,
        provider_cooldowns: ProviderCooldownRegistry | None = None,
        feeds: tuple[tuple[str, str], ...] = (),
        news_locales: tuple[str, ...] = (),
        news_base_interval_seconds: int = 3600,
        trends_interval_seconds: int = 900,
    ):
        self.timeout = timeout
        self.proxy_pool = proxy_pool
        self.proxy_profile = proxy_profile
        self.check_local_proxy_readiness = check_local_proxy_readiness
        self.language = language if language in {"en", "zh"} else "en"
        self.locale = "zh-CN" if self.language == "zh" else "en-SG"
        self.should_continue = None
        self.search_budget = search_budget
        self.search_budget_owner_ref = search_budget_owner_ref
        self.serp_cache_campaign_id = None
        self.global_limiter = _discovery_limiter(global_concurrency)
        self.query_concurrency = max(1, query_concurrency)
        self.proxy_usage_recorder = proxy_usage_recorder
        self.google_web_enabled = google_web_enabled
        self.google_web_initial_rps = max(0.01, google_web_initial_rps)
        self.google_web_max_rps = max(self.google_web_initial_rps, google_web_max_rps)
        self.google_web_max_pages = max(1, google_web_max_pages)
        self.google_web_pages_per_batch = max(1, google_web_pages_per_batch)
        self.query_cache_seconds = max(1, query_cache_seconds)
        self.proxy_min_interval_seconds = max(0, proxy_min_interval_seconds)
        self.proxy_sticky_seconds = max(0, proxy_sticky_seconds)
        self.proxy_cooldown_seconds = max(1, proxy_cooldown_seconds)
        self.source_cooldown_seconds = max(1, source_cooldown_seconds)
        self.captcha_threshold = max(0.0, captcha_threshold)
        self.web_query_eligible = web_query_eligible
        self.cache_get = cache_get
        self.cache_put = cache_put
        self.source_slot_acquirer = source_slot_acquirer
        self.source_result_recorder = source_result_recorder
        self.proxy_reserver = proxy_reserver
        self.proxy_group_reserver = proxy_group_reserver
        self.proxy_result_recorder = proxy_result_recorder
        self.novelty_counter = novelty_counter
        self.page_batch_acquirer = page_batch_acquirer
        self.page_result_recorder = page_result_recorder
        self.page_batch_releaser = page_batch_releaser
        self._proxy_usage: dict[tuple[str, str], int] = {}
        self._proxy_usage_lock = threading.Lock()
        allowed = {
            "openserp", "searxng", "wml", "wml_direct", "curl", "curl_direct",
            "browser", "browser_direct", "persistent_browser",
        }
        if not providers or any(provider not in allowed for provider in providers):
            raise ValueError("invalid free Google providers")
        if "persistent_browser" in providers and not persistent_browser_enabled:
            raise ValueError("persistent_browser provider requires PERSISTENT_BROWSER_ENABLED=true")
        self.providers = tuple(dict.fromkeys(providers))
        if proxy_profile == "direct" and "wml_direct" in self.providers:
            self.providers = tuple(provider for provider in self.providers if provider != "wml")
        self.deep_cache_seconds = max(self.query_cache_seconds, deep_cache_seconds)
        self.singleflight_acquirer = singleflight_acquirer
        self.singleflight_releaser = singleflight_releaser
        from .free_google import GoogleTransport
        self.transport = GoogleTransport(
            timeout, self.language, searxng_url,
            openserp_url=openserp_url,
            openserp_request_timeout_seconds=openserp_request_timeout_seconds,
            serp_features_enabled=serp_features_enabled,
            validate_target_dns=validate_target_dns,
            persistent_browser_enabled=persistent_browser_enabled,
            persistent_browser_profile_root=persistent_browser_profile_root,
            persistent_browser_max_contexts=persistent_browser_max_contexts,
            persistent_browser_request_interval_seconds=persistent_browser_request_interval_seconds,
            persistent_browser_max_requests_per_context=persistent_browser_max_requests_per_context,
            persistent_browser_max_context_lifetime_seconds=persistent_browser_max_context_lifetime_seconds,
            persistent_browser_failure_threshold=persistent_browser_failure_threshold,
            google_serp_save_html=google_serp_save_html,
            google_serp_evidence_dir=google_serp_evidence_dir,
            max_curl_sessions=max_curl_sessions,
        )
        self.transport.search_budget = search_budget
        self.transport.search_budget_owner_ref = search_budget_owner_ref
        self.serp_attempt_recorder = serp_attempt_recorder
        self.serp_response_recorder = serp_response_recorder
        self.auxiliary_audit = DiscoveryAudit(auxiliary_audit_recorder)
        # Zero means exhaust every currently available rotating proxy before
        # moving to a direct/shared-exit fallback.
        self.proxy_provider_attempts = max(0, proxy_provider_attempts)
        self.attempts: list[dict[str, Any]] = []
        self._attempt_lock = threading.Lock()
        self._local_next_request = 0.0
        self._local_failures: dict[str, int] = {}
        self._provider_cooldowns = provider_cooldowns or ProviderCooldownRegistry()
        self.feeds = tuple(feeds)
        self.news_locales = tuple(dict.fromkeys(news_locales))
        self.news_base_interval_seconds = max(60, news_base_interval_seconds)
        self.trends_interval_seconds = max(60, trends_interval_seconds)
        self._provided_session = session is not None
        self.session = session
        self._thread_sessions = threading.local()
        self._thread_state = threading.local()
        self._openserp_google_block_seen = False

    @property
    def proxy_wait_seconds(self) -> float:
        return float(getattr(self._thread_state, "proxy_wait_seconds", 0) or 0)

    @staticmethod
    def _proxy_hash(provider: str, key: str) -> str:
        prefix = "openserp:" if provider == "openserp" else ""
        return hashlib.sha256((prefix + key).encode()).hexdigest()

    @staticmethod
    def _cache_key(source: str, query: str, locale: str, page: int = 1) -> str:
        value = json.dumps([source, query, locale, page], ensure_ascii=False, separators=(",", ":"))
        return hashlib.sha256(value.encode()).hexdigest()

    @staticmethod
    def _serialize(results: list[SearchResult]) -> list[dict[str, Any]]:
        return [{"url": row.url, "title": row.title, "engines": list(row.engines),
                 **({"serp_fields": row.serp_fields} if row.serp_fields else {})} for row in results]

    @staticmethod
    def _deserialize(payload: object) -> list[SearchResult]:
        if not isinstance(payload, list):
            return []
        results: list[SearchResult] = []
        for row in payload:
            if not isinstance(row, dict) or not str(row.get("url") or "").startswith(("http://", "https://")):
                continue
            results.append(SearchResult(
                str(row["url"]), str(row.get("title") or row["url"]),
                tuple(str(value) for value in row.get("engines") or ()),
                dict(row["serp_fields"]) if isinstance(row.get("serp_fields"), dict) else {},
            ))
        return results

    def _cached(self, source: str, query: str, locale: str, page: int = 1) -> tuple[str, list[SearchResult] | None]:
        key = self._cache_key(source, query, locale, page)
        if not self.cache_get:
            return key, None
        if source == 'google_web' and self.serp_cache_campaign_id:
            row = self.cache_get(key, source, serp_campaign_id=self.serp_cache_campaign_id)
        else:
            row = self.cache_get(key, source)
        return key, self._deserialize(row.get("payload")) if row else None

    def _store_cache(
        self, key: str, source: str, query: str, locale: str, page: int,
        results: list[SearchResult], ttl: int, novel_count: int = 0,
        response: requests.Response | None = None,
    ) -> None:
        if not self.cache_put:
            return
        request_id = (getattr(self._thread_state, 'last_serp_request_id', None)
                      if source == 'google_web' and self.serp_cache_campaign_id else None)
        self.cache_put(
            key, source, hashlib.sha256(query.encode()).hexdigest(), locale, page,
            self._serialize(results), ttl, novel_count=novel_count,
            etag=response.headers.get("ETag") if response else None,
            last_modified=response.headers.get("Last-Modified") if response else None,
            **({'serp_request_id': request_id} if request_id else {}),
        )

    def _flush_proxy_usage(self) -> None:
        if not self.proxy_usage_recorder:
            return
        with self._proxy_usage_lock:
            usage, self._proxy_usage = self._proxy_usage, {}
        if usage:
            self.proxy_usage_recorder([(key, profile, count) for (profile, key), count in usage.items()])

    @staticmethod
    def _parse_google_html(content: bytes) -> list[SearchResult]:
        results: list[SearchResult] = []
        soup = BeautifulSoup(content, "html.parser")
        for anchor in soup.select("a[href]"):
            href = str(anchor.get("href") or "").strip()
            if href.startswith("/url?"):
                values = parse_qs(urlsplit(href).query)
                href = str((values.get("q") or values.get("url") or [""])[0])
            host = (urlsplit(href).hostname or "").lower()
            if not href.startswith(("http://", "https://")) or host.endswith("google.com"):
                continue
            title_node = anchor.find(["h3", "h2"])
            if title_node:
                title = title_node.get_text(" ", strip=True)
                if title:
                    results.append(SearchResult(href, title, ("google_web",)))
        return results

    def _close_browser(self) -> None:
        self.transport.close_thread()

    def close(self) -> None:
        # Full shutdown, including shared persistent browser contexts.
        self.transport.close()

    @staticmethod
    def _google_block(response: requests.Response) -> GoogleBlocked | None:
        status_value = getattr(response, "status_code", 200)
        status = status_value if isinstance(status_value, int) else 200
        url = str(getattr(response, "url", "") or "").lower()
        body = bytes(getattr(response, "content", b"") or b"")[:500_000].lower()
        markers = (b"unusual traffic", b"our systems have detected", b"g-recaptcha", b"/sorry/")
        if any(marker in body for marker in markers) or "/sorry/" in url:
            return GoogleBlocked("google_captcha", status, captcha=True)
        if "consent.google." in url or b"before you continue to google" in body:
            return GoogleBlocked("google_consent", status)
        if status in {403, 429}:
            return GoogleBlocked(f"google_http_{status}", status)
        return None

    def _reserve_source(self, source: str) -> None:
        if self.source_slot_acquirer:
            slot = self.source_slot_acquirer(source, self.google_web_initial_rps)
            if not slot.get("allowed"):
                raise GoogleBlocked("google_web_circuit_open" if source == "google_web" else "google_provider_cooling")
            wait = float(slot.get("wait") or 0)
        elif source == "google_web":
            with self._attempt_lock:
                now = time.monotonic()
                wait = max(0.0, self._local_next_request - now)
                self._local_next_request = now + wait + 1 / self.google_web_initial_rps
        else:
            wait = 0
        if wait > 0:
            time.sleep(wait)

    def _select_proxy(self, provider: str, *, affinity_key: str | None = None) -> tuple[str | None, str]:
        self._thread_state.proxy_wait_seconds = 0.0
        if provider == "searxng" or provider.endswith("_direct") or self.proxy_profile == "direct":
            return None, ""
        if not self.proxy_pool:
            raise GoogleBlocked("google_proxy_unavailable")
        # OpenSERP uses Chrome through the credential-hiding relay. Authenticated
        # HTTP CONNECT is less reliable there; authenticated SOCKS5 preserves
        # per-exit lanes and measured substantially better in isolation.
        protocols = _OPENSERP_PROXY_PROTOCOLS if provider == "openserp" else None
        # Private exits are higher quality, but Google traffic can temporarily
        # exhaust their host-level reservations. WML is a lightweight fallback
        # and can safely use the independently measured public Google pool.
        profiles = (self.proxy_profile,) if provider == "openserp" else (
            self.proxy_profile, "public_google" if self.proxy_profile == "private" else None
        )
        minimum_wait: float | None = None
        verified = {}
        for profile in profiles:
            if not profile:
                continue
            verified = {}
            if provider == 'openserp' and getattr(self.transport, 'require_locale_evidence', False):
                from .google_serp_egress import verified_proxy_keys
                keys = verified_proxy_keys(self.proxy_pool, profile, self.transport.region)
                if not keys:
                    raise GoogleBlocked('serp_locale_unverified')
                verified['eligible_keys'] = keys
            retry_round = getattr(self, 'web_proxy_round', None) if provider == 'openserp' else None
            if retry_round is not None:
                keys = retry_round.eligible_keys()
                if 'eligible_keys' in verified:
                    keys &= verified['eligible_keys']
                verified['eligible_keys'] = keys
            attempted_hosts = getattr(self._thread_state, 'live_web_attempted_hosts', None)
            if provider == 'openserp' and attempted_hosts is not None:
                keys = {key for key, host in self.proxy_pool.google_retry_candidates(profile).items()
                        if host not in attempted_hosts}
                if 'eligible_keys' in verified:
                    keys &= verified['eligible_keys']
                verified['eligible_keys'] = keys
            available = self.proxy_pool.available_count(
                profile, "www.google.com", protocols=protocols,
            )
            for _ in range(max(1, available)):
                selected = self.proxy_pool.choose(
                    profile, "www.google.com", sticky_seconds=self.proxy_sticky_seconds,
                    sticky_key=affinity_key or f"google:{threading.get_ident()}", full_pool=True,
                    protocols=protocols, **verified,
                )
                if not selected:
                    break
                url, key = selected
                if provider.startswith("browser") and not url.startswith(("http://", "https://")):
                    self.proxy_pool.defer(key, "www.google.com", 60)
                    continue
                proxy_hash = self._proxy_hash(provider, key)
                live_reserver = None
                if self.proxy_group_reserver:
                    if provider == "openserp":
                        group, aliases = self.proxy_pool.google_identity_for_scope(key, "openserp")
                    else:
                        group, aliases = self.proxy_pool.google_identity(key)
                    allowed, wait = self.proxy_group_reserver(group, aliases, self.locale, self.proxy_min_interval_seconds)
                else:
                    live_reserver = getattr(self, 'live_web_reserver', None) if provider == 'openserp' else None
                    reserve = live_reserver or self.proxy_reserver
                    allowed, wait = reserve(proxy_hash, self.locale, self.proxy_min_interval_seconds) if reserve else (True, 0)
                if allowed:
                    if live_reserver and wait > 0:
                        time.sleep(wait)
                    if provider == "openserp":
                        url = self.proxy_pool.openserp_proxy_url(self.proxy_profile, key) or url
                    return url, key
                minimum_wait = wait if minimum_wait is None else min(minimum_wait, wait)
                self.proxy_pool.defer(key, "www.google.com", min(max(wait, 0.1), self.proxy_cooldown_seconds))
        local_wait = self.proxy_pool.next_available_seconds(
            self.proxy_profile, "www.google.com", protocols=protocols, **verified,
        )
        waits = [float(value) for value in (minimum_wait, local_wait)
                 if isinstance(value, (int, float))]
        if not waits:
            waits = [30.0]
        self._thread_state.proxy_wait_seconds = max(1.0, min(waits))
        raise GoogleBlocked("google_proxy_unavailable")

    @staticmethod
    def _error_code(exc: Exception) -> str:
        if isinstance(exc, GoogleBlocked):
            return exc.reason
        from .search_budget import ERROR_CODES
        if getattr(exc, 'code', None) in ERROR_CODES:
            return exc.code
        name = type(exc).__name__.lower()
        if "timeout" in name or getattr(exc, "code", None) == 28:
            return "google_timeout"
        if isinstance(exc, (ValueError, KeyError)):
            return "google_invalid_response"
        return "google_transport_error"

    def _acquire_request_slot(self, cutoff_at):
        if cutoff_at is None:
            self.global_limiter.acquire()
            return
        stop_at = time.monotonic() + max(0, cutoff_at - time.time())
        while True:
            if self.should_continue and not self.should_continue():
                raise GoogleBlocked('campaign_inactive')
            remaining = min(cutoff_at - time.time(), stop_at - time.monotonic())
            if remaining <= 0:
                raise GoogleBlocked('search_deadline_exceeded')
            if self.global_limiter.acquire(timeout=min(0.25, remaining)):
                ready = False
                try:
                    if self.should_continue and not self.should_continue():
                        raise GoogleBlocked('campaign_inactive')
                    if time.time() >= cutoff_at or time.monotonic() >= stop_at:
                        raise GoogleBlocked('search_deadline_exceeded')
                    ready = True
                    return
                finally:
                    if not ready:
                        self.global_limiter.release()

    def _attempt(self, provider: str, query: str, page: int, *, vertical: str = "web") -> list[SearchResult]:
        if vertical == 'images':
            from .image_collection_config import IMAGE_RETIRED_CODE, image_collection_enabled
            if not image_collection_enabled():
                raise GoogleBlocked(IMAGE_RETIRED_CODE)
        if self.should_continue and not self.should_continue():
            raise GoogleBlocked("campaign_inactive")
        cutoff_at = getattr(self, 'live_collection_stop_at', None)
        if cutoff_at is not None and time.time() >= cutoff_at:
            raise GoogleBlocked('search_deadline_exceeded')
        source = f"google_{provider}"
        if self._provider_cooldowns.cooling(provider):
            raise GoogleBlocked("google_provider_cooling")
        if (self.check_local_proxy_readiness and self.proxy_pool is not None
                and self.proxy_profile != 'direct' and provider == 'openserp' and vertical == 'web'):
            # next_available_seconds() reports the earliest local cooldown, but
            # it is also positive when other compatible exits are already
            # eligible. Treating any positive value as pool exhaustion causes
            # all workers to pause behind one cooling exit. Only gate the
            # request when the compatible local pool has no eligible endpoint.
            available = self.proxy_pool.available_count(
                self.proxy_profile, 'www.google.com', protocols=_OPENSERP_PROXY_PROTOCOLS,
            )
            if available <= 0:
                wait = self.proxy_pool.next_available_seconds(
                    self.proxy_profile, 'www.google.com', protocols=_OPENSERP_PROXY_PROTOCOLS,
                )
                self._thread_state.proxy_wait_seconds = max(1.0, wait)
                raise GoogleBlocked('google_proxy_unavailable')
        admitted_with_proxy = (provider == 'openserp' and vertical == 'web' and self.proxy_profile != 'direct'
                               and getattr(self, 'live_web_reserver', None) and not self.proxy_group_reserver)
        if not admitted_with_proxy:
            self._reserve_source(source)
            self._reserve_source("google_web")
        if self.should_continue and not self.should_continue():
            raise GoogleBlocked("campaign_inactive")
        # Keep one Google identity across the pages of a query when possible.
        # A cooling/failed exit is still skipped by ProxyPool.choose(), so this
        # preserves the existing failover and per-exit interval safeguards.
        affinity_key = None
        if provider == "openserp" and vertical == "web":
            affinity_key = "google-query:" + hashlib.sha256(
                (self.locale + "\0" + query).encode("utf-8")
            ).hexdigest()
        proxy_url, proxy_key = self._select_proxy(provider, affinity_key=affinity_key)
        attempted_hosts = getattr(self._thread_state, 'live_web_attempted_hosts', None)
        if provider == 'openserp' and proxy_key and attempted_hosts is not None:
            attempted_hosts.add(self.proxy_pool.google_identity_for_scope(proxy_key, 'openserp')[0])
        if admitted_with_proxy and self.should_continue and not self.should_continue():
            raise GoogleBlocked("campaign_inactive")
        if cutoff_at is not None and time.time() >= cutoff_at:
            raise GoogleBlocked('search_deadline_exceeded')
        proxy_hash = self._proxy_hash(provider, proxy_key) if proxy_key else ""
        if proxy_hash:
            with self._proxy_usage_lock:
                key = (self.proxy_profile, proxy_hash)
                self._proxy_usage[key] = self._proxy_usage.get(key, 0) + 1
        started = time.monotonic()
        self._acquire_request_slot(cutoff_at)
        results: list[SearchResult] = []
        failure: Exception | None = None
        requested_at = None
        try:
            requested_at = datetime.now(timezone.utc).isoformat()
            if vertical == 'images':
                from .google_images import fetch_page
                from .image_collection_config import DEFAULT_IMAGE_LIMIT
                limit = self.task_options.get('image_max_items', DEFAULT_IMAGE_LIMIT)
                results = fetch_page(self.transport, query, page, proxy_url, proxy_key, limit=limit,
                                     collection_stop_at=cutoff_at)
            else:
                results = self.transport.fetch(provider, query, page, proxy_url, proxy_key=proxy_key,
                                               collection_stop_at=cutoff_at)
            return results
        except Exception as exc:
            failure = exc
            code = self._error_code(exc)
            response = getattr(self.transport, 'last_serp_response', None)
            limit = response.get('web_rate_limit') if isinstance(response, dict) else None
            retry_after = limit.get('retry_at') if isinstance(limit, dict) else None
            if retry_after is None and isinstance(exc, GoogleBlocked):
                retry_after = exc.retry_after
            raise GoogleBlocked(
                code,
                captcha=isinstance(exc, GoogleBlocked) and exc.captcha,
                retry_after=retry_after if isinstance(retry_after, (int, float)) else None,
            ) from None
        finally:
            self.global_limiter.release()
            received_at = datetime.now(timezone.utc).isoformat()
            elapsed = time.monotonic() - started
            code = self._error_code(failure) if failure else ""
            captcha = isinstance(failure, GoogleBlocked) and failure.captcha
            limited = captcha or code in {"google_http_403", "google_http_429", "google_javascript_required", "google_consent"}
            evidence = dict(self.transport.last_evidence)
            service_failure = code in {
                "openserp_unavailable", "openserp_not_configured",
                "openserp_invalid_response", "openserp_parser_failure",
                "openserp_engine_error", "openserp_bad_request",
            } or code.startswith("openserp_http_")
            # Mixed-provider runs can switch channels after a failed canary.
            # A Google-only run must instead quarantine the failed exit and
            # retain access to other exits, which can still return valid results.
            openserp_google_block = provider == "openserp" and len(self.providers) > 1 and (
                captcha or code in {"google_http_403", "google_http_429", "google_consent"}
            )
            # A canary is only useful once per provider page search. Threads
            # have separate SearchDiscovery transport state, so without this
            # guard four workers can each burn three OpenSERP exits before the
            # shared registry cooldown becomes visible.
            if openserp_google_block:
                if self._openserp_google_block_seen:
                    openserp_google_block = False
                else:
                    self._openserp_google_block_seen = True
            wml_exit_block = provider == "wml" and (
                captcha or code in {"google_http_403", "google_http_429"}
            )
            classification = "captcha" if captcha else evidence.get("classification") or (
                ("results" if results else "empty") if failure is None
                else "timeout" if code == "google_timeout"
                else "http_error" if code.startswith("google_http_") else "error"
            )
            with self._attempt_lock:
                streak = self._local_failures.get(provider, 0) + 1 if failure else 0
                self._local_failures[provider] = streak
                # A failed rotating proxy is quarantined below; it must not
                # cool the whole provider and prevent trying another exit.
                canary = provider == 'openserp' and self.proxy_provider_attempts > 1
                cooldown = min(self.source_cooldown_seconds, 300) if canary else self.source_cooldown_seconds
                if (
                    service_failure
                    or openserp_google_block
                    or (not proxy_hash and not wml_exit_block and (streak >= 3 or captcha))
                ):
                    self._provider_cooldowns.cool(provider, cooldown)
                # Google blocks are exit-specific, but repeatedly burning slots
                # on a provider whose every exit is blocked is worse than a
                # short provider canary cooldown. WML remains the fallback.
                attempt_record = {
                    "provider": provider, "query": query, "page": page,
                    "success": failure is None, "results": len(results),
                    "seconds": round(elapsed, 3), "error": code,
                    "proxy_hash": proxy_hash,
                    "http_status": evidence.get("http_status"),
                    "page_classification": classification,
                    "raw_sha256": evidence.get("raw_sha256"),
                    "raw_html_path": evidence.get("raw_html_path"),
                    "request_url": evidence.get("request_url"),
                    "headless": evidence.get("headless"),
                    "upstream_request_id": evidence.get("upstream_request_id"),
                    "upstream_version": evidence.get("upstream_version"),
                    "upstream_attempts": evidence.get("upstream_attempts"),
                    "upstream_cache_status": evidence.get("upstream_cache_status"),
                    "network_bytes": evidence.get("network_bytes"),
                    "service_error_type": evidence.get("service_error_type"),
                    "service_error": evidence.get("service_error"),
                }
                self.attempts.append(attempt_record)
            if self.serp_response_recorder:
                # A failed write prevents this page being cached or marked complete.
                self._thread_state.last_serp_request_id = self.serp_response_recorder(
                    provider=provider, query=query, page=page, language=self.language,
                    region=self.transport.region,
                    **({'source':'google_images'} if vertical == 'images' else {}),
                    results=results, response=self.transport.last_serp_response,
                    elapsed_seconds=elapsed, classification=classification,
                    http_status=evidence.get("http_status"), error_code=code or None,
                    upstream_request_id=evidence.get("upstream_request_id"),
                    upstream_version=evidence.get("upstream_version"),
                    upstream_cache_status=evidence.get("upstream_cache_status"),
                    requested_at=requested_at, received_at=received_at,
                )
            if self.serp_attempt_recorder:
                try:
                    self.serp_attempt_recorder(
                        provider=provider, query=query, page=page,
                        proxy_key_hash=proxy_hash or None,
                        request_url=evidence.get("request_url"),
                        http_status=evidence.get("http_status"),
                        result_count=len(results), elapsed_seconds=round(elapsed, 3),
                        result_urls=[result.url for result in results],
                        classification=classification, error_code=code or None,
                        raw_sha256=evidence.get("raw_sha256"),
                        raw_html_path=evidence.get("raw_html_path"),
                        headless=evidence.get("headless"),
                        upstream_request_id=evidence.get("upstream_request_id"),
                        upstream_version=evidence.get("upstream_version"),
                        upstream_attempts=evidence.get("upstream_attempts"),
                        upstream_cache_status=evidence.get("upstream_cache_status"),
                        network_bytes=evidence.get("network_bytes"),
                        service_error_type=evidence.get("service_error_type"),
                        service_error=evidence.get("service_error"),
                    )
                except Exception:
                    pass
            if proxy_key and self.proxy_pool:
                # A valid HTTP 200 envelope with an unknown result layout does
                # not establish a broken exit. Keep the page failed, but avoid
                # quarantining healthy exits for five minutes on sparse queries.
                proxy_failure = limited or code in {
                    "openserp_proxy_connect", "openserp_proxy_auth",
                    "openserp_proxy_timeout", "openserp_proxy_unavailable",
                    "google_timeout", "google_transport_error",
                }
                parse_only_failure = code == 'google_unrecognized_page' and evidence.get('http_status') == 200
                skip_proxy_health = service_failure or openserp_google_block
                proxy_delay = 0 if skip_proxy_health else self.proxy_cooldown_seconds if limited else (
                    300 if proxy_failure else max(30, self.proxy_min_interval_seconds) if parse_only_failure
                    else 300 if failure else 0)
                if failure and proxy_delay:
                    self.proxy_pool.defer(proxy_key, "www.google.com", proxy_delay)
                elif failure is None:
                    self.proxy_pool.mark_success(proxy_key, "www.google.com")
                if self.proxy_result_recorder and not skip_proxy_health:
                    self.proxy_result_recorder(
                        proxy_hash, success=failure is None,
                        cooldown_seconds=proxy_delay,
                        error_code=code,
                        elapsed_seconds=elapsed,
                        result_count=len(results),
                        http_status=evidence.get("http_status"),
                    )
                retry_round = getattr(self, 'web_proxy_round', None) if vertical == 'web' else None
                if retry_round is not None and provider == 'openserp' and failure:
                    retry_round.record_failure(proxy_key, code, proxy_delay)
            if self.source_result_recorder:
                novel = self.novelty_counter([row.url for row in results]) if self.novelty_counter and results else len(results)
                for name in ("google_web", source):
                    self.source_result_recorder(
                        name, success=failure is None, limited=limited, captcha=captcha,
                        result_count=len(results), novel_count=novel,
                        maximum_rps=self.google_web_max_rps, captcha_threshold=self.captcha_threshold,
                        source_cooldown_seconds=self.source_cooldown_seconds,
                        error_code=code, elapsed_seconds=elapsed,
                        shared_exit=not bool(proxy_hash),
                    )

    def _discover_google_page(self, query: str, page: int) -> list[SearchResult]:
        cache_locale = self.locale + ":free-v2:" + ",".join(self.providers)
        fresh = page in getattr(self, 'refresh_web_pages', ())
        if fresh:
            cache_key = self._cache_key("google_web", query, cache_locale, page)
        else:
            cache_key, cached = self._cached("google_web", query, cache_locale, page)
            if cached is not None:
                return cached
        lease = None
        if self.singleflight_acquirer:
            lease = self.singleflight_acquirer(cache_key)
            if not lease:
                raise GoogleBlocked("google_query_inflight")
        try:
            # Another process may have filled the cache before our lease was acquired.
            if lease and not fresh:
                _, cached = self._cached("google_web", query, cache_locale, page)
                if cached is not None:
                    return cached
            errors = []
            if getattr(self, 'live_web_failover', False):
                self._thread_state.live_web_attempted_hosts = set()
            # An empty page is confirmed by at most one backup channel before
            # being cached; a parse failure raises instead and is never cached
            # as "no results".
            empty_seen = False
            for provider in self.providers:
                proxy_provider = not (
                    provider == "searxng" or provider.endswith("_direct")
                    or self.proxy_profile == "direct"
                )
                attempts = self.proxy_provider_attempts if proxy_provider else 1
                if getattr(self, 'live_web_failover', False) and proxy_provider:
                    from .live_web_failover import MAX_EXIT_ATTEMPTS
                    attempts = MAX_EXIT_ATTEMPTS
                results = None
                attempt = 0
                while attempts == 0 or attempt < attempts:
                    attempt += 1
                    try:
                        results = self._attempt(provider, query, page)
                        break
                    except GoogleBlocked as exc:
                        errors.append(exc)
                        from .live_web_failover import retry_allowed
                        if retry_allowed(self, provider, exc, attempt):
                            continue
                        if getattr(self, 'live_web_failover', False) and provider == 'openserp':
                            raise
                        if page == 1 and getattr(self, 'require_web_first_page', False):
                            from .live_collection import WEB_FIRST_PAGE_FAILURE_CODES
                            if exc.captcha or exc.reason in WEB_FIRST_PAGE_FAILURE_CODES:
                                raise
                        if getattr(self, 'live_collection_stop_at', None) is not None:
                            from .live_collection import WEB_ACCESS_BLOCK_CODES
                            if exc.reason in WEB_ACCESS_BLOCK_CODES or exc.captcha:
                                raise
                        if exc.reason == "google_web_circuit_open":
                            raise
                        if exc.reason == "google_proxy_unavailable":
                            break
                        if exc.reason not in {
                            "google_captcha", "google_http_403", "google_http_429",
                            "google_consent", "google_timeout", "google_transport_error",
                            "openserp_proxy_connect", "openserp_proxy_auth",
                            "openserp_proxy_timeout", "openserp_proxy_unavailable",
                        }:
                            break
                if results is None:
                    continue
                if not results and not empty_seen and provider != self.providers[-1]:
                    empty_seen = True
                    continue
                novel = self.novelty_counter([row.url for row in results]) if self.novelty_counter else len(results)
                ttl = self.query_cache_seconds if page <= 3 else self.deep_cache_seconds
                if not fresh:
                    self._store_cache(cache_key, "google_web", query, cache_locale, page, results, ttl, novel)
                return results
            # Preserve actionable failure over a later skipped/cooling provider.
            substantive = [exc for exc in errors if exc.reason != "google_provider_cooling"]
            raise (substantive or errors)[-1]
        finally:
            if hasattr(self._thread_state, 'live_web_attempted_hosts'):
                del self._thread_state.live_web_attempted_hosts
            if lease and self.singleflight_releaser:
                self.singleflight_releaser(cache_key, lease)

    def _discover(self, query: str, pages: int) -> tuple[list[SearchResult], list[str]]:
        if self.should_continue and not self.should_continue():
            return [], []
        found: dict[str, SearchResult] = {}
        errors: list[str] = []
        page_limit = min(max(1, pages), self.google_web_max_pages)
        if self.google_web_enabled and self.web_query_eligible:
            batch: dict[str, Any] | None = None
            page_start, page_end = 1, page_limit
            if self.page_batch_acquirer:
                try:
                    batch = self.page_batch_acquirer(
                        query, self.locale, page_limit, self.google_web_pages_per_batch
                    )
                except Exception as exc:
                    errors.append(f"google frontier acquire {type(exc).__name__}")
                if batch:
                    page_start = max(1, int(batch["start_page"]))
                    page_end = min(page_limit, int(batch["end_page"]))
                else:
                    page_start, page_end = 1, 0
            for page in range(page_start, page_end + 1):
                if getattr(self, 'web_max_items', 0) and len(found) >= self.web_max_items:
                    break
                if self.should_continue and not self.should_continue():
                    if batch and self.page_batch_releaser:
                        self.page_batch_releaser(batch)
                    break
                if page in getattr(self, 'completed_web_pages', ()):
                    continue
                require_first_page = page == 1 and getattr(self, 'require_web_first_page', False)
                try:
                    page_results = self._discover_google_page(query, page)
                    if require_first_page and not page_results:
                        from .live_collection import WEB_FIRST_PAGE_BLOCKED
                        raise GoogleBlocked(WEB_FIRST_PAGE_BLOCKED)
                    for result in page_results:
                        found.setdefault(result.url, result)
                    novel = (
                        self.novelty_counter([row.url for row in page_results])
                        if self.novelty_counter else len(page_results)
                    )
                    if batch and self.page_result_recorder:
                        advanced = self.page_result_recorder(
                            batch, page, success=True, result_count=len(page_results),
                            unique_count=len({row.url for row in page_results}),
                            novel_count=novel,
                        )
                        if advanced is False:
                            raise RuntimeError("google_frontier_lease_lost")
                except Exception as exc:
                    reason = exc.reason if isinstance(exc, GoogleBlocked) else type(exc).__name__
                    errors.append(f"page {page}: google web {reason}")
                    if batch and self.page_result_recorder:
                        try:
                            retry = (
                                {"retry_after_seconds": self.proxy_wait_seconds}
                                if reason == "google_proxy_unavailable" else {}
                            )
                            self.page_result_recorder(
                                batch, page, success=False, error=reason,
                                captcha=isinstance(exc, GoogleBlocked) and exc.captcha,
                                **retry,
                            )
                        except Exception as frontier_exc:
                            errors.append(f"google frontier release {type(frontier_exc).__name__}")
                    if getattr(self, 'continue_on_page_error', False) and not batch:
                        if require_first_page:
                            from .live_collection import WEB_FIRST_PAGE_FAILURE_CODES
                            if (getattr(self.transport, 'require_locale_evidence', False)
                                    or reason in WEB_FIRST_PAGE_FAILURE_CODES
                                    or (isinstance(exc, GoogleBlocked) and exc.captcha)):
                                break
                        if reason == 'google_http_429' and getattr(self, 'live_collection_stop_at', None) is not None:
                            break
                        if (reason in ('google_proxy_unavailable', 'google_web_circuit_open', 'google_web_rate_wait',
                                       'google_provider_cooling', 'openserp_unavailable', 'google_query_inflight',
                                       'search_deadline_exceeded')
                                and getattr(self, 'pause_on_proxy_unavailable', False)):
                            break
                        continue
                    break
        return list(found.values()), list(dict.fromkeys(errors))

    def discover(self, query: str, pages: int) -> tuple[list[SearchResult], list[str]]:
        try:
            return self._discover(query, pages)
        finally:
            # Browser resources are thread-local and must be closed by the same
            # executor thread that created them.
            self._close_browser()

    def _general_session(self) -> requests.Session:
        if self._provided_session and self.session is not None:
            return self.session
        value = getattr(self._thread_sessions, "session", None)
        if value is None:
            value = requests.Session()
            self._thread_sessions.session = value
        return value

    def _external_get(self, url: str, **kwargs: Any) -> requests.Response:
        return self._external_request("get", url, **kwargs)

    def _external_post(self, url: str, **kwargs: Any) -> requests.Response:
        return self._external_request("post", url, **kwargs)

    def _external_request(self, method: str, url: str, **kwargs: Any) -> requests.Response:
        with self.auxiliary_audit.request(method, url) as audit:
            return self._external_request_traced(audit, method, url, **kwargs)

    def _external_request_traced(self, audit: dict[str, Any], method: str, url: str,
                                 *, proxy_failover: bool = False, **kwargs: Any) -> requests.Response:
        domain = urlsplit(url).hostname or ""
        if proxy_failover:
            budget = kwargs.pop("timeout")
            return request_with_failover(
                self.proxy_pool, self.proxy_profile, domain, budget,
                lambda selected, timeout: self._external_send(
                    audit, method, url, domain, selected, timeout=timeout(),
                    report_transport_failure=False, **kwargs),
                on_switch=getattr(self, 'on_proxy_switch', None),
            )
        selected = None
        if self.proxy_pool and self.proxy_profile != "direct":
            selected = self.proxy_pool.choose(self.proxy_profile, domain)
            if selected is None:
                raise requests.exceptions.ProxyError(f"{self.proxy_profile} proxy pool unavailable")
        return self._external_send(audit, method, url, domain, selected, **kwargs)

    def _external_send(self, audit, method, url, domain, selected, *, report_transport_failure=True, **kwargs):
        if selected:
            proxy_url, proxy_key = selected
            usage_key = (self.proxy_profile, hashlib.sha256(proxy_key.encode()).hexdigest())
            with self._proxy_usage_lock:
                self._proxy_usage[usage_key] = self._proxy_usage.get(usage_key, 0) + 1
            kwargs["proxies"] = {"http": proxy_url, "https": proxy_url}
        try:
            if audit:
                audit['attempted'] = True
            channel = ('google_news_resolve' if domain == 'news.google.com' and method == 'post' else
                       'google_news' if domain == 'news.google.com' else
                       'google_trends' if domain == 'trends.google.com' else 'unapproved_search_auxiliary')
            with (self.search_budget.call(channel, 'google_http', self.search_budget_owner_ref)
                  if self.search_budget is not None else nullcontext()):
                response = getattr(self._general_session(), method)(url, **kwargs)
        except requests.RequestException:
            if selected and report_transport_failure:
                self.proxy_pool.report(selected[1], domain, failed=True)
            raise
        if selected:
            self.proxy_pool.report(selected[1], domain, response.status_code)
        self.auxiliary_audit.response(audit, response)
        return response

    @staticmethod
    def _read_limited(response: requests.Response) -> bytes:
        declared = int(response.headers.get("Content-Length", "0") or 0)
        if declared > MAX_FEED_BYTES:
            raise ValueError("feed_too_large")
        chunks: list[bytes] = []
        size = 0
        for chunk in response.iter_content(65_536):
            size += len(chunk)
            if size > MAX_FEED_BYTES:
                raise ValueError("feed_too_large")
            chunks.append(chunk)
        return b"".join(chunks)

    @staticmethod
    def _parse_feed(content: bytes, source: str) -> list[SearchResult]:
        root = ElementTree.fromstring(content)
        results: list[SearchResult] = []
        for entry in root.iter():
            if entry.tag.rsplit("}", 1)[-1].lower() not in {"item", "entry"}:
                continue
            title, link = "", ""
            trend_links: list[str] = []
            for child in entry.iter():
                tag = child.tag.rsplit("}", 1)[-1].lower()
                if tag == "title" and not title:
                    title = "".join(child.itertext()).strip()
                elif child is not entry and tag == "link" and not link:
                    rel = child.attrib.get("rel", "alternate")
                    if rel == "alternate":
                        link = (child.attrib.get("href") or child.text or "").strip()
                elif tag == "news_item_url":
                    value = (child.text or "").strip()
                    if value:
                        trend_links.append(value)
            for value in trend_links or ([link] if link else []):
                results.append(SearchResult(value, title or value, (source,)))
        return results

    @staticmethod
    def _offline_google_news_url(url: str) -> str | None:
        host = (urlsplit(url).hostname or "").lower()
        if host != "news.google.com":
            return url
        token = urlsplit(url).path.rstrip("/").rsplit("/", 1)[-1]
        try:
            raw = base64.urlsafe_b64decode(token + "=" * (-len(token) % 4))
        except (ValueError, TypeError):
            return None
        match = re.search(rb"https?://[^\x00-\x20]+", raw)
        if not match:
            return None
        decoded = match.group(0).decode("utf-8", "ignore")
        # Newer tokens embed the canonical news.google.com URL rather than the
        # publisher URL; treating that as resolved just yields another shell.
        if (urlsplit(decoded).hostname or "").lower() == "news.google.com":
            return None
        return decoded

    def _resolve_google_news(self, result: SearchResult) -> SearchResult | None:
        with self.auxiliary_audit.phase('google_news_resolve', 'news_resolve', result.url, 'global') as audit:
            resolved = self._resolve_google_news_traced(result, audit)
            audit['results'] = [resolved] if resolved else []
            return resolved

    def _resolve_google_news_traced(self, result: SearchResult, audit: dict[str, Any]) -> SearchResult | None:
        host = (urlsplit(result.url).hostname or "").lower()
        if host != "news.google.com":
            audit['offline'] = True
            return result
        offline = self._offline_google_news_url(result.url)
        if offline:
            audit['offline'] = True
            return SearchResult(offline, result.title, result.engines)
        try:
            response = self._external_get(result.url, timeout=min(self.timeout, 5), allow_redirects=True, stream=True)
            try:
                response.raise_for_status()
                resolved = str(response.url or "").strip()
                if resolved and (urlsplit(resolved).hostname or "").lower() not in ("news.google.com", "consent.google.com") and resolved != result.url:
                    return SearchResult(resolved, result.title, result.engines)
                content = response.content
                self.auxiliary_audit.content(response, content)
                soup = BeautifulSoup(content, "html.parser")
                node = soup.select_one("[data-n-a-id][data-n-a-ts][data-n-a-sg]")
                if node:
                    article_id = str(node.get("data-n-a-id") or "")
                    timestamp = int(str(node.get("data-n-a-ts") or "0"))
                    signature = str(node.get("data-n-a-sg") or "")
                    request_payload = json.dumps([
                        "garturlreq", [
                            ["en-US", "US", ["FINANCE_TOP_INDICES", "WEB_TEST_1_0_0"], None, None, 1, 1, "US:en", None, 180, None, None, None, None, None, 0, None, None, [1608992183, 723341000]],
                            "en-US", "US", 1, [2, 3, 4, 8], 1, 0, "655000234", 0, 0, None, 0,
                        ], article_id, timestamp, signature], separators=(",", ":"))
                    batch = json.dumps([[["Fbv4je", request_payload, None, "generic"]]], separators=(",", ":"))
                    decoded = self._external_post(
                        "https://news.google.com/_/DotsSplashUi/data/batchexecute",
                        data={"f.req": batch}, headers={"Content-Type": "application/x-www-form-urlencoded;charset=UTF-8"},
                        timeout=self.timeout,
                    )
                    try:
                        decoded.raise_for_status()
                        self.auxiliary_audit.content(decoded, decoded.content)
                        match = re.search(r'garturlres\\",\s*\\"(https?[^"\\]+)', decoded.text)
                        if match:
                            resolved = json.loads(f'"{match.group(1)}"')
                            if resolved and "news.google.com" not in resolved:
                                return SearchResult(resolved, result.title, result.engines)
                    finally:
                        decoded.close()
            finally:
                response.close()
        except Exception as exc:
            audit['error_type'] = type(exc).__name__
            return None
        return None

    def _prepare_google_news(self, result: SearchResult) -> SearchResult:
        """Decode cheaply now and bound slower network resolution in the background."""
        offline = self._offline_google_news_url(result.url)
        if offline:
            return SearchResult(offline, result.title, result.engines)
        key, cached = self._cached("google_news_resolve", result.url, "global")
        if cached and (urlsplit(cached[0].url).hostname or "").lower() != "news.google.com":
            return cached[0]
        with _NEWS_RESOLUTION_LOCK:
            if result.url in _NEWS_RESOLUTION_PENDING or len(_NEWS_RESOLUTION_PENDING) >= _NEWS_RESOLUTION_LIMIT:
                return result
            _NEWS_RESOLUTION_PENDING.add(result.url)

        def resolve() -> None:
            try:
                with _NEWS_RESOLUTION_WORKERS:
                    resolved = self._resolve_google_news(result)
                if resolved:
                    self._store_cache(
                        key, "google_news_resolve", result.url, "global", 1,
                        [resolved], 604800,
                    )
            finally:
                with _NEWS_RESOLUTION_LOCK:
                    _NEWS_RESOLUTION_PENDING.discard(result.url)

        threading.Thread(target=resolve, name="google-news-resolver", daemon=True).start()
        return result

    @staticmethod
    def _news_url(query: str, locale: str) -> str:
        country, language = (locale.split(":", 1) + ["en"])[:2]
        hl = f"{language}-{country}" if language in {"en", "zh"} else language
        return "https://news.google.com/rss/search?q=" + quote(query, safe="") + f"&hl={quote(hl)}&gl={quote(country)}&ceid={quote(locale)}"

    def _feed_targets(
        self, queries: tuple[str, ...], kinds: tuple[str, ...] = ("news", "generic"),
    ) -> dict[str, tuple[str, str, str, int]]:
        rendered: dict[str, tuple[str, str, str, int]] = {}
        for query in queries:
            ttl = self.news_base_interval_seconds
            if "news" in kinds:
                # Match feed locales to the campaign language so resolved
                # content passes the relevance check instead of being dropped.
                want_zh = self.language == "zh"
                locales = [
                    locale for locale in self.news_locales
                    if ("zh" in locale.lower()) == want_zh
                ] or list(self.news_locales)
                for locale in locales:
                    rendered[self._news_url(query, locale)] = ("google_news", query, locale, ttl)
            if "generic" in kinds:
                for name, template in self.feeds:
                    encoded = quote(query, safe="")
                    url = (template.replace("{query}", encoded)
                           .replace("{hl}", "zh-CN" if self.language == "zh" else "en-SG")
                           .replace("{ceid}", "SG:zh-Hans" if self.language == "zh" else "SG:en"))
                    rendered[url] = (name, query, self.locale, ttl)
        return rendered

    def discover_feeds(
        self, queries: tuple[str, ...], kinds: tuple[str, ...] = ("news", "generic"),
    ) -> tuple[list[SearchResult], list[str]]:
        rendered = self._feed_targets(queries, kinds)
        if not rendered:
            return [], []

        def fetch(item: tuple[str, tuple[str, str, str, int]]) -> tuple[list[SearchResult], str | None]:
            url, (name, query, locale, ttl) = item
            with self.auxiliary_audit.phase(name, 'feed', query, locale) as audit:
                return fetch_traced(item, audit)

        def fetch_traced(item: tuple[str, tuple[str, str, str, int]], audit: dict[str, Any]) -> tuple[list[SearchResult], str | None]:
            url, (name, query, locale, ttl) = item
            key, cached = self._cached(name, query, locale)
            if cached is not None:
                audit.update(cache_hit=True, results=cached, input_results=cached)
                return cached, None
            try:
                stale = self.cache_get(key, name) if self.cache_get else None
                headers = {}
                if stale and stale.get("etag"):
                    headers["If-None-Match"] = str(stale["etag"])
                if stale and stale.get("last_modified"):
                    headers["If-Modified-Since"] = str(stale["last_modified"])
                response = self._external_get(
                    url, timeout=self.timeout, stream=True, headers=headers,
                )
                try:
                    if response.status_code == 304 and stale:
                        results = self._deserialize(stale.get("payload"))
                        audit.update(results=results, input_results=results)
                        return results, None
                    response.raise_for_status()
                    content = self._read_limited(response)
                    self.auxiliary_audit.content(response, content)
                    results = self._parse_feed(content, name)
                    audit['input_results'] = results
                finally:
                    response.close()
                if "google_news" in name or "google-news" in name:
                    results = [self._prepare_google_news(row) for row in results]
                audit['results'] = results
                self._store_cache(key, name, query, locale, 1, results, ttl, response=response)
                if self.source_result_recorder:
                    self.source_result_recorder(name, success=True, result_count=len(results))
                return results, None
            except Exception as exc:
                audit['error_type'] = type(exc).__name__
                if self.source_result_recorder:
                    self.source_result_recorder(name, success=False)
                return [], f"{name}: {type(exc).__name__}"

        found: dict[str, SearchResult] = {}
        errors: list[str] = []
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(8, len(rendered))) as executor:
            for results, error in executor.map(fetch, rendered.items()):
                if error:
                    errors.append(error)
                for result in results:
                    previous = found.get(result.url)
                    if previous:
                        found[result.url] = replace(previous, engines=tuple(dict.fromkeys((*previous.engines, *result.engines))))
                    else:
                        found[result.url] = result
        return list(found.values()), errors

    def discover_trends(self) -> tuple[list[SearchResult], list[str]]:
        geos = tuple(dict.fromkeys(locale.split(":", 1)[0] for locale in self.news_locales)) or ("US", "SG")
        found: dict[str, SearchResult] = {}
        errors: list[str] = []
        for geo in geos:
            with self.auxiliary_audit.phase('google_trends', 'trends', 'daily-trends', geo) as audit:
                results, error = self._discover_trends_geo(geo, audit)
            if error:
                errors.append(error)
            for result in results:
                found.setdefault(result.url, result)
        return list(found.values()), errors

    def _discover_trends_geo(self, geo: str, audit: dict[str, Any]) -> tuple[list[SearchResult], str | None]:
        key, cached = self._cached("google_trends", "daily-trends", geo)
        if cached is not None:
            results = cached
            audit.update(cache_hit=True, results=results, input_results=results)
        else:
            try:
                response = self._external_get(f"https://trends.google.com/trending/rss?geo={geo}", timeout=self.timeout, stream=True)
                try:
                    response.raise_for_status()
                    content = self._read_limited(response)
                    self.auxiliary_audit.content(response, content)
                    results = self._parse_feed(content, "google_trends")
                    audit.update(results=results, input_results=results)
                finally:
                    response.close()
                self._store_cache(key, "google_trends", "daily-trends", geo, 1, results, self.trends_interval_seconds, response=response)
                if self.source_result_recorder:
                    self.source_result_recorder("google_trends", success=True, result_count=len(results))
            except Exception as exc:
                audit['error_type'] = type(exc).__name__
                if self.source_result_recorder:
                    self.source_result_recorder("google_trends", success=False)
                return [], f"google_trends: {type(exc).__name__}"
        return results, None

    def discover_many(self, queries: tuple[str, ...], pages: int) -> tuple[list[SearchResult], list[str]]:
        if not queries:
            return [], []
        found: dict[str, SearchResult] = {}
        errors: list[str] = []
        try:
            with concurrent.futures.ThreadPoolExecutor(max_workers=min(self.query_concurrency, len(queries))) as executor:
                batches = executor.map(lambda query: self.discover(query, pages), queries)
                for query, (results, query_errors) in zip(queries, batches):
                    for result in results:
                        previous = found.get(result.url)
                        found[result.url] = replace(
                            previous or result,
                            engines=tuple(dict.fromkeys((*(previous.engines if previous else ()), *result.engines))),
                        )
                    errors.extend(f"{query}: {value}" for value in query_errors)
            return list(found.values()), list(dict.fromkeys(errors))
        finally:
            self._flush_proxy_usage()
