"""Durable Maps live-query phases; persistence precedes every write side effect."""
from copy import deepcopy
from datetime import datetime, timezone
import json
import time
from .middle_collector import DEADLINE_ERRORS, check_claim_agent, collection_deadline, delivery_deadline, mark_live_submission
from .middle_maps_contract import (
    CAPABILITIES, MAPS_MESSAGE_BUDGET, bound_maps_parameters, place_delivery, task_parameters, query_snapshot,
    snapshot_message, snapshot_place, snapshot_places,
)
from .middle_maps_collector import persist_places
from .middle_ingest import defer_live_retry, live_retry_pending, receipt_query, processing_receipts
from .middle_platform_client import poll_live_status, verify_live_results
from .product import ProductError

TERMINAL_STATUSES = ('succeeded', 'partial', 'failed', 'canceled')


class MapsPhases:
    """save(job,state) must commit before returning; caller owns job/leader locks."""
    def __init__(self, *, middle, collector, save, search, manage_agent=True):
        self.middle, self.collector, self.save, self.search = middle, collector, save, search
        self.manage_agent = manage_agent

    def task_heartbeat(self, task_id):
        control = self.collector.post(
            "/v1/collection/tasks/" + task_id + "/heartbeat",
            dict(agent_id=self.collector.agent_id))
        if isinstance(control, dict) and control.get("control_signal", control.get("control")) in ("cancel", "stop", "pause"):
            raise ProductError("middle_controlled", "地图任务已由中台停止", 409)
        return control

    def advance(self, job, saved_state, *, prepare_only=False):
        state = deepcopy(saved_state or {})
        try:
            return self._advance(job, state, prepare_only=prepare_only)
        except ProductError as exc:
            if getattr(exc, 'whale_code', '') != 'task_lease_lost' or not state.get('task'):
                raise
            state.pop('task')
            self.save(job, state)
            return None

    def _advance(self, job, state, *, prepare_only):
        if not state.get('middle_query_id'):
            if self.manage_agent:
                self.collector.register()
            state.update(self.middle.create(str(job['account_id']), job['parameters'], job['idempotency_key']))
            self.save(job, state)
            return None
        if self.manage_agent:
            self.collector.heartbeat(1)
        expected_parameters = bound_maps_parameters(job['parameters'], state)
        status = poll_live_status(state, lambda: self.middle.status_for_request(
            state['middle_query_id'], expected_parameters), renew=lambda: self.task_heartbeat(state['platform_task_ids'][0]))
        if status is None:
            return None
        if status['platform_status'] in TERMINAL_STATUSES and state.get('platform_status') != status['platform_status']:
            state['platform_status'] = status['platform_status']
            self.save(job, state)
        if status['platform_status'] in ('failed', 'canceled'):
            raise ProductError(state.get('collection_error') or 'middle_maps_failed', '中台地图查询已失败或取消', 502)
        terminal = status['platform_status'] in ('succeeded', 'partial')
        if terminal and not (('messages' in state and 'receipts' in state)
                             or (state.get('message') and state.get('receipt'))):
            raise ProductError('middle_snapshot_mismatch', '中台地图任务缺少原始交付回执', 502)
        if not state.get('task') and not terminal:
            tasks = self.collector.post('/v1/collection/tasks/claim', dict(
                agent_id=self.collector.agent_id, supported_task_types=['live_query'],
                supported_platforms=['google_maps'], supported_dataset_ids=['google_maps_raw'],
                declared_capabilities=CAPABILITIES, limit=1)).get('tasks') or []
            if not tasks:
                return None
            task = tasks[0]
            check_claim_agent(task, self.collector.agent_id)
            if (task.get('id') != state['platform_task_ids'][0] and getattr(self, 'direct', None) is not None):
                self.direct.accept(task)
                return None
            task_parameters(task, query_id=state['middle_query_id'],
                            task_id=state['platform_task_ids'][0], expected_parameters=expected_parameters)
            state['task'] = task
            self.save(job, state)
        if prepare_only and not terminal:
            return None
        task_id = state['platform_task_ids'][0]
        if not terminal:
            try:
                delivery_deadline(state)
            except ProductError as exc:
                if exc.code not in DEADLINE_ERRORS:
                    raise
                state.update(collection_error=exc.code, stage='collection_failed')
                self.save(job, state)
        if state.get('collection_error') and not terminal:
            # Persisted before notifying the platform: unknown fail responses
            # must never cause a new paid/provider search on restart.
            self.collector.post('/v1/collection/tasks/' + task_id + '/fail', dict(
                agent_id=self.collector.agent_id, message=state['collection_error'], cursor='', retry=False))
            raise ProductError(state['collection_error'], '地图采集失败，未写入零结果快照', 502)
        if 'messages' not in state and not state.get('message'):
            deadline = collection_deadline(state['task']['payload'])
            parameters = task_parameters(state['task'], query_id=state['middle_query_id'],
                                         task_id=task_id, expected_parameters=expected_parameters)
            self.task_heartbeat(task_id)
            if not parameters.get('location'):
                from .maps_location import location_text, resolve
                resolution = state.get('location_resolution') or resolve(location_text(parameters['query']), region='',
                                                                         language=parameters['language'], deadline_at=deadline)
                parameters['location'] = resolution['location']
                state['location_resolution'] = resolution
                state['resolved_parameters'] = parameters
                self.save(job,state)
            import threading
            stopped, failures = threading.Event(), []
            def heartbeat():
                while not stopped.wait(10):
                    try:
                        self.task_heartbeat(task_id)
                    except Exception as exc:
                        failures.append(exc)
                        return
            self.task_heartbeat(task_id)
            pulse = threading.Thread(target=heartbeat, daemon=True)
            pulse.start()
            try:
                try:
                    collection_deadline(state['task']['payload'])
                    result = self.search(parameters, deadline_at=deadline)
                finally:
                    stopped.set()
                    pulse.join()
                if failures:
                    raise failures[0]
                payload = query_snapshot(job_id=job['id'], query_id=state['middle_query_id'], task_id=task_id,
                                         parameters=parameters, result=result,
                                         observed_at=datetime.now(timezone.utc).isoformat())
                if state.get('location_resolution'):
                    payload['location_resolution'] = state['location_resolution']
                payload['original_request'] = state['task']['payload']
                state['maps_context'], state['messages'] = place_delivery(payload)
            except ProductError as exc:
                if not exc.code.startswith('maps_') and exc.code not in DEADLINE_ERRORS:
                    raise
                state.update(collection_error=exc.code, stage='collection_failed')
                self.save(job, state)
                return None
            state['stage'] = 'ingest_pending'
            self.save(job, state)
        if not terminal:
            self.task_heartbeat(task_id)
            if live_retry_pending(state, datetime.now(timezone.utc)):
                return None
        try:
            if 'messages' in state:
                return self.advance_places(job, state, task_id, status['platform_status'])
            return self.advance_snapshot(job, state, task_id, status['platform_status'])
        except ProductError as exc:
            if terminal or not defer_live_retry(state, exc, datetime.now(timezone.utc)):
                raise
            self.save(job, state)
            return None

    def advance_places(self, job, state, task_id, status):
        messages = state['messages']
        if 'receipts' not in state:
            deadline = delivery_deadline(state)
            def before_submit():
                mark_live_submission(state)
                self.save(job, state)
            receipts = persist_places(self.collector, messages, allow_submit=time.time() < deadline,
                                      before_submit=before_submit, state=state, save=lambda: self.save(job, state))
            if receipts is None:
                return None
            state.update(receipts=receipts, stage='completion_pending')
            self.save(job, state)
        receipts = state['receipts']
        ids = [r['document_id'] for r in receipts]
        if status not in ('succeeded', 'partial'):
            delivery_deadline(state)
            from .middle_live_runtime import collection_result
            self.collector.post('/v1/collection/tasks/' + task_id + '/complete', dict(
                agent_id=self.collector.agent_id, collected_count=len(messages),
                ingested_count=sum(r['status'] == 'accepted' for r in receipts),
                duplicate_count=sum(r['status'] == 'duplicate' for r in receipts),
                result=collection_result(state, ids)))
            return None

        query_id = state['middle_query_id']
        verify_live_results(self.middle, query_id, receipts)

        verified = state.get('verified_place_count', 0)
        if (len(receipts) != len(messages) or len(set(ids)) != len(ids)
                or type(verified) is not int or not 0 <= verified <= len(messages)):
            raise ProductError('middle_snapshot_mismatch', '地图固定版本回执或校验进度不一致', 502)
        places = [snapshot_place(m['content']['platform_payload']) for m in messages[:verified]]
        for offset in range(verified, len(messages), 25):
            batch = [dict(document_id=receipt['document_id'], version_id=receipt['version_id'],
                          expected_payload=message['content']['platform_payload'],
                          expected_hash=message['source']['payload_hash'])
                     for message, receipt in zip(messages[offset:offset + 25],
                                                 receipts[offset:offset + 25], strict=True)]
            payloads = self.middle.read_place_versions(batch)
            if len(payloads) != len(batch):
                raise ProductError('middle_snapshot_mismatch', '地图固定版本批次缺少商家', 502)
            places.extend(snapshot_place(payload) for payload in payloads)
            state['verified_place_count'] = len(places)
            self.save(job, state)
        state.update(stage='readback_verified', readback_verified=True, verified_place_count=len(places))
        self.save(job, state)
        return dict(payload=dict(state['maps_context'], places=places), receipts=receipts,
                    middle_query_id=query_id, middle_verified=True)

    def advance_snapshot(self, job, state, task_id, status):
        """Finish previously saved query documents using their original event identity."""
        message = state['message']
        row = dict(payload=message, dataset_id=message['dataset_id'], record_key=message['source']['source_record_key'])
        if not state.get('receipt'):
            receipt = processing_receipts([row], self.collector.post('/v1/ingest/receipts', [receipt_query(row)]))[0]
            if receipt['status'] == 'failed':
                raise ProductError('middle_persistence_failed', '地图快照中台入库失败', 502)
            pending_without_version = (
                receipt['status'] == 'pending' and not receipt.get('document_id') and not receipt.get('version_id')
            )
            legacy_rejected_candidate = (
                pending_without_version
                and message['content']['platform_payload'].get('schema_version') == 'searchflow-maps-query-2'
                and len(json.dumps([message]).encode()) > MAPS_MESSAGE_BUDGET
            )
            if receipt['status'] == 'unknown' or legacy_rejected_candidate or (
                    pending_without_version and state.get('repacked_after_413')):
                if time.time() >= delivery_deadline(state):
                    return None
                def before_submit():
                    mark_live_submission(state)
                    self.save(job, state)
                # Collector transport must attach X-Ingest-Class: realtime.
                try:
                    self.collector.upload_realtime([message], before_submit=before_submit)
                except ProductError as exc:
                    if getattr(exc, 'status_code', None) != 413:
                        raise
                    original = message['content']['platform_payload']
                    compact = snapshot_message(job_id=job['id'], task_id=task_id, payload=original)
                    if compact['source']['payload_hash'] == message['source']['payload_hash']:
                        raise ProductError('maps_snapshot_too_large', '中台拒绝地图快照大小', 502) from None
                    state['message'] = compact
                    state['repacked_after_413'] = True
                    self.save(job, state)
                else:
                    if state.pop('repacked_after_413', False):
                        self.save(job, state)
                return None
            if receipt['status'] not in ('accepted', 'duplicate'):
                return None
            if not receipt.get('document_id') or not receipt.get('version_id'):
                raise ProductError('middle_invalid_response', '地图入库回执缺少固定版本', 502)
            state.pop('repacked_after_413', None)
            state['receipt'] = receipt
            self.save(job, state)
        receipt = state['receipt']
        if status not in ('succeeded', 'partial'):
            from .middle_live_runtime import collection_result
            self.collector.post('/v1/collection/tasks/' + task_id + '/complete', dict(
                agent_id=self.collector.agent_id, collected_count=1,
                ingested_count=int(receipt['status'] == 'accepted'),
                duplicate_count=int(receipt['status'] == 'duplicate'),
                result=collection_result(state, [receipt['document_id']])))
            return None
        verify_live_results(self.middle, state['middle_query_id'], [receipt])
        payload = self.middle.read_snapshot(receipt['document_id'], receipt['version_id'],
                    expected_payload=message['content']['platform_payload'],
                    expected_hash=message['source']['payload_hash'])
        state.update(stage='readback_verified', readback_verified=True)
        self.save(job, state)
        return dict(payload=payload, receipt=receipt, middle_query_id=state['middle_query_id'], middle_verified=True)


def process_middle_pending(base, phases, *, limit=1, rows=None, prepare_only=False):
    """Called by the single Maps leader. Existing completed snapshots stay readable."""
    from .google_local_jobs import LocalJobStore
    from .google_data import digest
    store = LocalJobStore(base)
    if rows is None:
        with base.connect() as db:
            rows = db.execute("SELECT * FROM sf_google_local_jobs WHERE status='running' ORDER BY created_at LIMIT %s", (limit,)).fetchall()
            if not rows:
                rows = db.execute("UPDATE sf_google_local_jobs SET status='running',started_at=now() WHERE id IN (SELECT id FROM sf_google_local_jobs WHERE status='queued' ORDER BY created_at FOR UPDATE SKIP LOCKED LIMIT %s) RETURNING *", (limit,)).fetchall()
    for job in rows:
        try:
            retry_at = (job.get('middle_state') or {}).get('retry_not_before')
            if retry_at and datetime.fromisoformat(retry_at) > datetime.now(timezone.utc):
                continue
            # Upstream binding must be cancelled before releasing local ownership.
            # Browser-depth Maps queries can spend several minutes collecting
            # and then wait for platform ingestion/readback. Preserve the same
            # provider outcome for up to 30 minutes; never re-run the search.
            started = job.get('started_at') or job['created_at']
            if (datetime.now(timezone.utc) - started).total_seconds() > 1800:
                state = job.get('middle_state') or {}
                if state.get('middle_query_id') and state.get('platform_status') not in TERMINAL_STATUSES:
                    phases.middle.cancel(state['middle_query_id'])
                store.finish(job, error='middle_maps_deadline_exceeded')
                continue
            options = {'prepare_only': True} if prepare_only else {}
            outcome = phases.advance(job, job.get('middle_state'), **options)
            if outcome is None:
                continue
            payload = outcome['payload']
            if outcome.get('middle_verified') is not True:
                raise ProductError('middle_snapshot_mismatch', '地图结果未完成中台读取校验', 502)
            store.finish(job, result=dict(location_resolution=payload.get('location_resolution'),
                search_area={k:payload['query_conditions'][k] for k in ('location','radius_m')} if payload.get('query_conditions') else None,
                places=snapshot_places(payload), coverage=payload.get('collection_coverage'), provider=payload['provider']['name'],
                provider_version=payload['provider']['version'], ordering=payload['ordering'],
                middle_verified=True, notice='已核验中台查询为空。' if outcome.get('receipts') == []
                else '已从中台固定版本快照读取并校验。',
                provider_request_id=outcome['middle_query_id'], response_hash=digest(payload),
                field_mask=payload.get('schema_version','searchflow-maps-query-1'), sku='middle_maps_snapshot'))
        except ProductError as exc:
            if exc.code in ('middle_rate_limited', 'middle_transport_unknown', 'middle_collector_failed',
                            'middle_unavailable', 'middle_snapshot_unavailable', 'maps_geocoder_unavailable',
                            'middle_ingest_preflight_failed', 'middle_ingest_backpressure'):
                from datetime import timedelta
                state = store_middle_state(base, job)
                state['retry_not_before'] = (datetime.now(timezone.utc) + timedelta(
                    seconds=getattr(exc, 'retry_after', 5))).isoformat()
                store.save_middle_state(job, state)
                continue
            state = store_middle_state(base, job)
            if state.get('middle_query_id') and state.get('platform_status') not in TERMINAL_STATUSES:
                phases.middle.cancel(state['middle_query_id'])
            store.finish(job, error=exc.code)


def store_middle_state(base, job):
    with base.connect() as db:
        row = db.execute('SELECT middle_state FROM sf_google_local_jobs WHERE id=%s AND account_id=%s',
                         (job['id'], job['account_id'])).fetchone()
    return (row or {}).get('middle_state') or {}
