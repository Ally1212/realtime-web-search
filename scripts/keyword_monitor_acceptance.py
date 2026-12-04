"""Read-only verification of real keyword rounds and fixed-version Consumer reads."""
import argparse
from collections import defaultdict
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path

import requests

from realtime.middle_keyword import IDENTIFIER, KeywordTask, timestamp


def verify_source_coverage(result):
    incomplete = any(result.get(key, {}).get('window_complete') is False
                     for key in ('web_window_coverage', 'trends_coverage'))
    if 'link_discovery' in result:
        incomplete |= result.get('web_window_coverage', {}).get('snapshot_complete') is not True
    incomplete |= any(proof.get('date_queries_complete') is False or proof.get('unconfirmed_windows')
                      for proof in result.get('news_coverage', {}).values())
    incomplete |= any(proof.get('coverage', {}).get('coverage_complete') is False
                      or proof.get('coverage', {}).get('provider_timed_out') is True
                      or proof.get('coverage', {}).get('truncated') is True
                      for proof in result.get('maps_review_coverage', {}).values())
    if incomplete:
        raise ValueError('Successful keyword round reports incomplete source coverage')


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
            specs = KeywordTask.parse(first), KeywordTask.parse(second)
            if first['id'] == second['id'] or specs[0].scope != specs[1].scope:
                raise ValueError('Keyword rounds have different collection scopes or repeated task identities')
            for task, spec in zip((first, second), specs, strict=True):
                result = task['result']
                verify_source_coverage(result)
                counts = [result.get(name) for name in ('collected_count', 'ingested_count', 'duplicate_count')]
                if (task['task_type'] != 'keyword_search' or any(type(count) is not int or count < 0 for count in counts)
                        or counts[0] != counts[1] + counts[2] or counts[0] > spec.max_items):
                    raise ValueError('Keyword round has invalid collection counts or task type')
                checkpoint = result.get('checkpoint') or {}
                if (type(checkpoint.get('version')) is not int or checkpoint['version'] != 1
                        or not isinstance(checkpoint.get('cursor'), str)):
                    raise ValueError('Keyword round has an invalid checkpoint contract')
                if not timestamp(task['payload']['since']) <= timestamp(result['checkpoint']['high_watermark']) <= timestamp(task['payload']['until']):
                    raise ValueError('Keyword round watermark is outside its window')
            if timestamp(second['result']['checkpoint']['high_watermark']) < timestamp(watermark):
                raise ValueError('Keyword round watermark moved backwards')
            first_ids = set(first['result'].get('document_ids') or [])
            repeated_ids = first_ids.intersection(second['result'].get('document_ids') or [])
            if len(repeated_ids) > second['result']['duplicate_count']:
                raise ValueError('Second keyword round counts previously collected documents as new')
            verified.append([first['id'], second['id']])
    if not verified:
        raise ValueError('No consecutive successful rounds with a verified 60-second overlap')
    return dict(pairs=verified, tasks=ordered)


def verify_document(document, version, content):
    if (not document.get('id') or document['id'] != version.get('document_id')
            or document['id'] != content.get('document_id') or not version.get('version_id')
            or version['version_id'] != content.get('version_id') or not version.get('content_hash')
            or version['content_hash'] != content.get('content_hash') or not isinstance(content.get('body'), str)):
        raise ValueError('Fixed-version document identity or content hash differs')
    body_hash = 'sha256:' + hashlib.sha256(content['body'].encode()).hexdigest()
    if body_hash != version.get('text_hash') or body_hash != content.get('text_hash'):
        raise ValueError('Fixed-version document body hash differs')
    return dict(document_id=document['id'], version_id=version['version_id'],
                source_platform=document['source_platform'], content_hash=content['content_hash'],
                text_hash=body_hash, body_chars=len(content['body']))


def verify_round_deliveries(rounds, documents):
    task_ids = {task_id for pair in rounds['pairs'] for task_id in pair}
    delivered, versions = set(), set()
    for task in rounds['tasks']:
        if task['id'] not in task_ids:
            continue
        result, platform = task['result'], task['source_platform']
        ids = set(result.get('document_ids') or [])
        if result.get('collected_count', 0) and not ids:
            raise ValueError('Missing document identities from a verified round')
        delivered.update((platform, identity) for identity in ids)
        if 'document_versions' in result:
            expected = {(item['document_id'], item['version_id']) for item in result['document_versions']}
            if ids != {identity for identity, _ in expected} or any(not version for _, version in expected):
                raise ValueError('Invalid fixed-version receipt evidence from a verified round')
            versions.update((platform, identity, version) for identity, version in expected)
    readback = {(document['source_platform'], document['document_id']) for document in documents}
    read_versions = {(document['source_platform'], document['document_id'], document.get('version_id'))
                     for document in documents}
    matches = sorted({identity for platform, identity in delivered & readback})
    if not matches or delivered - readback or versions - read_versions:
        raise ValueError('Missing fixed-version readback from a verified round')
    return matches


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--consumer-key-file', required=True, type=Path)
    parser.add_argument('--subscription', action='append', default=[])
    parser.add_argument('--document', action='append', default=[], help='document_id:version_id')
    parser.add_argument('--output', required=True, type=Path)
    options = parser.parse_args()
    if not (options.subscription or options.document):
        parser.error('provide a subscription or a fixed version to verify')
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
    targets = set()
    for subscription in options.subscription:
        if not IDENTIFIER.fullmatch(subscription):
            parser.error('invalid subscription identifier')
        tasks = read('/v1/collection/subscriptions/' + subscription + '/tasks?limit=100')['tasks']
        rounds = verify_rounds(tasks)
        result['subscriptions'][subscription] = rounds
        task_ids = {task_id for pair in rounds['pairs'] for task_id in pair}
        targets.update((version['document_id'], version['version_id'])
                       for task in rounds['tasks'] if task['id'] in task_ids
                       for version in task['result'].get('document_versions', []))
    for identity in options.document:
        document_id, _, version_id = identity.partition(':')
        targets.add((document_id, version_id))
    for document_id, version_id in sorted(targets):
        if not IDENTIFIER.fullmatch(document_id) or not IDENTIFIER.fullmatch(version_id):
            parser.error('invalid document or version identifier')
        document = read('/v1/documents/' + document_id)['document']
        versions = read('/v1/documents/' + document_id + '/versions?limit=100')['versions']
        version = next((version for version in versions if version['version_id'] == version_id), None)
        if version is None:
            raise ValueError('Accepted version is missing from Consumer readback')
        content = read('/v1/documents/' + document_id + '/content?version_id=' + version_id)['content']
        result['documents'].append(verify_document(document, version, content))
    for rounds in result['subscriptions'].values():
        rounds['readback_document_ids'] = verify_round_deliveries(rounds, result['documents'])
    options.output.parent.mkdir(parents=True, exist_ok=True)
    options.output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + '\n')
    print(json.dumps(dict(subscriptions=len(result['subscriptions']), fixed_version_reads=len(result['documents']),
                          result='passed'), ensure_ascii=False))


if __name__ == '__main__':
    main()
