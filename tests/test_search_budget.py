from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import os
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo
from psycopg.rows import dict_row
import pytest
import requests

from realtime.discovery import SearchDiscovery, SearchResult
from realtime.google_autocomplete import collect
from realtime.product import ProductError
from realtime.search_budget import SearchBudget, money


@pytest.mark.parametrize('value', [True, 0.01, 'NaN', 'Infinity', '-1', '0.0000000001', None])
def test_money_does_not_round_floats_or_accept_nonfinite_costs(value):
    with pytest.raises(ProductError):
        money(value)


@pytest.fixture
def budget():
    if not os.getenv('TEST_DATABASE_URL'):
        pytest.skip('requires isolated PostgreSQL')
    root = os.environ['TEST_DATABASE_URL']
    schema = 'search_budget_' + uuid4().hex
    with psycopg.connect(root) as db:
        db.execute(sql.SQL('CREATE SCHEMA {}').format(sql.Identifier(schema)))
    dsn = make_conninfo(root, options=f'-c search_path={schema}')
    base = SimpleNamespace(connect=lambda: psycopg.connect(dsn, row_factory=dict_row))
    ledger = SearchBudget(base, clock=lambda: ledger.test_now)
    ledger.test_now = datetime(2026, 11, 28, 12, tzinfo=timezone.utc)
    ledger.initialize()
    try:
        yield ledger
    finally:
        with psycopg.connect(root) as db:
            db.execute(sql.SQL('DROP SCHEMA {} CASCADE').format(sql.Identifier(schema)))


def configure(budget, *, fixed='5', ceiling='9', channel='google_web', provider='openserp'):
    budget.configure(daily_limit='50', daily_fixed_cost=fixed, approval_ref='fixture:isolated-only')
    budget.quote(channel, provider, maximum_cost=ceiling, approval_ref='fixture:complete-invocation',
                 expires_at=budget.test_now + timedelta(days=30))


def test_absent_policy_or_quote_blocks_before_any_source_entry(budget):
    discovery = SearchDiscovery(search_budget=budget, search_budget_owner_ref='fixture')
    try:
        with patch.object(discovery.transport, '_fetch') as upstream:
            with pytest.raises(ProductError) as error:
                discovery.transport.fetch('openserp', 'battery', 1, None)
            assert error.value.code == 'search_budget_not_configured'
            budget.configure(daily_limit='50', daily_fixed_cost='0', approval_ref='fixture')
            with pytest.raises(ProductError) as error:
                discovery.transport.fetch('openserp', 'battery', 1, None)
            assert error.value.code == 'search_cost_unverified'
            upstream.assert_not_called()
    finally:
        discovery.close()


def test_global_fifty_dollar_cap_is_atomic_across_owners_channels_and_instances(budget):
    configure(budget)
    budget.quote('google_autocomplete', 'google_firefox', maximum_cost='9', approval_ref='fixture',
                 expires_at=budget.test_now + timedelta(days=1))

    def attempt(index):
        independent = SearchBudget(budget.base, clock=lambda: budget.test_now)
        channel, provider = ('google_web', 'openserp') if index % 2 else ('google_autocomplete', 'google_firefox')
        try:
            with independent.call(channel, provider, 'owner-' + str(index)):
                return 'entered'
        except ProductError as error:
            return error.code

    with ThreadPoolExecutor(max_workers=12) as pool:
        results = list(pool.map(attempt, range(12)))
    assert results.count('entered') == 5
    assert results.count('search_daily_budget_exceeded') == 7
    snapshot = SearchBudget(budget.base, clock=lambda: budget.test_now).snapshot()
    assert Decimal(snapshot['daily_fixed_cost']) + Decimal(snapshot['call_liability']) == 50
    assert Decimal(snapshot['remaining']) == 0
    with budget.base.connect() as db:
        assert db.execute('SELECT count(*) AS count FROM sf_search_budget_calls').fetchone()['count'] == 5


def test_unknown_transport_outcomes_stay_held_across_restart_and_utc_rollover(budget):
    configure(budget, ceiling='20')
    with pytest.raises(requests.Timeout):
        with budget.call('google_web', 'openserp', 'first'):
            raise requests.Timeout('provider may still bill')
    operation = budget.enter('google_web', 'openserp', 'second')
    budget.test_now += timedelta(days=1)
    restarted = SearchBudget(budget.base, clock=lambda: budget.test_now)
    assert Decimal(restarted.snapshot()['call_liability']) == 40
    with pytest.raises(ProductError) as error:
        restarted.enter('google_web', 'openserp', 'third')
    assert error.value.code == 'search_daily_budget_exceeded'
    restarted.reconcile(operation, actual_cost='0', billing_ref='fixture:confirmed-zero')
    restarted.enter('google_web', 'openserp', 'third')
    assert Decimal(restarted.snapshot()['call_liability']) == 40


def test_returned_invocation_keeps_its_ceiling_until_a_confirmed_bill(budget):
    configure(budget, ceiling='20')
    with budget.call('google_web', 'openserp', 'owner') as operation:
        pass
    snapshot = budget.snapshot()
    assert Decimal(snapshot['call_liability']) == 20
    assert 'not_customer_credits' in snapshot['accounting']
    budget.reconcile(operation, actual_cost='2.123456789', billing_ref='fixture:bill')
    budget.reconcile(operation, actual_cost='2.123456789', billing_ref='fixture:bill')
    assert Decimal(budget.snapshot()['call_liability']) == Decimal('2.123456789')
    with pytest.raises(ProductError) as error:
        budget.reconcile(operation, actual_cost='0', billing_ref='fixture:bill')
    assert error.value.code == 'search_billing_conflict'


def test_attempt_spanning_midnight_is_counted_on_both_days(budget):
    configure(budget, ceiling='30')
    operation = budget.enter('google_web', 'openserp', 'owner')
    budget.test_now += timedelta(days=1)
    budget.finish(operation, returned=True)
    assert Decimal(budget.snapshot()['call_liability']) == 30
    with pytest.raises(ProductError):
        budget.enter('google_web', 'openserp', 'next-owner')
    budget.test_now += timedelta(days=1)
    assert Decimal(budget.snapshot()['call_liability']) == 0


def test_policy_change_and_quote_replacement_do_not_reset_existing_spend(budget):
    configure(budget, fixed='10', ceiling='20')
    with budget.call('google_web', 'openserp', 'first'):
        pass
    budget.configure(daily_limit='50', daily_fixed_cost='0', approval_ref='fixture:changed')
    assert Decimal(budget.snapshot()['daily_fixed_cost']) == 10
    budget.quote('google_web', 'openserp', maximum_cost='25', approval_ref='fixture:new-quote',
                 expires_at=budget.test_now + timedelta(days=1))
    with pytest.raises(ProductError):
        budget.enter('google_web', 'openserp', 'second')
    with pytest.raises(ProductError):
        budget.configure(daily_limit='5', daily_fixed_cost='0', approval_ref='fixture:lowered')
    assert Decimal(budget.snapshot()['daily_limit']) == 50


def test_expired_quote_disabled_policy_and_duplicate_identity_never_reenter(budget):
    configure(budget)
    operation = budget.enter('google_web', 'openserp', 'owner')
    with pytest.raises(ProductError) as error:
        budget.enter('google_web', 'openserp', 'owner', operation_id=operation)
    assert error.value.code == 'search_call_already_entered'
    budget.test_now += timedelta(days=31)
    with pytest.raises(ProductError) as error:
        budget.enter('google_web', 'openserp', 'new')
    assert error.value.code == 'search_cost_unverified'
    budget.configure(daily_limit='50', daily_fixed_cost='5', approval_ref='fixture:stop', enabled=False)
    with pytest.raises(ProductError) as error:
        budget.enter('google_web', 'openserp', 'new')
    assert error.value.code == 'search_budget_disabled'


def test_provider_cost_overrun_is_recorded_and_circuit_breaker_commits(budget):
    configure(budget)
    operation = budget.enter('google_web', 'openserp', 'owner')
    with pytest.raises(ProductError) as error:
        budget.reconcile(operation, actual_cost='60', billing_ref='fixture:unexpected-provider-bill')
    assert error.value.code == 'search_cost_ceiling_breached'
    snapshot = budget.snapshot()
    assert snapshot['enabled'] is False
    assert Decimal(snapshot['call_liability']) == 60
    with pytest.raises(ProductError) as error:
        budget.enter('google_web', 'openserp', 'next')
    assert error.value.code == 'search_budget_disabled'


def test_no_operator_configuration_may_raise_cap_or_supply_a_float(budget):
    for limit, fixed in [('50.000000001', '0'), ('50', '51'), (50.0, '0')]:
        with pytest.raises(ProductError):
            budget.configure(daily_limit=limit, daily_fixed_cost=fixed, approval_ref='fixture')
    with pytest.raises(ProductError):
        budget.quote('unknown', 'provider', maximum_cost='0', approval_ref='fixture', expires_at=budget.test_now)


def test_autocomplete_budget_denial_happens_before_country_probe_or_google_request(budget):
    session, verify = Mock(), Mock()
    with pytest.raises(ProductError) as error:
        collect(session, query='battery', budget=budget, owner_ref='owner', verify=verify)
    assert error.value.code == 'search_budget_not_configured'
    verify.assert_not_called()
    session.get.assert_not_called()


def test_feed_retries_consume_separate_global_reservations_and_deny_next_hop(budget):
    configure(budget, fixed='5', ceiling='30', channel='google_news', provider='google_http')
    session = Mock()
    session.get.side_effect = requests.Timeout('secret-provider-detail')
    discovery = SearchDiscovery(session=session, search_budget=budget, search_budget_owner_ref='owner')
    try:
        with pytest.raises(requests.Timeout):
            discovery._external_get('https://news.google.com/rss/search?q=battery', timeout=1)
        with pytest.raises(ProductError) as error:
            discovery._external_get('https://news.google.com/rss/search?q=battery', timeout=1)
        assert error.value.code == 'search_daily_budget_exceeded'
        session.get.assert_called_once()
        assert Decimal(budget.snapshot()['call_liability']) == 30
    finally:
        discovery.close()


def test_saved_search_cache_reads_do_not_reserve_money_or_require_a_fresh_quote(budget):
    discovery = SearchDiscovery(search_budget=budget, search_budget_owner_ref='owner')
    saved = [SearchResult('https://example.org/saved', 'Saved', ('openserp',))]
    try:
        with patch.object(discovery, '_cached', return_value=('cache', saved)), \
             patch.object(budget, 'enter', wraps=budget.enter) as reserve, \
             patch.object(discovery.transport, '_fetch') as upstream:
            assert discovery._discover_google_page('battery', 1) == saved
            reserve.assert_not_called()
            upstream.assert_not_called()
    finally:
        discovery.close()


def test_returned_source_attempts_are_not_automatically_refunded_after_failure(budget):
    configure(budget, fixed='0', ceiling='25')
    discovery = SearchDiscovery(search_budget=budget, search_budget_owner_ref='owner')
    try:
        with patch.object(discovery.transport, '_fetch', side_effect=requests.Timeout('sensitive upstream')) as upstream:
            for _ in range(2):
                with pytest.raises(requests.Timeout):
                    discovery.transport.fetch('openserp', 'battery', 1, None)
            with pytest.raises(ProductError) as error:
                discovery.transport.fetch('openserp', 'battery', 1, None)
            assert error.value.code == 'search_daily_budget_exceeded'
            assert upstream.call_count == 2
        assert Decimal(budget.snapshot()['call_liability']) == 50
    finally:
        discovery.close()


def test_locked_budget_denies_source_entry_instead_of_waiting_indefinitely(budget):
    configure(budget)
    discovery = SearchDiscovery(search_budget=budget, search_budget_owner_ref='owner')
    try:
        with budget.base.connect() as writer:
            writer.execute('SELECT * FROM sf_search_budget_policy WHERE id=1 FOR UPDATE')
            with patch.object(discovery.transport, '_fetch') as upstream, ThreadPoolExecutor(1) as pool:
                pending = pool.submit(discovery.transport.fetch, 'openserp', 'battery', 1, None)
                with pytest.raises(ProductError) as error:
                    pending.result(timeout=3)
                assert error.value.code == 'search_budget_unavailable'
                upstream.assert_not_called()
        assert Decimal(budget.snapshot()['call_liability']) == 0
    finally:
        discovery.close()
