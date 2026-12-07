"""Bounded self-hosted Maps search with fast and browser provider modes."""
from __future__ import annotations
import hashlib
import json
import math
import os
import re
from pathlib import Path
import signal
import subprocess
import tempfile
from datetime import datetime, timezone
from urllib.parse import parse_qs, urlencode, urlparse
from .product import ProductError

VERSION = '1.18.2'
BINARY_SHA256 = '468eec927939b3bcbdd94c59d6d7eef7472b5365409d66545bbe78cc910b309f'
REVIEW_BINARY_SHA256 = '5451b453d465ebaf80dda85ab6a5f59a7ccc369b7448c1e552e1f295817fc24d'
EXPLICIT_ZERO_REVIEW_BINARY_SHA256 = 'ab58aecc83360604879d5dff574f4b22006854d42517d30391dec2cd9797d1a2'
LIMITED_VIEW_REVIEW_BINARY_SHA256 = '76d42f550bf87a8f954a0221836959d059a40cb2299d2c4318e337201e8fb09e'
REVIEW_PLAYWRIGHT_VERSION = '1.61.1'
COVERAGE_MARKER = 'SEARCHFLOW_MAPS_COVERAGE_V1'
LIMITED_VIEW_MARKER = 'SEARCHFLOW_MAPS_LIMITED_VIEW_V1'
TTL = 24 * 3600
FAST_MAX_PLACES = 21
REVIEW_MAX_PLACES = 100
DEEP_TIMEOUT_SECONDS = 540
DELIVERY_RESERVE_SECONDS = 60
MIN_EMPTY_OUTPUT_RETRY_SECONDS = 120
CITIES = {'Singapore': (1.29027,103.851959), 'London': (51.5074,-0.1278),
          'New York': (40.7128,-74.0060), 'Tokyo': (35.6762,139.6503),
          'Hong Kong': (22.3193,114.1694), 'Taipei': (25.0330,121.5654),
          'Sydney': (-33.8688,151.2093), 'Berlin': (52.5200,13.4050)}


def config():
    try:
        value=json.loads(Path(os.getenv('SEARCHFLOW_MAPS_CONFIG','/app/state/maps/config.json')).read_text())
        return value if isinstance(value,dict) else {}
    except (OSError,ValueError): return {}


def availability():
    c=config()
    global_active_limit = c.get('global_active_limit')
    if type(global_active_limit) is not int or global_active_limit < 1:
        global_active_limit = 4
    return dict(enabled=c.get('enabled') is True, configured=c.get('enabled') is True,
                provider='gosom', version=VERSION, modes=['text','nearby'], max_results=100,
                cache_ttl_seconds=TTL, details_on_demand=False, exports=True,
                global_active_limit=global_active_limit, per_space_active_limit=2, poll_after_seconds=3,
                middle_enabled=False, region_is_metadata=True, included_type_behavior='keyword_hint', cities=[dict(name=k,lat=v[0],lng=v[1]) for k,v in CITIES.items()],
                attribution='Google Maps', ordering='distance', mode='fast',
                notice='按距离排序，每次最多100家；实际数量取决于当前地图结果，不提供完整评论。')


def prepare(p):
    p=dict(p)
    if not p.get('location'):
        center=CITIES.get(p.get('city'))
        if center:
            p['location']=dict(lat=center[0],lng=center[1])
        else:
            from .maps_location import location_text, resolve
            resolved=resolve(p.get('city') or location_text(p['query']), region='', language=p.get('language','en'))
            p['location']=resolved['location']
    if p['mode']=='nearby': p['query']=p['included_type']
    if any(ord(ch)<32 for ch in p['query']+p.get('included_type','')): raise ProductError('invalid_query','关键词不能包含换行或控制字符')
    if not p['query']: raise ProductError('invalid_query','请填写商家关键词')
    return p


def _url(value):
    if not isinstance(value,str): return None
    try:
        p=urlparse(value)
        return value if p.scheme in ('https','http') and p.hostname and not p.username and not p.password else None
    except ValueError: return None


def normalize(raw, p, *, legacy_identity=False, identity_from_url=True):
    places, _, _ = _normalize_observation(raw, p, legacy_identity=legacy_identity,
                                         identity_from_url=identity_from_url)
    return places[:p.get('max_places', FAST_MAX_PLACES)]


def _place_id(value):
    return value if isinstance(value, str) and re.fullmatch(r'[A-Za-z0-9_-]{10,256}', value) else None


def _cid(value):
    if type(value) is int:
        value = str(value)
    if isinstance(value, str) and re.fullmatch(r'[1-9][0-9]{0,19}', value) and int(value) < 2**64:
        return value
    return None


def place_identity(raw, *, identity_from_url=True):
    place_id, cid = _place_id(raw.get('place_id')), _cid(raw.get('cid'))
    basis = 'provider_place_id' if place_id else 'provider_cid' if cid else 'provider_data_id'
    direct = None
    for field in ('google_maps_uri', 'link', 'url'):
        candidate = _url(raw.get(field))
        if not candidate:
            continue
        try:
            parsed = urlparse(candidate)
            if (parsed.scheme != 'https' or parsed.port not in (None, 443)
                    or parsed.hostname not in ('www.google.com', 'google.com', 'maps.google.com')):
                continue
            query = parse_qs(parsed.query, keep_blank_values=identity_from_url)
            if (parsed.path.startswith('/maps/place/')
                    or parsed.path in ('/maps', '/maps/') and cid and query.get('cid') == [cid]
                    or parsed.path == '/maps/search/' and place_id and query.get('query_place_id') == [place_id]):
                direct = candidate
                break
            if identity_from_url:
                url_cids = query.get('cid', [])
                url_ids = query.get('query_place_id', [])
                names = query.get('query', [])
                if (parsed.path in ('/maps', '/maps/') and not cid and not url_ids
                        and len(url_cids) == 1 and _cid(url_cids[0])):
                    cid, direct, basis = url_cids[0], candidate, 'provider_url_cid'
                    break
                if (parsed.path == '/maps/search/' and not place_id and not url_cids and query.get('api') == ['1']
                        and len(names) == 1 and names[0].strip() and len(url_ids) == 1 and _place_id(url_ids[0])):
                    place_id, direct, basis = url_ids[0], candidate, 'provider_url_place_id'
                    break
        except ValueError:
            continue
    return dict(place_id=place_id, cid=cid, direct_url=direct, basis=basis)


def _normalize_observation(raw, p, *, filter_outside=False, legacy_identity=False, identity_from_url=True):
    if not isinstance(raw,list): raise ProductError('maps_invalid_response','地图数据格式不正确',502)
    # v1.18.2 serializes its nil entry slice as one JSONL `null` after
    # successful parsing/radius filtering. search() separately requires a
    # successful job log; missing output or a fetch/parser error still fails.
    if raw == [None]:
        return [], raw, 0
    if len(raw)==1 and isinstance(raw[0],list):raw=raw[0]
    if len(raw)>500: raise ProductError('maps_invalid_response','地图原始结果超过安全上限',502)
    places=[];seen=set()
    in_scope = []
    outside = 0
    for r in raw:
        if not isinstance(r,dict) or not isinstance(r.get('title'),str) or not r['title'].strip():
            raise ProductError('maps_invalid_response','地图结果缺少商家名称',502)
        lat,lng=r.get('latitude'),r.get('longitude',r.get('longtitude'))
        if (type(lat) not in (int,float) or type(lng) not in (int,float)
                or not math.isfinite(lat) or not math.isfinite(lng) or not -90<=lat<=90 or not -180<=lng<=180):
            raise ProductError('maps_invalid_response','地图返回无效坐标',502)
        data_id=r.get('data_id')
        if not isinstance(data_id,str) or not data_id:
            raise ProductError('maps_invalid_response','地图返回缺失商家标识',502)
        center=p['location']; a,b=math.radians(center['lat']),math.radians(lat)
        h=math.sin((b-a)/2)**2+math.cos(a)*math.cos(b)*math.sin(math.radians(lng-center['lng'])/2)**2
        distance=6371000*2*math.asin(min(1,math.sqrt(h)))
        if distance > p['radius_m'] + (0 if filter_outside else 1):
            if not filter_outside:
                raise ProductError('maps_invalid_response','地图结果超出查询半径',502)
            outside += 1
            continue
        in_scope.append(r)
        # Deeper scrolling may expose the same stable business more than once.
        # Keep the first source occurrence deterministically and report the
        # duplicate count in collection_coverage; never synthesize an identity.
        if data_id in seen:
            continue
        seen.add(data_id)
        categories=r.get('categories')
        if categories is None: categories=[]
        if (not isinstance(categories,list) or any(not isinstance(v,str) for v in categories)
                or any(r.get(k) is not None and not isinstance(r[k],str)
                       for k in ('address','phone','status'))
                or (r.get('open_hours') is not None and not isinstance(r['open_hours'],dict))):
            raise ProductError('maps_invalid_response','地图返回的商家字段类型无效',502)
        # The upstream parser defaults missing ratings/counts to zero. Do not
        # present that default as an independently observed zero.
        rating=r.get('review_rating'); count=r.get('review_count')
        rating=rating if type(rating) in (int,float) and 0<rating<=5 else None
        count=count if type(count) is int and count>0 else None
        identity = (dict(place_id=None, cid=None, direct_url=None) if legacy_identity
                    else place_identity(r, identity_from_url=identity_from_url))
        maps_url = identity['direct_url']
        url_kind = 'provider_direct'
        if not maps_url:
            if identity['place_id']:
                maps_url = 'https://www.google.com/maps/search/?' + urlencode(dict(
                    api=1, query=r['title'], query_place_id=identity['place_id']))
                url_kind = 'place_id_lookup'
            elif identity['cid']:
                maps_url = 'https://www.google.com/maps?' + urlencode(dict(cid=identity['cid']))
                url_kind = 'cid_lookup'
            else:
                maps_url = 'https://www.google.com/maps/search/?' + urlencode(dict(
                    api=1, query=f"{r['title']} {lat},{lng}"))
                url_kind = 'generated_search'
        place = dict(data_id=data_id,place_id=identity['place_id'],
            name=r['title'].strip(),formatted_address=r.get('address') or None,
            categories=categories,primary_type=(categories or [None])[0],
            rating=rating,user_rating_count=count,location=dict(latitude=lat,longitude=lng),distance_m=round(distance,2),
            national_phone_number=r.get('phone') or None,website_uri=_url(r.get('web_site')),
            regular_opening_hours=r.get('open_hours') or None,business_status=r.get('status') or None,
            google_maps_uri=maps_url,
            source_fields=r)
        if not legacy_identity:
            place.update(source_identity=identity, maps_url_kind=url_kind)
        places.append(place)
    places.sort(key=lambda r:r['distance_m'])
    return places, in_scope, outside


def search(p, *, deadline_at=None):
    try:
        return _search(p, deadline_at=deadline_at)
    except ProductError as exc:
        if (exc.code != 'maps_no_verifiable_output' or deadline_at is None
                or p.get('max_places', FAST_MAX_PLACES) <= FAST_MAX_PLACES
                or (deadline_at - datetime.now(timezone.utc)).total_seconds()
                < DELIVERY_RESERVE_SECONDS + MIN_EMPTY_OUTPUT_RETRY_SECONDS):
            raise
    return _search(p, deadline_at=deadline_at)


def search_reviews(p, *, deadline_at=None, keep_partial=False):
    return _search(p, deadline_at=deadline_at, include_reviews=True, keep_partial=keep_partial)


def _verify_binary(binary, *, reviews):
    expected = ((REVIEW_BINARY_SHA256, EXPLICIT_ZERO_REVIEW_BINARY_SHA256, LIMITED_VIEW_REVIEW_BINARY_SHA256)
                if reviews else (BINARY_SHA256,))
    try:
        with open(binary, 'rb') as stream:
            checksum = hashlib.file_digest(stream, 'sha256').hexdigest()
    except (OSError, TypeError):
        raise ProductError('maps_unavailable', '地图采集程序不可用', 503) from None
    if checksum not in expected:
        raise ProductError('maps_binary_mismatch', '地图程序版本校验失败', 503)


def check_review_runtime(settings):
    binary, cache = settings.get('review_binary'), settings.get('review_browser_cache')
    if (not isinstance(binary, str) or not os.access(binary, os.X_OK)
            or not isinstance(cache, str) or not cache):
        raise ProductError('maps_review_runtime_unavailable', '地图评论采集依赖不可用', 503)
    _verify_binary(binary, reviews=True)
    with tempfile.TemporaryDirectory(prefix='searchflow-maps-review-check-') as folder:
        home = _review_browser_home(Path(folder), cache)
        driver = home / '.cache/ms-playwright-go' / REVIEW_PLAYWRIGHT_VERSION
        if not os.access(driver / 'node', os.X_OK) or not os.access(driver / 'package/cli.js', os.R_OK):
            raise ProductError('maps_review_driver_unavailable', '地图评论浏览器驱动不可用', 503)
        if not any(path.is_dir() for path in (home / '.cache/ms-playwright').iterdir()):
            raise ProductError('maps_review_browser_unavailable', '地图评论浏览器缓存不可用', 503)


def _review_limited_view(logs, raw):
    markers = [line.split() for line in logs.splitlines() if line.startswith(LIMITED_VIEW_MARKER + ' ')]
    if len(markers) != 1 or len(markers[0]) != 3 or not raw:
        return False
    _, seed, count = markers[0]
    if (not re.fullmatch(r'[1-9][0-9]{0,2}', count) or not len(raw) <= int(count) <= 500
            or any(not isinstance(place, dict) or place.get('input_id') != seed
                   or not isinstance(place.get('data_id'), str) or not place['data_id'] for place in raw)):
        return False
    return len({place['data_id'] for place in raw}) == len(raw)


def _review_coverage(logs, raw):
    if any(line == LIMITED_VIEW_MARKER or line.startswith(LIMITED_VIEW_MARKER + ' ')
           for line in logs.splitlines()):
        return None
    markers = [line.split() for line in logs.splitlines() if line.startswith(COVERAGE_MARKER + ' ')]
    if len(markers) != 1 or len(markers[0]) != 4 or not raw:
        return None
    _, seed, basis, count = markers[0]
    if (basis not in ('feed_end', 'single_place') or count != str(len(raw))
            or (basis == 'single_place' and len(raw) != 1)
            or any(not isinstance(place, dict) or place.get('input_id') != seed
                   or not isinstance(place.get('data_id'), str) or not place['data_id'] for place in raw)):
        return None
    if len({place['data_id'] for place in raw}) != len(raw):
        return None
    return basis


def _review_browser_home(root, installed):
    home = root / 'browser-home'
    cache = home / '.cache'
    browsers = cache / 'ms-playwright'
    try:
        installed = Path(installed).resolve(strict=True)
        driver = installed / 'ms-playwright-go'
        if not driver.is_dir():
            raise FileNotFoundError(driver)
        browsers.mkdir(parents=True)
        (cache / driver.name).symlink_to(driver, target_is_directory=True)
        for artifact in (installed / browsers.name).iterdir():
            if not artifact.name.startswith('.') and artifact.is_dir():
                (browsers / artifact.name).symlink_to(artifact, target_is_directory=True)
    except (OSError, TypeError, ValueError):
        raise ProductError('maps_review_browser_unavailable', '地图评论浏览器缓存不可用', 503) from None
    return home


def _search(p, *, deadline_at, include_reviews=False, keep_partial=False):
    if not availability()['enabled']: raise ProductError('maps_disabled','地图查询尚未启用',503)
    p=prepare(p); settings=config(); binary=settings.get('binary','/opt/maps/scraper')
    review_binary = settings.get('review_binary') if include_reviews else None
    if review_binary:
        binary = review_binary
    _verify_binary(binary, reviews=bool(review_binary))
    with tempfile.TemporaryDirectory(prefix='searchflow-maps-') as folder:
        query=p['query']+(' '+p['included_type'] if p['mode']=='text' and p.get('included_type') else '')
        root=Path(folder); (root/'queries.txt').write_text(query+'\n')
        requested=p.get('max_places', REVIEW_MAX_PLACES if include_reviews else FAST_MAX_PLACES)
        deep=requested>FAST_MAX_PLACES or include_reviews
        depth=min(25,math.ceil(requested/6)) if p.get('max_places',FAST_MAX_PLACES)>FAST_MAX_PLACES else 1
        if review_binary:
            depth = max(depth, 4)
        timeout = 360 if deep else 75
        if deadline_at is not None:
            remaining = (deadline_at - datetime.now(timezone.utc)).total_seconds()
            timeout = min(DEEP_TIMEOUT_SECONDS if deep else timeout,
                          remaining - DELIVERY_RESERVE_SECONDS)
            if timeout <= 0:
                raise ProductError('maps_timeout', '地图查询已无剩余采集时间', 504)
        args=[binary,'-input',str(root/'queries.txt'),'-results',str(root/'results.jsonl'),'-json']
        if not deep:args.append('-fast-mode')
        if include_reviews:args.append('-extra-reviews')
        args += ['-geo',f"{p['location']['lat']},{p['location']['lng']}",'-zoom','15','-radius',str(p['radius_m']),
                 '-lang',p['language'],'-c','1','-depth',str(depth),'-exit-on-inactivity','60s' if deep else '20s']
        env={'PATH':os.environ.get('PATH','/usr/bin:/bin'),'HOME':settings.get('browser_home',folder),
             'DISABLE_TELEMETRY':'1','TMPDIR':folder}
        if review_binary and settings.get('review_browser_cache'):
            env['HOME'] = str(_review_browser_home(root, settings['review_browser_cache']))
            env['PLAYWRIGHT_SKIP_BROWSER_GC'] = '1'
        timed_out = False
        with (root/'run.log').open('wb') as log:
            try:process=subprocess.Popen(args,cwd=folder,env=env,stdout=log,stderr=log,start_new_session=True)
            except OSError:raise ProductError('maps_unavailable','地图程序无法启动',503) from None
            try: code=process.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                timed_out = True
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                code = process.wait()
        timeout_error = ProductError('maps_timeout', '地图查询超时，请稍后重试', 504)
        logs=(root/'run.log').read_text(errors='replace')
        provider_confirmed = '"status":"success"' in logs and '"level":"error"' not in logs
        can_keep_review_output = review_binary and keep_partial
        if timed_out and (not provider_confirmed or not deep or (include_reviews and not can_keep_review_output)):
            raise timeout_error
        if not timed_out and (code or not provider_confirmed):
            raise ProductError('maps_upstream_failed','地图来源暂未返回有效响应，请稍后重试',502)
        try:
            file=root/'results.jsonl'
            if file.stat().st_size>16*1024*1024:raise ValueError()
            raw=[]
            with file.open() as stream:
                for line in stream:
                    if len(line)>2*1024*1024 or len(raw)>500:raise ValueError()
                    if timed_out and can_keep_review_output and not line.endswith('\n'):
                        break
                    if line.strip():
                        try:
                            value = json.loads(line)
                        except json.JSONDecodeError:
                            if timed_out and not line.endswith('\n'):
                                break
                            raise
                        raw.extend(value if isinstance(value,list) else [value])
        except FileNotFoundError:
            if timed_out:
                raise timeout_error from None
            raise ProductError('maps_no_verifiable_output', '地图来源未生成可验证的结果', 502) from None
        except (OSError,ValueError):
            if timed_out:
                raise timeout_error from None
            raise ProductError('maps_invalid_response','地图未返回可验证的数据',502) from None
        if not raw:
            if timed_out:
                raise timeout_error
            raise ProductError('maps_no_verifiable_output', '地图来源未生成可验证的结果', 502)
    provider_count = len(raw)
    limited_view = _review_limited_view(logs, raw) if review_binary else False
    coverage_basis = _review_coverage(logs, raw) if review_binary and not timed_out else None
    all_places, raw, outside = _normalize_observation(raw, p, filter_outside=deep)
    places = all_places[:requested]
    if timed_out and not places:
        raise timeout_error
    body=json.dumps(raw,ensure_ascii=False,sort_keys=True).encode()
    unique_raw=len(all_places)
    coverage=dict(requested_count=requested,returned_count=len(places),raw_occurrence_count=len(raw),
        provider_occurrence_count=provider_count,out_of_radius_occurrence_count=outside,
        unique_entity_count=unique_raw,duplicate_occurrence_count=0 if raw == [None] else len(raw)-unique_raw,
        provider_depth=depth,provider_mode='browser' if deep else 'fast',truncated=unique_raw>len(places),
        provider_timed_out=timed_out,
        stop_reason=('provider_timeout' if timed_out else 'provider_limited_view' if limited_view
                     else 'requested_limit_reached' if len(places)>=requested
                     else 'provider_scan_ended' if deep else 'provider_response_ended'),
        coverage_complete=bool(coverage_basis and unique_raw == len(places)),
        coverage_status='provider_limited_view' if limited_view else
        'provider_scan_verified' if coverage_basis and unique_raw == len(places)
        else 'not_independently_verified')
    if limited_view:
        coverage['provider_limited_view'] = True
    if coverage['coverage_complete']:
        coverage['coverage_basis'] = coverage_basis
    return dict(places=places,raw_response=raw,provider='gosom',provider_version=VERSION,provider_request_id=None,
                response_hash=hashlib.sha256(body).hexdigest(),field_mask='gosom-browser-v1' if deep else 'gosom-fast-v1',sku='self_hosted',
                ordering='distance',middle_verified=False,coverage=coverage,
                notice='本次结果来自自建采集，按距离排序；实际数量取决于地图当前可见结果，不含完整评论。')
