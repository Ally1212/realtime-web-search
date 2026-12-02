"""Standalone pre-access authentication for the private SearchFlow gateway."""
from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
import threading
import time
from collections import defaultdict, deque
from html import escape
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

COOKIE = '__Host-searchflow_access'
SESSION_HOURS = 22
TTL = SESSION_HOURS * 3600
LOGIN = '/_access/login'
PAGE = '''<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>访问 Key 登录 · SearchFlow</title>
<style>
*{box-sizing:border-box}
body{margin:0;min-height:100vh;display:grid;place-items:center;padding:20px;background:#fafafa;color:#171717;font:15px/1.55 system-ui,-apple-system,"PingFang SC",sans-serif}
main{width:min(100%,420px);background:#fff;border:1px solid #dedede;border-radius:14px;padding:28px}
.brand{font-size:21px;font-weight:650}
h1{font-size:25px;letter-spacing:-.02em;margin:20px 0 8px}
p{color:#525252;margin:0 0 20px}
label{display:block;margin-bottom:6px;font-size:14px;font-weight:550}
input,button{width:100%;min-height:44px;border-radius:8px;font:inherit}
input{border:1px solid #9f9f9f;padding:9px 12px}
button{border:1px solid #171717;background:#171717;color:#fff;margin-top:12px;cursor:pointer;font-weight:600}
button:hover{background:#333}
button:disabled{border-color:#ddd;background:#f6f6f6;color:#686868;cursor:default}
:focus-visible{outline:2px solid #2359bf;outline-offset:3px}
.error{color:#a12222;background:#fff3f3;border-radius:8px;padding:9px 12px;margin-bottom:14px}
</style>
</head>
<body>
<main>
  <div class="brand">SearchFlow</div>
  <h1>访问 Key 登录</h1>
  <p id="sessionInfo">登录最长有效 __SESSION_HOURS__ 小时，到期后请重新登录。</p>
  ERROR
  <form method="post" action="/_access/login">
    <label for="accessKey">访问 Key</label>
    <input id="accessKey" name="key" type="password" required maxlength="256" autocomplete="current-password" enterkeyhint="go" aria-describedby="sessionInfo">
    <button type="submit">登录</button>
  </form>
  <button type="button" disabled>Google 登录 · 暂未启用</button>
</main>
</body>
</html>'''


class AccessGate:
    def __init__(self, config, clock=time.time):
        self.clock = clock
        self.digest = config['key_sha256']
        if not re.fullmatch('[a-f0-9]{64}', self.digest):
            raise ValueError('invalid key digest')
        self.signer = bytes.fromhex(config['cookie_secret'])
        if len(self.signer) < 32:
            raise ValueError('cookie secret too short')
        self.origin = config['origin']
        additional_origins = config.get('additional_origins', [])
        if not isinstance(additional_origins, list):
            raise ValueError('additional_origins must be a list')
        self.origins = frozenset([self.origin, *additional_origins])
        for origin in self.origins:
            address = urlsplit(origin)
            if (address.scheme != 'https' or not address.hostname or address.username or address.password
                    or origin != 'https://' + address.netloc):
                raise ValueError('invalid login origin')
        self.key_expires_at = config.get('key_expires_at')
        if self.key_expires_at is not None and (type(self.key_expires_at) is not int or self.key_expires_at <= 0):
            raise ValueError('key_expires_at must be a Unix timestamp')
        proof_secret = config.get('research_proof_secret')
        self.research_signer = bytes.fromhex(proof_secret) if proof_secret is not None else None
        if self.research_signer is not None and len(self.research_signer) != 32:
            raise ValueError('invalid research proof secret')
        data_api_key_file = config.get('data_api_key_file')
        self.data_api_key_file = Path(data_api_key_file) if data_api_key_file else None
        self.data_api_key = config.get('data_api_key', '')
        self.data_api_demo_key = config.get('data_api_demo_key', '')
        if self.data_api_key and not re.fullmatch(r'sf_[A-Za-z0-9_-]{1,197}', self.data_api_key):
            raise ValueError('invalid demo service credential')
        if self.data_api_demo_key and not self.data_api_key:
            raise ValueError('demo login credential requires a service credential')
        self.attempts = defaultdict(deque)
        self.lock = threading.Lock()

    def valid_key(self, key):
        return self.session_age() > 0 and isinstance(key, str) and len(key) <= 256 and hmac.compare_digest(
            hashlib.sha256(key.encode()).hexdigest(), self.digest)

    def session_age(self, now=None):
        if self.key_expires_at is None:
            return TTL
        return max(0, min(TTL, self.key_expires_at - int(self.clock() if now is None else now)))

    def issue_cookie(self):
        now = int(self.clock())
        token = str(now + self.session_age(now)) + '.' + secrets.token_hex(16)
        return token + '.' + hmac.new(self.signer, token.encode(), hashlib.sha256).hexdigest()

    def research_proof(self, cookie):
        if self.research_signer is None or not self.authorized(cookie=cookie):
            return None
        issued = str(int(self.clock()))
        signature = hmac.new(self.research_signer, ('site-research:' + issued).encode(), hashlib.sha256)
        return issued + '.' + signature.hexdigest()

    def data_api_authorization(self, authorization):
        if (not authorization.startswith('Bearer ')
                or not self.valid_key(authorization[7:])):
            return ()
        try:
            key = self.data_api_key or (self.data_api_key_file.read_text().strip() if self.data_api_key_file else '')
        except (OSError, UnicodeError):
            return ()
        if not re.fullmatch(r'[A-Za-z0-9_-]{1,200}', key):
            return ()
        return (('X-SearchFlow-Data-Authorization', 'Bearer ' + key),)

    def api_demo_key(self, cookie):
        if self.data_api_demo_key and self.valid_key(self.data_api_demo_key) and self.authorized(cookie=cookie):
            return self.data_api_demo_key
        return None

    def authorized(self, key='', cookie=''):
        if key and self.valid_key(key):
            return True
        try:
            values = SimpleCookie()
            values.load(cookie)
            value = values[COOKIE].value
            if not re.fullmatch(r'\d{10}\.[a-f0-9]{32}\.[a-f0-9]{64}', value):
                return False
            stamp, nonce, signature = value.split('.')
            remaining = int(stamp) - self.clock()
            return 0 < remaining <= self.session_age() and hmac.compare_digest(signature, hmac.new(
                self.signer, (stamp + '.' + nonce).encode(), hashlib.sha256).hexdigest())
        except (CookieError, KeyError, ValueError):
            return False

    def login(self, key, ip):
        """At most ten failed submissions per IP within five minutes."""
        with self.lock:
            now = self.clock()
            for address in list(self.attempts):
                q = self.attempts[address]
                while q and q[0] <= now - 300:
                    q.popleft()
                if not q:
                    del self.attempts[address]
            q = self.attempts[ip]
            if len(q) >= 10:
                return 429
            if self.valid_key(key):
                self.attempts.pop(ip, None)
                return 303
            q.append(now)
            return 401


def handler(gate):
    class Handler(BaseHTTPRequestHandler):
        def setup(self):
            super().setup()
            self.connection.settimeout(10)

        def log_message(self, *args):
            pass  # Never log keys, cookies, or login request bodies.

        def respond(self, code, body=b'', content_type='application/json', headers=()):
            self.send_response(code)
            for k, v in [('Content-Type', content_type), ('Content-Length', str(len(body))),
                         ('Cache-Control', 'no-store'), ('X-Content-Type-Options', 'nosniff'),
                         ('Referrer-Policy', 'same-origin' if content_type.startswith('text/html') else 'no-referrer'),
                         ('Content-Security-Policy', "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'"), *headers]:
                self.send_header(k, v)
            self.end_headers()
            if self.command != 'HEAD':
                self.wfile.write(body)

        def page(self, code=200, error=''):
            body = (PAGE.replace('__SESSION_HOURS__', str(SESSION_HOURS))
                    .replace('ERROR', '<p class="error" role="alert">'+escape(error)+'</p>' if error else '')
                    .encode())
            self.respond(code, body, 'text/html; charset=utf-8')

        def do_GET(self):
            path = self.path.split('?')[0]
            if path == '/healthz':
                return self.respond(204)
            if path == '/check':
                return self.respond(204 if gate.authorized(self.headers.get('X-SearchFlow-Access-Key', ''), self.headers.get('Cookie', '')) else 401)
            if path == '/data-api-check':
                return self.respond(204, headers=gate.data_api_authorization(self.headers.get('Authorization', '')))
            if path == '/data-api-demo-key':
                key = gate.api_demo_key(self.headers.get('Cookie', ''))
                if not key:
                    return self.respond(401, b'{}')
                return self.respond(200, json.dumps({'key': key}).encode())
            if path == '/research-check':
                proof = gate.research_proof(self.headers.get('Cookie', ''))
                return (self.respond(204, headers=[('X-SearchFlow-Research-Proof', proof)])
                        if proof else self.respond(401))
            if path == LOGIN:
                return self.page()
            if path == '/denied':
                if 'text/html' in self.headers.get('Accept', ''):
                    return self.respond(303, headers=[('Location', LOGIN)])
                return self.respond(401, b'{"error":"site_access_required","login_url":"/_access/login"}')
            return self.respond(404, b'{}')

        do_HEAD = do_GET

        def do_POST(self):
            path = self.path.split('?')[0]
            origin = self.headers.get('Origin')
            if origin is not None and origin not in gate.origins:
                return self.respond(403, b'{"error":"invalid_origin"}')
            if path == '/_access/logout':
                return self.respond(303, headers=[('Location', LOGIN), ('Set-Cookie', COOKIE+'=; Max-Age=0; Path=/; Secure; HttpOnly; SameSite=Strict')])
            if path != LOGIN:
                return self.respond(404, b'{}')
            if self.headers.get('Content-Type', '').split(';')[0] != 'application/x-www-form-urlencoded':
                return self.respond(415, b'{}')
            try:
                length = int(self.headers.get('Content-Length', '0'))
                if not 0 < length <= 2048:
                    return self.respond(413, b'{}')
                fields = parse_qs(self.rfile.read(length).decode(), max_num_fields=4)
                key = fields.get('key', [''])[0]
            except (ValueError, UnicodeError):
                return self.respond(400, b'{}')
            ip = self.headers.get('X-Real-IP', self.client_address[0])
            code = gate.login(key, ip)
            if code != 303:
                if code == 429:
                    return self.page(429, '尝试次数过多，请在 5 分钟后重试。')
                return self.page(401, '访问 Key 不正确或已过期。')
            self.respond(303, headers=[('Location', '/'), ('Set-Cookie', COOKIE+'='+gate.issue_cookie()+'; Max-Age='+str(gate.session_age())+'; Path=/; Secure; HttpOnly; SameSite=Strict')])
    return Handler


if __name__ == '__main__':
    import argparse
    p = argparse.ArgumentParser()
    p.add_argument('--config', required=True)
    p.add_argument('--port', type=int, default=18095)
    args = p.parse_args()
    gate = AccessGate(json.loads(Path(args.config).read_text()))
    server = ThreadingHTTPServer(('127.0.0.1', args.port), handler(gate))
    server.daemon_threads = True
    server.serve_forever()
