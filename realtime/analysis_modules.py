"""Read-only inputs for the SearchFlow analysis modules."""
from datetime import datetime, timedelta, timezone
from threading import BoundedSemaphore
from urllib.parse import parse_qs, urlsplit

from psycopg import OperationalError
from psycopg.errors import QueryCanceled

from .customer_data import PUBLIC
from .google_legacy import _item

SLOTS = BoundedSemaphore(2)
HISTORY_LIMIT = 40
GAP_LIMIT = 100

PROJECTED_SCOPE = """
    r.source=%s AND r.page=1 AND r.completed_at>=%s AND {privacy}
    AND (%s='' OR lower(r.region)=%s)
    AND (%s='' OR lower(r.language)=%s)
""".format(privacy=PUBLIC)


def _scope(source, since, country, language):
    return [source, since, country, country, language, language]


def _items(db, requests):
    if not requests:
        return requests
    ids = [row['request_id'] for row in requests]
    rows = db.execute("""
        SELECT request_id,ordinal,title,snippet,url,host,rank,publisher,published_at
        FROM sf_analytics_items WHERE request_id=ANY(%s) AND child_ordinal=0
        ORDER BY request_id,ordinal
    """, (ids,)).fetchall()
    grouped = {rid: [] for rid in ids}
    for row in rows:
        grouped[row.pop('request_id')].append(row)
    return [{**row, 'items': grouped[row['request_id']]} for row in requests]


def _web(db, since, country, language, query):
    rows = db.execute("""
        SELECT * FROM (
            SELECT DISTINCT ON (r.query) r.request_id,r.query,r.completed_at,r.region,r.language,r.device,r.provider
            FROM sf_analytics_requests r WHERE """ + PROJECTED_SCOPE + """
            AND strpos(lower(r.query),lower(%s))>0 AND r.classification='results'
            ORDER BY r.query,r.completed_at DESC,r.request_id DESC
        ) latest ORDER BY completed_at DESC,request_id DESC LIMIT %s
    """, (*_scope('google_web', since, country, language), query, HISTORY_LIMIT + 1)).fetchall()
    return dict(rows=_items(db, rows[:HISTORY_LIMIT]), truncated=len(rows)>HISTORY_LIMIT)


def _news(db, since, country, language, query):
    rows = db.execute("""
        SELECT r.request_id,r.query,r.completed_at,r.region,r.language,r.device,r.provider
        FROM sf_analytics_requests r WHERE """ + PROJECTED_SCOPE + """
        AND lower(r.query)=lower(%s) AND r.classification='results'
        ORDER BY r.completed_at DESC,r.request_id DESC LIMIT 21
    """, (*_scope('google_news', since, country, language), query)).fetchall()
    return dict(rows=_items(db, rows[:20]), truncated=len(rows)>20)


def _coverage(db, since, country, language, query):
    rows = db.execute("""
        WITH scopes AS (
            SELECT r.request_id,r.query,r.completed_at,r.region,r.language,r.device,r.provider,
                   r.classification,r.error_code,
                   row_number() OVER(part ORDER BY r.completed_at DESC,r.request_id DESC) AS number,
                   count(*) FILTER(WHERE r.classification='results') OVER(part) AS previous_hits,
                   first_value(r.request_id) OVER(success) AS last_hit_id,
                   first_value(r.completed_at) OVER(success) AS last_hit_at
            FROM sf_analytics_requests r WHERE """ + PROJECTED_SCOPE + """
            AND strpos(lower(r.query),lower(%s))>0
            WINDOW part AS (PARTITION BY r.query,r.region,r.language,r.device,r.provider),
            success AS (part ORDER BY (r.classification='results') DESC,r.completed_at DESC,r.request_id DESC)
        ), latest AS (SELECT * FROM scopes WHERE number=1)
        SELECT
          (SELECT count(*) FROM latest) AS requests,
          (SELECT count(*) FROM latest WHERE classification<>'results') AS gaps,
          coalesce((SELECT jsonb_agg(to_jsonb(s) ORDER BY (previous_hits>0) DESC,completed_at DESC,request_id DESC)
              FROM (SELECT * FROM latest WHERE classification<>'results'
                ORDER BY (previous_hits>0) DESC,completed_at DESC,request_id DESC LIMIT %s) s),'[]') AS rows
    """, (*_scope('google_web', since, country, language), query, GAP_LIMIT)).fetchone()
    for row in rows['rows']:
        if row['previous_hits']:
            row['lastHit'] = dict(requestId=row['last_hit_id'], completedAt=row['last_hit_at'])
    return dict(rows)


def _images(db, since, country, language, query):
    rows = db.execute("""
        SELECT r.request_id,r.query,r.completed_at,r.response->'image_results' AS items
        FROM serp_requests r WHERE """ + PUBLIC + """
        AND r.source='google_images' AND r.page=1 AND r.completed_at>=%s
        AND r.classification='results' AND strpos(lower(r.query),lower(%s))>0
        AND (%s='' OR lower(r.response#>>'{search_parameters,gl}')=%s)
        AND (%s='' OR lower(r.response#>>'{search_parameters,hl}')=%s)
        ORDER BY r.completed_at DESC,r.request_id DESC LIMIT 11
    """, (since, query, country, country, language, language)).fetchall()
    result = []
    for row in rows[:10]:
        items = []
        raw_items = row['items'] if isinstance(row['items'], list) else []
        for raw in raw_items[:100]:
            item = _item(raw, 'google_images')
            if item:
                items.append(dict(title=item['title'], sourceUrl=item['source_page_url'],
                    imageUrl=item['url'], width=item['width'], height=item['height']))
        result.append(dict(requestId=row['request_id'], query=row['query'], completedAt=row['completed_at'], items=items))
    return dict(rows=result, truncated=len(rows)>10)


READERS = {'web': _web, 'news': _news, 'coverage': _coverage, 'images': _images}


def parameters(path):
    values = parse_qs(urlsplit(path).query, keep_blank_values=True, max_num_fields=5)
    if set(values) - {'kind', 'q', 'days', 'country', 'language'} or any(len(v) != 1 for v in values.values()):
        raise ValueError('不支持所选参数。')
    kind = values.get('kind', [''])[0]
    query = values.get('q', [''])[0].strip()
    days = values.get('days', ['90'])[0]
    country = values.get('country', [''])[0].lower()
    language = values.get('language', [''])[0].lower()
    if kind not in READERS or not 2 <= len(query) <= 300 or days not in {'7', '30', '90'}:
        raise ValueError('请选择分析模块、时间，并输入 2–300 字的关键词。')
    if any(value and (not value.isascii() or not value.isalpha() or len(value) != 2)
           for value in (country, language)):
        raise ValueError('请使用两位地区或语言代码。')
    return kind, query, int(days), country, language


def handle(handler, store):
    try:
        kind, query, days, country, language = parameters(handler.path)
    except ValueError as exc:
        handler.send_json({'error': str(exc)}, 400)
        return
    if not SLOTS.acquire(blocking=False):
        handler.send_json({'error': '分析读取繁忙，请稍后重试。'}, 503)
        return
    try:
        now = datetime.now(timezone.utc)
        since = now - timedelta(days=days)
        with store.base.connect() as db:
            db.execute('SET TRANSACTION READ ONLY')
            db.execute("SET LOCAL statement_timeout='8s'")
            payload = READERS[kind](db, since, country, language, query)
        handler.send_json({'data': dict(**payload, since=since.isoformat(), read_at=now.isoformat(),
                                       country=country, language=language)}, 200)
    except (OperationalError, QueryCanceled):
        handler.send_json({'error': '历史数据暂时无法读取，请稍后重试。'}, 503)
    finally:
        SLOTS.release()
