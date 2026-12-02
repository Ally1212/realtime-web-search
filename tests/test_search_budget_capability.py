from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timezone
from decimal import Decimal
import os
import unittest
from unittest.mock import patch
from uuid import uuid4

import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo

from realtime.data_capability_executor import CapabilityExecutor, SourceFailure, SourceResult
from realtime.product import ProductError
from realtime.search_budget import SearchBudget
from tests import test_data_capability_executor as executor_fixture
from tests import test_data_capability_store as store_fixture
from tests.test_data_capability_facts import parameters


@unittest.skipUnless(os.getenv('TEST_DATABASE_URL'), 'requires isolated PostgreSQL')
class SharedCapabilityBudgetTests(unittest.TestCase):
    executor = executor_fixture.ExecutorTests.executor
    create = executor_fixture.ExecutorTests.create
    facts = executor_fixture.ExecutorTests.facts
    row = executor_fixture.ExecutorTests.row
    bill = executor_fixture.ExecutorTests.bill
    progress = executor_fixture.ExecutorTests.progress

    def setUp(self):
        self.root = os.environ['TEST_DATABASE_URL']
        self.schema = 'shared_source_budget_' + uuid4().hex
        with psycopg.connect(self.root) as db:
            db.execute(sql.SQL('CREATE SCHEMA {}').format(sql.Identifier(self.schema)))
        self.dsn = make_conninfo(self.root, options=f'-c search_path={self.schema}')
        with patch.dict(os.environ, {'TEST_DATABASE_URL': self.dsn}):
            store_fixture.CapabilityStoreTests.setUp(self)
        self.actor = self.executor()
        self.budget = self.actor.search_budget

    def tearDown(self):
        try:
            executor_fixture.ExecutorTests.tearDown(self)
        finally:
            with psycopg.connect(self.root) as db:
                db.execute(sql.SQL('DROP SCHEMA {} CASCADE').format(sql.Identifier(self.schema)))

    def spend_web(self, ceiling):
        self.budget.quote('google_web', 'openserp', maximum_cost=ceiling,
                          approval_ref='fixture:prior-google-call', expires_at=datetime(2099, 1, 1, tzinfo=timezone.utc))
        with self.budget.call('google_web', 'openserp', 'fixture:other-search-owner'):
            pass

    def budget_calls(self, job):
        with self.data.connect() as db:
            return db.execute('SELECT * FROM sf_search_budget_calls WHERE owner_ref=%s ORDER BY admitted_at,id',
                              (job['id'],)).fetchall()

    def guarded_source(self, calls, phases=('search',)):
        def execute(context):
            spent = Decimal(0)
            for phase in phases:
                try:
                    context.before_call(phase, '0.15')
                except ProductError as error:
                    raise SourceFailure(error.code, actual_cost=spent) from None
                calls.append((context.job_id, phase))
                context.confirm_bill(phase, self.bill(phase))
                spent += Decimal('0.1')
            return SourceResult(self.facts(context), spent)
        return execute

    def test_web_spend_denies_first_paid_hop_with_no_source_entry_or_fake_invoice(self):
        self.spend_web('49.9')
        calls = []
        self.actor.execute = self.guarded_source(calls)
        job = self.create()
        self.assertTrue(self.actor.run_once())
        failed = self.row(job)
        self.assertEqual((failed['status'], failed['error_code'], failed['actual_cost']),
                         ('failed', 'search_daily_budget_exceeded', '0'))
        self.assertEqual(calls, [])
        self.assertEqual(self.budget_calls(job), [])
        self.assertEqual(Decimal(self.budget.snapshot()['call_liability']), Decimal('49.9'))

    def test_every_paid_hop_rechecks_shared_remaining_and_preserves_the_first_bill(self):
        self.spend_web('49.8')
        calls = []
        self.actor.execute = self.guarded_source(calls, ('search', 'expand'))
        job = self.create()
        self.actor.run_once()
        failed = self.row(job)
        self.assertEqual((failed['status'], failed['error_code'], failed['actual_cost']),
                         ('failed', 'search_daily_budget_exceeded', '0.1'))
        self.assertEqual(calls, [(job['id'], 'search')])
        rows = self.budget_calls(job)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['maximum_cost'], Decimal('0.15'))
        self.assertEqual(rows[0]['actual_cost'], Decimal('0.1'))
        self.assertEqual(rows[0]['channel'], 'google_trends')
        self.assertEqual(Decimal(self.budget.snapshot()['remaining']), Decimal('0.1'))

    def test_source_callback_observes_both_committed_journals_before_entry(self):
        seen = []
        def source(context):
            context.before_call('search', '0.15')
            with self.data.connect() as independent:
                call = independent.execute('SELECT * FROM sf_search_budget_calls WHERE owner_ref=%s', (context.job_id,)).fetchone()
                attempt = independent.execute('SELECT call_attempts FROM sf_capability_dispatches WHERE job_id=%s',
                                              (context.job_id,)).fetchone()['call_attempts'][0]
            self.assertEqual(str(call['id']), attempt['search_budget_call_id'])
            self.assertEqual(call['state'], 'entered')
            seen.append('source-entered')
            context.confirm_bill('search', self.bill('search'))
            return SourceResult(self.facts(context), '0.1')
        self.actor.execute = source
        job = self.create()
        self.actor.run_once()
        self.assertEqual(self.row(job)['status'], 'succeeded')
        self.assertEqual(seen, ['source-entered'])

    def test_failed_dispatch_transaction_rolls_back_the_global_reservation(self):
        calls = []
        self.actor.execute = self.guarded_source(calls)
        job = self.create()
        original = self.budget.enter
        def abort(*args, **kwargs):
            operation = original(*args, **kwargs)
            with self.data.connect() as independent:
                self.assertIsNone(independent.execute('SELECT 1 FROM sf_search_budget_calls WHERE id=%s', (operation,)).fetchone())
            raise ProductError('fixture_dispatch_write_failed', 'synthetic transaction abort')
        with patch.object(self.budget, 'enter', side_effect=abort):
            self.actor.run_once()
        self.assertEqual(calls, [])
        self.assertEqual(self.budget_calls(job), [])
        self.assertEqual(Decimal(self.budget.snapshot()['call_liability']), 0)

    def test_explicit_retry_has_its_own_liability_and_unknown_call_is_not_replayed(self):
        calls = []
        def source(context):
            context.before_call('search', '0.15')
            calls.append('search')
            context.confirm_bill('search', self.bill('first', '0.05'))
            context.before_call('search_retry_2', '0.15')
            calls.append('search_retry_2')
            raise SourceFailure('source_transport_uncertain')
        self.actor.execute = source
        job = self.create()
        self.actor.run_once()
        rows = self.budget_calls(job)
        self.assertEqual(len(rows), 2)
        self.assertNotEqual(rows[0]['id'], rows[1]['id'])
        self.assertEqual(rows[0]['actual_cost'], Decimal('0.05'))
        self.assertIsNone(rows[1]['actual_cost'])
        self.assertEqual(self.row(job)['status'], 'reconciliation_required')
        self.assertFalse(self.executor().run_once())
        self.assertEqual(calls, ['search', 'search_retry_2'])
        self.assertEqual(Decimal(SearchBudget(self.data).snapshot()['call_liability']), Decimal('0.2'))

    def test_unknown_invoice_is_held_then_late_receipt_repairs_both_ledgers_once(self):
        seen = []
        def source(context):
            context.before_call('search', '0.15')
            seen.append(context)
            context.confirm_bill('search', self.bill('search'))
            return SourceResult(self.facts(context), '0.1')
        self.actor.execute = source
        job = self.create()
        with patch.object(self.budget, 'reconcile', side_effect=ProductError('search_budget_unavailable', 'fixture outage', 503)):
            self.actor.run_once()
        self.assertEqual(self.row(job)['status'], 'reconciliation_required')
        self.assertIsNone(self.row(job)['actual_cost'])
        self.assertIsNone(self.budget_calls(job)[0]['actual_cost'])
        self.assertEqual(Decimal(self.budget.snapshot()['call_liability']), Decimal('0.15'))
        for _ in range(2):
            self.assertEqual(seen[0].confirm_bill('search', self.bill('search')), '0.1')
        self.assertEqual(self.budget_calls(job)[0]['actual_cost'], Decimal('0.1'))
        self.assertEqual(self.progress(job)['confirmed_call_cost'], '0.1')
        self.assertFalse(self.actor.run_once())
        self.assertEqual(len(seen), 1)

    def test_provider_overbill_commits_the_real_charge_and_stops_all_search_channels(self):
        def source(context):
            context.before_call('search', '0.1')
            context.confirm_bill('search', self.bill('overrun', '0.2'))
            with self.assertRaises(ProductError):
                context.before_call('expand', '0.1')
            raise SourceFailure('source_call_budget_exceeded', actual_cost='0.2')
        self.actor.execute = source
        job = self.create()
        self.actor.run_once()
        self.assertEqual(self.row(job)['actual_cost'], '0.2')
        self.assertEqual(self.progress(job)['confirmed_call_cost'], '0.2')
        self.assertEqual(self.budget_calls(job)[0]['actual_cost'], Decimal('0.2'))
        self.assertFalse(self.budget.snapshot()['enabled'])
        with self.assertRaises(ProductError) as error:
            self.budget.enter('google_web', 'openserp', 'unrelated-owner')
        self.assertEqual(error.exception.code, 'search_budget_disabled')

    def test_global_invoice_survives_local_receipt_commit_failure_and_repairs_without_replay(self):
        seen = []
        connect = self.data.connect
        depth = 0
        failed = False
        @contextmanager
        def fail_local_commit():
            nonlocal depth, failed
            depth += 1
            try:
                with connect() as db:
                    yield db
                    if depth == 1 and not failed:
                        receipt = db.execute('SELECT billing_parts FROM sf_capability_dispatches WHERE job_id=%s',
                                             (seen[0].job_id,)).fetchone()
                        if receipt and receipt['billing_parts']:
                            failed = True
                            raise RuntimeError('fixture local receipt commit failed')
            finally:
                depth -= 1
        def source(context):
            seen.append(context)
            context.before_call('search', '0.15')
            with patch.object(self.data, 'connect', side_effect=fail_local_commit):
                context.confirm_bill('search', self.bill('search'))
            return SourceResult(self.facts(context), '0.1')
        self.actor.execute = source
        job = self.create()
        self.actor.run_once()
        self.assertTrue(failed)
        self.assertEqual(self.row(job)['status'], 'reconciliation_required')
        self.assertEqual(self.budget_calls(job)[0]['actual_cost'], Decimal('0.1'))
        self.assertIsNone(self.progress(job)['confirmed_call_cost'])
        self.assertEqual(Decimal(self.budget.snapshot()['call_liability']), Decimal('0.1'))
        self.assertEqual(seen[0].confirm_bill('search', self.bill('search')), '0.1')
        self.assertEqual(self.progress(job)['confirmed_call_cost'], '0.1')
        self.assertFalse(self.actor.run_once())
        self.assertEqual(len(seen), 1)

    def test_no_automatic_fx_conversion_allows_an_unverified_currency_call(self):
        calls = []
        self.grants['trends_history']['currency'] = 'EUR'
        self.data.configure_budget(self.tenant, 'EUR', '100', '100')
        self.actor.execute = self.guarded_source(calls)
        job = self.data.create(self.tenant, parameters(), 'currency', self.grants['trends_history'], '0.5', 'EUR')
        self.actor.run_once()
        self.assertEqual(self.row(job)['error_code'], 'search_currency_unverified')
        self.assertEqual(calls, [])
        self.assertEqual(self.budget_calls(job), [])

    def test_legacy_or_incomplete_global_links_cannot_fund_another_phase(self):
        def source(context):
            context.before_call('search', '0.15')
            context.confirm_bill('search', self.bill('search'))
            with self.data.connect() as db:
                db.execute("UPDATE sf_capability_dispatches SET call_attempts=jsonb_set(call_attempts,'{0}',(call_attempts->0)-'search_budget_call_id') WHERE job_id=%s",
                           (context.job_id,))
            with self.assertRaises(ProductError) as error:
                context.before_call('expand', '0.15')
            self.assertEqual(error.exception.code, 'search_budget_legacy_unreconciled')
            raise SourceFailure(error.exception.code, actual_cost='0.1')
        self.actor.execute = source
        job = self.create()
        self.actor.run_once()
        self.assertEqual(self.row(job)['status'], 'failed')
        self.assertEqual(len(self.budget_calls(job)), 1)

    def test_two_tenants_and_account_scopes_cannot_each_use_the_remaining_global_money(self):
        self.spend_web('49.8')
        other_tenant = 'other-' + uuid4().hex
        self.data.configure_budget(other_tenant, 'USD', '100', '100')
        calls = []
        self.actor.execute = self.guarded_source(calls)
        other = CapabilityExecutor(self.data, lambda tenant, capability: self.grants[capability],
            capability='trends_history', provider=self.tenant, scope=other_tenant,
            execute=self.guarded_source(calls), interval_seconds=0)
        other.initialize()
        self.executors.append(other)
        own_job = self.create()
        foreign_job = self.data.create(other_tenant, parameters(), 'second-owner', self.grants['trends_history'], '0.5', 'USD')
        with ThreadPoolExecutor(2) as pool:
            own = pool.submit(self.actor.run_once, target_tenant_id=self.tenant, target_job_id=own_job['id'])
            foreign = pool.submit(other.run_once, target_tenant_id=other_tenant, target_job_id=foreign_job['id'])
            self.assertTrue(own.result(timeout=5))
            self.assertTrue(foreign.result(timeout=5))
        states = [self.row(own_job)['status'], self.data.get(other_tenant, foreign_job['id'])['status']]
        self.assertCountEqual(states, ['succeeded', 'failed'])
        self.assertEqual(len(calls), 1)
        self.assertEqual(Decimal(self.budget.snapshot()['call_liability']), Decimal('49.9'))
