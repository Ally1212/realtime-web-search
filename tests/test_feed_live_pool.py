from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import os
import threading
from unittest.mock import Mock
from uuid import uuid4

import psycopg
from psycopg import sql
import pytest

from realtime.feed_live_pool import FeedLivePool
from realtime.middle_direct import DirectTasks, SCHEMA
from realtime.middle_live_runtime import LiveRunner


@pytest.fixture
def database():
    dsn = os.getenv("TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("requires isolated PostgreSQL")
    schema = "feed_pool_" + uuid4().hex
    create_schema = sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema))
    drop_schema = sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema))
    connections = threading.BoundedSemaphore(12)
    @contextmanager
    def connect():
        with connections, psycopg.connect(dsn, options=f"-c search_path={schema}",
                             client_encoding="UTF8", row_factory=psycopg.rows.dict_row) as db:
            yield db

    with psycopg.connect(dsn) as db:
        db.execute(create_schema)
    try:
        with connect() as db:
            db.execute(SCHEMA)
            db.execute("""CREATE TABLE sf_jobs (id int, status text, parameters jsonb, response jsonb,
                        deadline_at timestamptz, created_at timestamptz DEFAULT now())""")
        yield Mock(connect=connect)
    finally:
        with psycopg.connect(dsn) as db:
            db.execute(drop_schema)


@pytest.mark.parametrize("platform", ["google_news", "google_trends"])
def test_hundred_tasks_overlap_then_release_one_slot(database, platform):
    collector = Mock(agent_id="test-agent")
    collector.post.return_value = {"tasks": []}
    runner = Mock(collector=collector)
    direct = DirectTasks(database, collector, source=platform)
    scheduler = FeedLivePool(runner, direct, 100)
    started = set()
    lock = threading.Lock()
    ready = threading.Event()
    release = threading.Event()

    def advance(state):
        with lock:
            task_id = state["task"]["id"]
            assert task_id not in started
            started.add(task_id)
            if len(started) == 100:
                ready.set()
        assert release.wait(15)
        direct.save(state, "succeeded")

    direct.advance = advance
    with database.connect() as db:
        db.execute("""INSERT INTO sf_middle_direct_tasks(task_id,source_platform,state)
            SELECT item::text, %s, jsonb_build_object('task',jsonb_build_object('id',item::text))
             FROM generate_series(1,101) item""", (platform,))
    with ThreadPoolExecutor(max_workers=100) as workers:
        try:
            scheduler.tick(workers)
            assert ready.wait(12), [(key, repr(future.exception())) for key, future
                                    in scheduler.active.items() if future.done()][:5]
            assert len(scheduler.active) == len(started) == 100
            scheduler.tick(workers)
            assert len(started) == 100
            assert not collector.post.called
        finally:
            release.set()
        for future in list(scheduler.active.values()):
            assert future.result(timeout=15)
        scheduler.tick(workers)
        assert len(scheduler.active) == 1
        assert next(iter(scheduler.active.values())).result(timeout=10)
    assert len(started) == 101
    with database.connect() as db:
        assert db.execute("SELECT count(*) AS count FROM sf_middle_direct_tasks WHERE status='succeeded'").fetchone()["count"] == 101


@pytest.mark.parametrize("platform", ["google_news", "google_trends"])
def test_foreign_leases_do_not_block_claims_or_resume(database, platform):
    collector = Mock(agent_id="test-agent")
    collector.post.return_value = {"tasks": []}
    runner = Mock(collector=collector)
    direct = DirectTasks(database, collector, source=platform)
    scheduler = FeedLivePool(runner, direct, 1)
    with database.connect() as db:
        db.execute("""INSERT INTO sf_middle_direct_tasks(task_id,source_platform,state)
            VALUES ('foreign', %s, '{"task":{"id":"foreign","leased_by":"other"}}')""", (platform,))
        db.execute("""INSERT INTO sf_jobs(id,status,parameters,response,deadline_at)
            VALUES (1,'running',jsonb_build_object('provider','middle','source',%s::text),
                    '{"task":{"id":"foreign-job","leased_by":"other"}}', now() + interval '1 minute')""",
                   (platform,))
    executor = Mock()
    scheduler.tick(executor)
    executor.submit.assert_not_called()
    collector.heartbeat.assert_called_once_with(0)
    assert collector.post.call_args.args[1]["limit"] == 1


@pytest.mark.parametrize("platform", ["google_news", "google_trends"])
def test_claim_is_scoped_and_bounded_by_existing_load(platform):
    collector = Mock(agent_id="test-agent")
    collector.post.return_value = {"tasks": [{"id": "test"}]}
    runner = Mock(collector=collector)
    runner.config.whale_dataset_id = "dataset"
    direct = Mock(platform=platform)
    scheduler = FeedLivePool(runner, direct, 100)
    assert not scheduler.claim(0)
    assert scheduler.claim(2)
    assert not scheduler.claim(2)
    path, payload = collector.post.call_args.args
    assert path == "/v1/collection/tasks/claim"
    assert payload["limit"] == 2
    assert payload["supported_platforms"] == [platform]
    assert payload["supported_dataset_ids"] == ["dataset"]
    direct.accept.assert_called_once_with({"id": "test"})


def test_parallel_website_job_continues_with_its_assigned_lease():
    runner = object.__new__(LiveRunner)
    runner.source = "google_news"
    runner.middle = Mock()
    runner.middle.status.return_value = {"platform_status": "collecting"}
    runner.collector, runner.heartbeat, runner.collect = Mock(), Mock(), Mock()
    deadline = datetime.now(timezone.utc) + timedelta(minutes=5)
    job = dict(id="local", status="running", deadline_at=deadline, response=dict(
        middle_query_id="query", platform_task_ids=["task"],
        task=dict(id="task", payload=dict(deadline_at=deadline.isoformat())),
        collection_retry_at=deadline.timestamp() - 20,
    ))
    runner.advance(job, parallel=True)
    runner.heartbeat.assert_called_once_with(job, job["response"])
    runner.collect.assert_not_called()
    runner.collector.register.assert_not_called()
