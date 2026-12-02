from copy import deepcopy
import hashlib
import unittest

from scripts.keyword_monitor_acceptance import verify_document, verify_rounds


class KeywordAcceptanceTests(unittest.TestCase):
    def task(self, identity, since, until):
        return dict(id=identity, status='succeeded', task_type='keyword_search', created_at=until,
                    schedule_id='schedule-a',
                    payload=dict(since=since, until=until), result=dict(collected_count=1,
                    ingested_count=0, duplicate_count=1, checkpoint=dict(high_watermark=until)))

    def test_accepts_exact_overlap_not_rounded_seconds(self):
        first = self.task('first', '2026-12-01T13:00:00Z', '2026-12-01T13:02:00.123456789Z')
        second = self.task('second', '2026-12-01T13:01:00.123456789Z', '2026-12-01T13:03:00Z')
        self.assertEqual(verify_rounds([second, first])['pairs'], [['first', 'second']])
        second['payload']['since'] = '2026-12-01T13:01:00Z'
        with self.assertRaises(ValueError):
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

    def test_fixed_version_and_body_hash_must_match(self):
        document = dict(id='doc', source_platform='google_news')
        content = dict(document_id='doc', version_id='version', content_hash='sha256:fixture',
                       body='', text_hash='sha256:' + hashlib.sha256(b'').hexdigest())
        self.assertEqual(verify_document(document, content, content)['body_chars'], 0)
        altered = dict(content, version_id='other-version')
        with self.assertRaises(AssertionError):
            verify_document(document, content, altered)
