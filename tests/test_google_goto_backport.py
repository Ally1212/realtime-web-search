import ast
import importlib.util
from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('goto_backport', ROOT / 'scripts/build_google_goto_backport.py')
builder = importlib.util.module_from_spec(spec)
spec.loader.exec_module(builder)


class GoogleGotoBackportTests(unittest.TestCase):
    def setUp(self):
        self.reference = (ROOT / 'realtime/free_google.py').read_text()
        self.legacy = '''from __future__ import annotations
import time
import requests
from bs4 import BeautifulSoup
from urllib.parse import urljoin, urlsplit

class GoogleTransport:
    def _resolve_google_goto(self, session, url, proxy_url):
        return ""

    def unrelated(self):
        return 'unchanged'
'''

    def test_only_compatibility_methods_change(self):
        candidate = builder.backport(self.legacy, self.reference)
        methods = builder.method_nodes(ast.parse(candidate))
        self.assertEqual(set(methods), {'_resolve_google_goto', '_google_goto_refresh', 'unrelated'})
        self.assertEqual(ast.dump(methods['unrelated']),
                         ast.dump(builder.method_nodes(ast.parse(self.legacy))['unrelated']))
        self.assertIn('import re', candidate)
        self.assertTrue(candidate.startswith('from __future__ import annotations\n'))

    def test_already_upgraded_source_is_refused(self):
        with self.assertRaisesRegex(ValueError, 'legacy resolver'):
            builder.backport(self.reference, self.reference)

    def test_missing_reference_helper_is_refused(self):
        with self.assertRaisesRegex(ValueError, 'Reference lacks'):
            builder.backport(self.legacy, self.legacy)

    def test_existing_regex_import_is_not_duplicated(self):
        source = self.legacy.replace('import time\n', 'import time\nimport re\n')
        self.assertEqual(builder.backport(source, self.reference).count('\nimport re\n'), 1)
