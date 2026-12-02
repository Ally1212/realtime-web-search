"""Bounded Google suggestion observations, never inferred from related searches."""
from datetime import datetime, timezone
from contextlib import nullcontext
import hashlib
import json
import time
from urllib.parse import parse_qs, urlsplit

import requests
from urllib3.util import Timeout

from .product import ProductError, parameters
from psycopg.types.json import Jsonb

VERSION = 'searchflow-google-autocomplete-1'
ENDPOINT = 'https://suggestqueries.google.com/complete/search'
MAX_BYTES = 262144


def observation(payload, *, query, region, language, observed_at, source_url, exit_evidence):
    try:
        if (not isinstance(payload, list) or not 2 <= len(payload) <= 8 or payload[0] != query
                or not isinstance(payload[1], list) or len(payload[1]) > 100):
            raise ValueError()
        suggestions = payload[1]
        if any(not isinstance(value, str) or not value.strip() or len(value) > 1000
               or any(ord(char) < 32 for char in value) for value in suggestions):
            raise ValueError()
        parsed = urlsplit(source_url)
        values = parse_qs(parsed.query, keep_blank_values=True)
        if (parsed.scheme != 'https' or parsed.hostname != 'suggestqueries.google.com'
                or parsed.port not in (None, 443) or parsed.path != '/complete/search'
                or parsed.username or parsed.password or parsed.fragment
                or values.get('q') != [query] or values.get('gl') != [region.lower()]
                or values.get('hl') != [language] or values.get('client') != ['firefox']
                or exit_evidence['exit_country'] != region
                or exit_evidence['verification_method'] != 'provider_exit_probe'):
            raise ValueError()
        verified_at = datetime.fromisoformat(exit_evidence['exit_verified_at'].replace('Z', '+00:00'))
        stamp = datetime.fromisoformat(observed_at.replace('Z', '+00:00'))
        if (stamp.tzinfo is None or verified_at.tzinfo is None
                or not 0 <= (stamp - verified_at).total_seconds() <= 3600):
            raise ValueError()
        reference = exit_evidence['egress_ref']
        if not isinstance(reference, str) or len(reference) != 64 or any(char not in '0123456789abcdef' for char in reference):
            raise ValueError()
    except (ValueError, KeyError, TypeError, AttributeError):
        raise ProductError('autocomplete_invalid_response', '联想词响应或来源范围不匹配', 503) from None
    encoded = json.dumps(payload, ensure_ascii=False, separators=(',', ':'), allow_nan=False).encode()
    return dict(schema_version=VERSION, source='google_autocomplete_firefox', query=query,
                region=region, language=language, observed_at=stamp.isoformat(), source_url=source_url,
                locale_evidence={key: exit_evidence[key] for key in
                    ('exit_country', 'exit_verified_at', 'verification_method', 'egress_ref')},
                availability='available' if suggestions else 'true_zero',
                items=[dict(suggestion=value, observed_order=index) for index, value in enumerate(suggestions, 1)],
                source_response_hash=hashlib.sha256(encoded).hexdigest(),
                source_fields=payload, measurement='observed_suggestion_order_not_search_volume')


def collect(session, *, query, region='US', language='en', proxy_url=None, timeout=5, verify=None,
            budget=None, owner_ref='operator-diagnostic'):
    normalized = parameters(dict(query=query, region=region, language=language, max_items=10))
    query = normalized['query']
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not 0 < timeout <= 8:
        raise ValueError('bounded autocomplete timeout required')
    with (budget.call('google_autocomplete', 'google_firefox', owner_ref) if budget is not None else nullcontext()):
        return _collect(session, query=query, region=region, language=language, proxy_url=proxy_url,
                        timeout=timeout, verify=verify)


def _collect(session, *, query, region, language, proxy_url, timeout, verify):
    if verify is None:
        from .google_serp_egress import verify_exit
        verify = verify_exit
    from .discovery import GoogleBlocked
    deadline = time.monotonic() + timeout
    try:
        evidence = verify(proxy_url, region)
        if evidence.get('exit_country') != region:
            raise ProductError('google_region_mismatch', '联想词出口地区不匹配', 503)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise requests.Timeout()
        session.trust_env = False
        with session.get(ENDPOINT, params=dict(client='firefox', q=query, gl=region.lower(), hl=language),
                         proxies={'http': proxy_url, 'https': proxy_url} if proxy_url else {},
                         timeout=Timeout(total=remaining, connect=min(2, remaining)), allow_redirects=False, stream=True) as response:
            if response.status_code != 200:
                code = 'autocomplete_rate_limited' if response.status_code == 429 else 'autocomplete_source_error'
                raise ProductError(code, 'Google 联想词来源未成功返回', 503)
            content = bytearray()
            for chunk in response.iter_content(8192):
                if time.monotonic() > deadline:
                    raise requests.Timeout()
                content.extend(chunk)
                if len(content) > MAX_BYTES:
                    raise ProductError('autocomplete_response_too_large', '联想词响应超过大小上限', 503)
            payload = json.loads(content)
            return observation(payload, query=query, region=region, language=language,
                source_url=response.url, observed_at=datetime.now(timezone.utc).isoformat(), exit_evidence=evidence)
    except GoogleBlocked as error:
        raise ProductError(error.reason, '联想词出口地区未通过核验', 503) from None
    except requests.RequestException:
        raise ProductError('autocomplete_transport_unknown', '联想词来源连接未确认', 503) from None
    except ProductError:
        raise
    except (ValueError, TypeError):
        raise ProductError('autocomplete_invalid_response', '联想词来源未返回有效 JSON', 503) from None


def collect_for_run(base, job_id, config, pool=None):
    with base.connect() as db:
        run = db.execute('''UPDATE sf_google_realtime_serp_runs r SET
            autocomplete=jsonb_build_object('status','running','started_at',clock_timestamp())
            FROM sf_jobs j WHERE r.job_id=%s AND j.id=r.job_id AND j.account_id=r.account_id
            AND j.status IN('queued','running') AND r.result IS NOT NULL
            AND r.autocomplete->>'status'='pending' RETURNING j.parameters''', (job_id,)).fetchone()
    if run is None:
        return
    try:
        request = run['parameters']
        proxy = None
        if config.default_proxy_profile != 'direct':
            from .google_serp_egress import verified_proxy_keys
            eligible = verified_proxy_keys(pool, config.default_proxy_profile, request['region']) if pool else set()
            chosen = pool.choose(config.default_proxy_profile, 'suggestqueries.google.com', eligible_keys=eligible) if eligible else None
            proxy = pool.openserp_proxy_url(config.default_proxy_profile, chosen[1]) if chosen else None
            if proxy is None:
                raise ProductError('serp_locale_unverified', '没有已核验的目标地区出口', 503)
        with requests.Session() as session:
            from .search_budget import SearchBudget
            result = collect(session, query=request['query'], region=request['region'],
                             language=request['language'], proxy_url=proxy, budget=SearchBudget(base), owner_ref=str(job_id))
        state = dict(status='succeeded', observation=result)
    except ProductError as error:
        state = dict(status='failed', error_code=error.code)
    except Exception:
        state = dict(status='failed', error_code='autocomplete_transport_unknown')
    with base.connect() as db:
        db.execute("UPDATE sf_google_realtime_serp_runs SET autocomplete=%s WHERE job_id=%s AND autocomplete->>'status'='running'",
                   (Jsonb(state), job_id))


def recover_interrupted(base):
    with base.connect() as db:
        db.execute("""UPDATE sf_google_realtime_serp_runs SET
            autocomplete='{"status":"failed","error_code":"autocomplete_transport_unknown"}'::jsonb
            WHERE autocomplete->>'status'='running'""")
