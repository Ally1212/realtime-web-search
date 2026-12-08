from copy import deepcopy

from .keyword_serp_snapshot import SNAPSHOT_VERSION, task_snapshot
from .middle_keyword import CURSOR_PREFIX, KeywordTask


PARTIAL_MESSAGE = '已交付确认链接；搜索页未完整，保留积压与缺页断点，不推进完整覆盖水位。'
SCAN_PROGRESS_SCHEMA = '''CREATE TABLE IF NOT EXISTS sf_web_discovery_scans (
    scope text PRIMARY KEY, cursor text NOT NULL, state text NOT NULL
)'''
RECOVERABLE_REASONS = frozenset({
    'google_http_429', 'google_captcha', 'google_timeout', 'google_transport_error',
    'google_proxy_unavailable', 'google_provider_cooling', 'google_web_circuit_open',
    'google_web_rate_wait', 'google_query_inflight', 'openserp_unavailable',
    'openserp_proxy_unavailable', 'openserp_proxy_connect', 'openserp_proxy_timeout',
})
SNAPSHOT_KEYS = (
    'web_query_version', 'web_snapshot_version', 'web_snapshot_terms', 'web_pages',
    'web_page_times', 'web_partial_pages', 'web_failures', 'web_window_coverage',
    'web_window_error', 'web_window_retry', 'web_discovery_watermark',
)


def partial_discovery_warnings(state):
    if not state.get('link_discovery') or not KeywordTask.parse(state['task']).link_discovery:
        return []
    coverage = state.get('web_window_coverage', {})
    if (state.get('web_window_error') != 'google_search_page_unconfirmed'
            or state.get('web_window_retry') is not True
            or coverage.get('snapshot_complete') is not False
            or coverage.get('unverified_observations') != 0
            or coverage.get('unresolved_targets') != 0
            or state.get('web_snapshot_version') != SNAPSHOT_VERSION):
        return []
    snapshot = task_snapshot(state)
    if not snapshot or not snapshot['missing_pages'] or snapshot['unresolved_count']:
        return []
    failures = [failure for key, failure in state.get('web_failures', {}).items()
                if key not in state['web_pages']]
    if any(failure.get('refused') or failure.get('reason') not in RECOVERABLE_REASONS
           for failure in failures):
        return []
    return sorted({'google_search_page_unconfirmed', *(failure['reason'] for failure in failures)})


def restore_discovery_snapshot(state, prior):
    if 'web_snapshot_version' in state:
        return
    for key in SNAPSHOT_KEYS:
        if key in prior:
            state[key] = deepcopy(prior[key])
    for failure in state.get('web_failures', {}).values():
        failure['claim_request_failures'] = 0


def discovery_scan_state(state):
    resumable = bool(partial_discovery_warnings(state)) or not (
        state.get('web_window_error') or state.get('window_error'))
    return dict(source_task_id=state['task']['id'], resumable=resumable,
                **{key: deepcopy(state[key]) for key in SNAPSHOT_KEYS if key in state and resumable})


def partial_checkpoint(state, task, pending):
    warnings = partial_discovery_warnings(state)
    if not warnings or not state['rows']:
        return False
    watermark = state.get('web_discovery_watermark', task.since)
    state.update(web_discovery_partial=True, web_discovery_warnings=warnings, web_discovery_watermark=watermark,
                 checkpoint=dict(version=1, cursor=CURSOR_PREFIX + task.task_id, high_watermark=watermark),
                 consumed=[], pending_items=pending)
    return True
