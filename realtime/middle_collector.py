"""Translate the Consumer live-query contract into a bounded SERP task payload."""

from datetime import datetime
import re
import time

from .product import ProductError
from .image_collection_config import image_max_items

DEADLINE_ERRORS = ('deadline_missing', 'deadline_invalid', 'deadline_exceeded')
PERSISTENCE_GRACE_SECONDS = 120


def check_claim_agent(task, agent_id):
    if task.get('leased_by') not in (None, '', agent_id):
        raise ValueError('Claim belongs to another collector agent')


def live_deadline(payload):
    if not isinstance(payload, dict) or 'deadline_at' not in payload:
        raise ProductError('deadline_missing', '中台实时任务缺少截止时间', 400)
    value = payload['deadline_at']
    if not isinstance(value, str) or not re.fullmatch(
            r'[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}'
            r'(?:\.[0-9]{1,9})?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])', value):
        raise ProductError('deadline_invalid', '中台任务截止时间必须为带时区的 RFC3339 时间', 400)
    try:
        return datetime.fromisoformat(value.replace('Z', '+00:00'))
    except ValueError:
        raise ProductError('deadline_invalid', '中台任务截止时间无效', 400) from None


def collection_deadline(payload, *, clock=None):
    deadline = live_deadline(payload)
    if deadline.timestamp() <= (time.time() if clock is None else clock):
        raise ProductError('deadline_exceeded', '中台实时任务已超过截止时间', 504)
    return deadline


def delivery_deadline(state, *, clock=None):
    current = time.time() if clock is None else clock
    deadline = live_deadline(state['task'].get('payload')).timestamp()
    submitted = state.get('ingest_started_at')
    limit = deadline
    if isinstance(submitted, (int, float)) and submitted < deadline:
        limit = min(state.get('persistence_deadline_at', deadline), deadline + PERSISTENCE_GRACE_SECONDS)
    if current >= limit:
        raise ProductError('deadline_exceeded', '中台实时任务已超过截止时间或有限回执收尾时间', 504)
    return deadline


def mark_live_submission(state, *, clock=None):
    current = time.time() if clock is None else clock
    deadline = collection_deadline(state['task']['payload'], clock=current).timestamp()
    state.setdefault('ingest_started_at', current)
    state.setdefault('persistence_deadline_at', deadline + PERSISTENCE_GRACE_SECONDS)


def image_conditions():
    return [dict(fact_type='other', name='searchflow_vertical', op='eq', value='images')]

def trends_conditions(mode='regional_hotlist', time_range='today 3-m'):
    conditions = [dict(fact_type='other', name='searchflow_trends_mode', op='eq', value=mode)]
    if mode == 'keyword':
        conditions.append(dict(fact_type='other', name='searchflow_trends_time_range', op='eq', value=time_range))
    return conditions


def live_payload(payload, *, source='google_web'):
    if source not in ('google_web', 'google_news', 'google_trends', 'google_images'):
        raise ValueError('此来源缺少中台实时采集契约')
    allowed = {'query', 'region', 'language', 'max_items', 'live_query_id',
               'resource_kind', 'url', 'external_id', 'conditions', 'deadline_at'}
    if not isinstance(payload, dict) or set(payload) - allowed:
        raise ValueError('未支持的中台实时查询参数')
    live_deadline(payload)
    conditions = payload.get('conditions')
    if conditions is None:
        conditions = []
    if not isinstance(conditions, list):
        if source == 'google_trends':
            raise ProductError('invalid_trends_conditions', '趋势条件必须为数组')
        raise ValueError('实时查询条件必须为数组')
    mode, window = 'regional_hotlist', 'today 3-m'
    if source == 'google_trends':
        if not conditions:
            mode = 'keyword'
        elif conditions != trends_conditions('regional_hotlist'):
            windows = [w for w in ('now 7-d','today 1-m','today 3-m','today 12-m','today 5-y')
                       if conditions == trends_conditions('keyword', w)]
            if not windows:
                raise ProductError('invalid_trends_conditions', '关键词趋势模式或时间范围无效')
            mode, window = 'keyword', windows[0]
    elif conditions != (image_conditions() if source == 'google_images' else []):
        raise ValueError('查询条件与采集模式不匹配')
    if payload.get('resource_kind') != 'content' or payload.get('url') or payload.get('external_id'):
        raise ValueError('Google 实时查询目前仅支持关键词 content 请求')
    live_id = payload.get('live_query_id')
    if not isinstance(live_id, str) or not live_id.startswith('lq_') or not live_id[3:].isalnum():
        raise ValueError('缺少有效中台实时查询编号')
    count = payload.get('max_items', 100 if source == 'google_web' else 10)
    if source == 'google_images':
        maximum = image_max_items()
        if type(count) is int and count > maximum:
            raise ProductError('image_max_items_exceeded', f'Google Images 实时查询最多支持 {maximum} 张')
    if type(count) is not int or not 1 <= count <= 100:
        raise ValueError('实时查询数量需要 1–100')
    return dict(query=payload.get('query'), region=payload.get('region') or 'US',
                language=payload.get('language') or 'en', sources=[source],
                trends_mode=mode, trends_time_range=window, max_items=count, max_pages=11 if source == 'google_web' else 1,
                page_size=10, max_duration_minutes=5)
