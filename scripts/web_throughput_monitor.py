"""Persistent hourly Web URL measurements; never restart operator-paused collection."""
import argparse
from datetime import datetime, timedelta, timezone
import fcntl
import json
from pathlib import Path
import shutil
import subprocess
import time


WORKER = 'realtime-web-search-openserp-local-worker-1'
PARSER_SHA256 = 'cf372766585db2f53727b5192109362fa08e6c6292b9b774a8327f72f60cf7ac'
COUNTERS = ('attempts', 'successful', 'captcha', 'http_403', 'http_429',
            'saved_occurrences', 'upstream_rows', 'new_links')


def save(directory, name, value):
    target = directory / name
    temporary = directory / (name + '.tmp')
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2, default=str) + '\n')
    temporary.replace(target)


def rpc(directory, payload):
    completed = subprocess.run(
        ['docker', 'exec', '-i', '-e', 'PYTHONPATH=/app', WORKER,
         'python', '-', json.dumps(payload)],
        input=(directory / 'web_throughput_rpc.py').read_text(),
        text=True, capture_output=True, timeout=90,
    )
    if completed.returncode:
        raise RuntimeError('Worker measurement failed: ' + completed.stderr[-500:])
    return json.loads(completed.stdout)


def hourly_report(started_at, snapshot):
    start, end = map(datetime.fromisoformat, (started_at, snapshot['at']))
    elapsed = max(0, (end - start).total_seconds())
    buckets = {}
    for name in ('requests_by_hour', 'links_by_hour'):
        for row in snapshot.get(name, []):
            buckets.setdefault(row['bucket'], {}).update(row)
    hours = []
    for index in range(int(elapsed // 3600) + (bool(elapsed % 3600))):
        duration = min(3600, max(0, elapsed - index * 3600))
        row = {key: int(buckets.get(index, {}).get(key, 0)) for key in COUNTERS}
        full = duration == 3600
        row.update(hour=index + 1, started_at=(start + timedelta(hours=index)).isoformat(),
                   wall_seconds=duration, complete=full,
                   target_at_least_5000=(row['new_links'] >= 5000) if full else None)
        row['success_rate'] = row['successful'] / row['attempts'] if row['attempts'] else None
        hours.append(row)
    totals = {key: sum(row[key] for row in hours) for key in COUNTERS}
    full = [row for row in hours if row['complete']]
    return dict(started_at=started_at, measured_at=snapshot['at'], wall_seconds=elapsed,
                totals=totals, hours=hours, complete_hours=len(full),
                complete_hour_average=(sum(row['new_links'] for row in full) / len(full)) if full else None,
                all_complete_hours_at_least_5000=all(row['new_links'] >= 5000 for row in full) if full else None,
                stable_3h_at_least_5000=(all(row['new_links'] >= 5000 for row in full[-3:])) if len(full) >= 3 else None,
                cumulative_per_hour=totals['new_links'] * 3600 / elapsed if full and elapsed else None,
                definitions=dict(new_links='Full-history unique normalized URLs, registry first_seen window',
                                 success='results or empty',
                                 upstream_rows='Upstream rows, not necessarily organic or unique',
                                 partial_hour='Raw counts only; no short-window hourly forecast'))


def resource_state(directory):
    memory = dict(line.split(':', 1) for line in Path('/proc/meminfo').read_text().splitlines())
    return dict(free_disk_bytes=shutil.disk_usage(directory).free,
                available_memory_bytes=int(memory['MemAvailable'].split()[0]) * 1024)


def validate(snapshot, baseline=None):
    settings, config = snapshot['settings'], snapshot['config']
    assert settings['continuous_sources'] == ['google_web']
    assert settings['web_max_pages'] == config['google_web_max_pages'] == 11
    assert not snapshot['content_fetch_enabled']
    assert snapshot['whale'] == dict(uploads_enabled=False, claims_enabled=False)
    assert snapshot['parser_sha256'] == PARSER_SHA256
    if baseline:
        assert snapshot['body'] == baseline['body'], 'Article baseline changed'
        assert config == baseline['config'], 'Worker configuration changed'


def initialize(directory):
    assert not (directory / 'manifest.json').exists(), 'Existing run must not be reset'
    snapshot = rpc(directory, dict(mode='preflight'))
    validate(snapshot)
    assert not snapshot['settings']['continuous_enabled']
    assert snapshot['active_leases'] == snapshot['other_jobs'] == snapshot['manual_active'] == 0
    assert snapshot['pool'] and not snapshot['pool']['exhausted']
    assert snapshot['proxy_cache']['fresh_endpoints'] > 0
    resources = resource_state(directory)
    assert resources['free_disk_bytes'] >= 5 * 1024**3
    assert resources['available_memory_bytes'] >= 1024**3
    save(directory, 'baseline.json', snapshot)
    manifest = dict(started_at=None, token=snapshot['token'], status='starting',
                    run_id=snapshot['config']['serp_run_id'], parser_sha256=PARSER_SHA256)
    save(directory, 'manifest.json', manifest)
    result = rpc(directory, dict(mode='enable', token=manifest['token'],
                                run_id=manifest['run_id'], parser_sha256=PARSER_SHA256))
    assert result['changed'], result
    manifest.update(started_at=result['at'], token=result['token'], status='running')
    save(directory, 'manifest.json', manifest)
    print(json.dumps(manifest), flush=True)


def stop(directory, manifest, reason):
    result = rpc(directory, dict(mode='disable', token=manifest['token']))
    save(directory, 'stop.json', dict(reason=reason, at=datetime.now(timezone.utc).isoformat(), receipt=result))
    (directory / 'STOP').touch()
    print(json.dumps(dict(stopped=True, reason=reason, receipt=result)), flush=True)


def monitor(directory, once=False):
    manifest = json.loads((directory / 'manifest.json').read_text())
    assert manifest['status'] == 'running' and manifest['started_at']
    baseline = json.loads((directory / 'baseline.json').read_text())
    failures = 0
    while not (directory / 'STOP').exists():
        try:
            snapshot = rpc(directory, dict(mode='sample', started_at=manifest['started_at'], run_id=manifest['run_id']))
            report = hourly_report(manifest['started_at'], snapshot)
            report.update(status='running', resources=resource_state(directory), snapshot=snapshot)
            if snapshot['token'] != manifest['token'] or not snapshot['settings']['continuous_enabled']:
                report['status'] = 'operator_settings_changed'
                save(directory, 'report.json', report)
                (directory / 'STOP').touch()
                return
            validate(snapshot, baseline)
            assert report['resources']['free_disk_bytes'] >= 5 * 1024**3, 'Disk safety limit'
            assert report['resources']['available_memory_bytes'] >= 1024**3, 'Memory safety limit'
            save(directory, 'report.json', report)
            save(directory, 'hours.json', report['hours'])
            with (directory / 'observations.jsonl').open('a') as stream:
                stream.write(json.dumps(dict(at=snapshot['at'], totals=report['totals'],
                                             complete_hours=report['complete_hours'])) + '\n')
            print(json.dumps(dict(at=snapshot['at'], totals=report['totals'], complete_hours=report['complete_hours'])), flush=True)
            failures = 0
        except AssertionError as exc:
            stop(directory, manifest, str(exc) or 'Safety invariant changed')
            raise
        except Exception as exc:
            failures += 1
            save(directory, 'measurement-error.json', dict(at=datetime.now(timezone.utc).isoformat(),
                                                         consecutive=failures, error=str(exc)))
            if failures >= 3:
                stop(directory, manifest, 'three_consecutive_measurement_failures')
                raise
        if once:
            return
        time.sleep(60)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('mode', choices=('initialize', 'monitor', 'once', 'stop'))
    parser.add_argument('--state', type=Path, required=True)
    args = parser.parse_args()
    args.state.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (args.state / 'lock').open('w') as lock:
        if args.mode != 'stop':
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if args.mode == 'initialize':
            initialize(args.state)
        elif args.mode == 'stop':
            stop(args.state, json.loads((args.state / 'manifest.json').read_text()), 'operator_requested')
        else:
            monitor(args.state, once=args.mode == 'once')


if __name__ == '__main__':
    main()
