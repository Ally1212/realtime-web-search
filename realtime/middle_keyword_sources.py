"""Source-specific monitoring scans; observation times never become publication times."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timezone, timedelta
import math
from pathlib import Path
import re
import threading
import time
from collections import Counter
from uuid import uuid4
from urllib.parse import urlencode, urlsplit

from psycopg.types.json import Jsonb
import requests

from .campaign_store import google_page_retry_delay
from .google_feeds import parse_feed
from .keyword_serp_snapshot import PAGE_LIMIT, SNAPSHOT_VERSION
from .keyword_proxy_round import WEB_PROXY_FAILURES, WebProxyRound
from .live_collection import WEB_PERMANENT_BLOCK_CODES, web_rate_retry_time
from .middle_keyword import KeywordTaskDeferred, KeywordTaskError, read_news, scan, timestamp
from .middle_keyword_publication import CROSSREF_BASIS, PublicationReader, doi_from_publication_url, outside_publication_period
from .middle_ingest import canonical_hash, retry_delay
from .serp_fields import normalize_serp_url, public_fields, public_serp_url

WEB_ADMISSION_DEFERRALS = {
    'google_proxy_unavailable', 'google_provider_cooling', 'google_web_circuit_open', 'google_web_rate_wait',
    'google_query_inflight',
}
WEB_PAGE_RETRY_REASONS = WEB_ADMISSION_DEFERRALS | WEB_PROXY_FAILURES | {
    'google_http_403', 'google_http_429', 'google_timeout', 'google_transport_error', 'openserp_unavailable',
    'openserp_proxy_unavailable',
}
WEB_PAGE_REFUSALS = (WEB_PERMANENT_BLOCK_CODES - {'google_http_403'}) | {'google_javascript_required'}
WEB_PAGE_REQUEST_RETRIES = 2
WEB_CAPTCHA_MAX_DELAY_SECONDS = 1800
WEB_WAIT_PULSE_SECONDS = 10
WEB_SCAN_BUDGET_SECONDS = 900
WEB_TARGET_RETRY_BUDGET = 5
WEB_QUERY_VERSION = 'plain-keyword-v2'
WEB_PROXY_RETRY_TASK = Path('/app/state/web-proxy-retry-task-id')
NEWS_WINDOW_REQUEST_LIMIT = 64
NEWS_WINDOW_SECONDS = 120
NEWS_TRANSIENT_RETRIES = 2
NEWS_RETRY_WINDOW_SECONDS = 900
DAY_NS = 86_400_000_000_000
EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def continuous_web_proxy_retry(task_id):
    try:
        return WEB_PROXY_RETRY_TASK.read_text(encoding='ascii').strip() == task_id
    except (OSError, UnicodeError):
        return False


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
    def __init__(self, platform, session, *, wait=time.sleep, defer_waits=False, quantity_first=False):
        self.platform = platform
        self.session = session
        self.wait = wait
        self.defer_waits = defer_waits
        self.quantity_first = quantity_first
        self.delivered_links = lambda identities: set()

    def scan(self, task, pulse, consumed, state, save):
        if self.platform == 'google_maps':
            return self.maps(task, pulse, consumed, state, save)
        if self.platform in ('google_news', 'google_trends'):
            with renewed(pulse):
                if self.platform == 'google_news':
                    feeds = self.news_windows(task, pulse, state, save)
                    unverified = []
                    items = scan(task, lambda term, locale: feeds[term], pulse, consumed, unverified=unverified)
                    if unverified:
                        state['news_unverified_items'] = dict(Counter(unverified))
                        state['window_error'] = state['window_error'] or 'google_news_' + unverified[0]
                    else:
                        state.pop('news_unverified_items', None)
                    save(state)
                    return items
                self._trends_snapshots = {}
                prior_observations = {}
                for row in state.get('rows', []):
                    payload = row['payload']
                    content = payload['content']
                    fields = payload['discovery']['metadata'].get('source_fields', {})
                    region = fields.get('geo') or fields.get('topic', {}).get('geo')
                    seed = [region, content.get('title'), content.get('published_at')]
                    if canonical_hash(seed) == row['identity']:
                        key = (region, seed[1], timestamp(seed[2]))
                        if key in prior_observations and prior_observations[key] != seed:
                            raise KeywordTaskError('google_trends_observation_identity_conflict')
                        prior_observations[key] = seed
                state.update(trends_window_status())
                save(state)

                def fetch_trends(term, locale):
                    feed = self.trends(term, locale, window=(task.since, task.until))
                    for item in feed['news_results']:
                        seed = item.get('identity_seed')
                        if prior_observations and isinstance(seed, list) and len(seed) == 3:
                            try:
                                key = (seed[0], item.get('title'), timestamp(item.get('date')))
                            except (ValueError, OverflowError):
                                continue
                            if key in prior_observations:
                                item['identity_seed'] = prior_observations[key]
                    if feed.get('snapshot_observation'):
                        proof = state['trends_coverage']
                        proof['scope_basis'] = 'current_rss_and_official_html_snapshots'
                        proof['reason'] = 'snapshots_have_no_historical_window_completeness_contract'
                        proof.setdefault('observations', {})[term] = feed['snapshot_observation']
                        save(state)
                    return feed

                return scan(task, fetch_trends, pulse, consumed)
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
                    while cache.get('retry_at', 0) > time.time():
                        pulse()
                        if self.defer_waits:
                            raise KeywordTaskDeferred(cache['retry_at'])
                        waiting_at = time.monotonic()
                        self.wait(max(0, min(WEB_WAIT_PULSE_SECONDS, cache['retry_at'] - time.time())))
                        stop_at += time.monotonic() - waiting_at
                    if requests_made >= NEWS_WINDOW_REQUEST_LIMIT or time.monotonic() >= stop_at:
                        window_error = 'google_news_window_budget_exceeded'
                        unconfirmed.append(dict(since=window[0], until=window[1], reason=window_error))
                        continue
                    requests_made += 1
                    try:
                        feed = read_news(self.session, term, task.locale, window=window)
                    except KeywordTaskError as exc:
                        capped = str(exc) == 'google_news_feed_may_be_truncated'
                        if capped and exc.partial_feed is not None:
                            capped_feeds = cache.setdefault('capped_feeds', {})
                            if key not in capped_feeds:
                                items = [item for item in exc.partial_feed['news_results'] if item.get('date')
                                         and ('title' not in task.required_capabilities or item.get('title'))]
                                capped_feeds[key] = dict(term=term, items=items)
                                save(state)
                        transient = exc.retry and (exc.http_status in (408, 429)
                            or isinstance(exc.http_status, int) and 500 <= exc.http_status < 600
                            or str(exc) == 'google_news_transport_error')
                        if transient:
                            failures = cache.setdefault('transient_failures', {})
                            failures[key] = failures.get(key, 0) + 1
                            deadline = cache.setdefault('retry_deadline', time.time() + NEWS_RETRY_WINDOW_SECONDS)
                            retry_at = time.time() + retry_delay(
                                failures[key], exc.retry_after, minimum=60 * 2 ** min(failures[key] - 1, 3))
                            if failures[key] <= NEWS_TRANSIENT_RETRIES and retry_at <= deadline:
                                cache['retry_at'] = retry_at
                                save(state)
                                pending.insert(0, (lower, upper))
                                continue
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
            for observed in cache.get('capped_feeds', {}).values():
                if observed['term'] == term:
                    results.extend(observed['items'])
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
        from .maps_provider import CITIES, search_reviews
        from .middle_maps_keyword import review_feed
        from .product import ProductError
        coverage = state.setdefault('maps_coverage', {})
        resolutions = state.setdefault('maps_location_resolutions', {})
        items = {}
        window_error = None
        with renewed(pulse):
            for term in task.terms:
                pulse()
                parameters = dict(task.source_options, query=term)
                geocode_region = parameters.pop('geocode_region', '')
                try:
                    if not parameters.get('location') and (geocode_region or parameters.get('city') not in CITIES):
                        from .maps_location import resolve
                        if term not in resolutions:
                            resolutions[term] = resolve(parameters['city'], region=geocode_region,
                                                        language=parameters['language'])
                            save(state)
                        parameters['location'] = resolutions[term]['location']
                    result = search_reviews(parameters, keep_partial=True)
                except ProductError as exc:
                    if exc.code == 'maps_timeout':
                        result = dict(coverage=dict(provider_timed_out=True, coverage_complete=False), places=[])
                    else:
                        coverage[term] = dict(error=exc.code)
                        window_error = window_error or KeywordTaskError(exc.code, retry=True)
                        save(state)
                        continue
                coverage[term] = dict(
                    response_hash=result.get('response_hash'), coverage=result.get('coverage'),
                    places=[dict(data_id=place.get('data_id'),
                                 review_count=(place.get('source_fields') or {}).get('review_count'),
                                 review_count_explicit_zero=(place.get('source_fields') or {}).get(
                                     'review_count_explicit_zero') is True,
                                 primary_count=len((place.get('source_fields') or {}).get('user_reviews') or []),
                                 extended_count=len((place.get('source_fields') or {}).get('user_reviews_extended') or []))
                            for place in result.get('places', [])],
                )
                try:
                    feed = review_feed(result, term, keep_partial=True)
                    review_times = [timestamp(item['date']) for item in feed['news_results']]
                    coverage[term]['visible_review_window'] = dict(
                        verified_reviews=len(review_times),
                        at_or_before_since=sum(value <= timestamp(task.since) for value in review_times),
                        after_until=sum(value > timestamp(task.until) for value in review_times),
                    )
                    coverage_error = feed.get('coverage_error')
                    if feed.get('review_collection_limits'):
                        coverage[term]['review_collection_limits'] = feed['review_collection_limits']
                    matching = scan(replace(task, terms=(term,)), lambda term, locale: feed, pulse, consumed,
                                    unverified=[] if coverage_error else None)
                    for item in matching:
                        items.setdefault(item['identity'], item)
                    if coverage_error:
                        coverage[term]['error'] = coverage_error
                        window_error = window_error or KeywordTaskError(coverage_error, retry=True)
                except KeywordTaskError as exc:
                    coverage[term]['error'] = str(exc)
                    window_error = window_error or exc
                save(state)

        previous = state.get('maps_partial_items', state.get('maps_timeout_items', []))
        retained = {item['identity']: item for item in previous}
        for identity, item in items.items():
            retained.setdefault(identity, item)
        if window_error is not None or 'window_error' in state:
            state.update(window_error=str(window_error) if window_error is not None else None,
                         window_retry=window_error.retry if window_error is not None else True)
            save(state)
        return sorted(retained.values(), key=lambda item: (timestamp(item['date']), item['identity']))

    def trends(self, term, locale, *, window=None):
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
        if articles:
            if window is None:
                return dict(news_results=articles, feed_parse_issues=[])
            lower, upper = (timestamp(value) for value in window)
            for item in articles:
                try:
                    if lower <= timestamp(item['date']) < upper:
                        return dict(news_results=articles, feed_parse_issues=[])
                except (ValueError, OverflowError):
                    continue
        return self.trends_snapshot(term, locale)

    def trends_snapshot(self, term, locale):
        import hashlib
        import json
        snapshots = getattr(self, '_trends_snapshots', {})
        self._trends_snapshots = snapshots
        region = locale.split(':')[0]
        url = 'https://trends.google.com/trending?' + urlencode(dict(geo=region, hours=168))
        if region not in snapshots:
            try:
                with self.session.get(url, timeout=(5, 20), stream=True, allow_redirects=False) as response:
                    if response.status_code != 200:
                        raise KeywordTaskError('google_trends_snapshot_http_error',
                            retry=response.status_code in (408, 429) or 500 <= response.status_code < 600,
                            http_status=response.status_code)
                    from .discovery import SearchDiscovery
                    body = SearchDiscovery._read_limited(response)
                text = body.decode('utf-8')
                match = re.search(r"AF_initDataCallback\(\{key: 'ds:0', hash: '[^']*', data:(.*?), sideChannel: \{\}\}\);", text)
                if match is None:
                    raise ValueError('missing_snapshot')

                def reject_constant(value):
                    raise ValueError('invalid_json_constant')

                payload = json.loads(match.group(1), parse_constant=reject_constant)
                if (not isinstance(payload, list) or len(payload) != 2 or payload[0] is not None
                        or not isinstance(payload[1], list) or len(payload[1]) > 20000):
                    raise ValueError('invalid_snapshot')
                rows = payload[1]
                for row in rows:
                    if (not isinstance(row, list) or len(row) != 13 or not isinstance(row[0], str)
                            or not row[0].strip() or not isinstance(row[2], str)
                            or not isinstance(row[9], list) or not all(isinstance(alias, str) for alias in row[9])):
                        raise ValueError('invalid_snapshot_row')
                    for position in (3, 4):
                        stamp = row[position]
                        if position == 4 and stamp is None:
                            continue
                        if not isinstance(stamp, list) or len(stamp) != 1 or type(stamp[0]) is not int:
                            raise ValueError('invalid_snapshot_date')
                        datetime.fromtimestamp(stamp[0], timezone.utc)
                    if row[4] is not None and row[4][0] < row[3][0]:
                        raise ValueError('invalid_snapshot_date_order')
                snapshots[region] = dict(rows=rows, response_sha256=hashlib.sha256(body).hexdigest(),
                                         observed_at=datetime.now(timezone.utc).isoformat())
            except KeywordTaskError:
                raise
            except requests.RequestException:
                raise KeywordTaskError('google_trends_snapshot_transport_error', retry=True) from None
            except (ValueError, OverflowError, OSError):
                raise KeywordTaskError('google_trends_snapshot_invalid', retry=True) from None
        snapshot = snapshots[region]
        articles = []
        for index, row in enumerate(snapshot['rows']):
            aliases = [alias for alias in row[9] if alias.strip().casefold() == term.strip().casefold()]
            title_match = matches(term, row[0])
            if row[2] != region or not (title_match or aliases):
                continue
            started = datetime.fromtimestamp(row[3][0], timezone.utc).isoformat()
            ended = datetime.fromtimestamp(row[4][0], timezone.utc).isoformat() if row[4] else None
            reference = 'https://trends.google.com/trends/explore?' + urlencode(dict(q=row[0], geo=region))
            articles.append(dict(title=row[0], date=started, link=reference, content_type='trend',
                identity_seed=[region, row[0], started],
                publication_basis='trending_now_started_at_observed_mapping',
                source_fields=dict(source_html_url=url, response_sha256=snapshot['response_sha256'],
                    observed_at=snapshot['observed_at'], row_index=index, raw_row=row, geo=region,
                    started_at=started, ended_at=ended, stable_event_id=None,
                    identity_basis='observed_region_title_started_not_stable_event',
                    match_basis='title_word_match' if title_match else 'trend_breakdown_exact',
                    matched_aliases=aliases, reference_url_generated=True)))
        return dict(news_results=articles, feed_parse_issues=[], snapshot_observation=dict(
            source_url=url, response_sha256=snapshot['response_sha256'], observed_at=snapshot['observed_at'],
            row_count=len(snapshot['rows']), matching_rows=len(articles), stable_event_id=None,
            window_complete=False, upstream_exhausted=None, schema_basis='observed_embedded_json_not_public_api'))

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
        discovery.continuous_web_proxy_retry = self.defer_waits and continuous_web_proxy_retry(source_claim)
        discovery.transport.google_goto_wait_limit_seconds = 25
        discovery.transport.capture_keyword_observations = True
        quantity_first = task.link_discovery and self.quantity_first
        discovery.transport.defer_keyword_wrappers = quantity_first
        rows = {}
        try:
            with renewed(pulse) as healthy:
                discovery.should_continue = healthy
                if state.get('web_query_version') != WEB_QUERY_VERSION:
                    state['web_query_version'] = WEB_QUERY_VERSION
                    state.pop('web_pages', None)
                    state.pop('web_failures', None)
                    state.pop('web_proxy_rounds', None)
                    state.pop('web_publications', None)
                    state.pop('web_publication_attempts', None)
                    save(state)
                if state.get('web_snapshot_version') != SNAPSHOT_VERSION or 'web_pages' not in state:
                    state['web_snapshot_version'] = SNAPSHOT_VERSION
                    state['web_snapshot_terms'] = task.terms
                    state['web_pages'] = {}
                    state['web_page_times'] = {}
                    state.pop('web_partial_pages', None)
                    state.pop('web_scan_skips', None)
                    state.pop('web_proxy_rounds', None)
                    save(state)
                if 'web_scan_deadline' not in state:
                    recovery_at = max((failure.get('retry_at', 0)
                                       for failure in state.get('web_failures', {}).values()
                                       if failure.get('reason') in ('google_captcha', 'google_http_403', 'google_http_429')
                                       and not failure.get('refused')),
                                      default=0)
                    state['web_scan_deadline'] = max(time.time(), recovery_at) + WEB_SCAN_BUDGET_SECONDS
                    save(state)
                discovery.live_collection_stop_at = state['web_scan_deadline']
                skipped = state.setdefault('web_scan_skips', [])
                page_error = 'google_search_page_unconfirmed' if skipped else None
                page_retry = True
                stop_requests = False
                state.pop('web_stop_reason', None)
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
                            if self.defer_waits and not quantity_first and (
                                    page < PAGE_LIMIT or term != task.terms[-1]):
                                raise KeywordTaskDeferred(time.time())
                        rows[term].extend(dict(result, link=result.get('target_url', result.get('link')),
                                               first_observed_at=state.get('web_page_times', {}).get(key))
                                          for result in results)
                        if quantity_first and self.web_quantity_met(task, rows, consumed):
                            state['web_stop_reason'] = 'max_items_reached'
                            break
                    if state.get('web_stop_reason') == 'max_items_reached':
                        break
                self.reuse_wrapped_targets(rows)
                if not quantity_first or (
                        state.get('web_stop_reason') != 'max_items_reached' and not self.web_quantity_met(task, rows, consumed)):
                    self.retry_wrapped_targets(discovery, rows, state, save, pulse,
                                               budget_limit=WEB_TARGET_RETRY_BUDGET if task.link_discovery else 60)
                if not task.link_discovery:
                    unchecked = self.web_publications(rows, state, save, pulse,
                                                      window=(timestamp(task.since), timestamp(task.until)))
                    if unchecked and self.defer_waits:
                        raise KeywordTaskDeferred(time.time())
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
                if quantity_first:
                    coverage['snapshot_complete'] = coverage['missing_pages'] == 0 and not state['web_window_error']
                    if state.get('web_stop_reason') != 'max_items_reached':
                        if self.web_quantity_met(task, rows, consumed):
                            state['web_stop_reason'] = 'max_items_reached'
                        else:
                            state['web_stop_reason'] = 'upstream_blocked' if page_error else (
                                'unresolved_targets' if unverified else 'page_budget_exhausted')
            return items
        finally:
            discovery.close()
            with store.connect() as db:
                db.execute("UPDATE campaigns SET status='stopped',updated_at=now() WHERE id=%s", (campaign_id,))

    def web_page(self, discovery, query, page, state, key, pulse, save):
        proxy_round = WebProxyRound.bind(discovery, state, key, save)
        try:
            return self._web_page(discovery, query, page, state, key, pulse, save, proxy_round)
        finally:
            if proxy_round is not None:
                discovery.web_proxy_round = None

    def _web_page(self, discovery, query, page, state, key, pulse, save, proxy_round):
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
        if proxy_round is not None and self.defer_waits and deadline <= time.time():
            deadline = time.time() + WEB_SCAN_BUDGET_SECONDS
            discovery.live_collection_stop_at = deadline
        step_deadline = time.time() + WEB_SCAN_BUDGET_SECONDS
        cooperative_pool = proxy_round is not None and self.defer_waits
        continuous_pool = cooperative_pool and proxy_round.continuous
        while True:
            retry_at = state.get('web_failures', {}).get(key, {}).get('retry_at', 0)
            pulse()
            now = time.time()
            if cooperative_pool and now >= step_deadline:
                raise KeywordTaskDeferred(max(now, retry_at))
            if now >= deadline:
                if continuous_pool:
                    raise KeywordTaskDeferred(max(now, retry_at))
                raise KeywordTaskError('google_search_page_unconfirmed', retry=True)
            if retry_at > now:
                if retry_at >= deadline and not continuous_pool:
                    raise KeywordTaskError('google_search_page_unconfirmed', retry=True)
                if self.defer_waits:
                    raise KeywordTaskDeferred(retry_at)
                self.wait(min(WEB_WAIT_PULSE_SECONDS, retry_at - now))
                continue
            attempts += 1
            if continuous_pool:
                discovery.live_collection_stop_at = min(deadline, step_deadline)
            try:
                results = [dict(result.serp_fields, link=result.url, page=page)
                           for result in discovery._discover_google_page(query, page)]
            except Exception as exc:
                reason = exc.reason if isinstance(exc, GoogleBlocked) else type(exc).__name__
                if getattr(exc, 'captcha', False):
                    reason = 'google_captcha'
                if continuous_pool and reason == 'search_deadline_exceeded':
                    raise KeywordTaskDeferred(max(time.time(), retry_at)) from None
                exhausted = (proxy_round is not None and proxy_round.exhausted()
                             and (reason in WEB_PROXY_FAILURES or reason == 'google_proxy_unavailable'))
                proxy_failover = proxy_round is not None and proxy_round.data and reason in WEB_PROXY_FAILURES
                if exhausted or proxy_failover:
                    self.web_failure(state, key, page, reason, attempts, save, rate_limits=rate_limits,
                                     request_failures=request_failures,
                                     claim_request_failures=requests_this_scan if self.defer_waits else 0)
                    if exhausted:
                        proxy_round.finish_exhausted(state['web_failures'][key], defer=self.defer_waits)
                    proxy_round.prepare()
                    deadline = discovery.live_collection_stop_at
                    continue
                captcha_recoveries = recoveries.get(key, 0)
                recover_captcha = reason == 'google_captcha' and (
                    (captcha_recoveries == 0 and len(recoveries) < PAGE_LIMIT)
                    or (captcha_recoveries == 1 and self.defer_waits)
                )
                retryable = reason == 'google_captcha' or reason not in WEB_PAGE_REFUSALS
                admission = reason in WEB_ADMISSION_DEFERRALS
                if not admission and reason in WEB_PAGE_RETRY_REASONS:
                    request_failures += 1
                    requests_this_scan += 1
                retry_here = recover_captcha or (
                    retryable and reason in WEB_PAGE_RETRY_REASONS
                    and (admission or requests_this_scan <= WEB_PAGE_REQUEST_RETRIES))
                pool_retry = continuous_pool and reason in proxy_round.retry_reasons
                retry_here = retry_here or pool_retry
                now = time.time()
                retry_at = None
                captcha_failures = None
                if reason == 'google_captcha':
                    previous = state.get('web_failures', {}).get(key, {})
                    captcha_failures = previous.get('captcha_failures', int(previous.get('reason') == 'google_captcha')) + 1
                    delay = min(google_page_retry_delay(captcha_failures), WEB_CAPTCHA_MAX_DELAY_SECONDS)
                    retry_at = now + delay
                    if recover_captcha and captcha_recoveries == 0:
                        deadline += delay
                        discovery.live_collection_stop_at = deadline
                        state['web_scan_deadline'] = deadline
                elif reason == 'google_http_429':
                    rate_limits += 1
                    retry_at = web_rate_retry_time(now, rate_limits, getattr(exc, 'retry_after', None))
                elif retryable and reason in WEB_PAGE_RETRY_REASONS:
                    if (retry_here and reason in WEB_PROXY_FAILURES
                            and discovery.proxy_pool and discovery.proxy_profile != 'direct'):
                        delay = 0
                    elif reason == 'google_query_inflight':
                        delay = 3
                    elif admission:
                        hint = (discovery.proxy_wait_seconds if reason == 'google_proxy_unavailable'
                                else getattr(exc, 'retry_after_seconds', None))
                        delay = max(1, hint) if type(hint) in (int, float) and math.isfinite(hint) and hint > 0 else 60
                    else:
                        delay = google_page_retry_delay(request_failures, error=reason)
                    retry_at = now + delay
                if reason in ('google_captcha', 'google_http_403'):
                    hint = getattr(exc, 'retry_after', None)
                    if type(hint) in (int, float) and math.isfinite(hint):
                        retry_at = max(retry_at, hint)
                if recover_captcha and (captcha_recoveries == 0 or retry_at < deadline):
                    recoveries[key] = captcha_recoveries + 1
                if pool_retry:
                    proxy_round.postpone(retry_at)
                    deadline = discovery.live_collection_stop_at
                self.web_failure(state, key, page, reason, attempts, save,
                                 retry_at=retry_at, refused=not retryable, rate_limits=rate_limits,
                                 captcha_failures=captcha_failures,
                                 request_failures=request_failures,
                                 claim_request_failures=requests_this_scan if self.defer_waits else 0)
                if pool_retry and proxy_round.exhausted():
                    proxy_round.finish_exhausted(state['web_failures'][key], defer=self.defer_waits)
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
                if proxy_round is not None:
                    proxy_round.clear()
                return snapshot

    @staticmethod
    def web_failure(state, key, page, reason, attempts, save, *, retry_at=None, refused=False,
                    rate_limits=0, request_failures=0, claim_request_failures=0, captcha_failures=None):
        failures = state.setdefault('web_failures', {})
        if captcha_failures is None:
            previous = failures.get(key, {})
            captcha_failures = previous.get('captcha_failures', int(previous.get('reason') == 'google_captcha'))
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
        if captcha_failures:
            failure['captcha_failures'] = captcha_failures
        if request_failures:
            failure['request_failures'] = request_failures
        if claim_request_failures:
            failure['claim_request_failures'] = claim_request_failures
        failures[key] = failure
        save(state)

    def discovered_links(self, task, rows, unverified):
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
                if self.quantity_first and 'body' in task.required_capabilities:
                    snippet = item.get('snippet')
                    if not isinstance(snippet, str) or not snippet.strip():
                        unverified.append('body_missing')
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

    def web_quantity_met(self, task, rows, consumed):
        identities = {item['identity'] for item in self.discovered_links(task, rows, [])} - consumed
        return len(identities) >= task.max_items and len(
            identities - self.delivered_links(identities)) >= task.max_items

    @staticmethod
    def retry_wrapped_targets(discovery, rows, state, save, pulse, *, budget_limit=60):
        from .discovery import GoogleBlocked
        verified = state.get('web_target_resolutions', {})
        attempted = set(state.get('web_target_retry_attempted', ()))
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
                budget = budget_limit if cutoff is None else min(budget_limit, cutoff - time.time())
                if budget <= 0:
                    return
                deadline = time.monotonic() + budget
                resolved, _ = discovery.transport._resolve_openserp_wrappers(
                    list(pending), proxy, deadline=deadline, search_deadline=deadline)
                pulse()
                verified.update({wrapper: public_fields(target) for wrapper, target in resolved.items()
                                 if wrapper in pending and target and public_serp_url(target)})
                state['web_target_resolutions'] = verified
                state['web_target_retry_attempted'] = sorted(attempted.union(pending))
        for items in [*rows.values(), *state.get('web_pages', {}).values()]:
            for item in items:
                target = verified.get(item.get('observed_url'))
                if not item.get('target_url') and target:
                    item.update(link=target, target_url=target, resolution_status='resolved')
        if verified or 'web_target_retry_attempted' in state:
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
    def web_publications(rows, state, save, pulse, *, window=None):
        resolved = state.setdefault('web_publications', {})
        attempts = state.setdefault('web_publication_attempts', {})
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
                return False, None
            reader = PublicationReader()
            evidence = reader(link, min(deadline, time.monotonic() + 10))
            doi = doi_from_publication_url(link) if not evidence and window is not None and not stopped.is_set() else None
            if doi:
                date = reader.crossref_day(doi, min(deadline, time.monotonic() + 5))
                if outside_publication_period(date, *window, before_only=True):
                    evidence = date, CROSSREF_BASIS
            return True, evidence

        if pending:
            ordered = sorted(pending, key=lambda link: attempts.get(link, 0))
            with ThreadPoolExecutor(max_workers=3, thread_name_prefix='keyword-publication') as workers:
                futures = {workers.submit(read, link): link for link in ordered}
                try:
                    for future in as_completed(futures):
                        pulse()
                        started, date = future.result()
                        if not started:
                            continue
                        link = futures[future]
                        if date:
                            resolved[link] = date
                            attempts.pop(link, None)
                        else:
                            attempts[link] = attempts.get(link, 0) + 1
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
        return any(link not in resolved and not attempts.get(link, 0) for link in pending)


def trends_window_status():
    return dict(window_error='google_trends_window_coverage_unconfirmed',
                trends_coverage=dict(mode='regional_hotlist', scope_basis='current_rss_snapshot',
                    window_complete=False, upstream_exhausted=None,
                    reason='rss_snapshot_has_no_historical_window_completeness_contract'))
