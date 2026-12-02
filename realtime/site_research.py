"""Read-only research access for the existing site Key session."""
from __future__ import annotations

import hashlib
import hmac
import json
import re
import time
from pathlib import Path
from uuid import UUID

from .product import ProductStore

PREFIX = '/api/site/research'
CONFIG = Path('/app/state/private/site-research.json')
PROOF = re.compile(r'(\d{10})\.([0-9a-f]{64})')
READ = re.compile(
    r'/(?:capabilities|connections|comparisons|legacy-observations|quality|usage|'
    r'analysis-jobs|analysis-modules|monitors|watchlists|legacy-analysis/(?:news|trends|quality|requests/[^/]+)|'
    r'domains/[^/]+/pages|evidence/[^/]+|exports(?:/[^/]+/content)?|reports(?:/[^/]+)?)'
)


def settings():
    try:
        config = json.loads(CONFIG.read_text())
        account = str(UUID(config['account_id']))
        secret = bytes.fromhex(config['proof_secret'])
        if len(secret) == 32:
            return account, secret
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        pass
    return None


def proof_valid(proof, secret, now):
    match = PROOF.fullmatch(proof)
    if not match:
        return False
    issued, signature = match.groups()
    age = int(now) - int(issued)
    if not -5 <= age <= 30:
        return False
    expected = hmac.new(secret, ('site-research:' + issued).encode(), hashlib.sha256)
    return hmac.compare_digest(signature, expected.hexdigest())


def handle(handler, method, path):
    from .google_http import handle as google
    from .product_http import secure

    if method != 'GET' or not READ.fullmatch(path[len(PREFIX):]):
        handler.send_json({'error': '此研究接口仅提供已授权的只读数据。'}, 404)
        return
    config = settings()
    if config is None:
        handler.send_json({'error': '研究空间暂不可用。'}, 503)
        return
    account_id, secret = config
    if not secure(handler) or not proof_valid(handler.headers.get('X-SearchFlow-Research-Proof', ''), secret, time.time()):
        handler.send_json({'error': '请先登录工作台。'}, 401)
        return
    store = ProductStore(handler.config.database_url)
    with store.base.connect() as db:
        enabled = db.execute('SELECT 1 FROM sf_accounts WHERE id=%s AND enabled', (account_id,)).fetchone()
    if not enabled:
        handler.send_json({'error': '研究空间不可用。'}, 403)
        return
    if path == PREFIX + '/analysis-modules':
        from .analysis_modules import handle as analysis_modules
        analysis_modules(handler, store)
        return
    google(handler, method, site_account_id=account_id)
