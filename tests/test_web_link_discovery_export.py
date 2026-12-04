import csv
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock

from realtime.google_data import digest
from scripts.export_web_link_discovery import export_rows, write_exports


class DiscoveryExportTests(unittest.TestCase):
    def test_acceptance_rejects_missing_or_incomplete_discovery_coverage(self):
        from scripts.keyword_monitor_acceptance import verify_source_coverage
        for coverage in ({}, {'snapshot_complete': False}):
            with self.subTest(coverage=coverage), self.assertRaises(ValueError):
                verify_source_coverage(dict(link_discovery={}, web_window_coverage=coverage))
        verify_source_coverage(dict(link_discovery={}, web_window_coverage={'snapshot_complete': True}))

    def test_export_keeps_publication_unknown_and_neutralizes_csv_formulas(self):
        row = dict(scope='scope', identity='identity', title='=NOT_A_FORMULA', published_at=None,
                   publication_time_status='unknown', first_observed_at='2026-12-04T01:00:00Z')
        entry = dict(target=dict(document_id='doc', version_id='version', dataset_id='dataset',
                                source_platform='google_search', expected_platform_payload_hash=digest(row)),
                     expected_payload=row)
        client = Mock()
        client.read_link_discovery.return_value = dict(row=row)
        rows = export_rows(client, [entry])
        with TemporaryDirectory() as directory:
            prefix = Path(directory) / 'links'
            write_exports(rows, prefix)
            self.assertEqual(json.loads(prefix.with_suffix('.jsonl').read_text()), row)
            with prefix.with_suffix('.csv').open(newline='') as source:
                saved = list(csv.DictReader(source))[0]
            self.assertEqual(saved['published_at'], '')
            self.assertEqual(saved['title'], "'=NOT_A_FORMULA")
            with self.assertRaises(FileExistsError):
                write_exports(rows, prefix)
        with self.assertRaisesRegex(ValueError, 'repeats'):
            export_rows(client, [entry, entry])
        with self.assertRaisesRegex(ValueError, 'hash differs'):
            export_rows(client, [dict(entry, expected_payload={})])
