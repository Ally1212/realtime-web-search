"""Bind a saved Google observation to a metric snapshot without changing its text."""
from copy import deepcopy
import json
import os
from pathlib import Path

from .middle_ingest import canonical_hash
from .middle_keyword import timestamp


SNAPSHOT_SCHEMA = 'searchflow-web-observation-snapshot-1'


def observation_snapshots_enabled():
    supplied = os.environ.get('SEARCHFLOW_WEB_OBSERVATION_SNAPSHOTS_ENABLED')
    if supplied is not None:
        return supplied == '1'
    path = Path('/app/state/private/web-observation-snapshots.json')
    if not path.exists():
        return False
    settings = json.loads(path.read_text())
    if not isinstance(settings, dict) or settings.get('version') != 1 or type(settings.get('enabled')) is not bool:
        raise ValueError('Invalid Web observation snapshot settings')
    return settings['enabled']


def with_observation_snapshot(message, *, archived=False):
    source = message['source']
    content = message['content']
    observation = content.get('platform_payload')
    if (source.get('source_platform') != 'google_search'
            or not isinstance(observation, dict)
            or observation.get('schema_version') != 'searchflow-web-link-discovery-1'
            or 'metrics' in message):
        raise ValueError('Expected an unsnapshotted Google Web discovery message')
    observed_at = observation['first_observed_at']
    timestamp(observed_at)
    result = deepcopy(message)
    metrics = dict(snapshot_at=observed_at, platform_metrics=dict(searchflow_observation=dict(
        schema_version=SNAPSHOT_SCHEMA, observation=deepcopy(observation),
        original_source=deepcopy(source), discovery=deepcopy(message['discovery']))))
    metadata = message['discovery'].get('metadata', {})
    for name in ('page', 'position', 'rank_absolute'):
        value = metadata.get(name)
        if type(value) is int and value >= 1:
            metrics['platform_metrics'][name] = value
    result['metrics'] = metrics
    result['provided_capabilities'] = list(dict.fromkeys((*message['provided_capabilities'], 'metrics')))
    result['source'].update(
        source_name='searchflow.google_search.link_discovery.snapshots',
        source_record_key='web-link-discovery:snapshot-1:' + canonical_hash([
            message['dataset_id'], source['source_name'], source['source_record_key']]),
        payload_hash='sha256:' + canonical_hash([content, message['discovery'], metrics]))
    if archived:
        result['source'].pop('collection_task_id', None)
        result['source'].update(source_name='searchflow.google_search.link_discovery.archive_snapshots',
            source_record_key='web-link-discovery:archive-snapshot-1:' + canonical_hash([
                message['dataset_id'], source['source_name'], source['source_record_key']]))
        result['discovery']['acquisition_type'] = 'metrics_snapshot'
        result['source']['payload_hash'] = 'sha256:' + canonical_hash([content, result['discovery'], metrics])
    return result


def snapshot_matches(snapshot, message, document_id, version_id):
    if not isinstance(snapshot, dict):
        return False
    source = message['source']
    expected = dict(dataset_id=message['dataset_id'], document_id=document_id, version_id=version_id,
                    source_platform=source['source_platform'], source_name=source['source_name'],
                    source_record_key=source['source_record_key'])
    if (not isinstance(snapshot.get('id'), str) or not snapshot['id']
            or any(snapshot.get(name) != value for name, value in expected.items())):
        return False
    transport_hash = snapshot.get('payload_hash')
    if not isinstance(transport_hash, str) or transport_hash and transport_hash != source['payload_hash']:
        return False
    metrics = snapshot.get('metrics')
    if not isinstance(metrics, dict):
        return False
    try:
        expected_time = timestamp(message['metrics']['snapshot_at'])
        actual_time = timestamp(snapshot.get('snapshot_at'))
        if (timestamp(metrics.get('snapshot_at')) != expected_time
                or actual_time not in (expected_time, expected_time // 1_000_000 * 1_000_000)):
            return False
    except (ValueError, TypeError, OverflowError):
        return False
    actual = metrics.get('platform_metrics')
    return canonical_hash(actual) == canonical_hash(message['metrics']['platform_metrics'])
