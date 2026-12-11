"""Export only verified, pinned link-discovery payloads; never infer publication dates."""
from __future__ import annotations

import argparse
import csv
from dataclasses import replace
import json
from pathlib import Path
import sys

from realtime.google_data import digest
from realtime.google_whale_readback import ReadbackTarget, WhaleReadbackClient


def export_rows(client, entries):
    if not isinstance(entries, list) or not 1 <= len(entries) <= 100:
        raise ValueError('manifest must contain 1-100 pinned entries')
    rows = []
    identities = set()
    for entry in entries:
        target = ReadbackTarget(**entry['target'])
        payload = entry['expected_payload']
        if target.expected_platform_payload_hash != digest(payload):
            raise ValueError('manifest payload hash differs')
        original = entry.get('outbound_message') or {}
        observation_metrics = (original.get('metrics') or {}).get('platform_metrics') or {}
        use_snapshot = bool(entry.get('snapshot_id') or 'searchflow_observation' in observation_metrics)
        if use_snapshot:
            message = entry['outbound_message']
            if digest(message['content']['platform_payload']) != digest(payload):
                raise ValueError('manifest observation differs from original message')
            content_target = replace(target, expected_platform_payload_hash=None)
            result = client.read_observation_snapshot(content_target, message, snapshot_id=entry.get('snapshot_id'))
            snapshot = result['snapshot']
            saved = snapshot['metrics']['platform_metrics']['searchflow_observation']['observation']
            row = dict(saved, document_id=target.document_id, version_id=target.version_id,
                       snapshot_id=snapshot['id'], snapshot_at=snapshot['snapshot_at'])
        else:
            result = client.read_link_discovery(target, expected_payload=payload)
            row = result['row']
        identity = ('snapshot', row['snapshot_id']) if use_snapshot else (row['scope'], row['identity'])
        if identity in identities:
            raise ValueError('manifest repeats a scoped link')
        identities.add(identity)
        rows.append(row)
    return rows


def write_exports(rows, prefix):
    prefix = Path(prefix)
    if not rows:
        raise ValueError('no verified rows to export')
    if any(prefix.with_suffix(suffix).exists() for suffix in ('.jsonl', '.csv')):
        raise FileExistsError('export destination already exists')
    with prefix.with_suffix('.jsonl').open('x', encoding='utf-8') as output:
        for row in rows:
            output.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + '\n')
    with prefix.with_suffix('.csv').open('x', encoding='utf-8', newline='') as output:
        writer = csv.DictWriter(output, fieldnames=list(rows[0]))
        writer.writeheader()
        for row in rows:
            writer.writerow({key: ("'" + value if isinstance(value, str) and value[:1] in ('=', '+', '-', '@', '\t', '\r')
                                  else value) for key, value in row.items()})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('manifest', type=Path)
    parser.add_argument('--base-url', required=True)
    parser.add_argument('--consumer-key-file', required=True, type=Path)
    parser.add_argument('--output-prefix', required=True, type=Path)
    arguments = parser.parse_args()
    try:
        client = WhaleReadbackClient(arguments.base_url, arguments.consumer_key_file.read_text().strip(),
                                    min_interval_seconds=1)
        rows = export_rows(client, json.loads(arguments.manifest.read_text()))
        write_exports(rows, arguments.output_prefix)
    except Exception as error:
        print(json.dumps(dict(status='failed', error_type=type(error).__name__)))
        return 2
    print(json.dumps(dict(status='verified', exported=len(rows), publication_time_status='unknown')))
    return 0


if __name__ == '__main__':
    sys.exit(main())
