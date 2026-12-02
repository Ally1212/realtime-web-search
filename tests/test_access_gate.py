import hashlib
import http.client
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlencode

from realtime.access_gate import AccessGate, COOKIE, TTL, handler
from realtime.site_research import proof_valid


class AccessGateTests(unittest.TestCase):
    def setUp(self):
        self.now = 1800000000
        self.gate = AccessGate(dict(key_sha256=hashlib.sha256(b'test-access-key').hexdigest(),
                                   cookie_secret='ab'*32, origin='https://searchflow.example'), lambda: self.now)

    def test_missing_wrong_and_valid_credentials(self):
        self.assertFalse(self.gate.authorized())
        self.assertFalse(self.gate.authorized('wrong'))
        self.assertTrue(self.gate.authorized('test-access-key'))
        self.assertFalse(self.gate.authorized(cookie=COOKIE+'=bad'))

    def test_signed_cookie_expiry_tampering_and_rotation(self):
        value = self.gate.issue_cookie()
        self.assertTrue(self.gate.authorized(cookie=COOKIE+'='+value))
        self.assertFalse(self.gate.authorized(cookie=COOKIE+'='+value[:-1]+'x'))
        self.assertEqual(TTL, 22 * 3600)
        self.now += TTL - 1
        self.assertTrue(self.gate.authorized(cookie=COOKIE+'='+value))
        self.now += 1
        self.assertFalse(self.gate.authorized(cookie=COOKIE+'='+value))
        self.now -= TTL
        self.gate.signer = b'z'*32
        self.assertFalse(self.gate.authorized(cookie=COOKIE+'='+value))

    def test_failed_login_rate_limit_is_per_ip_and_recovers(self):
        for _ in range(10):
            self.assertEqual(self.gate.login('bad', 'one'), 401)
        self.assertEqual(self.gate.login('test-access-key', 'one'), 429)
        self.assertEqual(self.gate.login('test-access-key', 'two'), 303)
        self.now += 300
        self.assertEqual(self.gate.login('test-access-key', 'one'), 303)

    def test_key_deadline_caps_session_and_rejects_key_after_expiry(self):
        self.gate.key_expires_at = self.now + 90
        self.assertEqual(self.gate.session_age(), 90)
        cookie = COOKIE + '=' + self.gate.issue_cookie()
        self.now += 89
        self.assertTrue(self.gate.authorized(cookie=cookie))
        self.now += 1
        self.assertFalse(self.gate.authorized(cookie=cookie))
        self.assertFalse(self.gate.authorized('test-access-key'))

    def test_research_proof_is_scoped_and_expires_quickly(self):
        secret = b'r'*32
        self.gate.research_signer = secret
        self.assertIsNone(self.gate.research_proof(''))
        cookie = COOKIE+'='+self.gate.issue_cookie()
        proof = self.gate.research_proof(cookie)
        self.assertTrue(proof_valid(proof, secret, self.now))
        self.assertFalse(proof_valid(proof, b'x'*32, self.now))
        self.assertFalse(proof_valid(proof, secret, self.now+31))

    def test_site_key_maps_only_to_the_configured_data_space(self):
        with TemporaryDirectory() as directory:
            self.gate.data_api_key_file = Path(directory) / 'data-key'
            self.assertEqual(self.gate.data_api_authorization('Bearer test-access-key'), ())
            self.gate.data_api_key_file.write_text('sf_demo_data_key\n')
            self.assertEqual(self.gate.data_api_authorization('Bearer test-access-key'),
                             (('X-SearchFlow-Data-Authorization', 'Bearer sf_demo_data_key'),))
            self.assertEqual(self.gate.data_api_authorization('Bearer other-key'), ())
            self.assertEqual(self.gate.data_api_authorization(''), ())
            self.gate.key_expires_at = self.now
            self.assertEqual(self.gate.data_api_authorization('Bearer test-access-key'), ())

    def test_demo_key_is_available_only_in_a_valid_site_session(self):
        self.gate.data_api_demo_key = 'test-access-key'
        self.gate.data_api_key = 'sf_test_shared_space'
        self.assertIsNone(self.gate.api_demo_key(''))
        cookie = COOKIE + '=' + self.gate.issue_cookie()
        self.assertEqual(self.gate.api_demo_key(cookie), 'test-access-key')
        self.gate.key_expires_at = self.now
        self.assertIsNone(self.gate.api_demo_key(cookie))

    def test_http_login_cookie_origin_logout_and_no_secret_echo(self):
        server = ThreadingHTTPServer(('127.0.0.1', 0), handler(self.gate))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        def request(method, path, body=None, headers=None):
            conn = http.client.HTTPConnection('127.0.0.1', server.server_port, timeout=3)
            conn.request(method, path, body, headers or {})
            response = conn.getresponse()
            result = response.status, dict(response.getheaders()), response.read()
            conn.close()
            return result
        try:
            self.assertEqual(request('GET', '/check')[0], 401)
            self.assertEqual(request('GET', '/check', headers={'X-SearchFlow-Access-Key':'test-access-key'})[0], 204)
            self.gate.research_signer = b'r'*32
            self.assertEqual(request('GET', '/research-check', headers={'X-SearchFlow-Access-Key':'test-access-key'})[0], 401)
            self.assertEqual(request('GET', '/denied')[0], 401)
            self.assertEqual(request('GET', '/denied', headers={'Accept':'text/html'})[:1], (303,))
            headers = {'Content-Type':'application/x-www-form-urlencoded','Origin':'https://evil.example'}
            self.assertEqual(request('POST', '/_access/login', urlencode({'key':'test-access-key'}), headers)[0], 403)
            self.gate.origins |= {'https://google.veilo.dev'}
            headers['Origin'] = 'https://google.veilo.dev'
            code, _, login_page = request('GET', '/_access/login')
            self.assertEqual(code, 200)
            self.assertIn('22 小时'.encode(), login_page)
            self.assertIn('<button type="button" disabled>Google 登录'.encode(), login_page)
            code, _, body = request('POST', '/_access/login', urlencode({'key':'wrong-secret'}), headers)
            self.assertEqual(code, 401)
            self.assertNotIn(b'wrong-secret', body)
            code, response, _ = request('POST', '/_access/login', urlencode({'key':'test-access-key'}), headers)
            self.assertEqual(code, 303)
            cookie = response['Set-Cookie']
            for field in ['Secure','HttpOnly','SameSite=Strict','Path=/','Max-Age=79200']:
                self.assertIn(field, cookie)
            self.assertEqual(request('GET', '/check', headers={'Cookie':cookie})[0], 204)
            code, proof_headers, _ = request('GET', '/research-check', headers={'Cookie':cookie})
            self.assertEqual(code, 204)
            self.assertTrue(proof_valid(proof_headers['X-SearchFlow-Research-Proof'], b'r'*32, self.now))
            self.assertEqual(response['Cache-Control'], 'no-store')
            self.assertEqual(request('POST', '/_access/logout', headers={'Origin':'https://evil.example'})[0], 403)
            code, response, _ = request('POST', '/_access/logout', headers={'Origin':'https://searchflow.example'})
            self.assertEqual(code, 303)
            self.assertIn('Max-Age=0', response['Set-Cookie'])
        finally:
            server.shutdown()
            server.server_close()
