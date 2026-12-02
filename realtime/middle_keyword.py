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
PLATFORMS = ('google_search', 'google_news', 'google_trends')
TASK_TYPE = 'keyword_search'
SOURCE_NAME = 'searchflow.google-news.keyword'
VALIDATION_DATASET = 'validation_raw'
CAPABILITIES = ('identity', 'title')
FEED_LIMIT = 100
CURSOR_PREFIX = 'searchflow-news-v1:'
IDENTIFIER = re.compile(r'[a-zA-Z0-9_-]{1,256}')
TIMESTAMP = re.compile(r'([0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2})(?:\.([0-9]{1,9}))?(Z|[+-][0-9]{2}:[0-9]{2})')


class KeywordTaskError(ValueError):
    def __init__(self, code, *, retry=False):
        super().__init__(code)
        self.retry = retry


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
        if not isinstance(capabilities, list) or any(value not in CAPABILITIES for value in capabilities):
            raise KeywordTaskError('unsupported_keyword_capability')
        locale = news_locale(payload.get('region'), payload.get('language'))
        scope = canonical_hash([task['dataset_id'], platform, task.get('schedule_id'), task.get('spec_id'), sorted(terms), locale])
        return cls(task['id'], terms, since, until, max_items, cursor, locale, scope, tuple(capabilities), platform)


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


def read_news(session, term, locale):
    """Read one fresh RSS view. A capped feed cannot prove window coverage."""
    url = SearchDiscovery._news_url(term, locale)
    started = monotonic()
    try:
        with session.get(url, timeout=(5, 5), stream=True, allow_redirects=False) as response:
            if response.status_code != 200:
                raise KeywordTaskError('google_news_http_error', retry=True)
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
        raise KeywordTaskError('google_news_feed_may_be_truncated', retry=True)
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
                   source_url=item['link'], canonical_url=item['canonical_url'],
                   status='published', published_at=item['date'])
    capabilities = ['identity']
    if item.get('title'):
        content['title'] = item['title']
        capabilities.append('title')
    metadata = {key: item[key] for key in ('snippet', 'publisher', 'publisher_link',
                'original_link', 'google_news_link', 'link_status', 'source_fields',
                'publication_basis', 'page', 'observed_url', 'target_url', 'resolution_status',
                'position', 'rank_absolute') if item.get(key)}
    record_prefix = 'news-keyword' if task.platform == PLATFORM else task.platform + '-keyword'
    record_key = f'{record_prefix}:{identity}'
    if dataset != VALIDATION_DATASET:
        record_key = f'{record_prefix}:{dataset}:{identity}'
    source = dict(source_platform=task.platform, source_name=(SOURCE_NAME if task.platform == PLATFORM else 'searchflow.' + task.platform + '.keyword'),
                  source_record_key=record_key,
                  payload_hash='sha256:' + canonical_hash([content, metadata]),
                  received_at=observed, collection_task_id=task.task_id)
    return dict(schema_version='whale.ingest.v1', dataset_id=dataset, source=source,
                content=content, provided_capabilities=capabilities,
                discovery=dict(collector=agent_id, acquisition_type='crawler', discovered_at=observed,
                               source_url=item['link'], metadata=dict(metadata, matched_keyword=item['matched_term'])))
