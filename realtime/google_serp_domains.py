"""Versioned Tranco ranks and deterministic forum/UGC domain membership."""
from __future__ import annotations

import argparse
import csv
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from functools import lru_cache
import hashlib
import ipaddress
import io
import json
import logging
import os
import re
from pathlib import Path
import tempfile
import time
from urllib.parse import urlsplit
import zipfile

import requests

SOURCE_URL = 'https://tranco-list.eu/top-1m.csv.zip'
MAX_ARCHIVE_BYTES = 16 * 1024 * 1024
MAX_CSV_BYTES = 64 * 1024 * 1024
TOP_COUNT = 100000
NON_HOSTNAME_ENTRIES = frozenset({'_wildcard_.ph', '_wildcard_.com.ph'})
FORUM_LIST_VERSION = 'searchflow-ugc35-1'
FORUM_DOMAINS = frozenset({
    'reddit.com', 'quora.com', 'medium.com', 'v2ex.com', 'stackoverflow.com',
    'stackexchange.com', 'superuser.com', 'serverfault.com', 'askubuntu.com',
    'news.ycombinator.com', 'github.com', 'gitlab.com', 'dev.to', 'hashnode.com',
    'substack.com', 'wordpress.com', 'blogspot.com', 'tumblr.com', 'hackernews.com',
    'producthunt.com', 'indiehackers.com', 'lobste.rs', 'lemmy.world', 'mastodon.social',
    'x.com', 'twitter.com', 'facebook.com', 'linkedin.com', 'youtube.com', 'tiktok.com',
    'instagram.com', 'pinterest.com', 'zhihu.com', 'douban.com', 'discourse.org',
})


def snapshot_path():
    return Path(os.getenv('SEARCHFLOW_TRANCO_FILE', '/app/state/google-serp/tranco-top100k.json'))


def domain_name(value):
    try:
        host = urlsplit(value if '://' in value else 'https://' + value).hostname
        if not host or '.' not in host:
            raise ValueError('Invalid ranked domain')
        domain = host.encode('idna').decode('ascii').lower().rstrip('.')
        if len(domain) > 253 or any(not re.fullmatch(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?', label)
                                    for label in domain.split('.')):
            raise ValueError('Invalid ranked domain')
        try:
            ipaddress.ip_address(domain)
        except ValueError:
            return domain
        raise ValueError('Invalid ranked domain')
    except (ValueError, UnicodeError, AttributeError, TypeError):
        raise ValueError('Invalid ranked domain') from None


def parse_ranks(content, count=TOP_COUNT):
    ranks = {}
    for expected, row in enumerate(csv.reader(io.StringIO(content.decode('utf-8-sig'))), 1):
        if expected > count:
            break
        if len(row) != 2 or row[0] != str(expected):
            raise ValueError('Tranco rank order is incomplete')
        domain = row[1] if row[1] in NON_HOSTNAME_ENTRIES else domain_name(row[1])
        if domain in ranks or domain != row[1].lower().rstrip('.'):
            raise ValueError('Duplicate or invalid Tranco domain')
        ranks[domain] = expected
    if len(ranks) != count:
        raise ValueError('Tranco snapshot does not cover the complete rank range')
    return ranks


def refresh(path=None, *, session=None, now=None):
    clock = now or datetime.now(timezone.utc)
    client = session or requests.Session()
    try:
        with client.get(SOURCE_URL, timeout=(5, 40), stream=True) as response:
            response.raise_for_status()
            if response.url != SOURCE_URL and not response.url.startswith('https://tranco-list.eu/download/'):
                raise ValueError('Unexpected Tranco download destination')
            observed = parsedate_to_datetime(response.headers['Last-Modified'])
            if observed.tzinfo is None or not 0 <= (clock - observed).total_seconds() <= 172800:
                raise ValueError('Tranco source artifact is stale or from the future')
            chunks, used = [], 0
            for chunk in response.iter_content(65536):
                used += len(chunk)
                if used > MAX_ARCHIVE_BYTES:
                    raise ValueError('Tranco archive exceeds the byte limit')
                chunks.append(chunk)
            archive = b''.join(chunks)
        with zipfile.ZipFile(io.BytesIO(archive)) as zipped:
            entries = zipped.infolist()
            if len(entries) != 1 or entries[0].file_size > MAX_CSV_BYTES:
                raise ValueError('Unexpected Tranco archive contents')
            content = zipped.read(entries[0])
        ranks = parse_ranks(content)
        non_hostname_entries = {name: rank for name, rank in ranks.items() if name in NON_HOSTNAME_ENTRIES}
        snapshot = dict(version='tranco-top100k-1', source_url=SOURCE_URL,
                        source_as_of=observed.isoformat(), retrieved_at=clock.isoformat(),
                        archive_sha256=hashlib.sha256(archive).hexdigest(), ranks=ranks,
                        non_hostname_entries=non_hostname_entries)
        destination = Path(path) if path is not None else snapshot_path()
        destination.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=destination.parent, delete=False) as output:
            temporary = Path(output.name)
            try:
                json.dump(snapshot, output, sort_keys=True, ensure_ascii=False, allow_nan=False)
                output.flush()
                os.fsync(output.fileno())
                os.replace(temporary, destination)
            finally:
                temporary.unlink(missing_ok=True)
        return dict(source_as_of=snapshot['source_as_of'], archive_sha256=snapshot['archive_sha256'],
                    rank_entry_count=len(ranks), domain_count=len(ranks) - len(non_hostname_entries),
                    non_hostname_entries=non_hostname_entries, file=str(destination))
    finally:
        if session is None:
            client.close()


@lru_cache(maxsize=2)
def _load(path, mtime, size):
    if size > 16 * 1024 * 1024:
        raise ValueError('Tranco snapshot exceeds the byte limit')
    snapshot = json.loads(Path(path).read_text(encoding='utf-8'))
    ranks = snapshot.get('ranks')
    observed = datetime.fromisoformat(snapshot['source_as_of'])
    archive_hash = snapshot['archive_sha256']
    if (snapshot.get('version') != 'tranco-top100k-1' or not isinstance(ranks, dict)
            or len(ranks) != TOP_COUNT or set(ranks.values()) != set(range(1, TOP_COUNT + 1))
            or any(type(rank) is not int for rank in ranks.values())
            or observed.tzinfo is None or not isinstance(archive_hash, str)
            or len(archive_hash) != 64 or set(archive_hash) - set('0123456789abcdef')):
        raise ValueError('Invalid Tranco snapshot')
    non_hostname_entries = {name: rank for name, rank in ranks.items() if name in NON_HOSTNAME_ENTRIES}
    if snapshot.get('non_hostname_entries', {}) != non_hostname_entries:
        raise ValueError('Invalid Tranco non-hostname entries')
    return snapshot


def load_snapshot(path=None):
    try:
        path = Path(path) if path is not None else snapshot_path()
        stat = path.stat()
        return _load(str(path), stat.st_mtime_ns, stat.st_size)
    except (OSError, ValueError, TypeError, AttributeError, KeyError):
        return None


def classify(url, *, snapshot, now):
    try:
        domain = domain_name(url)
    except (TypeError, ValueError):
        return dict(domain=None, is_forum_or_ugc=None, tranco_rank=None,
                    is_low_authority_domain=None, tranco_status='domain_unavailable')
    labels = domain.split('.')
    candidates = ['.'.join(labels[index:]) for index in range(len(labels) - 1)]
    result = dict(domain=domain, is_forum_or_ugc=any(candidate in FORUM_DOMAINS for candidate in candidates),
                  forum_list_version=FORUM_LIST_VERSION, tranco_rank=None,
                  is_low_authority_domain=None, tranco_status='not_loaded')
    if snapshot is None:
        return result
    observed = datetime.fromisoformat(snapshot['source_as_of'])
    if observed.tzinfo is None or not 0 <= (now - observed).total_seconds() <= 172800:
        return dict(result, tranco_status='stale')
    ranks = snapshot['ranks']
    matched = next((candidate for candidate in candidates if candidate in ranks), None)
    rank = ranks.get(matched)
    result.update(tranco_rank=rank, tranco_matched_domain=matched,
                  is_low_authority_domain=rank is None or rank > TOP_COUNT,
                  tranco_status='available', tranco_source_as_of=snapshot['source_as_of'],
                  tranco_archive_sha256=snapshot['archive_sha256'])
    return result


_LOAD_SNAPSHOT = object()


def annotate(record, *, snapshot=_LOAD_SNAPSHOT, now=None):
    if snapshot is _LOAD_SNAPSHOT:
        snapshot = load_snapshot()
    clock = now or datetime.now(timezone.utc)
    for occurrence in record['occurrences']:
        url = occurrence['url'].get('normalized_url')
        occurrence['domain_classification'] = classify(url, snapshot=snapshot, now=clock)


def organic_items(record):
    return [dict(occurrence_id=occurrence['occurrence_id'], request_id=occurrence['request_id'],
                 organic_position=occurrence['organic_position'], title=occurrence['title'],
                 snippet=occurrence['snippet'], canonical_url=occurrence['url']['normalized_url'],
                 **occurrence.get('domain_classification', {}))
            for occurrence in record['occurrences'] if occurrence.get('result_type') == 'organic']


def run_daily(path):
    while True:
        try:
            result = refresh(path)
        except (OSError, ValueError, TypeError, KeyError, requests.RequestException, zipfile.BadZipFile) as error:
            logging.warning('Tranco refresh failed (%s); retrying in 15 minutes', type(error).__name__)
            time.sleep(900)
        else:
            print(json.dumps(result, ensure_ascii=False), flush=True)
            clock = datetime.now(timezone.utc)
            next_update = clock.replace(hour=0, minute=5, second=0, microsecond=0)
            if next_update <= clock:
                next_update += timedelta(days=1)
            time.sleep((next_update - clock).total_seconds())


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='Refresh the official Tranco Top 100K snapshot')
    parser.add_argument('--output', type=Path, default=snapshot_path())
    parser.add_argument('--daily', action='store_true')
    arguments = parser.parse_args()
    if arguments.daily:
        run_daily(arguments.output)
    else:
        print(json.dumps(refresh(arguments.output), ensure_ascii=False))
