import copy
import unittest
from unittest.mock import Mock, patch

import requests

from realtime.middle_keyword_sources import SourceScanner
from realtime.product import ProductError
from tests.test_middle_keyword import Fixture, runtime
from tests.test_middle_maps_keyword import maps_task, observation


class MapsVisibleCompletionTests(unittest.TestCase):
    def run_maps(self, result, *, enabled=True, incoming=None, timeout=5, pending=False):
        incoming = incoming or maps_task()
        provider = Fixture([incoming])
        provider.platform = 'google_maps'
        provider.keep_pending = pending
        policy = 'visible_results' if enabled else 'strict'
        with runtime(provider, timeout=timeout) as (runner, _, __):
            runner.fetch = SourceScanner('google_maps', Mock())
            with patch('realtime.maps_provider.config', return_value=dict(keyword_completion_policy=policy)), \
                    patch('realtime.maps_provider.search_reviews', return_value=result):
                runner.tick()
            state = copy.deepcopy(runner.journal.get(incoming['id']))
        return incoming, provider, state

    def test_visible_reviews_complete_with_warning_and_frozen_watermark(self):
        result = observation()
        result['places'][0]['source_fields']['review_count'] = 3
        incoming, provider, state = self.run_maps(result)
        self.assertIn(incoming['id'], provider.completed)
        self.assertNotIn(incoming['id'], provider.failures)
        completion = provider.completed[incoming['id']]
        self.assertEqual(completion['checkpoint']['high_watermark'], incoming['payload']['since'])
        self.assertEqual(completion['checkpoint']['cursor'], '')
        self.assertNotEqual(completion['checkpoint']['high_watermark'], incoming['payload']['until'])
        self.assertTrue(completion['result']['partial'])
        self.assertEqual(completion['result']['delivery_status'], 'partial')
        self.assertEqual(completion['result']['completion_scope'], 'visible_results')
        self.assertFalse(completion['result']['scope_complete'])
        self.assertFalse(completion['result']['checkpoint_advanced'])
        self.assertEqual(completion['result']['coverage_warnings'], ['google_maps_reviews_unconfirmed'])
        self.assertEqual(completion['ingested_count'], 1)
        self.assertEqual(len(completion['result']['document_versions']), 1)
        self.assertIn('覆盖', completion['message'])
        self.assertEqual(state['maps_completion_policy'], 'visible_results')

    def test_limited_place_scope_is_partial_completion_not_full_scope(self):
        result = observation()
        result['coverage'].update(coverage_complete=False, provider_limited_view=True,
                                  coverage_status='provider_limited_view')
        incoming, provider, _ = self.run_maps(result)
        self.assertIn(incoming['id'], provider.completed)
        completion = provider.completed[incoming['id']]
        self.assertFalse(completion['result']['scope_complete'])
        self.assertEqual(completion['result']['coverage_warnings'], ['google_maps_places_unconfirmed'])
        self.assertFalse(completion['result']['maps_review_coverage']['fixtures']['coverage']['coverage_complete'])

    def test_strict_policy_still_rejects_incomplete_coverage(self):
        result = observation()
        result['places'][0]['source_fields']['review_count'] = 3
        incoming, provider, state = self.run_maps(result, enabled=False)
        self.assertNotIn(incoming['id'], provider.completed)
        self.assertEqual(provider.failures[incoming['id']]['message'], 'google_maps_reviews_unconfirmed')
        self.assertNotIn('checkpoint', state)

    def test_no_deliverable_results_remains_a_failure(self):
        result = observation()
        result.update(places=[])
        result['coverage'].update(coverage_complete=False)
        incoming, provider, state = self.run_maps(result)
        self.assertNotIn(incoming['id'], provider.completed)
        self.assertFalse(provider.failures[incoming['id']]['result']['partial'])
        self.assertNotIn('checkpoint', state)

    def test_visible_past_reviews_with_no_new_review_complete_an_empty_partial_window(self):
        result = observation()
        result['places'][0]['source_fields']['review_count'] = 3
        for review in result['places'][0]['source_fields']['user_reviews']:
            review['published_at'] = '2026-11-30T05:35:00Z'
        incoming, provider, _ = self.run_maps(result)
        self.assertIn(incoming['id'], provider.completed)
        completion = provider.completed[incoming['id']]
        self.assertEqual(completion['collected_count'], 0)
        self.assertEqual(completion['result']['document_versions'], [])
        self.assertTrue(completion['result']['partial'])
        self.assertFalse(completion['result']['scope_complete'])
        self.assertEqual(completion['checkpoint']['high_watermark'], incoming['payload']['since'])
        self.assertEqual(provider.submissions, [])

    def test_only_future_reviews_do_not_prove_a_valid_empty_visible_window(self):
        result = observation()
        result['places'][0]['source_fields']['review_count'] = 3
        for review in result['places'][0]['source_fields']['user_reviews']:
            review['published_at'] = '2026-11-30T06:00:00Z'
        incoming, provider, state = self.run_maps(result)
        self.assertNotIn(incoming['id'], provider.completed)
        self.assertIn(incoming['id'], provider.failures)
        self.assertNotIn('checkpoint', state)

    def test_unconfirmed_ingest_is_never_partial_completion(self):
        result = observation()
        result['places'][0]['source_fields']['review_count'] = 3
        incoming, provider, state = self.run_maps(result, timeout=0.01, pending=True)
        self.assertNotIn(incoming['id'], provider.completed)
        self.assertEqual(provider.failures[incoming['id']]['message'], 'keyword_ingest_unconfirmed')
        self.assertNotIn('checkpoint', state)

    def test_actual_source_failure_is_not_hidden_by_another_terms_coverage_warning(self):
        for code in ('maps_upstream_failed', 'maps_timeout'):
            incoming = maps_task()
            incoming['payload']['keywords'] = ['unavailable']
            provider = Fixture([incoming])
            provider.platform = 'google_maps'
            result = observation()
            result['coverage'].update(coverage_complete=False)
            with self.subTest(code=code), runtime(provider) as (runner, _, __):
                runner.fetch = SourceScanner('google_maps', Mock())
                with patch('realtime.maps_provider.config', return_value=dict(keyword_completion_policy='visible_results')), \
                        patch('realtime.maps_provider.search_reviews', side_effect=[result, ProductError(code, 'failed', 502)]):
                    runner.tick()
                self.assertNotIn(incoming['id'], provider.completed)
                self.assertIn(incoming['id'], provider.failures)
                self.assertNotIn('checkpoint', runner.journal.get(incoming['id']))

    def test_completion_timeout_resumes_saved_completion_without_recollection(self):
        incoming = maps_task()
        provider = Fixture([incoming])
        provider.platform = 'google_maps'
        result = observation()
        result['places'][0]['source_fields']['review_count'] = 3
        with runtime(provider) as (runner, _, __):
            runner.fetch = SourceScanner('google_maps', Mock())
            original = runner.client.task_post
            failed_once = False

            def uncertain_complete(task_id, action, payload=None):
                nonlocal failed_once
                if action == 'complete' and not failed_once:
                    failed_once = True
                    raise requests.Timeout('uncertain completion')
                return original(task_id, action, payload)

            runner.client.task_post = uncertain_complete
            with patch('realtime.maps_provider.config', return_value=dict(keyword_completion_policy='visible_results')), \
                    patch('realtime.maps_provider.search_reviews', return_value=result) as source:
                with self.assertRaises(requests.Timeout):
                    runner.tick()
                saved = runner.journal.get(incoming['id'])
                self.assertIn('completion', saved)
                runner.tick()
                source.assert_called_once()
            self.assertEqual(len(provider.submissions), 1)
            self.assertTrue(provider.completed[incoming['id']]['result']['partial'])

    def test_full_coverage_still_completes_with_full_watermark(self):
        incoming, provider, _ = self.run_maps(observation())
        completion = provider.completed[incoming['id']]
        self.assertFalse(completion['result']['partial'])
        self.assertEqual(completion['checkpoint']['high_watermark'], incoming['payload']['until'])

    def test_policy_is_pinned_and_existing_strict_task_is_not_reinterpreted(self):
        incoming = maps_task()
        provider = Fixture([incoming])
        provider.platform = 'google_maps'
        result = observation()
        result['places'][0]['source_fields']['review_count'] = 3
        with runtime(provider) as (runner, _, __):
            runner.fetch = SourceScanner('google_maps', Mock())
            with patch('realtime.maps_provider.config', return_value=dict(keyword_completion_policy='strict')), \
                    patch('realtime.maps_provider.search_reviews', return_value=result):
                runner.tick()
            provider.tasks.append(incoming)
            with patch('realtime.maps_provider.config', return_value=dict(keyword_completion_policy='visible_results')), \
                    patch('realtime.maps_provider.search_reviews', return_value=result):
                runner.tick()
            self.assertNotIn(incoming['id'], provider.completed)
            self.assertEqual(runner.journal.get(incoming['id'])['maps_completion_policy'], 'strict')

    def test_coverage_warning_with_only_duplicate_receipts_is_deliverable(self):
        incoming = maps_task()
        provider = Fixture([incoming])
        provider.platform = 'google_maps'
        result = observation()
        result['places'][0]['source_fields']['review_count'] = 3
        with runtime(provider) as (runner, _, __):
            runner.fetch = SourceScanner('google_maps', Mock())
            original = provider.route

            def duplicate_receipts(path, body, authorization):
                response = original(path, body, authorization)
                if path == '/v1/ingest/receipts':
                    for receipt in response[1]['receipts']:
                        if receipt['status'] == 'accepted':
                            receipt['status'] = 'duplicate'
                return response

            provider.route = duplicate_receipts
            with patch('realtime.maps_provider.config', return_value=dict(keyword_completion_policy='visible_results')), \
                    patch('realtime.maps_provider.search_reviews', return_value=result):
                runner.tick()
            completion = provider.completed[incoming['id']]
            self.assertEqual(completion['ingested_count'], 0)
            self.assertEqual(completion['duplicate_count'], 1)
            self.assertTrue(completion['result']['partial'])


if __name__ == '__main__':
    unittest.main()
