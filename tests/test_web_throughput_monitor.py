from copy import deepcopy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from scripts.web_throughput_monitor import PARSER_SHA256, hourly_report, monitor, validate


class WebThroughputMonitorTests(unittest.TestCase):
    def test_partial_hour_never_claims_hourly_rate(self):
        result = hourly_report('2026-12-01T00:00:00+00:00', dict(
            at='2026-12-01T00:30:00+00:00',
            links_by_hour=[dict(bucket=0, new_links=3500)], requests_by_hour=[]))
        self.assertEqual(result['totals']['new_links'], 3500)
        self.assertIsNone(result['cumulative_per_hour'])
        self.assertIsNone(result['complete_hour_average'])
        self.assertIsNone(result['hours'][0]['target_at_least_5000'])

    def test_empty_full_hours_count_as_zero_not_disappear(self):
        result = hourly_report('2026-12-01T00:00:00+00:00', dict(
            at='2026-12-01T03:00:00+00:00', links_by_hour=[dict(bucket=0, new_links=6000)]))
        self.assertEqual([row['new_links'] for row in result['hours']], [6000, 0, 0])
        self.assertEqual(result['complete_hour_average'], 2000)
        self.assertFalse(result['stable_3h_at_least_5000'])

    def test_fixed_boundaries_do_not_mix_partial_hour_into_full_hours(self):
        result = hourly_report('2026-12-01T00:00:00+00:00', dict(
            at='2026-12-01T02:30:00+00:00', links_by_hour=[dict(bucket=0, new_links=5000),
                dict(bucket=1, new_links=7000), dict(bucket=2, new_links=100)],
            requests_by_hour=[dict(bucket=0, attempts=1000, successful=900)]))
        self.assertEqual(result['complete_hours'], 2)
        self.assertEqual(result['complete_hour_average'], 6000)
        self.assertEqual(result['cumulative_per_hour'], 4840)
        self.assertEqual(result['hours'][0]['success_rate'], 0.9)
        self.assertEqual(result['hours'][2]['wall_seconds'], 1800)
        self.assertIsNone(result['stable_3h_at_least_5000'])

    def test_only_three_full_observed_hours_qualify(self):
        result = hourly_report('2026-12-01T00:00:00+00:00', dict(
            at='2026-12-01T03:00:00+00:00',
            links_by_hour=[dict(bucket=index, new_links=5000) for index in range(3)]))
        self.assertTrue(result['stable_3h_at_least_5000'])

    def test_safety_gate_rejects_scope_version_and_body_changes(self):
        good = dict(settings=dict(continuous_sources=['google_web'], web_max_pages=11),
                    config=dict(google_web_max_pages=11), content_fetch_enabled=False,
                    whale=dict(uploads_enabled=False, claims_enabled=False),
                    parser_sha256=PARSER_SHA256, body=dict(count=3, max_id=3))
        validate(good, good)
        for field, value in [('content_fetch_enabled', True), ('parser_sha256', 'old'),
                             ('body', dict(count=4, max_id=4)),
                             ('settings', dict(continuous_sources=['google_news'], web_max_pages=11)),
                             ('config', dict(google_web_max_pages=1))]:
            with self.subTest(field=field), self.assertRaises(AssertionError):
                bad = deepcopy(good)
                bad[field] = value
                validate(bad, good)

    def test_operator_change_is_never_overwritten(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            (directory / 'manifest.json').write_text(json.dumps(dict(status='running',
                started_at='2026-12-01T00:00:00+00:00', run_id='test', token='owned')))
            (directory / 'baseline.json').write_text('{}')
            snapshot = dict(at='2026-12-01T00:01:00+00:00', token='operator',
                            settings=dict(continuous_enabled=False))
            with patch('scripts.web_throughput_monitor.rpc', return_value=snapshot) as call, \
                 patch('scripts.web_throughput_monitor.resource_state', return_value={}):
                monitor(directory, once=True)
            self.assertEqual(call.call_count, 1)
            self.assertEqual(call.call_args.args[1]['mode'], 'sample')
            self.assertTrue((directory / 'STOP').exists())
            self.assertEqual(json.loads((directory / 'report.json').read_text())['status'],
                             'operator_settings_changed')
