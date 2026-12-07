from copy import deepcopy
import unittest
from unittest.mock import Mock, patch

import requests

from realtime.middle_keyword import KeywordTask, KeywordTaskDeferred, KeywordTaskError, read_news
from realtime.middle_keyword_sources import SourceScanner


class KeywordNewsRecoveryTests(unittest.TestCase):
    def task(self):
        return KeywordTask.parse(dict(id='news-recovery', task_type='keyword_search',
            source_platform='google_news', dataset_id='validation_raw', payload=dict(
                keyword='fixtures', since='2026-12-01T00:00:00Z',
                until='2026-12-03T00:00:00Z', max_items=3)))

    def test_http_retry_after_is_preserved(self):
        response = requests.Response()
        response.status_code = 429
        response._content_consumed = True
        response.headers['Retry-After'] = '180'
        with self.assertRaises(KeywordTaskError) as raised:
            read_news(Mock(get=Mock(return_value=response)), 'fixtures', 'US:en')
        self.assertEqual(raised.exception.retry_after, '180')

    def test_deferred_retry_survives_restart_and_does_not_report_window_failure(self):
        state = {}
        saved = []
        pulse = Mock()
        limited = KeywordTaskError('google_news_rate_limited', retry=True, http_status=429)
        limited.retry_after = '180'
        scanner = SourceScanner('google_news', Mock(), defer_waits=True)
        feed = dict(news_results=[], feed_parse_issues=[], feed_item_count=0)
        with patch('realtime.middle_keyword_sources.read_news', side_effect=[limited, feed]) as fetch:
            with patch('realtime.middle_keyword_sources.time.time', return_value=1000):
                with self.assertRaises(KeywordTaskDeferred) as deferred:
                    scanner.scan(self.task(), pulse, set(), state, lambda value: saved.append(deepcopy(value)))
            self.assertGreaterEqual(deferred.exception.retry_at, 1180)
            resumed = deepcopy(saved[-1])
            scanner = SourceScanner('google_news', Mock(), defer_waits=True)
            with patch('realtime.middle_keyword_sources.time.time', return_value=1100):
                with self.assertRaises(KeywordTaskDeferred):
                    scanner.scan(self.task(), pulse, set(), resumed, lambda value: None)
            self.assertEqual(fetch.call_count, 1)
            with patch('realtime.middle_keyword_sources.time.time', return_value=deferred.exception.retry_at + 1):
                self.assertEqual(scanner.scan(self.task(), pulse, set(), resumed, lambda value: None), [])
            self.assertEqual(fetch.call_count, 2)
        self.assertTrue(resumed['news_coverage']['fixtures']['date_queries_complete'])
        self.assertIsNone(resumed['window_error'])

    def test_repeated_transient_errors_remain_bounded_and_explicit(self):
        state = {}
        scanner = SourceScanner('google_news', Mock(), defer_waits=True)
        error = KeywordTaskError('google_news_rate_limited', retry=True, http_status=429)
        error.retry_after = '60'
        with patch('realtime.middle_keyword_sources.read_news', side_effect=error) as fetch:
            for now in (1000, 1300):
                with patch('realtime.middle_keyword_sources.time.time', return_value=now):
                    with self.assertRaises(KeywordTaskDeferred):
                        scanner.scan(self.task(), Mock(), set(), state, lambda value: None)
            with patch('realtime.middle_keyword_sources.time.time', return_value=1600):
                scanner.scan(self.task(), Mock(), set(), state, lambda value: None)
            self.assertEqual(fetch.call_count, 3)
        self.assertEqual(state['window_error'], 'google_news_rate_limited')
        self.assertFalse(state['news_coverage']['fixtures']['date_queries_complete'])

    def test_retry_after_beyond_budget_does_not_trigger_early_request(self):
        state = {}
        error = KeywordTaskError('google_news_rate_limited', retry=True, http_status=429, retry_after='86401')
        scanner = SourceScanner('google_news', Mock(), defer_waits=True)
        with patch('realtime.middle_keyword_sources.read_news', side_effect=error) as fetch:
            scanner.scan(self.task(), Mock(), set(), state, lambda value: None)
        self.assertEqual(fetch.call_count, 1)
        self.assertEqual(state['window_error'], 'google_news_rate_limited')
        self.assertFalse(state['news_coverage']['fixtures']['date_queries_complete'])

    def test_nonretryable_http_error_is_not_retried(self):
        state = {}
        scanner = SourceScanner('google_news', Mock(), defer_waits=True)
        with patch('realtime.middle_keyword_sources.read_news', side_effect=KeywordTaskError(
                'google_news_http_error', http_status=403)) as fetch:
            self.assertEqual(scanner.scan(self.task(), Mock(), set(), state, lambda value: None), [])
        self.assertEqual(fetch.call_count, 1)
        self.assertFalse(state['window_retry'])
        self.assertFalse(state['news_coverage']['fixtures']['date_queries_complete'])

    def test_blocking_runner_keeps_pulsing_during_cooldown(self):
        state = {}
        now = [1000.0]
        pulse = Mock()

        def wait(seconds):
            self.assertGreater(seconds, 0)
            self.assertLessEqual(seconds, 10)
            now[0] += seconds

        scanner = SourceScanner('google_news', Mock(), wait=wait)
        error = KeywordTaskError('google_news_http_error', retry=True, http_status=503, retry_after='120')
        feed = dict(news_results=[], feed_parse_issues=[], feed_item_count=0)
        with patch('realtime.middle_keyword_sources.read_news', side_effect=[error, feed]) as fetch, \
                patch('realtime.middle_keyword_sources.time.time', side_effect=lambda: now[0]), \
                patch('realtime.middle_keyword_sources.time.monotonic', side_effect=lambda: now[0]):
            self.assertEqual(scanner.scan(self.task(), pulse, set(), state, lambda value: None), [])
        self.assertEqual(fetch.call_count, 2)
        self.assertGreaterEqual(now[0], 1120)
        self.assertGreaterEqual(pulse.call_count, 12)
        self.assertTrue(state['news_coverage']['fixtures']['date_queries_complete'])


if __name__ == '__main__':
    unittest.main()
