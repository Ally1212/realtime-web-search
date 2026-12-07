import time


MAX_EXIT_ATTEMPTS = 3
MIN_RETRY_SECONDS = 5


def retry_allowed(discovery, provider, error, attempt):
    deadline = getattr(discovery, 'live_collection_stop_at', None)
    if (not getattr(discovery, 'live_web_failover', False) or provider != 'openserp'
            or discovery.proxy_profile == 'direct' or discovery.proxy_pool is None
            or deadline is None or time.time() + MIN_RETRY_SECONDS >= deadline
            or attempt >= MAX_EXIT_ATTEMPTS):
        return False
    if error.retry_after is not None and error.retry_after > time.time():
        return False
    return error.reason in {
        'google_captcha', 'google_http_403', 'google_http_429', 'google_timeout',
        'google_transport_error', 'openserp_proxy_connect', 'openserp_proxy_auth',
        'openserp_proxy_timeout', 'openserp_proxy_unavailable',
    }


def prefer_recent_successes(discovery, store):
    pool = discovery.proxy_pool
    candidates = pool.google_retry_candidates(discovery.proxy_profile)
    if not candidates:
        return
    by_hash = {discovery._proxy_hash('openserp', key): key for key in candidates}
    with store.connect() as connection:
        rows = connection.execute("""SELECT proxy_key_hash,
            extract(epoch FROM last_success_at+interval '1 hour'-now()) AS valid_for
            FROM google_proxy_sessions
            WHERE proxy_key_hash=ANY(%s) AND last_success_at > now()-interval '1 hour'
            AND consecutive_failures=0 AND (cooldown_until IS NULL OR cooldown_until<=now())""",
            (list(by_hash),)).fetchall()
    for row in rows:
        pool.mark_success(by_hash[row['proxy_key_hash']], 'www.google.com', valid_for=float(row['valid_for']))
