"""Keep receipt persistence separate from pinned observation delivery."""
from __future__ import annotations

from .google_domain import DomainError
from .google_whale_readback import ReadbackTarget
from .middle_ingest import canonical_hash
from .middle_keyword import KeywordTaskError


def verification_binding(row):
    receipt = row.get('receipt') or {}
    return dict(document_id=receipt.get('document_id'), version_id=receipt.get('version_id'),
                outbound_message_hash=row['outbound_message_hash'])


def verification_bound(row):
    proof = row.get('verification') or {}
    return ((row.get('receipt') or {}).get('status') in ('accepted', 'duplicate')
            and row.get('outbound_message_hash') == canonical_hash(row['payload'])
            and all(proof.get(key) == value for key, value in verification_binding(row).items()))


def observation_verified(row):
    return verification_bound(row) and (row.get('verification') or {}).get('observation_match') is True


def verify_observations(state, reader, save, pulse):
    rows = state.get('rows', [])
    for row in rows:
        actual_hash = canonical_hash(row['payload'])
        if row.setdefault('outbound_message_hash', actual_hash) != actual_hash:
            raise KeywordTaskError('keyword_discovery_outbound_message_changed')
    save(state)
    pending = [row for row in rows if not observation_verified(row)]
    if not pending:
        return
    if reader is None:
        raise KeywordTaskError('keyword_discovery_readback_unconfigured')
    for offset in range(0, len(pending), 100):
        batch = pending[offset:offset + 100]
        pulse()
        targets = [ReadbackTarget(row['receipt']['document_id'], row['receipt']['version_id'],
                                 row['payload']['dataset_id'], row['payload']['source']['source_platform'])
                   for row in batch]
        snapshot_rows = [row for row in batch if 'searchflow_observation' in (
            row['payload'].get('metrics', {}).get('platform_metrics') or {})]
        try:
            if snapshot_rows:
                outcomes = []
                for row, target in zip(batch, targets, strict=True):
                    pulse()
                    try:
                        if row in snapshot_rows:
                            checked = reader.read_observation_snapshot(target, row['payload'])
                            outcomes.append(dict(observation_snapshot=checked))
                        else:
                            outcomes.append(reader.read_pinned_many([target], include_body=True)[0])
                    except DomainError as error:
                        outcomes.append(dict(error=error.code))
            else:
                outcomes = reader.read_pinned_many(targets, include_body=True)
        except DomainError as error:
            for row in batch:
                row['verification'] = dict(verification_binding(row), receipt_saved=True,
                                           content_match=False, observation_match=False, error=error.code)
            save(state)
            raise KeywordTaskError('keyword_discovery_readback_' + error.code,
                                   retry=error.code in ('source_error', 'rate_limited', 'not_covered')) from None
        if not isinstance(outcomes, list) or len(outcomes) != len(batch):
            raise KeywordTaskError('keyword_discovery_readback_incomplete', retry=True)
        errors = []
        for row, outcome in zip(batch, outcomes, strict=True):
            proof = dict(verification_binding(row), receipt_saved=True, content_match=False, observation_match=False)
            if outcome.get('error'):
                proof['error'] = outcome['error']
                errors.append(outcome['error'])
            elif outcome.get('observation_snapshot'):
                snapshot = outcome['observation_snapshot']['snapshot']
                expected_metrics = row['payload']['metrics']['platform_metrics']
                actual_metrics = snapshot['metrics']['platform_metrics']
                proof.update(content_match=True, observation_match=True, snapshot_id=snapshot['id'],
                             snapshot_at=snapshot['snapshot_at'],
                             expected_observation_hash=canonical_hash(expected_metrics),
                             actual_observation_hash=canonical_hash(actual_metrics),
                             transport_payload_hash_present=bool(snapshot['payload_hash']),
                             observation_binding='pinned_content_and_observation_snapshot')
            else:
                message = row['payload']
                content = message['content']
                version = outcome['version']
                details = version['version']
                expected_payload = content['platform_payload']
                actual_payload = version.get('platform_payload')
                proof.update(content_match=version.get('body', '') == content.get('body_text', ''),
                             source_payload_hash=message['source']['payload_hash'],
                             expected_platform_payload_hash=canonical_hash(expected_payload),
                             actual_platform_payload_hash=canonical_hash(actual_payload),
                             content_hash=details.get('content_hash'), text_hash=details.get('text_hash'),
                             raw_payload_hash=details.get('raw_payload_hash'))
                proof['observation_match'] = (proof['content_match']
                    and proof['expected_platform_payload_hash'] == proof['actual_platform_payload_hash']
                    and str(proof['raw_payload_hash'] or '').removeprefix('sha256:')
                        == proof['source_payload_hash'].removeprefix('sha256:'))
            row['verification'] = proof
        save(state)
        pulse()
        if errors:
            raise KeywordTaskError('keyword_discovery_readback_' + errors[0],
                                   retry=all(error in ('source_error', 'rate_limited', 'not_covered') for error in errors))
    if any(not observation_verified(row) for row in rows):
        raise KeywordTaskError('keyword_discovery_version_mismatch')


def verification_summary(rows):
    return dict(receipt_saved_count=sum(bool((row.get('receipt') or {}).get('document_id')
                                             and (row.get('receipt') or {}).get('version_id')
                                             and (row.get('receipt') or {}).get('status') in ('accepted', 'duplicate'))
                                       for row in rows),
                content_matched_count=sum(verification_bound(row)
                                          and (row.get('verification') or {}).get('content_match') is True for row in rows),
                observation_matched_count=sum(observation_verified(row) for row in rows),
                required_binding=('pinned_content_and_observation_snapshot' if rows and all(
                    'searchflow_observation' in (row['payload'].get('metrics', {}).get('platform_metrics') or {})
                    for row in rows) else 'pinned_version_full_observation'))
