"""Authorize the browser workspace without granting a customer API identity."""

import hashlib
import hmac
import re
import time
from pathlib import Path

from .insights_core import InsightError


PREFIX = '/api/site/insights'
TENANT = 'site-insights:shared'
PROOF_PATH = Path('/app/insight-state/site-session-proof')
PROOF = re.compile(r'(\d{10})\.([0-9a-f]{64})')


def authorize(headers, method, *, proof_path=None, clock=time.time):
    value = PROOF.fullmatch(headers.get('X-SearchFlow-Research-Proof', ''))
    if value is None or not -5 <= int(clock()) - int(value[1]) <= 30:
        raise InsightError('site_access_required', '请先登录工作台。', 401)
    try:
        secret = bytes.fromhex((proof_path or PROOF_PATH).read_text().strip())
        if len(secret) != 32:
            raise ValueError('invalid proof secret')
    except (OSError, ValueError):
        raise InsightError('site_insights_unavailable', '共享分析空间暂不可用。', 503) from None
    expected = hmac.new(secret, ('site-research:' + value[1]).encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(value[2], expected):
        raise InsightError('site_access_required', '请先登录工作台。', 401)
    if method != 'GET' and headers.get('Origin') != 'https://' + headers.get('Host', ''):
        raise InsightError('invalid_origin', '请从本站页面提交分析操作。', 403)
    return TENANT
