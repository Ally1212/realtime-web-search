"""Tenant-owned SERP results, independent of asynchronous Middle readback."""
from __future__ import annotations

import copy
import hashlib
import json
import re
import time
from uuid import uuid4

from psycopg.types.json import Jsonb

from .product import ProductError, identifier, parameters
from .serp_fields import public_fields

SYNC_WAIT_SECONDS = 7.5
SCHEMA = """
CREATE TABLE IF NOT EXISTS sf_google_realtime_serp_runs (
 job_id uuid PRIMARY KEY REFERENCES sf_jobs(id),
 account_id uuid NOT NULL REFERENCES sf_accounts(id),
 result jsonb, collected_at timestamptz,
 CHECK ((result IS NULL) = (collected_at IS NULL))
);
CREATE INDEX IF NOT EXISTS sf_google_realtime_serp_runs_owner ON sf_google_realtime_serp_runs(account_id,job_id);
ALTER TABLE sf_google_realtime_serp_runs ADD COLUMN IF NOT EXISTS autocomplete jsonb
 NOT NULL DEFAULT '{"status":"not_collected"}'::jsonb;
CREATE TABLE IF NOT EXISTS sf_google_realtime_serp_batches (
 id uuid PRIMARY KEY, account_id uuid NOT NULL REFERENCES sf_accounts(id),
 idempotency_key text NOT NULL, fingerprint char(64) NOT NULL,
 job_ids jsonb NOT NULL, created_at timestamptz NOT NULL DEFAULT now(),
 UNIQUE(account_id,idempotency_key)
);
"""


def search_parameters(payload):
    if not isinstance(payload, dict) or set(payload) - {'query', 'region', 'language', 'max_items'}:
        raise ProductError('invalid_parameter', 'SERP 查询仅支持 query、region、language、max_items')
    count = payload.get('max_items', 20)
    if type(count) is not int or not 1 <= count <= 20:
        raise ProductError('invalid_parameter', '实时 SERP 每词支持 1–20 条结果')
    result = parameters(dict(payload, source='google_web', max_items=count))
    return {key: result[key] for key in ('query', 'region', 'language', 'max_items')}


def idempotency_key(value):
    if not isinstance(value, str) or not 1 <= len(value) <= 120 or re.search(r'[\x00-\x1f]', value):
        raise ProductError('idempotency_required', '请提供 1–120 字符的 Idempotency-Key')
    return value


class SerpQueries:
    def __init__(self, store):
        self.store = store

    def submit(self, account, payload, key, config, *, db=None):
        if db is None:
            with self.store.base.connect() as connection:
                return self.submit(account, payload, key, config, db=connection)
        payload = search_parameters(payload)
        key = 'serp:' + hashlib.sha256(idempotency_key(key).encode()).hexdigest()
        job_id, reused = self.store.submit(account, dict(payload, source='google_web'), key,
                                          config, _db=db, site_queue=True)
        db.execute('INSERT INTO sf_google_realtime_serp_runs(job_id,account_id,autocomplete) '
                   'VALUES(%s,%s,\'{"status":"pending"}\'::jsonb) ON CONFLICT DO NOTHING',
                   (job_id, account['id']))
        return job_id, reused

    def batch(self, account, payload, key, config):
        if not isinstance(payload, dict) or set(payload) != {'searches'}:
            raise ProductError('invalid_parameter', '批量请求仅支持 searches 数组')
        searches = payload['searches']
        if not isinstance(searches, list) or not 1 <= len(searches) <= 100:
            raise ProductError('invalid_parameter', '每批必须为 1–100 个搜索词')
        searches = [search_parameters(search) for search in searches]
        key = idempotency_key(key)
        fingerprint = hashlib.sha256(json.dumps(searches, sort_keys=True).encode()).hexdigest()
        with self.store.base.connect() as db:
            db.execute('SELECT id FROM sf_accounts WHERE id=%s FOR UPDATE', (account['id'],))
            previous = db.execute('SELECT * FROM sf_google_realtime_serp_batches WHERE account_id=%s AND idempotency_key=%s',
                                  (account['id'], key)).fetchone()
            if previous:
                if previous['fingerprint'] != fingerprint:
                    raise ProductError('idempotency_conflict', '此批次幂等键已用于另一组查询', 409)
                return dict(batch_id=str(previous['id']), run_ids=previous['job_ids'], reused=True)
            batch_id = str(uuid4())
            prefix = 'serp-batch:' + batch_id + ':'
            jobs = [self.submit(account, search, prefix + str(index), config, db=db)[0]
                    for index, search in enumerate(searches)]
            db.execute('INSERT INTO sf_google_realtime_serp_batches(id,account_id,idempotency_key,fingerprint,job_ids) '
                       'VALUES(%s,%s,%s,%s,%s)', (batch_id, account['id'], key, fingerprint, Jsonb(jobs)))
        return dict(batch_id=batch_id, run_ids=jobs, reused=False)

    def batch_status(self, account_id, batch_id):
        with self.store.base.connect() as db:
            batch = db.execute('SELECT job_ids FROM sf_google_realtime_serp_batches WHERE id=%s AND account_id=%s',
                               (identifier(batch_id), account_id)).fetchone()
        if not batch:
            raise ProductError('not_found', '批次不存在', 404)
        return dict(batch_id=batch_id, runs=[self.status(account_id, run_id)[0] for run_id in batch['job_ids']])

    def autocomplete_status(self, account_id, run_id):
        result, status = self.status(account_id, run_id)
        if not result['result_ready']:
            return result, status
        with self.store.base.connect() as db:
            row = db.execute('SELECT autocomplete FROM sf_google_realtime_serp_runs WHERE job_id=%s AND account_id=%s',
                             (identifier(run_id), account_id)).fetchone()
        state = row['autocomplete']
        if state['status'] == 'pending' and result['persistence_status'] == 'failed':
            state = dict(status='not_collected')
        result.pop('result', None)
        result['serp_status'] = result['status']
        result['autocomplete_status'] = state['status']
        result['status'] = 'pending' if state['status'] in ('pending', 'running') else state['status']
        result['result_ready'] = state['status'] == 'succeeded'
        result['billing_scope'] = 'parent_serp_query_no_additional_debit'
        result['feature'] = dict(kind='autocomplete', availability='unknown', observations=[],
                                 source='saved_google_autocomplete_observations', generated_suggestions=False)
        if state['status'] == 'succeeded':
            observed = copy.deepcopy(state['observation'])
            result['feature'].update(availability=observed['availability'], observations=[observed])
        elif state['status'] == 'failed':
            result['feature']['error_code'] = state['error_code']
        return result, 202 if state['status'] in ('pending', 'running') else 200

    def status(self, account_id, run_id):
        with self.store.base.connect() as db:
            row = db.execute('''SELECT j.status,j.error_code,j.charged,j.response->>'readback_verified' AS verified,
                j.response->>'credit_reservation' AS credit_reservation,r.result,r.collected_at
                FROM sf_google_realtime_serp_runs r JOIN sf_jobs j ON j.id=r.job_id
                WHERE r.job_id=%s AND r.account_id=%s AND j.account_id=r.account_id''',
                             (identifier(run_id), account_id)).fetchone()
        if not row:
            raise ProductError('not_found', '实时查询不存在', 404)
        state = row['status']
        response = dict(run_id=run_id, status='pending', result_ready=False,
                        persistence_status='pending', readback_verified=row['verified'] == 'true',
                        usage_units_charged=row['charged'], credits_charged=None,
                        poll_url='/v1/google/serp/' + run_id)
        if state == 'cancelled' or (state == 'failed' and row['result'] is None):
            response.update(status=state, persistence_status=state, error_code=row['error_code'])
            if row['credit_reservation'] == 'not_requested':
                response['credits_charged'] = 0
            return response, 200
        if row['result'] is not None:
            record = public_fields(copy.deepcopy(row['result']))
            if record.get('source') == 'google_web':
                from .google_serp_domains import organic_items
                record['organic_items'] = organic_items(record)
            response.update(result=record, status='succeeded',
                            result_ready=True, collected_at=row['collected_at'].isoformat(),
                            persistence_status='failed' if state == 'failed' else
                            'verified' if response['readback_verified'] else 'pending')
            if state == 'failed':
                response['persistence_error_code'] = row['error_code']
            return response, 200
        return response, 202

    def wait(self, account_id, run_id, *, deadline, clock=time.monotonic, sleep=time.sleep):
        while True:
            result, status = self.status(account_id, run_id)
            if status != 202 or clock() >= deadline:
                return result, status
            sleep(min(0.1, max(0, deadline - clock())))


def publish_collected_result(base, job_id, record, *, db=None):
    if db is None:
        with base.connect() as connection:
            return publish_collected_result(base, job_id, record, db=connection)
    db.execute('''UPDATE sf_google_realtime_serp_runs r SET result=%s,collected_at=clock_timestamp()
        FROM sf_jobs j WHERE r.job_id=%s AND r.result IS NULL AND j.id=r.job_id
        AND j.account_id=r.account_id AND j.status IN('queued','running')''',
               (Jsonb(public_fields(record)), job_id))


def realtime_page_budget(base, job_id):
    with base.connect() as db:
        if not db.execute("SELECT to_regclass('sf_google_realtime_serp_runs') AS name").fetchone()['name']:
            return None
        row = db.execute('SELECT j.parameters FROM sf_google_realtime_serp_runs r JOIN sf_jobs j ON j.id=r.job_id '
                         'WHERE r.job_id=%s AND j.account_id=r.account_id', (job_id,)).fetchone()
    if row:
        return max(1, (row['parameters'].get('max_items', 20) + 9) // 10)
    return None
