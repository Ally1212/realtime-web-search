from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import json
import unittest
from unittest.mock import MagicMock, Mock, patch

from realtime.maps_provider import normalize
from realtime.middle_direct import DirectTasks
from realtime.middle_keyword import KeywordTask, KeywordTaskError, read_news
from realtime.middle_keyword_sources import SourceScanner
from realtime.middle_live_runtime import collection_coverage, collection_result
from realtime.product import ProductError
from scripts.keyword_monitor_acceptance import verify_round_deliveries
from tests.test_middle_keyword import Fixture, runtime, task


class CollectorRepairTests(unittest.TestCase):
    def test_filled_quantity_does_not_hide_uncollected_pages_after_restart(self):
        coverage = collection_coverage([
            dict(page=1, classification='results'), dict(page=2, classification='captcha'),
        ], 3, 11, 3)
        state = dict(web_partial=False, messages=[dict(content=dict(platform_payload=dict(
            record=dict(collection_coverage=coverage))))])
        result = collection_result(state, ['one', 'two', 'three'])
        self.assertTrue(result['partial'])
        self.assertTrue(coverage['quantity_fulfilled'])
        self.assertFalse(coverage['scope_complete'])
        self.assertIsNone(coverage['upstream_exhausted'])

    def test_all_configured_pages_does_not_claim_all_google_results(self):
        coverage = collection_coverage([dict(page=page, classification='results')
                                        for page in range(1, 12)], 3, 11, 3)
        self.assertTrue(coverage['scope_complete'])
        self.assertIsNone(coverage['upstream_exhausted'])
        self.assertEqual(coverage['scope_basis'], 'configured_page_budget')

    def test_shared_deadline_leaves_delivery_time_and_cannot_extend_on_reclaim(self):
        for source in ('google_news', 'google_trends'):
            runner = DirectTasks.__new__(DirectTasks)
            runner.save = Mock()
            runner.deadline_lookup = Mock(return_value=datetime.fromtimestamp(1180, timezone.utc))
            state = dict(task=dict(id='task', created_at='1970-01-01T00:16:40Z',
                                   payload=dict(live_query_id='query', deadline_at='1970-01-01T00:19:40Z')))
            with self.subTest(source=source), patch('realtime.middle_direct.time.time', return_value=1000):
                runner.shared_deadline(state, source, 300)
                self.assertEqual(state['live_hard_deadline_at'], 1180)
                self.assertEqual(state['collection_deadline_at'], 1155)
            runner.deadline_lookup.return_value = datetime.fromtimestamp(1400, timezone.utc)
            with patch('realtime.middle_direct.time.time', return_value=1100):
                runner.shared_deadline(state, source, 300)
            self.assertEqual(state['live_hard_deadline_at'], 1180)
            self.assertEqual(state['collection_deadline_at'], 1155)
            runner.deadline_lookup.assert_not_called()

    def test_unknown_deadline_is_not_replaced_by_a_creation_budget(self):
        runner = DirectTasks.__new__(DirectTasks)
        runner.save = Mock()
        runner.deadline_lookup = None
        state = dict(task=dict(id='task', created_at='1970-01-01T00:16:40Z',
                               payload=dict(live_query_id='query')))
        with patch('realtime.middle_direct.time.time', return_value=1100):
            with self.assertRaises(ProductError) as error:
                runner.shared_deadline(state, 'google_news', 300)
        self.assertEqual(error.exception.code, 'deadline_missing')
        runner.save.assert_not_called()

    def test_expired_news_delivery_never_uploads_or_completes(self):
        runner = DirectTasks.__new__(DirectTasks)
        runner.platform = 'google_news'
        runner.pulse, runner.save, runner.collector = Mock(), Mock(), Mock()
        state = dict(task=dict(id='task', payload=dict(deadline_at='1970-01-01T00:16:40Z')),
                     messages=[], live_hard_deadline_at=1000)
        with patch('realtime.middle_direct.time.time', return_value=1001):
            with self.assertRaises(ProductError) as error:
                runner.advance(state)
        self.assertEqual(error.exception.code, 'deadline_exceeded')
        runner.collector.post.assert_not_called()

    def test_missing_keyword_heartbeat_releases_both_runtime_transports(self):
        from realtime.middle_keyword_runtime import BoundClient, Client, LeaseLost, Settings

        for transport in ('standalone', 'shared'):
            failed = RuntimeError('HTTP 404')
            failed.status_code = 404
            if transport == 'standalone':
                client = Client(Settings('validation_raw', 'fixture'), session=Mock())
                client.post = Mock(side_effect=failed)
            else:
                client = BoundClient(Mock(post=Mock(side_effect=failed)), task('missing'))
            with self.subTest(transport=transport), self.assertRaises(LeaseLost):
                client.pulse('missing')

    def test_trends_source_refusal_is_not_reported_as_invalid_xml(self):
        session = MagicMock()
        session.get.return_value.__enter__.return_value.status_code = 429
        scanner = SourceScanner('google_trends', session)
        with self.assertRaisesRegex(KeywordTaskError, 'google_trends_rate_limited') as error:
            scanner.trends('fixtures', 'US:en')
        self.assertEqual(error.exception.http_status, 429)

    def test_all_delivered_documents_require_readback_not_just_one(self):
        rounds = dict(pairs=[['first', 'second']], tasks=[dict(id='first', source_platform='google_news',
            result=dict(document_ids=['one', 'two']))])
        with self.assertRaisesRegex(ValueError, 'fixed-version readback'):
            verify_round_deliveries(rounds, [dict(source_platform='google_news', document_id='one')])
        self.assertEqual(verify_round_deliveries(rounds, [dict(source_platform='google_news', document_id=identity)
                                                       for identity in ('one', 'two')]), ['one', 'two'])

    def test_readback_of_the_wrong_version_fails_even_when_document_matches(self):
        rounds = dict(pairs=[['first', 'second']], tasks=[dict(id='first', source_platform='google_news',
            result=dict(document_ids=['one'], document_versions=[dict(document_id='one', version_id='accepted')]))])
        with self.assertRaisesRegex(ValueError, 'fixed-version readback'):
            verify_round_deliveries(rounds, [dict(source_platform='google_news', document_id='one', version_id='other')])

    def test_maps_preserves_observed_identifiers_without_inventing_missing_ones(self):
        parameters = dict(location=dict(lat=1, lng=1), radius_m=1000, max_places=3)
        raw = dict(title='Cafe', data_id='provider-id', latitude=1, longitude=1)
        direct = 'https://www.google.com/maps/place/Cafe/data=!4m2!3m1!1sabc'
        found = normalize([dict(raw, place_id='ChIJ_observed_place_123', cid='12345', link=direct)], parameters)[0]
        self.assertEqual(found['place_id'], 'ChIJ_observed_place_123')
        self.assertEqual(found['google_maps_uri'], direct)
        self.assertEqual(found['source_identity']['cid'], '12345')
        fallback = normalize([raw], parameters)[0]
        self.assertIsNone(fallback['place_id'])
        self.assertEqual(fallback['maps_url_kind'], 'generated_search')
        self.assertEqual(fallback['source_identity']['basis'], 'provider_data_id')
        for invalid in ('https://google.com.evil.org/maps/place/x', 'https://user@www.google.com/maps/x',
                        'javascript:alert(1)', 'https://www.google.com/url?q=https://evil.org'):
            with self.subTest(invalid=invalid):
                found = normalize([dict(raw, link=invalid)], parameters)[0]
                self.assertEqual(found['maps_url_kind'], 'generated_search')

    def test_maps_can_verify_explicit_identity_in_the_provider_link(self):
        parameters = dict(location=dict(lat=1, lng=1), radius_m=1000, max_places=3)
        raw = dict(title='Cafe', data_id='provider-id', latitude=1, longitude=1)
        place_id = 'ChIJ_observed_place_123'
        by_place_id = 'https://www.google.com/maps/search/?api=1&query=Cafe&query_place_id=' + place_id
        by_cid = 'https://maps.google.com/maps?cid=123456'
        for url, field, identity in ((by_place_id, 'place_id', place_id), (by_cid, 'cid', '123456')):
            with self.subTest(field=field):
                place = normalize([dict(raw, link=url)], parameters)[0]
                self.assertEqual(place['google_maps_uri'], url)
                self.assertEqual(place['maps_url_kind'], 'provider_direct')
                self.assertEqual(place['source_identity'][field], identity)
        for url in (by_cid + '&cid=', by_cid.replace('maps.google.com', 'google.com.example.org'),
                    by_place_id.replace('api=1', 'api=0')):
            with self.subTest(url=url):
                place = normalize([dict(raw, link=url)], parameters)[0]
                self.assertEqual(place['maps_url_kind'], 'generated_search')
        conflict = normalize([dict(raw, cid='999', link=by_cid)], parameters)[0]
        self.assertEqual(conflict['maps_url_kind'], 'cid_lookup')
        self.assertEqual(conflict['source_identity']['cid'], '999')

    def test_maps_explicit_text_city_is_supported_but_not_guessed(self):
        value = task('maps', keyword='coffee in Seattle')
        value['source_platform'] = 'google_maps'
        spec = KeywordTask.parse(value)
        self.assertEqual(spec.source_options['city'], 'Seattle')
        value['payload']['keyword'] = 'coffee'
        with self.assertRaisesRegex(KeywordTaskError, 'maps_keyword_location_required'):
            KeywordTask.parse(value)

    def test_old_compressed_map_snapshots_still_validate_against_legacy_fields(self):
        from realtime.middle_maps_contract import query_snapshot, snapshot_message, snapshot_places

        parameters = dict(query='coffee', location=dict(lat=1, lng=1), radius_m=1000, max_places=3)
        raw = [dict(title='Cafe', data_id='provider-id', place_id='ChIJ_observed_place_123',
                    cid='12345', latitude=1, longitude=1, details='a' * 950_000)]
        old = normalize(raw, parameters, legacy_identity=True)
        self.assertIsNone(old[0]['place_id'])
        result = dict(places=old, raw_response=raw, provider='gosom', provider_version='fixture',
                      ordering='distance', response_hash=hashlib.sha256(
                          json.dumps(raw, ensure_ascii=False, sort_keys=True).encode()).hexdigest())
        job_id, task_id = '00000000-0000-4000-8000-000000000001', 'ctask_old'
        snapshot = query_snapshot(job_id=job_id, task_id=task_id, query_id='lq_old', parameters=parameters,
                                  result=result, observed_at='2026-12-03T00:00:00Z')
        payload = snapshot_message(job_id=job_id, task_id=task_id, payload=snapshot)['content']['platform_payload']
        self.assertEqual(payload['schema_version'], 'searchflow-maps-query-3')
        self.assertEqual(snapshot_places(payload), old)

    def test_map_snapshots_captured_before_url_identity_still_round_trip(self):
        from realtime.middle_maps_contract import query_snapshot, snapshot_message, snapshot_places

        parameters = dict(query='coffee', location=dict(lat=1, lng=1), radius_m=1000, max_places=3)
        raw = [dict(title='Cafe', data_id='provider-id', link='https://maps.google.com/maps?cid=123456',
                    latitude=1, longitude=1, details='a' * 950_000)]
        old = normalize(raw, parameters, identity_from_url=False)
        self.assertEqual(old[0]['maps_url_kind'], 'generated_search')
        job_id, task_id = '00000000-0000-4000-8000-000000000001', 'ctask_old'
        response_hash = hashlib.sha256(json.dumps(raw, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
        for places in (old, normalize(raw, parameters)):
            with self.subTest(url_kind=places[0]['maps_url_kind']):
                result = dict(places=places, raw_response=raw, provider='gosom', provider_version='fixture',
                              ordering='distance', response_hash=response_hash)
                snapshot = query_snapshot(job_id=job_id, task_id=task_id, query_id='lq_old', parameters=parameters,
                                          result=result, observed_at='2026-12-03T00:00:00Z')
                payload = snapshot_message(job_id=job_id, task_id=task_id, payload=snapshot)['content']['platform_payload']
                self.assertEqual(payload['schema_version'], 'searchflow-maps-query-3')
                self.assertEqual(snapshot_places(payload), places)

    def test_trends_snapshot_cannot_mark_unobserved_historical_window_complete(self):
        value = task('trends-empty')
        value['source_platform'] = 'google_trends'
        fixture = Fixture([value])
        fixture.platform = 'google_trends'
        with runtime(fixture) as (runner, _, __):
            scanner = SourceScanner('google_trends', Mock())
            scanner.trends = Mock(return_value=dict(news_results=[], feed_parse_issues=[]))
            runner.fetch = scanner
            runner.tick()
            self.assertEqual(fixture.completed, {})
            self.assertEqual(fixture.failures['trends-empty']['message'], 'google_trends_window_coverage_unconfirmed')
            self.assertNotIn('checkpoint', fixture.failures['trends-empty'])

    def test_trends_keyword_curve_subscription_is_not_silently_a_hotlist(self):
        for field in ('options', 'source_options'):
            value = task('curve')
            value['source_platform'] = 'google_trends'
            value['payload'][field] = dict(trends_mode='keyword')
            with self.subTest(field=field), self.assertRaisesRegex(KeywordTaskError, 'unsupported_trends_keyword_mode'):
                KeywordTask.parse(value)

    def test_trends_rejects_invalid_mode_options_but_preserves_explicit_hotlist(self):
        for options, legacy in (([], {}), ({'unknown_option': True}, {}),
                                ({'trends_mode': 'regional_hotlist'}, {'trends_mode': 'keyword'})):
            value = task('trends-options', options=options, source_options=legacy)
            value['source_platform'] = 'google_trends'
            with self.subTest(options=options, legacy=legacy), \
                    self.assertRaisesRegex(KeywordTaskError, 'unsupported_trends_keyword_mode'):
                KeywordTask.parse(value)
        valid = task('trends-hotlist', options={'trends_mode': 'regional_hotlist'})
        valid['source_platform'] = 'google_trends'
        self.assertEqual(KeywordTask.parse(valid).platform, 'google_trends')

    def test_news_window_is_applied_before_cap_check_and_resume_reuses_saved_feed(self):
        scanner = SourceScanner('google_news', Mock())
        spec, state = KeywordTask.parse(task('news-window')), {}
        feed = dict(news_results=[dict(title='Found', link='https://example.org/found', date='2026-11-30T05:37:30Z')],
                    feed_parse_issues=[], feed_item_count=1)
        with patch('realtime.middle_keyword_sources.read_news', return_value=feed) as fetch:
            found = scanner.scan(spec, Mock(), set(), state, Mock())
            self.assertEqual(len(found), 1)
            self.assertIn('window', fetch.call_args.kwargs)
            scanner.scan(spec, Mock(), set(), deepcopy(state), Mock())
            self.assertEqual(fetch.call_count, 1)

    def test_news_saturated_day_still_fails_without_false_watermark(self):
        fixture = Fixture([task('news-cap')])
        with runtime(fixture) as (runner, _, __):
            runner.fetch = SourceScanner('google_news', Mock())
            with patch('realtime.middle_keyword_sources.read_news', side_effect=KeywordTaskError(
                    'google_news_feed_may_be_truncated', retry=True)) as fetch:
                runner.tick()
            self.assertEqual(fetch.call_count, 1)
        self.assertEqual(fixture.completed, {})
        failure = fixture.failures['news-cap']
        self.assertEqual(failure['message'], 'google_news_feed_may_be_truncated')
        self.assertNotIn('checkpoint', failure)
        self.assertFalse(failure['result']['news_coverage']['fixtures']['date_queries_complete'])

    def test_news_splits_saturated_window_and_delivers_confirmed_slice_without_watermark(self):
        incoming = task('news-split', since='2026-11-29T23:59:00Z', until='2026-11-30T00:05:00Z')
        fixture = Fixture([incoming])
        accepted = dict(title='Found', link='https://example.org/found', date='2026-11-29T23:59:30Z')
        cap = KeywordTaskError('google_news_feed_may_be_truncated', retry=True)
        feed = dict(news_results=[accepted], feed_parse_issues=[], feed_item_count=1)
        with runtime(fixture) as (runner, _, __):
            runner.fetch = SourceScanner('google_news', Mock())
            with patch('realtime.middle_keyword_sources.read_news', side_effect=[cap, feed, cap]) as fetch:
                runner.tick()
            self.assertEqual([call.kwargs['window'] for call in fetch.call_args_list], [
                ('2026-11-29', '2026-12-01'), ('2026-11-29', '2026-11-30'), ('2026-11-30', '2026-12-01')])
            self.assertNotIn('checkpoint', runner.journal.get(incoming['id']))
            self.assertEqual(len(fixture.submissions), 1)
            self.assertEqual(fixture.submissions[0]['content']['source_url'], accepted['link'])
            fixture.tasks.append(incoming)
            with patch('realtime.middle_keyword_sources.read_news', return_value=dict(
                    news_results=[], feed_parse_issues=[], feed_item_count=0)) as retry:
                runner.tick()
            retry.assert_called_once()
        self.assertEqual(len(fixture.submissions), 1)
        self.assertEqual(fixture.completed[incoming['id']]['checkpoint']['high_watermark'], incoming['payload']['until'])

    def test_news_transport_failure_keeps_confirmed_slice_and_resumes_only_unconfirmed_dates(self):
        incoming = task('news-transport', since='2026-11-29T23:59:00Z', until='2026-11-30T00:05:00Z')
        fixture = Fixture([incoming])
        accepted = dict(title='Found', link='https://example.org/found', date='2026-11-29T23:59:30Z')
        feed = dict(news_results=[accepted], feed_parse_issues=[], feed_item_count=1)
        cap = KeywordTaskError('google_news_feed_may_be_truncated', retry=True)
        transport = KeywordTaskError('google_news_transport_error', retry=True)
        clock = [1000.]

        def wait(seconds):
            clock[0] += seconds

        with runtime(fixture) as (runner, _, __):
            runner.fetch = SourceScanner('google_news', Mock(), wait=wait)
            with patch('realtime.middle_keyword_sources.time.time', side_effect=lambda: clock[0]), \
                    patch('realtime.middle_keyword_sources.time.monotonic', side_effect=lambda: clock[0]), \
                    patch('realtime.middle_keyword_sources.read_news',
                          side_effect=[cap, feed, transport, transport, transport]) as initial_fetch:
                runner.tick()
            self.assertEqual([call.kwargs['window'] for call in initial_fetch.call_args_list], [
                ('2026-11-29', '2026-12-01'), ('2026-11-29', '2026-11-30'), *[('2026-11-30', '2026-12-01')] * 3])
            self.assertEqual(len(fixture.submissions), 1)
            failure = fixture.failures[incoming['id']]
            self.assertEqual(failure['message'], 'google_news_transport_error')
            self.assertTrue(failure['retry'])
            self.assertNotIn('checkpoint', failure)
            self.assertEqual(failure['result']['news_coverage']['fixtures']['unconfirmed_windows'], [
                dict(since='2026-11-30', until='2026-12-01', reason='google_news_transport_error')])
            fixture.tasks.append(incoming)
            with patch('realtime.middle_keyword_sources.read_news', return_value=dict(
                    news_results=[], feed_parse_issues=[], feed_item_count=0)) as fetch:
                runner.tick()
            fetch.assert_called_once()
            self.assertEqual(fetch.call_args.kwargs['window'], ('2026-11-30', '2026-12-01'))
        self.assertEqual(len(fixture.submissions), 1)
        self.assertEqual(fixture.completed[incoming['id']]['checkpoint']['high_watermark'], incoming['payload']['until'])

    def test_news_reports_upstream_http_status_without_reading_error_page(self):
        session = MagicMock()
        for status, code, retry in ((403, 'google_news_http_error', False),
                                     (429, 'google_news_rate_limited', True),
                                     (503, 'google_news_http_error', True)):
            response = session.get.return_value.__enter__.return_value
            response.status_code = status
            with self.subTest(status=status), self.assertRaisesRegex(KeywordTaskError, code) as error:
                read_news(session, 'fixtures', 'US:en')
            self.assertEqual(error.exception.http_status, status)
            self.assertEqual(error.exception.retry, retry)
            response.iter_content.assert_not_called()

    def test_web_reuses_only_the_identical_wrapper_with_one_verified_destination(self):
        wrapper = 'https://www.google.com/goto?token=fixture'
        target = 'https://example.org/a'
        resolved = dict(observed_url=wrapper, target_url=target, link=target, resolution_status='resolved')
        unresolved = dict(observed_url=wrapper, target_url=None, link=None, resolution_status='unresolved')
        different = dict(unresolved, observed_url=wrapper + '-other')
        rows = {'first': [resolved], 'second': [dict(unresolved), different]}
        SourceScanner.reuse_wrapped_targets(rows)
        self.assertEqual(rows['second'][0]['target_url'], target)
        self.assertEqual(rows['second'][0]['resolution_status'], 'resolved_from_same_wrapper')
        self.assertIsNone(different['target_url'])
        conflicting = dict(resolved, target_url='https://example.org/other')
        SourceScanner.reuse_wrapped_targets({'first': [resolved, conflicting, unresolved]})
        self.assertIsNone(unresolved['target_url'])
