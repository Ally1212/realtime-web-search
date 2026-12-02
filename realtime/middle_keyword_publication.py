"""Read publisher-declared publication dates for keyword monitoring."""
from __future__ import annotations

import ipaddress
import json
import socket
from time import monotonic
from urllib.parse import quote, urljoin, urlsplit
from urllib.robotparser import RobotFileParser

from bs4 import BeautifulSoup
from requests.certs import where
from urllib3 import HTTPSConnectionPool, Timeout
from urllib3.exceptions import HTTPError

from .middle_keyword import timestamp
from .serp_fields import normalize_serp_url, public_serp_url

USER_AGENT = 'SearchFlowKeywordMonitor'
ARTICLE_TYPES = {'Article', 'NewsArticle', 'BlogPosting', 'TechArticle', 'ScholarlyArticle', 'ReportageNewsArticle'}
MAX_BYTES = 256 * 1024


def publication_metadata(body, url):
    soup = BeautifulSoup(body, 'html.parser')
    values = [(node.get('content'), 'publisher_article_published_time')
              for node in soup.select('head meta[property="article:published_time"]')]
    webpage_values = []
    canonical = soup.select_one('head link[rel="canonical"][href]')
    page_url = normalize_serp_url(url)
    page_urls = {page_url}
    if canonical:
        canonical_url = urljoin(url, canonical['href'])
        if public_serp_url(canonical_url) and urlsplit(canonical_url).hostname == urlsplit(url).hostname:
            page_urls.add(normalize_serp_url(canonical_url))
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
                kinds = {kind.removeprefix('https://schema.org/') for kind in kinds if isinstance(kind, str)}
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
    dates = {}
    for value, basis in evidence:
        if value is None:
            continue
        try:
            dates.setdefault(timestamp(value), (value, basis))
        except (ValueError, OverflowError):
            return None
    return next(iter(dates.values())) if len(dates) == 1 else None


class PublicationReader:
    def __init__(self):
        self.robots = {}

    @staticmethod
    def read(pool, host, target, deadline):
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise TimeoutError
        with pool.urlopen('GET', target, headers={'Host': host, 'User-Agent': USER_AGENT,
                          'Accept-Encoding': 'identity'}, retries=False, redirect=False,
                          assert_same_host=False, preload_content=False, decode_content=False,
                          timeout=Timeout(total=min(remaining, 5), connect=3, read=3)) as response:
            media_type = response.headers.get('Content-Type', '').split(';', 1)[0].lower().strip()
            if response.status != 200 or media_type not in ('text/plain', 'text/html', 'application/xhtml+xml'):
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
                target = quote(endpoint.path or '/', safe="/:@!$&'()*+,;=-._~%")
                if endpoint.query:
                    target += '?' + quote(endpoint.query, safe="/?:@!$&'()*+,;=-._~%")
                status, media_type, body = self.read(pool, host, target, deadline)
                if status == 200 and media_type in ('text/html', 'application/xhtml+xml'):
                    return publication_metadata(body, url)
        except (HTTPError, OSError, ValueError, RecursionError):
            return None
        return None
