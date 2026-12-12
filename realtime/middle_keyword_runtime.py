"""Independent Marsyoo keyword collector with a durable, single-task journal."""
from __future__ import annotations

import argparse
from contextlib import closing
from dataclasses import dataclass, field
import fcntl
import json
import logging
import os
from pathlib import Path
import sqlite3
import threading
from time import monotonic, sleep, time

import requests

from .keyword_serp_snapshot import task_snapshot
from .middle_ingest import (
    WhaleLinkClient, canonical_hash, confirmed_receipt, ingest_batches, processing_receipts, receipt_query, retry_delay,
)
from .middle_keyword import (
    CURSOR_PREFIX, IDENTIFIER, PLATFORM, PLATFORMS, TASK_TYPE, VALIDATION_DATASET, KeywordTask, KeywordTaskDeferred, KeywordTaskError,
    build_message, keyword_capabilities, read_news, scan, timestamp,
)
from .product import ProductError
from .web_discovery_completion import (
    PARTIAL_MESSAGE, SCAN_PROGRESS_SCHEMA, discovery_scan_state, partial_checkpoint,
    partial_discovery_warnings, restore_discovery_snapshot,
)
from .web_discovery_delivery import verification_summary

LOG = logging.getLogger(__name__)
ADMITTED_STATUSES = ('queued', 'retrying', 'accepted', 'duplicate')
FINAL_STATUSES = ('accepted', 'duplicate')
SUBMISSION_STATUSES = ('queued', *FINAL_STATUSES, 'rejected')
AMBIGUOUS_SUBMISSION_DELAY = 30
LINK_DISCOVERY_SCHEMA = """CREATE TABLE IF NOT EXISTS sf_web_discovery_deliveries (
    scope text NOT NULL, identity text NOT NULL, task_id text NOT NULL,
    PRIMARY KEY (scope, identity)
)"""


def web_link_discovery_enabled():
    return os.environ.get('SEARCHFLOW_WEB_LINK_DISCOVERY_ENABLED') == '1'


@dataclass(frozen=True)
class Settings:
    whale_dataset_id: str
    whale_collector_api_key: str = field(repr=False)
    whale_base_url: str = 'https://www.marsyoo.com'
    whale_source_platform: str = PLATFORM
    whale_agent_id: str = ''
    consumer_key: str = field(default='', repr=False)


class LeaseLost(RuntimeError):
    pass


class Client(WhaleLinkClient):
    def __init__(self, config, session=None):
        super().__init__(config, session=session)
        self.request_lock = threading.RLock()
        from .google_whale_readback import WhaleReadbackClient
        self.readback = (WhaleReadbackClient(self.base_url, config.consumer_key)
                         if config.consumer_key else None)
        if self.base_url != config.whale_base_url:
            raise ValueError('keyword collector endpoint differs')

    def post(self, path, payload):
        with self.request_lock:
            if path == '/v1/documents/bulk':
                return super().post(path, payload, ingest_class='normal')
            return super().post(path, payload)

    def register(self):
        response = self.post('/v1/collectors/register', dict(
            name='SearchFlow Keyword Monitor', agent_type=self.config.whale_source_platform, runtime='python',
            version='keyword-monitor-3', supported_platforms=[self.config.whale_source_platform], supported_task_types=[TASK_TYPE],
            declared_capabilities=list(keyword_capabilities(self.config.whale_source_platform)), max_concurrency=1, current_load=0,
            metadata={'mode': 'keyword_monitoring'},
        ))
        agent_id = response.get('agent_id') or (response.get('agent') or {}).get('id')
        if not isinstance(agent_id, str) or not IDENTIFIER.fullmatch(agent_id):
            raise ValueError('invalid registered agent identity')
        self.agent_id = agent_id

    def preflight(self, mode):
        response = self.session.get(self.base_url + '/v1/collectors/me',
            headers={'Authorization': 'Bearer ' + self.config.whale_collector_api_key},
            timeout=20, allow_redirects=False)
        if response.status_code != 200:
            return dict(ready=False, reason='collector_scope_http_' + str(response.status_code))
        scope = response.json()
        missing = []
        for name, value in (('allowed_platforms', self.config.whale_source_platform),
                            ('allowed_task_types', TASK_TYPE),
                            ('allowed_dataset_ids', self.config.whale_dataset_id)):
            if value not in (scope.get(name) or []):
                missing.append(name)
        purpose = 'validation' if mode == 'validation' else 'production'
        if scope.get('purpose') != purpose:
            missing.append('purpose')
        if TASK_TYPE in (scope.get('allowed_task_types') or []) and set(scope['allowed_task_types']) != {TASK_TYPE}:
            missing.append('dedicated_keyword_key')
        return dict(ready=not missing, reason='scope_ready' if not missing else 'scope_not_granted',
                    missing=missing, purpose=scope.get('purpose'),
                    platform=self.config.whale_source_platform,
                    dataset=self.config.whale_dataset_id)

    def claim(self):
        response = self.post('/v1/collection/tasks/claim', dict(
            agent_id=self.agent_id, supported_platforms=[self.config.whale_source_platform], supported_dataset_ids=[self.config.whale_dataset_id],
            supported_task_types=[TASK_TYPE], declared_capabilities=list(keyword_capabilities(self.config.whale_source_platform)), limit=1,
        ))
        tasks = response.get('tasks')
        if not isinstance(tasks, list) or len(tasks) > 1:
            raise ValueError('invalid keyword claim response')
        return tasks[0] if tasks else None

    def task_post(self, task_id, action, payload=None):
        try:
            return self.post(f'/v1/collection/tasks/{task_id}/{action}', dict(payload or {}, agent_id=self.agent_id))
        except (RuntimeError, ProductError) as exc:
            if (getattr(exc, 'whale_code', '') == 'task_lease_lost'
                    or action == 'heartbeat' and getattr(exc, 'status_code', None) == 404):
                raise LeaseLost() from None
            raise

    def pulse(self, task_id):
        response = self.task_post(task_id, 'heartbeat')
        if response.get('task_id') != task_id:
            raise ValueError('keyword heartbeat task identity differs')
        if response.get('control_signal') != 'none':
            raise LeaseLost()


class Journal:
    def __init__(self, db):
        self.db = db
        db.execute("""CREATE TABLE IF NOT EXISTS keyword_tasks (
            id TEXT PRIMARY KEY, status TEXT NOT NULL, state TEXT NOT NULL
        )""")
        db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS keyword_one_lease
            ON keyword_tasks(status) WHERE status = 'active'""")
        if web_link_discovery_enabled():
            db.execute(LINK_DISCOVERY_SCHEMA)
            db.execute(SCAN_PROGRESS_SCHEMA)

    def active(self):
        row = self.db.execute("SELECT state FROM keyword_tasks WHERE status = 'active'").fetchone()
        return json.loads(row[0]) if row else None

    def get(self, task_id):
        row = self.db.execute("SELECT state FROM keyword_tasks WHERE id = ?", (task_id,)).fetchone()
        return json.loads(row[0]) if row else None

    def save(self, state, status='active'):
        with self.db:
            self.db.execute("""INSERT INTO keyword_tasks VALUES (?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET status = excluded.status, state = excluded.state
            """, (state['task']['id'], status, json.dumps(state)))

    def continuation(self, task):
        if not task.cursor:
            return set(), []
        if not task.cursor.startswith(CURSOR_PREFIX):
            raise KeywordTaskError('unsupported_keyword_cursor')
        prior_id = task.cursor.removeprefix(CURSOR_PREFIX)
        prior = self.get(prior_id) if IDENTIFIER.fullmatch(prior_id) else None
        succeeded = self.succeeded(prior_id)
        if (prior is None or prior.get('completion', {}).get('cursor') != task.cursor
                or prior.get('scope') != task.scope or not succeeded):
            raise KeywordTaskError('keyword_cursor_state_missing', retry=True)
        if 'pending_items' not in prior:
            raise KeywordTaskError('keyword_cursor_snapshot_missing', retry=True)
        pending = prior['pending_items']
        if not task.link_discovery and any(not timestamp(task.since) <= timestamp(item['date']) < timestamp(task.until)
                                            for item in pending):
            raise KeywordTaskError('keyword_cursor_window_excludes_pending')
        return set(prior['consumed']), pending

    def delivered_links(self, task, identities):
        if not identities:
            return set()
        placeholders = ','.join('?' for _ in identities)
        return {row[0] for row in self.db.execute(
            f'''SELECT identity FROM sf_web_discovery_deliveries
                WHERE scope=? AND task_id<>? AND identity IN ({placeholders})''',
            (task.scope, task.task_id, *identities))}

    def discovery_scan(self, task):
        row = self.db.execute('SELECT state FROM sf_web_discovery_scans WHERE scope=? AND cursor=?',
                              (task.scope, task.cursor)).fetchone()
        state = json.loads(row[0]) if row else None
        return state if state and state.get('resumable') and not self.succeeded(state['source_task_id']) else None

    def save_discovery_scan(self, task, state):
        with self.db:
            self.db.execute('''INSERT INTO sf_web_discovery_scans VALUES (?, ?, ?)
                ON CONFLICT(scope) DO UPDATE SET cursor=excluded.cursor, state=excluded.state''',
                            (task.scope, task.cursor, json.dumps(discovery_scan_state(state))))

    def record_links(self, task, identities):
        with self.db:
            self.db.executemany('INSERT INTO sf_web_discovery_deliveries VALUES (?, ?, ?) ON CONFLICT DO NOTHING',
                                [(task.scope, identity, task.task_id) for identity in identities])

    def succeeded(self, task_id):
        return self.db.execute("SELECT 1 FROM keyword_tasks WHERE id = ? AND status = 'succeeded'",
                               (task_id,)).fetchone() is not None


class BoundClient(Client):
    def __init__(self, collector, task, *, renew_keywords=None):
        self.collector = collector
        self.config = Settings(task['dataset_id'], '', whale_source_platform=task['source_platform'])
        self.agent_id = collector.agent_id
        self.renew_keywords = renew_keywords

    def pulse(self, task_id):
        super().pulse(task_id)
        if self.renew_keywords is not None:
            self.renew_keywords()

    def post(self, path, payload):
        if path == '/v1/documents/bulk':
            return self.collector.post(path, payload, ingest_class='normal')
        return self.collector.post(path, payload)

    def heartbeat(self, load):
        return self.collector.heartbeat(load)

    def register(self):
        raise ValueError('bound_keyword_client_reuses_existing_collector')

    def claim(self):
        raise ValueError('bound_keyword_client_uses_existing_dispatch')


class DirectJournal(Journal):
    def __init__(self, direct, state):
        self.direct, self.state = direct, state

    def active(self):
        return self.state.get('keyword')

    def get(self, task_id):
        with self.direct.base.connect() as db:
            row = db.execute('SELECT state FROM sf_middle_direct_tasks WHERE task_id=%s', (task_id,)).fetchone()
        return row['state'].get('keyword') if row else None

    def save(self, state, status='active'):
        self.state['keyword'] = state
        self.state['stage'] = 'keyword_' + status
        self.direct.save(self.state, {'active': 'running', 'succeeded': 'succeeded', 'released': 'failed'}[status])

    def succeeded(self, task_id):
        with self.direct.base.connect() as db:
            return db.execute("SELECT 1 FROM sf_middle_direct_tasks WHERE task_id=%s AND status='succeeded'",
                              (task_id,)).fetchone() is not None

    def delivered_links(self, task, identities):
        if not identities:
            return set()
        with self.direct.base.connect() as db:
            return {row['identity'] for row in db.execute(
                '''SELECT identity FROM sf_web_discovery_deliveries
                   WHERE scope=%s AND task_id<>%s AND identity=ANY(%s)''',
                (task.scope, task.task_id, list(identities)))}

    def discovery_scan(self, task):
        with self.direct.base.connect() as db:
            row = db.execute('SELECT state FROM sf_web_discovery_scans WHERE scope=%s AND cursor=%s',
                             (task.scope, task.cursor)).fetchone()
        state = json.loads(row['state']) if row else None
        return state if state and state.get('resumable') and not self.succeeded(state['source_task_id']) else None

    def save_discovery_scan(self, task, state):
        with self.direct.base.connect() as db:
            db.execute('''INSERT INTO sf_web_discovery_scans VALUES (%s, %s, %s)
                ON CONFLICT(scope) DO UPDATE SET cursor=excluded.cursor, state=excluded.state''',
                       (task.scope, task.cursor, json.dumps(discovery_scan_state(state))))

    def record_links(self, task, identities):
        if identities:
            with self.direct.base.connect() as db:
                db.execute('''INSERT INTO sf_web_discovery_deliveries(scope,identity,task_id)
                              SELECT %s, identity, %s FROM unnest(%s::text[]) AS links(identity)
                              ORDER BY identity ON CONFLICT DO NOTHING''',
                           (task.scope, task.task_id, list(identities)))


class Runner:
    def __init__(self, client, journal, fetch, *, persistence_timeout=None, wait=sleep, defer_waits=False,
                 readback=None):
        self.client = client
        self.journal = journal
        self.fetch = fetch
        self.persistence_timeout = persistence_timeout
        self.wait = wait
        self.defer_waits = defer_waits
        self.web_discovery_enabled = web_link_discovery_enabled()
        self.readback = readback if readback is not None else getattr(client, 'readback', None)

    def scope(self, task):
        if (not isinstance(task, dict) or not isinstance(task.get('id'), str)
                or not IDENTIFIER.fullmatch(task['id']) or task.get('task_type') != TASK_TYPE
                or task.get('source_platform') != self.client.config.whale_source_platform
                or task.get('dataset_id') != self.client.config.whale_dataset_id
                or task.get('leased_by') not in (None, '', self.client.agent_id)):
            raise ValueError('keyword claim is outside the configured scope')

    def start(self, task):
        self.scope(task)
        binding = {key: task.get(key) for key in (
            'id', 'task_type', 'source_platform', 'dataset_id', 'payload', 'schedule_id', 'spec_id',
            'required_capabilities',
        )}
        previous = self.journal.get(task['id'])
        if previous is not None and previous['task'] != binding:
            raise ValueError('keyword task changed after first claim')
        state = previous or {'task': binding, 'agent_id': self.client.agent_id}
        if previous is None and binding.get('source_platform') == 'google_maps':
            from .middle_maps_keyword import completion_policy
            state['maps_completion_policy'] = completion_policy()
        if state['agent_id'] != self.client.agent_id:
            raise ValueError('keyword task journal belongs to another collector')
        if (state.get('failure') or {}).get('retry') is True:
            state.pop('failure')
        state.pop('web_scan_skips', None)
        state.pop('web_scan_deadline', None)
        if (state.get('web_window_error') or state.get('window_error')) and 'rows' in state and 'checkpoint' not in state:
            state['web_replan'] = True
        self.journal.save(state)
        return state

    def plan(self, state, pulse):
        task = KeywordTask.parse(state['task'])
        if task.link_discovery and not self.web_discovery_enabled:
            raise KeywordTaskError('web_link_discovery_disabled')
        consumed, pending = self.journal.continuation(task)
        if task.link_discovery and getattr(self.fetch, 'quantity_first', False) is True:
            state['web_quantity_policy'] = True
            self.fetch.delivered_links = lambda identities: self.journal.delivered_links(task, identities)
        prior = self.journal.get(task.cursor.removeprefix(CURSOR_PREFIX)) if task.link_discovery and task.cursor else None
        resume_prior = prior and (prior.get('web_discovery_partial') or prior.get('web_quantity_policy')
                                 and prior.get('web_window_coverage', {}).get('snapshot_complete') is False)
        if task.link_discovery and pending:
            prior_id = task.cursor.removeprefix(CURSOR_PREFIX)
            prior = self.journal.get(prior_id)
            if resume_prior:
                restore_discovery_snapshot(state, prior)
            state['discovery_snapshot_task_id'] = prior.get('discovery_snapshot_task_id', prior_id)
            state['discovery_reused_snapshot'] = True
            state['web_window_coverage'] = dict(prior['web_window_coverage'])
            items = []
        else:
            progress = self.journal.discovery_scan(task) if task.link_discovery else None
            if progress:
                restore_discovery_snapshot(state, progress)
                state['web_discovery_resumed_from'] = progress['source_task_id']
            elif resume_prior:
                restore_discovery_snapshot(state, prior)
                state['web_discovery_resumed_from'] = prior['task']['id']
            items = (self.fetch.scan(task, pulse, consumed, state, self.journal.save)
                     if hasattr(self.fetch, 'scan') else scan(task, self.fetch, pulse, consumed))
        candidates = {item['identity']: item for item in pending}
        for item in items:
            candidates.setdefault(item['identity'], item)
        prior_rows = {row['identity']: row for row in state.get('rows', [])} if state.get('web_replan') else {}
        if task.link_discovery:
            for identity in (consumed | self.journal.delivered_links(task, candidates)) - prior_rows.keys():
                candidates.pop(identity)
        items = sorted(candidates.values(), key=lambda item: (timestamp(task.item_time(item)), item['identity']))
        if prior_rows.keys() - candidates.keys():
            raise KeywordTaskError('keyword_web_resume_items_missing', retry=True)
        remaining = [item for item in items if item['identity'] not in prior_rows]
        selected = [candidates[identity] for identity in prior_rows]
        slots = task.max_items - len(selected)
        selected.extend(remaining[:slots])
        pending = remaining[slots:]
        rows = []
        for item in selected:
            identity = item['identity']
            if identity in prior_rows:
                rows.append(prior_rows[identity])
                continue
            message = build_message(item, task, self.client.config.whale_dataset_id, self.client.agent_id)
            if task.link_discovery:
                from .web_discovery_snapshot import observation_snapshots_enabled, with_observation_snapshot
                if observation_snapshots_enabled():
                    message = with_observation_snapshot(message)
            if 'body' in task.required_capabilities and 'body' not in message['provided_capabilities']:
                raise KeywordTaskError('keyword_body_missing', retry=True)
            rows.append(dict(identity=identity, payload=message, dataset_id=message['dataset_id'],
                             record_key=message['source']['source_record_key'],
                             outbound_message_hash=canonical_hash(message)))
        state.update(scope=task.scope, rows=rows)
        if task.link_discovery:
            state['link_discovery'] = True
        if task.platform == 'google_maps':
            state.pop('maps_timeout_items', None)
            if state.get('window_error'):
                state['maps_partial_items'] = items
            else:
                state.pop('maps_partial_items', None)
        partial_delivery = partial_checkpoint(state, task, pending)
        if task.link_discovery:
            self.journal.save_discovery_scan(task, state)
        if not partial_delivery and not (state.get('web_window_error') or state.get('window_error')):
            cursor, watermark = '', task.until
            if pending:
                cursor = CURSOR_PREFIX + task.task_id
                if not task.link_discovery:
                    first_pending = timestamp(pending[0]['date'])
                    watermark = max((item['date'] for item in selected if timestamp(item['date']) <= first_pending),
                                    key=timestamp, default=task.since)
                    consumed.update(item['identity'] for item in selected)
            state.update(checkpoint=dict(version=1, cursor=cursor, high_watermark=watermark),
                         consumed=sorted(consumed) if pending else [], pending_items=pending)
        state.pop('web_replan', None)
        if state.get('web_quantity_policy') and not state.get('web_window_coverage', {}).get('snapshot_complete'):
            state.update(checkpoint=dict(version=1, cursor=CURSOR_PREFIX + task.task_id, high_watermark=task.since),
                         pending_items=pending, consumed=sorted(consumed))
        self.journal.save(state)

    def submit(self, state, rows, pulse):
        pulse()
        for row in rows:
            actual_hash = canonical_hash(row['payload'])
            if state.get('link_discovery') and row.setdefault('outbound_message_hash', actual_hash) != actual_hash:
                raise KeywordTaskError('keyword_discovery_outbound_message_changed')
            row['submitted'] = True
        self.journal.save(state)
        try:
            results = self.client.post('/v1/documents/bulk', [row['payload'] for row in rows])
        except (RuntimeError, ProductError) as exc:
            if getattr(exc, 'status_code', None) == 413 and len(rows) > 1:
                middle = len(rows) // 2
                self.submit(state, rows[:middle], pulse)
                self.submit(state, rows[middle:], pulse)
                return
            if getattr(exc, 'status_code', None) in (400, 413, 422):
                raise KeywordTaskError('keyword_ingest_rejected') from None
            raise
        if (not isinstance(results, list) or len(results) != len(rows)
                or any(not isinstance(result, dict)
                       or result.get('receipt_status') not in SUBMISSION_STATUSES
                       for result in results)):
            raise ValueError('invalid keyword ingest submission results')
        rejected = False
        for row, result in zip(rows, results, strict=True):
            if result['receipt_status'] == 'rejected':
                rejected = True
            else:
                row['admitted'] = True
        self.journal.save(state)
        if rejected:
            raise KeywordTaskError('keyword_ingest_rejected')

    @staticmethod
    def confirmed(row):
        return confirmed_receipt(row.get('receipt') or {})

    def poll_receipts(self, state, rows, pulse):
        for batch in ingest_batches(rows, item_payload=receipt_query):
            pulse()
            receipts = processing_receipts(batch, self.client.post(
                '/v1/ingest/receipts', [receipt_query(row) for row in batch],
            ))
            uploads = []
            for row, receipt in zip(batch, receipts, strict=True):
                status = receipt['status']
                previous = (row.get('receipt') or {}).get('status')
                if status in ADMITTED_STATUSES or previous in ADMITTED_STATUSES:
                    row['admitted'] = True
                if status == 'failed':
                    raise KeywordTaskError('keyword_ingest_failed')
                if not row.get('admitted'):
                    if status == 'unknown':
                        uploads.append(row)
                    elif status == 'pending':
                        now = time()
                        ready_at = row.setdefault('pending_retry_at', now + AMBIGUOUS_SUBMISSION_DELAY)
                        if ready_at <= now:
                            row['pending_retry_at'] = now + AMBIGUOUS_SUBMISSION_DELAY
                            uploads.append(row)
                if status != 'unknown' or not row.get('admitted'):
                    row['receipt'] = receipt
            self.journal.save(state)
            for chunk in ingest_batches(uploads, item_payload=lambda row: row['payload']):
                self.submit(state, chunk, pulse)

    def persist(self, state, pulse):
        deadline = None if self.persistence_timeout is None else monotonic() + self.persistence_timeout
        poll_delay = state.get('receipt_poll_delay', 1.5)
        attempts = 0
        next_log = monotonic() + 60
        while pending := [row for row in state['rows'] if not self.confirmed(row)]:
            try:
                self.poll_receipts(state, pending, pulse)
                attempts = 0
                delay = poll_delay
            except (RuntimeError, ProductError, requests.RequestException) as exc:
                status = getattr(exc, 'status_code', getattr(exc, 'status', None))
                if (not isinstance(exc, (requests.Timeout, requests.ConnectionError))
                        and status not in (408, 429) and not (isinstance(status, int) and 500 <= status < 600)):
                    raise
                attempts += 1
                delay = retry_delay(attempts, getattr(exc, 'retry_after', None), minimum=max(5, poll_delay))
            if all(self.confirmed(row) for row in pending):
                state.pop('receipt_poll_delay', None)
                return
            if monotonic() >= next_log:
                LOG.info('waiting for normal ingest task=%s remaining=%d admitted=%d',
                         state['task']['id'], sum(not self.confirmed(row) for row in pending),
                         sum(bool(row.get('admitted')) and not self.confirmed(row) for row in pending))
                next_log = monotonic() + 60
            if deadline is not None:
                remaining = deadline - monotonic()
                if remaining <= 0:
                    raise KeywordTaskError('keyword_ingest_unconfirmed', retry=True)
                delay = min(delay, remaining)
            if attempts == 0:
                poll_delay = min(30, max(5, poll_delay * 2))
                state['receipt_poll_delay'] = poll_delay
            if self.defer_waits:
                raise KeywordTaskDeferred(time() + delay)
            while delay > 0:
                interval = min(10, delay)
                self.wait(interval)
                delay -= interval
                pulse()

    def advance(self, state):
        task_id = state['task']['id']
        agent_heartbeat_at = monotonic()

        def pulse():
            nonlocal agent_heartbeat_at
            if monotonic() - agent_heartbeat_at >= 25:
                self.client.heartbeat(1)
                agent_heartbeat_at = monotonic()
            self.client.pulse(task_id)

        pulse()
        if (state['task'].get('source_platform') == 'google_trends'
                and getattr(self.fetch, 'platform', None) == 'google_trends'
                and 'checkpoint' in state and 'trends_coverage' not in state):
            from .middle_keyword_sources import trends_window_status
            state.update(trends_window_status())
            state.pop('checkpoint')
            state.pop('completion', None)
            self.journal.save(state)
        if 'failure' in state:
            return self.report_failure(state, pulse)
        if 'completion' not in state:
            try:
                if 'rows' not in state or state.get('web_replan'):
                    self.plan(state, pulse)
                if state.get('link_discovery') and not self.web_discovery_enabled:
                    raise KeywordTaskError('web_link_discovery_disabled')
                self.persist(state, pulse)
                if state.get('link_discovery'):
                    if any(row.get('outbound_message_hash') != canonical_hash(row['payload'])
                           for row in state['rows']):
                        raise KeywordTaskError('keyword_discovery_outbound_message_changed')
                    self.journal.record_links(KeywordTask.parse(state['task']),
                                              [row['identity'] for row in state['rows']])
                window_error = state.get('web_window_error')
                if state.get('web_quantity_policy') and state.get('web_stop_reason') != 'upstream_blocked':
                    window_error = None
                window_error = window_error or state.get('window_error')
                if window_error and not (state.get('web_discovery_partial') and state.get('rows')
                                         and partial_discovery_warnings(state)
                                         and all(self.confirmed(row) for row in state['rows'])):
                    from .middle_maps_keyword import visible_coverage_warnings
                    warnings = visible_coverage_warnings(state)
                    rows = state.get('rows', [])
                    if warnings and all(self.confirmed(row) for row in rows):
                        state['maps_visible_warnings'] = warnings
                        state['checkpoint'] = dict(version=1, cursor='',
                                                   high_watermark=state['task']['payload']['since'])
                    else:
                        retry_key = 'web_window_retry' if state.get('web_window_error') else 'window_retry'
                        raise KeywordTaskError(window_error, retry=state.get(
                            retry_key, window_error != 'google_trends_window_coverage_unconfirmed'))
            except KeywordTaskError as exc:
                state['failure'] = dict(message=str(exc), retry=exc.retry)
                if 'rows' in state or any(key in state for key in (
                        'web_snapshot_version', 'maps_coverage', 'news_window_scan', 'trends_coverage')):
                    state['failure']['result'] = self.result(state)
                if exc.http_status is not None:
                    state['failure'].setdefault('result', {})['upstream_http_status'] = exc.http_status
                self.journal.save(state)
                return self.report_failure(state, pulse)
            checkpoint = state['checkpoint']
            result = self.result(state)
            state['completion'] = dict(
                collected_count=result['collected_count'], ingested_count=result['ingested_count'],
                duplicate_count=result['duplicate_count'],
                cursor=checkpoint['cursor'], checkpoint=checkpoint,
                result=result,
            )
            if state.get('maps_visible_warnings'):
                from .middle_maps_keyword import VISIBLE_COMPLETION_MESSAGE
                state['completion']['message'] = VISIBLE_COMPLETION_MESSAGE
            if state.get('web_discovery_partial'):
                state['completion']['message'] = PARTIAL_MESSAGE
            self.journal.save(state)
        pulse()
        response = self.client.task_post(task_id, 'complete', state['completion'])
        completed = response.get('task') or {}
        if completed.get('id') != task_id or completed.get('status') != 'succeeded':
            raise ValueError('keyword completion was not confirmed')
        if state.get('link_discovery'):
            state['delivery_evidence'] = [dict(payload=row['payload'], receipt=row['receipt'],
                outbound_message_hash=row['outbound_message_hash'], verification=row.get('verification', {}))
                for row in state.get('rows', [])]
        state['receipts'] = [row['receipt'] for row in state.pop('rows', [])] or state.get('receipts', [])
        self.journal.save(state, 'succeeded')
        LOG.info('keyword task completed task=%s window=%s/%s collected=%d ingested=%d duplicate=%d watermark=%s',
                 task_id, state['task']['payload']['since'], state['task']['payload']['until'],
                 state['completion']['collected_count'], state['completion']['ingested_count'],
                 state['completion']['duplicate_count'], state['checkpoint']['high_watermark'])

    def result(self, state):
        rows = state.get('rows', [])
        persisted = [row for row in rows if self.confirmed(row)]
        confirmed = persisted
        versions = dict.fromkeys((row['receipt']['document_id'], row['receipt']['version_id'])
                                 for row in confirmed)
        ingested = sum(row.get('submitted', False) and row['receipt']['status'] == 'accepted'
                       for row in persisted)
        partial = bool(state.get('maps_visible_warnings')) or bool(confirmed) and bool(
            state.get('failure') or state.get('web_window_error')
            or state.get('window_error') or len(confirmed) < len(rows))
        result = dict(document_ids=list(dict.fromkeys(identity for identity, version in versions)),
                      document_versions=[dict(document_id=identity, version_id=version)
                                         for identity, version in versions],
                      collected_count=len(rows), ingested_count=ingested,
                      duplicate_count=len(persisted) - ingested, partial=partial,
                      delivery_status='partial' if partial else 'complete' if confirmed else 'none')
        snapshot = task_snapshot(state)
        if snapshot is not None:
            result['search_snapshot'] = snapshot
        if state.get('link_discovery'):
            result['link_discovery'] = dict(
                time_basis='first_observed_at', publication_time_status='unknown',
                snapshot_task_id=state.get('discovery_snapshot_task_id', state['task']['id']),
                reused_snapshot=state.get('discovery_reused_snapshot', False),
                pending_count=len(state.get('pending_items', [])),
                deduplication_scope=state['scope'], watermark_basis='schedule_until',
                completion_basis='final_ingest_receipt',
                verification=verification_summary(rows))
            result['link_discovery']['observation_snapshots'] = [
                dict(document_id=row['receipt']['document_id'], version_id=row['receipt']['version_id'],
                     snapshot_id=row['verification']['snapshot_id'], snapshot_at=row['verification']['snapshot_at'])
                for row in confirmed if row.get('verification', {}).get('snapshot_id')]
            result['link_discovery']['observation_references'] = [
                dict(document_id=row['receipt']['document_id'], version_id=row['receipt']['version_id'],
                     source_record_key=row['payload']['source']['source_record_key'],
                     snapshot_at=row['payload']['metrics']['snapshot_at'])
                for row in confirmed if row['payload'].get('metrics', {}).get('snapshot_at')]
            if state.get('web_discovery_resumed_from'):
                result['link_discovery']['resumed_from_task_id'] = state['web_discovery_resumed_from']
            if state.get('web_discovery_partial'):
                result['link_discovery'].update(scan_resume_pending=True, watermark_basis='unchanged_coverage_watermark')
                result.update(partial=bool(confirmed), delivery_status='partial' if confirmed else 'none',
                              completion_scope='visible_results',
                              scope_complete=False, checkpoint_advanced=False,
                              coverage_warnings=state['web_discovery_warnings'],
                              message=PARTIAL_MESSAGE if confirmed else '搜索页未完整，交付尚未确认。')
        if 'maps_coverage' in state:
            result['maps_review_coverage'] = state['maps_coverage']
        if state.get('maps_visible_warnings'):
            from .middle_maps_keyword import VISIBLE_COMPLETION_MESSAGE
            result.update(completion_scope='visible_results', scope_complete=False, window_complete=False,
                          checkpoint_advanced=False, coverage_warnings=state['maps_visible_warnings'],
                          message=VISIBLE_COMPLETION_MESSAGE)
        for key in ('news_coverage', 'news_unverified_items', 'trends_coverage', 'web_window_coverage'):
            if key in state:
                result[key] = state[key]
        if state.get('web_quantity_policy') and not state.get('failure'):
            from .web_quantity_policy import delivery_summary
            task = KeywordTask.parse(state['task'])
            coverage = state.get('web_window_coverage', {})
            result.update(delivery_summary(task.max_items, len(confirmed),
                stop_reason=state.get('web_stop_reason') or (
                    'snapshot_backlog' if state.get('discovery_reused_snapshot') else 'page_budget_exhausted'),
                scope_complete=coverage.get('snapshot_complete', False)))
            result['checkpoint_advanced'] = state.get('checkpoint', {}).get('high_watermark') == task.until
        return result

    def report_failure(self, state, pulse):
        pulse()
        task_id = state['task']['id']
        response = self.client.task_post(task_id, 'fail', state['failure'])
        if (response.get('task') or {}).get('id') != task_id:
            raise ValueError('keyword failure notification was not confirmed')
        state.pop('failure')
        self.journal.save(state, 'released')

    def tick(self):
        state = self.journal.active()
        if state is None:
            self.client.heartbeat(0)
            task = self.client.claim()
            if task is None:
                return False
            state = self.start(task)
        self.scope(state['task'])
        if state['agent_id'] != self.client.agent_id:
            raise ValueError('keyword task journal belongs to another collector')
        try:
            self.client.heartbeat(1)
            self.advance(state)
        except LeaseLost:
            self.journal.save(state, 'released')
        return True


def settings():
    mode = os.environ.get('MARSYOO_KEYWORD_MODE')
    dataset = os.environ.get('MARSYOO_KEYWORD_DATASET')
    key = os.environ.get('MARSYOO_KEYWORD_COLLECTOR_KEY')
    key_file = os.environ.get('MARSYOO_KEYWORD_COLLECTOR_KEY_FILE')
    if key_file:
        path = Path(key_file)
        if not path.is_file():
            raise ValueError('keyword_credentials_missing')
        if path.stat().st_mode & 0o077:
            raise ValueError('keyword Collector Key file must be private')
        key = path.read_text().strip()
    platform = os.environ.get('MARSYOO_KEYWORD_PLATFORM', PLATFORM)
    if mode not in ('validation', 'production') or not dataset or not IDENTIFIER.fullmatch(dataset) or not key:
        raise ValueError('keyword mode, dataset and dedicated Collector Key are required')
    if (mode == 'validation') != (dataset == VALIDATION_DATASET):
        raise ValueError('keyword mode and dataset differ')
    if platform not in PLATFORMS:
        raise ValueError('unsupported keyword platform')
    consumer_key = ''
    if consumer_file := os.environ.get('MARSYOO_KEYWORD_CONSUMER_KEY_FILE'):
        path = Path(consumer_file)
        if not path.is_file() or path.stat().st_mode & 0o077:
            raise ValueError('keyword Consumer Key file must be private')
        consumer_key = path.read_text().strip()
        if not consumer_key or consumer_key == key:
            raise ValueError('keyword Consumer Key must be separate from Collector Key')
    return Settings(dataset, key, whale_source_platform=platform, consumer_key=consumer_key)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--check', action='store_true', help='Check packaging without using credentials or contacting a service')
    parser.add_argument('--once', action='store_true', help='Process at most one task, then exit')
    parser.add_argument('--export-snapshot', metavar='TASK_ID', help='Read a Web search snapshot from this journal')
    parser.add_argument('--state', type=Path, default=Path('/app/keyword-state/journal.sqlite3'))
    args = parser.parse_args()
    if args.export_snapshot:
        with closing(sqlite3.connect(args.state.resolve().as_uri() + '?mode=ro', uri=True)) as db:
            row = db.execute('SELECT state FROM keyword_tasks WHERE id = ?', (args.export_snapshot,)).fetchone()
        snapshot = task_snapshot(json.loads(row[0])) if row else None
        if snapshot is None:
            parser.error('no stored Web search snapshot for this task')
        print(json.dumps(dict(task_id=args.export_snapshot, search_snapshot=snapshot), ensure_ascii=False))
        return
    if args.check:
        with closing(sqlite3.connect(':memory:')) as db:
            assert Journal(db).active() is None
        print(f'keyword collector ready: {",".join(PLATFORMS)}/{TASK_TYPE}')
        return
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
    os.umask(0o077)
    with args.state.with_suffix('.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with closing(sqlite3.connect(args.state)) as db, requests.Session() as whale, requests.Session() as news:
            journal = Journal(db)
            attempts = 0
            client = None
            while True:
                try:
                    if client is None:
                        config = settings()
                        candidate = Client(config, session=whale)
                        proof = candidate.preflight(os.environ['MARSYOO_KEYWORD_MODE'])
                        write_status(args.state, proof)
                        if not proof['ready']:
                            if args.once:
                                raise ValueError('keyword_scope_not_ready')
                            LOG.warning('keyword source waiting for authorized credentials')
                            client = None
                            sleep(60)
                            continue
                        candidate.register()
                        from .middle_keyword_sources import SourceScanner
                        runner = Runner(candidate, journal, SourceScanner(config.whale_source_platform, news,
                            quantity_first=config.whale_source_platform == 'google_search'))
                        client = candidate
                    handled = runner.tick()
                    if args.once:
                        write_status(args.state, dict(ready=True, reason='once_finished',
                                                      platform=config.whale_source_platform, handled=handled))
                        return
                    write_status(args.state, dict(ready=True, reason='running', platform=config.whale_source_platform))
                    attempts = 0
                    sleep(2 if handled else 15)
                except (requests.RequestException, RuntimeError, ValueError, KeyError, TypeError, OSError) as exc:
                    attempts += 1
                    status = getattr(exc, 'status_code', None)
                    reason = 'credentials_missing' if type(exc) is ValueError and str(exc) == 'keyword_credentials_missing' else 'runtime_' + type(exc).__name__
                    write_status(args.state, dict(ready=False, reason=reason, http=status))
                    LOG.warning('keyword collector retry error=%s status=%s', type(exc).__name__, status)
                    if args.once:
                        raise
                    if status in (401, 403):
                        client = None
                    sleep(retry_delay(attempts, getattr(exc, 'retry_after', None), minimum=5))


def write_status(state_path, proof):
    from datetime import datetime, timezone
    target = state_path.with_suffix('.status.json')
    temp = target.with_suffix('.tmp')
    temp.write_text(json.dumps(dict(proof, checked_at=datetime.now(timezone.utc).isoformat())))
    temp.replace(target)


if __name__ == '__main__':
    main()
