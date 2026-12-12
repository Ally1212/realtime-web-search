"""Single leader for manually requested Maps searches, separate from SERP worker."""
import os
import time
import logging
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from datetime import datetime, timezone
from dataclasses import replace
from functools import partial
from .product import ProductError, ProductStore
from .google_local_jobs import LocalJobStore, SCHEMA
from .middle_maps_runtime import MapsPhases, process_middle_pending
from .middle_platform_client import MapsMiddlePlatformClient
from .middle_maps_collector import MapsCollector
from .middle_maps_contract import CAPABILITIES
from .maps_provider import check_review_runtime, config, search
from pathlib import Path


def active_maps_load(base, *, agent_id=''):
    with base.connect() as db:
        return db.execute("""SELECT
            (SELECT count(*) FROM sf_google_local_jobs WHERE status='running' AND middle_state ? 'task') +
            (SELECT count(*) FROM sf_middle_direct_tasks
             WHERE source_platform='google_maps' AND status='running'
             AND (%s='' OR coalesce(state #>> '{task,leased_by}', '') IN ('', %s))) AS load
            """, (agent_id, agent_id)).fetchone()['load']


class ParallelMapsRunner:
    def __init__(self, base, phases, direct, lanes, executor):
        self.base, self.phases, self.direct = base, phases, direct
        self.lanes, self.executor = lanes, executor
        self.jobs = {}
        self.direct_jobs = {}
        self.next_keyword_claim = 0

    def tick(self):
        for job_id, future in list(self.jobs.items()):
            if future.done():
                del self.jobs[job_id]
                self.check_step(future)
        for task_id, future in list(self.direct_jobs.items()):
            if future.done():
                del self.direct_jobs[task_id]
                self.check_step(future)
        with self.base.connect() as db:
            active = db.execute("""SELECT id, middle_state->'task' IS NOT NULL AS bound,
                middle_state->>'retry_not_before' AS retry_at
                FROM sf_google_local_jobs WHERE status='running' ORDER BY created_at,id""").fetchall()
            queued = db.execute("SELECT EXISTS(SELECT 1 FROM sf_google_local_jobs WHERE status='queued') AS pending").fetchone()['pending']
            direct = db.execute("""SELECT task_id,state->>'retry_at' AS retry_at,
                state #>> '{task,task_type}' = 'keyword_search' AS keyword FROM sf_middle_direct_tasks
                WHERE source_platform='google_maps' AND status='running'
                AND coalesce(state #>> '{task,leased_by}', '') IN ('', %s)
                ORDER BY updated_at,task_id""", (self.phases.collector.agent_id,)).fetchall()

        now = datetime.now(timezone.utc)
        for row in direct:
            if len(self.jobs) + len(self.direct_jobs) >= self.lanes:
                break
            if row['task_id'] not in self.direct_jobs and (row.get('keyword') or self.ready(row, now)):
                self.direct_jobs[row['task_id']] = self.executor.submit(
                    self.direct.poll, allow_claim=False, task_id=row['task_id'])
        for row in active:
            if len(self.jobs) + len(self.direct_jobs) >= self.lanes:
                break
            if row['bound'] and row['id'] not in self.jobs and self.ready(row, now):
                self.jobs[row['id']] = self.executor.submit(self.step, row['id'])

        spare_lanes = self.lanes - len(active) - len(direct)
        if (not queued and spare_lanes > 0
                and 'keyword_search' in self.phases.collector.supported_task_types
                and not any(row['keyword'] for row in direct)):
            if self.claim_keyword():
                spare_lanes -= 1
        awaiting = next((row for row in active if not row['bound']), None)
        if awaiting:
            if (awaiting['id'] not in self.jobs and self.ready(awaiting, now)
                    and len(self.jobs) + len(self.direct_jobs) < self.lanes):
                self.jobs[awaiting['id']] = self.executor.submit(
                    self.step, awaiting['id'], prepare_only=True)
        elif queued and len(active) + len(direct) < self.lanes:
            with self.base.connect() as db:
                row = db.execute("""UPDATE sf_google_local_jobs SET status='running',started_at=now()
                    WHERE id=(SELECT id FROM sf_google_local_jobs WHERE status='queued'
                              ORDER BY created_at,id LIMIT 1 FOR UPDATE SKIP LOCKED)
                    RETURNING id""").fetchone()
            if row:
                self.jobs[row['id']] = self.executor.submit(self.step, row['id'], prepare_only=True)
        elif not active and not queued and spare_lanes > 0:
            tasks = self.phases.collector.post('/v1/collection/tasks/claim', dict(
                agent_id=self.phases.collector.agent_id,
                supported_task_types=['live_query'],
                supported_platforms=['google_maps'], supported_dataset_ids=['google_maps_raw'],
                declared_capabilities=CAPABILITIES,
                limit=min(spare_lanes, 10))).get('tasks') or []
            for task in tasks:
                self.direct.accept(task)

    def claim_keyword(self):
        now = time.monotonic()
        if now < self.next_keyword_claim:
            return None
        self.next_keyword_claim = now + 15
        try:
            return self.direct.claim(['keyword_search'])
        except ProductError as exc:
            self.next_keyword_claim = time.monotonic() + max(15, getattr(exc, 'retry_after', 0))
            logging.warning('Maps keyword claim deferred code=%s', exc.code)
            return None

    def step(self, job_id, *, prepare_only=False):
        with self.base.connect() as db:
            job = db.execute("SELECT * FROM sf_google_local_jobs WHERE id=%s AND status='running'", (job_id,)).fetchone()
        if job and (prepare_only or (job.get('middle_state') or {}).get('task')):
            process_middle_pending(self.base, self.phases, rows=[job], prepare_only=prepare_only)

    @staticmethod
    def ready(row, now):
        return not row['retry_at'] or datetime.fromisoformat(row['retry_at']) <= now

    @staticmethod
    def check_step(future):
        try:
            future.result()
        except Exception:
            logging.exception('Maps execution step failed')


def main():
    os.environ['SEARCHFLOW_MAPS_WORKER']='true'
    store=ProductStore(os.environ['DATABASE_URL'])
    settings = config()
    lanes = settings.get('execution_concurrency', 1)
    if type(lanes) is not int or not 1 <= lanes <= 100:
        raise ValueError('Maps execution_concurrency must be an integer from 1 to 100')
    base_url = settings.get('middle_base_url')
    if not base_url:
        raise RuntimeError('Maps middle endpoint is required; local fallback is disabled')
    keyword_enabled = settings.get('keyword_monitoring_enabled') is True
    if keyword_enabled:
        check_review_runtime(settings)
    consumer = Path(settings.get('consumer_key_file', '/app/state/private/maps-middle-consumer-key')).read_text().strip()
    collector = Path(settings.get('collector_key_file', '/app/state/private/maps-middle-collector-key')).read_text().strip()
    task_types = ('live_query', 'keyword_search') if keyword_enabled else ('live_query',)
    phases = MapsPhases(middle=MapsMiddlePlatformClient(base_url, consumer),
                        collector=MapsCollector(base_url, collector, max_concurrency=lanes,
                                                load=partial(active_maps_load, store.base) if lanes > 1 else None,
                                                supported_task_types=task_types),
                        save=LocalJobStore(store.base).save_middle_state, search=search, manage_agent=lanes == 1)
    with store.base.connect() as db:db.execute(SCHEMA)
    with store.base.connect() as leader, ExitStack() as resources:
        if not leader.execute('SELECT pg_try_advisory_lock(20261111,21) acquired').fetchone()['acquired']:
            raise RuntimeError('Maps worker already running')
        leader.commit()
        from .middle_direct import DirectTasks
        from .config import Config
        direct_config = replace(Config(), default_proxy_profile='direct', whale_source_platform='google_maps',
                                whale_dataset_id='google_maps_raw', whale_supported_task_types=task_types)
        direct = DirectTasks(store.base, phases.collector, source='google_maps', search=search,
                             config=direct_config)
        phases.direct = direct
        phases.collector.register()
        runner = None
        if lanes > 1:
            phases.collector.load = partial(active_maps_load, store.base, agent_id=phases.collector.agent_id)
            executor = resources.enter_context(ThreadPoolExecutor(max_workers=lanes, thread_name_prefix='maps'))
            runner = ParallelMapsRunner(store.base, phases, direct, lanes, executor)
        logging.warning('Maps runner ready execution_concurrency=%s collector=%s', lanes, phases.collector.agent_id)
        next_heartbeat = 0
        while True:
            try:
                if time.monotonic() >= next_heartbeat:
                    busy = False
                    if runner is None:
                        with store.base.connect() as db:
                            busy = db.execute("SELECT EXISTS(SELECT 1 FROM sf_google_local_jobs WHERE status='running') busy").fetchone()['busy']
                    phases.collector.heartbeat(int(busy))
                    next_heartbeat = time.monotonic() + 15
                if runner is not None:
                    runner.tick()
                else:
                    with store.base.connect() as db:
                        local_busy = db.execute("SELECT EXISTS(SELECT 1 FROM sf_google_local_jobs WHERE status IN('queued','running')) busy").fetchone()['busy']
                    if not direct.poll(allow_claim=not local_busy):
                        process_middle_pending(store.base, phases)
            except Exception:logging.exception('Maps queue iteration failed')
            time.sleep(2)

if __name__=='__main__':main()
