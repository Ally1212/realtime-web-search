"""Read publisher-declared publication dates for keyword monitoring."""
from __future__ import annotations

import ipaddress
import json
import socket
from datetime import date, datetime, timedelta
import re
from threading import Lock
from time import monotonic, sleep
from urllib.parse import quote, unquote, urljoin, urlsplit
from urllib.robotparser import RobotFileParser

from bs4 import BeautifulSoup
from requests.certs import where
from urllib3 import HTTPSConnectionPool, Timeout
from urllib3.exceptions import HTTPError

from .middle_keyword import timestamp
from .serp_fields import normalize_serp_url, public_serp_url

USER_AGENT = 'SearchFlowKeywordMonitor'
ARTICLE_TYPES = {
    'Article', 'NewsArticle', 'BlogPosting', 'TechArticle', 'ScholarlyArticle', 'ReportageNewsArticle',
    'AnalysisNewsArticle', 'BackgroundNewsArticle', 'OpinionNewsArticle', 'ReviewNewsArticle', 'LiveBlogPosting',
}
MAX_BYTES = 256 * 1024
DAY_NS = 86_400_000_000_000
HTML_MEDIA_TYPES = ('text/plain', 'text/html', 'application/xhtml+xml')
CROSSREF_HOST = 'api.crossref.org'
CROSSREF_BASIS = 'crossref_issued_day'
DOI_PATTERN = re.compile(r'10\.[0-9]{4,9}/[-._;()/:A-Za-z0-9]{1,220}')
COMPACT_OFFSET = re.compile(r'([+-][0-9]{2})([0-9]{2})\Z')


def partial_publication_date(value):
    if isinstance(value, str):
        value = ' '.join(value.replace('\xa0', ' ').split())
        for pattern in ('%Y-%m-%d', '%B %d, %Y', '%B %d,%Y', '%d %B %Y', '%Y-%m'):
            try:
                parsed = datetime.strptime(value, pattern).date().isoformat()
                return parsed[:7] if pattern == '%Y-%m' else parsed
            except ValueError:
                continue
    return None


def outside_publication_period(value, since, until, *, before_only=False):
    """Exclude a partial date only when its whole period is outside the window."""
    if not isinstance(value, str) or len(value) not in (7, 10):
        return False
    try:
        if len(value) == 7:
            first_day = date.fromisoformat(value + '-01')
            next_month = (first_day.replace(day=28) + timedelta(days=4)).replace(day=1)
            start = timestamp(first_day.isoformat() + 'T00:00:00Z')
            end = timestamp(next_month.isoformat() + 'T00:00:00Z')
        else:
            start = timestamp(value + 'T00:00:00Z')
            end = start + DAY_NS
    except (ValueError, OverflowError):
        return False
    return end + DAY_NS <= since or (not before_only and start - DAY_NS >= until)


def visible_publication_day(soup, url):
    canonical = soup.select('head link[rel="canonical"][href]')
    headings = soup.select('main h1')
    if len(canonical) != 1 or len(headings) != 1:
        return None
    try:
        canonical_url = urljoin(url, canonical[0]['href'])
    except ValueError:
        return None
    if not public_serp_url(canonical_url) or normalize_serp_url(canonical_url) != normalize_serp_url(url):
        return None
    heading = headings[0]
    if not heading.find_parent('article'):
        return None
    dates = set()
    for label in heading.parent.find_all(class_='date-publish', recursive=False):
        value = re.fullmatch(r'Published:\s*(.+)', label.get_text(' ', strip=True))
        if value:
            dates.add(partial_publication_date(value.group(1)))
    if len(dates) == 1 and None not in dates:
        return next(iter(dates)), 'publisher_visible_publication_day'
    return None


def doi_from_publication_url(value):
    if not public_serp_url(value):
        return None
    url = urlsplit(value)
    if url.scheme != 'https' or url.port not in (None, 443):
        return None
    path = unquote(url.path).removeprefix('/')
    if url.hostname in ('doi.org', 'dx.doi.org'):
        doi = path
    elif url.hostname == 'onlinelibrary.wiley.com' or url.hostname.endswith('.onlinelibrary.wiley.com'):
        match = re.fullmatch(r'doi/(?:abs/|full/|pdf/|epdf/)?(.+)', path)
        doi = match.group(1) if match else ''
    elif url.hostname == 'iopscience.iop.org':
        doi = path.removeprefix('article/').removesuffix('/pdf') if path.startswith('article/') else ''
    elif url.hostname == 'link.springer.com' and path.startswith('article/'):
        doi = path.removeprefix('article/')
    else:
        return None
    if not DOI_PATTERN.fullmatch(doi) or any(part in ('', '.', '..') for part in doi.split('/')):
        return None
    return doi.lower()


def crossref_publication_day(document, doi):
    work = document.get('message') if isinstance(document, dict) else None
    if (not isinstance(work, dict) or work.get('source') != 'Crossref'
            or str(work.get('DOI')).lower() != doi or work.get('type') != 'journal-article'):
        return None

    def day(field):
        value = work.get(field)
        parts = value.get('date-parts') if isinstance(value, dict) else None
        if (not isinstance(parts, list) or len(parts) != 1 or not isinstance(parts[0], list)
                or len(parts[0]) != 3 or any(type(part) is not int for part in parts[0])):
            return None
        try:
            return date(*parts[0]).isoformat()
        except (ValueError, OverflowError):
            return None

    issued = day('issued')
    return issued if issued in (day('published-online'), day('published-print')) else None


def publication_metadata(body, url, *, allow_day=False):
    soup = BeautifulSoup(body, 'html.parser')
    values = [(node.get('content'), 'publisher_article_published_time')
              for node in soup.select('head meta[property="article:published_time"]')]
    values += [(node.get('content'), 'publisher_pubdate')
               for node in soup.select('head meta[name="pubdate" i][content]')]
    for article in soup.select('article'):
        dates = article.select('p.article__authors-date span.article__date')
        if len(dates) != 1:
            continue
        heading = article.select_one('h1')
        if heading and heading.find_next(class_='article__authors-date') is dates[0].parent:
            values.append((dates[0].get_text(' ', strip=True), 'publisher_article_date'))
    webpage_values = []
    canonical = soup.select_one('head link[rel="canonical"][href]')
    page_url = normalize_serp_url(url)
    page_urls = {page_url}
    if canonical:
        canonical_url = urljoin(url, canonical['href'])
        if public_serp_url(canonical_url) and urlsplit(canonical_url).hostname == urlsplit(url).hostname:
            page_urls.add(normalize_serp_url(canonical_url))
    for entry in soup.select('[itemscope][itemtype][itemid]'):
        kinds = {kind.removeprefix('https://schema.org/').removeprefix('http://schema.org/')
                 for kind in entry['itemtype'].split()}
        if not kinds & ARTICLE_TYPES or normalize_serp_url(urljoin(url, entry['itemid'])) not in page_urls:
            continue
        for node in entry.select('time[itemprop~="datePublished"], meta[itemprop~="datePublished"]'):
            if node.find_parent(attrs={'itemscope': True}) is entry:
                key = 'datetime' if node.name == 'time' else 'content'
                values.append((node.get(key), 'publisher_article_microdata'))
    for script in soup.find_all('script', type='application/ld+json'):
        try:
            root = json.loads(script.string or '')
        except (ValueError, RecursionError):
            continue
        nodes = root if isinstance(root, list) else [root]
        for node in nodes:
            if not isinstance(node, dict):
                continue
            graph = node.get('@graph')
            candidates = [node, *graph] if isinstance(graph, list) else [node]
            for item in candidates:
                if not isinstance(item, dict):
                    continue
                kinds = item.get('@type')
                kinds = kinds if isinstance(kinds, list) else [kinds]
                kinds = {kind.removeprefix('https://schema.org/').removeprefix('http://schema.org/')
                         for kind in kinds if isinstance(kind, str)}
                if 'WebPage' in kinds:
                    identity = item.get('url')
                    if (isinstance(identity, str) and page_url
                            and normalize_serp_url(urljoin(url, identity)) == page_url):
                        webpage_values.append((item.get('datePublished'), 'publisher_webpage_jsonld'))
                if not kinds & ARTICLE_TYPES:
                    continue
                main = item.get('mainEntityOfPage')
                if isinstance(main, dict):
                    main = main.get('@id') or main.get('url')
                if any(isinstance(identity, str) and normalize_serp_url(urljoin(url, identity)) in page_urls
                       for identity in (item.get('url'), main)):
                    values.append((item.get('datePublished'), 'publisher_article_jsonld'))
    evidence = values if any(value is not None for value, _ in values) else webpage_values
    if allow_day and not any(value is not None for value, _ in evidence):
        return visible_publication_day(soup, url)
    dates = {}
    for value, basis in evidence:
        if value is None:
            continue
        if isinstance(value, str) and 'T' in value:
            value = COMPACT_OFFSET.sub(r'\1:\2', value)
        try:
            dates.setdefault(timestamp(value), (value, basis))
        except (ValueError, OverflowError):
            partial_date = partial_publication_date(value) if allow_day else None
            if partial_date is None:
                return None
            dates.setdefault(partial_date, (partial_date, basis))
    return next(iter(dates.values())) if len(dates) == 1 else None


class PublicationReader:
    crossref_lock = Lock()
    crossref_next_request = 0.0

    def __init__(self):
        self.robots = {}

    @staticmethod
    def read(pool, host, target, deadline, *, media_types=HTML_MEDIA_TYPES):
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise TimeoutError
        with pool.urlopen('GET', target, headers={'Host': host, 'User-Agent': USER_AGENT,
                          'Accept-Encoding': 'identity'}, retries=False, redirect=False,
                          assert_same_host=False, preload_content=False, decode_content=False,
                          timeout=Timeout(total=min(remaining, 5), connect=3, read=3)) as response:
            media_type = response.headers.get('Content-Type', '').split(';', 1)[0].lower().strip()
            if response.status in (301, 302, 303, 307, 308):
                return response.status, response.headers.get('Location'), b''
            if response.status != 200 or media_type not in media_types:
                return response.status, media_type, b''
            if response.headers.get('Content-Encoding', 'identity').lower() != 'identity':
                raise ValueError('publisher compressed response')
            chunks = bytearray()
            while len(chunks) < MAX_BYTES:
                if monotonic() >= deadline:
                    raise TimeoutError
                chunk = response.read1(min(8192, MAX_BYTES - len(chunks)), decode_content=False)
                if not chunk:
                    return response.status, media_type, bytes(chunks)
                chunks.extend(chunk)
            if media_type == 'text/plain':
                raise ValueError('publisher robots file exceeds limit')
            return response.status, media_type, bytes(chunks)

    @classmethod
    def crossref_day(cls, doi, deadline):
        remaining = deadline - monotonic()
        if remaining <= 0 or not cls.crossref_lock.acquire(timeout=remaining):
            return None
        try:
            wait = cls.crossref_next_request - monotonic()
            if wait >= deadline - monotonic():
                return None
            if wait > 0:
                sleep(wait)
            cls.crossref_next_request = monotonic() + 0.25
            with HTTPSConnectionPool(CROSSREF_HOST, cert_reqs='CERT_REQUIRED', ca_certs=where()) as pool:
                status, _, body = cls.read(pool, CROSSREF_HOST, '/works/' + quote(doi, safe='/'), deadline,
                                           media_types=('application/json',))
            if status in (429, 503):
                cls.crossref_next_request = monotonic() + 60
            return crossref_publication_day(json.loads(body), doi) if status == 200 else None
        except (HTTPError, OSError, ValueError, RecursionError):
            return None
        finally:
            cls.crossref_lock.release()

    def __call__(self, url, deadline):
        try:
            if not public_serp_url(url):
                return None
            endpoint = urlsplit(url)
            if endpoint.scheme != 'https' or endpoint.port not in (None, 443):
                return None
            host = endpoint.hostname.encode('idna').decode('ascii')
            resolved = socket.getaddrinfo(host, 443, family=socket.AF_INET, type=socket.SOCK_STREAM)
            addresses = [ipaddress.IPv4Address(address[4][0]) for address in resolved]
            if not addresses or any(not address.is_global or address.is_multicast or address.is_reserved
                                    for address in addresses):
                return None
            with HTTPSConnectionPool(str(addresses[0]), port=443, server_hostname=host, assert_hostname=host,
                                     cert_reqs='CERT_REQUIRED', ca_certs=where()) as pool:
                parser = self.robots.get(host)
                if parser is None:
                    status, media_type, policy = self.read(pool, host, '/robots.txt', deadline)
                    if status not in (404, 410) and (status != 200 or media_type != 'text/plain'):
                        return None
                    parser = RobotFileParser()
                    parser.parse(policy.decode('utf-8', errors='replace').splitlines())
                    self.robots[host] = parser
                if not parser.can_fetch(USER_AGENT, url):
                    return None
                page_url = url
                for _ in range(3):
                    redirected = urlsplit(page_url)
                    if (redirected.scheme != 'https' or redirected.hostname != endpoint.hostname
                            or redirected.port not in (None, 443) or redirected.username or redirected.password
                            or not public_serp_url(page_url) or not parser.can_fetch(USER_AGENT, page_url)):
                        return None
                    target = quote(redirected.path or '/', safe="/:@!$&'()*+,;=-._~%")
                    if redirected.query:
                        target += '?' + quote(redirected.query, safe="/?:@!$&'()*+,;=-._~%")
                    status, media_type, body = self.read(pool, host, target, deadline)
                    if status not in (301, 302, 303, 307, 308):
                        break
                    page_url = urljoin(page_url, media_type) if isinstance(media_type, str) else ''
                    if not page_url:
                        return None
                else:
                    return None
                if status == 200 and media_type in ('text/html', 'application/xhtml+xml'):
                    return publication_metadata(body, page_url, allow_day=True)
        except (HTTPError, OSError, ValueError, RecursionError):
            return None
        return None
