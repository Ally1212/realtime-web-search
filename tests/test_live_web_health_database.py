import hashlib
import os
import unittest
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock

from realtime.discovery import SearchDiscovery
from realtime.live_web_failover import prefer_recent_successes
from realtime.product import now
from tests.search_database_fixture import SearchDatabaseFixture


@unittest.skipUnless(os.getenv('TEST_DATABASE_URL'), 'requires isolated PostgreSQL')
class LiveWebHealthTests(SearchDatabaseFixture, unittest.TestCase):
    def test_only_recent_non_cooling_successes_seed_the_live_pool(self):
        candidates = {f'192.0.2.{number}:8080/http': f'host-{number}' for number in range(1, 6)}
        hashes = [hashlib.sha256(('openserp:' + key).encode()).hexdigest() for key in candidates]
        with self.base.connect() as connection:
            for index, digest in enumerate(hashes):
                connection.execute("""INSERT INTO google_proxy_sessions
                    (proxy_key_hash,successes,last_success_at,consecutive_failures,cooldown_until)
                    VALUES(%s,1,%s,%s,%s)""", (
                    digest, now()-timedelta(hours=2) if index == 1 else now(),
                    1 if index == 2 else 0, now()+timedelta(minutes=5) if index == 3 else None))
        pool = Mock()
        pool.google_retry_candidates.return_value = candidates
        discovery = SimpleNamespace(proxy_pool=pool, proxy_profile='private', _proxy_hash=SearchDiscovery._proxy_hash)
        prefer_recent_successes(discovery, self.base)
        assert {call.args for call in pool.mark_success.call_args_list} == {
            ('192.0.2.1:8080/http', 'www.google.com'), ('192.0.2.5:8080/http', 'www.google.com')}
