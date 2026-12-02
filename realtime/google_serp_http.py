"""Synchronous SERP API, with durable 202 polling when the source is slow."""
import os
import re
import time
from urllib.parse import parse_qs, urlparse

from .google_serp_query import SYNC_WAIT_SECONDS, SerpQueries
from .product import ProductError, ProductStore


def handle(handler, method):
    parsed = urlparse(handler.path)
    path = parsed.path
    feature = {'/v1/google/paa': 'paa', '/v1/google/aio/citations': 'aio_citations',
               '/v1/google/autocomplete': 'autocomplete'}.get(path)
    values = parse_qs(parsed.query, keep_blank_values=True)
    saved_series = path == '/v1/google/trends/series' and bool(set(values) & {'job_id', 'request_id'})
    if not path.startswith('/v1/google/serp/') and feature is None and not saved_series:
        return False
    started = time.monotonic()
    try:
        from .product_http import body, secure

        if os.getenv('SEARCHFLOW_PRODUCT_ENABLED') != 'true':
            raise ProductError('product_disabled', '产品模块尚未启用', 503)
        if not secure(handler):
            raise ProductError('https_required', '请通过 HTTPS 使用客户密钥', 403)
        if parsed.query and feature is None and not saved_series:
            raise ProductError('invalid_parameter', 'SERP 接口不接受 URL 查询参数')
        store = ProductStore(handler.config.database_url)
        authorization = handler.headers.get('Authorization', '')
        account = store.authenticate(authorization[7:] if authorization.startswith('Bearer ') else '')
        queries = SerpQueries(store)
        if saved_series:
            from .customer_data import CustomerDataStore
            from .google_search_module_views import trends_series_view
            if method != 'GET' or len(values) != 1 or set(values) - {'job_id', 'request_id'} or any(
                    len(value) != 1 for value in values.values()):
                raise ProductError('invalid_parameter', '请使用 GET 并传入唯一 job_id 或 request_id')
            data = CustomerDataStore(store, account['id'])
            if 'job_id' in values:
                job_id = values['job_id'][0]
                job = store.job(account['id'], job_id)
                if job['status'] != 'succeeded':
                    result = dict(job_id=job_id, status=job['status'], result_ready=False,
                                  error_code=job['error_code'], poll_url='/v1/jobs/' + job_id + '/status')
                    status = 202 if job['status'] in ('queued', 'running') else 200
                    handler.send_json(result, status)
                    return True
                record = data.job_data(job_id)
            else:
                record = data.request(values['request_id'][0])
            if record.get('source') != 'google_trends':
                raise ProductError('source_mismatch', '此记录不是 Google Trends 时序', 409)
            result = dict(result_ready=True, feature=trends_series_view(record),
                          provenance=record.get('provenance'), readback_verified=record.get('readback_verified', False))
            status = 200
        elif feature is not None:
            from .google_serp_features import feature_view
            if method != 'GET' or set(values) != {'run_id'} or len(values['run_id']) != 1:
                raise ProductError('invalid_parameter', '请使用 GET 并传入唯一 run_id')
            if feature == 'autocomplete':
                result, status = queries.autocomplete_status(account['id'], values['run_id'][0])
            else:
                result, status = queries.status(account['id'], values['run_id'][0])
            if result['result_ready'] and feature != 'autocomplete':
                record = result.pop('result')
                result['feature'] = feature_view(record, feature)
        elif method == 'GET' and path == '/v1/google/serp/openapi.json':
            from .google_serp_schema import openapi
            result, status = openapi(), 200
        elif method == 'POST' and path == '/v1/google/serp/query':
            run_id, reused = queries.submit(account, body(handler, reject_duplicates=True),
                                            handler.headers.get('Idempotency-Key'), handler.config)
            result, status = queries.wait(account['id'], run_id, deadline=started + SYNC_WAIT_SECONDS)
            result['reused'] = reused
        elif method == 'POST' and path == '/v1/google/serp/batch':
            result = queries.batch(account, body(handler, reject_duplicates=True),
                                   handler.headers.get('Idempotency-Key'), handler.config)
            result['poll_url'] = '/v1/google/serp/batches/' + result['batch_id']
            status = 202
        elif method == 'GET' and (match := re.fullmatch(r'/v1/google/serp/batches/([0-9a-f-]{36})', path)):
            result, status = queries.batch_status(account['id'], match[1]), 200
        elif method == 'GET' and (match := re.fullmatch(r'/v1/google/serp/([0-9a-f-]{36})', path)):
            result, status = queries.status(account['id'], match[1])
        else:
            raise ProductError('not_found', 'SERP 接口不存在或请求方法无效', 404)
        handler.send_json(result, status)
    except ProductError as error:
        handler.send_json(dict(code=error.code, error=str(error)), error.status)
    return True
