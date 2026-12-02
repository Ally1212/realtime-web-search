import ast
from pathlib import Path
import unittest

from scripts.build_keyword_web_parity import backport
from scripts.build_google_goto_backport import method_nodes


class KeywordWebParityBackportTests(unittest.TestCase):
    def setUp(self):
        self.reference = (Path(__file__).resolve().parents[1] / 'realtime/free_google.py').read_text()
        self.source = '''import time
import requests
from urllib.parse import urlsplit

class GoogleTransport:
    def _google_goto_refresh(self, url, response):
        return None

    def openserp(self):
            resolved_wrappers = {}
            for item in rows:
                if wrapped:
                    if url not in resolved_wrappers:
                        resolved_wrappers[url] = self._resolve_google_goto(session, url, proxy_url)
                    url = resolved_wrappers[url]

    def unrelated(self):
        return 'unchanged'
'''

    def test_parallel_backport_preserves_unrelated_transport_methods(self):
        result = backport(self.source, self.reference)
        before = method_nodes(ast.parse(self.source))
        after = method_nodes(ast.parse(result))
        self.assertEqual(set(after), set(before) | {'_resolve_openserp_wrappers'})
        for name in ('unrelated', '_google_goto_refresh'):
            self.assertEqual(ast.dump(before[name]), ast.dump(after[name]))
        self.assertIn('from concurrent.futures import ThreadPoolExecutor', result)
        self.assertIn('collection_stop_at - time.time()', result)
        self.assertIn('not parallel_wrappers and url not in resolved_wrappers', result)

    def test_backport_refuses_already_parallel_and_changed_call_sites(self):
        with self.assertRaisesRegex(ValueError, 'already contains'):
            backport(self.reference, self.reference)
        with self.assertRaisesRegex(ValueError, 'differs'):
            backport(self.source.replace('for item in rows:', 'for item in other_rows:'), self.reference)

    def test_backport_refuses_missing_waiting_page_compatibility(self):
        with self.assertRaisesRegex(ValueError, 'already be installed'):
            backport(self.source.replace('_google_goto_refresh', '_old_refresh'), self.reference)


if __name__ == '__main__':
    unittest.main()
