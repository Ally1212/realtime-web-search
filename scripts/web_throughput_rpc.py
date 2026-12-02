"""Worker-side control and read-only measurements for a Web-only run."""
import hashlib
import json
from pathlib import Path
import sys


def execute(payload):
    from psycopg.types.json import Jsonb
    from realtime.config import Config
    from realtime.serp_console import ConsoleStore
    from realtime import free_google

    config = Config()
    console = ConsoleStore(config.database_url)
    mode = payload['mode']
    with console.store.connect() as db:
        if mode in ('enable', 'disable'):
            row = db.execute('SELECT * FROM serp_collector_settings WHERE id=true FOR UPDATE').fetchone()
            if str(row['updated_at']) != payload['token']:
                return dict(changed=False, reason='operator_settings_changed')
            settings = dict(row['runtime_config'])
            if mode == 'enable':
                assert settings.get('continuous_enabled') is False and not row['content_fetch_enabled']
                assert config.google_web_max_pages == settings.get('web_max_pages') == 11
                assert settings.get('continuous_sources') == ['google_web']
                assert config.serp_run_id == payload['run_id']
                assert hashlib.sha256(Path(free_google.__file__).read_bytes()).hexdigest() == payload['parser_sha256']
            settings['continuous_enabled'] = mode == 'enable'
            changed = db.execute('''
                UPDATE serp_collector_settings SET runtime_config=%s, updated_at=clock_timestamp()
                WHERE id=true RETURNING updated_at
            ''', (Jsonb(settings),)).fetchone()['updated_at']
            return dict(changed=True, token=str(changed), at=changed.isoformat())

        db.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')
        db.execute("SET LOCAL statement_timeout='45s'")
        row = db.execute('SELECT * FROM serp_collector_settings WHERE id=true').fetchone()
        result = dict(at=db.execute('SELECT now() at').fetchone()['at'].isoformat(),
                      token=str(row['updated_at']), settings=dict(row['runtime_config']),
                      content_fetch_enabled=row['content_fetch_enabled'],
                      config={key: getattr(config, key) for key in (
                          'serp_run_id', 'google_web_max_pages', 'google_web_pages_per_batch',
                          'crawler_slots', 'google_web_proxy_min_interval_seconds',
                          'google_web_initial_rps', 'google_web_max_rps')},
                      parser_sha256=hashlib.sha256(Path(free_google.__file__).read_bytes()).hexdigest())
        result['body'] = db.execute('SELECT count(*) count,max(id) max_id FROM pages').fetchone()
        result['whale'] = db.execute('SELECT uploads_enabled,claims_enabled FROM whale_serp_settings WHERE id=true').fetchone()
        result['active_leases'] = db.execute("SELECT count(*) n FROM google_page_frontier WHERE state='running' AND lease_expires_at>now()").fetchone()['n']
        result['other_jobs'] = db.execute("SELECT count(*) n FROM sf_jobs WHERE status IN ('queued','running')").fetchone()['n']
        result['manual_active'] = db.execute('''
            SELECT count(*) n FROM campaigns c JOIN serp_task_options o ON o.campaign_id=c.id
            WHERE c.status='active' AND NOT EXISTS (SELECT 1 FROM serp_supply_campaigns s WHERE s.campaign_id=c.id)
        ''').fetchone()['n']
        result['pool'] = db.execute('SELECT version,cursor,exhausted FROM serp_web_keyword_pool_versions WHERE enabled').fetchone()
        result['frontiers'] = db.execute('''
            SELECT f.state,count(*) count FROM google_page_frontier f
            JOIN serp_supply_campaigns s USING(campaign_id) JOIN campaigns c ON c.id=s.campaign_id
            WHERE s.run_id=%s AND c.status='active' AND f.enabled GROUP BY f.state
        ''', (config.serp_run_id,)).fetchall()
        result['source_runtime'] = db.execute('''
            SELECT source,state,current_rps,circuit_until FROM discovery_source_runtime
            WHERE source IN ('google_web','google_openserp')
        ''').fetchall()
        from realtime.proxy_pool import ProxyCache
        synced, records = ProxyCache(config.proxy_cache_dir).load(config.default_proxy_profile)
        records = [record for record in records if record.fresh(120)]
        result['proxy_cache'] = dict(synced_at=str(synced), fresh_endpoints=len(records),
                                     fresh_hosts=len({record.host for record in records}))
        if mode == 'preflight':
            return result
        started = payload['started_at']
        run_id = payload['run_id']
        result['requests_by_hour'] = db.execute('''
            SELECT floor(extract(epoch FROM (r.completed_at-%s::timestamptz))/3600)::int bucket,
                   count(*) attempts,
                   count(*) FILTER (WHERE classification IN ('results','empty')) successful,
                   count(*) FILTER (WHERE classification='captcha') captcha,
                   count(*) FILTER (WHERE http_status=403) http_403,
                   count(*) FILTER (WHERE http_status=429) http_429,
                   coalesce(sum(CASE WHEN jsonb_typeof(response->'organic_results')='array'
                       THEN jsonb_array_length(response->'organic_results') ELSE 0 END),0) saved_occurrences,
                   coalesce(sum(CASE WHEN jsonb_typeof(response->'upstream_response'->'results')='array'
                       THEN jsonb_array_length(response->'upstream_response'->'results') ELSE 0 END),0) upstream_rows
            FROM serp_requests r JOIN serp_supply_campaigns s ON s.campaign_id=r.campaign_id
            WHERE r.completed_at>=%s AND r.completed_at<%s AND s.run_id=%s AND r.source='google_web'
            GROUP BY bucket ORDER BY bucket
        ''', (started, started, result['at'], run_id)).fetchall()
        result['links_by_hour'] = db.execute('''
            SELECT floor(extract(epoch FROM (u.first_seen-%s::timestamptz))/3600)::int bucket,count(*) new_links
            FROM serp_urls u JOIN serp_requests r ON r.request_id=u.first_request_id
            JOIN serp_supply_campaigns s ON s.campaign_id=r.campaign_id
            WHERE u.first_seen>=%s AND u.first_seen<%s AND NOT u.historical
              AND u.canonical_url_hash IS NULL AND s.run_id=%s AND r.source='google_web'
            GROUP BY bucket ORDER BY bucket
        ''', (started, started, result['at'], run_id)).fetchall()
        result['pages'] = db.execute('''
            SELECT page,count(*) attempts,count(*) FILTER (WHERE classification IN ('results','empty')) successful
            FROM serp_requests r JOIN serp_supply_campaigns s ON s.campaign_id=r.campaign_id
            WHERE r.completed_at>=%s AND r.completed_at<%s AND s.run_id=%s AND r.source='google_web'
            GROUP BY page ORDER BY page
        ''', (started, result['at'], run_id)).fetchall()
        result['errors'] = db.execute('''
            SELECT error_code,count(*) count FROM serp_requests r
            JOIN serp_supply_campaigns s ON s.campaign_id=r.campaign_id
            WHERE r.completed_at>=%s AND r.completed_at<%s AND s.run_id=%s AND r.source='google_web'
              AND classification NOT IN ('results','empty') GROUP BY error_code ORDER BY count(*) DESC
        ''', (started, result['at'], run_id)).fetchall()
        result['proxy_sessions'] = db.execute('''
            SELECT count(*) used_session_identities,
                   count(*) FILTER (WHERE cooldown_until>now()) cooling_session_identities
            FROM google_proxy_sessions WHERE last_used_at>=%s
        ''', (started,)).fetchone()
        return result


if __name__ == '__main__':
    print(json.dumps(execute(json.loads(sys.argv[1])), default=str, ensure_ascii=False))
