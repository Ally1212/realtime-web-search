"""Dedicated Maps Collector credentials and capability registration."""
import json
import threading
import requests
from .google_whale_readback import WhaleReadbackClient
from .middle_maps_contract import CAPABILITIES, MAPS_MESSAGE_BUDGET
from .middle_ingest import (
    check_bulk_admission, collector_response, confirmed_receipt, read_live_receipts, record_ingest_backpressure,
    task_conflict,
)
from .middle_retry import retry_after_seconds
from .product import ProductError


class MapsCollector:
    def __init__(self, base_url, collector_key, *, agent_id='', session=None, max_concurrency=1, load=None,
                 supported_task_types=('live_query',), manage_agent=True):
        self.base_url = WhaleReadbackClient(base_url, collector_key).base_url
        self._key = collector_key
        from .middle_ingest_guard import IngestGuard
        self._ingest_guard = IngestGuard()
        self.agent_id = agent_id
        self._session = session
        self._sessions = threading.local()
        self.max_concurrency = max_concurrency
        self.load = load
        self.manage_agent = manage_agent
        if not supported_task_types or set(supported_task_types) - {'live_query', 'keyword_search'}:
            raise ValueError('Unsupported Maps collector task types')
        self.supported_task_types = tuple(dict.fromkeys(supported_task_types))

    @property
    def session(self):
        if self._session is not None:
            return self._session
        if not hasattr(self._sessions, 'session'):
            self._sessions.session = requests.Session()
        return self._sessions.session

    def post(self, path, payload, *, realtime=False, ingest_class=None, before_submit=None):
        if not path.startswith('/v1/') or '..' in path or '?' in path:
            raise ProductError('invalid_parameter', '中台采集接口路径无效')
        headers = {'Authorization': 'Bearer ' + self._key, 'Accept': 'application/json'}
        if ingest_class not in (None, 'normal', 'realtime'):
            raise ValueError('Unsupported Maps ingest class')
        if realtime or ingest_class is not None:
            headers['X-Ingest-Class'] = 'realtime' if realtime else ingest_class
        if path == '/v1/documents/bulk':
            self.preflight_ingest(payload, ingest_class='realtime' if realtime else ingest_class or 'normal')
            if before_submit is not None:
                before_submit()
        try:
            response = self.session.post(self.base_url + path, json=payload, headers=headers,
                                         timeout=20, allow_redirects=False)
        except requests.RequestException:
            raise ProductError('middle_transport_unknown', '中台采集请求结果未知，保留原事件等待核验', 503) from None
        if path == '/v1/documents/bulk':
            record_ingest_backpressure(self, 'realtime' if realtime else ingest_class or 'normal', response)
        if response.status_code in (401, 403):
            raise ProductError('middle_entitlement_denied', '地图采集端未获授权', 503)
        if path == '/v1/documents/bulk' and response.status_code in (400, 422):
            error = ProductError('middle_ingest_rejected', '中台拒绝地图入库批次', 502)
            error.status_code = response.status_code
            raise error
        if response.status_code == 429:
            error = ProductError('middle_rate_limited', '地图采集端请求限流', 429)
            error.retry_after = max(1, retry_after_seconds(response.headers.get('Retry-After'), default=5))
            raise error
        if response.status_code not in (200, 201, 202):
            error = ProductError('middle_collector_failed', '地图采集端请求未成功', 503)
            if response.status_code == 409:
                raise task_conflict(response, error)
            error.status_code = response.status_code
            if response.status_code == 503:
                from .middle_ingest import retry_delay
                error.retry_after = retry_delay(1, response.headers.get('Retry-After'), minimum=5)
            raise error
        return collector_response(path, response)

    def preflight_ingest(self, messages, *, ingest_class):
        self._ingest_guard.check(self.session, self.base_url, self._key, messages, ingest_class)

    def register(self):
        if not self.manage_agent:
            raise ValueError('Maps transport uses the shared collector registration')
        expected_agent = None
        if 'keyword_search' in self.supported_task_types:
            try:
                response = self.session.get(self.base_url + '/v1/collectors/me',
                    headers={'Authorization': 'Bearer ' + self._key}, timeout=20, allow_redirects=False)
            except requests.RequestException:
                raise ProductError('middle_transport_unknown', '无法核验地图采集端授权', 503) from None
            try:
                scope = response.json() if response.status_code == 200 else {}
            except ValueError:
                scope = {}
            required = dict(allowed_platforms={'google_maps'}, allowed_dataset_ids={'google_maps_raw'},
                            allowed_task_types=set(self.supported_task_types))
            if (not isinstance(scope, dict) or any(not isinstance(scope.get(field), list)
                    or not values.issubset(value for value in scope[field] if isinstance(value, str))
                    for field, values in required.items())
                    or not isinstance(scope.get('agent_id'), str) or not scope['agent_id']
                    or self.agent_id and scope['agent_id'] != self.agent_id):
                raise ProductError('middle_entitlement_denied', '地图采集端未获订阅授权', 503)
            expected_agent = scope['agent_id']
        data = self.post('/v1/collectors/register', dict(name='SearchFlow Maps Collector',
            agent_type='google_maps', runtime='python', version='maps-place-1',
            supported_platforms=['google_maps'], supported_task_types=list(self.supported_task_types),
            declared_capabilities=CAPABILITIES, max_concurrency=self.max_concurrency,
            current_load=self.load() if self.load is not None else 0,
            metadata=dict(mode='maps_place_snapshot', datasets=['google_maps_raw'], body=False)))
        if not isinstance(data, dict):
            raise ProductError('middle_invalid_response', '地图采集器注册响应无效', 503)
        ident = data.get('agent_id') or (data.get('agent') or {}).get('id') or (data.get('data') or {}).get('agent_id')
        if not isinstance(ident, str) or not ident or any(c in ident for c in '/?#'):
            raise ProductError('middle_invalid_response', '地图采集器注册缺少身份', 503)
        if expected_agent and ident != expected_agent:
            raise ProductError('middle_invalid_response', '地图采集器身份与授权不一致', 503)
        self.agent_id = ident

    def heartbeat(self, load):
        if not self.manage_agent:
            return None
        if self.load is not None:
            load = self.load()
        return self.post('/v1/collectors/heartbeat', dict(agent_id=self.agent_id, current_load=load))

    def upload_realtime(self, messages, *, before_submit=None):
        data = self.post('/v1/documents/bulk', messages, realtime=True, before_submit=before_submit)
        check_bulk_admission(messages, data)
        # Bulk acceptance is not persistence. The phase runner polls receipts.
        return data


def persist_places(collector, messages, *, allow_submit=True, before_submit=None, state=None, save=None):
    """Submit unknown events in bounded batches and return only fixed receipts."""
    if not messages:
        return []
    if state is None:
        state = dict(messages=messages)
    try:
        receipts = read_live_receipts(collector, state, 100, save or (lambda: None))
    except ProductError:
        raise
    except ValueError as exc:
        raise ProductError('maps_invalid_receipts', '地点入库回执与本次提交不一致', 502) from exc
    if any(r['status'] == 'failed' for r in receipts):
        raise ProductError('maps_persistence_failed', '地图地点中台入库失败', 502)
    batch, size = [], 2
    for message, receipt in zip(messages, receipts, strict=True):
        if receipt['status'] != 'unknown':
            continue
        length = len(json.dumps(message).encode()) + (2 if batch else 0)
        if not batch and size + length > MAPS_MESSAGE_BUDGET:
            raise ProductError('maps_snapshot_too_large', '单个地图地点超过中台上传限制', 502)
        if len(batch) == 25 or size + length > MAPS_MESSAGE_BUDGET:
            break
        batch.append(message)
        size += length
    while batch and allow_submit:
        try:
            collector.upload_realtime(batch, before_submit=before_submit)
            break
        except ProductError as error:
            if getattr(error, 'status_code', None) != 413:
                raise
            if len(batch) == 1:
                raise ProductError('maps_snapshot_too_large', '中台拒绝单个地图地点的上传大小', 502) from None
            batch = batch[:len(batch) // 2]
    if any(r['status'] not in ('accepted', 'duplicate') for r in receipts):
        return None
    if (not all(map(confirmed_receipt, receipts))
            or len({r['document_id'] for r in receipts}) != len(messages)):
        raise ProductError('maps_invalid_receipts', '每个地图地点必须对应独立文档和固定版本', 502)
    return receipts
