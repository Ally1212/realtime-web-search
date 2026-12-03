import copy
import unittest
from unittest.mock import Mock, patch

from realtime.middle_keyword import KeywordTask, KeywordTaskError, build_message, scan
from realtime.middle_keyword_sources import SourceScanner
from realtime.middle_maps_keyword import review_feed
from tests.test_middle_keyword import Fixture, runtime, task


def maps_task(**options):
    value = task('maps-reviews', region='SG', source_options=dict(city='Singapore', **options))
    value['source_platform'] = 'google_maps'
    return value


def observation():
    reviews = [dict(review_id='review-one', published_at='2026-11-30T05:37:45Z', Description='Actual review'),
               dict(review_id='outside', published_at='2026-11-30T05:37:51Z')]
    return dict(coverage=dict(provider_timed_out=False, truncated=False, coverage_complete=True),
                places=[dict(data_id='place-one', name='Cafe', google_maps_uri='https://www.google.com/maps?cid=1',
                             source_fields=dict(review_count=2, user_reviews=reviews, user_reviews_extended=[]))])


class MapsKeywordTests(unittest.TestCase):
    def test_customer_subscription_options_preserve_maps_scope(self):
        legacy = maps_task(radius_m=250, max_places=5)
        customer = copy.deepcopy(legacy)
        customer['payload']['options'] = customer['payload'].pop('source_options')
        self.assertEqual(KeywordTask.parse(customer), KeywordTask.parse(legacy))
        customer['payload']['options']['radius_m'] = 500
        self.assertNotEqual(KeywordTask.parse(customer).scope, KeywordTask.parse(legacy).scope)

    def test_maps_rejects_conflicting_or_malformed_subscription_options(self):
        value = maps_task()
        value['payload']['options'] = {'city': 'Singapore'}
        self.assertEqual(KeywordTask.parse(value).source_options['city'], 'Singapore')
        for options in ({'city': 'London'}, {'city': 'Singapore', 'radius_m': 500}, None, []):
            value['payload']['options'] = options
            with self.subTest(options=options), self.assertRaisesRegex(KeywordTaskError, 'invalid_maps_keyword_options'):
                KeywordTask.parse(value)

    def test_parameters_are_validated_and_location_changes_continuation_scope(self):
        first = KeywordTask.parse(maps_task())
        second = maps_task()
        second['payload']['source_options']['city'] = 'London'
        self.assertNotEqual(first.scope, KeywordTask.parse(second).scope)
        terms = maps_task()
        terms['payload']['keywords'] = ['other']
        reordered = copy.deepcopy(terms)
        reordered['payload']['keyword'] = 'other'
        reordered['payload']['keywords'] = ['fixtures']
        self.assertEqual(KeywordTask.parse(terms).scope, KeywordTask.parse(reordered).scope)
        for options in ({}, {'city': '   '}, {'location': {'lat': True, 'lng': 0}}, {'unrecognized': 1}):
            invalid = maps_task()
            invalid['payload']['source_options'] = options
            with self.subTest(options=options), self.assertRaises(KeywordTaskError):
                KeywordTask.parse(invalid)

    def test_review_identity_and_publication_reuse_existing_window_filter(self):
        spec = KeywordTask.parse(maps_task())
        feed = review_feed(observation(), spec.terms[0])
        found = scan(spec, lambda *args: feed, lambda: None, set())
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0]['date'], '2026-11-30T05:37:45Z')
        self.assertEqual(found[0]['content_type'], 'review')
        self.assertEqual(scan(spec, lambda *args: feed, lambda: None, {found[0]['identity']}), [])

    def test_maps_uses_provider_locales_independently_of_news_feeds(self):
        for region, language, expected in (
            ('JP', 'en', 'en'), ('DE', None, 'en'), ('BR', 'en', 'en'),
            ('HK', None, 'zh'), ('SG', 'zh-cn', 'zh'),
        ):
            value = maps_task()
            value['payload'].update(region=region, language=language)
            with self.subTest(region=region, language=language):
                spec = KeywordTask.parse(value)
                self.assertEqual(spec.source_options['region'], region)
                self.assertEqual(spec.source_options['language'], expected)
        for region, language in (('JP', 'ja'), ('XX', 'en'), ('SG', True)):
            value = maps_task()
            value['payload'].update(region=region, language=language)
            with self.subTest(region=region, language=language), self.assertRaises(KeywordTaskError):
                KeywordTask.parse(value)

    def test_review_payload_hash_ignores_later_place_counts_and_relative_labels(self):
        spec = KeywordTask.parse(maps_task())
        first = observation()
        second = copy.deepcopy(first)
        original = first['places'][0]['source_fields']
        updated = second['places'][0]['source_fields']
        original['user_reviews'][0].update(When='two days ago', ProfilePicture='old-picture')
        updated['user_reviews'][0].update(When='three days ago', ProfilePicture='new-picture')
        updated['user_reviews'].append(dict(review_id='new-review', published_at='2026-11-30T05:38:45Z'))
        updated['review_count'] = 3
        messages = []
        for result in (first, second):
            feed = review_feed(result, spec.terms[0])
            selected = scan(spec, lambda *args: feed, lambda: None, set())
            messages.append(build_message(selected[0], spec, 'validation_raw', 'fixture'))
        self.assertEqual(messages[0]['source']['source_record_key'], messages[1]['source']['source_record_key'])
        self.assertEqual(messages[0]['source']['payload_hash'], messages[1]['source']['payload_hash'])
        self.assertNotIn('ProfilePicture', str(messages[1]))

    def test_partial_review_samples_and_unknown_dates_never_confirm_a_window(self):
        original = observation()
        partial = copy.deepcopy(original)
        partial['places'][0]['source_fields']['review_count'] = 22
        unknown = copy.deepcopy(original)
        unknown['places'][0]['source_fields']['user_reviews'][0].pop('published_at')
        missing_id = copy.deepcopy(original)
        missing_id['places'][0]['source_fields']['user_reviews'][0].pop('review_id')
        truncated = copy.deepcopy(original)
        truncated['coverage']['truncated'] = True
        timed_out = copy.deepcopy(original)
        timed_out['coverage']['provider_timed_out'] = True
        unconfirmed = copy.deepcopy(original)
        unconfirmed['coverage']['coverage_complete'] = False
        for value in (partial, unknown, missing_id, truncated, timed_out, unconfirmed):
            with self.subTest(value=value), self.assertRaises(KeywordTaskError):
                review_feed(value, 'fixtures')

    def test_confirmed_search_with_all_places_outside_radius_is_empty(self):
        result = observation()
        result['places'] = []
        result['coverage'].update(provider_occurrence_count=2, out_of_radius_occurrence_count=2)
        self.assertEqual(review_feed(result, 'fixtures')['news_results'], [])

    def test_existing_runner_completes_explicit_zero_reviews_but_refuses_unverified_counts(self):
        for evidence in (True, False, None, 'true'):
            incoming = maps_task()
            platform = Fixture([incoming])
            platform.platform = 'google_maps'
            result = observation()
            place = result['places'][0]
            place['source_fields'] = dict(review_count=0, user_reviews=[], user_reviews_extended=[])
            if evidence is not None:
                place['source_fields']['review_count_explicit_zero'] = evidence
            with self.subTest(evidence=evidence), runtime(platform) as (runner, _, __):
                runner.fetch = SourceScanner('google_maps', Mock())
                with patch('realtime.maps_provider.search_reviews', return_value=result):
                    runner.tick()
                self.assertEqual(platform.submissions, [])
                if evidence is True:
                    completed = platform.completed['maps-reviews']
                    self.assertEqual(completed['collected_count'], 0)
                    self.assertEqual(completed['checkpoint']['high_watermark'], incoming['payload']['until'])
                    proof = completed['result']['maps_review_coverage']['fixtures']['places'][0]
                    self.assertIs(proof['review_count_explicit_zero'], True)
                else:
                    self.assertEqual(platform.completed, {})
                    self.assertEqual(platform.failures['maps-reviews']['message'], 'google_maps_review_count_unknown')

    def test_explicit_zero_with_reviews_still_fails_coverage(self):
        result = observation()
        result['places'][0]['source_fields'].update(review_count=0, review_count_explicit_zero=True)
        with self.assertRaisesRegex(KeywordTaskError, 'google_maps_reviews_unconfirmed'):
            review_feed(result, 'fixtures')

    def test_source_calls_existing_provider_and_saves_safe_coverage(self):
        spec = KeywordTask.parse(maps_task())
        state = {}
        save = Mock()
        with patch('realtime.maps_provider.search_reviews', return_value=observation()) as provider:
            found = SourceScanner('google_maps', Mock()).scan(spec, lambda: None, set(), state, save)
        provider.assert_called_once_with(dict(spec.source_options, query='fixtures'))
        self.assertEqual(len(found), 1)
        self.assertEqual(state['maps_coverage']['fixtures']['places'][0]['primary_count'], 2)
        self.assertNotIn('user_reviews', str(state))
        save.assert_called_once_with(state)

    def test_existing_runner_delivers_reviews_and_incomplete_scan_reports_failure_without_watermark(self):
        for complete in (True, False):
            platform = Fixture([maps_task()])
            platform.platform = 'google_maps'
            result = observation()
            result['coverage']['coverage_complete'] = complete
            with self.subTest(complete=complete), runtime(platform) as (runner, _, __):
                runner.fetch = SourceScanner('google_maps', Mock())
                with patch('realtime.maps_provider.search_reviews', return_value=result):
                    runner.tick()
                if complete:
                    self.assertEqual(platform.completed['maps-reviews']['ingested_count'], 1)
                    proof = platform.completed['maps-reviews']['result']['maps_review_coverage']['fixtures']
                    self.assertTrue(proof['coverage']['coverage_complete'])
                    message = platform.submissions[0]
                    self.assertEqual(message['content']['content_type'], 'review')
                    self.assertEqual(message['content']['body_text'], 'Actual review')
                    self.assertEqual(message['content']['body_format'], 'plain')
                    self.assertIn('body', message['provided_capabilities'])
                    self.assertEqual(message['source']['collection_task_id'], 'maps-reviews')
                    next_task = maps_task()
                    next_task['id'] = 'maps-reviews-next'
                    next_task['payload'].update(since='2026-11-30T05:36:50.708314394Z',
                                                until='2026-11-30T05:39:00Z')
                    platform.tasks.append(next_task)
                    with patch('realtime.maps_provider.search_reviews', return_value=result):
                        runner.tick()
                    self.assertEqual(platform.completed['maps-reviews-next']['duplicate_count'], 1)
                    self.assertEqual(platform.completed['maps-reviews-next']['ingested_count'], 1)
                    self.assertEqual(len(platform.documents), 2)
                    self.assertNotIn('body_text', platform.submissions[-1]['content'])
                    self.assertNotIn('body', platform.submissions[-1]['provided_capabilities'])
                else:
                    self.assertEqual(platform.completed, {})
                    self.assertEqual(platform.submissions, [])
                    self.assertEqual(platform.failures['maps-reviews']['message'], 'google_maps_places_unconfirmed')
                    proof = platform.failures['maps-reviews']['result']['maps_review_coverage']['fixtures']
                    self.assertFalse(proof['coverage']['coverage_complete'])
                    self.assertEqual(proof['places'][0]['primary_count'], 2)
                    self.assertNotIn('user_reviews', str(proof))
