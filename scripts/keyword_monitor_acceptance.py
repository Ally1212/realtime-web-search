"""Read-only verification of real keyword rounds and fixed-version Consumer reads."""
import argparse
from collections import defaultdict
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path

import requests

from realtime.middle_keyword import timestamp


def verify_rounds(tasks):
    ordered = sorted(tasks, key=lambda task: timestamp(task['created_at']))
    schedules = defaultdict(list)
    for task in ordered:
        if task.get('schedule_id'):
            schedules[task['schedule_id']].append(task)
    verified = []
    for schedule in schedules.values():
        for first, second in zip(schedule, schedule[1:]):
            if first['status'] != 'succeeded' or second['status'] != 'succeeded':
                continue
            watermark = first['result'].get('checkpoint', {}).get('high_watermark')
            if not watermark or timestamp(second['payload']['since']) != timestamp(watermark) - 60_000_000_000:
                continue
            for task in (first, second):
                result = task['result']
                assert task['task_type'] == 'keyword_search'
                assert result['collected_count'] == result['ingested_count'] + result['duplicate_count']
                assert timestamp(task['payload']['since']) <= timestamp(result['checkpoint']['high_watermark']) <= timestamp(task['payload']['until'])
            verified.append([first['id'], second['id']])
    if not verified:
        raise ValueError('No consecutive successful rounds with a verified 60-second overlap')
    return dict(pairs=verified, tasks=ordered)


def verify_document(document, version, content):
    assert document['id'] == version['document_id'] == content['document_id']
    assert version['version_id'] == content['version_id']
    assert version['content_hash'] == content['content_hash']
    body_hash = 'sha256:' + hashlib.sha256(content['body'].encode()).hexdigest()
    assert body_hash == version['text_hash'] == content['text_hash']
    return dict(document_id=document['id'], version_id=version['version_id'],
                source_platform=document['source_platform'], content_hash=content['content_hash'],
                text_hash=body_hash, body_chars=len(content['body']))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--consumer-key-file', required=True, type=Path)
    parser.add_argument('--subscription', action='append', default=[])
    parser.add_argument('--document', action='append', default=[], help='document_id:version_id')
    parser.add_argument('--output', required=True, type=Path)
    options = parser.parse_args()
    if options.consumer_key_file.stat().st_mode & 0o077:
        parser.error('Consumer Key file must be private')
    session = requests.Session()
    session.headers['Authorization'] = 'Bearer ' + options.consumer_key_file.read_text().strip()

    def read(path):
        response = session.get('https://www.marsyoo.com' + path, timeout=20, allow_redirects=False)
        if response.status_code != 200:
            raise ValueError('Consumer read failed: HTTP ' + str(response.status_code))
        return response.json()

    result = dict(checked_at=datetime.now(timezone.utc).isoformat(), subscriptions={}, documents=[])
    for subscription in options.subscription:
        tasks = read('/v1/collection/subscriptions/' + subscription + '/tasks?limit=100')['tasks']
        result['subscriptions'][subscription] = verify_rounds(tasks)
    for identity in options.document:
        document_id, version_id = identity.split(':', 1)
        document = read('/v1/documents/' + document_id)['document']
        versions = read('/v1/documents/' + document_id + '/versions?limit=100')['versions']
        version = next(version for version in versions if version['version_id'] == version_id)
        content = read('/v1/documents/' + document_id + '/content?version_id=' + version_id)['content']
        result['documents'].append(verify_document(document, version, content))
    options.output.parent.mkdir(parents=True, exist_ok=True)
    options.output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + '\n')
    print(json.dumps(dict(subscriptions=len(result['subscriptions']), fixed_version_reads=len(result['documents']),
                          result='passed'), ensure_ascii=False))


if __name__ == '__main__':
    main()
