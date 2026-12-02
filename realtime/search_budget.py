"""Global UTC search spend guard; upper bounds are not provider bills.

Only trusted operator code configures policy and complete-invocation ceilings.
Missing, expired or revoked quotes deny source entry. Unknown outcomes retain
their full liability across UTC days until an explicit billing reconciliation.
"""
from contextlib import contextmanager, nullcontext
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import re
from uuid import UUID, uuid4

import psycopg

SCHEMA = """
CREATE TABLE IF NOT EXISTS sf_search_budget_policy (
 id integer PRIMARY KEY CHECK(id=1),
 daily_limit numeric NOT NULL CHECK(daily_limit>=0 AND daily_limit<=50),
 daily_fixed_cost numeric NOT NULL CHECK(daily_fixed_cost>=0 AND daily_fixed_cost<=daily_limit),
 approval_ref text NOT NULL, enabled boolean NOT NULL,
 updated_at timestamptz NOT NULL
);
CREATE TABLE IF NOT EXISTS sf_search_budget_quotes (
 channel text NOT NULL, provider text NOT NULL,
 maximum_cost numeric NOT NULL CHECK(maximum_cost>=0 AND maximum_cost<=50),
 approval_ref text NOT NULL, expires_at timestamptz NOT NULL,
 PRIMARY KEY(channel,provider)
);
CREATE TABLE IF NOT EXISTS sf_search_budget_days (
 utc_day date PRIMARY KEY, fixed_cost numeric NOT NULL CHECK(fixed_cost>=0)
);
CREATE TABLE IF NOT EXISTS sf_search_budget_calls (
 id uuid PRIMARY KEY, channel text NOT NULL, provider text NOT NULL,
 owner_ref text NOT NULL, maximum_cost numeric NOT NULL CHECK(maximum_cost>=0),
 quote_ref text NOT NULL, policy_ref text NOT NULL,
 admitted_at timestamptz NOT NULL, finished_at timestamptz,
 state text NOT NULL CHECK(state IN('entered','returned','unknown','reconciled')),
 actual_cost numeric CHECK(actual_cost>=0), billing_ref text,
 CHECK((actual_cost IS NULL)=(billing_ref IS NULL))
);
CREATE INDEX IF NOT EXISTS sf_search_budget_calls_time ON sf_search_budget_calls(admitted_at);
CREATE INDEX IF NOT EXISTS sf_search_budget_calls_finished ON sf_search_budget_calls(finished_at);
CREATE INDEX IF NOT EXISTS sf_search_budget_calls_unresolved ON sf_search_budget_calls(state)
 WHERE state IN('entered','unknown');
"""
CHANNELS = frozenset({'google_web', 'google_images', 'google_news', 'google_news_resolve', 'google_trends',
                      'google_autocomplete', 'google_aio', 'google_ai_mode',
                      'google_keyword_volume', 'chatgpt_search', 'perplexity'})
CAPABILITY_CHANNELS = {'trends_history': 'google_trends', 'keyword_volume': 'google_keyword_volume',
                       'aio_answer': 'google_aio', 'ai_mode_answer': 'google_ai_mode'}
ERROR_CODES = frozenset({'search_budget_not_configured', 'search_budget_disabled',
                         'search_cost_unverified', 'search_daily_budget_exceeded', 'search_budget_unavailable',
                         'search_currency_unverified', 'search_budget_legacy_unreconciled'})


def reject(code, message, status=409):
    from .product import ProductError
    raise ProductError(code, message, status) from None


def money(value):
    try:
        if isinstance(value, bool) or not isinstance(value, (str, int, Decimal)):
            raise ValueError()
        if isinstance(value, str) and len(value) > 100:
            raise ValueError()
        result = Decimal(value)
        if not result.is_finite() or not 0 <= result <= Decimal('1000000000000') or result.as_tuple().exponent < -9:
            raise ValueError()
        return result
    except (InvalidOperation, ValueError):
        reject('invalid_search_budget', '费用必须为有限非负十进制数，最多9位小数')


def reference(value):
    if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9_.:/-]{1,200}', value) or '://' in value:
        reject('invalid_search_budget', '需要不含凭据或网址的审批/账单引用')
    return value


class SearchBudget:
    def __init__(self, base, *, clock=None):
        self.base, self.clock = base, clock

    @contextmanager
    def connect(self, *, connection=None):
        try:
            with (self.base.connect() if connection is None else nullcontext(connection)) as db:
                db.execute("SET LOCAL lock_timeout='500ms'")
                db.execute("SET LOCAL statement_timeout='2s'")
                yield db
        except psycopg.Error:
            reject('search_budget_unavailable', '共享搜索账本暂不可用，禁止新增调用，在途费用继续保留', 503)

    def initialize(self):
        with self.connect() as db:
            db.execute('SELECT pg_advisory_xact_lock(20261128,50)')
            db.execute(SCHEMA)

    def now(self, db):
        stamp = self.clock() if self.clock else db.execute('SELECT clock_timestamp() AS stamp').fetchone()['stamp']
        if not isinstance(stamp, datetime) or stamp.tzinfo is None:
            raise ValueError('aware budget clock required')
        return stamp.astimezone(timezone.utc)

    def policy(self, db):
        if not db.execute("SELECT to_regclass('sf_search_budget_policy') AS name").fetchone()['name']:
            reject('search_budget_not_configured', '全搜索共享预算尚未初始化', 503)
        row = db.execute('SELECT * FROM sf_search_budget_policy WHERE id=1 FOR UPDATE').fetchone()
        if row is None:
            reject('search_budget_not_configured', '全搜索共享预算尚未配置', 503)
        return row

    def fixed_cost(self, db, stamp, policy):
        row = db.execute('SELECT fixed_cost FROM sf_search_budget_days WHERE utc_day=%s', (stamp.date(),)).fetchone()
        return max(row['fixed_cost'] if row else Decimal(0), policy['daily_fixed_cost'])

    def usage(self, db, stamp):
        day = stamp.replace(hour=0, minute=0, second=0, microsecond=0)
        next_day = day + timedelta(days=1)
        return db.execute("""SELECT COALESCE(sum(COALESCE(actual_cost,maximum_cost)),0) AS total
            FROM sf_search_budget_calls WHERE state IN('entered','unknown')
            OR (admitted_at>=%s AND admitted_at<%s) OR (finished_at>=%s AND finished_at<%s)""",
                          (day, next_day, day, next_day)).fetchone()['total']

    def configure(self, *, daily_limit, daily_fixed_cost, approval_ref, enabled=True):
        limit, fixed = money(daily_limit), money(daily_fixed_cost)
        if limit > 50 or fixed > limit or type(enabled) is not bool:
            reject('invalid_search_budget', '共享日上限不得超过50美元，固定成本不得超过日上限')
        approval_ref = reference(approval_ref)
        with self.connect() as db:
            db.execute('SELECT pg_advisory_xact_lock(20261128,50)')
            previous = db.execute('SELECT * FROM sf_search_budget_policy WHERE id=1 FOR UPDATE').fetchone()
            stamp = self.now(db)
            day = db.execute('SELECT fixed_cost FROM sf_search_budget_days WHERE utc_day=%s', (stamp.date(),)).fetchone()
            committed_fixed = max(day['fixed_cost'] if day else Decimal(0), fixed)
            if previous and enabled and self.usage(db, stamp) + committed_fixed > limit:
                reject('search_daily_budget_exceeded', '已有调用负债超过新上限，不得重置预算', 429)
            db.execute('''INSERT INTO sf_search_budget_policy VALUES(1,%s,%s,%s,%s,%s)
                ON CONFLICT(id) DO UPDATE SET daily_limit=EXCLUDED.daily_limit,
                daily_fixed_cost=EXCLUDED.daily_fixed_cost,approval_ref=EXCLUDED.approval_ref,
                enabled=EXCLUDED.enabled,updated_at=EXCLUDED.updated_at''',
                       (limit, fixed, approval_ref, enabled, stamp))
            db.execute('''INSERT INTO sf_search_budget_days VALUES(%s,%s) ON CONFLICT(utc_day)
                DO UPDATE SET fixed_cost=GREATEST(sf_search_budget_days.fixed_cost,EXCLUDED.fixed_cost)''',
                       (stamp.date(), fixed))

    def quote(self, channel, provider, *, maximum_cost, approval_ref, expires_at):
        if channel not in CHANNELS or money(maximum_cost) > 50:
            reject('invalid_search_budget', '需要受支持的搜索通道和不超过50美元的调用上界')
        provider, approval_ref = reference(provider), reference(approval_ref)
        if not isinstance(expires_at, datetime) or expires_at.tzinfo is None:
            reject('invalid_search_budget', '来源报价必须有带时区的截止时间')
        with self.connect() as db:
            self.policy(db)
            if expires_at <= self.now(db):
                reject('invalid_search_budget', '来源报价已经到期')
            db.execute('''INSERT INTO sf_search_budget_quotes VALUES(%s,%s,%s,%s,%s)
                ON CONFLICT(channel,provider) DO UPDATE SET maximum_cost=EXCLUDED.maximum_cost,
                approval_ref=EXCLUDED.approval_ref,expires_at=EXCLUDED.expires_at''',
                       (channel, provider, money(maximum_cost), approval_ref, expires_at))

    def enter(self, channel, provider, owner_ref, *, operation_id=None, maximum_cost=None, connection=None):
        if channel not in CHANNELS:
            reject('search_cost_unverified', '搜索通道没有费用上界', 503)
        provider, owner_ref = reference(provider), reference(owner_ref)
        operation_id = str(UUID(str(operation_id))) if operation_id is not None else str(uuid4())
        ceiling = money(maximum_cost) if maximum_cost is not None else None
        with self.connect(connection=connection) as db:
            policy = self.policy(db)
            stamp = self.now(db)
            if not policy['enabled']:
                reject('search_budget_disabled', '全搜索共享预算已熔断', 503)
            if db.execute('SELECT 1 FROM sf_search_budget_calls WHERE id=%s', (operation_id,)).fetchone():
                reject('search_call_already_entered', '同一来源调用不得重放', 409)
            quote = db.execute('SELECT * FROM sf_search_budget_quotes WHERE channel=%s AND provider=%s',
                               (channel, provider)).fetchone()
            if quote is None or quote['expires_at'] <= stamp:
                reject('search_cost_unverified', '搜索来源没有有效的完整调用费用上界', 503)
            if ceiling is not None and ceiling > quote['maximum_cost']:
                reject('search_cost_unverified', '本次收费调用上界超过获准报价', 503)
            ceiling = quote['maximum_cost'] if ceiling is None else ceiling
            fixed = self.fixed_cost(db, stamp, policy)
            if self.usage(db, stamp) + fixed + ceiling > policy['daily_limit']:
                reject('search_daily_budget_exceeded', '全搜索共享UTC日预算不足', 429)
            db.execute('INSERT INTO sf_search_budget_days VALUES(%s,%s) ON CONFLICT(utc_day) DO NOTHING',
                       (stamp.date(), fixed))
            db.execute("""INSERT INTO sf_search_budget_calls(id,channel,provider,owner_ref,maximum_cost,
                quote_ref,policy_ref,admitted_at,state) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,'entered')""",
                       (operation_id, channel, provider, owner_ref, ceiling,
                        quote['approval_ref'], policy['approval_ref'], stamp))
        return operation_id

    def finish(self, operation_id, *, returned):
        if type(returned) is not bool:
            raise ValueError('explicit source return state required')
        with self.connect() as db:
            self.policy(db)
            db.execute("UPDATE sf_search_budget_calls SET state=%s,finished_at=%s WHERE id=%s AND state='entered'",
                       ('returned' if returned else 'unknown', self.now(db), operation_id))

    @contextmanager
    def call(self, channel, provider, owner_ref):
        operation_id = self.enter(channel, provider, owner_ref)
        try:
            yield operation_id
        except BaseException:
            self.finish(operation_id, returned=False)
            raise
        else:
            self.finish(operation_id, returned=True)

    def reconcile(self, operation_id, *, actual_cost, billing_ref, owner_ref=None):
        actual, bill = money(actual_cost), reference(billing_ref)
        overrun = False
        with self.connect() as db:
            self.policy(db)
            row = db.execute('SELECT * FROM sf_search_budget_calls WHERE id=%s FOR UPDATE', (operation_id,)).fetchone()
            if row is None:
                reject('not_found', '搜索调用不存在', 404)
            if owner_ref is not None and row['owner_ref'] != reference(owner_ref):
                reject('search_billing_conflict', '搜索账单不属于本次任务', 409)
            if row['actual_cost'] is not None:
                if row['actual_cost'] != actual or row['billing_ref'] != bill:
                    reject('search_billing_conflict', '同一调用的已确认账单不可覆盖', 409)
                return
            stamp = self.now(db)
            db.execute("UPDATE sf_search_budget_calls SET actual_cost=%s,billing_ref=%s,state='reconciled',finished_at=%s WHERE id=%s",
                       (actual, bill, stamp, operation_id))
            if actual > row['maximum_cost']:
                overrun = True
                db.execute('UPDATE sf_search_budget_policy SET enabled=false,updated_at=%s WHERE id=1', (stamp,))
        if overrun:
            reject('search_cost_ceiling_breached', '真实账单超过获准上界，已保留账单并熔断全部搜索', 503)

    def snapshot(self):
        with self.connect() as db:
            policy = self.policy(db)
            stamp = self.now(db)
            usage = self.usage(db, stamp)
            fixed = self.fixed_cost(db, stamp, policy)
            return dict(utc_day=stamp.date().isoformat(), currency='USD', daily_limit=str(policy['daily_limit']),
                        daily_fixed_cost=str(fixed), call_liability=str(usage),
                        remaining=str(max(Decimal(0), policy['daily_limit'] - fixed - usage)),
                        enabled=policy['enabled'], includes_unresolved_previous_days=True,
                        accounting='approved_upper_bounds_or_confirmed_bills_not_customer_credits')
