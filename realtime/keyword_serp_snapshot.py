"""Public search observations kept independently of resolved destination URLs."""
from __future__ import annotations

import re
from urllib.parse import parse_qsl, urlsplit

from .serp_fields import public_fields, public_serp_url

SNAPSHOT_VERSION = 1
PAGE_LIMIT = 11
PRIVATE_QUERY_FIELD = re.compile(r'token|password|secret|api[_-]?key|authorization|credential', re.I)
FIELDS = ('title', 'snippet', 'position', 'rank_absolute', 'observed_url', 'target_url', 'resolution_status')
PUBLIC_PAGE_ERRORS = frozenset({
    'google_captcha', 'google_consent', 'google_javascript_required', 'google_http_403',
    'google_http_429', 'google_query_inflight', 'google_web_rate_wait', 'google_web_circuit_open',
    'google_timeout', 'openserp_incomplete_page', 'openserp_unavailable',
})


def observed_url(value):
    if not isinstance(value, str) or not value or any(char.isspace() for char in value):
        return None
    try:
        parsed = urlsplit(value)
        if (parsed.scheme == 'https' and parsed.hostname in ('google.com', 'www.google.com')
                and parsed.path.rstrip('/') in ('/goto', '/url')
                and not (parsed.username or parsed.password or parsed.fragment)
                and parsed.port in (None, 443)):
            keys = [key for key, _ in parse_qsl(parsed.query, keep_blank_values=True)]
            if all(key == 'token' or not PRIVATE_QUERY_FIELD.search(key) for key in keys):
                return value
            return public_fields(value)
        if public_serp_url(value):
            return public_fields(value)
    except ValueError:
        pass
    return None


def observation(item, target, page):
    original = observed_url(item.get('url'))
    target = observed_url(target) if target and public_serp_url(target) else None
    position = item.get('position')
    absolute = position.get('absolute') if isinstance(position, dict) else None
    rank = item.get('rank')
    return dict(
        title=public_fields(item['title']) if isinstance(item.get('title'), str) else None,
        snippet=public_fields(item['snippet']) if isinstance(item.get('snippet'), str) else None,
        position=rank if type(rank) is int and rank > 0 else None,
        rank_absolute=absolute if type(absolute) is int and absolute > 0 else None,
        page=page, observed_url=original, target_url=target,
        resolution_status='unresolved' if not target else 'direct' if target == original else 'resolved',
        published_at=item.get('published_at') if isinstance(item.get('published_at'), str) else None,
    )


def task_snapshot(state):
    if state.get('web_snapshot_version') != SNAPSHOT_VERSION:
        return None
    pages = []
    missing = []
    failed = []
    failures = state.get('web_failures', {})
    for term in state['web_snapshot_terms']:
        for page in range(1, PAGE_LIMIT + 1):
            key = f'{term}:{page}'
            complete = key in state['web_pages']
            if not complete:
                missing.append(dict(keyword=term, page=page))
                if key in failures:
                    reason = failures[key]['reason']
                    failed.append(dict(keyword=term, page=page,
                                       reason=reason if reason in PUBLIC_PAGE_ERRORS else 'page_unconfirmed'))
            rows = state['web_pages'].get(key) if complete else state.get('web_partial_pages', {}).get(key)
            if rows is not None:
                results = [{name: row.get(name) for name in FIELDS} for row in rows]
                pages.append(dict(keyword=term, page=page, results=results,
                                  status='complete' if complete else 'partial',
                                  observed_at=state.get('web_page_times', {}).get(key)))
    return dict(
        version=SNAPSHOT_VERSION, status='partial' if missing else 'complete',
        observed_count=sum(len(page['results']) for page in pages),
        unresolved_count=sum(result['resolution_status'] == 'unresolved'
                             for page in pages for result in page['results']),
        pages=pages, missing_pages=missing,
        **({'failed_pages': failed} if failed else {}),
    )
