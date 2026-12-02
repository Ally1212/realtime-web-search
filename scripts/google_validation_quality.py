#!/usr/bin/env python3
"""Audit a validation_raw manifest without collecting, uploading or printing data."""
from __future__ import annotations

import argparse
from collections import Counter
import json
import os
from pathlib import Path

from realtime.google_domain import DomainError
from realtime.google_validation_quality import (
    audit_validation, body_pointer, quality_target, validation_manifest,
)
from realtime.google_whale_readback import WhaleReadbackClient


MAX_MANIFEST_BYTES = 128 * 1024 * 1024


def run(manifest, *, version_body_pointer, client=None, now=None):
    manifest = validation_manifest(manifest, now=now)
    body_pointer(version_body_pointer)
    records = manifest['records']
    outcomes = [dict(error='not_requested') for record in records]
    read_errors = Counter()
    attempted = 0
    pending = []
    for index, record in enumerate(records):
        try:
            pending.append((index, quality_target(record, manifest)))
        except DomainError:
            outcomes[index] = dict(error='invalid_sample_record')
    if client is not None:
        for offset in range(0, len(pending), 100):
            batch = pending[offset:offset + 100]
            attempted += len(batch)
            try:
                results = client.read_pinned_many([target for index, target in batch], include_body=True)
                if not isinstance(results, list) or len(results) != len(batch):
                    raise DomainError('source_error', 'Readback outcome count differs')
            except DomainError as error:
                results = [dict(error=error.code) for index, target in batch]
            for (index, target), result in zip(batch, results, strict=True):
                outcomes[index] = result
                if isinstance(result, dict) and result.get('error'):
                    read_errors[result['error']] += 1
            if any(isinstance(result, dict) and result.get('error') in (
                'not_authorized', 'rate_limited', 'source_error',
            ) for result in results):
                break
    report = audit_validation(manifest, outcomes, version_body_pointer=version_body_pointer, now=now)
    report.update(readback_mode='consumer_live' if client is not None else 'not_requested',
                  readback_attempted=attempted, readback_errors=dict(read_errors))
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('manifest', help='operator-approved private sample manifest')
    parser.add_argument('--version-body-pointer', required=True,
                        help='approved JSON pointer in each immutable version item; no payload fallback')
    parser.add_argument('--readback', action='store_true', help='perform read-only Consumer batch reads')
    parser.add_argument('--base-url', default=os.getenv('WHALE_BASE_URL', ''))
    parser.add_argument('--consumer-key-env', default='WHALE_CONSUMER_READ_KEY')
    parser.add_argument('--consumer-key-file')
    args = parser.parse_args(argv)
    try:
        path = Path(args.manifest)
        with path.open('rb') as stream:
            raw = stream.read(MAX_MANIFEST_BYTES + 1)
        if len(raw) > MAX_MANIFEST_BYTES:
            raise DomainError('invalid_argument', 'Manifest exceeds byte limit')
        manifest = json.loads(raw)
        validation_manifest(manifest)
        body_pointer(args.version_body_pointer)
        client = None
        if args.readback:
            key = (Path(args.consumer_key_file).read_text().strip() if args.consumer_key_file
                   else os.getenv(args.consumer_key_env, ''))
            if not key:
                print(json.dumps(dict(status='blocked_missing_consumer_key', readback_attempted=0)))
                return 2
            client = WhaleReadbackClient(args.base_url, key, min_interval_seconds=1)
        report = run(manifest, version_body_pointer=args.version_body_pointer, client=client)
    except (OSError, ValueError, TypeError):
        print(json.dumps(dict(status='blocked_invalid_input', production_acceptance=False)))
        return 2
    print(json.dumps(report, ensure_ascii=False, sort_keys=True))
    return 0 if report['status'] == 'quality_pass' else 2


if __name__ == '__main__':
    raise SystemExit(main())
