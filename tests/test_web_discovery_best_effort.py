import os
import sqlite3
from copy import deepcopy
from contextlib import closing, contextmanager
import unittest
from unittest.mock import Mock, patch

from realtime import serp_worker
from realtime.discovery import GoogleBlocked
from realtime.middle_keyword import CURSOR_PREFIX, KeywordTask, KeywordTaskDeferred, KeywordTaskError
from realtime.middle_keyword_runtime import Journal, Runner
from realtime.middle_keyword_sources import SourceScanner
from realtime.web_discovery_completion import partial_discovery_warnings
from tests.search_database_fixture import SearchDatabaseFixture
from tests.test_middle_keyword import FIRST_SINCE, FIRST_UNTIL, SECOND_UNTIL, Fixture, runtime, task, web_discovery


def discovery_task(identity, *, cursor='', since=FIRST_SINCE, until=FIRST_UNTIL, mode='link_discovery'):
    return dict(task(identity, since=since, until=until, max_items=1, cursor=cursor,
                     options={'web_mode': mode}), source_platform='google_search', spec_id='best-effort-spec')


@contextmanager
def source_fixture(fixture, *, links=2, reason='google_http_429'):
    discovery = web_discovery(0)
    phase = {'blocked': True, 'now': 1000, 'retry_at': 10000}

    def attempt(provider, query, page):
        if page == 9 and phase['blocked']:
            raise GoogleBlocked(reason, 429, retry_after=phase['retry_at'])
        urls = [f'https://example.org/initial-{index}' for index in range(links)] if page == 1 else []
        if page == 9 and not phase['blocked']:
            urls = ['https://example.org/recovered']
        discovery.transport.last_serp_response = dict(upstream_metadata=dict(
            organic_link_counts=dict(observed=len(urls), saved=len(urls))))
        return [Mock(url=url, serp_fields={'title': url, 'published_at': FIRST_UNTIL}) for url in urls]

    discovery._attempt.side_effect = attempt
    store = Mock()
    store.connect.return_value.__enter__ = Mock(return_value=Mock())
    store.connect.return_value.__exit__ = Mock(return_value=False)
    store.campaign.return_value = {'id': 'fixture-campaign'}
    with patch.dict(os.environ, SEARCHFLOW_WEB_LINK_DISCOVERY_ENABLED='1'), \
            patch('realtime.config.Config') as config, \
            patch('realtime.campaign_store.CampaignStore', return_value=store), \
            patch('realtime.serp_store.SerpStore'), \
            patch.object(serp_worker, 'make_discovery', return_value=discovery), \
            patch('realtime.middle_keyword_sources.time.time', side_effect=lambda: phase['now']), \
            runtime(fixture) as (runner, path, base):
        config.return_value.google_web_max_pages = 11
        runner.fetch = SourceScanner('google_search', Mock())
        yield runner, path, discovery, phase


class WebDiscoveryBestEffortTests(unittest.TestCase):
    def test_rate_limited_snapshot_completes_confirmed_delivery_without_advancing_coverage(self):
        incoming = discovery_task('best-effort-partial')
        fixture = Fixture([incoming])
        fixture.platform = 'google_search'
        with source_fixture(fixture) as (runner, path, discovery, phase):
            runner.tick()
            self.assertNotIn(incoming['id'], fixture.failures)
            completed = fixture.completed[incoming['id']]
            result = completed['result']
            self.assertEqual(completed['ingested_count'], 1)
            self.assertEqual(completed['checkpoint']['high_watermark'], FIRST_SINCE)
            self.assertEqual(completed['cursor'], CURSOR_PREFIX + incoming['id'])
            self.assertTrue(result['partial'])
            self.assertFalse(result['scope_complete'])
            self.assertFalse(result['checkpoint_advanced'])
            self.assertFalse(result['web_window_coverage']['snapshot_complete'])
            self.assertEqual(result['web_window_coverage']['missing_pages'], 3)
            self.assertEqual(result['link_discovery']['pending_count'], 1)
            state = runner.journal.get(incoming['id'])
            self.assertEqual(len(state['pending_items']), 1)
            self.assertEqual(state['web_failures']['fixtures:9']['retry_at'], 10000)
            self.assertEqual(len(discovery._attempt.call_args_list), 9)

    def test_restart_drains_backlog_then_resumes_only_missing_pages_without_duplicate_delivery(self):
        first = discovery_task('best-effort-first')
        fixture = Fixture([first])
        fixture.platform = 'google_search'
        with source_fixture(fixture) as (runner, path, discovery, phase):
            runner.tick()
            self.assertIn(first['id'], fixture.completed)
            initial = runner.journal.get(first['id'])
            original_times = dict(initial['web_page_times'])
            second = discovery_task('best-effort-backlog', cursor=fixture.completed[first['id']]['cursor'],
                                    since='2026-11-30T05:34:20.709041Z', until=SECOND_UNTIL)
            fixture.tasks.append(second)
            discovery._attempt.reset_mock()
            with closing(sqlite3.connect(path)) as database:
                restarted = Runner(runner.client, Journal(database), runner.fetch, wait=lambda seconds: None)
                restarted.tick()
                discovery._attempt.assert_not_called()
                second_result = fixture.completed[second['id']]
                self.assertEqual(second_result['checkpoint']['high_watermark'], FIRST_SINCE)
                self.assertTrue(second_result['result']['link_discovery']['reused_snapshot'])
                self.assertTrue(second_result['result']['partial'])
                self.assertEqual(second_result['result']['link_discovery']['pending_count'], 0)
                self.assertEqual(second_result['cursor'], CURSOR_PREFIX + second['id'])
                third = discovery_task('best-effort-recovery', cursor=second_result['cursor'], until=SECOND_UNTIL)
                fixture.tasks.append(third)
                phase.update(blocked=False, now=10001)
                restarted.tick()
                completed = fixture.completed[third['id']]
                self.assertEqual([call.args[2] for call in discovery._attempt.call_args_list], [9, 10, 11])
                self.assertEqual(completed['cursor'], '')
                self.assertFalse(completed['result']['partial'])
                self.assertTrue(completed['result']['web_window_coverage']['snapshot_complete'])
                self.assertEqual(completed['checkpoint']['high_watermark'], SECOND_UNTIL)
                recovered = restarted.journal.get(third['id'])
                for key, value in original_times.items():
                    self.assertEqual(recovered['web_page_times'][key], value)
            self.assertEqual(len(fixture.submissions), 3)
            self.assertEqual(len({message['content']['canonical_url'] for message in fixture.submissions}), 3)
            self.assertTrue(all(message['content']['platform_payload']['published_at'] is None
                                for message in fixture.submissions))

    def test_missing_pages_without_deliverable_links_still_fail_instead_of_reporting_empty_success(self):
        incoming = discovery_task('best-effort-empty-blocked')
        fixture = Fixture([incoming])
        fixture.platform = 'google_search'
        with source_fixture(fixture, links=0) as (runner, path, discovery, phase):
            runner.tick()
            self.assertNotIn(incoming['id'], fixture.completed)
            self.assertEqual(fixture.failures[incoming['id']]['message'], 'google_search_page_unconfirmed')
            self.assertNotIn('checkpoint', runner.journal.get(incoming['id']))
            self.assertFalse(fixture.submissions)

    def test_quantity_first_keeps_upstream_failure_when_no_results_are_available(self):
        incoming = discovery_task('quantity-first-blocked')
        fixture = Fixture([incoming])
        fixture.platform = 'google_search'
        with source_fixture(fixture, links=0) as (runner, path, discovery, phase):
            runner.fetch.quantity_first = True
            runner.tick()
            self.assertNotIn(incoming['id'], fixture.completed)
            self.assertEqual(fixture.failures[incoming['id']]['message'], 'google_search_page_unconfirmed')
            self.assertFalse(fixture.submissions)

    def test_refused_source_does_not_become_partial_success(self):
        incoming = discovery_task('best-effort-refused')
        fixture = Fixture([incoming])
        fixture.platform = 'google_search'
        with source_fixture(fixture, reason='google_consent') as (runner, path, discovery, phase):
            runner.tick()
            self.assertNotIn(incoming['id'], fixture.completed)
            self.assertIn(incoming['id'], fixture.failures)
            self.assertNotIn('checkpoint', runner.journal.get(incoming['id']))

    def test_resuming_missing_pages_preserves_cooldown_before_any_new_request(self):
        first = discovery_task('best-effort-cooldown-first')
        fixture = Fixture([first])
        fixture.platform = 'google_search'
        with source_fixture(fixture, links=1) as (runner, path, discovery, phase):
            runner.tick()
            self.assertIn(first['id'], fixture.completed)
            second = discovery_task('best-effort-cooldown-next', cursor=fixture.completed[first['id']]['cursor'],
                                    until=SECOND_UNTIL)
            fixture.tasks.append(second)
            discovery._attempt.reset_mock()
            runner.fetch.defer_waits = True
            with self.assertRaises(KeywordTaskDeferred) as deferred:
                runner.tick()
            self.assertEqual(deferred.exception.retry_at, 10000)
            discovery._attempt.assert_not_called()
            state = runner.journal.get(second['id'])
            self.assertEqual(len(state['web_pages']), 8)
            self.assertEqual(state['web_failures']['fixtures:9']['retry_at'], 10000)

    def test_failed_continuation_keeps_later_cooldown_for_the_next_scheduled_task(self):
        first = discovery_task('best-effort-repeated-first')
        fixture = Fixture([first])
        fixture.platform = 'google_search'
        with source_fixture(fixture, links=1) as (runner, path, discovery, phase):
            runner.tick()
            cursor = fixture.completed[first['id']]['cursor']
            second = discovery_task('best-effort-repeated-blocked', cursor=cursor, until=SECOND_UNTIL)
            fixture.tasks.append(second)
            phase.update(now=10001, retry_at=20000)
            runner.tick()
            self.assertIn(second['id'], fixture.failures)
            self.assertNotIn(second['id'], fixture.completed)
            third = discovery_task('best-effort-repeated-next', cursor=cursor, until=SECOND_UNTIL)
            fixture.tasks.append(third)
            discovery._attempt.reset_mock()
            runner.fetch.defer_waits = True
            phase['now'] = 10002
            with self.assertRaises(KeywordTaskDeferred) as deferred:
                runner.tick()
            self.assertEqual(deferred.exception.retry_at, 20000)
            discovery._attempt.assert_not_called()

    def test_initial_failure_resumes_then_a_completed_snapshot_does_not_freeze_future_searches(self):
        first = discovery_task('best-effort-empty-initial')
        fixture = Fixture([first])
        fixture.platform = 'google_search'
        with source_fixture(fixture, links=0) as (runner, path, discovery, phase):
            runner.tick()
            self.assertIn(first['id'], fixture.failures)
            second = discovery_task('best-effort-empty-recovered', until=SECOND_UNTIL)
            fixture.tasks.append(second)
            phase.update(blocked=False, now=10001)
            discovery._attempt.reset_mock()
            runner.tick()
            self.assertEqual([call.args[2] for call in discovery._attempt.call_args_list], [9, 10, 11])
            self.assertEqual(fixture.completed[second['id']]['cursor'], '')
            third = discovery_task('best-effort-fresh-after-recovery', until=SECOND_UNTIL)
            fixture.tasks.append(third)
            discovery._attempt.reset_mock()
            runner.tick()
            self.assertEqual([call.args[2] for call in discovery._attempt.call_args_list], list(range(1, 12)))
            self.assertEqual(fixture.completed[third['id']]['collected_count'], 0)
            self.assertEqual(len(fixture.submissions), 1)

    def test_publication_mode_keeps_strict_coverage_failure(self):
        incoming = discovery_task('best-effort-publication', mode='publication')
        fixture = Fixture([incoming])
        fixture.platform = 'google_search'
        with source_fixture(fixture) as (runner, path, discovery, phase):
            with patch.object(SourceScanner, 'web_publications'):
                runner.tick()
            self.assertNotIn(incoming['id'], fixture.completed)
            self.assertIn(incoming['id'], fixture.failures)
            self.assertNotIn('checkpoint', runner.journal.get(incoming['id']))

    def test_unconfirmed_ingest_cannot_claim_partial_delivery(self):
        incoming = discovery_task('best-effort-ingest-rejected')
        fixture = Fixture([incoming])
        fixture.platform = 'google_search'
        with source_fixture(fixture) as (runner, path, discovery, phase):
            with patch.object(runner, 'persist', side_effect=KeywordTaskError('keyword_ingest_failed')):
                runner.tick()
            self.assertNotIn(incoming['id'], fixture.completed)
            failure = fixture.failures[incoming['id']]
            self.assertEqual(failure['message'], 'keyword_ingest_failed')
            self.assertEqual(failure['result']['document_ids'], [])
            self.assertEqual(failure['result']['delivery_status'], 'none')
            self.assertNotIn('已交付确认链接', failure['result'].get('message', ''))

    def test_partial_completion_guard_rejects_unverified_targets_and_nonrecoverable_errors(self):
        incoming = discovery_task('best-effort-guard')
        fixture = Fixture([incoming])
        fixture.platform = 'google_search'
        with source_fixture(fixture) as (runner, path, discovery, phase):
            runner.tick()
            saved = runner.journal.get(incoming['id'])
            self.assertIn('google_http_429', partial_discovery_warnings(saved))
            for field in ('unverified_observations', 'unresolved_targets'):
                with self.subTest(field=field):
                    invalid = deepcopy(saved)
                    invalid['web_window_coverage'][field] = 1
                    self.assertEqual(partial_discovery_warnings(invalid), [])
            for reason in ('google_http_403', 'openserp_proxy_auth', 'openserp_incomplete_page'):
                with self.subTest(reason=reason):
                    invalid = deepcopy(saved)
                    invalid['web_failures']['fixtures:9']['reason'] = reason
                    self.assertEqual(partial_discovery_warnings(invalid), [])
            invalid = deepcopy(saved)
            invalid['web_failures']['fixtures:9']['refused'] = True
            self.assertEqual(partial_discovery_warnings(invalid), [])


@unittest.skipUnless(os.getenv('TEST_DATABASE_URL'), 'isolated PostgreSQL required')
class DirectDiscoveryProgressTests(SearchDatabaseFixture, unittest.TestCase):
    def test_scan_progress_survives_reopen_and_is_bound_to_scope_and_cursor(self):
        from realtime.middle_direct import DirectTasks
        from realtime.middle_keyword_runtime import DirectJournal

        incoming = discovery_task('progress-failed')
        parsed = KeywordTask.parse(incoming)
        state = dict(task=incoming, web_pages={'fixtures:1': []},
                     web_failures={'fixtures:2': {'reason': 'google_http_429', 'retry_at': 20000}})
        with patch.dict(os.environ, SEARCHFLOW_WEB_LINK_DISCOVERY_ENABLED='1'):
            direct = DirectTasks(self.base, Mock(), source='google_web', config=self.config)
            journal = DirectJournal(direct, {})
            journal.save_discovery_scan(parsed, state)
            reopened = DirectJournal(DirectTasks(self.base, Mock(), source='google_web', config=self.config), {})
            progress = reopened.discovery_scan(parsed)
            self.assertEqual(progress['web_failures']['fixtures:2']['retry_at'], 20000)
            self.assertEqual(progress['source_task_id'], incoming['id'])
            other_scope = KeywordTask.parse(dict(incoming, spec_id='foreign-spec'))
            self.assertIsNone(reopened.discovery_scan(other_scope))
            other_cursor = KeywordTask.parse(dict(incoming, payload=dict(incoming['payload'], cursor='other-cursor')))
            self.assertIsNone(reopened.discovery_scan(other_cursor))
            with self.base.connect() as database:
                from psycopg.types.json import Jsonb
                database.execute('INSERT INTO sf_middle_direct_tasks(task_id,source_platform,state,status) '
                                 'VALUES(%s,%s,%s,%s)',
                                 (incoming['id'], 'google_search', Jsonb({'keyword': state}), 'succeeded'))
            self.assertIsNone(reopened.discovery_scan(parsed))
