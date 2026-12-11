from datetime import datetime, timezone
import threading
import unittest
from unittest.mock import Mock, MagicMock, patch

from realtime.discovery import GoogleBlocked, SearchResult
from realtime.free_google import GoogleTransport


class FreeGoogleTests(unittest.TestCase):
    def test_verified_locale_must_pass_exit_preflight_before_any_google_request(self):
        session = Mock()
        with patch('realtime.free_google.requests.Session', return_value=session), \
             patch('realtime.google_serp_egress.verify_exit', side_effect=GoogleBlocked('google_region_mismatch')):
            transport = GoogleTransport(5, 'en', '', validate_target_dns=False)
            transport.require_locale_evidence = True
            with self.assertRaises(GoogleBlocked) as error:
                transport.openserp('battery', 1, 'http://relay:19001', 'exit-1')
        self.assertEqual(error.exception.reason, 'google_region_mismatch')
        session.get.assert_not_called()

    def test_realtime_openserp_rejects_missing_or_drifting_locale_evidence(self):
        for final_url in (None, 'https://www.google.com.hk/search?q=battery&gl=us&hl=en',
                          'https://www.google.com/search?q=battery&gl=us&hl=en'):
            with self.subTest(final_url=final_url):
                session = Mock()
                response = self._openserp_response(session, page=1, query='battery')
                original = response.json.side_effect

                def payload():
                    result = original()
                    result['query'].update(region='US', lang='EN')
                    if final_url:
                        result['meta']['search_observation'] = dict(final_url=final_url)
                    return result

                response.json.side_effect = payload
                evidence = dict(exit_country='US', egress_ref='a' * 64,
                                exit_verified_at=datetime.now(timezone.utc).isoformat(),
                                verification_method='provider_exit_probe')
                with patch('realtime.free_google.requests.Session', return_value=session), \
                     patch('realtime.google_serp_egress.verify_exit', return_value=evidence):
                    transport = GoogleTransport(5, 'en', '', validate_target_dns=False)
                    transport.require_locale_evidence = True
                    if final_url and 'google.com/search' in final_url:
                        self.assertTrue(transport.openserp('battery', 1, None, None))
                        self.assertEqual(transport.last_serp_response['locale_observation']['status'], 'verified')
                    else:
                        with self.assertRaises(GoogleBlocked) as error:
                            transport.openserp('battery', 1, None, None)
                        self.assertIn(error.exception.reason, ('serp_locale_unverified', 'google_region_mismatch'))
                self.assertEqual(session.get.call_args.kwargs['params']['google_realtime'], 'true')

    def test_openserp_duplicate_urls_keep_distinct_saved_occurrences(self):
        session=Mock()
        items=[dict(type='organic',engine='google',title='First',url='https://example.org/a',rank=1),
               dict(type='organic',engine='google',title='Second',url='https://example.org/a',rank=2)]
        self._openserp_response(session,results=items)
        with patch('realtime.free_google.requests.Session',return_value=session):
            transport=GoogleTransport(5,'zh','',validate_target_dns=False)
            results=transport.openserp('人工智能',3,None,None)
        self.assertEqual(len(results),1)
        self.assertNotIn('google_realtime', session.get.call_args.kwargs['params'])
        saved=transport.last_serp_response
        self.assertEqual([r['title'] for r in saved['organic_results']],['First','Second'])
        self.assertEqual(len(saved['upstream_response']['results']),2)
        self.assertFalse(saved['upstream_response_capture']['verbatim_http_body_retained'])

    def test_realtime_resolves_independent_wrappers_together_and_keeps_rank_order(self):
        search_session = Mock()
        wrapper = 'https://www.google.com/goto?token='
        items = [dict(type='organic', engine='google', title=str(rank), rank=rank, url=url)
                 for rank, url in enumerate((wrapper + 'a', 'https://example.org/direct',
                                             wrapper + 'b', wrapper + 'a'), 1)]
        response = self._openserp_response(search_session, results=items, page=1, query='battery')
        original_payload = response.json.side_effect

        def payload():
            result = original_payload()
            result['query'].update(region='US', lang='EN')
            result['meta']['search_observation'] = {
                'final_url': 'https://www.google.com/search?q=battery&gl=us&hl=en',
            }
            return result

        response.json.side_effect = payload
        evidence = dict(exit_country='US', egress_ref='a' * 64, exit_verified_at=datetime.now(timezone.utc).isoformat(),
                        verification_method='provider_exit_probe')
        together = threading.Barrier(2, timeout=2)
        redirect_sessions = [MagicMock(), MagicMock()]
        for session in redirect_sessions:
            session.__enter__.return_value = session
        observed = {}

        def redirect(session, url, proxy_url, *, deadline):
            observed[url] = (session, proxy_url, deadline)
            together.wait()
            return 'https://example.org/' + url[-1]

        transport = GoogleTransport(5, 'en', '', validate_target_dns=False)
        transport.require_locale_evidence = True
        proxy = 'http://relay:19001'
        with patch('realtime.free_google.requests.Session', side_effect=[search_session, *redirect_sessions]), \
             patch('realtime.google_serp_egress.verify_exit', return_value=evidence), \
             patch.object(transport, '_resolve_google_goto', side_effect=redirect) as resolve:
            results = transport.openserp('battery', 1, proxy, 'exit-1')

        self.assertEqual([item.url for item in results], [
            'https://example.org/a', 'https://example.org/direct', 'https://example.org/b'])
        self.assertEqual([item['position'] for item in transport.last_serp_response['organic_results']], [1, 2, 3, 4])
        self.assertEqual(resolve.call_count, 2)
        self.assertEqual({entry[0] for entry in observed.values()}, set(redirect_sessions))
        self.assertEqual({entry[1] for entry in observed.values()}, {proxy})
        self.assertEqual(len({entry[2] for entry in observed.values()}), 1)

    def test_realtime_wrappers_discard_destinations_after_the_shared_deadline(self):
        transport = GoogleTransport(5, 'en', '')
        wrapper = 'https://www.google.com/goto?token=a'
        destination = 'https://example.org/late'
        for finished, expected in ((9, ({wrapper: destination}, 1)), (11, ({wrapper: ''}, 0))):
            with self.subTest(finished=finished), \
                 patch('realtime.free_google.requests.Session') as session, \
                 patch('realtime.free_google.time.monotonic', side_effect=[8, 8, finished]), \
                 patch.object(transport, '_resolve_google_goto', return_value=destination):
                resolved = transport._resolve_openserp_wrappers(
                    [wrapper], 'http://relay:19001', deadline=10, search_deadline=8)
                self.assertEqual(resolved, expected)
                session.assert_called_once()
        with patch('realtime.free_google.requests.Session') as session, \
             patch('realtime.free_google.time.monotonic', return_value=10):
            self.assertEqual(transport._resolve_openserp_wrappers(
                [wrapper], None, deadline=10, search_deadline=8), ({}, 0))
        session.assert_not_called()

    def test_bounded_web_search_resolves_distinct_wrappers_together(self):
        search_session = Mock()
        first = 'https://www.google.com/goto?token=a'
        second = 'https://www.google.com/goto?token=b'
        rows = [dict(type='organic', engine='google', title=str(rank), rank=rank, url=url)
                for rank, url in enumerate((first, 'https://example.org/direct', second, first), 1)]
        self._openserp_response(search_session, results=rows, page=1, query='battery')
        together = threading.Barrier(2, timeout=2)

        def resolve(url, **options):
            self.assertFalse(options['allow_redirects'])
            self.assertEqual(options['proxies']['https'], 'http://relay:19001')
            together.wait()
            return Mock(status_code=302, headers={'Location': 'https://example.org/' + url[-1]})

        redirects = [MagicMock(), MagicMock()]
        for session in redirects:
            session.__enter__.return_value = session
            session.get.side_effect = resolve

        transport = GoogleTransport(5, 'en', '', validate_target_dns=False)
        with patch('realtime.free_google.requests.Session', side_effect=[search_session, *redirects]), \
             patch('realtime.free_google.time.time', return_value=1000):
            results = transport.openserp('battery', 1, 'http://relay:19001', 'exit-1',
                                        collection_stop_at=1040)

        self.assertEqual([row.url for row in results], [
            'https://example.org/a', 'https://example.org/direct', 'https://example.org/b'])
        self.assertEqual([row.serp_fields['position'] for row in results], [1, 2, 3])
        self.assertNotIn('google_realtime', search_session.get.call_args.kwargs['params'])
        search_session.get.assert_called_once()
        for session in redirects:
            session.get.assert_called_once()
            session.__exit__.assert_called_once()
        counts = transport.last_serp_response['upstream_metadata']['organic_link_counts']
        self.assertEqual(counts['wrapped'], 3)
        self.assertEqual(counts['resolved'], 3)
        self.assertEqual(counts['resolved_after_search_deadline'], 0)

    def test_upstream_json_projection_preserves_unknown_fields_but_filters_credentials(self):
        from realtime.serp_fields import response_envelope
        payload=dict(query={'text':'test'},meta={'version':'test'},results=[],
            future_public_field={'value':3,'api_key':'do-not-save'},headers={'Authorization':'do-not-save'})
        envelope=response_envelope(payload,dict(text='test',lang='EN',region='US',start=0,limit=10),[])
        self.assertEqual(envelope['upstream_response']['future_public_field'],{'value':3})
        self.assertNotIn('do-not-save',str(envelope))

    def test_wrapped_chromium_proxy_failure_is_exit_specific(self):
        for marker in ("ERR_PROXY_CONNECTION_FAILED", "ERR_SOCKS_CONNECTION_FAILED", "ERR_TUNNEL_CONNECTION_FAILED"):
            with self.subTest(marker=marker):
                failure = GoogleTransport._openserp_error(502, {"error": "engine_internal", "message": "navigation failed: net::" + marker})
                self.assertEqual(failure.reason, "openserp_proxy_connect")
        failure = GoogleTransport._openserp_error(502, {"error": "engine_internal", "message": "browser unexpectedly closed"})
        self.assertEqual(failure.reason, "openserp_engine_error")

    @staticmethod
    def _openserp_response(session, *, results=None, page=3, query="人工智能"):
        response = session.get.return_value
        response.status_code = 200
        response.content = b'{"openserp":"response"}'
        response.headers = {
            "X-Cache": "BYPASS", "X-Network-Bytes": "321",
        }

        def payload():
            request_id = session.get.call_args.kwargs["headers"]["X-Request-ID"]
            response.headers["X-Request-ID"] = request_id
            payload = {
                "query": {"text": query, "engines_requested": ["google"]},
                "meta": {"request_id": request_id, "version": "2.2", "engines_failed": []},
                "results": results if results is not None else [{
                    "type": "organic", "engine": "google", "title": "AI 研究",
                    "url": "https://example.com/ai",
                }],
                "pagination": {"page": page, "has_more": True, "next_start": 30},
            }
            session.last_openserp_payload = payload
            session.last_openserp_request_id = request_id
            return payload

        response.json.side_effect = payload
        return response

    def test_openserp_maps_query_proxy_and_audit_metadata(self):
        session = MagicMock()
        session.__enter__.return_value = session
        response = self._openserp_response(session)
        with patch("realtime.free_google.requests.Session", return_value=session), \
             patch("realtime.free_google.public_result", side_effect=lambda url: url.startswith("https://example.com/")):
            transport = GoogleTransport(
                5, "zh", "", openserp_url="http://openserp:7000",
                openserp_request_timeout_seconds=25,
            )
            results = transport.openserp(
                "人工智能", 3, "http://user:secret@proxy.example:80", "proxy-key",
            )
        request = session.get.call_args
        self.assertEqual(request.kwargs["params"]["start"], 20)
        self.assertEqual(request.kwargs["params"]["lang"], "ZH")
        self.assertEqual(request.kwargs["params"]["region"], "US")
        self.assertEqual(request.kwargs["params"]["extract"], 0)
        self.assertEqual(request.kwargs["headers"]["X-Proxy-URL"], "http://user:secret@proxy.example:80")
        self.assertEqual(len(request.kwargs["headers"]["X-Proxy-Session-ID"]), 64)
        self.assertEqual([row.url for row in results], ["https://example.com/ai"])
        self.assertEqual(transport.last_evidence["upstream_version"], "2.2")
        self.assertEqual(transport.last_evidence["upstream_attempts"], 1)
        self.assertEqual(transport.last_evidence["upstream_cache_status"], "BYPASS")
        self.assertEqual(transport.last_evidence["network_bytes"], 321)
        self.assertNotIn("secret", str(transport.last_evidence))
        response.close.assert_called_once()

    def test_openserp_rejects_fallback_cached_or_wrong_engine_envelopes(self):
        for mutation in ("fallback", "cache", "engine"):
            with self.subTest(mutation=mutation):
                session = MagicMock()
                results = [{
                    "type": "organic", "engine": "bing" if mutation == "engine" else "google",
                    "title": "AI", "url": "https://example.com/ai",
                }]
                response = self._openserp_response(session, results=results)
                if mutation == "fallback":
                    response.headers["X-Fallback-Engine"] = "bing"
                elif mutation == "cache":
                    response.headers["X-Cache"] = "HIT"
                with patch("realtime.free_google.requests.Session", return_value=session):
                    with self.assertRaisesRegex(GoogleBlocked, "openserp_invalid_response"):
                        GoogleTransport(5, "zh", "").openserp("人工智能", 3, None, None)

    def test_openserp_resolves_wrapped_google_results_once(self):
        session = MagicMock()
        session.__enter__.return_value = session
        results = [
            {"type": "organic", "engine": "google", "title": "Target", "url": "https://www.google.com/goto?token=1"},
            {"type": "organic", "engine": "google", "title": "Blocked", "url": "https://www.google.com/goto?token=2"},
        ]
        response = self._openserp_response(session, results=results, page=1, query="Target")
        redirects = [
            response,
            Mock(status_code=302, headers={"Location": "https://example.com/target"}),
            Mock(status_code=429, headers={}),
        ]
        session.get.side_effect = redirects
        with patch("realtime.free_google.requests.Session", return_value=session), \
             patch("realtime.free_google.public_result", side_effect=lambda url: url.startswith("https://example.com/")):
            transport = GoogleTransport(5, "en", "")
            transport.capture_keyword_observations = True
            parsed = transport.openserp("Target", 1, "http://proxy.example:80", None)
        self.assertEqual([row.url for row in parsed], ["https://example.com/target"])
        self.assertEqual(session.get.call_count, 3)
        first = session.get.call_args_list[1]
        self.assertFalse(first.kwargs["allow_redirects"])
        self.assertTrue(first.kwargs["stream"])
        self.assertEqual(first.kwargs["proxies"]["https"], "http://proxy.example:80")
        self.assertEqual(transport.last_evidence["wrapped_google_results"], 2)
        self.assertEqual(transport.last_serp_response["upstream_metadata"]["organic_link_counts"],
                         {"observed": 2, "wrapped": 2, "resolved": 1, "saved": 1})
        self.assertEqual(transport.last_evidence["resolved_google_results"], 1)
        observations = transport.last_serp_response["search_observations"]
        self.assertEqual([(row["title"], row["observed_url"], row["target_url"], row["resolution_status"])
                          for row in observations], [
            ("Target", "https://www.google.com/goto?token=1", "https://example.com/target", "resolved"),
            ("Blocked", "https://www.google.com/goto?token=2", None, "unresolved"),
        ])

    def test_keyword_snapshot_can_defer_wrapped_targets_without_losing_observations(self):
        session = MagicMock()
        session.__enter__.return_value = session
        wrapper = "https://www.google.com/goto?token=1"
        target = "https://example.com/direct"
        self._openserp_response(session, results=[
            {"type": "organic", "engine": "google", "title": "Direct", "url": target},
            {"type": "organic", "engine": "google", "title": "Wrapped", "url": wrapper},
        ], page=1, query="Target")
        with patch("realtime.free_google.requests.Session", return_value=session), \
             patch("realtime.free_google.public_result", side_effect=lambda url: url == target):
            transport = GoogleTransport(5, "en", "")
            transport.capture_keyword_observations = True
            transport.defer_keyword_wrappers = True
            parsed = transport.openserp("Target", 1, "http://proxy.example:80", None)
        session.get.assert_called_once()
        self.assertEqual([row.url for row in parsed], [target])
        self.assertEqual(transport.last_serp_response["upstream_metadata"]["organic_link_counts"],
                         {"observed": 2, "wrapped": 1, "resolved": 0, "saved": 1})
        direct, wrapped = transport.last_serp_response["search_observations"]
        self.assertEqual(direct["target_url"], target)
        self.assertEqual(wrapped["observed_url"], wrapper)
        self.assertIsNone(wrapped["target_url"])
        self.assertEqual(wrapped["resolution_status"], "unresolved")

    def test_google_goto_waits_for_google_prescribed_same_origin_refresh_once(self):
        transport = GoogleTransport(5, 'en', '', validate_target_dns=False)
        session = Mock()
        headers = {'Content-Type': 'text/html; charset=utf-8'}
        for delay, location, allowed in (
            (3, '/goto?retry=abc&amp;next=1', True),
            (4, 'https://example.com/article', False),
            (3, '/sorry/index?retry=abc', False),
            (40, '/goto?retry=abc', False),
        ):
            session.reset_mock()
            with self.subTest(location=location):
                html = f'<head><meta http-equiv="Refresh" content="{delay}; URL={location}"></head>'.encode()
                session.get.side_effect = [
                    Mock(status_code=200, headers=headers, iter_content=Mock(return_value=iter([html]))),
                    Mock(status_code=302, headers={'Location': 'https://example.com/article'}),
                ]
                with patch('realtime.free_google.time.sleep') as sleep:
                    result = transport._resolve_google_goto(
                        session, 'https://www.google.com/goto?example=1', 'http://proxy.example:80')
                if allowed:
                    self.assertEqual(result, 'https://example.com/article')
                    sleep.assert_called_once_with(3)
                    self.assertEqual(session.get.call_args.args, ('https://www.google.com/goto?retry=abc&next=1',))
                    self.assertEqual(session.get.call_args.kwargs['proxies']['https'], 'http://proxy.example:80')
                else:
                    self.assertEqual(result, '')
                    sleep.assert_not_called()
                    session.get.assert_called_once()

    def test_live_openserp_resolves_links_after_search_timeout_within_collection_budget(self):
        for collection_seconds, expected in ((90, 3), (21, 1)):
            with self.subTest(collection_seconds=collection_seconds):
                session = MagicMock()
                results = [
                    {"type": "organic", "engine": "google", "title": str(index),
                     "url": f"https://www.google.com/goto?token={index}"}
                    for index in range(3)
                ]
                response = self._openserp_response(session, results=results, page=1, query="Target")
                elapsed = 0

                def get(url, **kwargs):
                    nonlocal elapsed
                    if url.endswith('/search'):
                        elapsed += 18
                        return response
                    self.assertLess(elapsed, collection_seconds)
                    elapsed += min(3, kwargs['timeout'])
                    return Mock(status_code=302,
                                headers={'Location': f'https://example.com/{url[-1]}'})

                session.get.side_effect = get
                with patch('realtime.free_google.requests.Session', return_value=session), \
                     patch('realtime.free_google.time.monotonic', side_effect=lambda: elapsed), \
                     patch('realtime.free_google.time.time', side_effect=lambda: 1000 + elapsed):
                    transport = GoogleTransport(5, 'en', '', validate_target_dns=False,
                                                openserp_request_timeout_seconds=20)
                    parsed = transport.openserp('Target', 1, None, None,
                                                collection_stop_at=1000 + collection_seconds)
                self.assertEqual(len(parsed), expected)
                counts = transport.last_serp_response['upstream_metadata']['organic_link_counts']
                self.assertEqual(counts['resolved_after_search_deadline'], expected)
                self.assertEqual(session.get.call_count, 1 + expected)

    def test_openserp_maps_captcha_without_exposing_error_body(self):
        session = MagicMock()
        response = session.get.return_value
        response.status_code = 429
        response.content = b'{"error":"captcha_detected","message":"do not store"}'
        response.headers = {"X-Request-ID": "request-1", "X-Network-Bytes": "50"}
        response.json.return_value = {"error": "captcha_detected", "message": "do not store"}
        with patch("realtime.free_google.requests.Session", return_value=session):
            transport = GoogleTransport(5, "en", "")
            with self.assertRaises(GoogleBlocked) as error:
                transport.openserp("AI", 1, None, None)
        self.assertEqual(error.exception.reason, "google_captcha")
        self.assertTrue(error.exception.captcha)
        self.assertEqual(transport.last_evidence["classification"], "captcha")
        self.assertNotIn("do not store", str(transport.last_evidence))

    def test_openserp_retains_web_retry_after_as_an_absolute_timestamp(self):
        for status, payload, reason in (
            (429, {}, 'google_http_429'),
            (429, {'error': 'captcha_detected'}, 'google_captcha'),
            (403, {}, 'google_http_403'),
        ):
            with self.subTest(reason=reason):
                session = MagicMock()
                response = session.get.return_value
                response.status_code = status
                response.content = b'{}'
                response.headers = {'Retry-After': '240'}
                response.json.return_value = payload
                with patch('realtime.free_google.requests.Session', return_value=session), \
                     patch('realtime.free_google.time.time', return_value=1000):
                    transport = GoogleTransport(5, 'en', '')
                    with self.assertRaisesRegex(GoogleBlocked, reason) as blocked:
                        transport.openserp('AI', 1, None, None)
                self.assertEqual(blocked.exception.retry_after, 1240)
                if reason == 'google_http_429':
                    self.assertEqual(transport.last_serp_response['web_rate_limit'], {'retry_at': 1240})

    def test_browser_watchdog_bounds_failure_and_keeps_credentials_out_of_argv(self):
        import subprocess
        process = Mock()
        process.communicate.side_effect = subprocess.TimeoutExpired("browser", 8)
        transport = GoogleTransport(3, "en", "")
        with patch("realtime.free_google.subprocess.Popen", return_value=process) as launch, patch.object(transport, "_kill_browser_process") as kill:
            with self.assertRaisesRegex(GoogleBlocked, "google_browser_deadline"):
                transport.browser("AI", 1, "http://user:secret@proxy.example:80")
        self.assertNotIn("secret", str(launch.call_args))
        self.assertEqual(process.communicate.call_args.kwargs["timeout"], 8)
        kill.assert_called_once_with(process)

    def test_browser_returns_child_page_evidence_for_success_and_captcha(self):
        import json
        for captcha in (False, True):
            with self.subTest(captcha=captcha):
                evidence = dict(classification="captcha" if captcha else "results", http_status=200,
                                request_url="https://www.google.com/search?q=AI", raw_sha256="abc",
                                raw_html_path="state/serp-evidence/abc.html", headless=False,
                                unexpected_secret="must not propagate")
                payload = dict(error="google_captcha", captcha=True) if captcha else dict(results=[
                    dict(url="https://example.com/ai", title="AI")])
                process = Mock(returncode=0)
                process.communicate.return_value = (json.dumps(dict(payload, evidence=evidence)), "")
                transport = GoogleTransport(5, "en", "", google_serp_save_html=True)
                with patch("realtime.free_google.subprocess.Popen", return_value=process):
                    if captcha:
                        with self.assertRaises(GoogleBlocked) as blocked:
                            transport.browser("AI", 1, "http://user:secret@proxy.example:80")
                        self.assertTrue(blocked.exception.captcha)
                    else:
                        self.assertEqual(transport.browser("AI", 1, None)[0].url, "https://example.com/ai")
                self.assertEqual(transport.last_evidence["classification"], evidence["classification"])
                self.assertEqual(transport.last_evidence["raw_html_path"], evidence["raw_html_path"])
                self.assertNotIn("unexpected_secret", transport.last_evidence)
                sent = json.loads(process.communicate.call_args.args[0])
                self.assertTrue(sent["save_html"])

    def test_browser_probe_emits_page_evidence_on_block(self):
        import io
        import json
        from realtime import browser_probe
        transport = Mock()
        transport._browser_page.side_effect = GoogleBlocked("google_captcha", captcha=True)
        transport.last_evidence = dict(classification="captcha", http_status=200, raw_sha256="abc")
        incoming = io.StringIO(json.dumps(dict(query="AI", page=1, language="en", timeout=5,
                                               save_html=True, evidence_dir="state/test-evidence")))
        outgoing = io.StringIO()
        with patch.object(browser_probe, "GoogleTransport", return_value=transport) as factory, \
             patch.object(browser_probe.sys, "stdin", incoming), patch.object(browser_probe.sys, "stdout", outgoing):
            browser_probe.main()
        result = json.loads(outgoing.getvalue())
        self.assertTrue(result["captcha"])
        self.assertEqual(result["evidence"], transport.last_evidence)
        self.assertTrue(factory.call_args.kwargs["google_serp_save_html"])
        transport.close.assert_called_once()

    def test_wml_page_with_unusable_result_anchors_is_confirmed_empty(self):
        session = Mock()
        response = session.get.return_value
        response.content = b'<a href="/url?q=https%3A%2F%2Fwww.google.com%2Fsearch&sa=U"><span>Google</span></a><p>did not match any documents</p>'
        response.status_code = 200
        response.url = "https://www.google.com/wml/search"
        transport = GoogleTransport(5, "zh", "")
        with patch("curl_cffi.requests.Session", return_value=session):
            self.assertEqual(transport.curl("AI", 1, None, wml=True), [])
        self.assertEqual(transport.last_evidence["classification"], "empty")

    def test_wml_shell_without_localized_empty_phrase_is_confirmed_empty(self):
        query = "site:www.bright.cn AI agents after:2021-01-01 before:2022-01-01"
        html = (
            '<html><head><title>' + query + ' - Google Search</title></head><body>'
            '<a href="/search?q=x&amp;tbm=isch">IMAGES</a>'
            '<a href="#">Next &gt;</a>'
            '<a href="/url?q=https%3A%2F%2Fsupport.google.com%2Fwebsearch&amp;sa=U">Learn more</a>'
            '<a href="/url?q=https%3A%2F%2Faccounts.google.com%2FServiceLogin&amp;sa=U">Sign in</a>'
            '</body></html>'
        )
        session = Mock()
        response = session.get.return_value
        response.content = html.encode()
        response.status_code = 200
        response.url = "https://www.google.com/wml/search"
        transport = GoogleTransport(5, "en", "")
        with patch("curl_cffi.requests.Session", return_value=session):
            self.assertEqual(transport.curl(query, 1, None, wml=True), [])
        self.assertEqual(transport.last_evidence["classification"], "empty")

    def test_chinese_wml_shell_without_empty_phrase_is_confirmed_empty(self):
        query = "site:example.com 人工智能"
        html = (
            '<html><head><title>' + query + ' - Google 搜索</title></head><body>'
            '<a href="/search?q=x&amp;tbm=isch">图片</a>'
            '<a href="/url?q=https%3A%2F%2Fsupport.google.com%2Fwebsearch&amp;sa=U">了解详情</a>'
            '</body></html>'
        )
        session = Mock()
        response = session.get.return_value
        response.content = html.encode()
        response.status_code = 200
        response.url = "https://www.google.com/wml/search"
        transport = GoogleTransport(5, "zh", "")
        with patch("curl_cffi.requests.Session", return_value=session):
            self.assertEqual(transport.curl(query, 1, None, wml=True), [])
        self.assertEqual(transport.last_evidence["classification"], "empty")

    def test_wml_parser_handles_unicode_titles_redirects_and_skips_navigation(self):
        html = '<a href="/search?q=AI"><span>下一页</span></a><a href="/url?q=https%3A%2F%2Fexample.com%2Fai&amp;sa=U"><span>人工智能研究</span><span>example.com</span></a>'
        with patch("realtime.free_google.public_result", return_value=True):
            results = GoogleTransport.parse_wml(html.encode())
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0].title, "人工智能研究")
        self.assertEqual(results[0].url, "https://example.com/ai")

    def test_searxng_rejects_upstream_error_even_with_http_200(self):
        session = MagicMock()
        session.__enter__.return_value = session
        response = session.get.return_value
        response.json.return_value = {"results": [], "unresponsive_engines": [["google", "CAPTCHA"]]}
        with patch("realtime.free_google.requests.Session", return_value=session):
            with self.assertRaises(GoogleBlocked) as error:
                GoogleTransport(5, "zh", "http://searxng:8080").searxng("人工智能", 11)
        self.assertTrue(error.exception.captcha)
        self.assertEqual(session.get.call_args.kwargs["params"]["pageno"], 11)
        self.assertEqual(session.get.call_args.kwargs["params"]["language"], "zh-CN")
        response.close.assert_called_once()

    def test_searxng_does_not_accept_other_engine_or_unknown_empty(self):
        session = MagicMock()
        session.__enter__.return_value = session
        session.get.return_value.json.return_value = {"results": [
            {"url": "https://example.com", "title": "AI", "engine": "bing"}
        ]}
        with patch("realtime.free_google.requests.Session", return_value=session):
            with self.assertRaisesRegex(GoogleBlocked, "empty_unverified"):
                GoogleTransport(5, "en", "http://searxng:8080").searxng("AI", 1)

    def test_browser_detects_captcha_before_waiting_for_result_nodes(self):
        transport = GoogleTransport(5, "en", "")
        context, page = Mock(), Mock()
        context.new_page.return_value = page
        page.goto.return_value.status = 200
        page.content.return_value = "<html>Our systems have detected unusual traffic</html>"
        page.url = "https://www.google.com/sorry/index"
        page.is_closed.return_value = False
        transport.local.browser = (None, Mock(), Mock(), context)
        with self.assertRaises(GoogleBlocked) as error:
            transport._browser_page("AI", 1, None)
        self.assertTrue(error.exception.captcha)
        page.locator.assert_not_called()
        page.wait_for_timeout.assert_not_called()

    def test_browser_navigation_timeout_never_reenters_dom_and_keeps_known_captcha_url(self):
        for url, captcha in (("about:blank", False), ("https://www.google.com/sorry/index", True)):
            with self.subTest(url=url):
                transport = GoogleTransport(5, "en", "")
                context, page = Mock(), Mock()
                context.new_page.return_value = page
                page.goto.side_effect = TimeoutError("navigation stalled")
                page.content.side_effect = AssertionError("DOM must not be queried after navigation timeout")
                page.url = url
                page.is_closed.return_value = False
                transport.local.browser = (None, Mock(), Mock(), context)
                if captcha:
                    with self.assertRaises(GoogleBlocked) as error:
                        transport._browser_page("AI", 1, None)
                    self.assertTrue(error.exception.captcha)
                else:
                    with self.assertRaises(TimeoutError):
                        transport._browser_page("AI", 1, None)
                page.content.assert_not_called()
                page.close.assert_called_once()
                self.assertEqual(transport.last_evidence["classification"], "captcha" if captcha else "timeout")
                self.assertIsNone(transport.last_evidence["http_status"])

    def test_curl_session_cache_is_bounded(self):
        transport = GoogleTransport(5, "en", "")
        sessions = []

        def make_session(**_kwargs):
            session = Mock()
            response = session.get.return_value
            response.status_code = 200
            response.content = b"<html>results</html>"
            response.url = "https://www.google.com/search"
            response.raise_for_status.return_value = None
            sessions.append(session)
            return session

        result = SearchResult("https://example.com/result", "Result", ("google_web",))
        with patch("curl_cffi.requests.Session", side_effect=make_session), patch(
            "realtime.discovery.SearchDiscovery._parse_google_html", return_value=[result]
        ):
            for index in range(transport.max_curl_sessions + 1):
                transport.curl("AI", 1, f"http://proxy-{index}:8080")

        self.assertEqual(len(transport.local.sessions), transport.max_curl_sessions)
        self.assertEqual(len(sessions), transport.max_curl_sessions + 1)
        sessions[0].close.assert_called_once()
        transport.close()
        self.assertEqual(sum(session.close.call_count for session in sessions[1:]), len(sessions) - 1)

    def test_curl_transport_failure_drops_broken_cached_session(self):
        session = Mock()
        session.get.side_effect = RuntimeError("socket closed")
        transport = GoogleTransport(5, "en", "")
        with patch("curl_cffi.requests.Session", return_value=session):
            with self.assertRaisesRegex(RuntimeError, "socket closed"):
                transport.curl("AI", 1, "http://proxy.example:8080")
        self.assertEqual(transport.local.sessions, {})
        session.close.assert_called_once()

    def test_transport_failure_evidence_includes_exception_context(self):
        transport = GoogleTransport(5, "en", "")
        failure = GoogleBlocked("google_unrecognized_page", 200)
        def fetch(*args, **kwargs):
            transport.local.last_evidence = {"classification": "parse_failure"}
            raise failure
        with patch.object(transport, "_fetch", side_effect=fetch), patch.dict(
            "os.environ", {"GOOGLE_SERP_SAVE_HTML": "1"}
        ):
            with self.assertRaises(GoogleBlocked):
                transport.fetch("wml", "AI", 1, None)
        self.assertEqual(transport.last_evidence["exception"], "GoogleBlocked:google_unrecognized_page")
        self.assertIn("GoogleBlocked", transport.last_evidence["traceback"])

    def test_curl_session_reuses_same_exit_and_rejects_js_shell(self):
        session = Mock()
        response = session.get.return_value
        response.content = b'<a href="/httpservice/retry/enablejs">Enable Javascript</a>'
        response.status_code = 200
        response.url = "https://www.google.com/search"
        transport = GoogleTransport(5, "en", "")
        with patch("curl_cffi.requests.Session", return_value=session) as factory:
            for _ in range(2):
                with self.assertRaisesRegex(GoogleBlocked, "javascript_required"):
                    transport.curl("AI", 1, None)
            factory.assert_called_once()
        self.assertEqual(response.close.call_count, 2)
        transport.close()
        session.close.assert_called_once()
