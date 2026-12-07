"""Durable per-page rounds over fresh proxy hosts for keyword subscriptions."""
from __future__ import annotations

import time

from .middle_keyword import KeywordTaskDeferred, KeywordTaskError
from .proxy_pool import ProxyPool


WEB_PROXY_FAILURES = frozenset({'openserp_proxy_connect', 'openserp_proxy_auth', 'openserp_proxy_timeout'})
WEB_PROXY_RETRY_REASONS = WEB_PROXY_FAILURES | {
    'google_http_403', 'google_http_429', 'google_captcha', 'google_timeout',
    'google_transport_error', 'openserp_proxy_unavailable',
}


class WebProxyRound:
    def __init__(self, discovery, state, key, save):
        self.discovery, self.state, self.key, self.save = discovery, state, key, save
        self.continuous = getattr(discovery, 'continuous_web_proxy_retry', False) is True
        self.retry_reasons = WEB_PROXY_RETRY_REASONS if self.continuous else WEB_PROXY_FAILURES
        self.candidates = discovery.proxy_pool.google_retry_candidates(discovery.proxy_profile)
        self.data = state.get('web_proxy_rounds', {}).get(key)
        self.last_failed_host = None

    @classmethod
    def bind(cls, discovery, state, key, save):
        if (not isinstance(discovery.proxy_pool, ProxyPool) or discovery.proxy_profile == 'direct'
                or discovery.providers != ('openserp',)):
            return None
        instance = cls(discovery, state, key, save)
        discovery.web_proxy_round = instance
        instance.prepare()
        return instance

    def eligible_keys(self):
        if self.continuous:
            self.candidates = self.discovery.proxy_pool.google_retry_candidates(self.discovery.proxy_profile)
        tried = self.data['attempted'] if self.data else {}
        return {key for key, group in self.candidates.items() if group not in tried}

    def prepare(self):
        now = time.time()
        if self.data and 0 < self.data.get('exhausted_until', 0) <= now:
            self.data.pop('exhausted_until')
            self.data['attempted'] = {group: retry_at for group, retry_at in self.data['attempted'].items()
                                      if retry_at > now}
            self.data['deadline'] = now + self.budget()
            self.save(self.state)
        deadline = self.data.get('deadline', 0) if self.data else 0
        if self.continuous:
            if (self.discovery.live_collection_stop_at or 0) <= now:
                deadline = max(deadline, now + self.budget())
            prior = self.state.get('web_failures', {}).get(self.key, {})
            if prior.get('reason') in self.retry_reasons:
                deadline = max(deadline, max(now, prior.get('retry_at', 0)) + self.budget())
        if deadline:
            self.discovery.live_collection_stop_at = max(self.discovery.live_collection_stop_at or 0, deadline)

    def budget(self):
        return max(1, len(set(self.candidates.values()))) * (
            self.discovery.transport.openserp_request_timeout_seconds + 5)

    def record_failure(self, key, reason, cooldown_seconds):
        if reason not in self.retry_reasons or key not in self.candidates:
            return
        if self.data is None:
            self.data = dict(attempted={}, deadline=time.time() + self.budget())
            self.state.setdefault('web_proxy_rounds', {})[self.key] = self.data
        self.last_failed_host = self.candidates[key]
        self.data['attempted'][self.last_failed_host] = time.time() + cooldown_seconds
        if reason in WEB_PROXY_FAILURES:
            self.save(self.state)

    def postpone(self, retry_at):
        if self.data is None:
            return
        group = self.last_failed_host
        if group is not None:
            self.data['attempted'][group] = max(self.data['attempted'][group], retry_at)
        self.data['deadline'] = max(self.data['deadline'], retry_at + self.budget())
        self.discovery.live_collection_stop_at = max(
            self.discovery.live_collection_stop_at or 0, self.data['deadline'])

    def exhausted(self):
        eligible = self.eligible_keys()
        return bool(self.candidates and self.data and self.data['attempted'] and not eligible)

    def finish_exhausted(self, error, *, defer=False):
        until = max(time.time() + 1, error.get('retry_at', 0), min(self.data['attempted'].values()))
        self.data['exhausted_until'] = until
        if self.continuous:
            self.postpone(until)
        error['retry_at'] = until
        error['proxy_hosts_tried'] = len(self.data['attempted'])
        self.save(self.state)
        if defer and self.continuous:
            raise KeywordTaskDeferred(until)
        raise KeywordTaskError('google_search_page_unconfirmed', retry=True)

    def clear(self):
        rounds = self.state.get('web_proxy_rounds', {})
        rounds.pop(self.key, None)
        if not rounds:
            self.state.pop('web_proxy_rounds', None)
        self.data = None
