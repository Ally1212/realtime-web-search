from datetime import datetime, timezone

from realtime.search_budget import CAPABILITY_CHANNELS, CHANNELS, SearchBudget


def configure_fixture_search_budget(service, providers):
    budget = SearchBudget(service)
    budget.initialize()
    budget.configure(daily_limit='50', daily_fixed_cost='0', approval_ref='fixture:no-real-vendor-approval')
    for provider in set(providers) | {'serpapi', 'google_ads'}:
        for channel in CAPABILITY_CHANNELS.values():
            budget.quote(channel, provider, maximum_cost='1', approval_ref='fixture:synthetic-hop-only',
                         expires_at=datetime(2099, 1, 1, tzinfo=timezone.utc))
    return budget


def clear_fixture_search_calls(service, tenant):
    with service.connect() as db:
        db.execute('DELETE FROM sf_search_budget_calls b USING sf_capability_jobs j '
                   'WHERE b.owner_ref=j.id::text AND j.tenant_id=%s', (tenant,))
        db.execute('DELETE FROM sf_search_budget_quotes WHERE provider=%s', (tenant,))


def configure_fixture_live_search_budget(service, providers):
    budget = SearchBudget(service)
    budget.initialize()
    budget.configure(daily_limit='50', daily_fixed_cost='0', approval_ref='fixture:no-real-source-approval')
    for provider in providers:
        for channel in CHANNELS:
            budget.quote(channel, provider, maximum_cost='1', approval_ref='fixture:synthetic-transport-only',
                         expires_at=datetime(2099, 1, 1, tzinfo=timezone.utc))
    return budget
