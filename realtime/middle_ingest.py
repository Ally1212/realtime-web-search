"""Shared middle-platform ingestion protocol; no legacy queue or worker."""
from __future__ import annotations
import hashlib
import json
import logging
import random
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID
import requests
from .product import ProductError
from .middle_retry import retry_after_seconds
from .serp_fields import normalize_serp_url, public_serp_url, result_items
from .serp_console import options, NEWS_LOCALES
TASK_TYPES = ('live_query', 'keyword_search')
LOG = logging.getLogger(__name__)
LINK_EVENT_IDENTITY_VERSION = 'serp-link-observation-2'

def retry_delay(attempts, retry_after=None, *, minimum=0, now=None):
    delay = max(minimum, min(3600, 2 ** min(max(0, attempts), 10)),
                retry_after_seconds(retry_after, now=now))
    return delay + random.uniform(0, min(30, delay * .1))


def task_conflict(response, error=None):
    """Expose only documented task conflict codes, never opaque response text."""
    if error is None:
        error = RuntimeError('Whale HTTP 409')
    error.status_code = 409
    error.whale_retry_after = response.headers.get('Retry-After')
    error.whale_code = ''
    error.whale_conflict_code = ''
    try:
        body = response.json()
    except ValueError:
        return error
    if isinstance(body, dict):
        detail = body.get('error')
        for code in (body.get('code'), detail.get('code') if isinstance(detail, dict) else detail):
            if (isinstance(code, str) and 1 <= len(code) <= 80
                    and code.isascii() and code.replace('_', '').isalnum() and code.lower() == code):
                error.whale_conflict_code = code
            if code in ('live_results_pending', 'live_results_evidence_invalid', 'task_lease_lost'):
                error.whale_code = code
                break
    return error


def collector_response(path, response):
    try:
        data = response.json()
    except ValueError:
        data = None
    if path.startswith('/v1/collection/tasks/') and path.endswith(('/heartbeat', '/complete', '/fail')):
        _, task_id, action = path.rsplit('/', 2)
        valid = response.status_code == 200 and isinstance(data, dict)
        if valid and action == 'heartbeat':
            valid = (data.get('task_id') == task_id
                     and data.get('control_signal', data.get('control')) in ('none', 'pause', 'cancel', 'stop'))
        elif valid:
            task = data.get('task')
            statuses = ('succeeded',) if action == 'complete' else ('failed', 'pending')
            valid = isinstance(task, dict) and task.get('id') == task_id and task.get('status') in statuses
        if not valid:
            raise ProductError('middle_transport_unknown', '中台任务回执未确认，保留原任务等待核验', 503)
    if not isinstance(data, (dict, list)):
        raise ProductError('middle_invalid_response', '中台采集响应无效', 503)
    return data


def live_retry_pending(state, now):
    for field in ('delivery_retry_at', 'completion_retry_at'):
        if state.get(field) and datetime.fromisoformat(state[field]) > now:
            return True
        state.pop(field, None)
    return False


def defer_live_retry(state, error, now):
    status = getattr(error, 'status_code', None)
    code = getattr(error, 'whale_code', '')
    if status in (401, 403):
        raise ProductError('middle_entitlement_denied', '中台拒绝当前任务的采集授权', 503) from None
    if status == 409 and code == 'live_results_evidence_invalid':
        raise ProductError(code, '中台无法确认本次任务的固定版本证据', 502) from None
    if status == 409 and code == 'live_results_pending':
        field = 'completion_retry_at'
        hint = getattr(error, 'whale_retry_after', None)
    elif (status in (408, 429) or isinstance(status, int) and 500 <= status < 600
          or isinstance(error, (requests.Timeout, requests.ConnectionError))
          or getattr(error, 'code', '') in ('middle_rate_limited', 'middle_transport_unknown')):
        field = 'delivery_retry_at'
        hint = getattr(error, 'retry_after', None)
    else:
        return False
    delay = retry_delay(2, hint, minimum=5, now=now)
    state[field] = (now + timedelta(seconds=delay)).isoformat()
    return True


def record_ingest_backpressure(collector, ingest_class, response):
    if response.status_code in (429, 503):
        delay = retry_delay(1, response.headers.get('Retry-After'), minimum=5)
        collector._ingest_guard.defer(ingest_class, delay)


def receipt_query(row):
    payload=row['payload'];source=payload['source']
    query=dict(dataset_id=row['dataset_id'],**{k:source[k] for k in ('source_platform','source_name','source_record_key')})
    if (payload.get('dataset_id')!=row['dataset_id'] or source['source_record_key']!=row['record_key']
            or any(not isinstance(v,str) or not v for v in query.values())):
        raise ValueError('Invalid saved receipt scope')
    return query


def ingest_batches(items, size=50, max_bytes=1_000_000, *, item_payload=None):
    """Split receipts or documents so a 100-link query cannot exceed the
    platform body limit. A single oversized item is still sent alone so the
    failure is explicit instead of silently dropping it."""
    try:
        limit = int(size)
    except (TypeError, ValueError):
        limit = 50
    if limit < 1:
        limit = 50
    batch, used = [], 2
    for item in items:
        payload = item_payload(item) if item_payload else item
        try:
            weight = len(json.dumps(payload, ensure_ascii=True, default=str).encode())
        except (TypeError, ValueError):
            weight = 0
        if batch and (len(batch) >= limit or used + 2 + weight > max_bytes):
            yield batch
            batch, used = [], 2
        if batch:
            used += 2
        batch.append(item)
        used += weight
    if batch:
        yield batch


def live_receipt_batches(state, size):
    previous = state.get('receipts') or state.get('delivery_receipts') or []
    if previous and len(previous) != len(state['messages']):
        raise ValueError('Saved processing receipt count differs')
    rows = []
    for index, message in enumerate(state['messages']):
        source = message['source']
        payload = dict(dataset_id=message['dataset_id'], source=source)
        rows.append(dict(payload=payload, dataset_id=message['dataset_id'], record_key=source['source_record_key'],
                         receipt=previous[index] if previous else None))
    yield from ingest_batches(rows, min(size, 100) if type(size) is int else 50, item_payload=receipt_query)


def processing_receipts(rows, response):
    entries=response.get('receipts') if isinstance(response,dict) else None
    if not isinstance(entries,list) or len(entries)!=len(rows):raise ValueError('Incomplete processing receipt batch')
    result=[]
    for row,entry in zip(rows,entries):
        query=receipt_query(row)
        if not isinstance(entry,dict) or any(entry.get(k)!=v for k,v in query.items()):
            raise ValueError('Processing receipt scope differs')
        if entry.get('status') not in ('unknown','pending','queued','retrying','failed','accepted','duplicate'):
            raise ValueError('Unknown processing receipt status')
        previous=row.get('receipt') or {}
        if any(k in entry and (not isinstance(entry[k],str) or len(entry[k])>256)
               for k in ('receipt_id','document_id','version_id','persisted_at')):
            raise ValueError('Invalid processing receipt identity fields')
        if previous.get('status') in ('accepted', 'duplicate'):
            if entry['status'] not in ('accepted', 'duplicate') or any(
                    previous.get(field) and previous[field] != entry.get(field)
                    for field in (*query, 'document_id', 'version_id')):
                raise ValueError('Processing receipt version identity differs')
        # Do not persist arbitrary response fields or error text.
        result.append({k:entry[k] for k in (*query,'status','receipt_id','document_id','version_id','persisted_at') if k in entry})
    return result


def confirmed_receipt(receipt):
    return (receipt.get('status') in ('accepted', 'duplicate')
            and all(isinstance(receipt.get(field), str) and receipt[field].strip()
                    for field in ('document_id', 'version_id')))


def read_live_receipts(collector, state, size, save):
    """Checkpoint confirmed events separately until every message has a fixed version."""
    receipts = []
    count = len(state['messages'])
    previous = state.get('delivery_receipts') or [None] * count
    for chunk in live_receipt_batches(state, size):
        response = collector.post('/v1/ingest/receipts', [receipt_query(row) for row in chunk])
        entries = processing_receipts(chunk, response)
        offset = len(receipts)
        receipts.extend(entries)
        if state.get('receipts'):
            continue
        if len(receipts) == count and all(map(confirmed_receipt, receipts)):
            state.pop('delivery_receipts', None)
            continue
        fixed = [entry if confirmed_receipt(entry) else None for entry in entries]
        if fixed != previous[offset:len(receipts)]:
            previous[offset:len(receipts)] = fixed
            state['delivery_receipts'] = previous
            save()
    return receipts


def live_upload_batch(state, receipts):
    messages = state['messages']
    if 'image_partial' in state:
        from .image_delivery import image_upload_batch
        return image_upload_batch(messages, receipts)
    return [message for message, receipt in zip(messages, receipts, strict=True)
            if receipt['status'] == 'unknown']


def check_bulk_admission(messages, results):
    if not isinstance(results, list) or len(results) != len(messages):
        raise ProductError('middle_invalid_response', '中台批量入库回执数量不匹配', 502)
    for result in results:
        status = result.get('receipt_status', result.get('status')) if isinstance(result, dict) else None
        if status == 'rejected':
            raise ProductError('middle_ingest_rejected', '中台拒绝批次中的记录', 503)
        if status not in ('queued', 'accepted', 'duplicate'):
            raise ProductError('middle_invalid_response', '中台批量入库回执状态无效', 502)


def upload_live_messages(collector, config, messages, *, before_submit=None):
    def submit(chunk):
        if len(chunk) == 1 and len(json.dumps(chunk, default=str).encode()) > 1_000_000:
            raise ProductError('middle_ingest_rejected', '单条网页观察超出中台上传限制', 503)
        try:
            collector.preflight_ingest(chunk, ingest_class='realtime')
        except ProductError as error:
            if getattr(error, 'status_code', None) != 413 or len(chunk) < 2:
                raise
        else:
            if before_submit is not None:
                before_submit()
            response = collector.session.post(collector.base_url + '/v1/documents/bulk',
                json=chunk, headers={'Authorization': 'Bearer ' + config.whale_collector_api_key,
                                     'X-Ingest-Class': 'realtime'}, timeout=20, allow_redirects=False)
            status = response.status_code
            if status in (200, 202):
                try:
                    results = response.json()
                except ValueError:
                    raise ProductError('middle_invalid_response', '中台批量入库响应无效', 502) from None
                check_bulk_admission(chunk, results)
                return
            if status in (401, 403):
                raise ProductError('middle_entitlement_denied', '中台拒绝当前任务的采集授权', 503)
            if status in (400, 422) or status == 413 and len(chunk) == 1:
                raise ProductError('middle_ingest_rejected', '中台拒绝入库，请检查任务契约与上传大小', 503)
            if status != 413:
                record_ingest_backpressure(collector, 'realtime', response)
                error = ProductError('middle_ingest_' + str(status), '中台入库尚未确认', 503)
                error.status_code = status
                error.retry_after = response.headers.get('Retry-After')
                raise error
        middle = len(chunk) // 2
        submit(chunk[:middle])
        submit(chunk[middle:])

    for chunk in ingest_batches(messages, getattr(config, 'whale_ingest_batch_size', 50)):
        submit(chunk)


def canonical_hash(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, default=str,
                                     separators=(',', ':')).encode()).hexdigest()


def collector_capabilities(platform):
    if platform == 'google_maps':
        from .middle_maps_contract import CAPABILITIES
        return list(CAPABILITIES)
    from .image_collection_config import image_collection_enabled
    images = platform == 'google_images' or platform == 'google_web' and image_collection_enabled()
    return ['identity', 'title', 'assets', 'condition:other'] if images else ['identity', 'title', 'condition:other'] if platform == 'google_trends' else ['identity', 'title']


def link_message(row, item, config, platform_task_id=None, *, search_snapshot=False):
    """A search observation with optional image assets; never invent article body."""
    url = (item.get('image_url') or item.get('link') or '') if row['source'] == 'google_images' else normalize_serp_url(item.get('normalized_link') or item.get('link') or '')
    if not public_serp_url(url):
        raise ValueError('结果链接不是有效公开 HTTP 地址')
    digest = hashlib.sha256(url.encode()).hexdigest()
    received = row['completed_at'].isoformat() if hasattr(row['completed_at'], 'isoformat') else str(row['completed_at'])
    observed = {k: v for k, v in item.items() if k != 'is_new_url'}
    metadata = dict(result=observed, query=row['query'], source=row['source'], page=row['page'],
                    request_id=str(row['request_id']), campaign_id=str(row['campaign_id']),
                    search_parameters=row['response'].get('search_parameters', {}))
    metadata['request_metadata'] = row['response'].get('search_metadata',{})
    for field in ('serp_features','search_information','pagination','module_status'):
        if field in row['response']:metadata[field]=row['response'][field]
    if row['source']=='google_trends':
        for topic in row['response'].get('trending_searches') or []:
            if any((a.get('normalized_link') or a.get('link')) == (item.get('normalized_link') or item.get('link')) for a in topic.get('articles') or []):
                metadata['trend']={k:v for k,v in topic.items() if k!='articles'};break
    # A genuine new saved request is a new observation, even with identical
    # values. Retries bind to the same run/URL/task; content is not event identity.
    # This observation may carry image assets; the bound payload retains the export.
    request_id = str(UUID(str(row['request_id'])))
    identity = dict(version=LINK_EVENT_IDENTITY_VERSION, request_id=request_id,
                    source=row['source'], page=row['page'], url_id=digest,
                    platform_task_id=platform_task_id)
    metadata['event_identity_version'] = LINK_EVENT_IDENTITY_VERSION
    content = dict(external_content_id='url:'+digest, content_type='search_result',
                   source_url=url, canonical_url=url, status='published')
    capabilities = ['identity']
    if item.get('title'):
        content['title'] = item['title']; capabilities.append('title')
    if search_snapshot and row['source'] == 'google_web':
        parts = (item.get('title'), urlsplit(url).hostname, item.get('snippet'))
        if all(isinstance(part, str) and part.strip() for part in parts):
            content.update(body_text='\n'.join(part.strip() for part in parts), body_format='plain')
            metadata['text_role'] = 'serp_title_domain_snippet'
            identity['text_role'] = metadata['text_role']
            capabilities.append('body')
    record_key = f'{config.whale_source_platform}:{LINK_EVENT_IDENTITY_VERSION}:{canonical_hash(identity)}'
    # A News date may be known; Web/Trends observation time is not publication time.
    published = item.get('date')
    if published:
        try:
            dt = datetime.fromisoformat(str(published).replace('Z', '+00:00'))
            if dt.tzinfo is not None: content['published_at'] = dt.isoformat()
        except (ValueError, TypeError): pass
    payload_hash = canonical_hash(dict(metadata=metadata, content=content, received_at=received))
    source = dict(source_platform=config.whale_source_platform, source_name=config.whale_source_name+'.serp',
                  source_record_key=record_key, payload_hash='sha256:'+payload_hash, received_at=received,
                  trace_id=str(row['request_id']))
    if platform_task_id: source['collection_task_id'] = platform_task_id
    message = dict(schema_version='whale.ingest.v1', dataset_id=config.whale_dataset_id, source=source,
                   discovery=dict(collector=config.whale_agent_id, acquisition_type='crawler',
                                  source_url=url, discovered_at=received, metadata=metadata),
                   content=content, provided_capabilities=capabilities)
    if row['source'] == 'google_images':
        asset = dict(media_type='image', role='media', url=url)
        preview = item.get('thumbnail')
        if isinstance(preview, str) and public_serp_url(preview):
            asset['preview_url'] = preview
        for field in ('width', 'height'):
            value = item.get(field)
            if type(value) is int and value > 0:
                asset[field] = value
        message['assets'] = [asset]
        capabilities.append('assets')
        source['payload_hash'] = 'sha256:' + canonical_hash(dict(
            metadata=metadata, content=content, received_at=received, assets=message['assets']))
    return record_key, message


def task_spec(task, config, *, source=None):
    """Only Consumer live queries enter the new collector path."""
    if task.get('task_type') != 'live_query' or 'live_query' not in config.whale_supported_task_types:
        raise ValueError('旧任务类型已退役，仅支持中台live_query')
    if task.get('dataset_id') != config.whale_dataset_id or task.get('source_platform') != config.whale_source_platform:
        raise ValueError('任务数据集或来源与采集器授权不匹配')
    if source is None:
        source = {'google_search':'google_web', 'google_news':'google_news', 'google_trends':'google_trends'}.get(config.whale_source_platform)
    from .middle_platform_client import SOURCE_PLATFORMS
    if SOURCE_PLATFORMS.get(source) != config.whale_source_platform:
        raise ValueError('来源与平台不匹配')
    capabilities = set(collector_capabilities(source))
    if source == 'google_web':
        capabilities.add('body')
    if set(task.get('required_capabilities') or []) - capabilities:
        raise ValueError('任务要求超出当前采集模式能力')
    from .middle_collector import live_payload
    p = live_payload(task.get('payload'), source=source)
    query = p['query']
    if not isinstance(query, str) or not 1 <= len(query.strip()) <= 300:
        raise ValueError('实时查询关键词必须为1–300字符')
    opts = dict(web_region=p['region'], web_language=p['language'])
    if source == 'google_web':
        opts['web_pages'] = p['max_pages']
    if source == 'google_news':
        locales = [locale for locale in NEWS_LOCALES if locale.split(':')[0] == p['region']
                   and (locale.endswith(':en') if p['language'] == 'en' else ':zh' in locale)]
        if not locales:
            raise ValueError('新闻来源不支持此地区和语言组合')
        opts['news_locale'] = locales[0]
    if source == 'google_trends':
        opts['trends_geo'] = p['region']
        opts['trends_mode'] = p['trends_mode']
        opts['trends_time_range'] = p['trends_time_range']
    opts = options(opts)
    opts['customer_private'] = True
    if source == 'google_web':
        opts['web_max_items'] = p['max_items']
    if source == 'google_images':
        opts['image_max_items'] = p['max_items']
    return dict(keywords=[query.strip()], sources=[source], options=opts, urls=[],
                max_items=p['max_items'], max_pages=p['max_pages'], page_size=p['page_size'],
                google_pages=p['max_pages'],
                proxy_profile=config.default_proxy_profile, max_duration_minutes=5,
                since=None, until=None, task_type='live_query')


def collector_endpoint(config):
    """Explicit endpoint migration without modifying frozen Compose or credentials."""
    path = Path('/app/state/private/whale-api-endpoint.json')
    if not path.exists():
        return config.whale_base_url.rstrip('/')
    try:
        value = json.loads(path.read_text(encoding='utf-8'))
        base = value['base_url']
        parsed = urlsplit(base)
        if (parsed.scheme != 'https' or not parsed.hostname or parsed.username or parsed.password
                or parsed.query or parsed.fragment or parsed.path not in ('', '/')):
            raise ValueError()
    except (OSError, ValueError, KeyError, TypeError):
        raise ValueError('Whale endpoint configuration is invalid') from None
    return base.rstrip('/')


class WhaleLinkClient:
    max_concurrency = 1

    def __init__(self,config,session=None, *, source=None, search_snapshots=False, additional_sources=()):
        self.source=source or config.whale_source_platform
        self.search_snapshots = search_snapshots
        self.additional_sources = tuple(dict.fromkeys(additional_sources))
        if set(self.additional_sources) - {'google_news', 'google_trends', 'google_maps'}:
            raise ValueError('Unsupported additional collector source')
        self.config=config;self.session=session or requests.Session();self.agent_id=config.whale_agent_id
        self.base_url=collector_endpoint(config)
        from .middle_ingest_guard import IngestGuard
        self._ingest_guard = IngestGuard()
        if not config.whale_collector_api_key: raise ValueError('未配置 Whale Collector Key')
    def post(self,path,payload,*,ingest_class=None):
        if path == '/v1/documents/bulk':
            self.preflight_ingest(payload, ingest_class=ingest_class or 'normal')
        headers={'Authorization':'Bearer '+self.config.whale_collector_api_key}
        if ingest_class is not None:
            headers['X-Ingest-Class']=ingest_class
        r=self.session.post(self.base_url+path,json=payload,
                            headers=headers,timeout=20,allow_redirects=False)
        if path == '/v1/documents/bulk':
            record_ingest_backpressure(self, ingest_class or 'normal', r)
        if r.status_code == 409:
            raise task_conflict(r)
        if not 200 <= r.status_code < 300:
            e=RuntimeError('Whale HTTP '+str(r.status_code));e.status_code=r.status_code
            e.retry_after=r.headers.get('Retry-After');raise e
        return collector_response(path, r)
    def preflight_ingest(self, messages, *, ingest_class):
        self._ingest_guard.check(self.session, self.base_url, self.config.whale_collector_api_key,
                                 messages, ingest_class)
    def register(self):
        if self.source == 'google_images':
            from .image_collection_config import require_image_collection
            require_image_collection()
        types=[t for t in self.config.whale_supported_task_types if t in TASK_TYPES]
        capabilities = collector_capabilities(self.source)
        if self.source in ('google_web', 'google_search') and 'keyword_search' in types:
            from .web_discovery_snapshot import observation_snapshots_enabled
            if observation_snapshots_enabled():
                capabilities.append('metrics')
        platforms = list(dict.fromkeys((self.config.whale_source_platform, *self.additional_sources)))
        for source in self.additional_sources:
            capabilities = list(dict.fromkeys((*capabilities, *collector_capabilities(source))))
        if self.search_snapshots and self.source == 'google_web' and 'body' not in capabilities:
            capabilities.append('body')
        if self.additional_sources:
            response = self.session.get(self.base_url + '/v1/collectors/me',
                headers={'Authorization': 'Bearer ' + self.config.whale_collector_api_key},
                timeout=20, allow_redirects=False)
            if response.status_code != 200:
                raise RuntimeError('Collector scope check failed with HTTP ' + str(response.status_code))
            scope = response.json()
            purpose = 'validation' if self.config.whale_dataset_id == 'validation_raw' else 'production'
            datasets = {self.config.whale_dataset_id}
            if 'google_maps' in self.additional_sources and purpose == 'production':
                datasets.add('google_maps_raw')
            if (scope.get('agent_id') != self.agent_id or scope.get('purpose') != purpose
                    or not set(platforms).issubset(scope.get('allowed_platforms') or [])
                    or not set(types).issubset(scope.get('allowed_task_types') or [])
                    or not datasets.issubset(scope.get('allowed_dataset_ids') or [])):
                raise ValueError('Existing collector credentials lack the explicit multi-source scope')
        r=self.post('/v1/collectors/register',dict(name='Google SERP Link Collector',agent_type=self.config.whale_source_platform,
           runtime='python',version='serp-1',supported_platforms=platforms,supported_task_types=types,
           declared_capabilities=capabilities,max_concurrency=self.max_concurrency,current_load=0,
           metadata={'mode':'middle_live_links','source_platform':self.config.whale_source_platform,
                     'body':'body' in capabilities}))
        agent_id = r.get('agent_id') or (r.get('data') or {}).get('agent_id') or (r.get('agent') or {}).get('id')
        if self.additional_sources and agent_id != self.agent_id:
            raise ValueError('Multi-source registration did not return the configured collector identity')
        self.agent_id=str(agent_id or self.agent_id)
        LOG.info('collector registered agent=%s platform=%s task_types=%s',
                 self.agent_id, ','.join(platforms), ','.join(types))
    def heartbeat(self,load):return self.post('/v1/collectors/heartbeat',dict(agent_id=self.agent_id,current_load=load))
    def fail(self,task_id,message,retry=True):
        return self.post('/v1/collection/tasks/'+task_id+'/fail',dict(agent_id=self.agent_id,message=message,cursor='',retry=retry))
