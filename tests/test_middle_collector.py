from dataclasses import replace
from datetime import datetime, timezone
import unittest
from unittest.mock import Mock, patch
from realtime.config import Config
from realtime.middle_collector import image_conditions, live_payload, live_deadline
from realtime.middle_ingest import task_spec

class MiddleCollectorTests(unittest.TestCase):
    def payload(self):
        return dict(query='battery',region='US',language='en',max_items=3,
                    live_query_id='lq_abc123',resource_kind='content',url='',external_id='',
                    deadline_at='2099-12-03T13:30:00Z')

    def test_real_live_contract_maps_to_bounded_web_without_losing_task_type(self):
        c=replace(Config(),whale_dataset_id='social_media_raw',whale_source_platform='google_search',
                  whale_supported_task_types=('keyword_search','live_query'))
        task=dict(dataset_id='social_media_raw',source_platform='google_search',task_type='live_query',
                  required_capabilities=['identity','title'],payload=self.payload())
        s=task_spec(task,c)
        self.assertEqual(s['sources'],['google_web'])
        self.assertEqual(s['task_type'],'live_query')
        self.assertEqual(s['max_items'],3)
        self.assertEqual(s['google_pages'],11)
        self.assertEqual(s['options']['web_region'],'US')
        self.assertEqual(task['payload'],self.payload())

    def test_wrong_resource_and_unknown_fields_reject_before_collection(self):
        for change in ({'resource_kind':'user'},{'url':'https://example.com'},{'external_id':'id'},
                       {'max_items':True},{'max_items':101},{'live_query_id':'../id'},{'extra':1}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                live_payload({**self.payload(),**change})

    def test_claim_deadline_is_accepted_for_each_search_source_without_becoming_search_options(self):
        payload = {**self.payload(), 'deadline_at': '2026-12-03T13:30:09.534287Z'}
        for source in ('google_web', 'google_news', 'google_trends', 'google_images'):
            with self.subTest(source=source):
                candidate = dict(payload, conditions=image_conditions()) if source == 'google_images' else payload
                self.assertEqual(live_payload(candidate, source=source)['max_items'], 3)
        self.assertEqual(live_deadline(payload), datetime(2026, 12, 3, 13, 30, 9, 534287, timezone.utc))
        self.assertEqual(live_deadline({'deadline_at': '2026-12-03T19:00:09.534287+05:30'}),
                         datetime(2026, 12, 3, 13, 30, 9, 534287, timezone.utc))

    def test_invalid_claim_deadline_is_rejected_not_silently_ignored(self):
        for value in (None, True, 123, '', '2026-12-03', '2026-12-03T13:30:00', 'not-a-date',
                      '2026-12-03T13:30:00+00:60', '2026-12-03T13:30:00-01:75',
                      '2026-12-03T13:30:00+24:00'):
            with self.subTest(value=value), self.assertRaises(ValueError):
                live_payload({**self.payload(), 'deadline_at': value})

    def test_claim_deadline_is_authoritative_without_consumer_lookup(self):
        from realtime.middle_direct import DirectTasks
        runner = object.__new__(DirectTasks)
        payload = {**self.payload(), 'deadline_at': '2026-12-03T13:30:00Z'}
        state = {'task': {'id': 'ctask_deadline', 'payload': payload}}
        now = datetime(2026, 12, 3, 13, 29, tzinfo=timezone.utc).timestamp()
        with patch('realtime.middle_direct.time.time', return_value=now):
            runner.deadline_lookup = Mock(return_value=datetime(2026, 12, 3, 13, 31, tzinfo=timezone.utc))
            self.assertEqual(runner.web_deadline(state), now + 60)
            runner.deadline_lookup = Mock(return_value=datetime(2026, 12, 3, 13, 29, 30, tzinfo=timezone.utc))
            self.assertEqual(runner.web_deadline(state), now + 60)
            runner.deadline_lookup.assert_not_called()
            runner.deadline_lookup = None
            self.assertEqual(runner.web_deadline(state), now + 60)

    def test_expired_maps_claim_never_starts_a_provider_request(self):
        from realtime.middle_direct import DirectTasks
        runner = object.__new__(DirectTasks)
        runner.platform = 'google_maps'
        runner.deadline_lookup = None
        runner.search = Mock()
        runner.save = Mock()
        state = dict(task={'id': 'ctask_expired', 'payload': {
            **self.payload(), 'deadline_at': '2026-12-03T13:30:00Z'}},
            resolved_parameters={'location': {'lat': 1, 'lng': 2}, 'max_places': 3})
        now = datetime(2026, 12, 3, 13, 31, tzinfo=timezone.utc).timestamp()
        with patch('realtime.middle_direct.time.time', return_value=now), \
                self.assertRaisesRegex(ValueError, '截止时间'):
            runner.collect(state)
        runner.search.assert_not_called()
        self.assertNotIn('collection_started', state)

    def test_type_must_be_explicitly_enabled_in_collector_configuration(self):
        c=replace(Config(),whale_dataset_id='social_media_raw',whale_source_platform='google_search',
                  whale_supported_task_types=('keyword_search',))
        with self.assertRaises(ValueError):
            task_spec(dict(dataset_id='social_media_raw',source_platform='google_search',
                           task_type='live_query',payload=self.payload()),c)

    def test_feed_native_options_preserve_requested_region_and_language(self):
        for platform, region, language, expected in (('google_news', 'GB', 'en', {'news_locale': 'GB:en'}),
                                                    ('google_news', 'HK', 'zh', {'news_locale': 'HK:zh-Hant'}),
                                                    ('google_trends', 'SG', 'en', {'trends_geo': 'SG'})):
            c = replace(Config(), whale_source_platform=platform, whale_supported_task_types=('live_query',))
            task = dict(dataset_id=c.whale_dataset_id, source_platform=platform, task_type='live_query',
                        payload={**self.payload(), 'region': region, 'language': language})
            if platform == 'google_trends':
                from realtime.middle_collector import trends_conditions
                task['payload']['conditions'] = trends_conditions()
            spec = task_spec(task, c)
            for key, value in expected.items():
                self.assertEqual(spec['options'][key], value)
            self.assertEqual(spec['google_pages'], 1)
