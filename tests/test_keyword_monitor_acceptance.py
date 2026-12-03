from copy import deepcopy
import hashlib
import json
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from scripts.keyword_monitor_acceptance import main, verify_document, verify_rounds


class KeywordAcceptanceTests(unittest.TestCase):
    def task(self, identity, since, until):
        return dict(id=identity, status='succeeded', task_type='keyword_search', created_at=until,
                    schedule_id='schedule-a', dataset_id='validation_raw', source_platform='google_news',
                    payload=dict(keyword='fixtures', max_items=5, since=since, until=until), result=dict(collected_count=1,
                    ingested_count=0, duplicate_count=1, checkpoint=dict(version=1, cursor='', high_watermark=until)))

    def test_rejects_boolean_negative_and_fractional_counts(self):
        first = self.task('first', '2026-12-01T13:00:00Z', '2026-12-01T13:02:00Z')
        second = self.task('second', '2026-12-01T13:01:00Z', '2026-12-01T13:03:00Z')
        for values in ((True, False, True), (1, -1, 2), (1.5, .5, 1)):
            invalid = deepcopy(first)
            invalid['result'].update(zip(('collected_count', 'ingested_count', 'duplicate_count'), values))
            with self.subTest(values=values), self.assertRaises(ValueError):
                verify_rounds([invalid, second])

    def test_rejects_cross_scope_rounds_even_when_schedule_and_overlap_match(self):
        first = self.task('first', '2026-12-01T13:00:00Z', '2026-12-01T13:02:00Z')
        second = self.task('second', '2026-12-01T13:01:00Z', '2026-12-01T13:03:00Z')
        for field, value in (('dataset_id', 'other'), ('source_platform', 'google_maps'), ('id', 'first')):
            invalid = dict(second, **{field: value})
            with self.subTest(field=field), self.assertRaises(ValueError):
                verify_rounds([first, invalid])
        changed_keyword = deepcopy(second)
        changed_keyword['payload']['keyword'] = 'different'
        with self.assertRaises(ValueError):
            verify_rounds([first, changed_keyword])

    def test_fixed_version_validation_is_not_disabled_by_python_optimization(self):
        code = '''
from scripts.keyword_monitor_acceptance import verify_document
document = {'id': 'one', 'source_platform': 'google_news'}
version = {'document_id': 'two', 'version_id': 'v1', 'content_hash': 'sha256:x', 'text_hash': 'sha256:bad'}
content = dict(version, body='')
try:
    verify_document(document, version, content)
except ValueError:
    raise SystemExit(0)
raise SystemExit(1)
'''
        observed = subprocess.run([sys.executable, '-O', '-c', code], capture_output=True, text=True)
        self.assertEqual(observed.returncode, 0, observed.stderr)

    def test_rejects_over_limit_counts_and_invalid_checkpoint_contract(self):
        first = self.task('first', '2026-12-01T13:00:00Z', '2026-12-01T13:02:00Z')
        second = self.task('second', '2026-12-01T13:01:00Z', '2026-12-01T13:03:00Z')
        over_limit = deepcopy(first)
        over_limit['result'].update(collected_count=6, duplicate_count=6)
        for checkpoint in ({'version': True}, {'version': 2}, {'cursor': None}):
            invalid = deepcopy(first)
            invalid['result']['checkpoint'].update(checkpoint)
            with self.subTest(checkpoint=checkpoint), self.assertRaises(ValueError):
                verify_rounds([invalid, second])
        with self.assertRaises(ValueError):
            verify_rounds([over_limit, second])

    def test_accepts_exact_overlap_not_rounded_seconds(self):
        first = self.task('first', '2026-12-01T13:00:00Z', '2026-12-01T13:02:00.123456789Z')
        second = self.task('second', '2026-12-01T13:01:00.123456789Z', '2026-12-01T13:03:00Z')
        self.assertEqual(verify_rounds([second, first])['pairs'], [['first', 'second']])
        second['payload']['since'] = '2026-12-01T13:01:00Z'
        with self.assertRaises(ValueError):
            verify_rounds([first, second])

    def test_success_status_cannot_override_explicit_incomplete_source_coverage(self):
        first = self.task('first', '2026-12-01T13:00:00Z', '2026-12-01T13:02:00Z')
        second = self.task('second', '2026-12-01T13:01:00Z', '2026-12-01T13:03:00Z')
        proofs = (
            ('google_news', 'news_coverage', {'fixtures': {'date_queries_complete': False}}),
            ('google_news', 'news_coverage', {'fixtures': {'unconfirmed_windows': [{'reason': 'cap'}]}}),
            ('google_trends', 'trends_coverage', {'window_complete': False}),
            ('google_search', 'web_window_coverage', {'window_complete': False}),
            ('google_maps', 'maps_review_coverage', {'fixtures': {'coverage': {'coverage_complete': False}}}),
        )
        for platform, key, proof in proofs:
            invalid_first, invalid_second = deepcopy(first), deepcopy(second)
            invalid_first['source_platform'] = invalid_second['source_platform'] = platform
            invalid_first['result'][key] = proof
            if platform == 'google_maps':
                for value in (invalid_first, invalid_second):
                    value['payload']['options'] = {'city': 'Seattle'}
            with self.subTest(platform=platform, proof=proof), self.assertRaisesRegex(ValueError, 'incomplete source coverage'):
                verify_rounds([invalid_first, invalid_second])

    def test_round_watermark_cannot_move_backwards(self):
        first = self.task('first', '2026-12-01T13:00:00Z', '2026-12-01T13:02:00Z')
        second = self.task('second', '2026-12-01T13:01:00Z', '2026-12-01T13:03:00Z')
        second['result']['checkpoint']['high_watermark'] = '2026-12-01T13:01:30Z'
        with self.assertRaisesRegex(ValueError, 'watermark moved backwards'):
            verify_rounds([first, second])

    def test_failure_between_successful_rounds_does_not_count(self):
        first = self.task('first', '2026-12-01T13:00:00Z', '2026-12-01T13:02:00Z')
        second = self.task('second', '2026-12-01T13:01:00Z', '2026-12-01T13:04:00Z')
        failure = deepcopy(first)
        failure.update(id='failed', status='failed', created_at='2026-12-01T13:03:00Z')
        with self.assertRaises(ValueError):
            verify_rounds([first, failure, second])

    def test_accepts_only_consecutive_rounds_of_the_same_schedule(self):
        first = self.task('first', '2026-12-01T13:00:00Z', '2026-12-01T13:02:00Z')
        other = self.task('other', '2026-12-01T13:01:00Z', '2026-12-01T13:03:00Z')
        other['schedule_id'] = 'schedule-b'
        second = self.task('second', '2026-12-01T13:01:00Z', '2026-12-01T13:04:00Z')
        with self.assertRaises(ValueError):
            verify_rounds([first, other])
        self.assertEqual(verify_rounds([first, other, second])['pairs'], [['first', 'second']])

    def test_repeated_document_cannot_be_counted_as_new_in_the_second_round(self):
        first = self.task('first', '2026-12-01T13:00:00Z', '2026-12-01T13:02:00Z')
        second = self.task('second', '2026-12-01T13:01:00Z', '2026-12-01T13:03:00Z')
        first['result'].update(document_ids=['shared'], ingested_count=1, duplicate_count=0)
        second['result'].update(document_ids=['shared', 'new'], collected_count=2,
                                ingested_count=2, duplicate_count=0)
        with self.assertRaisesRegex(ValueError, 'counts previously collected documents as new'):
            verify_rounds([first, second])
        second['result'].update(ingested_count=1, duplicate_count=1)
        self.assertEqual(verify_rounds([first, second])['pairs'], [['first', 'second']])

    def test_two_round_acceptance_requires_a_fixed_version_from_the_pair(self):
        first = self.task('first', '2026-12-01T13:00:00Z', '2026-12-01T13:02:00Z')
        second = self.task('second', '2026-12-01T13:01:00Z', '2026-12-01T13:03:00Z')
        first['source_platform'] = second['source_platform'] = 'google_news'
        first['result'].update(document_ids=['doc-from-round'], ingested_count=1, duplicate_count=0)
        second['result']['document_ids'] = ['doc-from-round']
        with TemporaryDirectory() as directory:
            key = Path(directory) / 'consumer-key'
            key.write_text('fixture')
            key.chmod(0o600)
            output = Path(directory) / 'acceptance.json'
            for document_id, platform, matches in (('doc-unrelated', 'google_news', False),
                                                    ('doc-from-round', 'google_trends', False),
                                                    ('doc-from-round', 'google_news', True)):
                fixed = dict(document_id=document_id, version_id='version', content_hash='sha256:fixture',
                             body='', text_hash='sha256:' + hashlib.sha256(b'').hexdigest())
                responses = [
                    {'tasks': [first, second]},
                    {'document': {'id': document_id, 'source_platform': platform}},
                    {'versions': [fixed]},
                    {'content': fixed},
                ]
                args = ['acceptance', '--consumer-key-file', str(key), '--subscription', 'subscription',
                        '--document', f'{document_id}:version', '--output', str(output)]
                with self.subTest(document_id=document_id, platform=platform), patch('sys.argv', args), \
                        patch('scripts.keyword_monitor_acceptance.requests.Session') as session:
                    session.return_value.get.side_effect = [
                        Mock(status_code=200, json=Mock(return_value=payload)) for payload in responses
                    ]
                    if matches:
                        main()
                        rounds = json.loads(output.read_text())['subscriptions']['subscription']
                        self.assertEqual(rounds['readback_document_ids'], ['doc-from-round'])
                    else:
                        with self.assertRaisesRegex(ValueError, 'fixed-version readback from a verified round'):
                            main()
                        self.assertFalse(output.exists())

    def test_fixed_version_and_body_hash_must_match(self):
        document = dict(id='doc', source_platform='google_news')
        content = dict(document_id='doc', version_id='version', content_hash='sha256:fixture',
                       body='', text_hash='sha256:' + hashlib.sha256(b'').hexdigest())
        self.assertEqual(verify_document(document, content, content)['body_chars'], 0)
        altered = dict(content, version_id='other-version')
        with self.assertRaises(ValueError):
            verify_document(document, content, altered)

    def test_subscription_reads_accepted_version_without_manual_document_argument(self):
        first = self.task('first', '2026-12-01T13:00:00Z', '2026-12-01T13:02:00Z')
        second = self.task('second', '2026-12-01T13:01:00Z', '2026-12-01T13:03:00Z')
        for round_task in (first, second):
            round_task['result'].update(document_ids=['doc'], document_versions=[
                dict(document_id='doc', version_id='accepted')])
        fixed = dict(document_id='doc', version_id='accepted', content_hash='sha256:fixture',
                     body='', text_hash='sha256:' + hashlib.sha256(b'').hexdigest())
        responses = [
            {'tasks': [first, second]},
            {'document': {'id': 'doc', 'source_platform': 'google_news'}},
            {'versions': [dict(fixed, version_id='latest'), fixed]},
            {'content': fixed},
        ]
        with TemporaryDirectory() as directory:
            key, output = Path(directory) / 'consumer-key', Path(directory) / 'acceptance.json'
            key.write_text('fixture')
            key.chmod(0o600)
            args = ['acceptance', '--consumer-key-file', str(key), '--subscription', 'subscription',
                    '--output', str(output)]
            with patch('sys.argv', args), patch('scripts.keyword_monitor_acceptance.requests.Session') as session:
                session.return_value.get.side_effect = [
                    Mock(status_code=200, json=Mock(return_value=payload)) for payload in responses
                ]
                main()
                self.assertTrue(session.return_value.get.call_args.args[0].endswith('/content?version_id=accepted'))
                proof = json.loads(output.read_text())
                self.assertEqual(proof['subscriptions']['subscription']['readback_document_ids'], ['doc'])
                self.assertEqual(proof['documents'][0]['version_id'], 'accepted')
