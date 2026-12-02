from contextlib import contextmanager, nullcontext
import os
from threading import Event, Thread
import time
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo

from realtime.campaign_store import CampaignStore
from realtime.config import Config
from realtime.middle_live_runtime import LiveRunner
from realtime.product import ProductStore
from realtime.serp_console import ConsoleStore


@unittest.skipUnless(os.getenv('TEST_DATABASE_URL'), 'requires isolated PostgreSQL')
class WebQueueWakeupTests(unittest.TestCase):
    def setUp(self):
        self.root = os.environ['TEST_DATABASE_URL']
        self.schema = 'queue_wakeup_' + uuid4().hex
        with psycopg.connect(self.root) as db:
            db.execute(sql.SQL('CREATE SCHEMA {}').format(sql.Identifier(self.schema)))
        self.dsn = make_conninfo(self.root, options=f'-c search_path={self.schema}')
        self.base = CampaignStore(self.dsn)
        self.config = Config(database_url=self.dsn, default_proxy_profile='direct')
        console = ConsoleStore(self.dsn)
        console.initialize()
        console.initialize_console(self.config)
        self.store = ProductStore(self.dsn)
        self.store.initialize()
        account = self.store.create_account(dict(name='queue test', monthly_limit=5, concurrency=5))
        self.owner = self.store.authenticate(account['api_key'], rate_limit=False)

    def tearDown(self):
        self.base.pool.close()
        with psycopg.connect(self.root) as db:
            db.execute(sql.SQL('DROP SCHEMA {} CASCADE').format(sql.Identifier(self.schema)))

    def test_insert_commit_wakes_the_actual_idle_runner_without_waiting_for_poll(self):
        idle, dispatched, stop = Event(), Event(), Event()
        failures = []
        observed = []
        runner = object.__new__(LiveRunner)
        runner.source = 'google_web'
        runner.config = self.config
        runner.store = self.store
        runner.middle = Mock(base_url='https://middle.invalid', _key='fixture')
        runner.collector = Mock()
        runner.collector.heartbeat.side_effect = lambda *_: idle.set()
        runner.realtime_precollection = nullcontext
        runner.handle_step_error = Mock()
        connect = self.store.base.connect

        @contextmanager
        def stoppable_connection():
            if stop.is_set():
                raise KeyboardInterrupt()
            with connect() as db:
                yield db

        def advance(job, **_):
            observed.append(job)
            dispatched.set()
            raise KeyboardInterrupt()

        def run():
            try:
                runner.run()
            except KeyboardInterrupt:
                pass
            except BaseException as error:
                failures.append(error)

        runner.advance = advance
        with (patch.dict(os.environ, SEARCHFLOW_WEB_COLLECTION_SLOTS='2'),
              patch.object(self.store.base, 'connect', side_effect=stoppable_connection),
              patch('realtime.middle_direct.DirectTasks') as direct):
            direct.return_value.poll.return_value = False
            direct.return_value.has_ready.return_value = False
            thread = Thread(target=run, daemon=True)
            thread.start()
            try:
                self.assertTrue(idle.wait(2), failures)
                started = time.monotonic()
                job_id, reused = self.store.submit(self.owner, {'query': 'battery'}, 'wakeup', self.config)
                self.assertFalse(reused)
                self.assertTrue(dispatched.wait(6), 'committed job was never dispatched')
                elapsed = time.monotonic() - started
                print(f'committed_to_dispatch_seconds={elapsed:.6f}')
                self.assertLess(elapsed, 1, 'committed job remained asleep in the polling delay')
                self.assertEqual(str(observed[0]['id']), job_id)
                self.assertFalse(failures)
            finally:
                stop.set()
                thread.join(7)
                self.assertFalse(thread.is_alive())

    def test_notifications_are_commit_bound_private_and_idempotent(self):
        with psycopg.connect(self.dsn, autocommit=True) as listener, self.base.connect() as producer:
            listener.execute('LISTEN searchflow_web_jobs')
            job_id, _ = self.store.submit(self.owner, {'query': 'private query'}, 'commit',
                                          self.config, _db=producer)
            self.assertEqual(list(listener.notifies(timeout=0.03, stop_after=1)), [])
            producer.commit()
            notifications = list(listener.notifies(timeout=0.5, stop_after=1))
            self.assertEqual([(event.channel, event.payload) for event in notifications],
                             [('searchflow_web_jobs', 'new_web_job')])
            self.assertNotIn(job_id, str(notifications))
            self.assertNotIn('private query', str(notifications))
            self.assertEqual(self.store.submit(self.owner, {'query': 'private query'}, 'commit',
                                              self.config), (job_id, True))
            self.assertEqual(list(listener.notifies(timeout=0.03, stop_after=1)), [])
            self.store.submit(self.owner, {'query': 'rolled back'}, 'rollback', self.config, _db=producer)
            producer.rollback()
            self.assertEqual(list(listener.notifies(timeout=0.03, stop_after=1)), [])
            self.store.submit(self.owner, {'query': 'news', 'source': 'google_news'}, 'news', self.config)
            self.assertEqual(list(listener.notifies(timeout=0.03, stop_after=1)), [])

    def test_buffered_notification_is_not_lost_and_timeout_preserves_polling(self):
        from realtime.middle_live_runtime import wait_for_web_queue, web_queue_listener

        with psycopg.connect(self.dsn, autocommit=True) as listener:
            with web_queue_listener(listener, True):
                self.store.submit(self.owner, {'query': 'battery'}, 'buffered', self.config)
                listener.execute('SELECT 1')
                started = time.monotonic()
                wait_for_web_queue(listener, 1)
                self.assertLess(time.monotonic() - started, 0.5)
                started = time.monotonic()
                wait_for_web_queue(listener, 0.05)
                elapsed = time.monotonic() - started
                self.assertGreaterEqual(elapsed, 0.04)
                self.assertLess(elapsed, 0.5)
            self.assertEqual(listener.execute('SELECT * FROM pg_listening_channels()').fetchall(), [])

    def test_listener_unsubscribes_after_a_runner_error(self):
        from realtime.middle_live_runtime import web_queue_listener

        with psycopg.connect(self.dsn, autocommit=True) as listener:
            with self.assertRaisesRegex(RuntimeError, 'fixture'):
                with web_queue_listener(listener, True):
                    raise RuntimeError('fixture')
            self.assertEqual(listener.execute('SELECT * FROM pg_listening_channels()').fetchall(), [])
            with web_queue_listener(listener, False):
                self.assertEqual(listener.execute('SELECT * FROM pg_listening_channels()').fetchall(), [])
