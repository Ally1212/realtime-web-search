"""Source-specific monitoring scans; observation times never become publication times."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from datetime import datetime, timezone, timedelta
import math
import re
import threading
import time
from uuid import uuid4
from urllib.parse import urlencode, urlsplit

from psycopg.types.json import Jsonb
import requests

from .campaign_store import GOOGLE_PAGE_COOLDOWN_SECONDS, google_page_retry_delay
from .google_feeds import parse_feed
from .keyword_serp_snapshot import PAGE_LIMIT, SNAPSHOT_VERSION
from .live_collection import WEB_PERMANENT_BLOCK_CODES, web_rate_retry_time
from .middle_keyword import KeywordTaskDeferred, KeywordTaskError, read_news, scan, timestamp
from .middle_keyword_publication import CROSSREF_BASIS, PublicationReader, doi_from_publication_url, outside_publication_period
from .middle_ingest import canonical_hash
from .serp_fields import normalize_serp_url, public_fields, public_serp_url

WEB_ADMISSION_DEFERRALS = {
    'google_proxy_unavailable', 'google_provider_cooling', 'google_web_circuit_open', 'google_web_rate_wait',
    'google_query_inflight',
}
WEB_PAGE_RETRY_REASONS = WEB_ADMISSION_DEFERRALS | {
    'google_http_403', 'google_http_429', 'google_timeout', 'google_transport_error', 'openserp_unavailable',
    'openserp_proxy_connect', 'openserp_proxy_timeout', 'openserp_proxy_unavailable',
}
WEB_PAGE_REFUSALS = (WEB_PERMANENT_BLOCK_CODES - {'google_http_403'}) | {'google_javascript_required'}
WEB_PAGE_REQUEST_RETRIES = 2
WEB_WAIT_PULSE_SECONDS = 10
WEB_SCAN_BUDGET_SECONDS = 900
WEB_TARGET_FOLLOWUP_DELAY = 180
WEB_QUERY_VERSION = 'plain-keyword-v2'
NEWS_WINDOW_REQUEST_LIMIT = 64
NEWS_WINDOW_SECONDS = 120
DAY_NS = 86_400_000_000_000
EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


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
    def __init__(self, platform, session, *, wait=time.sleep, defer_waits=False):
        self.platform = platform
        self.session = session
        self.wait = wait
        self.defer_waits = defer_waits

    def scan(self, task, pulse, consumed, state, save):
        if self.platform == 'google_maps':
            return self.maps(task, pulse, consumed, state, save)
        if self.platform in ('google_news', 'google_trends'):
            with renewed(pulse):
                if self.platform == 'google_news':
                    feeds = self.news_windows(task, pulse, state, save)
                    return scan(task, lambda term, locale: feeds[term], pulse, consumed)
                state.update(trends_window_status())
                save(state)
                return scan(task, self.trends, pulse, consumed)
        return self.web(task, pulse, consumed, state, save)

    def news_windows(self, task, pulse, state, save):
        since, until = timestamp(task.since), timestamp(task.until)
        first_day, last_day = since // DAY_NS, (until - 1) // DAY_NS + 1
        if (last_day - first_day > 366 or first_day <= (datetime.min.date() - EPOCH.date()).days
                or last_day >= (datetime.max.date() - EPOCH.date()).days):
            raise KeywordTaskError('google_news_window_too_wide')
        binding = canonical_hash([task.terms, task.locale, task.since, task.until])
        cache = state.setdefault('news_window_scan', dict(binding=binding, feeds={}, splits=[]))
        if cache.get('binding') != binding:
            raise KeywordTaskError('google_news_resume_scope_mismatch')
        stop_at = time.monotonic() + NEWS_WINDOW_SECONDS
        requests_made = 0
        feeds = {}
        coverage = {}
        window_error = None
        source_error = None
        for term in task.terms:
            pending = [(first_day, last_day)]
            windows, unconfirmed = [], []
            results, issues = [], []
            while pending:
                pulse()
                lower, upper = pending.pop(0)
                key = canonical_hash([term, lower, upper])
                if key in cache['splits']:
                    middle = (lower + upper) // 2
                    pending[0:0] = [(lower, middle), (middle, upper)]
                    continue
                feed = cache['feeds'].get(key)
                window = tuple((EPOCH + timedelta(days=day)).date().isoformat() for day in (lower, upper))
                if feed is None:
                    if source_error is not None:
                        unconfirmed.append(dict(since=window[0], until=window[1],
                                                reason='google_news_scan_interrupted'))
                        continue
                    if requests_made >= NEWS_WINDOW_REQUEST_LIMIT or time.monotonic() >= stop_at:
                        window_error = 'google_news_window_budget_exceeded'
                        unconfirmed.append(dict(since=window[0], until=window[1], reason=window_error))
                        continue
                    requests_made += 1
                    try:
                        feed = read_news(self.session, term, task.locale, window=window)
                    except KeywordTaskError as exc:
                        capped = str(exc) == 'google_news_feed_may_be_truncated'
                        if capped and upper - lower > 1:
                            cache['splits'].append(key)
                            save(state)
                            middle = (lower + upper) // 2
                            pending[0:0] = [(lower, middle), (middle, upper)]
                        else:
                            window_error = str(exc)
                            entry = dict(since=window[0], until=window[1], reason=window_error)
                            if exc.http_status is not None:
                                entry['http_status'] = exc.http_status
                            unconfirmed.append(entry)
                            if not capped:
                                source_error = exc
                        continue
                    cache['feeds'][key] = feed
                    save(state)
                results.extend(feed['news_results'])
                issues.extend(feed['feed_parse_issues'])
                windows.append(dict(since=window[0], until=window[1], feed_item_count=feed.get('feed_item_count')))
            feeds[term] = dict(news_results=results, feed_parse_issues=issues)
            coverage[term] = dict(windows=windows, scope_basis='bounded_date_filtered_rss_views',
                exact_publication_filter=dict(since=task.since, until=task.until), upstream_exhausted=None,
                unconfirmed_windows=unconfirmed, date_queries_complete=not unconfirmed)
        state['news_coverage'] = coverage
        state['window_error'] = window_error
        state['window_retry'] = source_error.retry if source_error is not None else True
        save(state)
        return feeds

    def maps(self, task, pulse, consumed, state, save):
        from .maps_provider import search_reviews
        from .middle_maps_keyword import review_feed
        from .product import ProductError
        feeds = {}
        with renewed(pulse):
            for term in task.terms:
                pulse()
                resolutions = state.setdefault('maps_location_resolutions', {})
                parameters = dict(task.source_options, query=term)
                geocode_region = parameters.pop('geocode_region', '')
                try:
                    from .maps_provider import CITIES
                    if not parameters.get('location') and (geocode_region or parameters.get('city') not in CITIES):
                        from .maps_location import resolve
                        if term not in resolutions:
                            resolutions[term] = resolve(parameters['city'], region=geocode_region,
                                                        language=parameters['language'])
                            save(state)
                        parameters['location'] = resolutions[term]['location']
                    result = search_reviews(parameters)
                except ProductError as exc:
                    raise KeywordTaskError(exc.code, retry=True) from exc
                state.setdefault('maps_coverage', {})[term] = dict(
                    response_hash=result.get('response_hash'), coverage=result.get('coverage'),
                    places=[dict(data_id=place.get('data_id'),
                                 review_count=(place.get('source_fields') or {}).get('review_count'),
                                 review_count_explicit_zero=(place.get('source_fields') or {}).get(
                                     'review_count_explicit_zero') is True,
                                 primary_count=len((place.get('source_fields') or {}).get('user_reviews') or []),
                                 extended_count=len((place.get('source_fields') or {}).get('user_reviews_extended') or []))
                            for place in result.get('places', [])],
                )
                save(state)
                feeds[term] = review_feed(result, term)
            return scan(task, lambda term, locale: feeds[term], pulse, consumed)

    def trends(self, term, locale):
        url = 'https://trends.google.com/trending/rss?geo=' + locale.split(':')[0]
        try:
            with self.session.get(url, timeout=(5, 5), stream=True, allow_redirects=False) as response:
                status = response.status_code
                if status != 200:
                    raise KeywordTaskError('google_trends_rate_limited' if status == 429 else 'google_trends_http_error',
                                           retry=status in (408, 429) or 500 <= status < 600, http_status=status)
                from .discovery import SearchDiscovery
                body = SearchDiscovery._read_limited(response)
            feed = parse_feed(body, 'google_trends', term, locale)
        except KeywordTaskError:
            raise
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
        discovery = make_discovery(config, store, serp, campaign, live_web_admission=True)
        discovery.refresh_web_pages = range(1, PAGE_LIMIT + 1)
        discovery.transport.google_goto_wait_limit_seconds = 25
        discovery.transport.capture_keyword_observations = True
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
                    state.pop('web_scan_skips', None)
                    save(state)
                if 'web_scan_deadline' not in state:
                    recovery_at = max((failure.get('retry_at', 0)
                                       for failure in state.get('web_failures', {}).values()
                                       if failure.get('reason') == 'google_captcha' and not failure.get('refused')),
                                      default=0)
                    state['web_scan_deadline'] = max(time.time(), recovery_at) + WEB_SCAN_BUDGET_SECONDS
                    save(state)
                discovery.live_collection_stop_at = state['web_scan_deadline']
                skipped = state.setdefault('web_scan_skips', [])
                page_error = 'google_search_page_unconfirmed' if skipped else None
                page_retry = True
                stop_requests = False
                for term in task.terms:
                    rows[term] = []
                    for page in range(1, PAGE_LIMIT + 1):
                        pulse()
                        key = f'{term}:{page}'
                        if key in state.get('web_pages', {}):
                            results = state['web_pages'][key]
                        elif stop_requests or key in skipped:
                            continue
                        else:
                            try:
                                results = self.web_page(discovery, term, page, state, key, pulse, save)
                            except KeywordTaskError as exc:
                                if str(exc) != 'google_search_page_unconfirmed':
                                    raise
                                page_error, page_retry = str(exc), exc.retry
                                if key not in skipped:
                                    stop_requests = True
                                continue
                            state.setdefault('web_pages', {})[key] = results
                            save(state)
                            if self.defer_waits and (page < PAGE_LIMIT or term != task.terms[-1]):
                                raise KeywordTaskDeferred(time.time())
                        rows[term].extend(dict(result, link=result.get('target_url', result.get('link')),
                                               first_observed_at=state.get('web_page_times', {}).get(key))
                                          for result in results)
                self.reuse_wrapped_targets(rows)
                if not page_error:
                    self.retry_wrapped_targets(discovery, rows, state, save, pulse)
                    if task.link_discovery:
                        self.followup_wrapped_targets(discovery, rows, state, save, pulse)
                if not task.link_discovery:
                    self.web_publications(rows, state, save, pulse,
                                          window=(timestamp(task.since), timestamp(task.until)))
            unverified = []
            if task.link_discovery:
                items = self.discovered_links(task, rows, unverified)
            else:
                items = scan(task, lambda term, locale: dict(news_results=rows[term], feed_parse_issues=[]),
                             pulse, consumed, unverified=unverified)
            state['web_window_error'] = page_error or (f'google_search_{unverified[0]}' if unverified else None)
            state['web_window_retry'] = page_retry
            state['web_window_coverage'] = dict(window_complete=not state['web_window_error'],
                missing_pages=sum(f'{term}:{page}' not in state['web_pages']
                                  for term in task.terms for page in range(1, PAGE_LIMIT + 1)),
                unverified_observations=len(unverified),
                unresolved_targets=sum(not item.get('link') for items in rows.values() for item in items),
                reused_verified_targets=sum(item.get('resolution_status') == 'resolved_from_same_wrapper'
                                            for items in rows.values() for item in items),
                scope_basis='configured_serp_pages', upstream_exhausted=None)
            if task.link_discovery:
                coverage = state['web_window_coverage']
                coverage['snapshot_complete'] = coverage.pop('window_complete')
                coverage['time_basis'] = 'scheduled_serp_snapshot'
            return items
        finally:
            discovery.close()
            with store.connect() as db:
                db.execute("UPDATE campaigns SET status='stopped',updated_at=now() WHERE id=%s", (campaign_id,))

    def web_page(self, discovery, query, page, state, key, pulse, save):
        from .discovery import GoogleBlocked
        recoveries = state.setdefault('web_captcha_recoveries', {})
        legacy_recovery = state.get('web_captcha_recovery')
        if legacy_recovery:
            recoveries.setdefault(legacy_recovery, 1)
        prior = state.get('web_failures', {}).get(key, {})
        cooling = prior.get('reason') == 'google_captcha' and 'retry_at' in prior
        if prior.get('refused') is True or (prior.get('reason') in WEB_PAGE_REFUSALS and not cooling):
            raise KeywordTaskError('google_search_page_unconfirmed')
        attempts = 0
        requests_this_scan = prior.get('claim_request_failures', 0) if self.defer_waits else 0
        request_failures = prior.get('request_failures', 0)
        rate_limits = prior.get('rate_limits', int(prior.get('reason') == 'google_http_429'))
        deadline = getattr(discovery, 'live_collection_stop_at', None)
        if deadline is None:
            deadline = time.time() + WEB_SCAN_BUDGET_SECONDS
        while True:
            retry_at = state.get('web_failures', {}).get(key, {}).get('retry_at', 0)
            pulse()
            now = time.time()
            if now >= deadline:
                raise KeywordTaskError('google_search_page_unconfirmed', retry=True)
            if retry_at > now:
                if retry_at >= deadline:
                    raise KeywordTaskError('google_search_page_unconfirmed', retry=True)
                if self.defer_waits:
                    raise KeywordTaskDeferred(retry_at)
                self.wait(min(WEB_WAIT_PULSE_SECONDS, retry_at - now))
                continue
            attempts += 1
            try:
                results = [dict(result.serp_fields, link=result.url, page=page)
                           for result in discovery._discover_google_page(query, page)]
            except Exception as exc:
                reason = exc.reason if isinstance(exc, GoogleBlocked) else type(exc).__name__
                if getattr(exc, 'captcha', False):
                    reason = 'google_captcha'
                recover_captcha = reason == 'google_captcha' and key not in recoveries and len(recoveries) < PAGE_LIMIT
                retryable = reason == 'google_captcha' or reason not in WEB_PAGE_REFUSALS
                admission = reason in WEB_ADMISSION_DEFERRALS
                if not admission and reason in WEB_PAGE_RETRY_REASONS:
                    request_failures += 1
                    requests_this_scan += 1
                retry_here = recover_captcha or (
                    retryable and reason in WEB_PAGE_RETRY_REASONS
                    and (admission or requests_this_scan <= WEB_PAGE_REQUEST_RETRIES))
                now = time.time()
                retry_at = None
                if reason == 'google_captcha':
                    retry_at = now + GOOGLE_PAGE_COOLDOWN_SECONDS
                    if recover_captcha:
                        deadline += GOOGLE_PAGE_COOLDOWN_SECONDS
                        discovery.live_collection_stop_at = deadline
                        state['web_scan_deadline'] = deadline
                        recoveries[key] = 1
                elif reason == 'google_http_429':
                    rate_limits += 1
                    retry_at = web_rate_retry_time(now, rate_limits, getattr(exc, 'retry_after', None))
                elif retryable and reason in WEB_PAGE_RETRY_REASONS:
                    if reason == 'google_query_inflight':
                        delay = 3
                    elif admission:
                        hint = (discovery.proxy_wait_seconds if reason == 'google_proxy_unavailable'
                                else getattr(exc, 'retry_after_seconds', None))
                        delay = max(1, hint) if type(hint) in (int, float) and math.isfinite(hint) and hint > 0 else 60
                    else:
                        delay = google_page_retry_delay(request_failures, error=reason)
                    retry_at = now + delay
                self.web_failure(state, key, page, reason, attempts, save,
                                 retry_at=retry_at, refused=not retryable, rate_limits=rate_limits,
                                 request_failures=request_failures,
                                 claim_request_failures=requests_this_scan if self.defer_waits else 0)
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
                    state.setdefault('web_scan_skips', []).append(key)
                    self.web_failure(state, key, page, 'openserp_incomplete_page', attempts, save)
                    raise KeywordTaskError('google_search_page_unconfirmed', retry=True)
                state.get('web_failures', {}).pop(key, None)
                state.get('web_partial_pages', {}).pop(key, None)
                state.setdefault('web_page_times', {})[key] = datetime.now(timezone.utc).isoformat()
                return snapshot

    @staticmethod
    def web_failure(state, key, page, reason, attempts, save, *, retry_at=None, refused=False,
                    rate_limits=0, request_failures=0, claim_request_failures=0):
        failure = dict(
            page=page, reason=str(reason), attempts=attempts,
            observed_at=datetime.now(timezone.utc).isoformat(timespec='seconds'),
        )
        if retry_at is not None:
            failure['retry_at'] = retry_at
        if refused:
            failure['refused'] = True
        if rate_limits:
            failure['rate_limits'] = rate_limits
        if request_failures:
            failure['request_failures'] = request_failures
        if claim_request_failures:
            failure['claim_request_failures'] = claim_request_failures
        state.setdefault('web_failures', {})[key] = failure
        save(state)

    @staticmethod
    def reuse_wrapped_targets(rows):
        verified = {}
        for items in rows.values():
            for item in items:
                wrapper, target = item.get('observed_url'), item.get('target_url')
                if item.get('resolution_status') == 'resolved' and isinstance(wrapper, str):
                    parsed = urlsplit(wrapper)
                    if (parsed.scheme == 'https' and parsed.hostname in ('google.com', 'www.google.com')
                            and parsed.path == '/goto' and parsed.query
                            and isinstance(target, str) and public_serp_url(target)):
                        verified.setdefault(wrapper, set()).add(target)
        for items in rows.values():
            for item in items:
                if item.get('resolution_status') != 'unresolved' or item.get('link'):
                    continue
                targets = verified.get(item.get('observed_url'), ())
                if len(targets) == 1:
                    target = next(iter(targets))
                    item.update(link=target, target_url=target, resolution_status='resolved_from_same_wrapper')

    @staticmethod
    def discovered_links(task, rows, unverified):
        found = {}
        for term, observations in rows.items():
            for item in observations:
                link = item.get('link')
                if not link or not public_serp_url(link):
                    unverified.append('target_unresolved')
                    continue
                if 'title' in task.required_capabilities and not item.get('title'):
                    unverified.append('title_missing')
                    continue
                try:
                    observed_at = timestamp(item.get('first_observed_at'))
                except (ValueError, OverflowError):
                    unverified.append('observation_time_unknown')
                    continue
                canonical_url = normalize_serp_url(link)
                identity = canonical_hash(canonical_url)
                if identity not in found or observed_at < timestamp(found[identity]['first_observed_at']):
                    found[identity] = dict(item, identity=identity, canonical_url=canonical_url, matched_term=term)
        return list(found.values())

    @staticmethod
    def retry_wrapped_targets(discovery, rows, state, save, pulse, *,
                              attempt_key='web_target_retry_attempted'):
        from .discovery import GoogleBlocked
        verified = state.get('web_target_resolutions', {})
        attempted = set(state.get(attempt_key, ()))
        pending = {}
        for items in rows.values():
            for item in items:
                wrapper = item.get('observed_url')
                if item.get('link') or not isinstance(wrapper, str) or wrapper in verified or wrapper in attempted:
                    continue
                parsed = urlsplit(wrapper)
                if (parsed.scheme == 'https' and parsed.hostname in ('google.com', 'www.google.com')
                        and parsed.path == '/goto' and parsed.query and not parsed.fragment
                        and not (parsed.username or parsed.password) and parsed.port in (None, 443)):
                    pending[wrapper] = None
        cutoff = discovery.live_collection_stop_at
        if pending and (cutoff is None or cutoff > time.time()):
            pulse()
            try:
                proxy, _ = discovery._select_proxy('openserp')
            except GoogleBlocked:
                pass
            else:
                budget = 60 if cutoff is None else min(60, cutoff - time.time())
                if budget <= 0:
                    return
                deadline = time.monotonic() + budget
                resolved, _ = discovery.transport._resolve_openserp_wrappers(
                    list(pending), proxy, deadline=deadline, search_deadline=deadline)
                pulse()
                verified.update({wrapper: public_fields(target) for wrapper, target in resolved.items()
                                 if wrapper in pending and target and public_serp_url(target)})
                state['web_target_resolutions'] = verified
                state[attempt_key] = sorted(attempted.union(pending))
        for items in [*rows.values(), *state.get('web_pages', {}).values()]:
            for item in items:
                target = verified.get(item.get('observed_url'))
                if not item.get('target_url') and target:
                    item.update(link=target, target_url=target, resolution_status='resolved')
        if verified or attempt_key in state:
            save(state)

    def followup_wrapped_targets(self, discovery, rows, state, save, pulse):
        attempted = set(state.get('web_target_retry_attempted', ()))
        if not any(not item.get('link') and item.get('observed_url') in attempted
                   for items in rows.values() for item in items):
            return
        if 'web_target_followup_at' not in state:
            state['web_target_followup_at'] = time.time() + WEB_TARGET_FOLLOWUP_DELAY
            save(state)
        retry_at = state['web_target_followup_at']
        cutoff = discovery.live_collection_stop_at
        if cutoff is not None and retry_at >= cutoff:
            return
        while (remaining := retry_at - time.time()) > 0:
            pulse()
            if self.defer_waits:
                raise KeywordTaskDeferred(retry_at)
            self.wait(min(remaining, WEB_WAIT_PULSE_SECONDS))
        self.retry_wrapped_targets(discovery, rows, state, save, pulse,
                                   attempt_key='web_target_followup_attempted')

    @staticmethod
    def web_publications(rows, state, save, pulse, *, window=None):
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
            reader = PublicationReader()
            evidence = reader(link, min(deadline, time.monotonic() + 10))
            if evidence or window is None or stopped.is_set():
                return evidence
            doi = doi_from_publication_url(link)
            if doi:
                date = reader.crossref_day(doi, min(deadline, time.monotonic() + 5))
                if outside_publication_period(date, *window, before_only=True):
                    return date, CROSSREF_BASIS
            return None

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
                        if window is not None and outside_publication_period(
                                date_value, *window, before_only=basis == CROSSREF_BASIS):
                            continue
                        item = dict(item, date=date_value, publication_basis=basis)
                    else:
                        item = dict(item, date=None)
                else:
                    item = dict(item, date=published, publication_basis='search_result_published_at')
                enriched.append(item)
            rows[term] = enriched


def trends_window_status():
    return dict(window_error='google_trends_window_coverage_unconfirmed',
                trends_coverage=dict(mode='regional_hotlist', scope_basis='current_rss_snapshot',
                    window_complete=False, upstream_exhausted=None,
                    reason='rss_snapshot_has_no_historical_window_completeness_contract'))
