"""Read-only GEN-14 checks for a complete, operator-selected Google sample.

This measures submitted evidence. It does not attest source authenticity,
grant staging access, or approve production admission.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from datetime import datetime, timezone
from urllib.parse import urlsplit

from .google_data import digest
from .google_domain import DomainError, parse_time, text
from .google_whale_readback import ReadbackTarget
from .serp_fields import normalize_serp_url, public_serp_url


SCHEMA_VERSION = 'google-search-quality-1'
MAX_RECORDS = 100_000


def validation_manifest(payload, *, now=None):
    if not isinstance(payload, dict) or set(payload) != {
        'schema_version', 'environment', 'dataset_id', 'source_platform',
        'window_start', 'window_end', 'records',
    }:
        raise DomainError('invalid_argument', 'Invalid quality manifest fields')
    if (payload['schema_version'] != SCHEMA_VERSION
            or payload['environment'] != 'validation_raw'
            or payload['source_platform'] != 'google_search'):
        raise DomainError('invalid_argument', 'Only validation_raw Google Search is admitted')
    text(payload['dataset_id'], 'dataset_id', maximum=256)
    start, end = parse_time(payload['window_start']), parse_time(payload['window_end'])
    if not start < end <= parse_time(now or datetime.now(timezone.utc)):
        raise DomainError('invalid_argument', 'Capture window must be closed and nonempty')
    records = payload['records']
    if not isinstance(records, list) or len(records) > MAX_RECORDS:
        raise DomainError('invalid_argument', 'Quality manifest exceeds record limit')
    return payload


def quality_target(record, manifest):
    if not isinstance(record, dict) or set(record) != {'message', 'receipt', 'cache_hit'}:
        raise DomainError('invalid_argument', 'Invalid quality record fields')
    message, receipt = record['message'], record['receipt']
    if not isinstance(message, dict) or not isinstance(receipt, dict):
        raise DomainError('invalid_argument', 'Quality record requires message and receipt')
    source, content = message.get('source'), message.get('content')
    if not isinstance(source, dict) or not isinstance(content, dict):
        raise DomainError('invalid_argument', 'Quality record is incomplete')
    if (message.get('dataset_id') != manifest['dataset_id']
            or source.get('source_platform') != manifest['source_platform']):
        raise DomainError('invalid_argument', 'Quality record scope differs')
    if receipt.get('status') not in ('accepted', 'duplicate'):
        raise DomainError('invalid_argument', 'Terminal ingest receipt is required')
    payload = content.get('platform_payload')
    if not isinstance(payload, dict) or not payload:
        raise DomainError('invalid_argument', 'Expected pinned platform payload is required')
    payload_hash = digest(payload)
    if source.get('payload_hash') not in (payload_hash, 'sha256:' + payload_hash):
        raise DomainError('invalid_argument', 'Source payload hash differs')
    return ReadbackTarget(receipt.get('document_id'), receipt.get('version_id'),
                          manifest['dataset_id'], manifest['source_platform'],
                          expected_raw_payload_hash=payload_hash,
                          expected_platform_payload_hash=payload_hash)


def body_pointer(value):
    if not isinstance(value, str) or not value.startswith('/'):
        raise DomainError('invalid_argument', 'An explicit pinned body JSON pointer is required')
    parts = value[1:].split('/')
    if (not all(parts) or any('~' in part for part in parts)
            or any(part in {'platform_payload', 'metadata', 'document', 'proof'} for part in parts)):
        raise DomainError('invalid_argument', 'Body pointer cannot use payload or document metadata')
    return parts


def _body(version, pointer):
    value = version
    for part in pointer:
        if not isinstance(value, dict) or part not in value:
            return None
        value = value[part]
    return value if isinstance(value, str) else None


def _has_text(value):
    return isinstance(value, str) and bool(value.strip())


def _ratio(count, total):
    return dict(count=count, total=total, rate=count / total if total else None)


def audit_validation(manifest, readbacks, *, version_body_pointer, now=None):
    audit_time = parse_time(now or datetime.now(timezone.utc))
    manifest = validation_manifest(manifest, now=audit_time)
    pointer = body_pointer(version_body_pointer)
    records = manifest['records']
    if not isinstance(readbacks, list) or len(readbacks) != len(records):
        raise DomainError('invalid_argument', 'Every sample row requires a readback outcome')
    start, end = parse_time(manifest['window_start']), parse_time(manifest['window_end'])
    counts, errors = Counter(), Counter()
    identities, record_keys, version_keys = set(), set(), set()
    query_ranks = defaultdict(set)
    rank_identities = {}
    for record, readback in zip(records, readbacks, strict=True):
        try:
            target = quality_target(record, manifest)
            message = record['message']
            source, content = message['source'], message['content']
            metadata = message['discovery']['metadata']
            observed = parse_time(source['received_at'])
            request_id = text(metadata['request_id'], 'request_id', maximum=256)
            record_key = text(source['source_record_key'], 'source_record_key', maximum=1024)
            if metadata['source'] != 'google_web':
                raise DomainError('invalid_argument', 'Sample source is not Google Web')
            page = metadata['page']
            if type(page) is not int or page not in (1, 2):
                raise DomainError('invalid_argument', 'Realtime sample page is invalid')
            result = metadata['result']
            url = content['canonical_url']
            if not isinstance(url, str) or not public_serp_url(url):
                raise DomainError('invalid_argument', 'Sample URL is invalid')
            canonical_url = normalize_serp_url(url)
            if normalize_serp_url(result.get('normalized_link') or result['link']) != canonical_url:
                raise DomainError('invalid_argument', 'Source and content URLs differ')
            identity = (request_id, page, canonical_url)
            payload = content['platform_payload']
            query_id = text(payload.get('middle_query_id'), 'middle_query_id', maximum=256)
            task_id = text(payload.get('collection_task_id'), 'collection_task_id', maximum=256)
            if payload.get('schema_version') != 'searchflow-live-links-1':
                raise DomainError('invalid_argument', 'Unsupported live observation envelope')
            version_key = (target.document_id, target.version_id)
            duplicate = (identity in identities or record_key in record_keys or version_key in version_keys)
            counts['duplicates'] += duplicate
            identities.add(identity)
            record_keys.add(record_key)
            version_keys.add(version_key)
            rank = result.get('organic_position', result.get('position'))
            if type(rank) is not int or not 1 <= rank <= 20:
                raise DomainError('invalid_argument', 'Sample needs absolute Top20 organic rank')
            if page != (rank - 1) // 10 + 1:
                raise DomainError('invalid_argument', 'Sample rank and page differ')
            query_key = (query_id, task_id)
            rank_key = (query_key, rank)
            if rank_key in rank_identities and rank_identities[rank_key] != identity:
                counts['conflicting_ranks'] += 1
            rank_identities[rank_key] = identity
            query_ranks[query_key].add(rank)
            in_window = start <= observed < end
            counts['outside_capture_window'] += not in_window
            counts['non_new_or_unknown_cache'] += record['cache_hit'] is not False
            counts['new_unique_observations'] += not duplicate and in_window and record['cache_hit'] is False
            published = content.get('published_at')
            counts['published_time_unknown'] += published is None
            counts['future_times'] += observed > audit_time or (published is not None and parse_time(published) > observed)
            parts = (result.get('title'), urlsplit(canonical_url).hostname, result.get('snippet'))
            complete = all(_has_text(part) for part in parts)
            counts['title_missing'] += not _has_text(parts[0])
            counts['domain_missing'] += not _has_text(parts[1])
            counts['snippet_missing'] += not _has_text(parts[2])
            counts['fields_complete'] += complete
            expected_body = '\n'.join(part.strip() for part in parts) if complete else None
            counts['source_body_empty'] += not _has_text(content.get('body_text'))
            counts['source_projection_mismatch'] += complete and (
                content.get('body_text') != expected_body or content.get('title') != parts[0]
                or content.get('body_format') != 'plain'
                or metadata.get('text_role') != 'serp_title_domain_snippet')
            if not isinstance(readback, dict) or 'error' in readback:
                counts['readback_unavailable'] += 1
                continue
            version = readback.get('version')
            if not isinstance(version, dict):
                counts['readback_unavailable'] += 1
                continue
            proof = readback.get('proof', {})
            version_metadata = version.get('version', {})
            if (not isinstance(proof, dict) or not isinstance(version_metadata, dict)
                    or proof.get('document_id') != target.document_id
                    or proof.get('version_id') != target.version_id
                    or proof.get('dataset_id') != target.dataset_id
                    or proof.get('source_platform') != target.source_platform
                    or proof.get('version_readable') is not True
                    or version.get('document_id') != target.document_id
                    or version.get('version_id') != target.version_id
                    or version_metadata.get('document_id') != target.document_id
                    or version_metadata.get('version_id') != target.version_id
                    or str(version_metadata.get('raw_payload_hash', '')).removeprefix('sha256:')
                        != target.expected_raw_payload_hash
                    or digest(version.get('platform_payload')) != target.expected_platform_payload_hash):
                counts['pinned_evidence_mismatch'] += 1
                continue
            pinned_body = _body(version, pointer)
            if pinned_body is None:
                counts['pinned_body_unknown'] += 1
                continue
            counts['pinned_body_readable'] += 1
            counts['empty_bodies'] += not pinned_body.strip()
            source_body = content.get('body_text')
            counts['pinned_projection_mismatch'] += pinned_body != source_body and (
                _has_text(pinned_body) or _has_text(source_body))
            counts['complete_standard_bodies'] += complete and pinned_body == expected_body
        except (DomainError, KeyError, TypeError, ValueError, AttributeError):
            errors['invalid_sample_record'] += 1
    total = len(records)
    missing_ranks = sum(20 - len(ranks) for ranks in query_ranks.values())
    checks = {
        'sample_size': counts['new_unique_observations'] >= 1000,
        'valid_records': not errors,
        'new_capture_only': not counts['outside_capture_window'] and not counts['non_new_or_unknown_cache'],
        'empty_body_below_one_percent': counts['pinned_body_readable'] == total and total > 0
            and counts['empty_bodies'] * 100 < total,
        'duplicate_below_three_percent': total > 0 and counts['duplicates'] * 100 < total * 3,
        'no_future_times': counts['future_times'] == 0,
        'top20_fields_at_least_98_percent': total > 0 and counts['fields_complete'] * 100 >= total * 98,
        'top20_complete_queries': bool(query_ranks) and missing_ranks == 0 and not counts['conflicting_ranks'],
        'standard_body_roundtrip': counts['pinned_body_readable'] == total and total > 0
            and not counts['source_projection_mismatch'] and not counts['pinned_projection_mismatch'],
        'pinned_readback': total > 0 and not counts['readback_unavailable']
            and not counts['pinned_evidence_mismatch'] and not counts['pinned_body_unknown'],
    }
    return dict(
        schema_version=SCHEMA_VERSION, status='quality_pass' if all(checks.values()) else 'quality_failed',
        production_acceptance=False, source_authenticity='requires_independent_provenance_review',
        environment_binding='operator_manifest_scope_matches_not_platform_staging_attestation',
        manifest_sha256=digest(manifest), sample_rows=total,
        unique_observations=len(identities), new_unique_observations=counts['new_unique_observations'],
        queries=len(query_ranks), missing_top20_positions=missing_ranks,
        checks=checks, failed_checks=[name for name, passed in checks.items() if not passed],
        metrics={name: _ratio(counts[name], counts['pinned_body_readable'] if name == 'empty_bodies' else total) for name in (
            'duplicates', 'conflicting_ranks', 'empty_bodies', 'pinned_body_readable', 'pinned_body_unknown',
            'fields_complete', 'complete_standard_bodies', 'title_missing', 'domain_missing',
            'snippet_missing', 'future_times', 'published_time_unknown', 'outside_capture_window',
            'non_new_or_unknown_cache', 'source_body_empty', 'source_projection_mismatch',
            'pinned_projection_mismatch', 'readback_unavailable', 'pinned_evidence_mismatch',
        )}, errors=dict(errors),
        duplicate_basis='request_id/page/normalized_url OR source_record_key OR document_id/version_id',
        body_basis='pinned_standard_body_not_publisher_full_text',
        inference='descriptive_counts_only_correlated_SERP_rows_not_independent_samples',
    )
