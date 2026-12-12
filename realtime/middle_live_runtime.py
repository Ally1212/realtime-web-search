"""Durable, website-owned Google live-query runner. No global collection switches.

Run inside the collector network with its existing configuration and a separately
mounted Consumer key. Only website-owned task IDs may be executed. Every external
side effect has a persisted identity before the next phase; uploads reuse events.
"""
from __future__ import annotations
import copy
import json
import logging
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import replace
from datetime import datetime, timedelta
from itertools import cycle
from pathlib import Path
from uuid import uuid4

import requests
from psycopg.types.json import Jsonb
from .config import Config
from .product import ProductStore, ProductError, now
from .middle_platform_client import SearchMiddlePlatformClient, SOURCE_PLATFORMS, poll_live_status, verify_live_results
from .middle_collector import DEADLINE_ERRORS, check_claim_agent, collection_deadline, delivery_deadline, mark_live_submission
from .google_whale_readback import WhaleReadbackClient, ReadbackTarget
from .google_data import digest
from .google_serp_domains import annotate
from .image_collection_config import DEFAULT_IMAGE_LIMIT, DEEP_IMAGE_LIMIT
from .image_backoff import IMAGE_DELIVERY_RESERVE_SECONDS, ImageRateWait, check_image_backoff
from .image_delivery import image_records, merge_image_records
from .customer_data import project
from .middle_ingest import (
    WhaleLinkClient, link_message, read_live_receipts, task_spec, collector_capabilities,
    confirmed_receipt, defer_live_retry, live_retry_pending, live_upload_batch, upload_live_messages,
)
from .campaign_store import CampaignStore
from .serp_worker import run_serp_campaign
from .serp_fields import public_fields, result_items, normalize_serp_url
from .proxy_pool import ProxyPool
from .live_collection import (
    COLLECTION_ERROR_CODES, RETRYABLE_COLLECTION_CODES, FEED_DELIVERY_RESERVE_SECONDS, WEB_DELIVERY_RESERVE_SECONDS,
    WEBSITE_WEB_DELIVERY_RESERVE_SECONDS, WEBSITE_WEB_MIN_LIVE_SECONDS, WEBSITE_WEB_READBACK_RESERVE_SECONDS,
    WEB_RECOVERY_ROUNDS, WebRateWait, blocked_web_pages, can_deliver_web_results, check_collection, check_web_first_page, collection_error,
    needs_collection, pending_web_pages, recover_web_pages, retry_interval,
    wait_for_web_capacity,
)

LOG = logging.getLogger(__name__)
MAX_WEB_ADMISSIONS_PER_TICK = 4
MAX_PARALLEL_INGEST_STEPS = 8
REALTIME_COLLECTION_SECONDS = 50


@contextmanager
def web_queue_listener(connection, enabled):
    if not enabled:
        yield
        return
    connection.execute('LISTEN searchflow_web_jobs')
    connection.commit()
    try:
        yield
    finally:
        if not connection.closed:
            connection.execute('UNLISTEN searchflow_web_jobs')
            connection.commit()


def wait_for_web_queue(connection, timeout):
    notifications = connection.notifies(timeout=timeout, stop_after=1)
    try:
        if next(notifications, None) is not None:
            LOG.info('Web queue wakeup received')
    finally:
        notifications.close()


def bind_live_observation(message, *, query_id, task_id, record, image_slice=None):
    """A query observation is distinct from the globally deduplicated URL."""
    # Share one immutable query record across every link document. Deep-copying
    # it per link turns a 100-link query into 100 copies of 100 occurrences and
    # exhausts the collector's memory. The record is never mutated after this
    # point; each message still receives its own independent envelope.
    envelope = dict(schema_version='searchflow-live-links-1', middle_query_id=query_id,
                    collection_task_id=task_id, record=record,
                    platform_metrics=dict(result_count=len(record['occurrences'])))
    message = copy.deepcopy(message)
    if 'assets' in message:
        envelope['assets'] = copy.deepcopy(message['assets'])
    if image_slice is not None:
        envelope['image_slice'] = image_slice
    if message['content'].get('body_text'):
        envelope['search_snapshot_text'] = message['content']['body_text']
    # Keep source/canonical URLs, but do not reuse a previous query's document.
    identity = dict(query_id=query_id, task_id=task_id,
                    external_id=message['content']['external_content_id'])
    message['content']['external_content_id'] = 'searchflow-live:' + digest(identity)
    message['content']['platform_payload'] = envelope
    message['source']['payload_hash'] = 'sha256:' + digest(envelope)
    message['metrics'] = dict(snapshot_at=record['completed_at'], platform_metrics=envelope['platform_metrics'])
    message['provided_capabilities'] = list(dict.fromkeys([*message.get('provided_capabilities', []), 'identity', 'title', 'metrics']))
    return message


def verified_record(reader, state, dataset, source_platform='google_search', *, batch=False):
    """Download payload must come from immutable Consumer versions, never metadata."""
    targets = []
    for message, receipt in zip(state['messages'], state['receipts'], strict=True):
        if receipt['status'] not in ('accepted', 'duplicate'):
            raise ValueError('Persistence has not completed')
        targets.append(ReadbackTarget(receipt['document_id'], receipt['version_id'], dataset,
                                     source_platform, expected_platform_payload_hash=digest(message['content']['platform_payload'])))

    def pairs():
        if batch and len(targets) > 1:
            source = state['messages'][0]['content']['platform_payload']['record'].get('source')
            size = 100 if source == 'google_web' else 25
            for offset in range(0, len(targets), size):
                yield from reader.read_pairs(targets[offset:offset + size])
        else:
            for target in targets:
                yield reader._read_pair(target)

    records, proofs = [], []
    for message, receipt, target, (document, version) in zip(state['messages'], state['receipts'], targets, pairs(), strict=True):
        if not isinstance(version.get('platform_payload'), dict):
            source = message['content']['platform_payload']['record']['source']
            if SOURCE_PLATFORMS.get(source) != source_platform:
                raise ValueError('Pinned payload source differs')
            client = SearchMiddlePlatformClient(reader.base_url, reader._key, source=source, dataset_id=dataset)
            payload = client.read_snapshot(target.document_id, target.version_id,
                expected_payload=message['content']['platform_payload'],
                expected_hash=message['source']['payload_hash'])
            version = {**version, 'platform_payload': payload}
        proof = reader._proof(target, document, version)
        if document.get('external_content_id') != message['content'].get('external_content_id'):
            raise ValueError('Pinned result external identity differs')
        proof.update(terminal_receipt_verified=True, receipt_status=receipt['status'],
                     platform_payload_sha256=target.expected_platform_payload_hash)
        payload = version['platform_payload']
        if (payload.get('schema_version') != 'searchflow-live-links-1'
                or payload.get('middle_query_id') != state['middle_query_id']
                or payload.get('collection_task_id') != state['platform_task_ids'][0]):
            raise ValueError('Pinned payload task identity differs')
        records.append(payload); proofs.append(proof)
    if records and all('image_slice' in item for item in records):
        record = merge_image_records(records)
    elif records and all('image_slice' not in item and digest(item['record']) == digest(records[0]['record'])
                         for item in records):
        record = copy.deepcopy(records[0]['record'])
    elif records and all('image_slice' not in item for item in records):
        parts = [item['record'] for item in records]
        if any(len(part.get('occurrences') or []) != 1 for part in parts):
            if source_platform != 'google_search' or any(
                    part.get('source') != 'google_web'
                    or part.get('delivery_scope') != 'selected_link_observations' for part in parts):
                raise ValueError('Pinned observation differs across links')
            parts = [observation_part(part, message['content'].get('source_url'), keep_adaptation=True)
                     for part, message in zip(parts, state['messages'], strict=True)]
            if any(part is None for part in parts):
                raise ValueError('Pinned Web page does not contain its delivered link')
        record = {k: copy.deepcopy(v) for k, v in parts[0].items()
                  if k not in ('occurrences', 'platform_metrics')}
        occurrences = [part['occurrences'][0] for part in parts]
        ids = [o.get('occurrence_id') for o in occurrences]
        if any(not isinstance(value, str) or not value for value in ids) or len(set(ids)) != len(ids):
            raise ValueError('Pinned occurrence identity differs')
        record['occurrences'] = occurrences
        record['platform_metrics'] = dict(result_count=len(occurrences))
        adaptation = next((part['field_adaptation'] for part in parts if part.get('field_adaptation')), None)
        if adaptation is None:
            record.pop('field_adaptation', None)
        else:
            record['field_adaptation'] = copy.deepcopy(adaptation)
    else:
        raise ValueError('Pinned observation differs across links')
    if len(record['occurrences']) != len(records):
        raise ValueError('Pinned result count differs')
    record.update(provenance='middle_consumer_pinned_versions', middle_query_id=state['middle_query_id'],
                  readback_verified=True, middle_versions=proofs)
    return record


def selected_observation(row, source, limit):
    """Bound delivery without changing saved results or image URL identities."""
    if type(limit) is not int or limit < 1 or (source == 'google_images' and limit > DEEP_IMAGE_LIMIT):
        raise ValueError('Invalid result limit')
    selected, seen = [], set()
    fields = {'google_web': 'organic_results', 'google_news': 'news_results',
              'google_images': 'image_results'}
    candidates = row['response'].get(fields[source], []) if source in fields else result_items(row['response'])
    for item in candidates:
        url = (item.get('image_url') or item.get('link') or '') if source == 'google_images' else normalize_serp_url(item.get('normalized_link') or item.get('link') or '')
        if url and url not in seen:
            seen.add(url)
            selected.append(copy.deepcopy(item))
        if len(selected) >= limit:
            break
    if not selected:
        raise ProductError('middle_empty_results', '本次搜索没有可入库链接', 409)
    raw = copy.deepcopy(row)
    if source in fields:
        raw['response'][fields[source]] = selected
    else:
        delivered = set()
        for topic in raw['response'].get('trending_searches') or []:
            articles = []
            for item in topic.get('articles') or []:
                url = normalize_serp_url(item.get('normalized_link') or item.get('link') or '')
                if url in seen and url not in delivered:
                    articles.append(item)
                    delivered.add(url)
            topic['articles'] = articles
    return selected, raw


def selected_pages(rows, source, limit):
    """Select bounded unique links while retaining each original request envelope.

    Rows must be in execution/page order. Never combine later-page fields into
    the first response: rank, features and request identity remain page-scoped.
    """
    if type(limit) is not int or limit < 1:
        raise ValueError('Invalid result limit')
    seen, selections = set(), []
    remaining = limit
    for row in rows:
        try:
            page_limit = limit if source == 'google_images' else max(limit, len(result_items(row['response'])))
            candidates, _ = selected_observation(row, source, page_limit)
        except ProductError as exc:
            if exc.code != 'middle_empty_results':
                raise
            continue
        selected = []
        for item in candidates:
            url = ((item.get('image_url') or item.get('link') or '') if source == 'google_images'
                   else normalize_serp_url(item.get('normalized_link') or item.get('link') or ''))
            if url in seen:
                continue
            seen.add(url)
            selected.append(item)
            remaining -= 1
            if not remaining:
                break
        if selected:
            raw = copy.deepcopy(row)
            field = {'google_web': 'organic_results', 'google_news': 'news_results',
                     'google_images': 'image_results'}.get(source)
            if field:
                raw['response'][field] = selected
            else:
                delivered = set()
                selected_urls = {normalize_serp_url(i.get('normalized_link') or i.get('link') or '') for i in selected}
                for topic in raw['response'].get('trending_searches') or []:
                    articles = []
                    for item in topic.get('articles') or []:
                        url = normalize_serp_url(item.get('normalized_link') or item.get('link') or '')
                        if url in selected_urls and url not in delivered:
                            articles.append(item)
                            delivered.add(url)
                    topic['articles'] = articles
            selections.append((row, selected, raw))
        if not remaining:
            break
    return selections


def collection_coverage(rows, requested, page_budget, delivered, *, deadline_exceeded=False):
    """Describe observed work without inferring upstream exhaustion or relevance."""
    pages = sorted({r['page'] for r in rows})
    successful = sorted({r['page'] for r in rows if r.get('classification') in ('results', 'empty')})
    attempted_failures = {r['page'] for r in rows if r.get('classification') not in ('results', 'empty')}
    failed = sorted(attempted_failures - set(successful))
    recovered = sorted(attempted_failures & set(successful))
    expected = set(range(1, page_budget + 1))
    missing = sorted(expected - set(successful))
    empty = any(r.get('classification') == 'empty' for r in rows)
    scope_complete = not missing
    reason = ('max_items_reached' if delivered >= requested else 'deadline_exceeded' if deadline_exceeded
              else 'empty_page' if empty
              else 'partial_failure' if failed
              else 'page_budget_exhausted' if len(pages) >= page_budget
              else 'collection_incomplete')
    coverage = dict(requested_max_items=requested, delivered_entities=delivered,
                entity_unit='links', pages_searched=pages, page_budget=page_budget,
                stop_reason=reason, has_more=None, deadline_exceeded=deadline_exceeded,
                partial_failure=bool(failed), scope_complete=scope_complete,
                quantity_fulfilled=delivered >= requested, scope_basis='configured_page_budget',
                upstream_exhausted=None,
                successful_pages=successful, failed_pages=failed, missing_pages=missing,
                retry_recovered_pages=recovered, request_attempt_count=len(rows),
                failure_observation='persisted_request_classifications',
                failures=[dict(page=r['page'], classification=r.get('classification'),
                    http_status=r.get('http_status'), error_code=r.get('error_code'), recovered=r['page'] in successful)
                    for r in rows if r.get('classification') not in ('results', 'empty')],
                relevance_verified=False)
    series = next((row['response']['keyword_trends'] for row in rows
                   if isinstance((row.get('response') or {}).get('keyword_trends'), dict)), None)
    if series is not None and delivered:
        coverage.update(entity_unit='trend_series', point_count=series.get('point_count'),
                        stop_reason='trend_series_collected')
    return coverage


def collection_result(state, document_ids):
    """Report delivery scope alongside receipt-confirmed document IDs."""
    result = dict(document_ids=document_ids)
    if 'web_partial' in state:
        result.update(partial=state['web_partial'], returned_count=len(document_ids))
    if 'image_partial' in state:
        result.update(partial=state['image_partial'], returned_count=len(document_ids))
    if 'maps_context' in state:
        context = state['maps_context']
        coverage = context['collection_coverage']
        result.update(returned_count=len(document_ids), collection_coverage=coverage,
                      stop_reason=coverage.get('stop_reason'), query_snapshot_key=context['query_snapshot_key'])
        return result
    messages = state.get('messages') or ([state['message']] if 'message' in state else [])
    if messages:
        payload = messages[0]['content'].get('platform_payload') or {}
        record_coverage = (payload.get('record') or {}).get('collection_coverage') or {}
        coverage = payload.get('collection_coverage') or record_coverage
        if 'web_partial' in state or 'image_partial' in state or record_coverage.get('entity_unit') == 'trend_series':
            coverage = record_coverage
        if coverage:
            result.update(collection_coverage=coverage, stop_reason=coverage.get('stop_reason'))
            if ('web_partial' in state and type(coverage.get('requested_max_items')) is int
                    and all(receipt.get('status') in ('accepted', 'duplicate') for receipt in state.get('receipts', []))):
                from .web_quantity_policy import delivery_summary
                result.update(delivery_summary(coverage['requested_max_items'], len(document_ids),
                    stop_reason=coverage.get('stop_reason'), scope_complete=coverage.get('scope_complete') is True))
            if 'web_partial' in state and coverage.get('scope_complete') is False:
                result['partial'] = True
    return result


def observation_quality(record):
    """Field availability is measurable; relevance needs a separate review."""
    items = record.get('occurrences') or []
    counts = dict(title=0, snippet=0, link=0, publisher=0)
    for item in items:
        counts['title'] += bool(item.get('title'))
        counts['snippet'] += bool(item.get('snippet'))
        counts['link'] += bool((item.get('url') or {}).get('original_url'))
        counts['publisher'] += bool((item.get('source_fields') or {}).get('publisher'))
    result = dict(entity_count=len(items), entity_unit='links', field_present_counts=counts,
                relevance_status='not_independently_verified',
                publisher_page_verified=False, article_body_collected=False,
                ordering='rss_feed_order' if record.get('source') == 'google_news' else 'source_observed_order')

    series=[t.get('numeric_trend_series') for t in record.get('topics',[]) if isinstance(t.get('numeric_trend_series'),dict)]
    if series:result.update(entity_unit='keyword_trend_series',entity_count=len(series),time_point_count=sum(len(s.get('points',[])) for s in series),measurement='relative_interest_index_0_100',ordering='chronological_utc')
    return result


def observation_part(record, url, *, keep_adaptation=False):
    """One link document carries only its own occurrence.

    A 100-link query previously embedded the whole 100-occurrence record in
    every document (~1.3 MB each, 139 MB per query), which made bulk ingest
    exceed the platform body limit and exhausted the collector's memory. The
    readback verifier merges these single-occurrence parts back into one
    observation. Page-level evidence and the field adaptation are kept once
    instead of once per link.
    """
    wanted = normalize_serp_url(url or '')
    occurrences = record.get('occurrences') or []
    match = None
    if wanted:
        for occurrence in occurrences:
            candidate = normalize_serp_url((occurrence.get('url') or {}).get('original_url')
                                           or occurrence.get('article_url') or '')
            if candidate and candidate == wanted:
                match = occurrence
                break
    if match is None:
        return None
    return occurrence_part(record, match, keep_adaptation=keep_adaptation)


def occurrence_part(record, match, *, keep_adaptation):
    drop = {'page_observations', 'occurrences'}
    if not keep_adaptation:
        drop.add('field_adaptation')
    part = {k: v for k, v in record.items() if k not in drop}
    part['occurrences'] = [match]
    part['platform_metrics'] = dict(result_count=1)
    return part


def combined_observation(selections):
    """Keep the download envelope shared while retaining page-scoped evidence."""
    records = [{**project(raw), **({'page': raw['page']} if 'page' in raw else {})} for _, _, raw in selections]
    if not records:
        raise ValueError('No selected observations')
    record = copy.deepcopy(records[0])
    record['delivery_scope'] = 'selected_link_observations'
    if len(records) > 1:
        record['page_observations'] = records
        record['request_ids'] = [r['request_id'] for r in records]
        record['occurrences'] = [item for r in records for item in r['occurrences']]
        record['topics'] = [item for r in records for item in r.get('topics', [])]
        record['completed_at'] = max(r['completed_at'] for r in records)
        record['envelope_scope'] = 'first_page_metadata_with_combined_occurrences'
        record['source_response_hash_scope'] = 'first_page'
        record['page_response_hashes'] = [dict(request_id=r['request_id'],
            source_response_hash=r.get('source_response_hash')) for r in records]
        if any(r.get('field_adaptation') for r in records):
            adaptation = copy.deepcopy(record.get('field_adaptation') or {})
            for section in ('items', 'topics', 'features'):
                adaptation[section] = [item for r in records
                    for item in (r.get('field_adaptation') or {}).get(section, [])]
            record['field_adaptation'] = adaptation
    record['quality_observation'] = observation_quality(record)
    return record


def owned_claim_job(task, jobs, config):
    """Resolve a platform claim to an already bound website job, across Google modes."""
    for job in jobs:
        state = job.get('response') or {}
        if state.get('platform_task_ids') != [task.get('id')]:
            continue
        if state.get('middle_query_id') != task.get('payload', {}).get('live_query_id'):
            raise ValueError('Claim query identity differs')
        source = job['parameters'].get('source', 'google_web')
        spec = task_spec(task, config, source=source)
        expected_count = job['parameters'].get('max_items', job['parameters'].get('depth', 20 if source == 'google_images' else 10))
        if spec['max_items'] != expected_count:
            raise ValueError('Claim result limit differs')
        for field in ('query', 'region', 'language'):
            if task['payload'].get(field) != job['parameters'].get(field):
                raise ValueError('Claim parameters differ')
        return job
    return None


class LiveRunner:
    lease_capacity = None

    def __init__(self, config, consumer_key, *, source=None, additional_sources=None):
        task_types = tuple(kind for kind in ('live_query', 'keyword_search') if kind in config.whale_supported_task_types)
        if not task_types:
            raise ValueError('No supported collector task type configured')
        self.live_enabled = 'live_query' in task_types
        self.config = replace(config, whale_supported_task_types=task_types,
                              content_fetch_enabled=False, google_web_max_pages=1, google_web_pages_per_batch=1)
        self.store = ProductStore(config.database_url)
        self.links = CampaignStore(config.database_url, initialize=False)
        self.proxy_pool = ProxyPool(config) if config.default_proxy_profile != 'direct' else None
        self.source = source or {'google_search':'google_web', 'google_news':'google_news', 'google_trends':'google_trends'}.get(config.whale_source_platform)
        if self.source is None or SOURCE_PLATFORMS.get(self.source) != config.whale_source_platform:
            raise ValueError('Unsupported middle runner source')
        self.additional_sources = dict(additional_sources or {})
        if self.additional_sources and (self.source != 'google_web'
                or set(self.additional_sources) - {'google_news', 'google_trends', 'google_maps'}):
            raise ValueError('Additional sources must extend the Google Web collector')
        if 'google_maps' in self.additional_sources and self.live_enabled and self.config.whale_dataset_id == 'validation_raw':
            raise ValueError('Maps validation scope only supports keyword_search')
        self.collector = WhaleLinkClient(self.config, source=self.source,
                                         search_snapshots=self.source == 'google_web',
                                         additional_sources=self.additional_sources)
        self.middle = (SearchMiddlePlatformClient(self.collector.base_url, consumer_key,
                                                source=self.source, dataset_id=config.whale_dataset_id)
                       if self.live_enabled else None)
        from .middle_keyword_runtime import web_link_discovery_enabled
        self.reader = (WhaleReadbackClient(self.collector.base_url, consumer_key, min_interval_seconds=2)
                       if self.live_enabled or consumer_key and self.source == 'google_web'
                       and web_link_discovery_enabled() else None)

    def stop_campaign(self, state, status='canceled'):
        if state.get('local_campaign_id'):
            with self.store.base.connect() as db:
                db.execute("UPDATE campaigns SET status='stopped' WHERE id=%s", (state['local_campaign_id'],))
                db.execute('UPDATE whale_task_runs SET status=%s,updated_at=now() WHERE campaign_id=%s', (status,state['local_campaign_id']))

    def save(self, job, state, *, collected_record=None):
        with self.store.base.connect() as db:
            saved = db.execute("""UPDATE sf_jobs SET response=%s,
                status=CASE WHEN status='queued' THEN 'running' ELSE status END
                WHERE id=%s AND (status IN('queued','running') OR
                    (status='cancelled' AND %s AND NOT coalesce(response ? 'middle_query_id', false)))
                RETURNING status""", (Jsonb(state), job['id'], bool(state.get('middle_query_id')))).fetchone()
            if not saved or saved['status'] != 'running':
                return False
            if collected_record is not None:
                from .google_serp_query import publish_collected_result
                publish_collected_result(self.store.base, job['id'], collected_record, db=db)
                if state.get('realtime_prepared') and state.get('local_campaign_id'):
                    db.execute("UPDATE campaigns SET status='paused' WHERE id=%s AND status='active'",
                               (state['local_campaign_id'],))
            return True

    def heartbeat(self, job, state):
        with self.store.base.connect() as db:
            current = db.execute('SELECT status FROM sf_jobs WHERE account_id=%s AND id=%s',
                                 (job['account_id'], job['id'])).fetchone()
        if not current or current['status'] not in ('queued', 'running', 'cancelled'):
            raise ProductError('cancelled', '本次任务已经结束', 409)
        if current['status'] == 'cancelled':
            self.middle.cancel(state['middle_query_id'])
            self.stop_campaign(state)
            raise ProductError('cancelled', '中台请求已取消', 409)
        delivery_deadline(state)
        try:
            result = self.collector.post('/v1/collection/tasks/'+state['platform_task_ids'][0]+'/heartbeat',
                                         dict(agent_id=self.collector.agent_id))
        except RuntimeError as exc:
            if getattr(exc, 'status_code', None) == 409:
                self.release_claim(job, state)
            raise
        # A platform control signal is not permission to finish a cancelled task.
        if result.get('control_signal', result.get('control')) in ('cancel', 'stop', 'pause'):
            raise ProductError('middle_controlled', '中台任务已暂停或取消', 409)
        direct = getattr(self, 'direct', None)
        if direct is not None:
            direct.renew_keywords()
            direct.renew_other_keywords()

    def release_claim(self, job, state):
        state.pop('task', None)
        state['middle_claim_waiting'] = True
        self.save(job, state)

    def query_status(self, job, state, *, renew=True):
        return poll_live_status(state, lambda: self.middle.status(state['middle_query_id']),
                                renew=(lambda: self.heartbeat(job, state)) if renew else None)

    def fail_collection(self, job, state, code):
        try:
            self.collector.post('/v1/collection/tasks/'+state['platform_task_ids'][0]+'/fail',
                                dict(agent_id=self.collector.agent_id, message=code, retry=False))
        except RuntimeError as exc:
            if getattr(exc, 'status_code', None) != 409:
                raise
            status = self.middle.status(state['middle_query_id'])['platform_status']
            if status not in ('failed', 'canceled'):
                if job['deadline_at'] > now():
                    raise
                self.middle.cancel(state['middle_query_id'])
        self.stop_campaign(state, 'failed')
        self.store.finish(job['id'], 'failed', state, code)

    def collect(self, job, state, *, precollect=False):
        if self.source == 'google_images':
            from .image_collection_config import require_image_collection
            require_image_collection()
        if precollect:
            requested = job['parameters']['max_items']
            spec = dict(max_items=requested, page_size=10, options=dict(
                web_region=job['parameters']['region'], web_language=job['parameters']['language'],
                customer_private=True))
        else:
            collection_deadline(state['task']['payload'])
            spec = task_spec(state['task'], self.config, source=self.source)
        realtime_serp = self.source == 'google_web' and job.get('serp_run', False)
        if realtime_serp:
            from .google_serp_query import realtime_page_budget
            page_budget = realtime_page_budget(self.store.base, job['id'])
            if page_budget is None:
                raise ProductError('serp_run_missing', '实时搜索任务绑定缺失', 503)
            spec = dict(spec, google_pages=page_budget, max_pages=page_budget,
                        options={**spec['options'], 'web_pages': page_budget, 'require_locale_evidence': True})
        with self.store.base.connect() as db:
            owned = db.execute('SELECT campaign_id,status FROM sf_jobs WHERE id=%s FOR UPDATE', (job['id'],)).fetchone()
            if owned['status'] not in ('queued','running'):
                raise ProductError('cancelled','请求已取消',409)
            cid = str(owned['campaign_id']) if owned['campaign_id'] else str(uuid4())
            if not owned['campaign_id']:
                db.execute("INSERT INTO campaigns(id,query,aliases,sources,daily_target,proxy_profile,status) VALUES(%s,%s,'[]',%s,10,%s,'active')", (cid,job['parameters']['query'],Jsonb([self.source]),self.config.default_proxy_profile))
                db.execute('INSERT INTO serp_task_options(campaign_id,options) VALUES(%s,%s)', (cid,Jsonb(spec['options'])))
                db.execute('UPDATE sf_jobs SET campaign_id=%s WHERE id=%s', (cid,job['id']))
                if not precollect:
                    self.bind_campaign_task(db, cid, state)
            db.execute("UPDATE campaigns SET status='active' WHERE id=%s", (cid,))
        # No legacy whale_serp_jobs/outbox entry: the old runner cannot heartbeat,
        # complete or change registration for these independently owned tasks.
        state['local_campaign_id'] = cid
        state['stage'] = 'collecting_realtime' if precollect else 'collecting'
        self.save(job,state)
        def saved():
            return self.campaign_rows(cid)
        rows = saved()
        collection_errors = ()
        if self.source == 'google_web':
            check_web_first_page(rows, collection_errors)
        prioritize_coverage = self.source == 'google_web' and bool(job.get('queue_expires_at')) and not realtime_serp
        reserve = {'google_web': (WEBSITE_WEB_DELIVERY_RESERVE_SECONDS if prioritize_coverage
                                 else WEB_DELIVERY_RESERVE_SECONDS),
                   'google_images': IMAGE_DELIVERY_RESERVE_SECONDS,
                   'google_news': FEED_DELIVERY_RESERVE_SECONDS,
                   'google_trends': FEED_DELIVERY_RESERVE_SECONDS}
        stop_at = job['deadline_at'].timestamp() - reserve.get(self.source, 0)
        if precollect:
            stop_at = min(stop_at, (job['enqueued_at'] + timedelta(seconds=REALTIME_COLLECTION_SECONDS)).timestamp())
        else:
            stop_at = min(stop_at, collection_deadline(state['task']['payload']).timestamp()
                          - reserve.get(self.source, 0))
        if self.source == 'google_images':
            check_image_backoff(rows, deadline=stop_at, requested=spec['max_items'], now=time.time())
        initial_pass = needs_collection(self.source, rows, spec['google_pages'])
        if time.time() < stop_at and (initial_pass or self.source == 'google_web'):
            pages = {r['page'] for r in rows if r['classification'] in ('results', 'empty')} | blocked_web_pages(rows)
            if prioritize_coverage and initial_pass:
                # Finish the first pass before spending time retrying a page.
                pages.update(r['page'] for r in rows)
            stopped = threading.Event(); errors = []
            def pulse():
                while not stopped.wait(10):
                    try: self.heartbeat(job, state)
                    except Exception as exc:
                        errors.append(exc)
                        with self.links.connect() as db:
                            db.execute("UPDATE campaigns SET status='paused' WHERE id=%s", (cid,))
                        return
            thread = None
            if not precollect:
                thread = threading.Thread(target=pulse, daemon=True)
                thread.start()
            collection_config = replace(self.config, google_web_max_pages=spec['google_pages'],
                                        google_web_pages_per_batch=spec['google_pages'],
                                        content_fetch_enabled=False)
            if realtime_serp:
                collection_config = replace(collection_config, serp_features_enabled=True)
            resume = {'skip_web_pages': pages} if self.source == 'google_web' and pages else {}
            if getattr(self, 'proxy_pool', None) is not None:
                resume['proxy_pool'] = self.proxy_pool
            if self.source in ('google_web', 'google_news', 'google_trends', 'google_images'):
                resume['collection_stop_at'] = stop_at
            if self.source in ('google_news', 'google_trends'):
                def show_proxy_switch():
                    if state.get('stage') != 'switching_proxy':
                        state.update(stage='switching_proxy')
                        self.save(job, state)
                resume['on_proxy_switch'] = show_proxy_switch
            def run(**overrides):
                return run_serp_campaign(cid, collection_config,
                                         should_continue=lambda: time.time() < stop_at and not errors,
                                         **(resume | overrides))
            try:
                if initial_pass:
                    collection_errors = run()
                    rows = saved()
                    if self.source == 'google_images':
                        check_image_backoff(rows, deadline=stop_at, requested=spec['max_items'], now=time.time())
                if self.source == 'google_web':
                    rows, collection_errors = recover_web_pages(
                        rows, collection_errors, spec=spec, state=state, save=lambda: self.save(job, state),
                        run=run, read=saved, can_start=lambda: time.time()+5 < stop_at and not errors,
                        remaining=lambda: stop_at-time.time(), prioritize_coverage=prioritize_coverage,
                        refresh_successful=not realtime_serp)
            finally:
                stopped.set()
                if thread is not None:
                    thread.join()
            if errors: raise errors[0]
        cutoff = time.time() >= stop_at
        if cutoff and not collection_errors:
            collection_errors = (state.get('collection_retry_code') or 'search_deadline_exceeded',)
        candidates = [r for r in rows if r['classification'] in ('results', 'empty')]
        selections = selected_pages(candidates, self.source, spec['max_items'])
        count = sum(len(items) for _, items, _ in selections)
        if self.source == 'google_web':
            check_web_first_page(rows, collection_errors, before_delivery=True)
            wait_for_web_capacity(collection_errors, state=state, count=count, requested=spec['max_items'],
                                  remaining=stop_at-time.time(),
                                  coverage_pending=prioritize_coverage and bool(pending_web_pages(rows, spec['google_pages'])))
        deliver_saved = self.source == 'google_web' and can_deliver_web_results(
            rows, count, spec['max_items'], collection_finished=cutoff or bool(state.get('web_recovery_stop_reason')))
        check_collection(self.source, rows, collection_errors, spec['google_pages'], deliver_saved=deliver_saved)
        if not selections:
            raise ProductError('middle_empty_results', '本次搜索没有可入库链接', 409)
        record = combined_observation(selections)
        if self.source == 'google_web':
            annotate(record)
        if realtime_serp:
            from .google_serp_locale import validate_locale
            from .discovery import GoogleBlocked
            try:
                record['locale_observations'] = [
                    validate_locale(row['response'].get('upstream_response'), job['parameters']['region'],
                                    job['parameters']['language'], page=row['page']) for row, _, _ in selections]
            except GoogleBlocked as error:
                raise ProductError(error.reason, '搜索地区证据不完整或不匹配', 503) from None
        coverage = collection_coverage(rows, spec['max_items'], spec['google_pages'], count,
                                       deadline_exceeded=cutoff)
        record['collection_coverage'] = coverage
        if self.source == 'google_web':
            if collection_errors:
                coverage['interruption_code'] = collection_error(rows, collection_errors)
            coverage['recovery_rounds'] = state.get('web_recovery_rounds', 0)
            coverage['recovery_limit'] = WEB_RECOVERY_ROUNDS
            coverage['rate_limit_waits'] = state.get('web_rate_waits', 0)
            if state.get('web_recovery_stop_reason'):
                coverage['recovery_stop_reason'] = state['web_recovery_stop_reason']
            state['web_partial'] = count < spec['max_items'] or not coverage['scope_complete']
        deep_images = self.source == 'google_images' and spec['max_items'] > DEFAULT_IMAGE_LIMIT
        if deep_images:
            state['image_partial'] = count < spec['max_items']
            coverage['scope_complete'] = not state['image_partial']
            if state['image_partial'] and coverage['stop_reason'] == 'page_budget_exhausted':
                coverage['stop_reason'] = 'image_scan_ended'
        if precollect:
            state.update(stage='realtime_prepared', realtime_prepared=True)
            self.save(job, state, collected_record=record)
            return
        self.stage_messages(job, state, selections, record, deep_images=deep_images,
                            publish=realtime_serp)
        with self.links.connect() as db:
            db.execute("UPDATE campaigns SET status='paused' WHERE id=%s AND status='active'", (cid,))

    def campaign_rows(self, campaign_id):
        with self.links.connect() as db:
            return db.execute("""SELECT r.* FROM serp_campaign_requests cr JOIN serp_requests r USING(request_id)
                WHERE cr.campaign_id=%s ORDER BY page,completed_at,request_id""", (campaign_id,)).fetchall()

    def bind_campaign_task(self, db, campaign_id, state):
        db.execute("""INSERT INTO whale_task_runs(task_id,campaign_id,dataset_id,source_platform,task_type,payload,status)
            VALUES(%s,%s,%s,%s,'live_query',%s,'running') ON CONFLICT(task_id) DO NOTHING""",
                   (state['platform_task_ids'][0], campaign_id, self.config.whale_dataset_id,
                    self.config.whale_source_platform, Jsonb(state['task']['payload'])))
        binding = db.execute('SELECT campaign_id FROM whale_task_runs WHERE task_id=%s',
                             (state['platform_task_ids'][0],)).fetchone()
        if not binding or str(binding['campaign_id']) != campaign_id:
            raise ProductError('middle_ingest_rejected', '中台任务绑定到另一个采集任务', 503)

    def stage_realtime_messages(self, job, state):
        campaign_id = state['local_campaign_id']
        spec = task_spec(state['task'], self.config, source='google_web')
        if (spec['max_items'] != job['parameters']['max_items']
                or any(state['task']['payload'].get(field) != job['parameters'][field]
                       for field in ('query', 'region', 'language'))):
            raise ProductError('middle_ingest_rejected', '中台任务和实时查询范围不一致', 503)
        with self.store.base.connect() as db:
            snapshot = db.execute("""SELECT r.result FROM sf_google_realtime_serp_runs r
                JOIN sf_jobs j ON j.id=r.job_id AND j.account_id=r.account_id
                WHERE j.id=%s AND j.campaign_id=%s AND j.status='running' FOR UPDATE OF j""",
                                  (job['id'], campaign_id)).fetchone()
            if not snapshot or not snapshot['result']:
                raise ProductError('middle_ingest_rejected', '找不到已收集的实时结果', 503)
            self.bind_campaign_task(db, campaign_id, state)
        record = snapshot['result']
        with self.store.base.connect() as db:
            modules = db.execute('SELECT autocomplete FROM sf_google_realtime_serp_runs WHERE job_id=%s', (job['id'],)).fetchone()['autocomplete']
        record['autocomplete_collection'] = modules
        observed = {(item['request_id'], item['source_record_hash']) for item in record['occurrences']}
        selections = []
        for row in self.campaign_rows(campaign_id):
            items = [item for item in result_items(row['response'])
                     if (str(row['request_id']), digest(public_fields(item))) in observed]
            if items:
                selections.append((row, items, row))
        if sum(len(items) for _, items, _ in selections) != len(observed) or len(observed) != len(record['occurrences']):
            raise ProductError('middle_ingest_rejected', '实时结果和原始搜索记录不一致', 503)
        self.stage_messages(job, state, selections, record)

    def precollect_realtime(self, job):
        from .google_autocomplete import collect_for_run
        with self.store.base.connect() as db:
            prepared = db.execute('SELECT result IS NOT NULL prepared FROM sf_google_realtime_serp_runs WHERE job_id=%s',
                                  (job['id'],)).fetchone()
        if prepared and prepared['prepared']:
            collect_for_run(self.store.base, job['id'], self.config, getattr(self, 'proxy_pool', None))
            return
        if (job['queue_expires_at'] or job['deadline_at']) <= now() and not job['enqueued_at']:
            self.store.finish(job['id'], 'failed', {'credit_reservation': 'not_requested'}, 'search_queue_expired')
            return
        with self.store.base.connect() as db:
            started = db.execute("""UPDATE sf_jobs SET
                deadline_at=CASE WHEN enqueued_at IS NULL THEN statement_timestamp()+(deadline_at-created_at)
                                 ELSE deadline_at END,
                enqueued_at=coalesce(enqueued_at,statement_timestamp())
                WHERE id=%s AND status IN('queued','running') AND NOT coalesce(response ? 'middle_query_id',false)
                AND NOT coalesce(response ? 'realtime_prepared',false)
                RETURNING *""", (job['id'],)).fetchone()
        if not started:
            return
        job = dict(started, serp_run=True)
        state = job['response'] or {}
        try:
            self.collect(job, state, precollect=True)
            collect_for_run(self.store.base, job['id'], self.config, getattr(self, 'proxy_pool', None))
        except ProductError as error:
            remaining = (job['enqueued_at'] + timedelta(seconds=REALTIME_COLLECTION_SECONDS) - now()).total_seconds()
            if error.code in RETRYABLE_COLLECTION_CODES and remaining > 4:
                retry = min(getattr(error, 'retry_at', time.time() + retry_interval(error.code)),
                            time.time() + remaining)
                state.update(realtime_retry_at=retry, collection_retry_code=error.code)
                self.save(job, state)
            else:
                state['credit_reservation'] = 'not_requested'
                self.store.finish(job['id'], 'failed', state, error.code)

    def run_realtime_precollection(self, stop):
        from .google_autocomplete import recover_interrupted
        recover_interrupted(self.store.base)
        active = {}
        retry_at = {}
        with ThreadPoolExecutor(max_workers=2, thread_name_prefix='realtime-serp-search') as pool:
            while not stop.is_set():
                try:
                    clock = time.monotonic()
                    retry_at = {jid: until for jid, until in retry_at.items() if until > clock}
                    for job_id, future in list(active.items()):
                        if future.done():
                            del active[job_id]
                            try:
                                future.result()
                            except Exception as error:
                                LOG.warning('realtime search %s: %s', job_id, type(error).__name__)
                                retry_at[job_id] = clock + 3
                    if len(active) < 2:
                        with self.store.base.connect() as db:
                            waiting = db.execute("""SELECT j.id,j.enqueued_at,j.queue_expires_at,j.deadline_at
                                FROM sf_google_realtime_serp_runs r JOIN sf_jobs j
                                  ON j.id=r.job_id AND j.account_id=r.account_id
                                WHERE j.status IN('queued','running') AND (r.result IS NULL OR r.autocomplete->>'status'='pending')
                                  AND NOT coalesce(j.response ? 'middle_query_id',false)
                                  AND coalesce((j.response->>'realtime_retry_at')::double precision,0)
                                    <= extract(epoch FROM clock_timestamp())
                                  AND NOT (j.id=ANY(%s::uuid[]))
                                ORDER BY j.created_at,j.id LIMIT %s""",
                                (list(active) + list(retry_at), 2-len(active))).fetchall()
                        for job in waiting:
                            active[job['id']] = pool.submit(self.precollect_realtime, job)
                except Exception as error:
                    LOG.warning('realtime search queue: %s', type(error).__name__)
                    stop.wait(3)
                stop.wait(0.1 if active else 0.25)

    @contextmanager
    def realtime_precollection(self):
        stop = threading.Event()
        thread = threading.Thread(target=self.run_realtime_precollection, args=(stop,),
                                  name='realtime-serp-queue', daemon=True)
        thread.start()
        try:
            yield
        finally:
            stop.set()
            thread.join()

    def stage_messages(self, job, state, selections, record, *, deep_images=False, publish=False):
        records = image_records(record) if deep_images else None
        web_occurrences = ({(o['request_id'], o['source_record_hash']): o for o in record['occurrences']}
                           if self.source == 'google_web' else {})
        built = []
        sliced = 0
        for row, selected, raw in selections:
            for item in selected:
                _, message = link_message(row, item, self.config, state['platform_task_ids'][0],
                                          search_snapshot=self.source == 'google_web')
                image_slice = None
                if records is not None:
                    part, image_slice = next(records)
                elif self.source == 'google_web':
                    match = web_occurrences.get((str(row['request_id']), digest(public_fields(item))))
                    if match is None:
                        raise ProductError('middle_ingest_rejected', '网页结果与采集记录无法一一对应', 503)
                    part = occurrence_part(record, match, keep_adaptation=not built)
                else:
                    part = observation_part(
                        record,
                        (message['content'].get('source_url')
                         or message['content'].get('canonical_url') or ''),
                        keep_adaptation=(sliced == 0))
                    if part is not None:
                        sliced += 1
                    else:
                        part = record
                built.append((message, part, image_slice))
        if records is None and sliced and sliced < len(built):
            # Mixed shapes cannot be merged deterministically; fall back to the
            # shared full record so the fixed-version contract stays exact.
            built = [(message, record, None) for message, _, _ in built]
        messages = []
        for message, part, image_slice in built:
            message = bind_live_observation(message, query_id=state['middle_query_id'],
                                            task_id=state['platform_task_ids'][0], record=part,
                                            image_slice=image_slice)
            message['discovery']['acquisition_type'] = 'live_query'
            message['discovery']['collector'] = self.collector.agent_id
            messages.append(message)
        state.update(messages=messages, stage='ingest_pending')
        state.pop('collection_retry_at', None)
        state.pop('collection_retry_code', None)
        # Persist event keys/payload BEFORE submitting. Restart reuses these.
        if publish:
            self.save(job, state, collected_record=record)
        else:
            self.save(job, state)

    def upload(self, state, *, before_submit=None):
        # No global uploads flag and no unrelated outbox: only this owned batch.
        # Large 100-link queries must be split so the platform does not reject
        # the whole batch with HTTP 413.
        upload_live_messages(self.collector, self.config, state['messages'], before_submit=before_submit)

    def claim_website_task(self, job, state, fast_path):
        with self.lease_capacity.claim_slot() if self.lease_capacity is not None else nullcontext(True) as available:
            if not available:
                return False
            capability_source = self.source if self.source in ('google_news', 'google_trends') else self.collector.source
            claimed = self.collector.post('/v1/collection/tasks/claim', dict(agent_id=self.collector.agent_id,
                supported_task_types=['live_query'], supported_platforms=[self.config.whale_source_platform],
                declared_capabilities=[*collector_capabilities(capability_source),
                                       *(['body'] if self.source == 'google_web' else [])], limit=1)).get('tasks') or []
            if not claimed:
                if fast_path and not state.get('middle_claim_waiting'):
                    state['middle_claim_waiting'] = True
                    state['middle_status_check_at'] = time.time() + 15
                    self.save(job, state)
                return False
            task = claimed[0]
            check_claim_agent(task, self.collector.agent_id)
            try:
                collection_deadline(task.get('payload'))
            except ProductError as exc:
                self.collector.post('/v1/collection/tasks/'+task['id']+'/fail',
                                    dict(agent_id=self.collector.agent_id, message=exc.code, retry=False))
                if task['id'] == state['platform_task_ids'][0]:
                    state['task'] = task
                    self.stop_campaign(state, 'failed')
                    self.store.finish(job['id'], 'failed', state, exc.code)
                return False
            keys = ('id', 'task_type', 'dataset_id', 'source_platform', 'payload', 'required_capabilities')
            binding = {key: task[key] for key in keys if key in task}
            if (task['id'] != state['platform_task_ids'][0]
                    or task['payload']['live_query_id'] != state['middle_query_id']):
                with self.store.base.connect() as db:
                    candidates = db.execute("SELECT * FROM sf_jobs WHERE parameters->>'provider'='middle' AND status IN('queued','running') AND response->'platform_task_ids' ? %s", (task['id'],)).fetchall()
                target = owned_claim_job(task, candidates, self.config)
                if target is None:
                    self.direct.accept(task)
                else:
                    target_state = copy.deepcopy(target['response'])
                    if not target_state.get('task'):
                        target_state['task'] = binding
                        self.save(target, target_state)
                return False
            state['task'] = binding
            self.save(job, state)
            return True

    def advance(self, job, *, admission_only=False, defer_readback=False, prepare_only=False, owned_only=False,
                parallel=False):
        state = job['response'] or {}
        if parallel:
            owned_only = True
            admission_only = not state.get('middle_query_id')
        if state.get('stage') == 'readback_pending' and job['status'] != 'cancelled':
            if not defer_readback:
                self.finish_readback(job, state)
            return
        status = None
        if state.get('receipts') and job['status'] != 'cancelled':
            status = self.query_status(job, state)
            if status is None:
                return
            if status['platform_status'] in ('succeeded', 'partial'):
                self.authorize_readback(job, state, defer_readback=defer_readback)
                return
        if job.get('serp_run') and state.get('realtime_prepared') and not state.get('middle_query_id'):
            with self.store.base.connect() as db:
                db.execute("""UPDATE sf_google_realtime_serp_runs SET
                    autocomplete='{"status":"failed","error_code":"autocomplete_transport_unknown"}'::jsonb
                    WHERE job_id=%s AND autocomplete->>'status'='running'
                    AND (autocomplete->>'started_at')::timestamptz<clock_timestamp()-interval '30 seconds'""", (job['id'],))
                module = db.execute('SELECT autocomplete FROM sf_google_realtime_serp_runs WHERE job_id=%s', (job['id'],)).fetchone()
            if module and module['autocomplete']['status'] in ('pending', 'running') and job['deadline_at'] > now():
                return
        from .image_collection_config import image_collection_enabled
        if self.source == 'google_images' and not image_collection_enabled() and job['status'] in ('queued', 'running'):
            from .image_collection_config import IMAGE_RETIRED_CODE
            if state.get('middle_query_id'):
                cancelled = self.middle.cancel(state['middle_query_id'])
                if cancelled.get('platform_status') not in ('canceled', 'failed', 'succeeded', 'partial'):
                    raise ProductError('middle_cancellation_pending', '图片任务退役，等待中台确认终态', 503)
                state['retirement_middle_status'] = cancelled['platform_status']
            else:
                state['credit_reservation'] = 'not_requested'
            self.stop_campaign(state, 'failed')
            state['stage'] = IMAGE_RETIRED_CODE
            self.store.finish(job['id'], 'failed', state, IMAGE_RETIRED_CODE)
            return
        if not state.get('middle_query_id'):
            if job['status'] == 'cancelled' or (job.get('serp_run') and not state.get('realtime_prepared')):
                return
            if job.get('queue_expires_at') and not job.get('enqueued_at'):
                minimum_window = (WEBSITE_WEB_MIN_LIVE_SECONDS + WEBSITE_WEB_READBACK_RESERVE_SECONDS
                                  if job['parameters'].get('source') == 'google_web' else 0)
                with self.store.base.connect() as db:
                    started = db.execute("""UPDATE sf_jobs SET enqueued_at=statement_timestamp(),
                        deadline_at=statement_timestamp()+greatest(deadline_at-created_at,%s*interval '1 second')
                        WHERE id=%s AND status='queued' AND enqueued_at IS NULL
                            AND queue_expires_at>clock_timestamp()
                        RETURNING enqueued_at,deadline_at""", (minimum_window,job['id'])).fetchone()
                if not started:
                    if job['queue_expires_at'] <= now():
                        self.store.finish(job['id'], 'failed', error='search_queue_expired')
                    return
                job = job | started
            if job['deadline_at'] < now():
                self.store.finish(job['id'], 'failed', error='middle_submission_deadline_exceeded'); return
            proxy_admission = (self.source == 'google_web' and not state.get('realtime_prepared')
                               and getattr(self, 'proxy_pool', None) is not None)
            if (proxy_admission and not state.get('middle_submission_started')
                    and not self.proxy_pool.cache.stats(self.config.default_proxy_profile)['usable']):
                state.update(credit_reservation='not_requested', stage='proxy_pool_unavailable')
                self.store.finish(job['id'], 'failed', state, 'proxy_pool_unavailable')
                return
            if not (prepare_only or owned_only) and self.lease_capacity is None:
                self.collector.register()
            p = {k:v for k,v in job['parameters'].items() if k in ('query','source','region','language','trends_mode','trends_time_range','max_items')}
            website_web = p.get('source') == 'google_web' and job.get('queue_expires_at')
            if proxy_admission and not state.get('middle_submission_started'):
                state['middle_submission_started'] = True
                self.save(job, state)
            state.update(self.middle.create(str(job['account_id']), p, job['idempotency_key'],
                                            **({'website_web': True} if website_web else {})))
            self.save(job, state)
        if admission_only:
            return
        settling = False
        if state.get('task') and job['status'] != 'cancelled':
            try:
                hard_deadline = delivery_deadline(state)
                settling = bool(state.get('ingest_started_at') is not None and time.time() >= hard_deadline)
            except ProductError as exc:
                self.fail_collection(job, state, exc.code)
                return
        if job['status'] == 'cancelled' or job['deadline_at'] < now() and not settling:
            code = state.get('collection_failure_code') or state.get('collection_retry_code')
            if job['status'] != 'cancelled' and code and state.get('task'):
                self.fail_collection(job, state, code)
                return
            self.middle.cancel(state['middle_query_id'])
            self.stop_campaign(state)
            if job['status'] != 'cancelled':
                self.store.finish(job['id'], 'failed', state, code or 'search_deadline_exceeded')
            else:
                with self.store.base.connect() as db:
                    db.execute("UPDATE sf_jobs SET response=response||%s WHERE id=%s", (Jsonb(dict(stage='cancelled_synced')), job['id']))
            return
        if self.lease_capacity is None and not (prepare_only or owned_only):
            self.collector.heartbeat(1)
        # A validated create receipt supplies the task identity and deadline.
        # The task heartbeat remains authoritative for the right to collect.
        fast_path = (prepare_only or owned_only) and self.source == 'google_web'
        claim_waiting = state.get('middle_claim_waiting')
        if fast_path and claim_waiting and time.time() < state.get('middle_status_check_at', 0):
            return
        if (fast_path and state.get('platform_status') in ('pending', 'collecting')
                and not state.get('receipts') and not claim_waiting):
            status = state
        elif status is None:
            status = self.query_status(job, state)
            if status is None:
                return
            if fast_path:
                state.pop('middle_claim_waiting', None)
                state.pop('middle_status_check_at', None)
                state.update({k: status[k] for k in ('platform_status', 'deadline_at') if k in status})
        if status['platform_status'] in ('failed','canceled'):
            self.stop_campaign(state, 'failed' if status['platform_status']=='failed' else 'canceled')
            code = (state.get('collection_failure_code') or state.get('collection_retry_code')
                    if status['platform_status'] == 'failed' else None)
            self.store.finish(job['id'], 'failed' if status['platform_status']=='failed' else 'cancelled', state, code or 'middle_'+status['platform_status']); return
        if status['platform_status'] not in ('succeeded','partial'):
            if not state.get('task'):
                if owned_only:
                    return
                if not prepare_only and self.lease_capacity is None:
                    self.collector.register()
                if not self.claim_website_task(job, state, fast_path):
                    return
            try:
                delivery_deadline(state)
            except ProductError as exc:
                self.fail_collection(job, state, exc.code)
                return
            if prepare_only:
                return
            self.heartbeat(job, state)
            if live_retry_pending(state, now()):
                return
            if not state.get('messages'):
                if state.get('collection_retry_at', 0) > time.time():
                    return
                code = state.get('collection_failure_code')
                if not code:
                    try:
                        if state.get('realtime_prepared'):
                            self.stage_realtime_messages(job, state)
                        else:
                            self.collect(job,state)
                    except (ImageRateWait, WebRateWait) as exc:
                        state.update(stage='waiting_for_collection', collection_retry_code=exc.code,
                                     collection_retry_at=exc.retry_at)
                        if isinstance(exc, WebRateWait):
                            state['web_rate_waits'] = state.get('web_rate_waits', 0) + 1
                        self.save(job, state)
                        return
                    except ProductError as exc:
                        if exc.code not in (*COLLECTION_ERROR_CODES, *DEADLINE_ERRORS):
                            raise
                        if (exc.code in RETRYABLE_COLLECTION_CODES and self.source != 'google_images'
                                and not (self.source == 'google_web' and exc.code == 'upstream_rate_limited')):
                            delay = retry_interval(exc.code)
                            if exc.code == 'google_web_rate_wait' and job.get('queue_expires_at'):
                                delay = 3
                            now_ts = time.time()
                            limit = job['deadline_at'].timestamp()
                            if self.source == 'google_web':
                                limit -= (WEBSITE_WEB_DELIVERY_RESERVE_SECONDS if job.get('queue_expires_at')
                                          else WEB_DELIVERY_RESERVE_SECONDS)
                            # Never schedule a retry at (or past) the delivery
                            # deadline: that turns a transient wait into a silent
                            # multi-minute sleep and hides the real reason. If no
                            # useful time remains, fail now with the actual code.
                            if limit - now_ts <= 5:
                                code = exc.code
                                state.update(stage='collection_failure_pending',
                                             collection_failure_code=code)
                                self.save(job, state)
                            else:
                                state.update(stage='waiting_for_collection',
                                             collection_retry_code=exc.code,
                                             collection_retry_at=min(now_ts + delay, limit - 1))
                                self.save(job, state)
                                return
                        code = exc.code
                        state.update(stage='collection_failure_pending', collection_failure_code=code)
                        self.save(job, state)
                if code:
                    self.fail_collection(job, state, code)
                    return
                if fast_path:
                    # Persist the result before opening an ingest slot.
                    return
            self.heartbeat(job,state)
            try:
                if not self.deliver(job, state):
                    return
            except (RuntimeError, ProductError, requests.RequestException) as exc:
                if getattr(exc, 'whale_code', '') == 'task_lease_lost':
                    if state.get('task'):
                        self.release_claim(job, state)
                    return
                if not defer_live_retry(state, exc, now()):
                    raise
                self.save(job, state)
                return
            status = self.query_status(job, state, renew=False)
        if status['platform_status'] not in ('succeeded','partial'): return
        self.authorize_readback(job, state, defer_readback=defer_readback)

    def deliver(self, job, state):
        size = getattr(getattr(self, 'config', None), 'whale_ingest_batch_size', 50)
        entries = read_live_receipts(self.collector, state, size, lambda: self.save(job, state))
        if any(entry['status'] == 'failed' for entry in entries):
            raise ProductError('middle_persistence_failed', '中台持久化失败', 503)
        if any(entry['status'] == 'unknown' for entry in entries):
            if time.time() >= delivery_deadline(state):
                return False
            batch = live_upload_batch(state, entries)
            def before_submit():
                mark_live_submission(state)
                if self.save(job, state) is False:
                    raise ProductError('cancelled', '任务已结束，停止中台上传', 409)
            self.upload({**state, 'messages': batch}, before_submit=before_submit)
            return False
        if not all(map(confirmed_receipt, entries)):
            return False
        state['receipts'] = entries
        self.save(job, state)
        self.heartbeat(job, state)
        ids = list(dict.fromkeys(entry['document_id'] for entry in entries))
        result = collection_result(state, ids)
        try:
            self.collector.post('/v1/collection/tasks/' + state['platform_task_ids'][0] + '/complete',
                dict(agent_id=self.collector.agent_id, collected_count=len(entries),
                     ingested_count=sum(entry['status'] == 'accepted' for entry in entries),
                     duplicate_count=sum(entry['status'] == 'duplicate' for entry in entries),
                     cursor=state['local_campaign_id'], result=result))
        except RuntimeError as exc:
            if getattr(exc, 'status_code', None) == 400:
                raise ProductError('middle_completion_invalid', '中台完成校验失败，已停止重试', 503) from None
            raise
        return True

    def authorize_readback(self, job, state, *, defer_readback=False):
        try:
            verify_live_results(self.middle, state['middle_query_id'], state['receipts'])
        except (ValueError, KeyError, TypeError) as exc:
            if not self.reject_readback(job, state, exc):
                raise
            return
        if defer_readback:
            state['stage'] = 'readback_pending'
            self.save(job, state)
            return
        self.finish_readback(job, state)

    def reject_readback(self, job, state, error):
        denied = getattr(error, 'code', '') in ('not_authorized', 'middle_unauthorized', 'middle_entitlement_denied')
        if not denied and (not job.get('deadline_at') or job['deadline_at'] > now()):
            return False
        state.update(stage='readback_failed', download_ready=False, readback_verified=False)
        reason = 'middle_entitlement_denied' if denied else 'middle_readback_failed'
        if self.store.finish(job['id'], 'failed', state, reason):
            self.stop_campaign(state, 'failed')
        return True

    def finish_readback(self, job, state):
        if job.get('payload_deferred'):
            job = self.load_step_job(job)
            if job['status'] != 'running':
                return
            state = job['response']
        try:
            record = verified_record(self.reader, state, self.config.whale_dataset_id,
                                     self.config.whale_source_platform, batch=True)
        except (ValueError, KeyError, TypeError) as exc:
            if not self.reject_readback(job, state, exc):
                raise
            return
        response=dict(provider='middle',middle_query_id=state['middle_query_id'],
                      platform_task_ids=state['platform_task_ids'],readback_verified=True,
                      download_ready=True,stage='readback_verified',middle_record=record,
                      fetched_at=record['completed_at'], persistence_receipts=state['receipts'])
        if self.source == 'google_web':
            response['standard_body_readback_verified'] = False
        if self.store.finish(job['id'],'succeeded',response):
            self.stop_campaign(state, 'succeeded')

    def advance_owned(self, job):
        # Each worker owns its HTTP session, while Consumer requests retain
        # the existing platform pacing and the dispatcher alone claims tasks.
        if job.get('payload_deferred'):
            job = self.load_step_job(job)
            if job['status'] != 'running':
                return
        worker = copy.copy(self)
        worker.collector = copy.copy(self.collector)
        with requests.Session() as session:
            worker.collector.session = session
            worker.advance(job, defer_readback=True, owned_only=True)

    def load_step_job(self, job):
        with self.store.base.connect() as db:
            return db.execute('''SELECT j.*, EXISTS(SELECT 1 FROM sf_google_realtime_serp_runs r
                WHERE r.job_id=j.id AND r.account_id=j.account_id) AS serp_run
                FROM sf_jobs j WHERE j.id=%s''', (job['id'],)).fetchone()

    def handle_step_error(self, job, exc):
        if isinstance(exc, ProductError) and exc.code in (
                'middle_unauthorized','middle_entitlement_denied','middle_credit_required',
                'middle_persistence_failed','middle_empty_results','middle_completion_invalid','middle_ingest_rejected',
                'live_results_evidence_invalid',
                *DEADLINE_ERRORS):
            current = self.store.job(job['account_id'], str(job['id']))
            state = current['response'] or {}
            if state.get('middle_query_id'):
                try:
                    self.middle.cancel(state['middle_query_id'])
                except Exception:
                    return  # Preserve binding until cancellation is confirmed.
            self.stop_campaign(state, 'failed')
            self.store.finish(job['id'], 'failed', state, exc.code)
        LOG.warning('middle job %s: %s %s', job['id'], type(exc).__name__,
                    getattr(exc, 'code', getattr(exc, 'status_code', '')))

    def source_runners(self):
        from .middle_direct import DirectTasks

        direct_source = 'google_web' if SOURCE_PLATFORMS[self.source] == 'google_search' else self.source
        middle = getattr(self, 'middle', None)
        self.direct = DirectTasks(self.store.base, self.collector, source=direct_source,
                                  config=self.config, readback=getattr(self, 'reader', None))
        dispatch = {direct_source: self.direct}
        runners = {self.source: self}
        if direct_source == 'google_web' and getattr(self, 'live_enabled', True):
            sibling = 'google_images' if self.source == 'google_web' else 'google_web'
            runner = copy.copy(self)
            runner.source = sibling
            runner.middle = SearchMiddlePlatformClient(self.middle.base_url, self.middle._key,
                source=sibling, dataset_id=self.config.whale_dataset_id)
            runners[sibling] = runner
            runners = {source: runners[source] for source in ('google_web', 'google_images')}
        for source, (consumer_key, source_name) in getattr(self, 'additional_sources', {}).items():
            if source == 'google_maps':
                from .maps_provider import search
                from .middle_maps_collector import MapsCollector
                dataset = 'validation_raw' if self.config.whale_dataset_id == 'validation_raw' else 'google_maps_raw'
                maps_config = replace(self.config, whale_source_platform=source, whale_dataset_id=dataset,
                                      whale_source_name=source_name)
                transport = self.collector
                if self.live_enabled:
                    transport = MapsCollector(self.collector.base_url, self.config.whale_collector_api_key,
                                              agent_id=self.collector.agent_id, manage_agent=False,
                                              supported_task_types=self.config.whale_supported_task_types)
                dispatch[source] = DirectTasks(self.store.base, transport, source=source, config=maps_config, search=search)
                continue
            runner = copy.copy(self)
            runner.source = source
            runner.config = replace(self.config, whale_source_platform=SOURCE_PLATFORMS[source],
                                    whale_source_name=source_name)
            runner.middle = (SearchMiddlePlatformClient(self.collector.base_url, consumer_key,
                source=source, dataset_id=runner.config.whale_dataset_id) if self.live_enabled else None)
            runner.reader = (WhaleReadbackClient(self.collector.base_url, consumer_key, min_interval_seconds=2)
                             if self.live_enabled else None)
            runner.direct = DirectTasks(self.store.base, self.collector, source=source, config=runner.config)
            runners[source] = runner
            dispatch[source] = runner.direct
        serial_sources = {source: direct for source, direct in dispatch.items()
                          if source != 'google_maps' or not self.live_enabled}
        for source, direct in dispatch.items():
            direct.keyword_peers = (tuple(peer for peer in serial_sources.values() if peer is not direct)
                                    if source in serial_sources else ())
        return runners, dispatch

    def attach_maps(self, direct, resources):
        from .google_local_jobs import LocalJobStore, SCHEMA
        from .maps_worker import ParallelMapsRunner, config
        from .middle_maps_runtime import MapsPhases
        from .middle_platform_client import MapsMiddlePlatformClient

        lanes = config().get('execution_concurrency', 1)
        if type(lanes) is not int or not 1 <= lanes <= 100:
            raise ValueError('Maps execution_concurrency must be an integer from 1 to 100')
        consumer_key, _ = self.additional_sources['google_maps']
        middle = MapsMiddlePlatformClient(self.collector.base_url, consumer_key)
        phases = MapsPhases(middle=middle, collector=direct.collector,
                            save=LocalJobStore(self.store.base).save_middle_state,
                            search=direct.search, manage_agent=False)
        phases.direct = direct
        with self.store.base.connect() as db:
            db.execute(SCHEMA)
        executor = resources.enter_context(ThreadPoolExecutor(max_workers=lanes, thread_name_prefix='maps'))
        return ParallelMapsRunner(self.store.base, phases, direct, lanes, executor)

    def run(self):
        lanes = 1
        if SOURCE_PLATFORMS[self.source] == 'google_search':
            slots = os.getenv('SEARCHFLOW_WEB_COLLECTION_SLOTS')
            if slots is None:
                try:
                    slots = Path('/app/state/web-live-collection-slots').read_text().strip()
                except FileNotFoundError:
                    slots = '1'
            lanes = int(slots)
        if not 1 <= lanes <= 100:
            raise ValueError('Invalid live Web collection slot count')
        with (self.store.base.connect() as leader,
              ThreadPoolExecutor(max_workers=1, thread_name_prefix='live-readback') as pool,
              ThreadPoolExecutor(max_workers=lanes, thread_name_prefix='live-collect') as collection,
              web_queue_listener(leader, self.source == 'google_web'),
              ExitStack() as inventory_context):
            lock_ids = {'google_search': 11, 'google_news': 12, 'google_trends': 13, 'google_maps': 21}
            platforms = {SOURCE_PLATFORMS.get(source, source)
                         for source in (self.source, *getattr(self, 'additional_sources', {}))}
            for lock_id in sorted(lock_ids[platform] for platform in platforms):
                if not leader.execute('SELECT pg_try_advisory_lock(20261111,%s) acquired', (lock_id,)).fetchone()['acquired']:
                    raise RuntimeError('Middle runner is already running')
            leader.commit()
            if lanes > 1:
                self.collector.max_concurrency = lanes
            if self.source == 'google_web' and self.config.default_proxy_profile == 'private':
                from .google_serp_egress import exit_inventory
                inventory_context.enter_context(exit_inventory(self.proxy_pool, 'private'))
            runners, dispatch = self.source_runners()
            if self.source in ('google_news', 'google_trends'):
                slots = Path(f'/app/state/{self.source}-live-collection-slots')
                feed_lanes = int(slots.read_text().strip()) if slots.exists() else 1
                if not 1 <= feed_lanes <= 100:
                    raise ValueError('Invalid feed live collection slot count')
                if feed_lanes > 1:
                    if len(dispatch) != 1 or self.config.whale_supported_task_types != ('live_query',):
                        raise ValueError('Parallel feed collection requires a dedicated live runner')
                    from .feed_live_pool import FeedLivePool

                    FeedLivePool(self, self.direct, feed_lanes).run()
                    return
            maps = maps_scheduler = maps_tick = None
            if 'google_maps' in dispatch and getattr(self, 'live_enabled', True):
                maps = self.attach_maps(dispatch.pop('google_maps'), inventory_context)
                maps_scheduler = inventory_context.enter_context(ThreadPoolExecutor(max_workers=1, thread_name_prefix='maps-control'))
                self.collector.max_concurrency = lanes + maps.lanes
            if lanes > 1:
                from .middle_direct import CollectorLeaseCapacity

                capacity = CollectorLeaseCapacity(self.store.base, self.collector, lanes,
                                                  {queue.platform for queue in dispatch.values()})
                for runner in runners.values():
                    runner.lease_capacity = capacity
                for queue in dispatch.values():
                    queue.lease_capacity = capacity
            direct_sources = cycle(dispatch)
            if self.source == 'google_web' and getattr(self, 'live_enabled', True):
                inventory_context.enter_context(self.realtime_precollection())
            registered = False
            LOG.info('middle live source=%s collection_slots=%s', self.source, lanes)
            next_heartbeat = 0
            delivery = None
            retry_delivery_at = {}
            collecting = {}
            direct_dispatch = None
            retry_collection_at = {}
            while True:
                # Reap completed steps before reading their persisted states.
                # A worker completing during the query stays marked in flight
                # until the next poll, so a stale row cannot dispatch it twice.
                for job_id, (runner, job, future) in list(collecting.items()):
                    if not future.done():
                        continue
                    del collecting[job_id]
                    retry_collection_at[job_id] = time.monotonic() + 4
                    try:
                        future.result()
                    except Exception as exc:
                        runner.handle_step_error(job, exc)
                if direct_dispatch is not None and direct_dispatch.done():
                    try:
                        direct_dispatch.result()
                    except Exception as exc:
                        LOG.warning('direct dispatch: %s', type(exc).__name__)
                    direct_dispatch = None
                if delivery and delivery[1].done():
                    job_id, future = delivery
                    try:
                        future.result()
                    except Exception as exc:
                        retry_delivery_at[job_id] = time.monotonic() + 15
                        LOG.warning('middle readback %s: %s %s', job_id, type(exc).__name__, getattr(exc, 'code', ''))
                    delivery = None
                with self.store.base.connect() as db:
                    jobs=db.execute("""SELECT id,status,account_id,parameters,deadline_at,enqueued_at,
                        queue_expires_at,idempotency_key,
                        EXISTS(SELECT 1 FROM sf_google_realtime_serp_runs r WHERE r.job_id=sf_jobs.id
                            AND r.account_id=sf_jobs.account_id) AS serp_run,
                        response - 'messages' - 'receipts' - 'delivery_receipts' AS response,
                        (response ? 'messages' OR response ? 'receipts') AS payload_deferred
                        FROM sf_jobs WHERE parameters->>'provider'='middle'
                        AND coalesce(parameters->>'source','google_web')=ANY(%s)
                        AND (response ? 'middle_query_id' OR response ? 'realtime_prepared'
                             OR NOT EXISTS(SELECT 1 FROM sf_google_realtime_serp_runs r WHERE r.job_id=sf_jobs.id))
                        AND (status IN('queued','running') OR (status='cancelled' AND response IS NOT NULL
                             AND response ? 'middle_query_id'
                             AND response->>'stage' IS DISTINCT FROM 'cancelled_synced'))
                        ORDER BY (status='queued' AND enqueued_at IS NULL),created_at,id
                        LIMIT %s""", (list(runners), max(2 * lanes, 20))).fetchall() if getattr(self, 'live_enabled', True) else []
                active_ids = {job['id'] for job in jobs}
                retry_delivery_at = {key: value for key, value in retry_delivery_at.items()
                                     if key in active_ids and value > time.monotonic()}
                retry_collection_at = {key: value for key, value in retry_collection_at.items()
                                        if key in active_ids and value > time.monotonic()}
                website_platforms = {SOURCE_PLATFORMS[job['parameters'].get('source', 'google_web')]
                                     for job in jobs if job['status'] in ('queued', 'running')}
                if time.monotonic() >= next_heartbeat:
                    try:
                        if not registered:
                            self.collector.register()
                            registered = True
                        load = self.lease_capacity.load() if lanes > 1 else int(bool(website_platforms))
                        if maps is not None:
                            from .maps_worker import active_maps_load

                            load += active_maps_load(self.store.base, agent_id=self.collector.agent_id)
                        self.collector.heartbeat(load)
                        next_heartbeat = time.monotonic() + 15
                    except Exception as exc:
                        LOG.warning('middle collector heartbeat: %s', type(exc).__name__)
                        time.sleep(5)
                        continue
                if maps is not None and (maps_tick is None or maps_tick.done()):
                    if maps_tick is not None:
                        maps.check_step(maps_tick)
                    maps_tick = maps_scheduler.submit(maps.tick)
                try:
                    if lanes == 1:
                        source = next(direct_sources)
                        if dispatch[source].poll(allow_claim=SOURCE_PLATFORMS.get(source, source) not in website_platforms):
                            time.sleep(2)
                            continue
                    elif direct_dispatch is None and len(collecting) < lanes:
                        # Already-claimed external tasks must not wait for all
                        # website workers to become idle before processing.
                        source = next(direct_sources)
                        allow_claim = SOURCE_PLATFORMS.get(source, source) not in website_platforms
                        if allow_claim or dispatch[source].has_ready():
                            direct_dispatch = collection.submit(dispatch[source].poll, allow_claim=allow_claim,
                                                                report_load=False)
                except Exception as exc:
                    LOG.warning('direct dispatch: %s', type(exc).__name__)
                occupied = sum(job['status'] == 'running' and (job['response'] or {}).get('stage') != 'readback_pending'
                               or job['status'] == 'queued' and job.get('enqueued_at') is not None for job in jobs)
                admissions = 0
                running_ingest = sum(bool(job.get('payload_deferred')) for _, job, _ in collecting.values())
                for job in jobs:
                    runner = runners[job['parameters'].get('source', 'google_web')]
                    state = job['response'] or {}
                    if job['id'] in collecting or delivery and delivery[0] == job['id']:
                        continue
                    if job['status'] == 'running' and state.get('stage') == 'readback_pending':
                        if delivery is None and job['id'] not in retry_delivery_at:
                            delivery = (job['id'], pool.submit(runner.finish_readback, job, state))
                        continue
                    try:
                        queued = job['status'] == 'queued'
                        expiry = job.get('queue_expires_at') or job['deadline_at']
                        if queued and not job.get('enqueued_at') and expiry > now():
                            if occupied >= lanes:
                                continue
                            occupied += 1
                        if lanes > 1 and queued and expiry > now():
                            if admissions >= MAX_WEB_ADMISSIONS_PER_TICK:
                                continue
                            admissions += 1
                        if (lanes > 1 and job['status'] == 'running' and state.get('task')
                                and (job['deadline_at'] > now() or (state.get('persistence_deadline_at') or 0) > time.time())):
                            ingest = bool(job.get('payload_deferred'))
                            if (len(collecting) + int(direct_dispatch is not None) < lanes and job['id'] not in retry_collection_at
                                    and (not ingest or running_ingest < MAX_PARALLEL_INGEST_STEPS)):
                                collecting[job['id']] = (runner, job, collection.submit(runner.advance_owned, job))
                                running_ingest += ingest
                            continue
                        options = dict(admission_only=queued, defer_readback=True)
                        if lanes > 1:
                            options['prepare_only'] = True
                        runner.advance(runner.load_step_job(job) if job.get('payload_deferred') else job, **options)
                    except Exception as exc:
                        runner.handle_step_error(job, exc)
                delay = 1 if lanes > 1 and jobs else 5
                if self.source == 'google_web':
                    wait_for_web_queue(leader, delay)
                else:
                    time.sleep(delay)


if __name__ == '__main__':
    logging.basicConfig(level=logging.INFO)
    config = Config()
    live = 'live_query' in config.whale_supported_task_types
    from .middle_keyword_runtime import web_link_discovery_enabled
    readback_required = live or config.whale_source_platform == 'google_search' and web_link_discovery_enabled()
    key = Path(os.getenv('SEARCHFLOW_MIDDLE_CONSUMER_KEY_FILE','/app/state/private/middle-consumer-key')).read_text().strip() if readback_required else ''
    additional = {}
    if manifest := os.getenv('SEARCHFLOW_MIDDLE_ADDITIONAL_SOURCES_FILE'):
        for source, settings in json.loads(Path(manifest).read_text()).items():
            additional[source] = (Path(settings['consumer_key_file']).read_text().strip() if live else '', settings['source_name'])
    LiveRunner(config,key,source=os.getenv('SEARCHFLOW_MIDDLE_SOURCE') or None, additional_sources=additional).run()
