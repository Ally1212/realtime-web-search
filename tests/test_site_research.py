import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from realtime.access_gate import AccessGate, COOKIE
from realtime.site_research import handle

ACCOUNT = '81efe073-5c5a-4edc-9b32-e17de814fa88'
SECRET = b'k'*32
NOW = 1800000000


class SiteResearchTests(unittest.TestCase):
    def test_only_authenticated_reads_reach_the_configured_workspace(self):
        path = '/api/site/research/capabilities'
        request = SimpleNamespace(path=path, headers={'X-SearchFlow-Access-Key': 'ignored'},
                                  client_address=('127.0.0.1', 1), send_json=Mock(),
                                  config=SimpleNamespace(database_url='fixture'))
        gate = AccessGate(dict(key_sha256='a'*64, cookie_secret='ab'*32,
                               origin='https://google.veilo.dev', research_proof_secret=SECRET.hex()), lambda: NOW)
        with patch('realtime.site_research.settings', return_value=(ACCOUNT, SECRET)), patch(
                'realtime.site_research.time.time', return_value=NOW), patch(
                'realtime.site_research.ProductStore') as store, patch('realtime.google_http.handle') as google:
            handle(request, 'GET', path)
            self.assertEqual(request.send_json.call_args.args[1], 401)
            store.assert_not_called()
            request.headers['X-SearchFlow-Research-Proof'] = gate.research_proof(COOKIE+'='+gate.issue_cookie())
            handle(request, 'POST', '/api/site/research/reports')
            self.assertEqual(request.send_json.call_args.args[1], 404)
            handle(request, 'GET', '/api/site/research/live-queries')
            self.assertEqual(request.send_json.call_args.args[1], 404)
            google.assert_not_called()
            row = store.return_value.base.connect.return_value.__enter__.return_value.execute.return_value
            row.fetchone.return_value = None
            handle(request, 'GET', path)
            self.assertEqual(request.send_json.call_args.args[1], 403)
            google.assert_not_called()
            row.fetchone.return_value = {'?column?':1}
            handle(request, 'GET', path)
            google.assert_called_once_with(request, 'GET', site_account_id=ACCOUNT)
