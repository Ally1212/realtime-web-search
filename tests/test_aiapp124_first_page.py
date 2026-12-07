import importlib.util
import os
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import pytest

from realtime.config import Config
from realtime.product import ProductError


@pytest.fixture
def modules(monkeypatch):
    import realtime

    root = Path(os.environ.get('AIAPP124_PAGE1_MODULE_ROOT', 'realtime'))
    loaded = {}
    for name in ('live_collection', 'discovery', 'serp_worker', 'middle_live_runtime', 'middle_direct'):
        spec = importlib.util.spec_from_file_location('realtime.' + name, root / (name + '.py'))
        module = importlib.util.module_from_spec(spec)
        monkeypatch.setitem(sys.modules, spec.name, module)
        monkeypatch.setattr(realtime, name, module, raising=False)
        spec.loader.exec_module(module)
        loaded[name] = module
    return SimpleNamespace(**loaded)


def page(number, classification='results', status=200, code=None):
    return dict(page=number, classification=classification, http_status=status, error_code=code,
                response={'organic_results': [{'link': 'https://example.org/' + str(number)}]})


@pytest.mark.parametrize('first', [page(1, 'captcha', 429, 'google_captcha'),
                                  page(1, 'error', 403), page(1, 'empty'), None])
def test_later_page_is_never_delivered_as_first_page(modules, first):
    rows = ([first] if first else []) + [page(2)]
    with pytest.raises(ProductError) as failure:
        modules.live_collection.check_collection('google_web', rows, (), 11, deliver_saved=True)
    assert failure.value.code == 'serp_page1_blocked'


def test_successful_first_page_keeps_real_later_pages(modules):
    rows = [page(1), page(2)]
    assert modules.live_collection.check_collection('google_web', rows, (), 11, deliver_saved=True) == rows


def test_blocked_first_page_is_not_recovered_or_retried(modules):
    run, save = Mock(), Mock()
    with pytest.raises(ProductError) as failure:
        modules.live_collection.recover_web_pages(
            [page(1, 'captcha', 429, 'google_captcha')], (),
            spec=dict(google_pages=11, max_items=20, page_size=10), state={}, save=save,
            run=run, read=Mock(), can_start=lambda: True, remaining=lambda: 300)
    assert failure.value.code == 'serp_page1_blocked'
    run.assert_not_called()
    save.assert_not_called()


@pytest.mark.parametrize('kind', ['captcha', '403', 'empty'])
def test_initial_discovery_stops_at_first_page_without_proxy_retry(modules, kind):
    discovery = modules.discovery.SearchDiscovery(google_web_max_pages=11)
    discovery.require_web_first_page = True
    discovery.continue_on_page_error = True
    discovery.proxy_provider_attempts = 2
    blocked = modules.discovery.GoogleBlocked('google_captcha', 429, captcha=True)
    if kind == '403':
        blocked = modules.discovery.GoogleBlocked('google_http_403', 403)
    discovery._attempt = Mock(return_value=[], side_effect=None if kind == 'empty' else blocked)
    results, errors = discovery.discover('battery', 11)
    assert results == []
    discovery._attempt.assert_called_once_with('openserp', 'battery', 1)
    assert errors and errors[0].startswith('page 1: google web ')


def test_resumed_website_job_rejects_blocked_page_before_new_search(modules, monkeypatch):
    from datetime import datetime, timedelta, timezone

    runner = object.__new__(modules.middle_live_runtime.LiveRunner)
    runner.source, runner.config = 'google_web', Config()
    runner.store, runner.links, runner.save = MagicMock(), MagicMock(), Mock()
    runner.store.base.connect.return_value.__enter__.return_value.execute.return_value.fetchone.return_value = dict(
        campaign_id='campaign', status='running')
    runner.links.connect.return_value.__enter__.return_value.execute.return_value.fetchall.return_value = [
        page(1, 'captcha', 429, 'google_captcha'), page(2)]
    collect = Mock(side_effect=AssertionError('blocked homepage triggered another upstream search'))
    monkeypatch.setattr(modules.middle_live_runtime, 'run_serp_campaign', collect)
    monkeypatch.setattr(modules.middle_live_runtime, 'combined_observation',
                        Mock(side_effect=AssertionError('blocked page reached delivery')))
    monkeypatch.setattr(modules.middle_live_runtime, 'task_spec', Mock(return_value=dict(
        google_pages=11, max_items=20, page_size=10, options={})))
    job = dict(id='job', parameters={'query': 'battery'}, deadline_at=datetime.now(timezone.utc) + timedelta(minutes=5))
    state = dict(task={'payload': {'max_items': 20, 'deadline_at': job['deadline_at'].isoformat()}},
                 platform_task_ids=['task'])
    with pytest.raises(ProductError) as failure:
        runner.collect(job, state)
    assert failure.value.code == 'serp_page1_blocked'
    collect.assert_not_called()


@pytest.mark.parametrize('private', [True, False])
def test_campaign_enables_first_page_gate_only_for_customer_search(modules, monkeypatch, private):
    worker = modules.serp_worker
    store, serp, discovery = Mock(), Mock(), Mock(require_web_first_page=False)
    discovery.discover_many.return_value = ([], [])
    store.campaign.return_value = dict(id='campaign', status='active', query='battery',
                                      sources=['google_web'], proxy_profile='direct',
                                      serp_options={'customer_private': private, 'web_pages': 11})
    store.whale_task_for_campaign.return_value = None
    monkeypatch.setattr(worker, 'make_discovery', Mock(return_value=discovery))
    worker.run_serp_campaign('campaign', Config(), store, serp)
    assert discovery.require_web_first_page is private


def test_blocked_homepage_reports_terminal_failure_without_ingesting(modules):
    from datetime import datetime, timedelta, timezone

    runner = object.__new__(modules.middle_live_runtime.LiveRunner)
    runner.store, runner.middle, runner.collector = MagicMock(), Mock(), Mock()
    runner.heartbeat, runner.save, runner.stop_campaign = Mock(), Mock(), Mock()
    runner.source = 'google_web'
    runner.middle.status.return_value = {'platform_status': 'pending'}
    runner.collect = Mock(side_effect=ProductError('serp_page1_blocked', 'blocked', 503))
    state = dict(middle_query_id='lq_1', platform_task_ids=['task_1'], task={'id': 'task_1'},
                 platform_status='pending', messages=[])
    job = dict(id='job', account_id='owner', status='running', response=state,
               deadline_at=datetime.now(timezone.utc) + timedelta(minutes=5))
    state['task']['payload'] = {'deadline_at': job['deadline_at'].isoformat()}
    runner.advance(job)
    runner.collector.post.assert_called_once_with(
        '/v1/collection/tasks/task_1/fail',
        dict(agent_id=runner.collector.agent_id, message='serp_page1_blocked', retry=False))
    runner.store.finish.assert_called_once_with('job', 'failed', state, 'serp_page1_blocked')
    assert state['messages'] == []


def test_resumed_platform_task_rejects_blocked_page_before_new_search(modules, monkeypatch):
    from datetime import datetime, timedelta, timezone
    import time

    runner = object.__new__(modules.middle_direct.DirectTasks)
    runner.source, runner.platform, runner.config = 'google_web', 'google_search', Config()
    runner.base, runner.save = MagicMock(), Mock()
    runner.base.connect.return_value.__enter__.return_value.execute.return_value.fetchall.return_value = [
        page(1, 'captcha', 429, 'google_captcha'), page(2)]
    collect = Mock(side_effect=AssertionError('blocked homepage triggered another upstream search'))
    monkeypatch.setattr(modules.serp_worker, 'run_serp_campaign', collect)
    monkeypatch.setattr(modules.middle_direct, 'task_spec', Mock(return_value=dict(
        keywords=['battery'], sources=['google_web'], options={}, google_pages=11, max_items=20, page_size=10)))
    state = dict(task={'id': 'task', 'payload': {'live_query_id': 'lq_test',
                 'deadline_at': (datetime.now(timezone.utc)+timedelta(minutes=5)).isoformat()}},
                 web_hard_deadline_at=time.time() + 300, collection_deadline_at=time.time() + 300)
    with pytest.raises(ProductError) as failure:
        runner.collect(state)
    assert failure.value.code == 'serp_page1_blocked'
    collect.assert_not_called()
