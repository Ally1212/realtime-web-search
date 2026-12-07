import unittest
from datetime import datetime, timezone
from unittest.mock import Mock, patch

from realtime.middle_keyword import FEED_LIMIT, scan
from realtime.middle_keyword_sources import SourceScanner
from tests.test_middle_keyword import Fixture, news, rss, runtime, task


class KeywordPartialDeliveryTests(unittest.TestCase):
    def test_capped_day_preserves_confirmed_items_and_reports_partial_counts(self):
        incoming = task('news-capped-delivery', max_items=3)
        incoming['required_capabilities'] = ['title']
        fixture = Fixture([incoming])
        fixture.feed = rss(news('missing-title', 30).replace('<title>missing-title</title>', ''),
                           *(news('item-' + str(index), 30) for index in range(FEED_LIMIT - 1)))
        with runtime(fixture) as (runner, _, base):
            runner.fetch = SourceScanner('google_news', runner.client.session)
            with patch('realtime.middle_keyword.SearchDiscovery._news_url', return_value=base + '/rss'):
                runner.tick()
            state = runner.journal.get(incoming['id'])
            fixture.tasks.append(incoming)
            fixture.feed = rss()
            with patch('realtime.middle_keyword.SearchDiscovery._news_url', return_value=base + '/rss'):
                runner.tick()
            completion = fixture.completed[incoming['id']]
        self.assertNotIn('checkpoint', state)
        self.assertEqual(len(fixture.submissions), 3)
        failure = fixture.failures[incoming['id']]
        self.assertTrue(failure['retry'])
        self.assertEqual(failure['message'], 'google_news_feed_may_be_truncated')
        result = failure['result']
        self.assertTrue(result['partial'])
        self.assertEqual(result['delivery_status'], 'partial')
        self.assertEqual(result['collected_count'], 3)
        self.assertEqual(result['ingested_count'], 3)
        self.assertEqual(result['duplicate_count'], 0)
        self.assertEqual(len(result['document_versions']), 3)
        self.assertFalse(result['news_coverage']['fixtures']['date_queries_complete'])
        self.assertTrue(all(row['content'].get('title') for row in fixture.submissions))
        self.assertEqual(completion['ingested_count'], 3)
        self.assertEqual(completion['checkpoint']['high_watermark'], '2026-11-30T05:37:30+00:00')
        self.assertFalse(completion['result']['partial'])
        self.assertTrue(completion['result']['news_coverage']['fixtures']['date_queries_complete'])

    def test_coverage_failure_without_delivery_is_not_partial_success(self):
        incoming = task('news-empty-coverage')
        fixture = Fixture([incoming])
        with runtime(fixture) as (runner, _, __):
            def fetch(spec, pulse, consumed, state, save):
                state.update(window_error='google_news_feed_may_be_truncated', window_retry=True,
                             news_window_scan={}, news_coverage={'fixtures': {'date_queries_complete': False}})
                return []

            runner.fetch = Mock(scan=fetch)
            runner.tick()
        result = fixture.failures[incoming['id']]['result']
        self.assertEqual(result['delivery_status'], 'none')
        self.assertFalse(result['partial'])
        self.assertEqual(result['ingested_count'], 0)
        self.assertEqual(result['document_versions'], [])

    def test_uncapped_news_keeps_valid_items_when_an_in_window_item_is_invalid(self):
        incoming = task('news-unusable-item')
        fixture = Fixture([incoming])
        invalid = news('bad', 30).replace('https://example.org/bad', 'invalid')
        fixture.feed = rss(news('valid', 30), invalid)
        with runtime(fixture) as (runner, _, base):
            runner.fetch = SourceScanner('google_news', runner.client.session)
            with patch('realtime.middle_keyword.SearchDiscovery._news_url', return_value=base + '/rss'):
                runner.tick()
            self.assertNotIn('checkpoint', runner.journal.get(incoming['id']))
        failure = fixture.failures[incoming['id']]
        self.assertEqual(failure['message'], 'google_news_item_unusable')
        self.assertEqual(failure['result']['news_unverified_items'], {'item_unusable': 1})
        self.assertEqual(failure['result']['ingested_count'], 1)
        self.assertTrue(failure['result']['partial'])

    def test_web_and_trends_window_errors_with_accepted_items_report_partial(self):
        for platform, marker, error, should_retry in (
            ('google_search', 'web_window_error', 'google_search_publication_unknown', True),
            ('google_trends', 'window_error', 'google_trends_window_coverage_unconfirmed', False),
        ):
            with self.subTest(platform=platform):
                incoming = task(platform + '-partial')
                incoming['source_platform'] = platform
                fixture = Fixture([incoming])
                fixture.platform = platform
                item = dict(title='Observed', link='https://example.org/confirmed',
                            date=datetime(2026, 11, 30, 5, 37, 30, tzinfo=timezone.utc).isoformat())

                def fetch(spec, pulse, consumed, state, save):
                    state[marker] = error
                    state['trends_coverage' if platform == 'google_trends' else 'web_window_coverage'] = {
                        'window_complete': False}
                    feed = dict(news_results=[item], feed_parse_issues=[])
                    return scan(spec, lambda term, locale: feed, pulse, consumed)

                with runtime(fixture) as (runner, _, __):
                    runner.fetch = Mock(scan=fetch)
                    runner.tick()
                    self.assertNotIn('checkpoint', runner.journal.get(incoming['id']))
                failure = fixture.failures[incoming['id']]
                self.assertEqual(failure['retry'], should_retry)
                self.assertEqual(failure['result']['ingested_count'], 1)
                self.assertTrue(failure['result']['partial'])
                self.assertEqual(len(failure['result']['document_versions']), 1)


if __name__ == '__main__':
    unittest.main()
