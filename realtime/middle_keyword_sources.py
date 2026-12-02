"""Source-specific monitoring scans; observation times never become publication times."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from datetime import datetime, timezone
import math
import re
import threading
import time
from uuid import uuid4
from urllib.parse import urlencode

from psycopg.types.json import Jsonb
import requests

from .google_feeds import parse_feed
from .keyword_serp_snapshot import PAGE_LIMIT, SNAPSHOT_VERSION
from .middle_keyword import KeywordTaskError, read_news, scan, timestamp
from .middle_keyword_publication import PublicationReader

WEB_PAGE_RETRY_REASONS = {
    'google_http_429', 'google_timeout',
    'google_transport_error', 'google_proxy_unavailable', 'google_provider_cooling',
    'google_web_circuit_open', 'google_web_rate_wait', 'openserp_unavailable',
    'openserp_proxy_connect', 'openserp_proxy_timeout', 'openserp_proxy_unavailable',
}
WEB_PAGE_REFUSALS = {'google_http_403', 'google_captcha', 'google_consent', 'google_javascript_required'}
WEB_PAGE_RETRY_DELAYS = (3, 10)
WEB_RATE_LIMIT_DELAY = 120
WEB_WAIT_PULSE_SECONDS = 10
WEB_SCAN_BUDGET_SECONDS = 900
WEB_QUERY_VERSION = 'plain-keyword-v2'


@contextmanager
def renewed(pulse):
    stopped = threading.Event()
    errors = []

    def heartbeat():
        while not stopped.wait(5):
            try:
                pulse()
            except Exception as exc:
                errors.append(exc)
                return

    thread = threading.Thread(target=heartbeat, daemon=True)
    thread.start()
    try:
        yield lambda: not errors
    finally:
        stopped.set()
        thread.join()
        if errors:
            raise errors[0]


def matches(term, text):
    if any('\u4e00' <= char <= '\u9fff' for char in term):
        return term.casefold() in text.casefold()
    return re.search(r'(?<!\w)' + re.escape(term) + r'(?!\w)', text, re.I) is not None


class SourceScanner:
    def __init__(self, platform, session, *, wait=time.sleep):
        self.platform = platform
        self.session = session
        self.wait = wait

    def scan(self, task, pulse, consumed, state, save):
        if self.platform in ('google_news', 'google_trends'):
            with renewed(pulse):
                fetch = (lambda term, locale: read_news(self.session, term, locale)) if self.platform == 'google_news' else self.trends
                return scan(task, fetch, pulse, consumed)
        return self.web(task, pulse, consumed, state, save)

    def trends(self, term, locale):
        url = 'https://trends.google.com/trending/rss?geo=' + locale.split(':')[0]
        try:
            with self.session.get(url, timeout=(5, 5), stream=True, allow_redirects=False) as response:
                if response.status_code != 200:
                    raise KeywordTaskError('google_trends_http_error', retry=True)
                from .discovery import SearchDiscovery
                body = SearchDiscovery._read_limited(response)
            feed = parse_feed(body, 'google_trends', term, locale)
        except requests.RequestException:
            raise KeywordTaskError('google_trends_transport_error', retry=True) from None
        except (ValueError, SyntaxError):
            raise KeywordTaskError('google_trends_feed_invalid', retry=True) from None
        articles = []
        for topic in feed['trending_searches']:
            if matches(term, topic.get('keyword') or ''):
                reference = 'https://trends.google.com/trends/explore?' + urlencode(dict(q=topic['keyword'], geo=topic['geo']))
                articles.append(dict(title=topic['keyword'], date=topic.get('published_at'), link=reference,
                    content_type='trend', identity_seed=[topic['geo'], topic['keyword'], topic.get('published_at')],
                    source_fields=dict(topic=topic, source_feed_url=url, reference_url_generated=True),
                    publication_basis='trending_now_topic_rss_pubDate'))
        return dict(news_results=articles, feed_parse_issues=[])

    def web(self, task, pulse, consumed, state, save):
        from .campaign_store import CampaignStore
        from .config import Config
        from .serp_store import SerpStore
        from .serp_worker import make_discovery
        config = Config()
        if config.google_web_max_pages != PAGE_LIMIT:
            raise KeywordTaskError('keyword_web_requires_eleven_pages')
        store = CampaignStore(config.database_url, initialize=False)
        serp = SerpStore(config.database_url)
        if 'campaign_id' not in state:
            state['campaign_id'] = str(uuid4())
            save(state)
        campaign_id = state['campaign_id']
        source_claim = str(task.task_id)
        with store.connect() as db:
            db.execute("""INSERT INTO campaigns(id,query,aliases,sources,daily_target,proxy_profile,status)
                VALUES(%s,%s,'[]',%s,10,%s,'active') ON CONFLICT(id) DO NOTHING""",
                       (campaign_id, task.terms[0], Jsonb(['google_web']), config.default_proxy_profile))
            db.execute("INSERT INTO serp_task_options(campaign_id,options) VALUES(%s,%s) ON CONFLICT DO NOTHING",
                       (campaign_id, Jsonb(dict(customer_private=True, web_pages=PAGE_LIMIT, keyword_task_id=source_claim))))
        campaign = store.campaign(campaign_id)
        campaign['serp_options'] = dict(customer_private=True, web_pages=PAGE_LIMIT,
                                      web_region=task.locale.split(':')[0],
                                      web_language='zh' if ':zh' in task.locale else 'en')
        discovery = make_discovery(config, store, serp, campaign)
        discovery.transport.google_goto_wait_limit_seconds = 25
        discovery.transport.capture_keyword_observations = True
        discovery.live_collection_stop_at = time.time() + WEB_SCAN_BUDGET_SECONDS
        rows = {}
        try:
            with renewed(pulse) as healthy:
                discovery.should_continue = healthy
                if state.get('web_query_version') != WEB_QUERY_VERSION:
                    state['web_query_version'] = WEB_QUERY_VERSION
                    state.pop('web_pages', None)
                    state.pop('web_failures', None)
                    state.pop('web_publications', None)
                    save(state)
                if state.get('web_snapshot_version') != SNAPSHOT_VERSION or 'web_pages' not in state:
                    state['web_snapshot_version'] = SNAPSHOT_VERSION
                    state['web_snapshot_terms'] = task.terms
                    state['web_pages'] = {}
                    state['web_page_times'] = {}
                    state.pop('web_partial_pages', None)
                    save(state)
                for term in task.terms:
                    rows[term] = []
                    query = term
                    for page in range(1, PAGE_LIMIT + 1):
                        pulse()
                        key = f'{term}:{page}'
                        if key in state.get('web_pages', {}):
                            results = state['web_pages'][key]
                        else:
                            results = self.web_page(discovery, query, page, state, key, pulse, save)
                            state.setdefault('web_pages', {})[key] = results
                            save(state)
                        rows[term].extend(dict(result, link=result.get('target_url', result.get('link')))
                                          for result in results)
                self.web_publications(rows, state, save, pulse)
            unverified = []
            items = scan(task, lambda term, locale: dict(news_results=rows[term], feed_parse_issues=[]),
                         pulse, consumed, unverified=unverified)
            state['web_window_error'] = f'google_search_{unverified[0]}' if unverified else None
            return items
        finally:
            discovery.close()
            with store.connect() as db:
                db.execute("UPDATE campaigns SET status='stopped',updated_at=now() WHERE id=%s", (campaign_id,))

    def web_page(self, discovery, query, page, state, key, pulse, save):
        from .discovery import GoogleBlocked
        prior = state.get('web_failures', {}).get(key, {})
        if prior.get('refused') is True or prior.get('reason') in WEB_PAGE_REFUSALS:
            raise KeywordTaskError('google_search_page_unconfirmed')
        attempts = 0
        deadline = getattr(discovery, 'live_collection_stop_at', None)
        while True:
            retry_at = state.get('web_failures', {}).get(key, {}).get('retry_at', 0)
            now = time.time()
            pulse()
            if retry_at > now:
                if deadline is not None and retry_at >= deadline:
                    raise KeywordTaskError('google_search_page_unconfirmed', retry=True)
                self.wait(min(WEB_WAIT_PULSE_SECONDS, retry_at - now))
                continue
            attempts += 1
            try:
                results = [dict(result.serp_fields, link=result.url, page=page)
                           for result in discovery._attempt('openserp', query, page)]
            except Exception as exc:
                reason = exc.reason if isinstance(exc, GoogleBlocked) else type(exc).__name__
                retryable = reason not in WEB_PAGE_REFUSALS and not getattr(exc, 'captcha', False)
                retry_here = retryable and reason in WEB_PAGE_RETRY_REASONS and attempts <= len(WEB_PAGE_RETRY_DELAYS)
                now = time.time()
                retry_at = None
                if reason == 'google_http_429':
                    hint = exc.retry_after
                    retry_at = (max(now + 1, hint) if isinstance(hint, (int, float)) and math.isfinite(hint)
                                else now + WEB_RATE_LIMIT_DELAY)
                elif retry_here:
                    retry_at = now + WEB_PAGE_RETRY_DELAYS[attempts - 1]
                self.web_failure(state, key, page, reason, attempts, save,
                                 retry_at=retry_at, refused=not retryable)
                if not retry_here:
                    raise KeywordTaskError('google_search_page_unconfirmed', retry=retryable) from None
            else:
                response = discovery.transport.last_serp_response
                metadata = response.get('upstream_metadata') or {}
                counts = metadata.get('organic_link_counts') or {}
                observed = counts.get('observed')
                snapshot = response.get('search_observations')
                if snapshot is None and observed == counts.get('saved'):
                    snapshot = [dict(result, observed_url=result.get('redirect_link') or result['link'],
                                     target_url=result['link'],
                                     resolution_status='resolved' if result.get('redirect_link') else 'direct')
                                for result in results]
                if (metadata.get('partial') is True or type(observed) is not int
                        or not isinstance(snapshot, list) or len(snapshot) != observed):
                    if isinstance(snapshot, list) and snapshot:
                        state.setdefault('web_partial_pages', {})[key] = snapshot
                        state.setdefault('web_page_times', {})[key] = datetime.now(timezone.utc).isoformat()
                    self.web_failure(state, key, page, 'openserp_incomplete_page', attempts, save)
                    raise KeywordTaskError('google_search_page_unconfirmed', retry=True)
                state.get('web_failures', {}).pop(key, None)
                state.get('web_partial_pages', {}).pop(key, None)
                state.setdefault('web_page_times', {})[key] = datetime.now(timezone.utc).isoformat()
                return snapshot

    @staticmethod
    def web_failure(state, key, page, reason, attempts, save, *, retry_at=None, refused=False):
        failure = dict(
            page=page, reason=str(reason), attempts=attempts,
            observed_at=datetime.now(timezone.utc).isoformat(timespec='seconds'),
        )
        if retry_at is not None:
            failure['retry_at'] = retry_at
        if refused:
            failure['refused'] = True
        state.setdefault('web_failures', {})[key] = failure
        save(state)

    @staticmethod
    def web_publications(rows, state, save, pulse):
        resolved = state.setdefault('web_publications', {})
        deadline = time.monotonic() + 90
        stopped = threading.Event()
        pending = {}
        for items in rows.values():
            for item in items:
                try:
                    timestamp(item.get('published_at'))
                except (ValueError, OverflowError):
                    if item['link'] and item['link'] not in resolved:
                        pending.setdefault(item['link'], None)

        def read(link):
            if stopped.is_set() or time.monotonic() >= deadline:
                return None
            return PublicationReader()(link, min(deadline, time.monotonic() + 10))

        if pending:
            with ThreadPoolExecutor(max_workers=3, thread_name_prefix='keyword-publication') as workers:
                futures = {workers.submit(read, link): link for link in pending}
                try:
                    for future in as_completed(futures):
                        pulse()
                        date = future.result()
                        if date:
                            resolved[futures[future]] = date
                            save(state)
                finally:
                    stopped.set()
                    for future in futures:
                        future.cancel()
        for term, items in rows.items():
            enriched = []
            for item in items:
                published = item.get('published_at')
                try:
                    timestamp(published)
                except (ValueError, OverflowError):
                    link = item['link']
                    if link in resolved:
                        date_value, basis = resolved[link]
                        item = dict(item, date=date_value, publication_basis=basis)
                    else:
                        item = dict(item, date=None)
                else:
                    item = dict(item, date=published, publication_basis='search_result_published_at')
                enriched.append(item)
            rows[term] = enriched
