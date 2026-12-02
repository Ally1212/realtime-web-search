import time
import tempfile
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

from realtime.config import Config
from realtime.discovery import GoogleBlocked, ProviderCooldownRegistry, SearchDiscovery, SearchResult
from realtime.proxy_pool import ProxyCache, ProxyPool, ProxyRecord
from realtime.serp_worker import make_discovery


class DiscoveryTests(unittest.TestCase):
    def test_realtime_proxy_selection_only_uses_fresh_country_verified_keys(self):
        pool = Mock()
        pool.available_count.return_value = 2
        pool.choose.return_value = ('http://us-proxy:80', 'us-key')
        pool.openserp_proxy_url.return_value = 'http://relay:19001'
        discovery = SearchDiscovery(providers=('openserp',), proxy_pool=pool, proxy_profile='private',
                                    proxy_reserver=lambda *args: (True, 0))
        self.addCleanup(discovery.close)
        discovery.transport.require_locale_evidence = True
        with patch('realtime.google_serp_egress.verified_proxy_keys', return_value={'us-key'}) as verified:
            self.assertEqual(discovery._select_proxy('openserp'), ('http://relay:19001', 'us-key'))
        verified.assert_called_once_with(pool, 'private', 'US')
        self.assertEqual(pool.choose.call_args.kwargs['eligible_keys'], {'us-key'})
        pool.choose.reset_mock()
        with patch('realtime.google_serp_egress.verified_proxy_keys', return_value=set()):
            with self.assertRaisesRegex(GoogleBlocked, 'serp_locale_unverified'):
                discovery._select_proxy('openserp')
        pool.choose.assert_not_called()

    def test_known_local_proxy_wait_does_not_reserve_source_slots(self):
        pool = Mock()
        pool.next_available_seconds.return_value = 6
        pool.available_count.side_effect = [0, 1]
        pool.choose.side_effect = [None, ('http://fixture-proxy:80', 'fixture-proxy')]
        store = Mock()
        store.acquire_discovery_slot.return_value = {'allowed': True, 'wait': 0}
        store.reserve_google_proxy.return_value = True, 0
        d = make_discovery(Config(), store, Mock(),
                           {'id':'test-campaign', 'query':'test', 'proxy_profile':'private'},
                           proxy_pool=pool)
        self.addCleanup(d.close)
        d.should_continue = lambda: True
        expected = [SearchResult('https://example.org/result', 'Result', ('openserp',))]
        d.transport.fetch = Mock(return_value=expected)
        with self.assertRaisesRegex(GoogleBlocked, 'google_proxy_unavailable'):
            d._attempt('openserp', 'test', 2)
        self.assertEqual(d.proxy_wait_seconds, 6)
        store.acquire_discovery_slot.assert_not_called()
        store.reserve_google_proxy.assert_not_called()
        d.transport.fetch.assert_not_called()

        pool.next_available_seconds.return_value = 0
        pool.available_count.side_effect = None
        pool.available_count.return_value = 1
        pool.choose.side_effect = None
        pool.choose.return_value = ('http://fixture-proxy:80', 'fixture-proxy')
        self.assertEqual(d._attempt('openserp', 'test', 2), expected)
        self.assertEqual([call.args[0] for call in store.acquire_discovery_slot.call_args_list],
                         ['google_openserp', 'google_web'])
        store.reserve_google_proxy.assert_called_once()
        d.transport.fetch.assert_called_once()

    def test_openserp_query_pages_share_sticky_affinity(self):
        pool = Mock()
        pool.available_count.return_value = 1
        pool.choose.return_value = ("http://proxy.example:80", "proxy-key")
        d = SearchDiscovery(
            providers=("openserp",), proxy_pool=pool, proxy_profile="private",
            proxy_reserver=lambda *args, **kwargs: (True, 0),
            source_slot_acquirer=Mock(return_value={"allowed": True, "wait": 0}),
        )
        d.transport.fetch = Mock(return_value=[SearchResult("https://example.org", "Result", ("openserp",))])

        d._attempt("openserp", "same query", 1)
        d._attempt("openserp", "same query", 2)
        sticky = [call.kwargs["sticky_key"] for call in pool.choose.call_args_list]
        self.assertEqual(sticky[0], sticky[1])
        self.assertTrue(sticky[0].startswith("google-query:"))
        self.assertNotIn("same query", sticky[0])

        d._attempt("openserp", "different query", 1)
        self.assertNotEqual(sticky[0], pool.choose.call_args_list[-1].kwargs["sticky_key"])

    def test_openserp_query_pages_reserve_exit_on_every_page(self):
        pool = Mock()
        pool.available_count.return_value = 2
        pool.choose.return_value = ("http://proxy.example:80", "proxy-key")
        reserve = Mock(return_value=(True, 0))
        d = SearchDiscovery(
            providers=("openserp",), proxy_pool=pool, proxy_profile="private",
            proxy_reserver=reserve,
            source_slot_acquirer=Mock(return_value={"allowed": True, "wait": 0}),
        )
        d.transport.fetch = Mock(return_value=[SearchResult("https://example.org", "Result", ("openserp",))])

        d._attempt("openserp", "same query", 1)
        d._attempt("openserp", "same query", 2)

        self.assertEqual(reserve.call_count, 2)
        self.assertEqual([row['proxy_hash'] for row in d.attempts], [
            d._proxy_hash('openserp', 'proxy-key'),
            d._proxy_hash('openserp', 'proxy-key'),
        ])

    def test_openserp_health_hash_is_separate_from_legacy_transport(self):
        key = '192.0.2.1:8080/http'
        self.assertNotEqual(
            SearchDiscovery._proxy_hash('openserp', key),
            SearchDiscovery._proxy_hash('wml', key),
        )

    def test_openserp_supports_http_and_socks_exits_through_relay(self):
        for protocol, port in (('http', 8080), ('socks5', 1080)):
            with self.subTest(protocol=protocol), tempfile.TemporaryDirectory() as directory:
                record = ProxyRecord('192.0.2.1', port, protocol)
                cache = ProxyCache(Path(directory))
                cache.publish('private', [record], None)
                pool = ProxyPool(Config(proxy_cache_dir=Path(directory), openserp_proxy_relay_host='proxy-relay'))
                discovery = SearchDiscovery(
                    providers=("openserp",), proxy_pool=pool, proxy_profile="private",
                    proxy_reserver=lambda *args, **kwargs: (True, 0),
                )
                with patch.object(ProxyRecord, 'fresh', return_value=True):
                    selected = discovery._select_proxy('openserp')
                    self.assertEqual(selected[1], record.key)
                    self.assertTrue(selected[0].startswith('http://proxy-relay:'))
                    self.assertNotIn('192.0.2.1', selected[0])

    def test_openserp_captcha_cools_shared_provider_before_wml(self):
        pool = Mock()
        pool.available_count.return_value = 2
        pool.choose.side_effect = [
            ("http://proxy-1.example:80", "proxy-1"),
            ("http://proxy-2.example:80", "proxy-2"),
        ]
        pool.google_identity_for_scope.return_value = ("group", ["alias"])
        pool.google_identity.return_value = ("group", ["alias"])
        expected = [SearchResult("https://example.com/ai", "AI", ("google_web",))]
        registry = ProviderCooldownRegistry()
        d = SearchDiscovery(
            providers=("openserp", "wml"), proxy_pool=pool,
            proxy_profile="private", proxy_provider_attempts=3,
            proxy_group_reserver=Mock(return_value=(True, 0)),
            source_slot_acquirer=Mock(return_value={"allowed": True}),
            provider_cooldowns=registry,
        )
        d.transport.fetch = Mock(side_effect=[
            GoogleBlocked("google_captcha", captcha=True),
            expected,
        ])
        self.assertEqual(d._discover_google_page("AI", 1), expected)
        self.assertEqual(
            [call.args[0] for call in d.transport.fetch.call_args_list],
            ["openserp", "wml"],
        )
        self.assertTrue(registry.cooling("openserp"))

    def test_openserp_service_failure_cools_provider_without_penalizing_proxy(self):
        pool, recorder = Mock(), Mock()
        pool.available_count.return_value = 1
        pool.choose.return_value = ("http://proxy.example:80", "proxy-key")
        pool.google_identity_for_scope.return_value = ("group", ["alias"])
        d = SearchDiscovery(
            providers=("openserp",), proxy_pool=pool, proxy_profile="private",
            proxy_group_reserver=Mock(return_value=(True, 0)),
            proxy_result_recorder=recorder,
            source_slot_acquirer=Mock(return_value={"allowed": True}),
        )
        d.transport.fetch = Mock(side_effect=GoogleBlocked("openserp_unavailable"))
        with self.assertRaisesRegex(GoogleBlocked, "openserp_unavailable"):
            d._discover_google_page("AI", 1)
        pool.defer.assert_not_called()
        recorder.assert_not_called()
        self.assertTrue(d._provider_cooldowns.cooling("openserp"))

    def test_multi_provider_openserp_canary_uses_short_cooldown(self):
        pool = Mock()
        pool.available_count.return_value = 1
        pool.choose.return_value = ('http://proxy.example:80', 'proxy-key')
        pool.google_identity_for_scope.return_value = ('group', ['alias'])
        d = SearchDiscovery(
            providers=('openserp', 'wml'), proxy_pool=pool, proxy_profile='private',
            proxy_provider_attempts=2, source_cooldown_seconds=1800,
            source_slot_acquirer=Mock(return_value={'allowed': True}),
            proxy_group_reserver=Mock(return_value=(True, 0)),
        )
        d.transport.fetch = Mock(side_effect=GoogleBlocked('google_captcha', captcha=True))
        try:
            d._attempt('openserp', 'AI', 1)
        except GoogleBlocked:
            pass
        self.assertTrue(d._provider_cooldowns.cooling('openserp'))
        self.assertLessEqual(d._provider_cooldowns._deadlines['openserp'] - time.monotonic(), 301)

    def test_shared_openserp_cooldown_blocks_other_thread_local_clients(self):
        pool = Mock()
        pool.available_count.return_value = 1
        pool.choose.return_value = ('http://proxy.example:80', 'proxy-key')
        pool.google_identity_for_scope.return_value = ('group', ['alias'])
        registry = ProviderCooldownRegistry()
        first = SearchDiscovery(
            providers=('openserp', 'wml'), proxy_pool=pool, proxy_profile='private',
            proxy_group_reserver=Mock(return_value=(True, 0)),
            source_slot_acquirer=Mock(return_value={'allowed': True}),
            provider_cooldowns=registry,
        )
        second = SearchDiscovery(
            providers=('openserp', 'wml'), proxy_pool=pool, proxy_profile='private',
            proxy_group_reserver=Mock(return_value=(True, 0)),
            source_slot_acquirer=Mock(return_value={'allowed': True}),
            provider_cooldowns=registry,
        )
        first.transport.fetch = Mock(side_effect=GoogleBlocked('google_captcha', captcha=True))
        second.transport.fetch = Mock()
        with self.assertRaisesRegex(GoogleBlocked, 'google_captcha'):
            first._attempt('openserp', 'AI', 1)
        with self.assertRaisesRegex(GoogleBlocked, 'google_provider_cooling'):
            second._attempt('openserp', 'AI', 1)
        second.transport.fetch.assert_not_called()

    def test_openserp_google_block_does_not_penalize_shared_proxy_health(self):
        pool, recorder = Mock(), Mock()
        pool.available_count.return_value = 1
        pool.choose.return_value = ('http://proxy.example:80', 'proxy-key')
        pool.google_identity_for_scope.return_value = ('group', ['alias'])
        d = SearchDiscovery(
            providers=('openserp', 'wml'), proxy_pool=pool, proxy_profile='private',
            proxy_group_reserver=Mock(return_value=(True, 0)),
            source_slot_acquirer=Mock(return_value={'allowed': True}),
            proxy_result_recorder=recorder,
        )
        d.transport.fetch = Mock(side_effect=GoogleBlocked('google_captcha', captcha=True))
        with self.assertRaisesRegex(GoogleBlocked, 'google_captcha'):
            d._attempt('openserp', 'AI', 1)
        pool.defer.assert_not_called()
        recorder.assert_not_called()
        self.assertTrue(d._provider_cooldowns.cooling('openserp'))

    def test_openserp_proxy_failure_rotates_to_next_exit(self):
        pool = Mock()
        pool.available_count.return_value = 2
        pool.choose.side_effect = [
            ("http://proxy-1.example:80", "proxy-1"),
            ("http://proxy-2.example:80", "proxy-2"),
        ]
        pool.google_identity_for_scope.side_effect = [("group-1", ["alias-1"]), ("group-2", ["alias-2"])]
        expected = [SearchResult("https://example.com/ai", "AI", ("google_web",))]
        d = SearchDiscovery(
            providers=("openserp",), proxy_pool=pool, proxy_profile="private",
            proxy_provider_attempts=2,
            proxy_group_reserver=Mock(return_value=(True, 0)),
            source_slot_acquirer=Mock(return_value={"allowed": True}),
        )
        d.transport.fetch = Mock(side_effect=[
            GoogleBlocked("openserp_proxy_connect"), expected,
        ])
        self.assertEqual(d._discover_google_page("AI", 1), expected)
        self.assertEqual(d.transport.fetch.call_count, 2)
        pool.defer.assert_called_once_with("proxy-1", "www.google.com", 300)

    def test_openserp_failures_fall_back_to_wml(self):
        pool = Mock()
        pool.available_count.return_value = 1
        pool.choose.return_value = ("http://proxy.example:80", "proxy-key")
        pool.google_identity_for_scope.return_value = ("group", ["alias"])
        pool.google_identity.return_value = ("group", ["alias"])
        expected = [SearchResult("https://example.com/ai", "AI", ("google_web",))]
        d = SearchDiscovery(
            providers=("openserp", "wml"), proxy_pool=pool,
            proxy_profile="private", proxy_provider_attempts=3,
            proxy_group_reserver=Mock(return_value=(True, 0)),
            source_slot_acquirer=Mock(return_value={"allowed": True}),
        )
        # The first Google block opens a short local canary cooldown, so the
        # current page falls through immediately instead of spending all three
        # rotating-exit attempts on a provider that is currently blocked.
        d.transport.fetch = Mock(side_effect=[
            GoogleBlocked("google_http_429"),
            expected,
        ])
        self.assertEqual(d._discover_google_page("AI", 1), expected)
        self.assertEqual(
            [call.args[0] for call in d.transport.fetch.call_args_list],
            ["openserp", "wml"],
        )
        self.assertEqual(
            [row["provider"] for row in d.attempts],
            ["openserp", "wml"],
        )

    def test_http_200_parse_failure_does_not_quarantine_exit_or_cache_empty_result(self):
        for code, status, cooldown in [('google_unrecognized_page', 200, 30),
                                       ('google_unrecognized_page', None, 300),
                                       ('google_timeout', None, 300),
                                       ('google_captcha', 200, 300)]:
            with self.subTest(code=code, status=status):
                pool, recorder, cache = Mock(), Mock(), Mock()
                pool.available_count.return_value = 1
                pool.choose.return_value = ('http://proxy.example:80', 'proxy-key')
                d = SearchDiscovery(providers=('wml',), proxy_pool=pool, proxy_profile='private',
                                    proxy_result_recorder=recorder, cache_put=cache,
                                    source_slot_acquirer=Mock(return_value={'allowed': True}))
                d.transport.local.last_evidence = {'http_status': status}
                d.transport.fetch = Mock(side_effect=GoogleBlocked(code, captcha=code == 'google_captcha'))
                try:
                    with self.assertRaisesRegex(GoogleBlocked, code):
                        d._discover_google_page('AI', 1)
                    self.assertEqual(recorder.call_args.kwargs['cooldown_seconds'], cooldown)
                    self.assertFalse(recorder.call_args.kwargs['success'])
                    pool.defer.assert_called_with('proxy-key', 'www.google.com', cooldown)
                    cache.assert_not_called()
                    self.assertFalse(d.attempts[-1]['success'])
                finally:
                    d.close()

    def test_parses_google_html_results(self):
        content = (
            b'<a href="/url?q=https%3A%2F%2Fexample.com%2Fai&amp;sa=U">'
            b'<h3>AI report</h3></a><a href="https://www.google.com/preferences">'
            b'<h3>Preferences</h3></a>'
        )

        results = SearchDiscovery._parse_google_html(content)

        self.assertEqual([row.url for row in results], ["https://example.com/ai"])
        self.assertEqual(results[0].engines, ("google_web",))


    def test_http_200_captcha_opens_block_path(self):
        response = Mock(status_code=200, content=b"Our systems have detected unusual traffic")
        response.url = "https://www.google.com/search?q=AI"
        blocked = SearchDiscovery._google_block(response)
        self.assertIsInstance(blocked, GoogleBlocked)
        self.assertTrue(blocked.captcha)

    def test_cache_hit_avoids_network(self):
        session = Mock()
        cached = [{"url": "https://example.com/a", "title": "A", "engines": ["google_web"]}]
        discovery = SearchDiscovery(
            session=session,
            cache_get=Mock(return_value={"payload": cached}),
        )
        results = discovery._discover_google_page("AI", 1)
        self.assertEqual([row.url for row in results], ["https://example.com/a"])
        session.get.assert_not_called()



    def test_discover_closes_thread_local_browser_resources(self):
        discovery = SearchDiscovery(google_web_enabled=False)
        discovery._close_browser = Mock()

        self.assertEqual(discovery.discover("AI", 1), ([], []))

        discovery._close_browser.assert_called_once_with()

    def test_low_novelty_does_not_stop_fixed_paging(self):
        discovery = SearchDiscovery(
            google_web_max_pages=11, novelty_counter=Mock(return_value=0),
        )
        discovery._discover_google_page = Mock(
            side_effect=lambda query, page: [
                SearchResult(f"https://example.com/{page}", f"Page {page}", ("google_web",))
            ]
        )

        results, errors = discovery.discover("AI", 11)

        self.assertEqual(errors, [])
        self.assertEqual(len(results), 11)
        discovery._discover_google_page.assert_called_with("AI", 11)

    def test_persistent_frontier_collects_only_leased_three_page_batch(self):
        recorder = Mock(return_value=True)
        discovery = SearchDiscovery(
            google_web_max_pages=11, google_web_pages_per_batch=3,
            novelty_counter=Mock(return_value=1),
            page_batch_acquirer=Mock(return_value={
                "start_page": 4, "end_page": 6, "lease_token": "lease"
            }),
            page_result_recorder=recorder,
        )
        discovery._discover_google_page = Mock(
            side_effect=lambda query, page: [
                SearchResult(f"https://example.com/{page}", f"Page {page}", ("google_web",))
            ]
        )

        results, errors = discovery.discover("AI", 11)

        self.assertEqual(errors, [])
        self.assertEqual([row.url for row in results], [
            "https://example.com/4", "https://example.com/5", "https://example.com/6",
        ])
        self.assertEqual(discovery._discover_google_page.call_count, 3)
        self.assertEqual(recorder.call_count, 3)
        self.assertEqual(recorder.call_args.args[1], 6)
        self.assertTrue(recorder.call_args.kwargs["success"])

    def test_frontier_failure_keeps_later_pages_unrequested(self):
        recorder = Mock(return_value=True)
        discovery = SearchDiscovery(
            google_web_max_pages=11,
            page_batch_acquirer=Mock(return_value={
                "start_page": 7, "end_page": 9, "lease_token": "lease"
            }),
            page_result_recorder=recorder,
        )
        discovery._discover_google_page = Mock(side_effect=GoogleBlocked(
            "google_captcha", 200, captcha=True
        ))

        results, errors = discovery.discover("AI", 11)

        self.assertEqual(results, [])
        self.assertIn("page 7: google web google_captcha", errors)
        discovery._discover_google_page.assert_called_once_with("AI", 7)
        self.assertFalse(recorder.call_args.kwargs["success"])
        self.assertTrue(recorder.call_args.kwargs["captcha"])

    def test_frontier_defers_to_local_proxy_readiness_without_requesting_upstream(self):
        proxy_pool = Mock()
        proxy_pool.available_count.return_value = 0
        proxy_pool.choose.return_value = None
        proxy_pool.next_available_seconds.return_value = 12.5
        batch = {"start_page": 7, "end_page": 7, "lease_token": "lease"}
        recorder = Mock(return_value=True)
        discovery = SearchDiscovery(
            providers=("openserp",), proxy_pool=proxy_pool, proxy_profile="private",
            source_slot_acquirer=Mock(return_value={"allowed": True}),
            page_batch_acquirer=Mock(return_value=batch), page_result_recorder=recorder,
        )
        with patch.object(discovery.transport, "fetch") as fetch:
            results, errors = discovery.discover("AI", 11)
        self.assertEqual(results, [])
        self.assertEqual(errors, ["page 7: google web google_proxy_unavailable"])
        fetch.assert_not_called()
        recorder.assert_called_once_with(
            batch, 7, success=False, error="google_proxy_unavailable", captcha=False,
            retry_after_seconds=12.5,
        )

    def test_local_readiness_does_not_pause_when_an_exit_is_available(self):
        proxy_pool = Mock()
        proxy_pool.available_count.return_value = 1
        proxy_pool.next_available_seconds.return_value = 12.5
        discovery = SearchDiscovery(
            providers=("openserp",), proxy_pool=proxy_pool, proxy_profile="private",
            source_slot_acquirer=Mock(return_value={"allowed": True}),
        )
        discovery._select_proxy = Mock(return_value=("http://relay:20000", "exit"))
        discovery.transport.fetch = Mock(return_value=[])
        discovery._attempt("openserp", "AI", 1)
        discovery.transport.fetch.assert_called_once()
        proxy_pool.next_available_seconds.assert_not_called()

    def test_pause_between_pages_releases_owned_batch_without_fake_page_failure(self):
        batch=dict(start_page=1,end_page=2,lease_token='owned')
        release,record=Mock(return_value=True),Mock(return_value=True)
        d=SearchDiscovery(google_web_max_pages=2,google_web_pages_per_batch=2,
                          page_batch_acquirer=Mock(return_value=batch),
                          page_result_recorder=record,page_batch_releaser=release)
        d.should_continue=Mock(side_effect=[True,True,False])
        d._discover_google_page=Mock(return_value=[SearchResult('https://example.com/a','A',('google_web',))])
        found,errors=d.discover('AI',2)
        self.assertEqual(len(found),1);self.assertEqual(errors,[])
        d._discover_google_page.assert_called_once_with('AI',1)
        record.assert_called_once();self.assertTrue(record.call_args.kwargs['success'])
        release.assert_called_once_with(batch)


    def test_fallback_records_each_attempt_and_caches_only_success(self):
        recorder, cache = Mock(), Mock()
        d = SearchDiscovery(providers=("curl", "browser"), cache_put=cache,
            source_slot_acquirer=Mock(return_value={"allowed": True}), source_result_recorder=recorder)
        expected = [SearchResult("https://example.com/ai", "AI", ("google_web",))]
        d.transport.fetch = Mock(side_effect=[GoogleBlocked("google_javascript_required"), expected])
        self.assertEqual(d._discover_google_page("AI", 1), expected)
        self.assertEqual(recorder.call_count, 4)
        self.assertFalse(recorder.call_args_list[0].kwargs["success"])
        self.assertEqual(recorder.call_args_list[0].kwargs["error_code"], "google_javascript_required")
        self.assertTrue(recorder.call_args_list[2].kwargs["success"])
        self.assertEqual(cache.call_count, 1)

    def test_timeout_is_counted_and_never_cached(self):
        recorder, cache = Mock(), Mock()
        d = SearchDiscovery(providers=("browser",), cache_put=cache,
            source_slot_acquirer=Mock(return_value={"allowed": True}), source_result_recorder=recorder)
        d.transport.fetch = Mock(side_effect=TimeoutError("credential-bearing message"))
        with self.assertRaisesRegex(GoogleBlocked, "^google_timeout$"):
            d._discover_google_page("AI", 1)
        cache.assert_not_called()
        self.assertEqual(recorder.call_count, 2)
        self.assertNotIn("credential", str(d.attempts))

    def test_provider_stops_after_three_failures(self):
        d = SearchDiscovery(providers=("curl",), source_slot_acquirer=Mock(return_value={"allowed": True}))
        d.transport.fetch = Mock(side_effect=TimeoutError())
        for _ in range(4):
            with self.assertRaises(GoogleBlocked):
                d._discover_google_page("AI", 1)
        self.assertEqual(d.transport.fetch.call_count, 3)

    def test_rotating_proxy_provider_retries_with_another_exit(self):
        pool = Mock()
        pool.available_count.return_value = 3
        pool.choose.side_effect = [
            ("http://proxy-1.example:80", "proxy-1"),
            ("http://proxy-2.example:80", "proxy-2"),
            ("http://proxy-3.example:80", "proxy-3"),
        ]
        expected = [SearchResult("https://example.com/ai", "AI", ("google_web",))]
        d = SearchDiscovery(
            providers=("wml",), proxy_pool=pool, proxy_profile="private",
            proxy_provider_attempts=3,
            proxy_reserver=Mock(return_value=(True, 0)),
            source_slot_acquirer=Mock(return_value={"allowed": True}),
        )
        d.transport.fetch = Mock(side_effect=[
            GoogleBlocked("google_captcha", captcha=True),
            GoogleBlocked("google_captcha", captcha=True),
            expected,
        ])

        self.assertEqual(d._discover_google_page("AI", 1), expected)
        self.assertEqual(d.transport.fetch.call_count, 3)
        self.assertFalse(d._provider_cooldowns.cooling("wml"))

    def test_wml_google_block_rotates_exit_without_cooling_provider(self):
        pool = Mock()
        pool.available_count.return_value = 2
        pool.choose.side_effect = [
            ('http://proxy-1.example:80', 'proxy-1'),
            ('http://proxy-2.example:80', 'proxy-2'),
        ]
        pool.google_identity.return_value = ('group', ['alias-1'])
        expected = [SearchResult('https://example.com/ai', 'AI', ('google_web',))]
        d = SearchDiscovery(
            providers=('wml',), proxy_pool=pool, proxy_profile='private',
            proxy_provider_attempts=2,
            proxy_group_reserver=Mock(return_value=(True, 0)),
            source_slot_acquirer=Mock(return_value={'allowed': True}),
        )
        d.transport.fetch = Mock(side_effect=[
            GoogleBlocked('google_http_403'),
            expected,
        ])

        self.assertEqual(d._discover_google_page('AI', 1), expected)
        self.assertEqual(d.transport.fetch.call_count, 2)
        self.assertFalse(d._provider_cooldowns.cooling('wml'))
        pool.defer.assert_called_once_with('proxy-1', 'www.google.com', 300)

    def test_exhausts_proxy_pool_before_direct_fallback(self):
        pool = Mock()
        pool.available_count.return_value = 3
        pool.choose.side_effect = [
            ("http://proxy-1.example:80", "proxy-1"),
            ("http://proxy-2.example:80", "proxy-2"),
            ("http://proxy-3.example:80", "proxy-3"),
            None,
            None,
        ]
        expected = [SearchResult("https://example.com/ai", "AI", ("google_web",))]
        d = SearchDiscovery(
            providers=("wml", "wml_direct"), proxy_pool=pool,
            proxy_profile="private", proxy_provider_attempts=0,
            proxy_reserver=Mock(return_value=(True, 0)),
            source_slot_acquirer=Mock(return_value={"allowed": True}),
        )
        d.transport.fetch = Mock(side_effect=[
            GoogleBlocked("google_captcha", captcha=True),
            GoogleBlocked("google_captcha", captcha=True),
            GoogleBlocked("google_captcha", captcha=True),
            expected,
        ])

        self.assertEqual(d._discover_google_page("AI", 1), expected)
        self.assertEqual(d.transport.fetch.call_count, 4)
        self.assertEqual(
            [call.args[0] for call in d.transport.fetch.call_args_list],
            ["wml", "wml", "wml", "wml_direct"],
        )

    def test_circuit_open_does_not_attempt_transport(self):
        d = SearchDiscovery(source_slot_acquirer=Mock(return_value={"allowed": False}))
        d.transport.fetch = Mock()
        with self.assertRaises(GoogleBlocked):
            d._discover_google_page("AI", 1)
        d.transport.fetch.assert_not_called()

    def test_singleflight_lease_released_after_failure(self):
        release = Mock()
        d = SearchDiscovery(providers=("curl",), singleflight_acquirer=Mock(return_value="token"),
            singleflight_releaser=release, source_slot_acquirer=Mock(return_value={"allowed": True}))
        d.transport.fetch = Mock(side_effect=TimeoutError())
        with self.assertRaises(GoogleBlocked):
            d._discover_google_page("AI", 1)
        self.assertEqual(release.call_args.args[1], "token")

    def test_inflight_query_is_not_dispatched(self):
        d = SearchDiscovery(singleflight_acquirer=Mock(return_value=None))
        d.transport.fetch = Mock()
        with self.assertRaisesRegex(GoogleBlocked, "google_query_inflight"):
            d._discover_google_page("AI", 1)
        d.transport.fetch.assert_not_called()

    def test_deep_pages_have_daily_cache(self):
        cache = Mock()
        d = SearchDiscovery(providers=("searxng",), cache_put=cache,
            source_slot_acquirer=Mock(return_value={"allowed": True}))
        d.transport.fetch = Mock(return_value=[SearchResult("https://example.com/ai", "AI", ("google_web",))])
        d._discover_google_page("AI", 3)
        self.assertEqual(cache.call_args.args[6], 21600)
        d._discover_google_page("AI", 11)
        self.assertEqual(cache.call_args.args[6], 86400)

    def test_proxy_identifier_is_hashed_for_browser_too(self):
        import hashlib
        pool, recorder = Mock(), Mock()
        pool.available_count.return_value = 1
        pool.choose.return_value = ("http://user:password@proxy.example:80", "proxy-key")
        d = SearchDiscovery(providers=("browser",), proxy_pool=pool, proxy_profile="private",
            proxy_result_recorder=recorder, source_slot_acquirer=Mock(return_value={"allowed": True}))
        d.transport.fetch = Mock(side_effect=TimeoutError())
        with self.assertRaises(GoogleBlocked):
            d._discover_google_page("AI", 1)
        self.assertEqual(recorder.call_args.args[0], hashlib.sha256(b"proxy-key").hexdigest())
        self.assertFalse(recorder.call_args.kwargs["success"])

    def test_browser_captcha_is_audited_even_without_child_page_evidence(self):
        recorder = Mock()
        d = SearchDiscovery(providers=("browser",), serp_attempt_recorder=recorder,
                            source_slot_acquirer=Mock(return_value={"allowed": True}))
        d.transport.fetch = Mock(side_effect=GoogleBlocked("google_captcha", captcha=True))
        with self.assertRaises(GoogleBlocked):
            d._attempt("browser", "AI", 1)
        self.assertEqual(recorder.call_args.kwargs["classification"], "captcha")
        self.assertEqual(recorder.call_args.kwargs["error_code"], "google_captcha")

    def test_openserp_google_blocks_enable_short_local_canary_cooldown(self):
        pool = Mock()
        pool.available_count.return_value = 1
        pool.choose.return_value = ('http://proxy.example:80', 'proxy-key')
        pool.google_identity_for_scope.return_value = ('group', ['alias'])
        d = SearchDiscovery(
            providers=('openserp', 'wml'), proxy_pool=pool, proxy_profile='private',
            proxy_group_reserver=Mock(return_value=(True, 0)),
            source_slot_acquirer=Mock(return_value={'allowed': True}),
        )
        d.transport.fetch = Mock(side_effect=GoogleBlocked('google_http_429'))
        with self.assertRaisesRegex(GoogleBlocked, 'google_http_429'):
            d._attempt('openserp', 'AI', 1)
        self.assertTrue(d._provider_cooldowns.cooling('openserp'))

    def test_openserp_only_quarantines_blocked_exit_and_searches_next_exit(self):
        for reason in ('google_captcha', 'google_http_429'):
            with self.subTest(reason=reason):
                pool, recorder = Mock(), Mock()
                pool.available_count.return_value = 2
                pool.choose.side_effect = [('http://proxy-1:80', 'proxy-1'), ('http://proxy-2:80', 'proxy-2')]
                pool.google_identity_for_scope.return_value = ('group', ['alias'])
                expected = [SearchResult('https://example.com/guide', 'Guide', ('google_web',))]
                d = SearchDiscovery(
                    providers=('openserp',), proxy_pool=pool, proxy_profile='private',
                    proxy_provider_attempts=2, proxy_cooldown_seconds=900,
                    proxy_group_reserver=Mock(return_value=(True, 0)),
                    source_slot_acquirer=Mock(return_value={'allowed': True}),
                    proxy_result_recorder=recorder,
                )
                d.transport.fetch = Mock(side_effect=[GoogleBlocked(reason, captcha=reason == 'google_captcha'), expected])
                self.assertEqual(d._discover_google_page('cooking guide', 1), expected)
                self.assertFalse(d._provider_cooldowns.cooling('openserp'))
                pool.defer.assert_called_once_with('proxy-1', 'www.google.com', 900)
                self.assertFalse(recorder.call_args_list[0].kwargs['success'])
                self.assertEqual(recorder.call_args_list[0].kwargs['cooldown_seconds'], 900)
                self.assertTrue(recorder.call_args_list[1].kwargs['success'])

    def test_wml_falls_back_to_public_google_when_private_is_unavailable(self):
        pool = Mock()
        pool.available_count.side_effect = [0, 1]
        pool.choose.side_effect = [None, ("http://public.example:80", "public-key")]
        pool.google_identity.return_value = ("group", ["alias"])
        discovery = SearchDiscovery(
            providers=("wml",), proxy_profile="private", proxy_pool=pool,
            proxy_group_reserver=Mock(return_value=(True, 0)),
            source_slot_acquirer=Mock(return_value={"allowed": True}),
        )
        self.assertEqual(discovery._select_proxy("wml"), ("http://public.example:80", "public-key"))
        self.assertEqual(pool.choose.call_args_list[0].args[0], "private")
        self.assertEqual(pool.choose.call_args_list[1].args[0], "public_google")

    def test_transport_error_moves_to_next_wml_exit(self):
        pool = Mock()
        pool.available_count.return_value = 2
        pool.choose.side_effect = [
            ("http://private-1.example:80", "private-1"),
            None,
            ("http://public.example:80", "public-key"),
        ]
        pool.google_identity.return_value = ("group", ["alias"])
        discovery = SearchDiscovery(
            providers=("wml",), proxy_profile="private", proxy_pool=pool,
            proxy_group_reserver=Mock(return_value=(True, 0)),
            source_slot_acquirer=Mock(return_value={"allowed": True}),
            proxy_provider_attempts=2,
        )
        expected = [SearchResult("https://example.com/ai", "AI", ("google_web",))]
        discovery.transport.fetch = Mock(side_effect=[GoogleBlocked("google_transport_error"), expected])
        self.assertEqual(discovery._discover_google_page("AI", 1), expected)
        self.assertEqual(
            [call.args[0] for call in pool.choose.call_args_list],
            ["private", "private", "public_google"],
        )

    def test_google_sticky_interval_comes_from_configuration(self):
        pool = Mock()
        pool.available_count.return_value = 2
        pool.choose.return_value = ('http://proxy.example:80', 'proxy-key')
        d = SearchDiscovery(
            providers=('wml',), proxy_pool=pool, proxy_profile='private',
            proxy_sticky_seconds=0, source_slot_acquirer=Mock(return_value={'allowed': True}),
        )
        d._select_proxy('wml')
        self.assertEqual(pool.choose.call_args.kwargs['sticky_seconds'], 0)

    def test_search_discovery_bounds_curl_sessions(self):
        transport = SearchDiscovery(
            providers=("wml",), max_curl_sessions=8
        ).transport

        self.assertEqual(transport.max_curl_sessions, 8)
        transport.close()

RSS_SAMPLE = '''<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel><title>Sample</title>
<item><title>\u7b2c\u4e00\u6761\u65b0\u95fb</title><link>https://example.com/a1</link></item>
<item><title>Second story</title><link>https://example.com/a2</link></item>
</channel></rss>'''.encode()

TRENDS_SAMPLE = '''<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:ht="https://trends.google.com/trending/rss"><channel>
<item><title>热点话题</title><link>https://trends.google.com/trending?x=1</link>
<ht:news_item_url>https://news-site.example/story-1</ht:news_item_url></item>
</channel></rss>'''.encode()


class FeedDiscoveryTests(unittest.TestCase):
    def _discovery(self, **kwargs):
        kwargs.setdefault('providers', ('wml',))
        return SearchDiscovery(timeout=5, proxy_profile='direct', **kwargs)

    def test_parse_feed_items(self):
        results = SearchDiscovery._parse_feed(RSS_SAMPLE, 'rss-test')
        self.assertEqual([r.url for r in results],
                         ['https://example.com/a1', 'https://example.com/a2'])
        self.assertEqual(results[0].title, '第一条新闻')
        self.assertEqual(results[0].engines, ('rss-test',))

    def test_parse_feed_trends_prefers_news_item_url(self):
        results = SearchDiscovery._parse_feed(TRENDS_SAMPLE, 'google_trends')
        self.assertEqual([r.url for r in results], ['https://news-site.example/story-1'])
        self.assertEqual(results[0].title, '热点话题')

    def test_google_news_internal_redirect_still_decodes_publisher(self):
        import json
        response = Mock()
        response.url = "https://news.google.com/articles/internal?hl=en-US"
        response.content = b'<div data-n-a-id="article" data-n-a-ts="123" data-n-a-sg="signature"></div>'
        decoded = Mock()
        decoded.text = json.dumps([["wrb.fr", "Fbv4je", json.dumps(["garturlres", "https://publisher.example/article", 1])]])
        discovery = SearchDiscovery()
        with patch.object(discovery, "_external_get", return_value=response), patch.object(discovery, "_external_post", return_value=decoded) as post:
            result = discovery._resolve_google_news(SearchResult("https://news.google.com/rss/articles/internal", "title", ("google_news",)))
        self.assertEqual(result.url, "https://publisher.example/article")
        post.assert_called_once()
        response.close.assert_called_once()
        decoded.close.assert_called_once()

    def test_offline_google_news_url_decodes_publisher(self):
        import base64
        token = base64.urlsafe_b64encode(b'\x00prefix-byteshttps://publisher.example/path?q=1').decode().rstrip('=')
        url = f'https://news.google.com/rss/articles/{token}'
        self.assertEqual(
            SearchDiscovery._offline_google_news_url(url),
            'https://publisher.example/path?q=1',
        )

    def test_offline_google_news_url_passthrough_non_google(self):
        url = 'https://example.com/plain'
        self.assertEqual(SearchDiscovery._offline_google_news_url(url), url)

    def test_feed_targets_split_news_and_generic(self):
        discovery = self._discovery(
            news_locales=('US:en', 'SG:zh-Hans'),
            feeds=(('my-rss', 'https://feed.example/rss?q={query}'),),
        )
        news = discovery._feed_targets(('AI',), ('news',))
        generic = discovery._feed_targets(('AI',), ('generic',))
        # English campaigns only use English locales (relevance alignment)
        self.assertEqual(len(news), 1)
        self.assertTrue(all('news.google.com/rss/search' in url for url in news))
        self.assertEqual({row[0] for row in news.values()}, {'google_news'})
        zh = self._discovery(news_locales=('US:en', 'SG:zh-Hans'), language='zh')
        zh_news = zh._feed_targets(('人工智能',), ('news',))
        self.assertEqual(len(zh_news), 1)
        self.assertIn('SG%3Azh-Hans', list(zh_news)[0])
        self.assertEqual(list(generic), ['https://feed.example/rss?q=AI'])
        self.assertEqual(list(generic.values())[0][0], 'my-rss')

    def test_discover_feeds_merges_and_dedupes(self):
        discovery = self._discovery(
            news_locales=('US:en',),
            feeds=(('my-rss', 'https://feed.example/rss?q={query}'),),
        )
        responses = {
            'https://feed.example/rss?q=AI': RSS_SAMPLE,
        }
        news_url = discovery._news_url('AI', 'US:en')
        responses[news_url] = RSS_SAMPLE

        class FakeResponse:
            def __init__(self, content):
                self.content = content
                self.headers = {}
                self.status_code = 200
            def raise_for_status(self):
                return None
            def iter_content(self, size):
                yield self.content
            def close(self):
                return None

        def fake_get(url, **kwargs):
            return FakeResponse(responses[url])

        with patch.object(SearchDiscovery, '_external_get', side_effect=fake_get):
            results, errors = discovery.discover_feeds(('AI',))
        self.assertEqual(errors, [])
        self.assertEqual([r.url for r in results],
                         ['https://example.com/a1', 'https://example.com/a2'])
        self.assertEqual(
            sorted(results[0].engines), ['google_news', 'my-rss'],
        )

    def test_discover_trends_uses_geo_list_and_cache(self):
        discovery = self._discovery(news_locales=('US:en', 'SG:en', 'US:en'))
        calls = []

        class FakeResponse:
            headers = {}
            status_code = 200
            content = TRENDS_SAMPLE
            def raise_for_status(self):
                return None
            def iter_content(self, size):
                yield self.content
            def close(self):
                return None

        def fake_get(self, url, **kwargs):
            calls.append(url)
            return FakeResponse()

        with patch.object(SearchDiscovery, '_external_get', fake_get):
            results, errors = discovery.discover_trends()
        self.assertEqual(errors, [])
        self.assertEqual(len(calls), 2)  # US and SG, deduped
        self.assertEqual([r.url for r in results], ['https://news-site.example/story-1'])
        self.assertEqual(results[0].engines, ('google_trends',))
