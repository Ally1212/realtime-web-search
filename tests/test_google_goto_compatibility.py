import importlib.util
import os
from pathlib import Path
import threading
import time
import unittest
from unittest.mock import MagicMock, Mock, patch

import realtime.free_google as current_google


def transport_module():
    source = os.environ.get('GOOGLE_GOTO_COMPAT_SOURCE')
    if not source:
        return current_google
    path = Path(source).resolve(strict=True)
    spec = importlib.util.spec_from_file_location('realtime.goto_compatibility_candidate', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


google = transport_module()


class GoogleGotoCompatibilityTests(unittest.TestCase):
    def setUp(self):
        self.transport = google.GoogleTransport(5, 'en', '', validate_target_dns=False)
        self.wrapper = 'https://www.google.com/goto?token=initial'

    @staticmethod
    def waiting_response(content='1; URL=/goto?token=ready'):
        html = f'<head><meta http-equiv="refresh" content="{content}"></head>'.encode()
        return Mock(status_code=200, headers={'Content-Type': 'text/html; charset=utf-8'},
                    iter_content=Mock(return_value=iter([html])))

    def test_waiting_results_preserve_all_nine_targets_and_ranks(self):
        session = Mock()
        response = Mock(status_code=200, content=b'{"fixture":true}',
                        headers={'X-Cache': 'BYPASS'})
        items = [dict(type='organic', engine='google', title=f'Observed {rank}',
                      snippet=f'Observed snippet {rank}', rank=rank,
                      url=f'https://www.google.com/goto?url={rank}')
                 for rank in range(1, 10)]

        def payload():
            request_id = session.get.call_args.kwargs['headers']['X-Request-ID']
            response.headers['X-Request-ID'] = request_id
            return dict(query=dict(text='battery', engines_requested=['google']),
                        meta=dict(request_id=request_id, version='2.1', engines_failed=[]),
                        results=items,
                        pagination=dict(page=1, has_more=True, next_start=10))

        response.json.side_effect = payload

        def get(url, **kwargs):
            if url.endswith('/search'):
                return response
            self.assertFalse(kwargs['allow_redirects'])
            self.assertEqual(kwargs['proxies']['https'], 'http://relay.example:19001')
            if '?ready=' in url:
                rank = int(url.split('?ready=')[1])
            else:
                rank = int(url.split('?url=')[1])
                if rank >= 4:
                    delay = {8: 17, 9: 21}.get(rank, 1)
                    return self.waiting_response(f'{delay}; URL=/goto?ready={rank}')
            return Mock(status_code=302, headers={'Location': f'https://example.org/article/{rank}'})

        session.get.side_effect = get
        self.transport.google_goto_wait_limit_seconds = 25
        with patch.object(google.requests, 'Session', return_value=session), \
             patch.object(google.time, 'sleep'):
            results = self.transport.openserp('battery', 1, 'http://relay.example:19001', None)
        self.assertEqual([row.url for row in results],
                         [f'https://example.org/article/{rank}' for rank in range(1, 10)])
        saved = self.transport.last_serp_response['organic_results']
        self.assertEqual([item['position'] for item in saved], list(range(1, 10)))
        self.assertEqual([item['redirect_link'] for item in saved], [item['url'] for item in items])
        self.assertEqual([item['snippet'] for item in saved], [item['snippet'] for item in items])

    def test_repeated_waiting_page_does_not_loop(self):
        session = Mock()
        session.get.side_effect = [self.waiting_response(), self.waiting_response()]
        with patch.object(google.time, 'sleep') as sleep:
            self.assertEqual(self.transport._resolve_google_goto(session, self.wrapper, None), '')
        self.assertEqual(session.get.call_count, 2)
        sleep.assert_called_once_with(1)

    def test_keyword_monitor_accepts_longer_explicit_google_waits(self):
        destination = 'https://example.org/article'
        for delay in (17, 21):
            with self.subTest(delay=delay):
                session = Mock()
                session.get.side_effect = [self.waiting_response(f'{delay}; URL=/goto?token=ready'),
                                           Mock(status_code=302, headers={'Location': destination})]
                self.transport.google_goto_wait_limit_seconds = 25
                with patch.object(google.time, 'sleep') as sleep:
                    resolved = self.transport._resolve_google_goto(
                        session, self.wrapper, None, deadline=time.monotonic() + 30)
                self.assertEqual(resolved, destination)
                self.assertEqual(session.get.call_count, 2)
                sleep.assert_called_once_with(delay)

    def test_default_route_keeps_its_existing_wait_limit(self):
        session = Mock()
        session.get.return_value = self.waiting_response('17; URL=/goto?token=ready')
        with patch.object(google.time, 'sleep') as sleep:
            result = self.transport._resolve_google_goto(
                session, self.wrapper, None, deadline=time.monotonic() + 30)
        self.assertEqual(result, '')
        session.get.assert_called_once()
        sleep.assert_not_called()

    def test_keyword_monitor_uses_bounded_parallel_resolution_like_live_search(self):
        search = Mock()
        response = Mock(status_code=200, content=b'{"fixture":true}', headers={'X-Cache': 'BYPASS'})
        rows = [dict(type='organic', engine='google', title=str(rank), rank=rank,
                     url=f'https://www.google.com/goto?token={rank}') for rank in range(1, 4)]

        def payload():
            identity = search.get.call_args.kwargs['headers']['X-Request-ID']
            response.headers['X-Request-ID'] = identity
            return dict(query=dict(text='battery', engines_requested=['google']),
                        meta=dict(request_id=identity, version='2.1', engines_failed=[]),
                        results=rows, pagination=dict(page=1, has_more=True, next_start=10))

        response.json.side_effect = payload
        search.get.return_value = response
        together = threading.Barrier(3, timeout=1)
        redirects = [MagicMock() for _ in rows]

        def redirect(url, **options):
            self.assertFalse(options['allow_redirects'])
            self.assertEqual(options['proxies']['https'], 'http://relay.example:19001')
            together.wait()
            return Mock(status_code=302, headers={'Location': 'https://example.org/' + url[-1]})

        for session in redirects:
            session.__enter__.return_value = session
            session.get.side_effect = redirect
        self.transport.google_goto_wait_limit_seconds = 25
        with patch.object(google.requests, 'Session', side_effect=[search, *redirects]):
            results = self.transport.openserp('battery', 1, 'http://relay.example:19001', None,
                                            collection_stop_at=time.time() + 120)
        self.assertEqual([item.url for item in results], [f'https://example.org/{rank}' for rank in range(1, 4)])
        for session in redirects:
            session.get.assert_called_once()
            session.__exit__.assert_called_once()

    def test_forbidden_waiting_destinations_do_not_trigger_requests(self):
        for content in ('1; URL=https://example.org/article',
                        '1; URL=//www.google.com/goto?token=next',
                        '1; URL=/sorry/index?token=next',
                        '40; URL=/goto?token=next',
                        '1; URL=/goto?token=next#fragment'):
            with self.subTest(content=content):
                session = Mock()
                session.get.return_value = self.waiting_response(content)
                with patch.object(google.time, 'sleep') as sleep:
                    self.assertEqual(self.transport._resolve_google_goto(session, self.wrapper, None), '')
                session.get.assert_called_once()
                sleep.assert_not_called()

    def test_too_little_time_does_not_sleep_or_repeat(self):
        session = Mock()
        session.get.return_value = self.waiting_response('12; URL=/goto?token=next')
        self.transport.openserp_request_timeout_seconds = 5
        with patch.object(google.time, 'sleep') as sleep:
            self.assertEqual(self.transport._resolve_google_goto(session, self.wrapper, None), '')
        session.get.assert_called_once()
        sleep.assert_not_called()

    def test_waiting_page_never_fetches_private_target_or_publisher(self):
        session = Mock()
        session.get.side_effect = [self.waiting_response(),
                                   Mock(status_code=302, headers={'Location': 'http://127.0.0.1/private'})]
        with patch.object(google.time, 'sleep'):
            self.assertEqual(self.transport._resolve_google_goto(session, self.wrapper, None), '')
        self.assertEqual(session.get.call_count, 2)
        self.assertTrue(all(call.args[0].startswith('https://www.google.com/goto?')
                            for call in session.get.call_args_list))

    def test_throttled_redirect_does_not_retry_or_bypass(self):
        session = Mock()
        session.get.return_value = Mock(status_code=429, headers={})
        with patch.object(google.time, 'sleep') as sleep:
            self.assertEqual(self.transport._resolve_google_goto(session, self.wrapper, None), '')
        session.get.assert_called_once()
        sleep.assert_not_called()


if __name__ == '__main__':
    unittest.main()
