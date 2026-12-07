import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from realtime.config import Config
from realtime.discovery import GoogleBlocked, SearchDiscovery
from realtime.middle_keyword import KeywordTaskDeferred, KeywordTaskError
from realtime.middle_keyword_sources import SourceScanner, continuous_web_proxy_retry
from realtime.product import now
from realtime.proxy_pool import ProxyPool, ProxyRecord


class KeywordProxyRoundTests(unittest.TestCase):
    def setUp(self):
        self.directory = self.enterContext(TemporaryDirectory())
        self.config = Config(proxy_cache_dir=Path(self.directory))
        self.records = [ProxyRecord(f'192.0.2.{index}', 1080, 'socks5', last_checked=now().isoformat())
                        for index in range(1, 6)]
        self.pool = ProxyPool(self.config)
        self.pool.cache.publish('private', self.records, None)
        self.state = {'web_pages': {'fixture:1': []}}
        self.scanner = SourceScanner('google_search', None, defer_waits=True)

    def discovery(self, outcomes, pool=None, *, continuous=True):
        discovery = SearchDiscovery(providers=('openserp',), proxy_pool=pool or self.pool,
                                    proxy_profile='private', proxy_min_interval_seconds=0)
        self.addCleanup(discovery.close)
        discovery.refresh_web_pages = range(1, 12)
        discovery.live_collection_stop_at = now().timestamp() + 900
        discovery.continuous_web_proxy_retry = continuous
        discovery.live_web_reserver = Mock(return_value=(True, 0))
        discovery.transport = Mock(require_locale_evidence=False, openserp_request_timeout_seconds=60,
                                   last_evidence={}, last_serp_response={
            'upstream_metadata': {'organic_link_counts': {'observed': 0, 'saved': 0}},
        })
        discovery.transport.fetch.side_effect = outcomes
        return discovery

    def collect(self, discovery, state=None):
        return self.scanner.web_page(discovery, 'fixture', 2, self.state if state is None else state,
                                     'fixture:2', lambda: None, lambda state: None)

    def test_fourth_exit_can_recover_the_same_page(self):
        for reason in ('openserp_proxy_connect', 'openserp_proxy_auth', 'openserp_proxy_timeout'):
            with self.subTest(reason=reason):
                pool = ProxyPool(self.config)
                discovery = self.discovery([GoogleBlocked(reason) for _ in range(3)] + [[]], pool)
                self.assertEqual(self.collect(discovery, {'web_pages': {'fixture:1': []}}), [])
                calls = discovery.transport.fetch.call_args_list
                self.assertEqual([call.args[2] for call in calls], [2, 2, 2, 2])
                self.assertEqual(len({call.kwargs['proxy_key'] for call in calls}), 4)

    def test_unselected_task_keeps_bounded_upstream_retries_and_transport_failover(self):
        state = {'web_pages': {'fixture:1': []}, 'web_failures': {'fixture:2': {
            'reason': 'google_http_403', 'claim_request_failures': 2, 'request_failures': 2,
        }}}
        discovery = self.discovery(GoogleBlocked('google_http_403', 403), continuous=False)
        with self.assertRaisesRegex(KeywordTaskError, 'google_search_page_unconfirmed'):
            self.collect(discovery, state)
        discovery.transport.fetch.assert_called_once()
        self.assertNotIn('web_proxy_rounds', state)

        transport = self.discovery([GoogleBlocked('openserp_proxy_connect') for _ in range(3)] + [[]],
                                   ProxyPool(self.config), continuous=False)
        self.assertEqual(self.collect(transport, {'web_pages': {'fixture:1': []}}), [])
        self.assertEqual(len({call.kwargs['proxy_key'] for call in transport.transport.fetch.call_args_list}), 4)

    def test_pilot_flag_selects_exactly_one_task_and_can_be_removed(self):
        flag = Path(self.directory) / 'pilot-task-id'
        with patch('realtime.middle_keyword_sources.WEB_PROXY_RETRY_TASK', flag):
            self.assertFalse(continuous_web_proxy_retry('ctask_selected'))
            flag.write_text('ctask_selected\n', encoding='ascii')
            self.assertTrue(continuous_web_proxy_retry('ctask_selected'))
            self.assertFalse(continuous_web_proxy_retry('ctask_selected_other'))
            flag.write_text('ctask_selected\nctask_other\n', encoding='ascii')
            self.assertFalse(continuous_web_proxy_retry('ctask_selected'))
            self.assertFalse(continuous_web_proxy_retry('ctask_other'))
            flag.unlink()
            self.assertFalse(continuous_web_proxy_retry('ctask_selected'))

    def test_unselected_task_keeps_initial_round_if_another_host_disappears(self):
        self.pool.cache.publish('private', self.records[:2], None)
        discovery = self.discovery([], continuous=False)
        cache_file = self.pool.cache.path('private')
        refresh_mtime = cache_file.stat().st_mtime + 1

        def transport(*args, **kwargs):
            first_host = kwargs['proxy_key'].split(':', 1)[0]
            surviving = [record for record in self.records[:2] if record.host == first_host]
            self.pool.cache.publish('private', surviving, None)
            os.utime(cache_file, times=(refresh_mtime, refresh_mtime))
            raise GoogleBlocked('openserp_proxy_connect')

        discovery.transport.fetch.side_effect = transport
        with self.assertRaises(KeywordTaskDeferred):
            self.collect(discovery)
        discovery.transport.fetch.assert_called_once()
        self.assertNotIn('proxy_hosts_tried', self.state['web_failures']['fixture:2'])

    def test_all_exits_are_visited_before_round_wait_and_state_survives_restart(self):
        discovery = self.discovery(GoogleBlocked('openserp_proxy_connect'))
        with self.assertRaises(KeywordTaskDeferred):
            self.collect(discovery)
        calls = discovery.transport.fetch.call_args_list
        self.assertEqual(len(calls), 5)
        self.assertEqual(len({call.kwargs['proxy_key'] for call in calls}), 5)
        saved = json.loads(json.dumps(self.state))
        self.assertEqual(saved['web_pages'], {'fixture:1': []})
        self.assertNotIn('192.0.2.', json.dumps(saved))
        self.assertEqual(saved['web_failures']['fixture:2']['proxy_hosts_tried'], 5)
        reopened = self.discovery([[]], ProxyPool(self.config))
        with self.assertRaises(KeywordTaskDeferred):
            self.collect(reopened, saved)
        reopened.transport.fetch.assert_not_called()

    def test_rate_limit_retry_after_is_not_skipped_by_rotating(self):
        deadline = now().timestamp() + 300
        discovery = self.discovery(GoogleBlocked('google_http_429', retry_after=deadline))
        discovery.transport.last_serp_response['web_rate_limit'] = {'retry_at': deadline}
        with self.assertRaises(KeywordTaskDeferred) as waiting:
            self.collect(discovery)
        self.assertGreaterEqual(waiting.exception.retry_at, deadline)
        discovery.transport.fetch.assert_called_once()

    def test_expired_page_deadline_does_not_discard_remaining_exits(self):
        clock = [now().timestamp()]
        discovery = self.discovery([])
        discovery.live_collection_stop_at = clock[0] + 1
        def transport(*args, **kwargs):
            if discovery.transport.fetch.call_count == 1:
                clock[0] += 2
                raise GoogleBlocked('openserp_proxy_connect')
            return []
        discovery.transport.fetch.side_effect = transport
        with patch('realtime.middle_keyword_sources.time.time', side_effect=lambda: clock[0]):
            self.assertEqual(self.collect(discovery), [])
        self.assertEqual(discovery.transport.fetch.call_count, 2)

    def test_restart_preserves_tried_exits_and_uses_remaining_hosts(self):
        discovery = self.discovery([GoogleBlocked('openserp_proxy_connect')])
        def cancelled():
            if discovery.transport.fetch.call_count:
                raise RuntimeError('lease_lost')
        with self.assertRaisesRegex(RuntimeError, 'lease_lost'):
            self.scanner.web_page(discovery, 'fixture', 2, self.state, 'fixture:2', cancelled, lambda state: None)
        saved = json.loads(json.dumps(self.state))
        previous = discovery.transport.fetch.call_args.kwargs['proxy_key']
        reopened = self.discovery([[]], ProxyPool(self.config))
        self.assertEqual(self.collect(reopened, saved), [])
        self.assertNotEqual(previous, reopened.transport.fetch.call_args.kwargs['proxy_key'])

    def test_protocol_aliases_do_not_count_as_another_exit(self):
        aliases = [self.records[0], ProxyRecord('192.0.2.1', 8080, 'http', last_checked=now().isoformat())]
        self.pool.cache.publish('private', aliases, None)
        discovery = self.discovery(GoogleBlocked('openserp_proxy_connect'))
        with self.assertRaises(KeywordTaskDeferred):
            self.collect(discovery)
        discovery.transport.fetch.assert_called_once()

    def test_captcha_waits_before_any_other_request(self):
        discovery = self.discovery([GoogleBlocked('google_captcha', captcha=True), []])
        started = now().timestamp()
        with self.assertRaises(KeywordTaskDeferred) as waiting:
            self.collect(discovery)
        self.assertGreaterEqual(waiting.exception.retry_at, started + 60)
        self.assertLess(waiting.exception.retry_at, started + 65)
        discovery.transport.fetch.assert_called_once()

    def test_captcha_backoff_escalates_across_restarts_and_preserves_pages(self):
        clock = [now().timestamp()]
        state = {'web_pages': {'fixture:1': []}}
        with patch('realtime.middle_keyword_sources.time.time', side_effect=lambda: clock[0]):
            for count, delay in enumerate((60, 120, 240, 480, 960, 1800, 1800), start=1):
                discovery = self.discovery(GoogleBlocked('google_captcha', captcha=True), ProxyPool(self.config))
                with self.assertRaises(KeywordTaskDeferred) as waiting:
                    self.collect(discovery, state)
                self.assertEqual(waiting.exception.retry_at, clock[0] + delay)
                self.assertEqual(state['web_failures']['fixture:2']['captcha_failures'], count)
                self.assertEqual(state['web_pages'], {'fixture:1': []})
                state = json.loads(json.dumps(state))
                early = self.discovery([[]], ProxyPool(self.config))
                with self.assertRaises(KeywordTaskDeferred):
                    self.collect(early, state)
                early.transport.fetch.assert_not_called()
                clock[0] = waiting.exception.retry_at + 1

    def test_captcha_and_forbidden_honor_server_wait_before_retry(self):
        for reason in ('google_captcha', 'google_http_403'):
            with self.subTest(reason=reason):
                clock = now().timestamp()
                discovery = self.discovery(GoogleBlocked(reason, captcha=reason == 'google_captcha',
                                                         retry_after=clock + 3600))
                with patch('realtime.middle_keyword_sources.time.time', return_value=clock):
                    with self.assertRaises(KeywordTaskDeferred) as waiting:
                        self.collect(discovery, {'web_pages': {'fixture:1': []}})
                self.assertGreaterEqual(waiting.exception.retry_at, clock + 3600)
                discovery.transport.fetch.assert_called_once()

    def test_existing_thirty_minute_wait_is_not_shortened_by_upgrade(self):
        clock = now().timestamp()
        state = {'web_pages': {'fixture:1': []}, 'web_failures': {'fixture:2': {
            'reason': 'google_captcha', 'retry_at': clock + 1800, 'request_failures': 0,
        }}}
        discovery = self.discovery([[]])
        with patch('realtime.middle_keyword_sources.time.time', return_value=clock):
            with self.assertRaises(KeywordTaskDeferred) as waiting:
                self.collect(discovery, state)
        self.assertEqual(waiting.exception.retry_at, clock + 1800)
        discovery.transport.fetch.assert_not_called()

    def test_captcha_counter_survives_a_different_failure_and_resets_after_success(self):
        clock = [now().timestamp()]
        state = {'web_pages': {'fixture:1': []}, 'web_failures': {'fixture:2': {
            'reason': 'google_captcha', 'retry_at': clock[0],
        }}}
        self.scanner.web_failure(state, 'fixture:2', 2, 'google_timeout', 1, lambda state: None)
        state = json.loads(json.dumps(state))
        with patch('realtime.middle_keyword_sources.time.time', side_effect=lambda: clock[0]):
            discovery = self.discovery(GoogleBlocked('google_captcha', captcha=True))
            with self.assertRaises(KeywordTaskDeferred) as waiting:
                self.collect(discovery, state)
            self.assertEqual(waiting.exception.retry_at, clock[0] + 120)
            self.assertEqual(state['web_failures']['fixture:2']['captcha_failures'], 2)
            clock[0] = waiting.exception.retry_at
            self.assertEqual(self.collect(self.discovery([[]], ProxyPool(self.config)), state), [])
            self.assertNotIn('fixture:2', state['web_failures'])
            with self.assertRaises(KeywordTaskDeferred) as fresh:
                self.collect(self.discovery(GoogleBlocked('google_captcha', captcha=True), ProxyPool(self.config)), state)
            self.assertEqual(fresh.exception.retry_at, clock[0] + 60)
            self.assertEqual(state['web_pages'], {'fixture:1': []})

    def test_upstream_forbidden_does_not_rotate_immediately(self):
        discovery = self.discovery([GoogleBlocked('google_http_403', 403), []])
        started = now().timestamp()
        with self.assertRaises(KeywordTaskDeferred) as waiting:
            self.collect(discovery)
        self.assertGreaterEqual(waiting.exception.retry_at, started + 60)
        discovery.transport.fetch.assert_called_once()

    def test_upstream_blocks_visit_remaining_hosts_after_durable_cooldown(self):
        for reason, delay in (('google_http_403', 60), ('google_captcha', 60), ('google_http_429', 300)):
            with self.subTest(reason=reason):
                clock = [now().timestamp()]
                state = {'web_pages': {'fixture:1': []}}
                attempted = []
                with patch('realtime.middle_keyword_sources.time.time', side_effect=lambda: clock[0]):
                    for attempt in range(4):
                        discovery = self.discovery([[]] if attempt == 3 else GoogleBlocked(
                            reason, captcha=reason == 'google_captcha',
                            retry_after=clock[0] + delay if reason == 'google_http_429' else None),
                            ProxyPool(self.config))
                        if attempt == 3:
                            self.assertEqual(self.collect(discovery, state), [])
                        else:
                            with self.assertRaises(KeywordTaskDeferred) as waiting:
                                self.collect(discovery, state)
                            self.assertGreaterEqual(waiting.exception.retry_at, clock[0] + delay)
                            state = json.loads(json.dumps(state))
                            early = self.discovery([[]], ProxyPool(self.config))
                            with self.assertRaises(KeywordTaskDeferred):
                                self.collect(early, state)
                            early.transport.fetch.assert_not_called()
                            clock[0] = waiting.exception.retry_at + 1
                        discovery.transport.fetch.assert_called_once()
                        attempted.append(discovery.transport.fetch.call_args.kwargs['proxy_key'])
                self.assertEqual(len(set(attempted)), 4)
                self.assertEqual(state['web_pages'], {'fixture:1': []})
                self.assertNotIn('web_proxy_rounds', state)

    def test_exhausted_pool_defers_without_consuming_a_task_attempt(self):
        discovery = self.discovery(GoogleBlocked('openserp_proxy_connect'))
        with self.assertRaises(KeywordTaskDeferred) as waiting:
            self.collect(discovery)
        self.assertEqual(discovery.transport.fetch.call_count, 5)
        saved = json.loads(json.dumps(self.state))
        self.assertEqual(saved['web_failures']['fixture:2']['proxy_hosts_tried'], 5)
        with patch('realtime.middle_keyword_sources.time.time', return_value=waiting.exception.retry_at + 1):
            reopened = self.discovery([[]], ProxyPool(self.config))
            reopened.live_collection_stop_at = now().timestamp() - 1
            self.assertEqual(self.collect(reopened, saved), [])
        reopened.transport.fetch.assert_called_once()
        self.assertEqual(saved['web_pages'], {'fixture:1': []})

    def test_upstream_pool_exhaustion_keeps_task_and_pages_for_next_round(self):
        clock = [now().timestamp()]
        state = {'web_pages': {'fixture:1': []}}
        attempted = []
        with patch('realtime.middle_keyword_sources.time.time', side_effect=lambda: clock[0]):
            for attempt in range(5):
                discovery = self.discovery(GoogleBlocked('google_http_403', 403), ProxyPool(self.config))
                with self.assertRaises(KeywordTaskDeferred) as waiting:
                    self.collect(discovery, state)
                discovery.transport.fetch.assert_called_once()
                attempted.append(discovery.transport.fetch.call_args.kwargs['proxy_key'])
                self.assertGreater(waiting.exception.retry_at, clock[0])
                state = json.loads(json.dumps(state))
                clock[0] = waiting.exception.retry_at + 1
            self.assertEqual(len(set(attempted)), 5)
            self.assertEqual(state['web_failures']['fixture:2']['proxy_hosts_tried'], 5)
            reopened = self.discovery([[]], ProxyPool(self.config))
            self.assertEqual(self.collect(reopened, state), [])
        self.assertEqual(state['web_pages'], {'fixture:1': []})

    def test_expired_deadline_does_not_prevent_recovery_when_pool_returns(self):
        discovery = self.discovery([[]])
        discovery.live_collection_stop_at = now().timestamp() - 1
        self.assertEqual(self.collect(discovery), [])
        discovery.transport.fetch.assert_called_once()

    def test_every_saved_upstream_failure_preserves_cooldown_on_restart(self):
        for reason, delay in (('google_http_403', 60), ('google_captcha', 60), ('google_http_429', 900)):
            with self.subTest(reason=reason):
                started = now().timestamp()
                discovery = self.discovery(GoogleBlocked(reason, captcha=reason == 'google_captcha',
                    retry_after=started + delay if reason == 'google_http_429' else None))
                state = {'web_pages': {'fixture:1': []}}
                saved = []
                with self.assertRaises(KeywordTaskDeferred):
                    self.scanner.web_page(discovery, 'fixture', 2, state, 'fixture:2', lambda: None,
                        lambda current: saved.append(json.loads(json.dumps(current))))
                self.assertTrue(saved)
                for snapshot in saved:
                    reopened = self.discovery([[]], ProxyPool(self.config))
                    with patch('realtime.middle_keyword_sources.time.time', return_value=started + 1):
                        with self.assertRaises(KeywordTaskDeferred) as waiting:
                            self.collect(reopened, snapshot)
                    self.assertGreaterEqual(waiting.exception.retry_at, started + delay)
                    reopened.transport.fetch.assert_not_called()

    def test_long_pool_round_yields_without_losing_untried_hosts(self):
        clock = [now().timestamp()]
        state = {'web_pages': {'fixture:1': []}}
        with patch('realtime.middle_keyword_sources.time.time', side_effect=lambda: clock[0]):
            discovery = self.discovery([])
            step_deadline = clock[0] + 900
            def transport(*args, **kwargs):
                self.assertLessEqual(kwargs['collection_stop_at'], step_deadline)
                clock[0] += 460
                raise GoogleBlocked('openserp_proxy_connect')
            discovery.transport.fetch.side_effect = transport
            with self.assertRaises(KeywordTaskDeferred):
                self.collect(discovery, state)
            self.assertEqual(discovery.transport.fetch.call_count, 2)
            previous = {call.kwargs['proxy_key'] for call in discovery.transport.fetch.call_args_list}
            reopened = self.discovery([[]], ProxyPool(self.config))
            self.assertEqual(self.collect(reopened, json.loads(json.dumps(state))), [])
            self.assertNotIn(reopened.transport.fetch.call_args.kwargs['proxy_key'], previous)

    def test_transport_failover_does_not_reset_upstream_retry_budget(self):
        discovery = self.discovery([GoogleBlocked('openserp_proxy_connect')])
        state = self.state
        state['web_failures'] = {'fixture:2': {
            'reason': 'google_http_403', 'claim_request_failures': 2, 'request_failures': 2,
        }}

        def yield_after_transport():
            if discovery.transport.fetch.call_count:
                raise KeywordTaskDeferred(now().timestamp())

        with self.assertRaises(KeywordTaskDeferred):
            self.scanner.web_page(discovery, 'fixture', 2, state, 'fixture:2',
                                  yield_after_transport, lambda state: None)
        reopened = self.discovery(GoogleBlocked('google_http_403', 403), ProxyPool(self.config))
        with self.assertRaises(KeywordTaskDeferred):
            self.collect(reopened, json.loads(json.dumps(state)))
        reopened.transport.fetch.assert_called_once()
        self.assertEqual(state['web_failures']['fixture:2']['claim_request_failures'], 2)

    def test_empty_pool_defers_without_sending_or_claiming_success(self):
        self.pool.cache.publish('private', [], None)
        discovery = self.discovery([[]])
        with self.assertRaises(KeywordTaskDeferred):
            self.collect(discovery)
        discovery.transport.fetch.assert_not_called()
