"""Collector-scoped validation and class-isolated admission before submission."""
import threading
import time
import json
import re
import requests

from .product import ProductError


class IngestGuard:
    def __init__(self):
        self.locks = {kind: threading.Lock() for kind in ('normal', 'realtime')}
        self.backlog = {}

    @staticmethod
    def rejection_summary(result):
        def token(value):
            return value if isinstance(value, str) and re.fullmatch(r'[A-Za-z0-9_.\[\]-]{1,160}', value) else 'redacted'
        summaries = []
        rows = result.get('results')
        for row in rows[:20] if isinstance(rows, list) else []:
            if not isinstance(row, dict) or row.get('valid') is True:
                continue
            violations = row.get('violations', [])
            summaries.append(dict(index=row.get('index') if type(row.get('index')) is int else None,
                code=token(row.get('code')), violations=[dict(code=token(item.get('code')),
                field=token(item.get('field'))) for item in violations[:10] if isinstance(item, dict)]
                if isinstance(violations, list) else []))
        return json.dumps(summaries, ensure_ascii=True)

    @staticmethod
    def response(response):
        if response.status_code != 200:
            code = ('middle_entitlement_denied' if response.status_code in (401, 403) else
                    'middle_ingest_rejected' if response.status_code in (400, 413, 422) else
                    'middle_ingest_preflight_failed')
            error = ProductError(code, '中台入库预检暂未通过', 503)
            error.status_code = response.status_code
            from .middle_ingest import retry_delay
            error.retry_after = retry_delay(1, response.headers.get('Retry-After'), minimum=5)
            raise error
        try:
            result = response.json()
        except ValueError:
            raise ProductError('middle_invalid_response', '中台入库预检返回无效数据', 502) from None
        if not isinstance(result, dict):
            raise ProductError('middle_invalid_response', '中台入库预检返回无效数据', 502)
        return result

    @staticmethod
    def request(method, url, **arguments):
        try:
            return method(url, **arguments)
        except requests.RequestException:
            error = ProductError('middle_transport_unknown', '中台入库预检传输暂不可用，保留原批次', 503)
            error.status_code, error.retry_after = 503, 5
            raise error from None

    def defer(self, ingest_class, delay):
        with self.locks[ingest_class]:
            previous = self.backlog.get(ingest_class, {}).get('next_check_at', 0)
            self.backlog[ingest_class] = dict(next_check_at=max(previous, time.monotonic() + delay),
                                              available=False, accepting=False)

    def check(self, session, base_url, key, messages, ingest_class):
        if ingest_class not in self.locks:
            raise ValueError('Unsupported ingest class')
        headers = {'Authorization': 'Bearer ' + key, 'X-Ingest-Class': ingest_class}
        with self.locks[ingest_class]:
            current = time.monotonic()
            saved = self.backlog.get(ingest_class)
            if saved is None or current >= saved['next_check_at']:
                self.backlog[ingest_class] = dict(next_check_at=current + 5, available=False, accepting=False)
                try:
                    result = self.response(self.request(session.get, base_url + '/v1/ingest/backlog',
                        headers=headers, timeout=20, allow_redirects=False))
                except ProductError as error:
                    self.backlog[ingest_class]['next_check_at'] = time.monotonic() + getattr(error, 'retry_after', 5)
                    raise
                admission = result.get('admission')
                if (result.get('class') != ingest_class or not isinstance(admission, dict)
                        or type(admission.get('available')) is not bool
                        or type(admission.get('accepting')) is not bool):
                    raise ProductError('middle_invalid_response', '中台背压响应缺少分类或准入状态', 502)
                self.backlog[ingest_class].update(available=admission['available'], accepting=admission['accepting'])
            saved = self.backlog[ingest_class]
            if not saved['available'] or not saved['accepting']:
                error = ProductError('middle_ingest_backpressure', '中台暂不接收该分类的新批次，保留原事件等待重试', 503)
                error.status_code = 503
                error.retry_after = max(5, saved['next_check_at'] - time.monotonic())
                raise error
        try:
            result = self.response(self.request(session.post, base_url + '/v1/documents/validate', json=messages,
                headers=headers, timeout=20, allow_redirects=False))
        except ProductError as error:
            if getattr(error, 'status_code', None) in (429, 503):
                self.defer(ingest_class, error.retry_after)
            raise
        if result.get('valid') is not True:
            error = ProductError('middle_ingest_rejected',
                '中台数据预检拒绝该批次，未正式提交 ' + self.rejection_summary(result), 422)
            error.status_code = 422
            raise error
