"""Google News keyword-monitoring contract and source adapter."""
from __future__ import annotations

from calendar import timegm
from dataclasses import dataclass
from datetime import datetime, timezone
import re
from time import monotonic

import requests

from .discovery import MAX_FEED_BYTES, SearchDiscovery
from .google_feeds import date, parse_feed
from .middle_ingest import canonical_hash
from .serp_console import NEWS_LOCALES
from .serp_fields import normalize_serp_url, public_serp_url

PLATFORM = 'google_news'
PLATFORMS = ('google_search', 'google_news', 'google_trends', 'google_maps')
TASK_TYPE = 'keyword_search'
SOURCE_NAME = 'searchflow.google-news.keyword'
VALIDATION_DATASET = 'validation_raw'
CAPABILITIES = ('identity', 'title')
WEB_CAPABILITIES = (*CAPABILITIES, 'body')
FEED_LIMIT = 100
CURSOR_PREFIX = 'searchflow-news-v1:'
WEB_DISCOVERY_MODE = 'link_discovery'
WEB_DISCOVERY_ID_PREFIX = 'searchflow-web-link:'
IDENTIFIER = re.compile(r'[a-zA-Z0-9_-]{1,256}')
TIMESTAMP = re.compile(r'([0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2})(?:\.([0-9]{1,9}))?(Z|[+-][0-9]{2}:[0-9]{2})')


def keyword_capabilities(platform):
    if platform == 'google_search':
        from .web_discovery_snapshot import observation_snapshots_enabled
        return (*WEB_CAPABILITIES, 'metrics') if observation_snapshots_enabled() else WEB_CAPABILITIES
    return CAPABILITIES


class KeywordTaskError(ValueError):
    def __init__(self, code, *, retry=False, http_status=None, retry_after=None, partial_feed=None):
        super().__init__(code)
        self.retry = retry
        self.http_status = http_status
        self.retry_after = retry_after
        self.partial_feed = partial_feed


class KeywordTaskDeferred(RuntimeError):
    def __init__(self, retry_at):
        super().__init__('keyword_collection_deferred')
        self.retry_at = retry_at


def timestamp(value):
    match = TIMESTAMP.fullmatch(value) if isinstance(value, str) else None
    if not match:
        raise ValueError('invalid RFC3339 timestamp')
    seconds, fraction, offset = match.groups()
    if offset != 'Z' and (int(offset[1:3]) > 23 or int(offset[4:6]) > 59):
        raise ValueError('invalid RFC3339 offset')
    moment = datetime.fromisoformat(seconds + offset.replace('Z', '+00:00'))
    return timegm(moment.utctimetuple()) * 1_000_000_000 + int((fraction or '').ljust(9, '0'))


@dataclass(frozen=True)
class KeywordTask:
    task_id: str
    terms: tuple[str, ...]
    since: str
    until: str
    max_items: int
    cursor: str
    locale: str
    scope: str
    required_capabilities: tuple[str, ...]
    platform: str = PLATFORM
    source_options: dict | None = None
    web_mode: str = 'publication'

    @property
    def link_discovery(self):
        return self.platform == 'google_search' and self.web_mode == WEB_DISCOVERY_MODE

    def item_time(self, item):
        return item['first_observed_at'] if self.link_discovery else item['date']

    @classmethod
    def parse(cls, task):
        payload = task.get('payload')
        platform = task.get('source_platform', PLATFORM)
        if platform not in PLATFORMS:
            raise KeywordTaskError('unsupported_keyword_platform')
        if not isinstance(payload, dict) or payload.get('resource_kind', 'keyword') != 'keyword':
            raise KeywordTaskError('invalid_keyword_payload')
        singular = [payload['keyword']] if 'keyword' in payload else []
        plural = payload.get('keywords', [])
        if not isinstance(plural, list):
            raise KeywordTaskError('invalid_keywords')
        raw_terms = singular + plural
        if not raw_terms or any(not isinstance(term, str) or not 1 <= len(term.strip()) <= 300 for term in raw_terms):
            raise KeywordTaskError('invalid_keywords')
        terms = tuple(dict.fromkeys(term.strip() for term in raw_terms))
        since, until = payload.get('since'), payload.get('until')
        try:
            if timestamp(since) >= timestamp(until):
                raise ValueError('empty time window')
        except (ValueError, OverflowError):
            raise KeywordTaskError('invalid_keyword_window') from None
        max_items = payload.get('max_items')
        if type(max_items) is not int or max_items < 1:
            raise KeywordTaskError('invalid_keyword_limit')
        cursor = payload.get('cursor', '')
        if not isinstance(cursor, str) or len(cursor) > 2048:
            raise KeywordTaskError('invalid_keyword_cursor')
        capabilities = task.get('required_capabilities') or []
        if not isinstance(capabilities, list) or any(value not in keyword_capabilities(platform) for value in capabilities):
            raise KeywordTaskError('unsupported_keyword_capability')
        options = None
        web_mode = 'publication'
        if platform == 'google_maps':
            from .middle_maps_keyword import search_parameters
            options, locale = search_parameters(payload, terms[0])
            for term in terms[1:]:
                other, _ = search_parameters(payload, term)
                if {key: value for key, value in other.items() if key != 'query'} != {
                        key: value for key, value in options.items() if key != 'query'}:
                    raise KeywordTaskError('maps_keyword_location_mismatch')
        else:
            locale = news_locale(payload.get('region'), payload.get('language'))
            if platform == 'google_trends':
                supplied = (payload.get('options', {}), payload.get('source_options', {}))
                if (any(not isinstance(value, dict) or set(value) - {'trends_mode'}
                        or value.get('trends_mode', 'regional_hotlist') != 'regional_hotlist'
                        for value in supplied) or payload.get('conditions')):
                    raise KeywordTaskError('unsupported_trends_keyword_mode')
            elif platform == 'google_search':
                modes = set()
                for supplied in (payload.get('options', {}), payload.get('source_options', {})):
                    if supplied is None:
                        continue
                    if not isinstance(supplied, dict):
                        raise KeywordTaskError('unsupported_web_keyword_mode')
                    if 'web_mode' in supplied:
                        mode = supplied['web_mode']
                        if mode not in ('publication', WEB_DISCOVERY_MODE):
                            raise KeywordTaskError('unsupported_web_keyword_mode')
                        modes.add(mode)
                if len(modes) > 1:
                    raise KeywordTaskError('conflicting_web_keyword_mode')
                web_mode = next(iter(modes), web_mode)
                if web_mode == WEB_DISCOVERY_MODE and (
                        not all(isinstance(task.get(key), str) and IDENTIFIER.fullmatch(task[key])
                                for key in ('spec_id', 'schedule_id')) or payload.get('conditions')):
                    raise KeywordTaskError('invalid_web_discovery_scope')
        scope_parts = [task['dataset_id'], platform, task.get('schedule_id'), task.get('spec_id'), sorted(terms), locale]
        if options is not None:
            scope_parts.append({key: value for key, value in options.items() if key != 'query'})
        if web_mode == WEB_DISCOVERY_MODE:
            scope_parts.append(web_mode)
        scope = canonical_hash(scope_parts)
        return cls(task['id'], terms, since, until, max_items, cursor, locale, scope, tuple(capabilities),
                   platform, options, web_mode)


def news_locale(region, language):
    if ((region is not None and not isinstance(region, str))
            or (language is not None and not isinstance(language, str))):
        raise KeywordTaskError('invalid_keyword_locale')
    region, language = (region or '').upper(), (language or '').lower()
    language = {'zh-cn': 'zh-hans', 'zh-tw': 'zh-hant', 'zh-hk': 'zh-hant'}.get(language, language)
    if not region and not language:
        return 'US:en'
    for locale in NEWS_LOCALES:
        country, lang = locale.lower().split(':', 1)
        if region and country.upper() != region:
            continue
        if not language or lang == language or language == 'zh' and lang.startswith('zh-'):
            return locale
    raise KeywordTaskError('unsupported_keyword_locale')


def read_news(session, term, locale, *, window=None):
    """Read one fresh RSS view. A capped feed cannot prove window coverage."""
    query = term if window is None else f'({term}) after:{window[0]} before:{window[1]}'
    url = SearchDiscovery._news_url(query, locale)
    started = monotonic()
    try:
        with session.get(url, timeout=(5, 5), stream=True, allow_redirects=False) as response:
            status = response.status_code
            if status != 200:
                raise KeywordTaskError('google_news_rate_limited' if status == 429 else 'google_news_http_error',
                                       retry=status in (408, 429) or 500 <= status < 600, http_status=status,
                                       retry_after=response.headers.get('Retry-After'))
            data = bytearray()
            for chunk in response.iter_content(65_536):
                data.extend(chunk)
                if len(data) > MAX_FEED_BYTES or monotonic() - started > 15:
                    raise KeywordTaskError('google_news_feed_limit', retry=True)
    except requests.RequestException:
        raise KeywordTaskError('google_news_transport_error', retry=True) from None
    try:
        feed = parse_feed(bytes(data), PLATFORM, term, locale)
    except (ValueError, SyntaxError):
        raise KeywordTaskError('google_news_feed_invalid', retry=True) from None
    if feed['feed_item_count'] >= FEED_LIMIT:
        raise KeywordTaskError('google_news_feed_may_be_truncated', retry=True, partial_feed=feed)
    return feed


def scan(task, fetch, pulse, consumed, *, unverified=None):
    since, until = timestamp(task.since), timestamp(task.until)
    found = {}
    for term in task.terms:
        pulse()
        feed = fetch(term, task.locale)
        for issue in feed['feed_parse_issues']:
            observed = date(issue['source_value'].get('date_raw'))
            try:
                in_window = since <= timestamp(observed) < until
            except (ValueError, OverflowError):
                in_window = True
            if in_window:
                if unverified is not None:
                    unverified.append('item_unusable')
                    continue
                raise KeywordTaskError(task.platform + '_item_unusable', retry=True)
        for item in feed['news_results']:
            try:
                published = timestamp(item.get('date'))
            except (ValueError, OverflowError):
                if unverified is not None:
                    unverified.append('publication_unknown')
                    continue
                raise KeywordTaskError(task.platform + '_publication_unknown', retry=True) from None
            if not since <= published < until:
                continue
            url = item.get('link')
            if not url or not public_serp_url(url):
                if unverified is not None:
                    unverified.append('item_unusable')
                    continue
                raise KeywordTaskError(task.platform + '_item_unusable', retry=True)
            if 'title' in task.required_capabilities and not item.get('title'):
                if unverified is not None:
                    unverified.append('title_missing')
                    continue
                raise KeywordTaskError(task.platform + '_title_missing', retry=True)
            stable_url = normalize_serp_url(url)
            wrapper = item.get('google_news_link')
            observed_link = item.get('identity_seed') or (normalize_serp_url(wrapper) if wrapper else stable_url)
            identity = canonical_hash(observed_link)
            if identity not in consumed and identity not in found:
                found[identity] = dict(item, identity=identity, canonical_url=stable_url, matched_term=term)
    return sorted(found.values(), key=lambda item: (timestamp(item['date']), item['identity']))


def build_message(item, task, dataset, agent_id, seen_at=None):
    observed = seen_at or datetime.now(timezone.utc).isoformat()
    identity = item['identity']
    prefix = 'google-news' if task.platform == PLATFORM else task.platform
    content = dict(external_content_id=prefix + ':' + identity, content_type=item.get('content_type', 'search_result'),
                   source_url=item['link'], canonical_url=item['canonical_url'], status='published')
    if not task.link_discovery:
        content['published_at'] = item['date']
    capabilities = ['identity']
    if item.get('title'):
        content['title'] = item['title']
        capabilities.append('title')
    review_text = item.get('snippet')
    if (task.platform == 'google_maps' and content['content_type'] == 'review'
            and isinstance(review_text, str) and review_text.strip()):
        content.update(body_text=review_text, body_format='plain')
        capabilities.append('body')
    metadata = {key: item[key] for key in ('snippet', 'publisher', 'publisher_link',
                'original_link', 'google_news_link', 'link_status', 'source_fields',
                'publication_basis', 'page', 'observed_url', 'target_url', 'resolution_status',
                'position', 'rank_absolute') if item.get(key)}
    record_prefix = 'news-keyword' if task.platform == PLATFORM else task.platform + '-keyword'
    record_key = f'{record_prefix}:observation-2:{canonical_hash([dataset, task.task_id, identity])}'
    source_name = SOURCE_NAME if task.platform == PLATFORM else 'searchflow.' + task.platform + '.keyword'
    discovered_at = observed
    if task.link_discovery:
        discovered_at = item['first_observed_at']
        content['external_content_id'] = WEB_DISCOVERY_ID_PREFIX + identity
        metadata.update(time_basis='first_observed_at', first_observed_at=discovered_at,
                        publication_time_status='unknown')
        snippet = item.get('snippet')
        if isinstance(snippet, str) and snippet.strip():
            content.update(body_text=snippet, body_format='plain')
            capabilities.append('body')
            metadata.update(body_source='google_search_snippet', body_description='Google搜索摘要，非网页全文',
                            is_full_page_body=False)
        content['status'] = 'active'
        content['metadata'] = {key: metadata[key] for key in (
            'time_basis', 'first_observed_at', 'publication_time_status')}
        if 'body' in capabilities:
            content['metadata'].update({key: metadata[key] for key in (
                'body_source', 'body_description', 'is_full_page_body')})
        content['platform_payload'] = dict(
            schema_version='searchflow-web-link-discovery-1', scope=task.scope, task_id=task.task_id,
            identity=identity, canonical_url=item['canonical_url'], source_url=item['link'],
            title=item.get('title'), snippet=item.get('snippet'), matched_keyword=item['matched_term'],
            first_observed_at=discovered_at, time_basis='first_observed_at',
            published_at=None, publication_time_status='unknown', body_source='google_search_snippet',
            body_description='Google搜索摘要，非网页全文', is_full_page_body=False)
        source_name = 'searchflow.google_search.link_discovery'
        record_key = f'web-link-discovery:observation-2:{canonical_hash([dataset, task.task_id, task.scope, identity])}'
    source = dict(source_platform=task.platform, source_name=source_name,
                  source_record_key=record_key,
                  payload_hash='sha256:' + canonical_hash([content, metadata]),
                  received_at=observed, collection_task_id=task.task_id)
    return dict(schema_version='whale.ingest.v1', dataset_id=dataset, source=source,
                content=content, provided_capabilities=capabilities,
                discovery=dict(collector=agent_id, acquisition_type='crawler', discovered_at=discovered_at,
                               source_url=item['link'], metadata=dict(metadata, matched_keyword=item['matched_term'])))
