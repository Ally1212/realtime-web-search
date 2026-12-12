"""Durable Collector-side live tasks, independent of website accounts and quotas.

Only the authenticated Collector claim grants execution authority. Never create a
Consumer query or impersonate a website account for a platform-originated task.
"""
import copy
import logging
import threading
import time
import requests
from contextlib import contextmanager, nullcontext
from dataclasses import replace
from datetime import datetime, timezone, timedelta
from uuid import NAMESPACE_URL, uuid5

from psycopg.types.json import Jsonb
from .product import ProductError
from .proxy_pool import ProxyPool
from .google_serp_domains import annotate, load_snapshot
from .live_collection import (
    COLLECTION_ERROR_CODES, RETRYABLE_COLLECTION_CODES, FEED_DELIVERY_RESERVE_SECONDS,
    WEB_DELIVERY_RESERVE_SECONDS, WEB_MAX_LIVE_SECONDS,
    WEB_RECOVERY_ROUNDS, WebRateWait, blocked_web_pages, can_deliver_web_results, check_collection, check_web_first_page, collection_error,
    needs_collection, pending_web_pages, recover_web_pages, retry_interval,
    wait_for_web_capacity,
)
from .middle_collector import (
    DEADLINE_ERRORS, check_claim_agent, collection_deadline, delivery_deadline, image_conditions, live_deadline,
    mark_live_submission,
)
from .image_collection_config import DEFAULT_IMAGE_LIMIT, DEEP_IMAGE_DEADLINE_SECONDS
from .image_backoff import IMAGE_DELIVERY_RESERVE_SECONDS, ImageRateWait, check_image_backoff
from .image_delivery import image_records
from .middle_ingest import (
    task_spec, link_message, read_live_receipts, collector_capabilities, retry_delay,
    confirmed_receipt, defer_live_retry, live_retry_pending, live_upload_batch, upload_live_messages,
)
from .middle_keyword_runtime import BoundClient, LeaseLost
from .middle_platform_client import SOURCE_PLATFORMS


LOG = logging.getLogger(__name__)
FEED_TASK_LEASE_RENEW_SECONDS = 15
KEYWORD_PEER_LEASE_RENEW_SECONDS = 5
SCHEMA = """
CREATE TABLE IF NOT EXISTS sf_middle_direct_tasks (
 task_id text PRIMARY KEY, source_platform text NOT NULL, state jsonb NOT NULL,
 status text NOT NULL DEFAULT 'running', updated_at timestamptz NOT NULL DEFAULT now()
);
"""


def maps_parameters(task):
    from .middle_maps_contract import CAPABILITIES, maps_request
    from .google_local_jobs import parameters as validate
    from .google_data import digest
    from .middle_platform_client import _identifier
    if (task.get('task_type') != 'live_query' or task.get('dataset_id') != 'google_maps_raw'
            or task.get('source_platform') != 'google_maps'
            or set(task.get('required_capabilities') or []) - set(CAPABILITIES)):
        raise ProductError('middle_claim_mismatch','Maps task scope or capabilities differ',400)
    _identifier(task['id'])
    p=task['payload']
    if not isinstance(p,dict) or set(p)-{'query','region','language','max_items','live_query_id','resource_kind','url','external_id','conditions','deadline_at'}:
        raise ProductError('invalid_parameter','Unsupported Maps task parameters',400)
    live_deadline(p)
    _identifier(p['live_query_id'])
    if p.get('resource_kind') != 'content' or p.get('url') or p.get('external_id'):
        raise ProductError('invalid_parameter','Maps supports keyword content tasks only',400)
    count=p.get('max_items',10)
    if type(count) is not int or not 1<=count<=100:
        raise ProductError('invalid_parameter','max_items must be an integer between 1 and 100',400)
    conditions=p.get('conditions') or []
    if not isinstance(conditions,list) or len(conditions)>2:
        raise ProductError('middle_conditions_mismatch','Unsupported Maps conditions',400)
    candidate=dict(mode='text',query=p.get('query'),language=p.get('language') or 'en',
                   region=p.get('region') or 'US',max_places=count)
    if conditions:
        try:
            location=conditions[0]['value']
            candidate.update(mode='nearby' if len(conditions)==2 else 'text',location={k:location[k] for k in ('lat','lng')},radius_m=location['radius_m'])
            if len(conditions)==2:candidate['included_type']=conditions[1]['value']
        except (KeyError,TypeError):
            raise ProductError('middle_conditions_mismatch','Invalid Maps location/type conditions',400) from None
        result=validate(candidate)
        if digest(maps_request(result)['conditions'])!=digest(conditions):
            raise ProductError('middle_conditions_mismatch','Maps conditions cannot be ignored',400)
        return result
    return validate(candidate)


class CollectorLeaseCapacity:
    def __init__(self, base, collector, limit, platforms):
        self.base = base
        self.collector = collector
        self.limit = limit
        self.platforms = list(platforms)
        self.website_sources = [source for source, platform in SOURCE_PLATFORMS.items() if platform in platforms]
        self.lock = threading.Lock()
        self.claim_retry_at = 0

    def load(self):
        with self.base.connect() as db:
            return db.execute("""SELECT count(*) AS load FROM (
                SELECT task_id FROM sf_middle_direct_tasks
                WHERE source_platform=ANY(%s) AND status='running'
                  AND coalesce(state #>> '{task,leased_by}', '') IN ('', %s)
                UNION
                SELECT response #>> '{task,id}' FROM sf_jobs
                WHERE parameters->>'provider'='middle'
                  AND coalesce(parameters->>'source','google_web')=ANY(%s)
                  AND status IN ('queued','running','cancelled')
                  AND response #>> '{task,id}' IS NOT NULL
                  AND coalesce(response #>> '{task,leased_by}', '') IN ('', %s)
                  AND coalesce(response->>'stage', '') NOT IN ('readback_pending','cancelled_synced')
                ) leases""", (self.platforms, self.collector.agent_id, self.website_sources,
                              self.collector.agent_id)).fetchone()['load']

    @contextmanager
    def claim_slot(self):
        with self.lock:
            available = time.monotonic() >= self.claim_retry_at and self.load() < self.limit
            try:
                yield available
            except (RuntimeError, ProductError, requests.RequestException) as exc:
                retry_after = getattr(exc, 'retry_after', None) or getattr(exc, 'whale_retry_after', None)
                self.claim_retry_at = time.monotonic() + retry_delay(1, retry_after, minimum=5)
                raise


class SharedKeywordClient(BoundClient):
    def heartbeat(self, load):
        return None


class DirectTasks:
    lease_capacity = None
    report_collector_heartbeat = True

    def __init__(self, base, collector, *, source, config=None, search=None, readback=None):
        self.base, self.collector, self.source = base, collector, source
        self.platform = 'google_search' if source == 'google_web' else source
        self.config, self.search = config, search
        self.readback = readback
        self.proxy_pool = ProxyPool(config) if config and config.default_proxy_profile != 'direct' else None
        self.keyword_renew_lock = threading.Lock()
        self.keyword_renew_after = {}
        self.active_keyword_id = None
        with base.connect() as db:
            db.execute(SCHEMA)
            if self.platform == 'google_search':
                from .middle_keyword_runtime import LINK_DISCOVERY_SCHEMA, web_link_discovery_enabled
                if web_link_discovery_enabled():
                    db.execute(LINK_DISCOVERY_SCHEMA)
                    from .web_discovery_completion import SCAN_PROGRESS_SCHEMA
                    db.execute(SCAN_PROGRESS_SCHEMA)

    def save(self, state, status='running', *, reclaimed=False):
        with self.base.connect() as db:
            saved = db.execute("""INSERT INTO sf_middle_direct_tasks(task_id,source_platform,state,status)
                VALUES(%s,%s,%s,%s) ON CONFLICT(task_id) DO UPDATE
                SET state=excluded.state,status=excluded.status,updated_at=now()
                WHERE %s OR (sf_middle_direct_tasks.state->'task'=excluded.state->'task'
                    AND (sf_middle_direct_tasks.status='running'
                        OR (sf_middle_direct_tasks.status='lease_lost' AND excluded.status='succeeded')))""",
                (state['task']['id'], self.platform, Jsonb(state), status,
                 reclaimed or (self.lease_capacity is None and state['task'].get('task_type') == 'keyword_search')))
            if not saved.rowcount:
                raise LeaseLost()

    def keyword_scope(self, task):
        if (self.config is None or 'keyword_search' not in self.config.whale_supported_task_types
                or task.get('source_platform') != self.platform
                or task.get('dataset_id') != self.config.whale_dataset_id
                or task.get('leased_by') not in (None, '', self.collector.agent_id)):
            raise ValueError('Keyword task is outside the existing collector scope')

    def accept(self, task):
        keyword = task.get('task_type') == 'keyword_search'
        if keyword:
            self.keyword_scope(task)
        else:
            check_claim_agent(task, self.collector.agent_id)
            try:
                live_deadline(task.get('payload'))
            except ProductError as exc:
                state = dict(task=task, stage=exc.code, failure_pending=True, failure_message=exc.code)
                self.save(state)
                self.collector.post('/v1/collection/tasks/'+task['id']+'/fail',
                                    dict(agent_id=self.collector.agent_id, message=exc.code, retry=False))
                self.save(state, 'failed')
                return False
        # Claims can include an already-bound website query. Preserve its owner
        # and let the original website path perform fixed-version readback.
        with self.base.connect() as db:
            if not keyword and self.platform == 'google_maps':
                rows = db.execute("""SELECT id,parameters,middle_state FROM sf_google_local_jobs
                    WHERE status IN('queued','running') AND middle_state->'platform_task_ids' ? %s
                    FOR UPDATE""", (task['id'],)).fetchall()
                for row in rows:
                    state = row['middle_state']
                    if state['middle_query_id'] != task['payload']['live_query_id']:
                        raise ValueError('Website query identity differs')
                    from .middle_maps_contract import bound_maps_parameters, task_parameters
                    task_parameters(task, query_id=state['middle_query_id'], task_id=task['id'],
                                    expected_parameters=bound_maps_parameters(row['parameters'], state))
                    if state.get('task'):
                        return False
                    state['task'] = task
                    db.execute('UPDATE sf_google_local_jobs SET middle_state=%s WHERE id=%s', (Jsonb(state), row['id']))
                    return False
            elif not keyword:
                rows = db.execute("SELECT id,status,response,parameters FROM sf_jobs WHERE parameters->>'provider'='middle' AND response->'platform_task_ids' ? %s", (task['id'],)).fetchall()
                for row in rows:
                    state = row['response']
                    if state['middle_query_id'] != task['payload']['live_query_id']:
                        raise ValueError('Website query identity differs')
                    task_spec(task, self.config, source=row['parameters'].get('source', 'google_web'))
                    if row['status'] not in ('queued', 'running'):
                        self.collector.post('/v1/collection/tasks/'+task['id']+'/fail',
                                            dict(agent_id=self.collector.agent_id,
                                                 message='website_job_already_terminal', retry=False))
                        return False
                    state['task'] = task
                    db.execute('UPDATE sf_jobs SET response=%s WHERE id=%s', (Jsonb(state), row['id']))
                    return False
            old = db.execute('SELECT state,status FROM sf_middle_direct_tasks WHERE task_id=%s', (task['id'],)).fetchone()
        if old:
            if old['state']['task'] != task:
                # Lease metadata may change; payload and scope must not.
                for key in ('payload','dataset_id','source_platform','task_type'):
                    if old['state']['task'].get(key) != task.get(key):
                        raise ValueError('Reclaimed task identity differs')
            if old['status'] in ('running','lease_lost','authorization_denied') or keyword and old['status'] == 'failed':
                state = old['state']
                state['task'] = task
                state.pop('retry_at', None)
                if old['status'] == 'authorization_denied':
                    state['stage'] = 'claimed'
                    state.pop('failure_code', None)
                if keyword:
                    state['keyword_claim_pending'] = True
                    for failure in state.get('keyword', {}).get('web_failures', {}).values():
                        failure.pop('claim_request_failures', None)
                self.save(state, reclaimed=True)
                return True
            return False
        self.save(dict(task=task, stage='claimed'))
        return True

    def pulse(self, state):
        try:
            result = self.collector.post('/v1/collection/tasks/'+state['task']['id']+'/heartbeat', dict(agent_id=self.collector.agent_id))
        except RuntimeError as exc:
            if getattr(exc, 'status_code', None) == 404:
                raise ProductError('middle_task_missing', 'Previously claimed task is no longer available', 404) from exc
            raise
        if result.get('control_signal', result.get('control')) in ('pause','cancel','stop'):
            self.stop(state)
            raise ProductError('middle_controlled', 'Task stopped by platform', 409)
        if state['task'].get('task_type') != 'keyword_search':
            self.renew_keywords()
            self.renew_other_keywords()

    def renew_other_keywords(self):
        for peer in getattr(self, 'keyword_peers', ()):
            peer.renew_keywords()

    def renew_keyword_peers(self, task_id):
        if self.lease_capacity is not None:
            self.renew_keywords(exclude_task_id=task_id)
        self.renew_other_keywords()

    def mark_keyword_lease_lost(self, task):
        with self.base.connect() as db:
            db.execute("""UPDATE sf_middle_direct_tasks SET status='lease_lost',updated_at=now(),
                state=jsonb_set(state,'{stage}','"lease_lost"')
                WHERE task_id=%s AND status='running' AND state->'task'=%s""", (task['id'], Jsonb(task)))

    def renew_keywords(self, *, exclude_task_id=''):
        config = getattr(self, 'config', None)
        if config is None or 'keyword_search' not in config.whale_supported_task_types:
            return
        shared = self.lease_capacity is not None
        renew_until = time.monotonic() + KEYWORD_PEER_LEASE_RENEW_SECONDS if shared else None
        with self.base.connect() as db:
            rows = db.execute("""SELECT state->'task' AS task FROM sf_middle_direct_tasks WHERE source_platform=%s
                AND status='running' AND state #>> '{task,task_type}'='keyword_search'
                AND task_id <> %s AND coalesce(state #>> '{task,leased_by}', '') IN ('', %s)""",
                (self.platform, exclude_task_id, self.collector.agent_id)).fetchall()
        for row in rows:
            task = row['task']
            task_id = task['id']
            if shared:
                with self.keyword_renew_lock:
                    clock = time.monotonic()
                    if clock >= renew_until:
                        break
                    self.keyword_renew_after = {key: due for key, due in self.keyword_renew_after.items() if due > clock}
                    if task_id == self.active_keyword_id or task_id in self.keyword_renew_after:
                        continue
                    self.keyword_renew_after[task_id] = float('inf')
            try:
                BoundClient(self.collector, task).pulse(task_id)
            except LeaseLost:
                self.mark_keyword_lease_lost(task)
            except (RuntimeError, ValueError, requests.RequestException) as exc:
                LOG.warning('keyword renewal deferred task=%s error=%s', task_id, type(exc).__name__)
            finally:
                if shared:
                    with self.keyword_renew_lock:
                        self.keyword_renew_after[task_id] = time.monotonic() + KEYWORD_PEER_LEASE_RENEW_SECONDS

    def stop(self, state):
        if state.get('campaign_id'):
            with self.base.connect() as db:
                db.execute("UPDATE campaigns SET status='paused' WHERE id=%s", (state['campaign_id'],))

    def web_deadline(self, state):
        return live_deadline(state['task']['payload']).timestamp()

    def shared_deadline(self, state, source, seconds):
        if source not in ('google_news', 'google_trends'):
            return
        deadline = min(self.web_deadline(state), state.get('live_hard_deadline_at', float('inf')),
                       state.get('collection_deadline_at', float('inf')) + FEED_DELIVERY_RESERVE_SECONDS)
        state['live_hard_deadline_at'] = deadline
        state['collection_deadline_at'] = min(state.get('collection_deadline_at', deadline),
                                              deadline - FEED_DELIVERY_RESERVE_SECONDS)
        self.save(state)

    def collect(self, state):
        task = state['task']
        deadline = collection_deadline(task['payload'], clock=time.time())
        if self.platform == 'google_maps':
            from .middle_maps_contract import place_delivery, query_snapshot
            parameters = state.get('resolved_parameters')
            if parameters is None:
                parameters = maps_parameters(task)
                if not parameters.get('location'):
                    from .maps_location import location_text, resolve
                    resolved = resolve(location_text(parameters['query']), region=task['payload'].get('region') or '',
                                       language=parameters['language'], deadline_at=deadline)
                    parameters['location'] = resolved['location']
                    state['location_resolution'] = resolved
                state['resolved_parameters'] = parameters
                self.save(state)
            # A saved start marker avoids silently repeating an unknown Maps
            # request after process death (provider has no replay identity).
            if state.get('collection_started'):
                raise ValueError('Maps collection outcome unknown after restart')
            if 'max_places' not in parameters:
                parameters['max_places'] = maps_parameters(task)['max_places']
            collection_deadline(task['payload'], clock=time.time())
            state['collection_started'] = True
            self.save(state)
            result = self.search(parameters, deadline_at=deadline)
            jid = str(uuid5(NAMESPACE_URL, task['id']))
            payload = query_snapshot(job_id=jid, query_id=task['payload']['live_query_id'], task_id=task['id'],
                parameters=parameters, result=result, observed_at=datetime.now(timezone.utc).isoformat())
            if state.get('location_resolution'):
                payload['location_resolution'] = copy.deepcopy(state['location_resolution'])
            payload['original_request'] = copy.deepcopy(task['payload'])
            state['maps_context'], messages = place_delivery(payload)
            return messages
        from .serp_worker import run_serp_campaign
        from .customer_data import project
        from .middle_live_runtime import bind_live_observation, selected_pages, collection_coverage, observation_quality
        from .serp_fields import result_items, normalize_serp_url
        source = self.source
        if self.platform == 'google_search' and task['payload'].get('conditions') == image_conditions():
            source = 'google_images'
        if source == 'google_images':
            from .image_collection_config import require_image_collection
            require_image_collection()
        spec = task_spec(task, self.config, source=source)
        cid = state.get('campaign_id') or str(uuid5(NAMESPACE_URL, 'whale-direct:'+task['id']))
        with self.base.connect() as db:
            db.execute("INSERT INTO campaigns(id,query,aliases,sources,daily_target,proxy_profile,status) VALUES(%s,%s,'[]',%s,10,%s,'active') ON CONFLICT(id) DO NOTHING", (cid,spec['keywords'][0],Jsonb(spec['sources']),self.config.default_proxy_profile))
            db.execute('INSERT INTO serp_task_options(campaign_id,options) VALUES(%s,%s) ON CONFLICT(campaign_id) DO NOTHING', (cid,Jsonb(spec['options'])))
        state['campaign_id'] = cid
        self.save(state)
        def saved():
            with self.base.connect() as db:
                return db.execute("SELECT r.* FROM serp_campaign_requests cr JOIN serp_requests r USING(request_id) WHERE cr.campaign_id=%s ORDER BY page, completed_at, request_id", (cid,)).fetchall()
        if source in ('google_news', 'google_trends'):
            self.shared_deadline(state, source, spec['max_duration_minutes'] * 60)
        elif source == 'google_web' and 'web_hard_deadline_at' not in state:
            deadline = self.web_deadline(state)
            state['web_hard_deadline_at'] = deadline
            state['collection_deadline_at'] = min(
                state.get('collection_deadline_at', deadline), deadline-WEB_DELIVERY_RESERVE_SECONDS)
            self.save(state)
        elif 'collection_deadline_at' not in state:
            deadline = live_deadline(task['payload']).timestamp()
            if source == 'google_images':
                deadline -= IMAGE_DELIVERY_RESERVE_SECONDS
            state['collection_deadline_at'] = deadline
            self.save(state)
        rows = saved()
        errors = ()
        if source == 'google_web':
            check_web_first_page(rows, errors)
        stop_at = state['collection_deadline_at']
        if source == 'google_images':
            check_image_backoff(rows, deadline=stop_at, requested=spec['max_items'], now=time.time())
        def run(**resume):
            if getattr(self, 'proxy_pool', None) is not None:
                resume['proxy_pool'] = self.proxy_pool
            resume['collection_stop_at'] = stop_at
            return run_serp_campaign(cid, replace(self.config, content_fetch_enabled=False,
                              google_web_max_pages=spec['google_pages'],
                              google_web_pages_per_batch=spec['google_pages']),
                              should_continue=lambda: time.time() < state['collection_deadline_at'],
                              **resume)
        if time.time() < stop_at and needs_collection(source, rows, spec['google_pages']):
            pages = {r['page'] for r in rows if r['classification'] in ('results', 'empty')} | blocked_web_pages(rows)
            errors = run(**({'skip_web_pages': pages} if source == 'google_web' and pages else {}))
            rows = saved()
            if source == 'google_images':
                check_image_backoff(rows, deadline=stop_at, requested=spec['max_items'], now=time.time())
        if source == 'google_web':
            rows, errors = recover_web_pages(rows, errors, spec=spec, state=state, save=lambda: self.save(state),
                                             run=run, read=saved, can_start=lambda: time.time()+5 < stop_at,
                                             remaining=lambda: stop_at-time.time(), prioritize_coverage=False)
        cutoff = time.time() >= stop_at
        if cutoff and not errors:
            errors = (state.get('collection_retry_code') or 'search_deadline_exceeded',)
        candidates = [r for r in rows if r['classification'] in ('results', 'empty')]
        selections = selected_pages(candidates, source, spec['max_items'])
        count = sum(len(items) for _, items, _ in selections)
        if source == 'google_web':
            check_web_first_page(rows, errors, before_delivery=True)
            wait_for_web_capacity(errors, state=state, count=count, requested=spec['max_items'],
                                  remaining=stop_at-time.time(),
                                  coverage_pending=False)
        deliver_saved = source == 'google_web' and can_deliver_web_results(
            rows, count, spec['max_items'], collection_finished=cutoff or bool(state.get('web_recovery_stop_reason')))
        check_collection(source, rows, errors, spec['google_pages'], deliver_saved=deliver_saved)
        messages = []
        coverage = collection_coverage(rows, spec['max_items'], spec['google_pages'],
                                       count, deadline_exceeded=cutoff)
        if source == 'google_web':
            if errors:
                coverage['interruption_code'] = collection_error(rows, errors)
            coverage['recovery_rounds'] = state.get('web_recovery_rounds', 0)
            coverage['recovery_limit'] = WEB_RECOVERY_ROUNDS
            coverage['rate_limit_waits'] = state.get('web_rate_waits', 0)
            if state.get('web_recovery_stop_reason'):
                coverage['recovery_stop_reason'] = state['web_recovery_stop_reason']
            state['web_partial'] = count < spec['max_items'] or not coverage['scope_complete']
        deep_images = source == 'google_images' and spec['max_items'] > DEFAULT_IMAGE_LIMIT
        if deep_images:
            if not selections:
                raise ProductError('upstream_no_successful_result', '图片来源未返回可交付的结果', 502)
            state['image_partial'] = count < spec['max_items']
            coverage['scope_complete'] = not state['image_partial']
            if state['image_partial'] and coverage['stop_reason'] == 'page_budget_exhausted':
                coverage['stop_reason'] = 'image_scan_ended'
        domain_snapshot = load_snapshot() if source == 'google_web' else None
        domain_clock = datetime.now(timezone.utc)
        for row, selected, raw in selections:
            record = project(raw)
            if source == 'google_web':
                annotate(record, snapshot=domain_snapshot, now=domain_clock)
            record['page'] = row['page']
            record['quality_observation'] = observation_quality(record)
            record['delivery_scope'] = 'selected_link_observations'
            record['collection_coverage'] = coverage
            records = image_records(record) if deep_images else None
            for item in selected:
                _, message = link_message(row, item, self.config, task['id'],
                                          search_snapshot=source == 'google_web')
                part, image_slice = next(records) if records is not None else (record, None)
                message = bind_live_observation(message,query_id=task['payload']['live_query_id'],task_id=task['id'],
                                                record=part,image_slice=image_slice)
                message['discovery'].update(acquisition_type='live_query',collector=self.collector.agent_id)
                messages.append(message)
        return messages

    def advance(self, state):
        if state['task'].get('task_type') == 'keyword_search':
            if self.lease_capacity is None:
                return self.advance_keyword(state)
            with self.keyword_renew_lock:
                self.active_keyword_id = state['task']['id']
            try:
                return self.advance_keyword(state)
            finally:
                with self.keyword_renew_lock:
                    self.active_keyword_id = None
        task = state['task']
        if (self.platform == 'google_images' or
                (self.platform == 'google_search' and task.get('payload', {}).get('conditions') == image_conditions())):
            from .image_collection_config import require_image_collection
            require_image_collection()
        hard_deadline = delivery_deadline(state, clock=time.time())
        self.pulse(state)
        if max(state.get('image_retry_at', 0), state.get('web_rate_retry_at', 0)) > time.time():
            return
        if live_retry_pending(state, datetime.now(timezone.utc)):
            return
        if state.get('failure_pending'):
            self.collector.post('/v1/collection/tasks/'+task['id']+'/fail',dict(agent_id=self.collector.agent_id,message=state.get('failure_message','SearchFlow direct collection rejected or failed'),retry=False))
            self.save(state,'failed')
            return
        if task.get('task_type') == 'live_query' and self.platform in ('google_news', 'google_trends'):
            self.shared_deadline(state, self.platform, 300)
        if 'messages' not in state:
            if ('web_hard_deadline_at' not in state and state.get('collection_retry_code')
                    and time.time() >= state['collection_deadline_at']):
                code = state['collection_retry_code']
                raise ProductError(code, code, 503)
            stopped, errors = threading.Event(), []
            def heartbeat():
                while not stopped.wait(10):
                    try:
                        if self.lease_capacity is None and self.report_collector_heartbeat:
                            self.collector.heartbeat(1)
                        self.pulse(state)
                    except Exception as exc:
                        errors.append(exc); self.stop(state); return
            thread = threading.Thread(target=heartbeat,daemon=True)
            thread.start()
            collection_wait = None
            try:
                try:
                    state['messages'] = self.collect(state)
                except (ImageRateWait, WebRateWait) as exc:
                    collection_wait = exc
            finally:
                stopped.set(); thread.join()
            if errors:
                raise errors[0]
            if collection_wait is not None:
                state['stage'] = 'waiting_for_collection'
                if isinstance(collection_wait, WebRateWait):
                    state['web_rate_retry_at'] = collection_wait.retry_at
                    state['web_rate_waits'] = state.get('web_rate_waits', 0) + 1
                else:
                    state['image_retry_at'] = collection_wait.retry_at
                self.save(state)
                return
            state.pop('collection_retry_code', None)
            state.pop('image_retry_at', None)
            state.pop('web_rate_retry_at', None)
            state['stage'] = 'ingest_pending'
            self.save(state)
            self.stop(state)
        try:
            self.deliver(state, hard_deadline)
        except (RuntimeError, ProductError, requests.RequestException) as exc:
            if not defer_live_retry(state, exc, datetime.now(timezone.utc)):
                raise
            if self.platform == 'google_news' and state.get('completion_retry_at'):
                state['completion_conflict'] = dict(status=409, code='live_results_pending')
            self.save(state)

    def deliver(self, state, hard_deadline):
        from .middle_live_runtime import collection_result
        task = state['task']
        delivery_deadline(state, clock=time.time())
        if 'maps_context' in state:
            from .middle_maps_collector import persist_places
            def before_submit():
                mark_live_submission(state, clock=time.time())
                self.save(state)
            receipts = persist_places(self.collector, state['messages'],
                                      allow_submit=time.time() < hard_deadline, before_submit=before_submit,
                                      state=state, save=lambda: self.save(state))
            if receipts is None:
                return
        else:
            batch_size = getattr(getattr(self, 'config', None), 'whale_ingest_batch_size', 50)
            receipts = read_live_receipts(self.collector, state, batch_size, lambda: self.save(state))
        if any(r['status'] == 'failed' for r in receipts):
            raise ValueError('Persistence failed')
        if any(r['status'] == 'unknown' for r in receipts):
            if time.time() >= hard_deadline:
                return
            def before_submit():
                mark_live_submission(state, clock=time.time())
                self.save(state)
            batch = live_upload_batch(state, receipts)
            if self.platform == 'google_maps':
                self.collector.upload_realtime(batch, before_submit=before_submit)
            else:
                upload_live_messages(self.collector, self.config, batch, before_submit=before_submit)
            return
        if not all(map(confirmed_receipt, receipts)):
            return
        state['receipts'] = receipts
        state['stage'] = 'completion_pending'
        self.save(state)
        self.pulse(state)
        delivery_deadline(state, clock=time.time())
        completion = dict(
            agent_id=self.collector.agent_id,
            collected_count=len(state['messages']),
            ingested_count=sum(r['status'] == 'accepted' for r in receipts),
            duplicate_count=sum(r['status'] == 'duplicate' for r in receipts),
            result=collection_result(state, list(dict.fromkeys(r['document_id'] for r in receipts))),
        )
        try:
            self.collector.post('/v1/collection/tasks/'+task['id']+'/complete', completion)
        except (RuntimeError, ProductError) as exc:
            if getattr(exc, 'status_code', None) == 400:
                raise ProductError('middle_completion_invalid', '中台完成校验失败，已停止重试', 503) from None
            raise
        state['stage'] = 'succeeded'
        self.save(state,'succeeded')
        LOG.info('direct task completed platform=%s task=%s documents=%s',self.platform,task['id'],len(receipts))

    def advance_keyword(self, state):
        import requests
        from .middle_keyword_runtime import DirectJournal, Runner
        from .middle_keyword_sources import SourceScanner
        self.keyword_scope(state['task'])
        task_id = state['task']['id']
        client_type = SharedKeywordClient if self.lease_capacity is not None else BoundClient
        client = client_type(self.collector, state['task'], renew_keywords=lambda: self.renew_keyword_peers(task_id))
        if state.get('retry_at') and datetime.fromisoformat(state['retry_at']) > datetime.now(timezone.utc):
            client.pulse(task_id)
            return False
        state.pop('retry_at', None)
        journal = DirectJournal(self, state)
        with requests.Session() as session:
            runner = Runner(client, journal, SourceScanner(self.platform, session, defer_waits=True,
                            quantity_first=self.platform == 'google_search'),
                            defer_waits=True, readback=self.readback)
            if 'keyword' not in state or state.pop('keyword_claim_pending', False):
                state['keyword'] = runner.start(state['task'])
            runner.scope(state['keyword']['task'])
            runner.advance(state['keyword'])

    def ready_task(self, db):
        from .image_collection_config import image_collection_enabled
        retired_images = not image_collection_enabled()
        return db.execute("""SELECT state FROM sf_middle_direct_tasks WHERE source_platform=%s
            AND status='running'
            AND coalesce(state #>> '{task,leased_by}', '') IN ('', %s)
            AND (coalesce((state->>'retry_at')::timestamptz, now()) <= now()
                 OR state #>> '{task,task_type}' = 'keyword_search'
                 OR (%s AND state->>'stage' = 'waiting_for_collection'
                     AND coalesce((state->>'feed_lease_renew_at')::timestamptz, now()) <= now())
                 OR (%s AND state #> '{task,payload,conditions}' = %s))
            ORDER BY (%s AND state #> '{task,payload,conditions}' = %s) DESC NULLS LAST,
                     (coalesce((state->>'retry_at')::timestamptz, now()) > now()),
                     updated_at, task_id LIMIT 1""", (self.platform, self.collector.agent_id,
                                                     self.platform in ('google_news', 'google_trends'),
                                                     retired_images, Jsonb(image_conditions()),
                                                     retired_images, Jsonb(image_conditions()))).fetchone()

    def owned_task(self, db, task_id):
        row = db.execute("""SELECT state FROM sf_middle_direct_tasks WHERE task_id=%s
            AND source_platform=%s AND status='running'""", (task_id, self.platform)).fetchone()
        if row and row['state']['task'].get('leased_by') not in (None, '', self.collector.agent_id):
            return None
        return row

    def has_running_task(self, db, *, live_only=False):
        return db.execute("""SELECT 1 FROM sf_middle_direct_tasks WHERE source_platform=%s
            AND status='running' AND coalesce(state #>> '{task,leased_by}', '') IN ('', %s)
            AND (NOT %s OR state #>> '{task,task_type}'='live_query') LIMIT 1""",
            (self.platform, self.collector.agent_id, live_only)).fetchone() is not None

    def has_ready(self):
        with self.base.connect() as db:
            return self.ready_task(db) is not None

    def claim(self, types):
        from .middle_maps_contract import CAPABILITIES
        capability_source = 'google_web' if self.platform == 'google_search' else self.source
        capabilities = CAPABILITIES if self.platform == 'google_maps' else collector_capabilities(capability_source)
        if self.platform == 'google_search':
            capabilities = list(dict.fromkeys([*capabilities, 'body']))
        claim = dict(agent_id=self.collector.agent_id, supported_task_types=types,
                     supported_platforms=[self.platform], declared_capabilities=capabilities, limit=1)
        if self.config is not None:
            claim['supported_dataset_ids'] = [self.config.whale_dataset_id]
        with self.lease_capacity.claim_slot() if self.lease_capacity is not None else nullcontext(True) as available:
            if available:
                tasks = self.collector.post('/v1/collection/tasks/claim', claim).get('tasks') or []
                if tasks and self.accept(tasks[0]):
                    return tasks[0]['id']
        return None

    def claim_during_cooldown(self, state):
        if not state.get('retry_at') or datetime.fromisoformat(state['retry_at']) <= datetime.now(timezone.utc):
            return
        supported = self.config.whale_supported_task_types if self.config is not None else ('live_query',)
        types = []
        with self.base.connect() as db:
            live = self.has_running_task(db, live_only=True)
        if 'live_query' in supported and not live:
            types.append('live_query')
        if self.lease_capacity is not None and 'keyword_search' in supported:
            types.append('keyword_search')
        if types:
            try:
                self.claim(types)
            except (RuntimeError, ProductError, requests.RequestException) as exc:
                LOG.warning('claim deferred during keyword cooldown error=%s', type(exc).__name__)

    def poll(self, *, allow_claim, report_load=True, task_id=None):
        if task_id is not None:
            allow_claim = False
        if self.platform == 'google_images' or getattr(self, 'source', None) == 'google_images':
            allow_claim = False
        with self.base.connect() as db:
            row = self.owned_task(db, task_id) if task_id is not None else self.ready_task(db)
            if not row and allow_claim:
                # A deferred task still owns the collector's platform lease.
                allow_claim = not self.has_running_task(db)
        if not row and allow_claim:
            types = ['live_query']
            if self.config is not None:
                types = [kind for kind in ('live_query', 'keyword_search') if kind in self.config.whale_supported_task_types]
            claimed = self.claim(types)
            if claimed:
                with self.base.connect() as db:
                    row = self.owned_task(db, claimed)
        if not row:
            return False
        state = row['state']
        from .image_collection_config import image_collection_enabled
        retired_image = not image_collection_enabled() and state['task'].get('payload', {}).get('conditions') == image_conditions()
        keyword = state['task'].get('task_type') == 'keyword_search'
        now = datetime.now(timezone.utc)
        waiting = state.get('retry_at') and datetime.fromisoformat(state['retry_at']) > now
        renew_feed = (waiting and not keyword and self.platform in ('google_news', 'google_trends')
                      and state.get('stage') == 'waiting_for_collection')
        if not keyword and not retired_image and waiting:
            renew_at = state.get('feed_lease_renew_at')
            if not renew_feed or renew_at and datetime.fromisoformat(renew_at) > now:
                return False
        if not keyword and not renew_feed:
            state.pop('retry_at', None)
            state.pop('feed_lease_renew_at', None)
        try:
            if renew_feed:
                delivery_deadline(state, clock=time.time())
                state['feed_lease_renew_at'] = (now + timedelta(seconds=FEED_TASK_LEASE_RENEW_SECONDS)).isoformat()
                self.pulse(state)
                self.save(state)
                return False
            if (keyword and self.lease_capacity is not None
                    or state.get('delivery_retry_at') or state.get('completion_retry_at')):
                with self.base.connect() as db:
                    db.execute("""UPDATE sf_middle_direct_tasks SET updated_at=now()
                        WHERE task_id=%s AND status='running'""", (state['task']['id'],))
            if report_load and self.lease_capacity is None:
                self.collector.heartbeat(1)
            advanced = self.advance(state)
            if keyword and advanced is False:
                if allow_claim:
                    self.claim_during_cooldown(state)
                return False
        except Exception as exc:
            from .middle_keyword import KeywordTaskDeferred
            if isinstance(exc, KeywordTaskDeferred):
                state['retry_at'] = datetime.fromtimestamp(exc.retry_at, timezone.utc).isoformat()
                state['stage'] = 'waiting_for_keyword'
                self.save(state)
                return False
            if isinstance(exc, LeaseLost):
                if not keyword:
                    return False
                if self.lease_capacity is not None:
                    self.mark_keyword_lease_lost(state['task'])
                else:
                    state['stage'] = 'lease_lost'
                    self.save(state, 'lease_lost')
                return True
            code = getattr(exc,'code','')
            status = getattr(exc,'status_code',None)
            if not keyword and (status in (401, 403) or code == 'middle_entitlement_denied'):
                self.stop(state)
                state.update(stage='authorization_denied', failure_code='middle_entitlement_denied')
                self.save(state, 'authorization_denied')
                return True
            deadline = state.get('collection_deadline_at')
            search_rate_limited = code == 'upstream_rate_limited' and self.platform == 'google_search'
            retry_at = time.time() + retry_interval(code)
            feed_window_exhausted = (self.platform in ('google_news', 'google_trends')
                                     and deadline is not None and retry_at >= deadline)
            if (code in RETRYABLE_COLLECTION_CODES and not (search_rate_limited or feed_window_exhausted)
                    and deadline and time.time() < deadline):
                state['collection_retry_code'] = code
                state['stage'] = 'waiting_for_collection'
                state['retry_at'] = datetime.fromtimestamp(
                    min(deadline, retry_at), timezone.utc).isoformat()
                self.save(state)
                return False
            upstream_failed = bool((deadline is not None or state.get('live_hard_deadline_at') is not None)
                                   and isinstance(exc, ProductError) and code in COLLECTION_ERROR_CODES)
            invalid_task = code in ('middle_claim_mismatch', 'middle_conditions_mismatch',
                                    'invalid_parameter', 'invalid_query', 'invalid_trends_conditions',
                                    'image_max_items_exceeded', 'google_images_retired', 'middle_ingest_rejected',
                                    'middle_completion_invalid',
                                    'live_results_evidence_invalid', *DEADLINE_ERRORS)
            if upstream_failed or invalid_task or (isinstance(exc,(ValueError,KeyError,TypeError)) and not isinstance(exc,ProductError)) or (code.startswith('maps_') and code not in ('maps_geocoder_unavailable',)) or code == 'middle_controlled':
                self.stop(state)
                if code != 'middle_controlled':
                    state['failure_pending'] = True
                    state['failure_code'] = code or 'collection_failed'
                    if code:
                        state['failure_message'] = code
                    if code in ('maps_location_required','maps_location_not_found','maps_location_ambiguous',
                                'maps_location_invalid','maps_no_verifiable_output','maps_invalid_response',
                                'image_max_items_exceeded'):
                        state['failure_message'] = code+': '+str(exc)
                    self.save(state)
                    self.collector.post('/v1/collection/tasks/'+state['task']['id']+'/fail',dict(agent_id=self.collector.agent_id,message=state.get('failure_message','SearchFlow direct collection rejected or failed'),retry=False))
                state['stage'] = code or 'collection_failed'
                self.save(state,'failed')
            elif status == 409 or code == 'middle_task_missing':
                # Completed POST can have succeeded before a lost response. Do
                # not re-collect or claim completion; preserve it for diagnosis.
                self.stop(state)
                state['stage'] = 'lease_lost'
                self.save(state,'lease_lost')
            else:
                if not renew_feed:
                    delay = retry_delay(2, getattr(exc, 'retry_after', None), minimum=5)
                    state['retry_at'] = (datetime.now(timezone.utc) + timedelta(seconds=delay)).isoformat()
                self.save(state)
                LOG.warning('direct task retry platform=%s task=%s error=%s code=%s',self.platform,state['task']['id'],type(exc).__name__,code or status or '')
        return True
