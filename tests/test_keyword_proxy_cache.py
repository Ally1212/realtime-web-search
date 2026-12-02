import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from realtime.keyword_proxy_cache import publish_snapshot


class KeywordProxyCacheTests(unittest.TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.source = self.root / 'source.json'
        self.target = self.root / 'readable' / 'private.json'
        self.target.parent.mkdir(mode=0o750)
        self.now = datetime.now(timezone.utc)
        self.payload = dict(version=1, profile='private', synced_at=self.now.isoformat(),
                            records=[dict(host='192.0.2.1', port=8080, protocol='http',
                                          last_checked=self.now.isoformat())])
        self.source.write_text(json.dumps(self.payload))

    def publish(self):
        return publish_snapshot(self.source, self.target, os.getgid(), now=self.now)

    def test_readable_atomic_snapshot_preserves_freshness_and_source(self):
        original = self.source.read_bytes()
        self.assertEqual(self.publish(), 1)
        self.assertEqual(self.source.read_bytes(), original)
        self.assertEqual(json.loads(self.target.read_text())['synced_at'], self.payload['synced_at'])
        self.assertEqual(self.target.stat().st_mode & 0o777, 0o640)
        self.assertEqual(list(self.target.parent.iterdir()), [self.target])

    def test_stale_or_malformed_source_does_not_replace_last_snapshot(self):
        self.publish()
        original = self.target.read_bytes()
        for change in [dict(synced_at=(self.now - timedelta(hours=3)).isoformat()),
                       dict(synced_at=(self.now + timedelta(hours=1)).isoformat()),
                       dict(records=[dict(host='bad\nvalue', port=8080, protocol='http')]),
                       dict(profile='public'), dict(records=[]), dict(version=2)]:
            with self.subTest(change=change):
                self.source.write_text(json.dumps(dict(self.payload, **change)))
                with self.assertRaises(ValueError):
                    self.publish()
                self.assertEqual(self.target.read_bytes(), original)

    def test_source_and_destination_directory_symlinks_are_rejected(self):
        alias = self.root / 'alias.json'
        alias.symlink_to(self.source)
        with self.assertRaises(OSError):
            publish_snapshot(alias, self.target, os.getgid(), now=self.now)
        alias_directory = self.root / 'alias-directory'
        alias_directory.symlink_to(self.target.parent)
        with self.assertRaises(OSError):
            publish_snapshot(self.source, alias_directory / 'private.json', os.getgid(), now=self.now)

    def test_no_unrelated_source_fields_are_published(self):
        self.payload['secret'] = 'fixture-only'
        self.source.write_text(json.dumps(self.payload))
        self.publish()
        self.assertNotIn('secret', self.target.read_text())
