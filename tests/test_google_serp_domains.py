from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
import io
import json
from unittest.mock import Mock, patch
import zipfile

import pytest

from realtime.google_serp_domains import FORUM_DOMAINS, SOURCE_URL, classify, domain_name, load_snapshot, parse_ranks, refresh


def test_rank_parser_rejects_gaps_and_domain_aliases():
    assert parse_ranks(b'1,reddit.com\n2,example.org\n3,other.org\n', count=2) == {
        'reddit.com': 1, 'example.org': 2}
    for content in (b'1,reddit.com\n3,example.org\n', b'1,reddit.com\n2,Reddit.com\n',
                    b'1,reddit.com\n2,https://example.org\n', b'1,reddit.com\n'):
        with pytest.raises(ValueError):
            parse_ranks(content, count=2)


def test_known_non_hostname_tranco_entries_keep_source_ranks_without_becoming_hosts():
    ranks = parse_ranks(b'1,_wildcard_.ph\n2,example.org\n3,_wildcard_.com.ph\n', count=3)
    assert ranks == {'_wildcard_.ph': 1, 'example.org': 2, '_wildcard_.com.ph': 3}
    with pytest.raises(ValueError):
        domain_name('_wildcard_.ph')
    with pytest.raises(ValueError):
        parse_ranks(b'1,_wildcard_.example.org\n', count=1)
    now = datetime(2026, 11, 29, tzinfo=timezone.utc)
    snapshot = dict(source_as_of=now.isoformat(), archive_sha256='a' * 64, ranks=ranks)
    assert classify('test.ph', snapshot=snapshot, now=now)['tranco_rank'] is None
    assert classify('example.org', snapshot=snapshot, now=now)['tranco_rank'] == 2


def test_snapshot_loader_checks_non_hostname_rank_evidence(tmp_path):
    ranks = {f'domain{rank}.example': rank for rank in range(1, 100000)}
    ranks['_wildcard_.ph'] = 100000
    snapshot = dict(version='tranco-top100k-1', source_as_of='2026-11-29T00:00:00+00:00',
                    archive_sha256='a' * 64, ranks=ranks,
                    non_hostname_entries={'_wildcard_.ph': 100000})
    path = tmp_path / 'ranks.json'
    path.write_text(json.dumps(snapshot))
    assert load_snapshot(path)['non_hostname_entries'] == {'_wildcard_.ph': 100000}
    snapshot['non_hostname_entries'] = {'_wildcard_.ph': 99999}
    path.write_text(json.dumps(snapshot))
    assert load_snapshot(path) is None


def test_domain_markers_use_one_version_and_distinguish_stale_from_unlisted(tmp_path):
    now = datetime(2026, 11, 28, tzinfo=timezone.utc)
    snapshot = dict(source_as_of=now.isoformat(), archive_sha256='a' * 64,
                    ranks={'reddit.com': 15, 'example.org': 100000})
    assert len(FORUM_DOMAINS) == 35
    forum = classify('https://old.reddit.com/post', snapshot=snapshot, now=now)
    assert forum['is_forum_or_ugc'] and forum['tranco_rank'] == 15
    assert forum['tranco_archive_sha256'] == 'a' * 64
    assert forum['is_low_authority_domain'] is False
    assert not classify('https://example.org', snapshot=snapshot, now=now)['is_low_authority_domain']
    imitator = classify('https://reddit.com.example.net', snapshot=snapshot, now=now)
    assert not imitator['is_forum_or_ugc'] and imitator['is_low_authority_domain']
    stale = classify('https://reddit.com', snapshot=snapshot, now=now + timedelta(days=3))
    assert stale['is_forum_or_ugc'] and stale['is_low_authority_domain'] is None
    assert stale['tranco_status'] == 'stale'
    assert load_snapshot(tmp_path / 'missing.json') is None
    broken = tmp_path / 'broken.json'
    broken.write_text('{"version": "tranco-top100k-1"}')
    assert load_snapshot(broken) is None


@pytest.mark.parametrize('value', [None, '', 'localhost', '127.0.0.1', 'https://bad..example/',
                                   'https://-bad.example/', 'https://example.org%2Fbad/'])
def test_invalid_host_is_not_claimed_as_a_weak_domain(value):
    with pytest.raises(ValueError):
        domain_name(value)
    result = classify(value, snapshot=None, now=datetime.now(timezone.utc))
    assert result['is_low_authority_domain'] is None


def test_official_refresh_keeps_previous_snapshot_on_invalid_download(tmp_path):
    now = datetime(2026, 11, 28, tzinfo=timezone.utc)
    memory = io.BytesIO()
    with zipfile.ZipFile(memory, 'w', zipfile.ZIP_DEFLATED) as archive:
        archive.writestr('top-1m.csv', b'1,reddit.com\n2,example.org\n')
    response = Mock(url=SOURCE_URL, headers={'Last-Modified': format_datetime(now)})
    response.__enter__ = Mock(return_value=response)
    response.__exit__ = Mock(return_value=False)
    response.iter_content.return_value = [memory.getvalue()]
    client = Mock()
    client.get.return_value = response
    target = tmp_path / 'ranks.json'
    with patch('realtime.google_serp_domains.parse_ranks', return_value={'reddit.com': 1, '_wildcard_.ph': 2}):
        result = refresh(target, session=client, now=now)
        assert result['domain_count'] == 1 and result['rank_entry_count'] == 2
        assert result['non_hostname_entries'] == {'_wildcard_.ph': 2}
    saved = target.read_bytes()
    assert json.loads(saved)['source_as_of'] == now.isoformat()
    assert json.loads(saved)['non_hostname_entries'] == {'_wildcard_.ph': 2}
    response.url = 'https://unexpected.example/download'
    with pytest.raises(ValueError, match='destination'):
        refresh(target, session=client, now=now)
    assert target.read_bytes() == saved
    response.url = SOURCE_URL
    response.headers['Last-Modified'] = format_datetime(now - timedelta(days=3))
    with pytest.raises(ValueError, match='stale'):
        refresh(target, session=client, now=now)
    assert target.read_bytes() == saved


def test_daily_refresh_retries_failures_without_exit_or_snapshot_deletion(tmp_path):
    from realtime.google_serp_domains import run_daily

    class StopLoop(Exception):
        pass

    with patch('realtime.google_serp_domains.refresh', side_effect=[ValueError('bad download'), {'domain_count': 100000}]) as update, \
         patch('realtime.google_serp_domains.time.sleep', side_effect=[None, StopLoop]) as sleep:
        with pytest.raises(StopLoop):
            run_daily(tmp_path / 'ranks.json')
    assert update.call_count == 2
    assert sleep.call_args_list[0].args == (900,)
    assert 0 < sleep.call_args_list[1].args[0] <= 86400


@pytest.mark.parametrize('minute,expected_wait', [(4, 60), (6, 86340)])
def test_daily_refresh_schedules_the_next_0005_utc(tmp_path, minute, expected_wait):
    from realtime.google_serp_domains import run_daily

    class StopLoop(Exception):
        pass

    with patch('realtime.google_serp_domains.refresh', return_value={'domain_count': 100000}), \
         patch('realtime.google_serp_domains.datetime', wraps=datetime) as clock, \
         patch('realtime.google_serp_domains.time.sleep', side_effect=StopLoop) as sleep:
        clock.now.return_value = datetime(2026, 11, 29, 0, minute, tzinfo=timezone.utc)
        with pytest.raises(StopLoop):
            run_daily(tmp_path / 'ranks.json')
    sleep.assert_called_once_with(expected_wait)
