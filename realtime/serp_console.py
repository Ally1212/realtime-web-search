"""Website tasks, live settings and filtered structured data. No article migrations."""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
from uuid import UUID, uuid4

from psycopg.types.json import Jsonb
from .serp_store import SerpStore
from .serp_fields import GOOGLE_SOURCES

NEWS_LOCALES = ('US:en', 'GB:en', 'SG:en', 'SG:zh-Hans', 'HK:zh-Hant', 'TW:zh-Hant', 'CN:zh-Hans', 'JP:ja', 'DE:de', 'FR:fr', 'IN:en', 'AU:en', 'CA:en')
REGIONS = ('US', 'GB', 'SG', 'HK', 'TW', 'CN', 'JP', 'DE', 'FR', 'IN', 'AU', 'CA', 'BR', 'KR')
CONSOLE_SCHEMA = """
ALTER TABLE serp_collector_settings ADD COLUMN IF NOT EXISTS runtime_config jsonb NOT NULL DEFAULT '{}'::jsonb;
CREATE TABLE IF NOT EXISTS serp_task_options (
 campaign_id uuid PRIMARY KEY REFERENCES campaigns(id), options jsonb NOT NULL DEFAULT '{}'::jsonb,
 started boolean NOT NULL DEFAULT true,
 mode text NOT NULL DEFAULT 'scheduled' CHECK (mode IN ('once','scheduled')),
 max_successful_searches integer CHECK (max_successful_searches IS NULL OR max_successful_searches > 0),
 stop_reason text
);
ALTER TABLE serp_task_options ADD COLUMN IF NOT EXISTS mode text NOT NULL DEFAULT 'scheduled';
ALTER TABLE serp_task_options ADD COLUMN IF NOT EXISTS max_successful_searches integer CHECK (max_successful_searches IS NULL OR max_successful_searches > 0);
ALTER TABLE serp_task_options ADD COLUMN IF NOT EXISTS stop_reason text;
ALTER TABLE serp_task_options ADD COLUMN IF NOT EXISTS started boolean NOT NULL DEFAULT true;
"""


def sources(value):
    if not isinstance(value, list) or not value or any(s not in GOOGLE_SOURCES for s in value):
        raise ValueError('至少选择一个有效 Google 来源')
    if 'google_images' in value:
        raise ValueError('google_images_retired: Google 图片采集已退役；历史记录仍可读取和导出')
    return list(dict.fromkeys(value))


def options(value):
    if not isinstance(value, dict) or set(value) - {'web_region', 'web_language', 'news_locale', 'trends_geo', 'web_pages', 'retry_window_seconds', 'trends_mode', 'trends_time_range'}:
        raise ValueError('无效任务参数')
    out = dict(value)
    if out.get('trends_mode', 'regional_hotlist') not in ('keyword','regional_hotlist'):raise ValueError('无效趋势模式')
    if out.get('trends_time_range','today 3-m') not in ('now 7-d','today 1-m','today 3-m','today 12-m','today 5-y'):raise ValueError('无效趋势时间范围')
    for key in ('web_region', 'trends_geo'):
        if key in out and out[key] not in REGIONS:
            raise ValueError(key + ' 地区不支持')
    if 'web_language' in out and out['web_language'] not in ('auto', 'en', 'zh'):
        raise ValueError('Web 语言仅支持 auto/en/zh')
    if 'news_locale' in out and out['news_locale'] not in NEWS_LOCALES:
        raise ValueError('News edition 不支持')
    if 'web_pages' in out and (type(out['web_pages']) is not int or not 1 <= out['web_pages'] <= 11):
        raise ValueError('web_pages 必须为 1–11 的整数')
    if 'retry_window_seconds' in out and (type(out['retry_window_seconds']) is not int or not 60 <= out['retry_window_seconds'] <= 14400):
        raise ValueError('retry_window_seconds 必须为 60–14400 的整数')
    return out


class ConsoleStore(SerpStore):
    def initialize_console(self, config):
        with self.store.connect() as db:
            db.execute(CONSOLE_SCHEMA)
            # Only seed once from the worker's effective deployment configuration.
            db.execute("UPDATE serp_collector_settings SET runtime_config=%s WHERE id=true AND runtime_config='{}'::jsonb", (Jsonb(self.defaults(config)),))

    @staticmethod
    def defaults(c):
        return dict(continuous_enabled=c.serp_continuous_enabled,
                    continuous_sources=list(c.serp_continuous_sources), continuous_keywords=[],
                    web_region='US', web_language='auto', news_locales=list(c.google_news_locales or ('US:en', 'SG:zh-Hans')),
                    trends_geos=list(c.google_trends_geos), web_max_pages=c.google_web_max_pages,
                    news_interval_seconds=c.google_news_base_interval_seconds,
                    trends_interval_seconds=c.google_trends_interval_seconds)

    def settings(self, config):
        with self.store.connect() as db:
            row = db.execute('SELECT * FROM serp_collector_settings WHERE id=true').fetchone()
        return dict(self.defaults(config), **(row.get('runtime_config', {}) if row else {}),
                    content_fetch_enabled=bool(row['content_fetch_enabled']) if row else False,
                    updated_at=row['updated_at'] if row else None)

    def save_settings(self, payload, config):
        allowed = set(self.defaults(config)) | {'content_fetch_enabled'}
        if not isinstance(payload, dict) or not payload or set(payload) - allowed:
            raise ValueError('无效设置字段')
        for key in ('content_fetch_enabled', 'continuous_enabled'):
            if key in payload and type(payload[key]) is not bool:
                raise ValueError(key + ' 必须是布尔值')
        if 'continuous_sources' in payload:
            sources(payload['continuous_sources'])
            if 'google_images' in payload['continuous_sources']:
                raise ValueError('google_images_retired: 图片来源不能加入持续采集')
        for key, choices in (('news_locales', NEWS_LOCALES), ('trends_geos', REGIONS)):
            if key in payload and (not isinstance(payload[key], list) or not payload[key] or any(x not in choices for x in payload[key])):
                raise ValueError(key + ' 请选择有效地区')
        options({k: payload[k] for k in ('web_region', 'web_language') if k in payload})
        for key, low, high in (('web_max_pages', 1, 11), ('news_interval_seconds', 300, 86400), ('trends_interval_seconds', 60, 86400)):
            if key in payload and (type(payload[key]) is not int or not low <= payload[key] <= high):
                raise ValueError(f'{key} 必须为 {low}–{high} 的整数')
        if 'continuous_keywords' in payload:
            words = payload['continuous_keywords']
            if not isinstance(words, list) or len(words) > 1000 or any(not isinstance(x, str) or not x.strip() or len(x) > 300 for x in words):
                raise ValueError('持续关键词最多 1000 条，每条 1–300 字符')
        with self.store.connect() as db:
            row = db.execute('SELECT * FROM serp_collector_settings WHERE id=true FOR UPDATE').fetchone()
            cfg = dict(self.defaults(config), **row['runtime_config'])
            cfg.update({k: v for k, v in payload.items() if k != 'content_fetch_enabled'})
            db.execute('UPDATE serp_collector_settings SET runtime_config=%s,content_fetch_enabled=%s,updated_at=now() WHERE id=true',
                       (Jsonb(cfg), payload.get('content_fetch_enabled', row['content_fetch_enabled'])))
            # Existing automatic tasks follow the saved sources; manual choices stay task-specific.
            db.execute("UPDATE campaigns c SET sources=%s,updated_at=now() FROM serp_supply_campaigns s WHERE s.campaign_id=c.id AND s.run_id=%s AND c.status='active'", (Jsonb(cfg['continuous_sources']), config.serp_run_id))
        return self.settings(config)

    def effective_config(self, config):
        s = self.settings(config)
        return replace(config, serp_continuous_enabled=s['continuous_enabled'],
                       serp_continuous_sources=tuple(s['continuous_sources']),
                       google_news_locales=tuple(s['news_locales']), google_trends_geos=tuple(s['trends_geos']),
                       google_web_max_pages=s['web_max_pages'], google_news_base_interval_seconds=s['news_interval_seconds'],
                       google_trends_interval_seconds=s['trends_interval_seconds'])

    def task_options(self, cid):
        with self.store.connect() as db:
            row = db.execute('SELECT options,mode,max_successful_searches FROM serp_task_options WHERE campaign_id=%s', (str(UUID(cid)),)).fetchone()
        if not row:
            return {}
        return dict(row['options'], mode=row['mode'], max_successful_searches=row['max_successful_searches'])

    def task_usage(self, cid):
        with self.store.connect() as db:
            row = db.execute("SELECT count(*) requests,count(*) FILTER(WHERE s.classification IN ('results','empty')) successful,count(*) FILTER(WHERE cr.reused) cached FROM serp_campaign_requests cr JOIN serp_requests s USING(request_id) WHERE cr.campaign_id=%s", (str(UUID(cid)),)).fetchone()
        return dict(row)

    def collection_progress(self, cid, *, public_only=True):
        """Bounded metadata snapshot; no response decompression or collection."""
        from .collection_reliability import summarize
        with self.store.connect() as db:
            db.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')
            row = db.execute("SELECT c.id,c.query,c.aliases,c.sources,c.status,o.options,o.stop_reason FROM campaigns c JOIN serp_task_options o ON o.campaign_id=c.id WHERE c.id=%s" + (" AND coalesce(o.options->>'customer_private','false')<>'true'" if public_only else ''), (str(UUID(cid)),)).fetchone()
            if not row:
                return None
            requests = db.execute("SELECT r.request_id,r.source,r.query,r.page,r.classification,r.completed_at,cr.reused FROM serp_campaign_requests cr JOIN serp_requests r USING(request_id) WHERE cr.campaign_id=%s ORDER BY r.completed_at,r.request_id LIMIT 10001", (str(UUID(cid)),)).fetchall()
            frontier = db.execute("SELECT query,state,next_page,max_page,next_run_at,lease_expires_at,last_error FROM google_page_frontier WHERE campaign_id=%s AND enabled", (str(UUID(cid)),)).fetchall()
        return summarize(row, requests[:10000], frontier, truncated=len(requests)>10000)

    def once_retry_expired(self, cid):
        """Start a finite window on first execution, never on draft creation."""
        with self.store.connect() as db:
            row = db.execute("SELECT o.options,o.mode,c.status FROM serp_task_options o JOIN campaigns c ON c.id=o.campaign_id WHERE campaign_id=%s FOR UPDATE OF o,c", (str(UUID(cid)),)).fetchone()
            if not row or row['mode'] != 'once' or row['status'] != 'active':
                return False
            window = row['options'].get('retry_window_seconds')
            if not window:
                return False  # Existing API jobs keep their own deadline policy.
            opts = row['options']
            if not opts.get('_retry_started_at'):
                opts['_retry_started_at'] = datetime.now(timezone.utc).isoformat()
                db.execute('UPDATE serp_task_options SET options=%s WHERE campaign_id=%s', (Jsonb(opts),cid))
                return False
            if (datetime.now(timezone.utc)-datetime.fromisoformat(opts['_retry_started_at'])).total_seconds() < window:
                return False
            db.execute("UPDATE campaigns SET status='failed',last_error='retry_window_exhausted',updated_at=now() WHERE id=%s AND status='active'", (cid,))
            db.execute("UPDATE serp_task_options SET stop_reason='retry_window_exhausted' WHERE campaign_id=%s", (cid,))
            return True

    def runnable(self, cid):
        with self.store.connect() as db:
            row = db.execute("SELECT c.status,EXISTS(SELECT 1 FROM serp_supply_campaigns s WHERE s.campaign_id=c.id) automatic, (SELECT runtime_config FROM serp_collector_settings WHERE id=true) cfg FROM campaigns c WHERE c.id=%s", (str(UUID(cid)),)).fetchone()
        return bool(row and row['status'] == 'active' and (not row['automatic'] or row['cfg'].get('continuous_enabled', True)))

    def create_task(self, payload, config, *, idempotency_key=None):
        if not isinstance(payload, dict) or set(payload) - {'query', 'keywords', 'sources', 'options', 'start', 'upload_to_whale', 'mode', 'max_successful_searches'}:
            raise ValueError('无效任务字段')
        upload = payload.get('upload_to_whale',False)
        if type(upload) is not bool: raise ValueError('upload_to_whale 必须为布尔值')
        if upload: raise ValueError('旧上传队列已退役，请使用中台实时查询')
        selected = sources(payload.get('sources', ['google_web']))
        if 'google_images' in selected:
            raise ValueError('google_images_retired: Google 图片采集已退役；历史记录仍可读取和导出')
        words = payload.get('keywords', [payload.get('query', '')])
        if not isinstance(words, list) or len(words) > 50 or any(not isinstance(x, str) or len(x) > 300 for x in words):
            raise ValueError('每个任务最多 50 个关键词，每条最多 300 字符')
        words = list(dict.fromkeys(x.strip() for x in words if x.strip()))
        if not words:
            if selected != ['google_trends']:
                raise ValueError('Web 和 News 需要关键词')
            words = ['当前热门趋势']
        start = payload.get('start', True)
        if type(start) is not bool:
            raise ValueError('start 必须是布尔值')
        mode = payload.get('mode', 'once')
        if mode not in ('once', 'scheduled'):
            raise ValueError('任务模式仅支持 once/scheduled')
        budget = payload.get('max_successful_searches')
        if budget is not None and (type(budget) is not int or budget < 1):
            raise ValueError('最大成功搜索次数必须是正整数')
        opts = options(payload.get('options', {}))
        if mode == 'once' and 'google_web' in selected and 'web_pages' not in opts:
            opts['web_pages'] = config.google_web_max_pages
        if mode == 'once':
            opts.setdefault('retry_window_seconds', 3600)
        creation_key = payload_hash = None
        if idempotency_key is not None:
            import hashlib, json, re
            if not isinstance(idempotency_key,str) or not re.fullmatch(r'[A-Za-z0-9_.:-]{1,128}',idempotency_key):
                raise ValueError('无效 Idempotency-Key')
            creation_key = hashlib.sha256(idempotency_key.encode()).hexdigest()
            payload_hash = hashlib.sha256(json.dumps(payload,ensure_ascii=False,sort_keys=True,separators=(',',':')).encode()).hexdigest()
            opts.update(_creation_key=creation_key,_creation_payload_hash=payload_hash)
        cid = str(uuid4())
        with self.store.connect() as db:
            if creation_key:
                db.execute('SELECT pg_advisory_xact_lock(%s)', (int.from_bytes(bytes.fromhex(creation_key[:16]),'big',signed=True),))
                previous = db.execute("SELECT c.id,c.status,c.sources,o.options,o.mode,o.max_successful_searches FROM campaigns c JOIN serp_task_options o ON o.campaign_id=c.id WHERE o.options->>'_creation_key'=%s AND coalesce(o.options->>'customer_private','false')<>'true'", (creation_key,)).fetchone()
                if previous:
                    if previous['options'].get('_creation_payload_hash') != payload_hash:
                        raise ValueError('Idempotency-Key 已用于不同任务参数')
                    replay = dict(campaign_id=str(previous['id']),status=previous['status'],sources=previous['sources'],options={k:v for k,v in previous['options'].items() if not k.startswith('_')},mode=previous['mode'],max_successful_searches=previous['max_successful_searches'],idempotent_replay=True)
                    if previous['status'] == 'active' and previous['sources'] == ['google_web']:
                        replay['_enqueue'] = self._active_web_dispatch(db, previous['id'])
                    return replay
            db.execute('INSERT INTO campaigns(id,query,aliases,daily_target,proxy_profile,sources,status) VALUES(%s,%s,%s,1000000,%s,%s,%s)',
                       (cid, words[0], Jsonb(words[1:]), config.default_proxy_profile, Jsonb(selected), 'active' if start else 'paused'))
            db.execute('INSERT INTO serp_task_options(campaign_id,options,started,mode,max_successful_searches) VALUES(%s,%s,%s,%s,%s)', (cid, Jsonb(opts), start, mode, budget))
        return dict(campaign_id=cid, status='active' if start else 'paused', sources=selected, options={k:v for k,v in opts.items() if not k.startswith('_')}, mode=mode, max_successful_searches=budget)

    def tasks(self, *, kind='manual', status=None, q='', limit=20, offset=0):
        if kind not in ('manual', 'automatic', 'all') or (status and status not in ('active', 'paused', 'stopped', 'failed', 'completed')):
            raise ValueError('无效任务筛选')
        limit, offset = min(max(int(limit), 1), 100), max(int(offset), 0)
        clauses = ["NOT EXISTS(SELECT 1 FROM whale_task_runs w WHERE w.campaign_id=c.id)",
                   "NOT (c.sources ? 'rss')",
                   "(EXISTS(SELECT 1 FROM serp_task_options o WHERE o.campaign_id=c.id) OR EXISTS(SELECT 1 FROM serp_supply_campaigns s WHERE s.campaign_id=c.id) OR EXISTS(SELECT 1 FROM serp_campaign_requests cr WHERE cr.campaign_id=c.id))"]
        clauses.append("NOT EXISTS(SELECT 1 FROM serp_task_options private WHERE private.campaign_id=c.id AND private.options->>'customer_private'='true')")
        params = []
        if kind != 'all':
            clauses.append(('NOT ' if kind == 'manual' else '') + 'EXISTS(SELECT 1 FROM serp_supply_campaigns s WHERE s.campaign_id=c.id)')
        if status:
            clauses.append('c.status=%s'); params.append(status)
        if q:
            clauses.append('c.query ILIKE %s'); params.append('%'+q+'%')
        where = ' AND '.join(clauses)
        with self.store.connect() as db:
            db.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')
            total = db.execute('SELECT count(*) n FROM campaigns c WHERE '+where, params).fetchone()['n']
            rows = db.execute("SELECT c.id,c.query,c.aliases,c.sources,c.status,c.last_error,c.created_at,c.updated_at,coalesce(o.options,'{}'::jsonb) options,coalesce(o.started,true) started,coalesce(o.mode,'scheduled') mode,o.max_successful_searches,o.stop_reason,EXISTS(SELECT 1 FROM serp_supply_campaigns s WHERE s.campaign_id=c.id) automatic FROM campaigns c LEFT JOIN serp_task_options o ON o.campaign_id=c.id WHERE "+where+' ORDER BY c.created_at DESC,c.id DESC LIMIT %s OFFSET %s', (*params, limit, offset)).fetchall()
            for r in rows:
                counts = db.execute("SELECT count(*) requests,count(*) FILTER(WHERE s.classification IN ('results','empty')) successful,count(*) FILTER(WHERE cr.reused) cached,coalesce(sum(CASE WHEN NOT cr.reused THEN (s.response->>'new_unique_links')::int ELSE 0 END),0) new_links,max(s.completed_at) last_request_at FROM serp_campaign_requests cr JOIN serp_requests s USING(request_id) WHERE cr.campaign_id=%s", (r['id'],)).fetchone()
                r.update(counts)
        return dict(tasks=rows, total=total, limit=limit, offset=offset)

    @staticmethod
    def _active_web_dispatch(db, cid):
        leased = db.execute(
            "SELECT 1 FROM google_page_frontier WHERE campaign_id=%s AND enabled "
            "AND state='running' AND lease_expires_at>now() LIMIT 1", (cid,),
        ).fetchone()
        return 'none' if leased else 'recover'

    def action(self, cid, operation, *, retry_active_web=False):
        cid = str(UUID(cid))
        if operation not in ('start', 'pause', 'resume', 'stop'):
            raise ValueError('无效任务操作')
        with self.store.connect() as db:
            row = db.execute("SELECT status,sources FROM campaigns c WHERE id=%s AND NOT EXISTS(SELECT 1 FROM serp_task_options private WHERE private.campaign_id=c.id AND private.options->>'customer_private'='true') AND NOT EXISTS(SELECT 1 FROM whale_task_runs w WHERE w.campaign_id=c.id) AND NOT (c.sources ? 'rss') AND (EXISTS(SELECT 1 FROM serp_task_options o WHERE o.campaign_id=c.id) OR EXISTS(SELECT 1 FROM serp_supply_campaigns s WHERE s.campaign_id=c.id) OR EXISTS(SELECT 1 FROM serp_campaign_requests cr WHERE cr.campaign_id=c.id)) FOR UPDATE", (cid,)).fetchone()
            if not row:
                return None
            state = row['status']
            if operation in ('start', 'resume') and 'google_images' in row['sources']:
                raise ValueError('google_images_retired: Google 图片采集已退役；历史记录仍可读取和导出')
            if retry_active_web and state == 'active' and row['sources'] == ['google_web'] and operation in ('start', 'resume'):
                return dict(campaign_id=cid, status=state, _enqueue=self._active_web_dispatch(db, cid))
            valid = {'start': ('paused', 'stopped', 'failed'), 'resume': ('paused',), 'pause': ('active',), 'stop': ('active', 'paused', 'failed', 'completed')}
            if state not in valid[operation]:
                raise ValueError('当前状态不能执行此操作')
            status = {'start': 'active', 'resume': 'active', 'pause': 'paused', 'stop': 'stopped'}[operation]
            db.execute('UPDATE campaigns SET status=%s,last_error=NULL,updated_at=now() WHERE id=%s', (status, cid))
            if status == 'active':
                db.execute('UPDATE serp_task_options SET started=true WHERE campaign_id=%s', (cid,))
                if operation == 'start':
                    db.execute("UPDATE serp_task_options SET options=options-'_retry_started_at',stop_reason=NULL WHERE campaign_id=%s", (cid,))
        return dict(campaign_id=cid, status=status)

    @staticmethod
    def filters(f):
        clauses, params = [], []
        clauses.append("NOT EXISTS(SELECT 1 FROM serp_task_options private WHERE private.campaign_id=r.campaign_id AND private.options->>'customer_private'='true')")
        if f.get('source'):
            if f['source'] not in GOOGLE_SOURCES:
                raise ValueError('无效来源')
            clauses.append('r.source=%s'); params.append(f['source'])
        if f.get('campaign_id'):
            clauses.append('EXISTS(SELECT 1 FROM serp_campaign_requests c WHERE c.request_id=r.request_id AND c.campaign_id=%s)'); params.append(str(UUID(f['campaign_id'])))
        if f.get('status'):
            if f['status'] not in ('success', 'error'):
                raise ValueError('无效请求状态')
            clauses.append("r.classification " + ('IN' if f['status'] == 'success' else 'NOT IN') + " ('results','empty')")
        for key, operator in (('since', '>='), ('until', '<')):
            if f.get(key):
                d = datetime.fromisoformat(f[key].replace('Z', '+00:00'))
                if d.tzinfo is None:
                    d = d.replace(tzinfo=timezone.utc)
                clauses.append('r.completed_at'+operator+'%s'); params.append(d)
        return clauses, params

    def browse_query(self, f, mode):
        clauses, params = self.filters(f)
        if mode == 'requests':
            if f.get('q'):
                clauses.append('r.query ILIKE %s'); params.append('%'+f['q']+'%')
            if f.get('new_only') == 'true':
                clauses.append("(r.response->>'new_unique_links')::int>0")
            projection = "r.request_id id,r.query,r.source,r.classification status,r.completed_at,r.http_status,r.error_code,r.response"
            tail = ' FROM serp_requests r'
        else:
            # Trends are topics, including topics without any article link.
            tail = " FROM serp_requests r CROSS JOIN LATERAL jsonb_array_elements(CASE r.source WHEN 'google_news' THEN coalesce(r.response->'news_results','[]'::jsonb) WHEN 'google_trends' THEN coalesce(r.response->'trending_searches','[]'::jsonb) WHEN 'google_images' THEN coalesce(r.response->'image_results','[]'::jsonb) ELSE coalesce(r.response->'organic_results','[]'::jsonb) END) WITH ORDINALITY AS x(item,ordinal)"
            projection = "r.request_id id,r.query,r.source,r.completed_at,x.item data,x.ordinal,r.response->'search_parameters' search_parameters"
            if f.get('q'):
                clauses.append("(r.query ILIKE %s OR x.item->>'title' ILIKE %s OR x.item->>'keyword' ILIKE %s OR x.item->>'snippet' ILIKE %s OR x.item->>'link' ILIKE %s)")
                params.extend(['%'+f['q']+'%']*5)
            if f.get('new_only') == 'true':
                clauses.append("(x.item->>'is_new_url'='true' OR EXISTS(SELECT 1 FROM jsonb_array_elements(coalesce(x.item->'articles','[]'::jsonb)) a WHERE a->>'is_new_url'='true'))")
        where = ' WHERE '+' AND '.join(clauses) if clauses else ''
        order = ' ORDER BY r.completed_at DESC,r.request_id DESC' + (',x.ordinal' if mode == 'results' else '')
        return 'SELECT '+projection+tail+where, params, order, tail+where

    def browse(self, f, mode='results'):
        limit, offset = min(max(int(f.get('limit', 25)), 1), 100), max(int(f.get('offset', 0)), 0)
        count_total = f.get('count_total', 'true') != 'false'
        query, params, order, tail = self.browse_query(f, mode)
        with self.store.connect() as db:
            db.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')
            total = db.execute('SELECT count(*) n'+tail, params).fetchone()['n'] if count_total else None
            if mode == 'results' and not count_total and not f.get('q') and f.get('new_only') != 'true':
                # Read only the latest requests needed for this page. Expanding and
                # counting every saved JSON response made a small page take seconds.
                clauses, request_params = self.filters(f)
                where = ' WHERE '+' AND '.join(clauses) if clauses else ''
                rows, seen = [], 0
                with db.cursor(name='serp_latest_results') as cursor:
                    cursor.execute('SELECT r.request_id id,r.query,r.source,r.completed_at,r.response FROM serp_requests r'+where+' ORDER BY r.completed_at DESC,r.request_id DESC', request_params)
                    while requests := cursor.fetchmany(8):
                        for request in requests:
                            key = {'google_news': 'news_results', 'google_trends': 'trending_searches', 'google_images':'image_results'}.get(request['source'], 'organic_results')
                            for ordinal, item in enumerate(request['response'].get(key) or [], 1):
                                if seen >= offset:
                                    rows.append(dict(id=request['id'], query=request['query'], source=request['source'], completed_at=request['completed_at'], data=item, ordinal=ordinal, search_parameters=request['response'].get('search_parameters') or {}))
                                seen += 1
                                if len(rows) > limit:
                                    break
                            if len(rows) > limit:
                                break
                        if len(rows) > limit:
                            break
            else:
                rows = db.execute(query+order+' LIMIT %s OFFSET %s', (*params, limit+1, offset)).fetchall()
        return dict(rows=rows[:limit], total=total, limit=limit, offset=offset, has_more=len(rows)>limit)

    def export(self, f, mode='results'):
        query, params, order, _ = self.browse_query(f, mode)
        with self.store.connect() as db:
            db.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')
            with db.cursor(name='serp_export') as cursor:
                cursor.execute(query+order, params)
                while rows := cursor.fetchmany(200):
                    yield from rows

    def overview(self):
        stats = self.stats()
        for counts in [stats['requests'], *stats['sources'].values()]:
            counts['failed'] = counts['attempts'] - counts['successful']
            counts['success_rate'] = counts['successful'] / counts['attempts'] if counts['attempts'] else None
        with self.store.connect() as db:
            stats['errors'] = db.execute("SELECT source,classification,error_code,count(*) count FROM serp_requests r WHERE NOT EXISTS(SELECT 1 FROM serp_task_options o WHERE o.campaign_id=r.campaign_id AND o.options->>'customer_private'='true') AND completed_at>=now()-interval '24 hours' AND classification NOT IN ('results','empty') GROUP BY source,classification,error_code ORDER BY count(*) DESC").fetchall()
            stats['recent_errors'] = db.execute("SELECT request_id id,source,query,classification,error_code,http_status,completed_at FROM serp_requests r WHERE NOT EXISTS(SELECT 1 FROM serp_task_options o WHERE o.campaign_id=r.campaign_id AND o.options->>'customer_private'='true') AND classification NOT IN ('results','empty') ORDER BY completed_at DESC LIMIT 15").fetchall()
            stats['task_statuses'] = db.execute('SELECT status,count(*) count FROM campaigns GROUP BY status').fetchall()
        return stats
