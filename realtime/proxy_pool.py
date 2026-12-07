from __future__ import annotations

import json
import hashlib
import os
import random
import tempfile
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

import requests
from urllib3.util import Timeout

from .config import Config


class ProxyPoolUnavailable(requests.exceptions.ProxyError):
    pass


class ProxyTransportFailed(requests.exceptions.ProxyError):
    pass


def request_with_failover(pool, profile, domain, budget, request, *, on_switch=None):
    """Retry transport errors on up to three distinct Google exits."""
    deadline = time.monotonic() + budget
    use_proxy = pool is not None and profile != "direct"

    def timeout():
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise requests.exceptions.Timeout()
        return Timeout(total=remaining, connect=min(5, remaining) if use_proxy else remaining)

    if not use_proxy:
        return request(None, timeout)
    attempted = False
    for _ in range(3):
        if time.monotonic() >= deadline:
            break
        selected = pool.choose(profile, domain)
        if selected is None:
            if not attempted:
                raise ProxyPoolUnavailable("no eligible proxy")
            break
        if attempted and on_switch:
            on_switch()
        attempted = True
        try:
            return request(selected, timeout)
        except (requests.exceptions.ConnectionError, requests.exceptions.Timeout):
            pool.defer(selected[1], domain, 30)
    raise ProxyTransportFailed("proxy transport attempts exhausted")


PRIVATE_PARAMS = {
    "protocol": "http,socks5",
    "fresh_within": "120",
    "sort": "quality",
    "order": "desc",
    "limit": "1000",
    "format": "json",
}

PUBLIC_PARAMS = {
    "protocol": "http,socks5",
    "min_quality": "70",
    "max_latency": "2000",
    "min_streak": "3",
    "supports_https": "true",
    "threat_free": "true",
    "fresh_within": "30",
    "sort": "stability",
    "order": "desc",
    "limit": "1000",
    "format": "json",
}

# Opt-in Google pilot: retain HTTPS, threat and freshness requirements;
# measure Google success instead of relying on unrelated quality scores.
PUBLIC_GOOGLE_PARAMS = {
    key: value for key, value in PUBLIC_PARAMS.items()
    if key not in {'min_quality', 'max_latency', 'min_streak'}
}


class ProxyApiError(RuntimeError):
    def __init__(self, message: str, status: int | None = None, retry_after: float | None = None):
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after


def _parse_time(value: object) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


@dataclass(frozen=True)
class ProxyRecord:
    host: str
    port: int
    protocol: str
    quality: int = 0
    latency_ms: int = 0
    last_checked: str = ""

    @classmethod
    def from_dict(cls, value: dict[str, Any]) -> "ProxyRecord":
        host = str(value.get("host") or "").strip()
        port = int(value.get("port") or 0)
        protocol = str(value.get("protocol") or "").lower()
        if not host or not (1 <= port <= 65535) or protocol not in {"http", "socks5"}:
            raise ValueError("invalid proxy record")
        return cls(
            host=host,
            port=port,
            protocol=protocol,
            quality=int(value.get("qualityScore") or value.get("quality") or 0),
            latency_ms=int(value.get("latencyMs") or value.get("latency_ms") or 0),
            last_checked=str(value.get("lastChecked") or value.get("last_checked") or ""),
        )

    @property
    def key(self) -> str:
        return f"{self.host}:{self.port}/{self.protocol}"

    def fresh(self, max_minutes: int) -> bool:
        checked = _parse_time(self.last_checked)
        if checked is None:
            return False
        return (datetime.now(timezone.utc) - checked).total_seconds() <= max_minutes * 60


class ProxyApiClient:
    def __init__(self, config: Config, session: requests.Session | None = None):
        self.base = config.proxy_api_base.rstrip("/")
        if self.base.endswith("/v1"):
            self.base = self.base[:-3]
        self.api_key = config.proxy_api_key
        self.session = session or requests.Session()

    def fetch_all(self, profile: str) -> tuple[list[ProxyRecord], str | None]:
        if not self.api_key:
            raise ProxyApiError("proxy API credential is missing", 401)
        if profile == "private":
            path, base_params = "/v1/private/proxies", PRIVATE_PARAMS
        elif profile in {"public", "public_google"}:
            path, base_params = "/v1/proxies", PUBLIC_GOOGLE_PARAMS if profile == 'public_google' else PUBLIC_PARAMS
        else:
            raise ValueError(f"unknown proxy profile: {profile}")
        cursor: str | None = None
        records: dict[str, ProxyRecord] = {}
        request_id: str | None = None
        while True:
            params = dict(base_params)
            if cursor:
                params["cursor"] = cursor
            try:
                response = self.session.get(
                    f"{self.base}{path}",
                    params=params,
                    headers={"Authorization": f"Bearer {self.api_key}"},
                    timeout=(5, 20),
                )
            except requests.RequestException as exc:
                raise ProxyApiError(f"proxy API transport error: {type(exc).__name__}") from exc
            request_id = response.headers.get("X-Request-ID") or request_id
            if response.status_code != 200:
                retry_after = None
                if response.status_code == 429:
                    try:
                        retry_after = float(response.headers.get("Retry-After", "60"))
                    except ValueError:
                        retry_after = 60.0
                raise ProxyApiError(
                    f"proxy API returned HTTP {response.status_code}", response.status_code, retry_after
                )
            try:
                payload = response.json()
                data = payload["data"]
                meta = payload["meta"]
                if not isinstance(data, list) or not isinstance(meta, dict):
                    raise TypeError
            except (ValueError, KeyError, TypeError) as exc:
                raise ProxyApiError("proxy API returned an invalid JSON contract", 200) from exc
            for raw in data:
                try:
                    record = ProxyRecord.from_dict(raw)
                except (ValueError, TypeError):
                    continue
                records[record.key] = record
            next_cursor = meta.get("nextCursor")
            if not next_cursor:
                break
            cursor = str(next_cursor)
        # HTTP and SOCKS on the same host:port usually share an egress
        # identity. Keep the better measured protocol once so scheduling does
        # not double-book the same exit under two identities.
        by_endpoint: dict[tuple[str, int], ProxyRecord] = {}
        for record in records.values():
            endpoint = (record.host, record.port)
            previous = by_endpoint.get(endpoint)
            if previous is None or (record.quality, -record.latency_ms) > (previous.quality, -previous.latency_ms):
                by_endpoint[endpoint] = record
        return sorted(by_endpoint.values(), key=lambda record: record.key), request_id


class ProxyCache:
    def __init__(self, directory: Path):
        self.directory = directory
        self.directory.mkdir(parents=True, exist_ok=True)
        try:
            self.directory.chmod(0o700)
        except OSError:
            pass

    def path(self, profile: str) -> Path:
        return self.directory / f"{profile}.json"

    @staticmethod
    def _valid_cached_record(value: object) -> bool:
        if not isinstance(value, dict):
            return False
        try:
            ProxyRecord.from_dict(value)
        except (ValueError, TypeError):
            return False
        return True

    def publish(self, profile: str, records: list[ProxyRecord], request_id: str | None) -> None:
        payload = {
            "version": 1,
            "profile": profile,
            "synced_at": datetime.now(timezone.utc).isoformat(),
            "request_id": request_id,
            "records": [record.__dict__ for record in records],
        }
        encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        with tempfile.NamedTemporaryFile("w", dir=self.directory, delete=False, encoding="utf-8") as handle:
            temporary = Path(handle.name)
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        temporary.chmod(0o600)
        os.replace(temporary, self.path(profile))

    def load(self, profile: str) -> tuple[datetime | None, list[ProxyRecord]]:
        try:
            payload = json.loads(self.path(profile).read_text(encoding="utf-8"))
            synced_at = _parse_time(payload.get("synced_at"))
            records = [
                ProxyRecord(
                    host=value.get("host"), port=value.get("port"),
                    protocol=value.get("protocol"), quality=value.get("qualityScore") or value.get("quality"),
                    latency_ms=value.get("latencyMs") or value.get("latency_ms"),
                    last_checked=value.get("lastChecked") or value.get("last_checked"),
                )
                for value in payload.get("records", [])
                if self._valid_cached_record(value)
            ]
            return synced_at, records
        except (OSError, ValueError, TypeError, KeyError):
            return None, []

    def stats(self, profile: str) -> dict[str, object]:
        synced_at, records = self.load(profile)
        max_age = 120 if profile == "private" else 30
        fresh = [record for record in records if record.fresh(max_age)]
        return {
            "profile": profile,
            "synced_at": synced_at.isoformat() if synced_at else None,
            "total": len(records),
            "fresh": len(fresh),
            "http": sum(record.protocol == "http" for record in fresh),
            "socks5": sum(record.protocol == "socks5" for record in fresh),
            "usable": bool(fresh and synced_at and (datetime.now(timezone.utc) - synced_at).total_seconds() <= 7200),
        }


class ProxySynchronizer:
    def __init__(self, config: Config, client: ProxyApiClient | None = None):
        self.config = config
        self.client = client or ProxyApiClient(config)
        self.cache = ProxyCache(config.proxy_cache_dir)
        self._lock = threading.Lock()

    def sync(self, profile: str, force: bool = False) -> int:
        with self._lock:
            synced_at, current = self.cache.load(profile)
            if not force and synced_at and (
                datetime.now(timezone.utc) - synced_at
            ).total_seconds() < (min(300, self.config.proxy_sync_seconds) if profile == 'public_google' else self.config.proxy_sync_seconds):
                return len(current)
            records, request_id = self.client.fetch_all(profile)
            self.cache.publish(profile, records, request_id)
            return len(records)


def proxy_relay_ports(
    records: list[ProxyRecord], *, port_start: int = 20000, port_count: int = 30000,
) -> dict[str, int]:
    """Assign stable local ports to HTTP endpoints without exposing credentials."""
    if not (1 <= port_start <= 65535) or port_count <= 0 or port_start + port_count > 65536:
        raise ValueError("invalid proxy relay port range")
    keys = sorted({record.key for record in records if record.protocol in {"http", "socks5"}})
    if len(keys) > port_count:
        raise ValueError("proxy relay port range is exhausted")
    assigned: dict[str, int] = {}
    used: set[int] = set()
    for key in keys:
        offset = int(hashlib.sha256(key.encode()).hexdigest()[:8], 16) % port_count
        for step in range(port_count):
            port = port_start + ((offset + step) % port_count)
            if port not in used:
                assigned[key] = port
                used.add(port)
                break
    return assigned


class ProxyPool:
    """Reads atomically published proxy caches and keeps failures process-local."""

    def __init__(self, config: Config):
        self.config = config
        self.cache = ProxyCache(config.proxy_cache_dir)
        self._cooldown: dict[tuple[str, str], float] = {}
        self._sticky: dict[tuple[str, str], tuple[str, float]] = {}
        self._records: dict[str, dict[str, ProxyRecord]] = {}
        self._mtime: dict[str, float] = {}
        self._expires_at: dict[str, float] = {}
        self._last_used: dict[str, float] = {}
        self._successful: dict[tuple[str, str], float] = {}
        self._lock = threading.Lock()

    def google_identity(self, key: str) -> tuple[str, list[str]]:
        """Group protocol/port aliases by host, including stale cache entries.

        A host is a conservative grouping, not proof of a distinct egress IP.
        Historical endpoint hashes are retained for inherited DB cooldowns.
        """
        return self.google_identity_for_scope(key)

    def google_identity_for_scope(
        self, key: str, scope: str = "",
    ) -> tuple[str, list[str]]:
        """Group aliases while keeping transport-specific health independent."""
        host = key.rsplit(':', 1)[0].strip('[]').lower().rstrip('.')
        prefix = (scope.strip() + ":") if scope.strip() else ""
        aliases = {key}
        for profile in ('private', 'public', 'public_google'):
            _, records = self.cache.load(profile)
            aliases.update(record.key for record in records
                           if record.host.strip('[]').lower().rstrip('.') == host)
        return (self._google_host_ref(prefix, host),
                sorted(hashlib.sha256((prefix + alias).encode()).hexdigest() for alias in aliases))

    @staticmethod
    def _google_host_ref(prefix: str, host: str) -> str:
        return hashlib.sha256((prefix + 'google-host:' + host.strip('[]').lower().rstrip('.')).encode()).hexdigest()

    def _cooldown_until(self, record: ProxyRecord, domain: str) -> float:
        host = record.host.strip('[]').lower().rstrip('.')
        return max(self._cooldown.get((record.key, domain), 0),
                   self._cooldown.get((record.key, '*'), 0),
                   self._cooldown.get(('google-host:' + host, domain), 0))

    def google_retry_candidates(self, profile: str) -> dict[str, str]:
        with self._lock:
            return {record.key: self._google_host_ref('openserp:', record.host)
                    for record in self._reload(profile) if record.protocol in {'http', 'socks5'}}

    def _reload(self, profile: str) -> list[ProxyRecord]:
        path = self.cache.path(profile)
        try:
            mtime = path.stat().st_mtime
        except OSError:
            return []
        if self._mtime.get(profile) != mtime:
            synced_at, records = self.cache.load(profile)
            max_age = 120 if profile == "private" else 30
            if not synced_at or (datetime.now(timezone.utc) - synced_at).total_seconds() > 7200:
                records = []
            records = [record for record in records if record.fresh(max_age)]
            self._records[profile] = {record.key: record for record in records}
            self._mtime[profile] = mtime
            self._expires_at[profile] = synced_at.timestamp() + 7200 if synced_at else 0
        # A cache file need not change while its entries expire or sync is failing.
        max_age = 120 if profile == "private" else 30
        self._records[profile] = {
            key: record for key, record in self._records.get(profile, {}).items()
            if self._expires_at.get(profile, 0) > time.time() and record.fresh(max_age)
        }
        return list(self._records[profile].values())

    def choose(
        self, profile: str, domain: str, *, sticky_seconds: int | None = None,
        sticky_key: str | None = None, full_pool: bool = False,
        protocols: frozenset[str] | None = None,
        eligible_keys: set[str] | None = None,
    ) -> tuple[str, str] | None:
        if profile == "direct":
            return None
        now = time.monotonic()
        with self._lock:
            records = self._reload(profile)
            affinity = sticky_key or domain
            sticky = self._sticky.get((profile, affinity))
            if sticky and sticky[1] > now:
                record = self._records.get(profile, {}).get(sticky[0])
                if (record and (protocols is None or record.protocol in protocols)
                        and (eligible_keys is None or record.key in eligible_keys)
                        and self._cooldown_until(record, domain) <= now):
                    return self._url(profile, record), record.key
            eligible = [
                record for record in records
                if (protocols is None or record.protocol in protocols)
                and (eligible_keys is None or record.key in eligible_keys)
                and self._cooldown_until(record, domain) <= now
            ]
            if not eligible:
                return None
            # Prefer HTTP because it is cheapest; use measured latency for load tests.
            if self.config.proxy_sort == "latency":
                eligible.sort(
                    key=lambda item: (
                        item.protocol != "http", item.latency_ms or 999999, -item.quality
                    )
                )
            else:
                eligible.sort(
                    key=lambda item: (
                        item.protocol != "http", -item.quality, item.latency_ms or 999999
                    )
                )
            if full_pool:
                # Cycle through the complete healthy pool; randomize only ties
                # so concurrent crawler processes do not all start on one IP.
                proven = [item for item in eligible if self._successful.get((item.key, domain), 0) > now]
                candidates = proven or eligible
                oldest = min(self._last_used.get(item.key, 0) for item in candidates)
                top = [item for item in candidates if self._last_used.get(item.key, 0) == oldest]
            else:
                top = eligible[: max(1, min(self.config.proxy_selection_window, len(eligible)))]
            record = random.choice(top)
            self._last_used[record.key] = now
            duration = self.config.proxy_sticky_seconds if sticky_seconds is None else sticky_seconds
            if duration > 0:
                self._sticky[(profile, affinity)] = (
                    record.key, now + duration
                )
            return self._url(profile, record), record.key

    def available_count(
        self, profile: str, domain: str, *, protocols: frozenset[str] | None = None,
    ) -> int:
        if profile == "direct":
            return 0
        now = time.monotonic()
        with self._lock:
            return sum(
                (protocols is None or record.protocol in protocols)
                and self._cooldown_until(record, domain) <= now
                for record in self._reload(profile)
            )

    def next_available_seconds(
        self, profile: str, domain: str, *, protocols: frozenset[str] | None = None,
        eligible_keys: set[str] | None = None,
    ) -> float:
        """Return the local wait until a compatible endpoint can be retried."""
        if profile == "direct":
            return 0.0
        now = time.monotonic()
        with self._lock:
            waits = [
                max(0.0, self._cooldown_until(record, domain) - now)
                for record in self._reload(profile)
                if protocols is None or record.protocol in protocols
                if eligible_keys is None or record.key in eligible_keys
            ]
        return min(waits) if waits else 300.0

    def mark_success(self, key: str, domain: str, *, valid_for: float = 3600) -> None:
        """Prefer an endpoint after a contract-valid search response."""
        with self._lock:
            self._successful[(key, domain)] = time.monotonic() + max(0, valid_for)

    def openserp_proxy_url(self, profile: str, key: str) -> str | None:
        """Return the credential-free relay URL for one authenticated HTTP/SOCKS exit."""
        host = str(getattr(self.config, "openserp_proxy_relay_host", "") or "").strip()
        if profile != "private" or not host:
            return None
        _, records = self.cache.load(profile)
        ports = proxy_relay_ports(records)
        port = ports.get(key)
        return f"http://{host}:{port}" if port else None

    def defer(self, key: str, domain: str, seconds: float) -> None:
        """Temporarily remove one endpoint without treating it as a transport failure."""
        with self._lock:
            until = time.monotonic() + max(0.0, seconds)
            self._cooldown[(key, domain)] = max(self._cooldown.get((key, domain), 0), until)
            self._successful.pop((key, domain), None)
            if domain == 'google.com' or domain.endswith('.google.com'):
                host = key.rsplit(':', 1)[0].strip('[]').lower().rstrip('.')
                group = ('google-host:' + host, domain)
                self._cooldown[group] = max(self._cooldown.get(group, 0), until)
            for profile in ("private", "public", "public_google"):
                for affinity, sticky in list(self._sticky.items()):
                    if affinity[0] == profile and sticky[0] == key:
                        self._sticky.pop(affinity, None)

    def _url(self, profile: str, record: ProxyRecord) -> str:
        scheme = "socks5h" if record.protocol == "socks5" else "http"
        auth = ""
        if profile == "private" and self.config.proxy_username and self.config.proxy_password:
            auth = f"{quote(self.config.proxy_username, safe='')}:{quote(self.config.proxy_password, safe='')}@"
        return f"{scheme}://{auth}{record.host}:{record.port}"

    def report(
        self, key: str, domain: str, status: int | None = None,
        failed: bool = False, *, sticky_key: str | None = None,
    ) -> None:
        seconds = 0
        if failed:
            seconds = 300
        elif status == 407:
            seconds = 7200
        elif status == 429:
            seconds = (
                self.config.google_web_proxy_cooldown_seconds
                if domain.endswith("google.com") else 600
            )
        elif status == 403:
            seconds = (
                self.config.google_web_proxy_cooldown_seconds
                if domain.endswith("google.com") else 300
            )
        if seconds:
            scope = "*" if failed or status == 407 else domain
            with self._lock:
                self._cooldown[(key, scope)] = time.monotonic() + seconds
                self._sticky.pop(("private", domain), None)
                self._sticky.pop(("public", domain), None)
                if sticky_key:
                    self._sticky.pop(("private", sticky_key), None)
                    self._sticky.pop(("public", sticky_key), None)
