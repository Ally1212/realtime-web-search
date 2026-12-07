import copy
from datetime import datetime
import json
import unittest
from unittest.mock import Mock, patch

from realtime.middle_keyword import KeywordTaskError
from realtime.middle_keyword_sources import SourceScanner
from tests.test_middle_keyword import Fixture, runtime, task


def row(title='open ai', aliases=None, started='2026-11-30T05:37:45+00:00', region='US'):
    seconds = int(datetime.fromisoformat(started).timestamp())
    return [title, None, region, [seconds], None, None, 5000, None, None,
            aliases if aliases is not None else ['open ai', 'openai'], None, None, title]


def response(body, status=200):
    value = Mock(status_code=status, headers={})
    value.iter_content.return_value = [body]
    value.__enter__ = Mock(return_value=value)
    value.__exit__ = Mock(return_value=False)
    return value


def snapshot(rows):
    return ('<script>AF_initDataCallback({key: \'ds:0\', hash: \'fixture\', data:' +
            json.dumps([None, rows]) + ', sideChannel: {}});</script>').encode()


def scanner(rows, *, html_status=200):
    body = snapshot(rows)
    session = Mock()
    session.get.side_effect = [response(b'<rss/>'), response(body, html_status),
                               response(b'<rss/>'), response(body, html_status)]
    return SourceScanner('google_trends', session), session


class TrendsSnapshotTests(unittest.TestCase):
    def test_rss_then_html_reuses_the_same_observation_and_fixed_version(self):
        incoming = task('trends-source-switch', keyword='OpenAI', region='US')
        incoming['source_platform'] = 'google_trends'
        fixture = Fixture([incoming])
        fixture.platform = 'google_trends'
        source, session = scanner([])
        rss = b'''<rss xmlns:ht="https://trends.google.com/trending/rss"><channel><item>
            <title>OpenAI</title><pubDate>Sun, 29 Nov 2026 21:37:45 -0800</pubDate>
            </item></channel></rss>'''
        session.get.side_effect = [response(rss), response(b'<rss><channel/></rss>'),
                                    response(snapshot([row(title='OpenAI')]))]
        with runtime(fixture) as (runner, _, __):
            runner.fetch = source
            runner.tick()
            fixture.tasks.append(copy.deepcopy(incoming))
            runner.tick()
        failure = fixture.failures[incoming['id']]
        self.assertEqual(failure['message'], 'google_trends_window_coverage_unconfirmed')
        self.assertEqual(len(fixture.submissions), 1)
        self.assertEqual(fixture.submissions[0]['content']['published_at'], '2026-11-29T21:37:45-08:00')
        self.assertTrue(failure['result']['partial'])
        self.assertEqual(failure['result']['ingested_count'], 1)
        self.assertEqual(len(failure['result']['document_versions']), 1)

    def test_out_of_window_rss_does_not_hide_an_in_window_html_row(self):
        incoming = task('trends-window-fallback', keyword='OpenAI', region='US')
        incoming['source_platform'] = 'google_trends'
        fixture = Fixture([incoming])
        fixture.platform = 'google_trends'
        source, session = scanner([row()])
        topic = dict(keyword='OpenAI', geo='US', published_at='2026-11-30T05:38:00+00:00')
        with runtime(fixture) as (runner, _, __):
            runner.fetch = source
            with patch('realtime.middle_keyword_sources.parse_feed', return_value={'trending_searches': [topic]}):
                runner.tick()
        self.assertEqual(session.get.call_count, 2)
        self.assertEqual(len(fixture.submissions), 1)
        self.assertEqual(fixture.submissions[0]['content']['published_at'], '2026-11-30T05:37:45+00:00')

    def test_official_html_partial_is_ingested_once_without_checkpoint(self):
        incoming = task('trends-snapshot', keyword='OpenAI', region='US')
        incoming['source_platform'] = 'google_trends'
        fixture = Fixture([incoming])
        fixture.platform = 'google_trends'
        source, session = scanner([row()])
        with runtime(fixture) as (runner, _, __):
            runner.fetch = source
            with patch('realtime.middle_keyword_sources.parse_feed', return_value={'trending_searches': []}):
                runner.tick()
                fixture.tasks.append(copy.deepcopy(incoming))
                runner.tick()
            self.assertEqual(fixture.completed, {})
            self.assertNotIn('checkpoint', runner.journal.get(incoming['id']))
        self.assertEqual(len(fixture.submissions), 1)
        failure = fixture.failures[incoming['id']]
        self.assertEqual(failure['message'], 'google_trends_window_coverage_unconfirmed')
        self.assertTrue(failure['result']['partial'])
        self.assertEqual(failure['result']['ingested_count'], 1)
        self.assertEqual(len(failure['result']['document_versions']), 1)
        coverage = failure['result']['trends_coverage']
        self.assertFalse(coverage['window_complete'])
        self.assertIsNone(coverage['upstream_exhausted'])
        self.assertEqual(session.get.call_count, 4)
        content = fixture.submissions[0]['content']
        self.assertEqual(content['title'], 'open ai')
        self.assertEqual(content['content_type'], 'trend')
        self.assertEqual(content['published_at'], '2026-11-30T05:37:45+00:00')
        fields = fixture.submissions[0]['discovery']['metadata']['source_fields']
        self.assertIsNone(fields['stable_event_id'])
        self.assertEqual(fields['match_basis'], 'trend_breakdown_exact')
        self.assertIsNone(fields['ended_at'])

    def test_html_rows_require_region_date_and_nonempty_exact_alias(self):
        for candidate in (row(region='GB'), row(started='2026-11-29T00:00:00+00:00'),
                          row(aliases=['not-openai-related']), row(aliases=['open ai'])):
            source, _ = scanner([candidate])
            incoming = task('trends-boundary', keyword='OpenAI', region='US')
            incoming['source_platform'] = 'google_trends'
            fixture = Fixture([incoming])
            fixture.platform = 'google_trends'
            with self.subTest(candidate=candidate), runtime(fixture) as (runner, _, __):
                runner.fetch = source
                with patch('realtime.middle_keyword_sources.parse_feed', return_value={'trending_searches': []}):
                    runner.tick()
                self.assertEqual(fixture.submissions, [])
                self.assertNotIn('checkpoint', runner.journal.get(incoming['id']))

    def test_invalid_snapshot_or_http_status_does_not_claim_coverage(self):
        for rows, status in (([[None]], 200), ([row()], 429)):
            source, _ = scanner(rows, html_status=status)
            with self.subTest(status=status), patch(
                    'realtime.middle_keyword_sources.parse_feed', return_value={'trending_searches': []}):
                with self.assertRaises(KeywordTaskError):
                    source.trends('OpenAI', 'US:en')

    def test_invalid_dates_and_nonstandard_json_fail_closed(self):
        for position, value in ((3, None), (3, [True]), (3, [10 ** 30]),
                                (4, [0]), (6, float('nan'))):
            candidate = row()
            candidate[position] = value
            source, _ = scanner([candidate])
            with self.subTest(position=position, value=value), patch(
                    'realtime.middle_keyword_sources.parse_feed', return_value={'trending_searches': []}):
                with self.assertRaises(KeywordTaskError):
                    source.trends('OpenAI', 'US:en')

    def test_snapshot_cache_is_shared_only_within_one_scan(self):
        incoming = task('trends-two-terms', keyword='OpenAI', keywords=['open ai'], region='US')
        incoming['source_platform'] = 'google_trends'
        fixture = Fixture([incoming])
        fixture.platform = 'google_trends'
        source, session = scanner([row()])
        with runtime(fixture) as (runner, _, __):
            runner.fetch = source
            with patch('realtime.middle_keyword_sources.parse_feed', return_value={'trending_searches': []}):
                runner.tick()
        self.assertEqual(session.get.call_count, 3)
        self.assertEqual(len(fixture.submissions), 1)
        proof = fixture.failures[incoming['id']]['result']['trends_coverage']['observations']
        self.assertEqual(set(proof), {'OpenAI', 'open ai'})
        self.assertEqual(proof['OpenAI']['response_sha256'], proof['open ai']['response_sha256'])

    def test_existing_rss_match_does_not_fetch_html(self):
        source, session = scanner([])
        topic = dict(keyword='OpenAI', geo='US', published_at='2026-11-30T05:37:45Z')
        with patch('realtime.middle_keyword_sources.parse_feed', return_value={'trending_searches': [topic]}):
            found = source.trends('OpenAI', 'US:en')
        self.assertEqual(len(found['news_results']), 1)
        self.assertEqual(session.get.call_count, 1)
