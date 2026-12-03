"""Marsyoo Maps conditions contract (platform reply 2026-11-12)."""
import base64
import gzip
import hashlib
import io
import json
import math
import zlib
from copy import deepcopy
from .product import ProductError
from .google_data import digest
from .maps_provider import FAST_MAX_PLACES, prepare

CAPABILITIES = ['identity', 'title', 'condition:location', 'condition:category']
MAPS_DEEP_DEADLINE_SECONDS = 900
COMPACT_SNAPSHOT_SCHEMA = 'searchflow-maps-query-3'
PLACE_SNAPSHOT_SCHEMA = 'searchflow-maps-place-1'
MAPS_MESSAGE_BUDGET = 900_000
MAX_RAW_RESPONSE_BYTES = 16 * 1024 * 1024
MAPS_SNAPSHOT_SCHEMAS = ('searchflow-maps-query-1', 'searchflow-maps-query-2', COMPACT_SNAPSHOT_SCHEMA)


def maps_request(parameters):
    from .maps_provider import CITIES
    max_items = parameters.get('max_places', FAST_MAX_PLACES)
    deadline = MAPS_DEEP_DEADLINE_SECONDS if max_items > FAST_MAX_PLACES else 300
    if not parameters.get('location') and parameters.get('city') not in CITIES:
        # Resolve only in the single Maps Collector, not in every API process.
        if parameters['mode']!='text':
            raise ProductError('maps_location_required','附近类型搜索请指定已知城市或坐标；文字查询可直接包含城市',400)
        query=parameters['query'] + (' in '+parameters['city'] if parameters.get('city') else '')
        return dict(dataset_id='google_maps_raw', resource_kind='content', source_platforms=['google_maps'],
            query=query, language=parameters['language'], region=parameters['region'],
            max_items=max_items, deadline_seconds=deadline, conditions=[])
    p = prepare(parameters)
    location = p['location']
    for key, bound in (('lat', 90), ('lng', 180)):
        value = location.get(key)
        if type(value) not in (int, float) or not math.isfinite(value) or abs(value) > bound:
            raise ProductError('invalid_parameter', '地图坐标无效')
    radius = p['radius_m']
    if type(radius) is not int or not 1 <= radius <= 50000:
        raise ProductError('invalid_parameter', '地图半径无效')
    if p['mode'] not in ('text', 'nearby') or p['language'] not in ('en', 'zh'):
        raise ProductError('invalid_parameter', '地图模式或语言无效')
    if not isinstance(p['query'], str) or not 1 <= len(p['query']) <= 300:
        raise ProductError('invalid_query', '地图关键词无效')
    conditions = [dict(fact_type='location', name='search_area', op='within',
                       value=dict(lat=location['lat'], lng=location['lng'], radius_m=radius))]
    if p['mode'] == 'nearby':
        conditions.append(dict(fact_type='category', name='included_type', op='eq', value=p['included_type']))
    return dict(dataset_id='google_maps_raw', resource_kind='content',
                source_platforms=['google_maps'], query=p['query'], language=p['language'],
                region=p['region'], max_items=max_items, deadline_seconds=deadline, conditions=conditions)


def verify_snapshot(snapshot, *, version_id, expected_payload, expected_hash):
    """Verify the fixed version and its original producer hash before delivery."""
    if (isinstance(snapshot, dict) and snapshot.get('version_id') == version_id
            and snapshot.get('payload_hash') == expected_hash
            and digest(expected_payload) == expected_hash.removeprefix('sha256:')):
        payload = snapshot.get('platform_payload')
        if digest(payload) == expected_hash.removeprefix('sha256:'):
            return deepcopy(payload)
        if (isinstance(expected_payload, dict)
                and expected_payload.get('schema_version') in (*MAPS_SNAPSHOT_SCHEMAS, PLACE_SNAPSHOT_SCHEMA)
                and _same_json_numbers(payload, expected_payload)):
            # Deliver the hash-verified producer representation for deterministic
            # decompression, re-normalization and website exports.
            return deepcopy(expected_payload)
    raise ProductError('middle_snapshot_mismatch', '中台固定版本快照与本次查询不一致', 502)


def _same_json_numbers(left, right):
    if type(left) is not type(right):
        return type(left) in (int, float) and type(right) in (int, float) and left == right
    if isinstance(left, dict):
        return left.keys() == right.keys() and all(_same_json_numbers(v, right[k]) for k, v in left.items())
    if isinstance(left, list):
        return len(left) == len(right) and all(_same_json_numbers(a, b) for a, b in zip(left, right))
    return left == right


def _raw_json(raw):
    return json.dumps(raw, ensure_ascii=False, sort_keys=True).encode()


def _place_summary(place):
    return {key: value for key, value in place.items() if key != 'source_fields'}


def _normalize_snapshot_places(raw, conditions, recorded, *, compact=False):
    from .maps_provider import normalize

    legacy = bool(recorded) and all('source_identity' not in place and 'maps_url_kind' not in place
                                    for place in recorded)
    expected = digest(recorded)
    for identity_from_url in (False,) if legacy else (True, False):
        places = normalize(raw, conditions, legacy_identity=legacy, identity_from_url=identity_from_url)
        projection = [_place_summary(place) for place in places] if compact else places
        if digest(projection) == expected:
            return places
    return None


def _unpack_raw(encoded, source_hash):
    if not isinstance(encoded, str) or len(encoded) > MAPS_MESSAGE_BUDGET:
        raise ValueError()
    compressed = base64.b64decode(encoded, validate=True)
    with gzip.GzipFile(fileobj=io.BytesIO(compressed)) as stream:
        raw_bytes = stream.read(MAX_RAW_RESPONSE_BYTES + 1)
    if len(raw_bytes) > MAX_RAW_RESPONSE_BYTES or hashlib.sha256(raw_bytes).hexdigest() != source_hash:
        raise ValueError()
    return json.loads(raw_bytes)


def snapshot_places(payload):
    """Restore full, scope-checked place records after immutable readback."""
    if payload.get('schema_version') != COMPACT_SNAPSHOT_SCHEMA:
        return payload['places']
    try:
        raw = _unpack_raw(payload['raw_response_gzip_base64'], payload['source_response_hash'])
        places = _normalize_snapshot_places(raw, payload['query_conditions'], payload['places'], compact=True)
        if places is None:
            raise ValueError()
    except (KeyError, TypeError, ValueError, OSError, EOFError, zlib.error):
        raise ProductError('middle_snapshot_mismatch', '压缩地图快照校验失败', 502) from None
    return places


def snapshot_place(payload):
    place = payload['place']
    if 'source_fields_gzip_base64' not in payload:
        return place
    try:
        raw = _unpack_raw(payload['source_fields_gzip_base64'], payload['source_fields_sha256'])
    except (KeyError, TypeError, ValueError, OSError, EOFError, zlib.error):
        raise ProductError('middle_snapshot_mismatch', '压缩地点原始字段校验失败', 502) from None
    return dict(place, source_fields=raw)


def _snapshot_identity(job_id, task_id, payload):
    from uuid import UUID
    job_id = str(UUID(str(job_id)))
    if (not isinstance(task_id, str) or not task_id.startswith('ctask_')
            or not task_id[6:].isalnum()):
        raise ProductError('invalid_parameter', '中台任务编号无效')
    if (not isinstance(payload, dict) or payload.get('schema_version') not in MAPS_SNAPSHOT_SCHEMAS
            or payload.get('job_id') != job_id or payload.get('collection_task_id') != task_id
            or not isinstance(payload.get('places'), list)
            or type(payload.get('place_count')) is not int
            or payload['place_count'] != len(payload['places'])):
        raise ProductError('invalid_parameter', '地图快照身份或计数不一致')
    observed_at = payload.get('observed_at')
    from datetime import datetime
    try:
        observed = datetime.fromisoformat(observed_at.replace('Z', '+00:00'))
        if observed.tzinfo is None:
            raise ValueError()
    except (AttributeError, TypeError, ValueError):
        raise ProductError('invalid_parameter', '地图快照缺少有效采集完成时间') from None
    return job_id, observed_at


def snapshot_message(*, job_id, task_id, payload):
    """Repack an in-flight query observation from the legacy collector."""
    job_id, observed_at = _snapshot_identity(job_id, task_id, payload)
    key = 'maps-query:' + job_id
    message = dict(schema_version='whale.ingest.v1', dataset_id='google_maps_raw',
                source=dict(source_platform='google_maps', source_name='searchflow.maps.query',
                            source_record_key=key, collection_task_id=task_id,
                            payload_hash='sha256:' + digest(payload), received_at=observed_at),
                metrics=dict(snapshot_at=observed_at, platform_metrics=dict(place_count=payload['place_count'])),
                discovery=dict(collector='searchflow.maps', acquisition_type='live_query', discovered_at=observed_at),
                content=dict(content_type='search_result', external_content_id=key,
                             title='Google Maps query ' + job_id, platform_payload=deepcopy(payload)))
    if len(json.dumps([message]).encode()) > MAPS_MESSAGE_BUDGET:
        if payload['schema_version'] != 'searchflow-maps-query-2':
            raise ProductError('maps_snapshot_too_large', '地图快照超过中台单文档大小限制', 502)
        compact = message['content']['platform_payload']
        raw = _raw_json(compact.pop('raw_response'))
        if len(raw) > MAX_RAW_RESPONSE_BYTES:
            raise ProductError('maps_snapshot_too_large', '地图原始响应超过可还原大小限制', 502)
        compact.update(schema_version=COMPACT_SNAPSHOT_SCHEMA, places=[_place_summary(p) for p in compact['places']],
                       raw_response_gzip_base64=base64.b64encode(gzip.compress(raw, mtime=0)).decode('ascii'))
        message['source']['payload_hash'] = 'sha256:' + digest(compact)
        if len(json.dumps([message]).encode()) > MAPS_MESSAGE_BUDGET:
            raise ProductError('maps_snapshot_too_large', '地图快照超过中台单文档大小限制', 502)
    return message


def place_delivery(snapshot):
    """Build one immutable query observation per stable Maps place identity."""
    context = {key: value for key, value in snapshot.items()
               if key not in ('places', 'raw_response', 'platform_metrics')}
    query_key = 'maps-query:' + snapshot['job_id']
    context.update(schema_version=PLACE_SNAPSHOT_SCHEMA, query_snapshot_key=query_key,
                   counts={**snapshot['counts'], 'document_count': snapshot['place_count']})
    observed_at = context['observed_at']
    messages = []
    for rank, place in enumerate(snapshot['places'], start=1):
        place_id = 'maps-place:' + digest(place['data_id'])
        observation_text = f"{place['name']}\nGoogle Maps observation at {observed_at}\nQuery snapshot {query_key}"
        payload = dict(context, rank=rank, place=place, platform_metrics=dict(place_count=1),
                       text_role='collector_generated_place_observation')
        message = dict(
            schema_version='whale.ingest.v1', dataset_id='google_maps_raw',
            source=dict(source_platform='google_maps', source_name='searchflow.maps.place',
                        source_record_key=query_key + ':' + place_id,
                        collection_task_id=context['collection_task_id'],
                        payload_hash='sha256:' + digest(payload), received_at=observed_at),
            metrics=dict(snapshot_at=observed_at, platform_metrics=dict(place_count=1)),
            discovery=dict(collector='searchflow.maps', acquisition_type='live_query',
                           discovered_at=observed_at),
            content=dict(content_type='search_result', external_content_id=place_id,
                         title=place['name'], source_url=place['google_maps_uri'],
                         body_text=observation_text, body_format='plain',
                         platform_payload=payload))
        if len(json.dumps([message]).encode()) > MAPS_MESSAGE_BUDGET:
            raw = _raw_json(place['source_fields'])
            if len(raw) > MAX_RAW_RESPONSE_BYTES:
                raise ProductError('maps_snapshot_too_large', '单个地图地点超过可还原大小限制', 502)
            payload.update(place=_place_summary(place), source_fields_sha256=hashlib.sha256(raw).hexdigest(),
                           source_fields_gzip_base64=base64.b64encode(gzip.compress(raw, mtime=0)).decode('ascii'))
            message['source']['payload_hash'] = 'sha256:' + digest(payload)
            if len(json.dumps([message]).encode()) > MAPS_MESSAGE_BUDGET:
                raise ProductError('maps_snapshot_too_large', '单个地图地点超过中台载荷限制', 502)
        messages.append(message)
    return context, messages


def bound_maps_parameters(parameters, state):
    """Keep the platform limit for requests bound before per-place delivery."""
    if parameters.get('max_places') is None and state.get('platform_max_items') == 1:
        return dict(parameters, max_places=1)
    return parameters


def task_parameters(task, *, query_id, task_id, expected_parameters):
    """Authorize and translate a claimed task; never execute another app's job."""
    from .google_local_jobs import parameters
    expected = maps_request(parameters(expected_parameters))
    if (not isinstance(task, dict) or task.get('id') != task_id
            or task.get('task_type') != 'live_query'
            or task.get('dataset_id') != 'google_maps_raw'
            or task.get('source_platform') != 'google_maps'
            or set(task.get('required_capabilities') or []) - set(CAPABILITIES)):
        raise ProductError('middle_claim_mismatch', '地图任务身份或能力不匹配', 503)
    payload = task.get('payload')
    if not isinstance(payload, dict) or payload.get('live_query_id') != query_id:
        raise ProductError('middle_claim_mismatch', '地图任务查询编号不匹配', 503)
    if type(payload.get('max_items')) is not int or payload['max_items'] != expected['max_items']:
        raise ProductError('middle_maps_limit_mismatch', '中台授权的地图数量与本次请求不一致', 503)
    for name in ('query', 'language', 'region', 'conditions'):
        if digest((payload.get(name) or []) if name=='conditions' else payload.get(name)) != digest(expected[name]):
            raise ProductError('middle_conditions_mismatch', '地图任务条件未完整透传', 503)
    if not expected['conditions']:
        return parameters(dict(mode='text',query=expected['query'],region=expected['region'],language=expected['language'],max_places=expected['max_items']))
    location = expected['conditions'][0]['value']
    mode = 'nearby' if len(expected['conditions']) == 2 else 'text'
    translated=dict(mode=mode, query=expected['query'], region=expected['region'],
                           language=expected['language'], location={k:location[k] for k in ('lat','lng')},
                           radius_m=location['radius_m'], max_places=expected['max_items'],
                           included_type=expected['conditions'][1]['value'] if mode == 'nearby' else '')
    return parameters(translated)


def query_snapshot(*, job_id, query_id, task_id, parameters, result, observed_at):
    """Preserve provider raw objects and every delivered field before upload."""
    from .google_local_jobs import parameters as validate
    p = prepare(validate(parameters))
    raw, places = result.get('raw_response'), result.get('places')
    if not isinstance(raw, list) or not isinstance(places, list):
        raise ProductError('maps_invalid_response', '地图结果缺少原始响应', 502)
    source_hash = hashlib.sha256(_raw_json(raw)).hexdigest()
    if result.get('response_hash') != source_hash:
        raise ProductError('maps_invalid_response', '地图原始响应摘要不一致', 502)
    # Recompute from raw: a normalized result must not silently lose fields.
    if _normalize_snapshot_places(raw, p, places) is None:
        raise ProductError('maps_invalid_response', '地图原始响应与商家列表不一致', 502)
    requested_count = p.get('max_places', FAST_MAX_PLACES)
    coverage=result.get('coverage') or dict(requested_count=requested_count,returned_count=len(places),
        raw_occurrence_count=len(raw),unique_entity_count=len(places),duplicate_occurrence_count=0,
        provider_depth=1,provider_mode='fast',truncated=False,stop_reason='provider_response_ended',
        coverage_complete=False,coverage_status='not_independently_verified')
    if (not isinstance(coverage,dict) or coverage.get('returned_count')!=len(places)
            or coverage.get('raw_occurrence_count')!=len(raw)
            or coverage.get('requested_count')!=requested_count):
        raise ProductError('maps_invalid_response','地图覆盖证明与结果不一致',502)
    payload = dict(schema_version='searchflow-maps-query-2', job_id=str(job_id),
                   live_query_id=query_id, collection_task_id=task_id, observed_at=observed_at,
                   query_conditions=p, counts=dict(document_count=1, business_entity_count=len(places),
                       business_entity_unit='places'),
                   spatial_scope=dict(requested_location=deepcopy(p.get('location')),
                       requested_radius_m=p.get('radius_m'),
                       distance_filter_verified=True, distance_verification_basis='raw_coordinates_haversine_radius_check',
                       category_relevance_verified=False),
                   provider=dict(name=result['provider'], version=result['provider_version'], mode=coverage['provider_mode'], depth=coverage['provider_depth']),
                   collection_coverage=deepcopy(coverage), ordering=result['ordering'], place_count=len(places), platform_metrics=dict(place_count=len(places)), places=deepcopy(places),
                   raw_response=deepcopy(raw), source_response_hash=result['response_hash'])
    _snapshot_identity(job_id, task_id, payload)
    return payload
