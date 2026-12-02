"""Bounded read-only source probes; never register, claim, ingest or complete tasks."""
from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import json

import requests

from realtime.middle_keyword import KeywordTask, KeywordTaskError, read_news, scan, timestamp
from realtime.middle_keyword_sources import SourceScanner


def feeds():
    now = datetime.now(timezone.utc)
    since, until = (now - timedelta(days=14)).isoformat(), now.isoformat()
    with requests.Session() as session:
        try:
            feed = read_news(session, 'sodium ion battery research', 'US:en')
            items = feed['news_results']
            spec = KeywordTask('readonly-source-probe', ('sodium ion battery research',),
                               since, until, 5, '', 'US:en', 'readonly', (), 'google_news')
            filtered = scan(spec, lambda term, locale: feed, lambda: None, set())
            yield dict(source='google_news', status='ok', items=len(items),
                       dated=sum(bool(item.get('date')) for item in items),
                       in_last_14_days=len(filtered), issues=len(feed['feed_parse_issues']))
        except (KeywordTaskError, requests.RequestException, ValueError):
            yield dict(source='google_news', status='failed')
        try:
            from realtime.discovery import SearchDiscovery
            from realtime.google_feeds import parse_feed
            with session.get('https://trends.google.com/trending/rss?geo=US', timeout=(5, 5),
                             stream=True, allow_redirects=False) as response:
                response.raise_for_status()
                feed = parse_feed(SearchDiscovery._read_limited(response), 'google_trends', '', 'US:en')
            topics = feed['trending_searches']
            if not topics or not topics[0].get('keyword'):
                raise ValueError('no topic available for matching')
            spec = KeywordTask('readonly-source-probe', (topics[0]['keyword'],),
                               since, until, 5, '', 'US:en', 'readonly', (), 'google_trends')
            filtered = SourceScanner('google_trends', session).scan(spec, lambda: None, set(), {}, lambda state: None)
            yield dict(source='google_trends', status='ok', topics=len(topics),
                       dated=sum(bool(item.get('published_at')) for item in topics),
                       matched_in_last_14_days=len(filtered), issues=len(feed['feed_parse_issues']))
        except (KeywordTaskError, requests.RequestException, ValueError):
            yield dict(source='google_trends', status='failed')


def web_history():
    import psycopg
    from realtime.config import Config
    with psycopg.connect(Config().database_url) as db:
        db.execute('SET TRANSACTION READ ONLY')
        db.execute("SET LOCAL statement_timeout = '10s'")
        rows = db.execute("""SELECT response,completed_at FROM serp_requests
            WHERE source='google_web' AND classification='results'
            ORDER BY completed_at DESC LIMIT 100""").fetchall()
    dates = [item.get('date') for response, _ in rows for item in response.get('organic_results', [])]
    precise = 0
    for value in dates:
        try:
            timestamp(value)
            precise += 1
        except (ValueError, OverflowError):
            pass
    return dict(source='google_search', sample='latest_100_successful_stored_requests',
                requests=len(rows), items=len(dates), date_present=sum(bool(value) for value in dates),
                precise_rfc3339=precise, latest_time=rows[0][1].isoformat() if rows else None)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('probe', choices=('feeds', 'web-history'))
    args = parser.parse_args()
    results = list(feeds()) if args.probe == 'feeds' else [web_history()]
    print(json.dumps(dict(checked_at=datetime.now(timezone.utc).isoformat(),
                          readonly=True, results=results)))


if __name__ == '__main__':
    main()
