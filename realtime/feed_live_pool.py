import logging
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from threading import Lock, local

import requests

from .middle_ingest import collector_capabilities, retry_delay
from .product import ProductError


LOG = logging.getLogger(__name__)


class WorkerSessions:
    def __init__(self, minimum_interval=0):
        self.local = local()
        self.lock = Lock()
        self.minimum_interval = minimum_interval
        self.next_request = 0

    def request(self, method, url, **options):
        if self.minimum_interval:
            with self.lock:
                now = time.monotonic()
                start = max(now, self.next_request)
                self.next_request = start + self.minimum_interval
            if start > now:
                time.sleep(start - now)
        session = getattr(self.local, "session", None)
        if session is None:
            session = self.local.session = requests.Session()
        return session.request(method, url, **options)

    def post(self, url, **options):
        return self.request("POST", url, **options)

    def get(self, url, **options):
        return self.request("GET", url, **options)


class FeedLivePool:
    def __init__(self, runner, direct, lanes):
        self.runner = runner
        self.direct = direct
        self.lanes = lanes
        self.platform = direct.platform
        self.active = {}
        self.admitting = set()
        self.retry_at = {}
        self.next_claim = 0
        self.next_heartbeat = 0

    def snapshot(self):
        with self.direct.base.connect() as db:
            website = db.execute("""
                SELECT * FROM sf_jobs
                 WHERE parameters->>'provider'='middle' AND parameters->>'source'=%s
                   AND coalesce(response #>> '{task,leased_by}', '') IN ('', %s)
                   AND (status IN ('queued','running') OR
                        (status='cancelled' AND response ? 'middle_query_id'
                         AND response->>'stage' IS DISTINCT FROM 'cancelled_synced'))
                 ORDER BY (response ? 'task') DESC NULLS LAST, created_at, id
                 LIMIT %s
            """, (self.platform, self.runner.collector.agent_id, self.lanes * 2)).fetchall()
            direct = db.execute("""
                SELECT task_id, state->>'stage' AS stage,
                       (coalesce((state->>'retry_at')::timestamptz, now()) <= now()
                        OR (state->>'stage' = 'waiting_for_collection'
                            AND coalesce((state->>'feed_lease_renew_at')::timestamptz, now()) <= now())) AS ready
                  FROM sf_middle_direct_tasks
                 WHERE source_platform=%s AND status='running'
                   AND coalesce(state #>> '{task,leased_by}', '') IN ('', %s)
                 ORDER BY updated_at, task_id
            """, (self.platform, self.runner.collector.agent_id)).fetchall()
        return website, direct

    def claim(self, available):
        if available <= 0 or self.admitting or time.monotonic() < self.next_claim:
            return False
        self.next_claim = time.monotonic() + 2
        try:
            tasks = self.runner.collector.post("/v1/collection/tasks/claim", dict(
                agent_id=self.runner.collector.agent_id, supported_task_types=["live_query"],
                supported_platforms=[self.platform],
                supported_dataset_ids=[self.runner.config.whale_dataset_id],
                declared_capabilities=collector_capabilities(self.platform),
                limit=min(available, 4),
            )).get("tasks") or []
        except (RuntimeError, ProductError, requests.RequestException) as exc:
            self.next_claim = time.monotonic() + retry_delay(2, getattr(exc, "retry_after", None), minimum=5)
            LOG.warning("Feed claim deferred source=%s error=%s", self.platform, type(exc).__name__)
            return False
        for task in tasks:
            self.direct.accept(task)
        return bool(tasks)

    def reap(self):
        for target, future in tuple(self.active.items()):
            if not future.done():
                continue
            del self.active[target]
            self.admitting.discard(target)
            self.retry_at[target] = time.monotonic() + 3
            try:
                future.result()
            except Exception as exc:
                LOG.warning("Feed live step source=%s type=%s error=%s code=%s",
                            self.platform, target[0], type(exc).__name__,
                            getattr(exc, "code", "") or getattr(exc, "status_code", ""))

    def tick(self, executor):
        self.reap()
        website, direct = self.snapshot()
        owned = sum(bool((job["response"] or {}).get("task")) and
                    (job["response"] or {}).get("stage") != "readback_pending" for job in website)
        load = len(direct) + owned
        if time.monotonic() >= self.next_heartbeat:
            self.runner.collector.heartbeat(load)
            self.next_heartbeat = time.monotonic() + 10
        if self.claim(self.lanes - load):
            website, direct = self.snapshot()
        self.retry_at = {key: until for key, until in self.retry_at.items() if until > time.monotonic()}
        for task in direct:
            target = ("direct", task["task_id"])
            if len(self.active) >= self.lanes:
                break
            if task["ready"] and target not in self.active and target not in self.retry_at:
                self.active[target] = executor.submit(self.direct.poll, allow_claim=False,
                                                      task_id=task["task_id"], report_load=False)
        pending = len(direct) + sum(bool((job["response"] or {}).get("middle_query_id"))
                                    and (job["response"] or {}).get("stage") != "readback_pending"
                                    for job in website)
        for job in website:
            target = ("website", job["id"])
            state = job["response"] or {}
            if len(self.active) >= self.lanes:
                break
            if target in self.active or target in self.retry_at:
                continue
            inactive = job["status"] == "cancelled" or job["deadline_at"] <= datetime.now(timezone.utc)
            if not state.get("task") and not inactive and state.get("stage") != "readback_pending":
                if state.get("middle_query_id") or pending >= self.lanes or self.admitting:
                    continue
                pending += 1
                self.admitting.add(target)
            self.active[target] = executor.submit(self.runner.advance, job, parallel=True)

    def run(self):
        self.runner.collector.max_concurrency = self.lanes
        self.runner.collector.session = WorkerSessions()
        self.direct.report_collector_heartbeat = False
        consumer_sessions = WorkerSessions(minimum_interval=2.1)
        self.runner.middle._session = consumer_sessions
        self.runner.reader._session = consumer_sessions
        self.runner.collector.register()
        LOG.info("middle live source=%s collection_slots=%s", self.platform, self.lanes)
        with ThreadPoolExecutor(max_workers=self.lanes, thread_name_prefix="feed-live") as executor:
            while True:
                try:
                    self.tick(executor)
                except (RuntimeError, ProductError, requests.RequestException) as exc:
                    LOG.warning("Feed scheduler deferred source=%s error=%s", self.platform, type(exc).__name__)
                    time.sleep(4)
                time.sleep(1)
