import copy
import csv
import io
import json
import os
from hashlib import sha256
from pathlib import Path
from uuid import uuid4
import unittest
from unittest.mock import Mock, patch
import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo
from realtime.maps_provider import prepare, normalize, VERSION
from realtime.maps_export import content
from realtime.google_local_jobs import LocalJobStore, parameters
from tests.maps_job_fixture import process_pending
from realtime.product import ProductStore, ProductError
from realtime.campaign_store import CampaignStore
from realtime.config import Config
from realtime.serp_console import ConsoleStore


def result():
    raw=[dict(title='Cafe',address='address',data_id='id:1',latitude=1.29,longtitude=103.85,review_rating=4.5,review_count=10,phone='+123',web_site='https://example.com',categories=['Cafe'],open_hours={'Monday':['9–5']})]
    p=prepare(parameters(dict(query='coffee',city='Singapore',region='SG')))
    return dict(places=normalize(raw,p),provider='gosom',provider_version=VERSION,ordering='distance',middle_verified=False,notice='fixture',provider_request_id=None,response_hash='a'*64,field_mask='gosom-fast-v1',sku='self_hosted')


class MapsTests(unittest.TestCase):
    def test_limited_view_binary_is_pinned_to_review_mode(self):
        from tempfile import TemporaryDirectory
        from realtime import maps_provider

        with TemporaryDirectory() as folder:
            binary = Path(folder) / 'scraper'
            binary.write_bytes(b'limited-view-guard')
            with patch.object(maps_provider, 'LIMITED_VIEW_REVIEW_BINARY_SHA256',
                              sha256(b'limited-view-guard').hexdigest()):
                maps_provider._verify_binary(binary, reviews=True)
                with self.assertRaises(ProductError) as ordinary_error:
                    maps_provider._verify_binary(binary, reviews=False)
                self.assertEqual(ordinary_error.exception.code, 'maps_binary_mismatch')
                binary.write_bytes(b'changed')
                with self.assertRaises(ProductError) as changed_error:
                    maps_provider._verify_binary(binary, reviews=True)
                self.assertEqual(changed_error.exception.code, 'maps_binary_mismatch')

    def test_limited_source_notice_never_confirms_full_place_coverage(self):
        from tempfile import TemporaryDirectory
        from realtime import maps_provider

        seed = 'limited-map-seed'
        raw = [dict(input_id=seed, title=f'Cafe {index}', data_id=f'place-{index}',
                    latitude=1.29027, longitude=103.851959) for index in range(2)]
        for marker, verified in ((f'{seed} 2', True), (f'{seed} 3', True),
                                 ('other-seed 2', False), (f'{seed} unknown', False),
                                 (f'{seed} 1', False), (f'{seed} 501', False), ('', False)):
            def provider(arguments, *, stdout, **kwargs):
                Path(arguments[arguments.index('-results') + 1]).write_text(json.dumps(raw) + '\n')
                stdout.write(b'{"status":"success"}\n')
                stdout.write(f'SEARCHFLOW_MAPS_COVERAGE_V1 {seed} feed_end 2\n'.encode())
                stdout.write(f'SEARCHFLOW_MAPS_LIMITED_VIEW_V1 {marker}\n'.encode())
                return Mock(wait=Mock(return_value=0))

            with self.subTest(marker=marker), TemporaryDirectory() as folder:
                binary = Path(folder) / 'scraper'
                binary.write_bytes(b'fixture')
                settings = dict(enabled=True, binary=str(binary), review_binary=str(binary))
                with patch.object(maps_provider, 'config', return_value=settings), \
                        patch.object(maps_provider, 'REVIEW_BINARY_SHA256', sha256(b'fixture').hexdigest()), \
                        patch.object(maps_provider.subprocess, 'Popen', side_effect=provider):
                    result = maps_provider.search_reviews(parameters(dict(query='coffee', city='Singapore')))
                self.assertEqual(len(result['places']), 2)
                self.assertFalse(result['coverage']['coverage_complete'])
                self.assertNotIn('coverage_basis', result['coverage'])
                self.assertIs(result['coverage'].get('provider_limited_view'), True if verified else None)
                self.assertEqual(result['coverage']['coverage_status'],
                                 'provider_limited_view' if verified else 'not_independently_verified')

    def test_review_default_does_not_discard_places_already_returned_by_browser(self):
        from tempfile import TemporaryDirectory
        from realtime import maps_provider

        seed = 'bounded-review-seed'
        raw = [dict(input_id=seed, title=f'Cafe {index}', data_id=f'place-{index}',
                    latitude=1.29027, longitude=103.851959) for index in range(36)]
        for include_reviews, explicit_limit, expected_count in ((True, None, 36), (True, 21, 21), (False, None, 21)):
            def provider(args, *, stdout, **kwargs):
                Path(args[args.index('-results') + 1]).write_text(json.dumps(raw) + '\n')
                stdout.write(b'{"status":"success"}\n')
                stdout.write(f'SEARCHFLOW_MAPS_COVERAGE_V1 {seed} feed_end 36\n'.encode())
                return Mock(wait=Mock(return_value=0))

            with self.subTest(include_reviews=include_reviews, explicit_limit=explicit_limit), TemporaryDirectory() as folder:
                binary = Path(folder) / 'scraper'
                binary.write_bytes(b'fixture')
                inputs = dict(query='coffee', city='Singapore')
                if explicit_limit is not None:
                    inputs['max_places'] = explicit_limit
                settings = dict(enabled=True, binary=str(binary), review_binary=str(binary))
                with patch.object(maps_provider, 'config', return_value=settings), \
                        patch.object(maps_provider, 'BINARY_SHA256', sha256(b'fixture').hexdigest()), \
                        patch.object(maps_provider, 'REVIEW_BINARY_SHA256', sha256(b'fixture').hexdigest()), \
                        patch.object(maps_provider.subprocess, 'Popen', side_effect=provider) as start:
                    result = (maps_provider.search_reviews(parameters(inputs)) if include_reviews
                              else maps_provider.search(parameters(inputs)))
                self.assertEqual(len(result['places']), expected_count)
                self.assertEqual(result['coverage']['truncated'], expected_count < len(raw))
                self.assertEqual(result['coverage']['coverage_complete'], include_reviews and expected_count == len(raw))
                if include_reviews and explicit_limit is None:
                    arguments = start.call_args.args[0]
                    self.assertEqual(arguments[arguments.index('-depth') + 1], '4')

    def test_accepts_new_review_binary_only_in_review_mode(self):
        from tempfile import TemporaryDirectory
        from realtime import maps_provider

        params = parameters(dict(query='coffee', city='Singapore'))
        with TemporaryDirectory() as folder:
            binary = Path(folder) / 'scraper'
            binary.write_bytes(b'approved-review-release')
            checksum = sha256(binary.read_bytes()).hexdigest()
            settings = {'enabled': True, 'binary': str(binary), 'review_binary': str(binary)}
            with patch.object(maps_provider, 'config', return_value=settings), \
                 patch.object(maps_provider, 'EXPLICIT_ZERO_REVIEW_BINARY_SHA256', checksum), \
                 patch.object(maps_provider.subprocess, 'Popen', side_effect=AssertionError('execution reached')) as popen:
                with self.assertRaisesRegex(AssertionError, 'execution reached'):
                    maps_provider.search_reviews(params)
                with self.assertRaises(ProductError) as live_error:
                    maps_provider.search(params)
                self.assertEqual(live_error.exception.code, 'maps_binary_mismatch')
                binary.write_bytes(b'unapproved-review-release')
                with self.assertRaises(ProductError) as review_error:
                    maps_provider.search_reviews(params)
                self.assertEqual(review_error.exception.code, 'maps_binary_mismatch')
                popen.assert_called_once()

    def test_reviews_uses_writable_cache_view_without_mutating_preinstalled_browsers(self):
        from tempfile import TemporaryDirectory
        from realtime import maps_provider

        params = parameters(dict(query='coffee', city='Singapore'))
        row = dict(title='Cafe', data_id='place-one', latitude=1.29027, longitude=103.851959)

        def provider(args, *, stdout, env, **kwargs):
            view = Path(env['HOME']) / '.cache'
            self.assertTrue((view / 'ms-playwright-go').is_symlink())
            self.assertEqual((view / 'ms-playwright/chromium-1228').resolve(), (installed / 'ms-playwright/chromium-1228').resolve())
            self.assertFalse((view / 'ms-playwright/.links').exists())
            self.assertEqual(env['PLAYWRIGHT_SKIP_BROWSER_GC'], '1')
            (view / 'ms-playwright/.links').mkdir()
            Path(args[args.index('-results') + 1]).write_text(json.dumps([row]) + '\n')
            stdout.write(b'{"status":"success"}\n')
            return Mock(wait=Mock(return_value=0))

        with TemporaryDirectory() as folder:
            root = Path(folder)
            binary = root / 'scraper'
            binary.write_bytes(b'fixture')
            installed = root / 'installed'
            (installed / 'ms-playwright/chromium-1228').mkdir(parents=True)
            (installed / 'ms-playwright/.links').mkdir()
            (installed / 'ms-playwright-go').mkdir()
            with patch.object(maps_provider, 'config', return_value={
                'enabled': True, 'review_binary': str(binary), 'review_browser_cache': str(installed),
            }), patch.object(maps_provider, 'REVIEW_BINARY_SHA256', sha256(b'fixture').hexdigest()), \
                 patch.object(maps_provider.subprocess, 'Popen', side_effect=provider):
                self.assertEqual(len(maps_provider.search_reviews(params)['places']), 1)
            self.assertEqual(list((installed / 'ms-playwright/.links').iterdir()), [])

    def test_review_runtime_requires_an_executable_cached_driver(self):
        from tempfile import TemporaryDirectory
        from realtime import maps_provider

        with TemporaryDirectory() as folder:
            cache = Path(folder)
            scraper = cache / 'scraper'
            scraper.write_bytes(b'fixture')
            scraper.chmod(0o755)
            driver = cache / 'ms-playwright-go/1.61.1'
            (driver / 'package').mkdir(parents=True)
            (driver / 'package/cli.js').write_text('')
            (driver / 'node').write_text('')
            (cache / 'ms-playwright/chromium-1228').mkdir(parents=True)
            settings = dict(review_binary=str(scraper), review_browser_cache=folder)
            with patch.object(maps_provider, 'REVIEW_BINARY_SHA256', sha256(b'fixture').hexdigest()):
                with self.assertRaises(ProductError) as unavailable:
                    maps_provider.check_review_runtime(settings)
                self.assertEqual(unavailable.exception.code, 'maps_review_driver_unavailable')
                (driver / 'node').chmod(0o755)
                maps_provider.check_review_runtime(settings)

    def test_review_scan_requires_seed_bound_exhaustion_and_all_place_outputs(self):
        from tempfile import TemporaryDirectory
        from realtime import maps_provider

        params = parameters(dict(query='coffee', city='Singapore'))
        seed = '74042aae-d6d0-4440-8b52-bc76b652794c'
        marker = f'SEARCHFLOW_MAPS_COVERAGE_V1 {seed} feed_end 1\n'
        row = dict(input_id=seed, title='Cafe', data_id='place-one', latitude=1.29027, longitude=103.851959)
        cases = (
            (marker, row, True),
            ('', row, False),
            (marker.replace('end 1', 'end 2'), row, False),
            (marker, dict(row, input_id='another-seed'), False),
            (marker, dict(row, input_id='another-seed', id=seed), False),
            (marker + marker, row, False),
        )
        for proof, item, confirmed in cases:
            def provider(args, *, stdout, **kwargs):
                Path(args[args.index('-results') + 1]).write_text(json.dumps([item]) + '\n')
                stdout.write(b'{"status":"success"}\n')
                stdout.write(proof.encode())
                return Mock(wait=Mock(return_value=0))

            with self.subTest(proof=proof, item=item), TemporaryDirectory() as folder:
                binary = Path(folder) / 'scraper'
                binary.write_bytes(b'fixture')
                with patch.object(maps_provider, 'config', return_value={
                         'enabled': True, 'binary': '/unused', 'review_binary': str(binary)}), \
                        patch.object(maps_provider, 'REVIEW_BINARY_SHA256', sha256(b'fixture').hexdigest()), \
                        patch.object(maps_provider.subprocess, 'Popen', side_effect=provider):
                    result = maps_provider.search_reviews(params)
                self.assertIs(result['coverage']['coverage_complete'], confirmed)
                self.assertEqual(result['coverage'].get('coverage_basis'), 'feed_end' if confirmed else None)

    def test_duplicate_place_outputs_cannot_substitute_for_a_missing_place(self):
        from realtime.maps_provider import _review_coverage

        seed = '74042aae-d6d0-4440-8b52-bc76b652794c'
        marker = f'SEARCHFLOW_MAPS_COVERAGE_V1 {seed} feed_end 2\n'
        first = dict(input_id=seed, data_id='place-one')
        second = dict(input_id=seed, data_id='place-two')
        self.assertEqual(_review_coverage(marker, [first, second]), 'feed_end')
        self.assertIsNone(_review_coverage(marker, [first, dict(first)]))

    def test_review_scan_reuses_provider_without_fast_mode_and_does_not_accept_timeout(self):
        import hashlib
        import subprocess
        from tempfile import TemporaryDirectory
        from realtime import maps_provider

        params = parameters(dict(query='coffee', city='Singapore'))
        row = dict(title='Cafe', data_id='place-one', latitude=1.29027, longitude=103.851959)
        for timeout in (False, True):
            def provider(args, *, stdout, **kwargs):
                Path(args[args.index('-results') + 1]).write_text(json.dumps([row]) + '\n')
                stdout.write(b'{"status":"success"}\n')
                wait = Mock(return_value=0)
                if timeout:
                    wait.side_effect = [subprocess.TimeoutExpired(args, 360), 0]
                return Mock(wait=wait, pid=234)

            with self.subTest(timeout=timeout), TemporaryDirectory() as folder:
                binary = Path(folder) / 'scraper'
                binary.write_bytes(b'fixture')
                with patch.object(maps_provider, 'config', return_value={'enabled': True, 'binary': str(binary)}), \
                        patch.object(maps_provider, 'BINARY_SHA256', hashlib.sha256(b'fixture').hexdigest()), \
                        patch.object(maps_provider.subprocess, 'Popen', side_effect=provider) as start, \
                        patch.object(maps_provider.os, 'killpg'):
                    if timeout:
                        with self.assertRaises(ProductError) as caught:
                            maps_provider.search_reviews(params)
                        self.assertEqual(caught.exception.code, 'maps_timeout')
                    else:
                        self.assertEqual(len(maps_provider.search_reviews(params)['places']), 1)
                    self.assertIn('-extra-reviews', start.call_args.args[0])
                    self.assertNotIn('-fast-mode', start.call_args.args[0])

    def test_approved_review_scraper_timeout_returns_only_complete_places_as_unconfirmed(self):
        import subprocess
        from tempfile import TemporaryDirectory
        from realtime import maps_provider

        params = parameters(dict(query='coffee', city='Singapore'))
        seed = '74042aae-d6d0-4440-8b52-bc76b652794c'
        place = dict(input_id=seed, title='Cafe', data_id='place-one', latitude=1.29027, longitude=103.851959)

        def provider(args, *, stdout, **kwargs):
            Path(args[args.index('-results') + 1]).write_text(json.dumps(place) + '\n{"interrupted"')
            stdout.write(b'{"status":"success"}\n')
            stdout.write(f'SEARCHFLOW_MAPS_COVERAGE_V1 {seed} single_place 1\n'.encode())
            return Mock(pid=234, wait=Mock(side_effect=[subprocess.TimeoutExpired(args, 360), -9]))

        with TemporaryDirectory() as folder:
            binary = Path(folder) / 'scraper'
            binary.write_bytes(b'fixture')
            with patch.object(maps_provider, 'config', return_value={'enabled': True, 'review_binary': str(binary)}), \
                    patch.object(maps_provider, 'REVIEW_BINARY_SHA256', sha256(b'fixture').hexdigest()), \
                    patch.object(maps_provider.subprocess, 'Popen', side_effect=provider), \
                    patch.object(maps_provider.os, 'killpg'):
                result = maps_provider.search_reviews(params, keep_partial=True)
        self.assertEqual([row['data_id'] for row in result['places']], ['place-one'])
        self.assertTrue(result['coverage']['provider_timed_out'])
        self.assertFalse(result['coverage']['coverage_complete'])
        self.assertNotIn('coverage_basis', result['coverage'])

    def test_browser_scan_keeps_in_radius_places_when_upstream_returns_outside_rows(self):
        self.check_browser_result(partial_timeout=False)

    def test_browser_timeout_preserves_complete_rows_and_reports_shortfall(self):
        self.check_browser_result(partial_timeout=True)

    def test_unconfirmed_browser_timeout_still_fails(self):
        with self.assertRaises(ProductError) as caught:
            self.check_browser_result(partial_timeout=True, confirmed=False)
        self.assertEqual(caught.exception.code, 'maps_timeout')

    def test_deep_scan_reserves_delivery_time_and_uses_remaining_budget(self):
        from datetime import datetime, timedelta, timezone

        self.check_browser_result(partial_timeout=False,
                                  deadline_at=datetime.now(timezone.utc) + timedelta(seconds=480))

    def test_retry_only_confirmed_empty_output_with_time_to_deliver(self):
        from datetime import datetime, timedelta, timezone
        from realtime import maps_provider

        deadline = datetime.now(timezone.utc) + timedelta(minutes=10)
        short_deadline = datetime.now(timezone.utc) + timedelta(seconds=90)
        missing = ProductError('maps_no_verifiable_output', 'missing', 502)
        malformed = ProductError('maps_invalid_response', 'malformed', 502)
        for count, cutoff, failure, attempts in (
                (100, deadline, missing, 2), (100, deadline, malformed, 1),
                (100, short_deadline, missing, 1), (20, deadline, missing, 1)):
            with self.subTest(count=count, cutoff=cutoff, code=failure.code):
                with patch.object(maps_provider, '_search', side_effect=[failure, result()]) as scan:
                    if attempts == 2:
                        self.assertEqual(len(maps_provider.search({'max_places':count}, deadline_at=cutoff)['places']), 1)
                    else:
                        with self.assertRaises(ProductError):
                            maps_provider.search({'max_places':count}, deadline_at=cutoff)
                    self.assertEqual(scan.call_count, attempts)

    def check_browser_result(self, *, partial_timeout, confirmed=True, deadline_at=None):
        import hashlib
        import subprocess
        from tempfile import TemporaryDirectory
        from realtime import maps_provider

        center = {'lat': 47.6062, 'lng': -122.3321}
        p = parameters(dict(query='coffee', location=center, radius_m=1500, max_places=100))
        inside = dict(title='Inside', data_id='id:inside', latitude=47.6062, longitude=-122.3321)
        outside = dict(title='Outside', data_id='id:outside', latitude=47.6262, longitude=-122.3321)

        wait = Mock(return_value=0)

        def provider(args, *, stdout, **kwargs):
            response = json.dumps([inside, outside, inside]) + '\n'
            if partial_timeout:
                response += '{"truncated":'
            Path(args[args.index('-results') + 1]).write_text(response)
            if confirmed:
                stdout.write(b'{"status":"success"}\n')
            if partial_timeout:
                wait.side_effect = [subprocess.TimeoutExpired(args, 360), 0]
            return Mock(wait=wait, pid=234)

        with TemporaryDirectory() as folder:
            binary = Path(folder) / 'scraper'
            binary.write_bytes(b'fixture')
            with patch.object(maps_provider, 'config', return_value={'enabled': True, 'binary': str(binary)}), \
                 patch.object(maps_provider, 'BINARY_SHA256', hashlib.sha256(b'fixture').hexdigest()), \
                 patch.object(maps_provider.subprocess, 'Popen', side_effect=provider) as start, \
                 patch.object(maps_provider.os, 'killpg') as kill:
                observed = maps_provider.search(p, deadline_at=deadline_at)
        self.assertEqual(start.call_args.args[0][start.call_args.args[0].index('-depth') + 1], '17')
        timeout = wait.call_args_list[0].kwargs['timeout']
        self.assertTrue(418 < timeout <= 420 if deadline_at is not None else timeout == 360)
        self.assertEqual([place['data_id'] for place in observed['places']], ['id:inside'])
        self.assertEqual(observed['raw_response'], [inside, inside])
        self.assertEqual(observed['coverage']['provider_occurrence_count'], 3)
        self.assertEqual(observed['coverage']['out_of_radius_occurrence_count'], 1)
        self.assertEqual(observed['coverage']['duplicate_occurrence_count'], 1)
        expected = 'provider_timeout' if partial_timeout else 'provider_scan_ended'
        self.assertEqual(observed['coverage']['stop_reason'], expected)
        self.assertEqual(kill.call_count, int(partial_timeout))

    def test_normalize_does_not_invent_place_id_rating_or_safe_website(self):
        p=prepare(parameters(dict(query='coffee',city='Singapore')))
        r=result()['places'][0]['source_fields'];r.update(review_rating=0,review_count=0,web_site='javascript:alert(1)')
        place=normalize([r],p)[0]
        self.assertIsNone(place['rating']);self.assertIsNone(place['user_rating_count'])
        self.assertIsNone(place['place_id']);self.assertIsNone(place['website_uri'])
        self.assertEqual(place['source_fields']['data_id'],'id:1')

    def test_hundred_place_contract_and_duplicate_coverage_are_explicit(self):
        from realtime.maps_provider import availability
        self.assertEqual(availability()['max_results'],100)
        self.assertEqual(parameters(dict(query='coffee',city='Singapore',max_places=100))['max_places'],100)
        with self.assertRaises(ProductError):parameters(dict(query='coffee',city='Singapore',max_places=101))
        p=prepare(parameters(dict(query='coffee',city='Singapore',max_places=100)))
        raw=result()['places'][0]['source_fields']
        self.assertEqual(len(normalize([raw,raw],p)),1)

    def test_preparation_is_idempotent_and_does_not_repeat_type_hint(self):
        p=parameters(dict(query='coffee',included_type='cafe',city='Singapore'))
        self.assertEqual(prepare(prepare(p)),prepare(p))
        self.assertEqual(prepare(p)['query'],'coffee')

    def test_nearby_city_and_location_precedence(self):
        p=prepare(parameters(dict(mode='nearby',included_type='dentist',city='London')))
        self.assertEqual(p['query'],'dentist')
        self.assertEqual(p['location'],dict(lat=51.5074,lng=-0.1278))
        p=prepare(parameters(dict(mode='nearby',included_type='cafe',city='London',location=dict(lat=1,lng=2))))
        self.assertEqual(p['location'],dict(lat=1,lng=2))

    def test_bad_optional_fields_and_parameter_types_are_rejected(self):
        p=prepare(parameters(dict(query='coffee',city='Singapore')))
        raw=result()['places'][0]['source_fields']
        for field,value in [('categories','Cafe'),('categories',[1]),('phone',{}),('address',42),('open_hours',[])]:
            with self.subTest(field=field,value=value),self.assertRaises(ProductError):
                normalize([dict(raw,**{field:value})],p)
        for payload in [dict(query='coffee',city='Singapore',region=[]),
                        dict(query='coffee',location=dict(lat=float('nan'),lng=1)),
                        dict(query='coffee',city='Singapore',radius_m=True)]:
            with self.subTest(payload=payload),self.assertRaises(ProductError):parameters(payload)

    def test_invalid_or_outside_results_and_multiline_queries_fail(self):
        p=prepare(parameters(dict(query='coffee',city='Singapore')))
        raw=result()['places'][0]['source_fields']
        for value in [[dict(raw,latitude=90)],[dict(raw,data_id='')],[dict(raw,latitude=float('nan'))]]:
            with self.assertRaises(ProductError):normalize(value,p)
        self.assertEqual(len(normalize([raw,raw],p)),1)
        for payload in [dict(query='a\nb',city='Singapore')]:
            with self.assertRaises(ProductError):prepare(parameters(payload))

    def test_csv_and_jsonl_preserve_raw_fields_and_formula_safe_phone(self):
        job=dict(id='1',parameters={'query':'coffee'},completed_at='now',result_cache=result())
        parsed=list(csv.DictReader(io.StringIO(content(job,'csv'))))
        self.assertEqual(parsed[0]['national_phone_number'],"'+123")
        self.assertEqual(json.loads(parsed[0]['source_fields_json']),job['result_cache']['places'][0]['source_fields'])
        self.assertEqual(json.loads(parsed[0]['record_json']),job['result_cache']['places'][0])
        self.assertEqual(json.loads(content(job,'jsonl')),job)


@unittest.skipUnless(os.getenv('TEST_DATABASE_URL'),'isolated PostgreSQL required')
class MapsDBTests(unittest.TestCase):
    def setUp(self):
        self.root=os.environ['TEST_DATABASE_URL'];self.schema='maps_'+uuid4().hex
        with psycopg.connect(self.root) as db:db.execute(sql.SQL('CREATE SCHEMA {}').format(sql.Identifier(self.schema)))
        self.dsn=make_conninfo(self.root,options=f'-c search_path={self.schema}')
        self.base=CampaignStore(self.dsn)
        self.console=ConsoleStore(self.dsn);self.console.initialize();self.console.initialize_console(Config(database_url=self.dsn))
        self.product=ProductStore(self.dsn);self.product.initialize()
        self.account=self.product.create_account(dict(name='maps',monthly_limit=3,concurrency=2))
        self.owner=self.product.authenticate(self.account['api_key'],rate_limit=False)
        self.jobs=LocalJobStore(self.product.base)
        self.env=patch.dict(os.environ,{'SEARCHFLOW_MAPS_WORKER':'true'});self.env.start()
        self.maps_config = {'enabled': True}
        self.available = patch('realtime.maps_provider.config', return_value=self.maps_config)
        self.available.start()
    def tearDown(self):
        self.env.stop();self.available.stop();self.product.base.pool.close();self.base.pool.close()
        with psycopg.connect(self.root) as db:db.execute(sql.SQL('DROP SCHEMA {} CASCADE').format(sql.Identifier(self.schema)))
    def submit(self,idem='one'):
        return self.jobs.submit(self.owner,dict(query='coffee',city='Singapore'),idem)[0]
    def test_idempotency_success_snapshot_tenant_and_expiry(self):
        jid=self.submit();self.assertEqual(self.submit(),jid)
        self.assertEqual(self.product.usage(self.owner['id'])['reserved'],1)
        with patch('tests.maps_job_fixture.fetch_search',return_value=result()) as call:process_pending(self.product.base);call.assert_called_once()
        self.assertEqual(self.product.usage(self.owner['id'])['reserved'],0)
        self.assertEqual(self.product.usage(self.owner['id'])['used'],1)
        job=self.jobs.job(self.owner['id'],jid,include_results=True)
        self.assertEqual(job['result_cache']['places'],result()['places'])
        self.assertIn('location',job['parameters'])
        with self.assertRaises(ProductError):self.jobs.job(str(uuid4()),jid)
        with self.product.base.connect() as db:db.execute("UPDATE sf_google_local_jobs SET result_expires_at=now()-interval '1 second' WHERE id=%s",(jid,))
        with self.assertRaises(ProductError) as e:self.jobs.job(self.owner['id'],jid,include_results=True)
        self.assertEqual(e.exception.status,410)
        process_pending(self.product.base)
        with self.product.base.connect() as db:self.assertIsNone(db.execute('SELECT result_cache FROM sf_google_local_jobs WHERE id=%s',(jid,)).fetchone()['result_cache'])
    def test_failure_and_restart_release_quota_once(self):
        jid=self.submit()
        with patch('tests.maps_job_fixture.fetch_search',side_effect=ProductError('maps_timeout','timeout')):process_pending(self.product.base)
        self.assertEqual(self.jobs.job(self.owner['id'],jid)['status'],'failed')
        self.assertEqual(self.product.usage(self.owner['id'])['reserved'],0)
        self.assertEqual(self.product.usage(self.owner['id'])['used'],0)
        nextid=self.submit('two')
        with self.product.base.connect() as db:db.execute("UPDATE sf_google_local_jobs SET status='running',started_at=now()-interval '4 minutes' WHERE id=%s",(nextid,))
        process_pending(self.product.base);process_pending(self.product.base)
        self.assertEqual(self.jobs.job(self.owner['id'],nextid)['error_code'],'worker_interrupted')
        self.assertEqual(self.product.usage(self.owner['id'])['reserved'],0)
    def test_worker_disabled_never_claims_and_idem_conflict(self):
        jid=self.submit()
        with patch.dict(os.environ,{'SEARCHFLOW_MAPS_WORKER':'false'}),patch('tests.maps_job_fixture.fetch_search') as call:process_pending(self.product.base);call.assert_not_called()
        self.assertEqual(self.jobs.job(self.owner['id'],jid)['status'],'queued')
        with self.assertRaises(ProductError):self.jobs.submit(self.owner,dict(query='dentist',city='Singapore'),'one')

    def test_site_receipt_and_export_auth_without_customer_key(self):
        from types import SimpleNamespace
        from realtime.google_local_http import handle
        from realtime.quick_request_http import receipt
        jid=self.submit()
        with patch('tests.maps_job_fixture.fetch_search',return_value=result()):process_pending(self.product.base)
        owner=self.owner
        class Handler:
            def __init__(self,path,headers):
                self.path=path;self.headers=headers;self.config=SimpleNamespace(database_url='unused');self.wfile=io.BytesIO();self.status=None;self.value=None
            def send_json(self,value,status=200):self.value=value;self.status=status
            def send_response(self,status):self.status=status
            def send_header(self,*args):pass
            def end_headers(self):pass
        original=self.product.authenticate
        self.product.authenticate=lambda key: original(key,rate_limit=False)
        with patch('realtime.google_local_http.ProductStore',return_value=self.product),patch('realtime.product_http.secure',return_value=True),patch('realtime.quick_request_http.secret',return_value=self.account['api_key']),patch.dict(os.environ,{'SEARCHFLOW_PRODUCT_ENABLED':'true'}):
            h=Handler('/api/maps/jobs/'+jid,{});handle(h,'GET');self.assertEqual(h.status,403)
            headers={'X-SearchFlow-Quick':'1','Host':'fixture','Origin':'https://fixture','X-Quick-Token':'wrong'}
            h=Handler('/api/maps/jobs/'+jid,headers);handle(h,'GET');self.assertEqual(h.status,404)
            headers['X-Quick-Token']=receipt(self.account['api_key'],'maps:'+jid)
            h=Handler('/api/maps/jobs/'+jid+'/export?format=jsonl',headers);handle(h,'GET');self.assertEqual(h.status,200)
            self.assertEqual(json.loads(h.wfile.getvalue())['result_cache']['places'],result()['places'])
            headers['Origin']='https://elsewhere'
            h=Handler('/api/maps/jobs/'+jid,headers);handle(h,'GET');self.assertEqual(h.status,403)

    def test_maps_and_web_share_concurrency(self):
        self.submit('map-one');self.submit('map-two')
        with self.assertRaises(ProductError) as e:self.product.submit(self.owner,{'query':'web'},'web',Config(database_url=self.dsn))
        self.assertEqual(e.exception.code,'concurrency_limit')

    def test_external_submit_retry_reports_actual_status_and_strict_body(self):
        from types import SimpleNamespace
        from realtime.google_local_http import handle
        owner=self.owner
        class Handler:
            def __init__(self,path,raw):
                self.path=path;self.config=SimpleNamespace(database_url='unused');self.rfile=io.BytesIO(raw)
                self.headers={'Authorization':'Bearer fixture','Content-Type':'application/json',
                              'Content-Length':str(len(raw)),'Idempotency-Key':'http-retry'}
            def send_json(self,value,status=200):self.value=value;self.status=status
        raw=b'{"query":"coffee","city":"Singapore"}'
        with patch('realtime.google_local_http.ProductStore',return_value=self.product),patch.object(self.product,'authenticate',return_value=owner),patch('realtime.product_http.secure',return_value=True),patch.dict(os.environ,{'SEARCHFLOW_PRODUCT_ENABLED':'true'}):
            h=Handler('/v1/google/local/jobs',raw);handle(h,'POST')
            self.assertEqual(h.status,202);jid=h.value['id']
            self.assertEqual(h.value['results_url'],'/v1/google/local/jobs/'+jid+'/results')
            with patch('tests.maps_job_fixture.fetch_search',return_value=result()):process_pending(self.product.base)
            h=Handler('/v1/google/local/jobs',raw);handle(h,'POST')
            self.assertTrue(h.value['reused']);self.assertEqual(h.value['status'],'succeeded')
            self.assertEqual(self.product.usage(owner['id'])['used'],1)
            h=Handler('/v1/google/local/jobs?ignored=1',raw);handle(h,'POST');self.assertEqual(h.status,400)
            h=Handler('/v1/google/local/jobs',b'{"query":"a","query":"b"}');handle(h,'POST');self.assertEqual(h.status,400)

    def test_global_queue_backpressure_preserves_quota_and_idempotency(self):
        self.submit('one');self.submit('two')
        second=self.product.create_account(dict(name='second',monthly_limit=10,concurrency=2))
        owner=self.product.authenticate(second['api_key'],rate_limit=False)
        for key in ('third','fourth'):self.jobs.submit(owner,dict(query='coffee',city='Singapore'),key)
        third=self.product.create_account(dict(name='third',monthly_limit=10,concurrency=2))
        account=self.product.authenticate(third['api_key'],rate_limit=False)
        with self.assertRaises(ProductError) as e:self.jobs.submit(account,dict(query='coffee',city='Singapore'),'fifth')
        self.assertEqual(e.exception.code,'maps_queue_full')
        self.assertEqual(self.product.usage(account['id'])['reserved'],0)
        self.assertEqual(self.submit('one'),self.submit('one'))

    def test_configured_global_queue_accepts_100_jobs_across_spaces(self):
        from realtime.maps_provider import availability

        self.maps_config['global_active_limit'] = 100
        self.assertEqual(availability()['global_active_limit'], 100)
        query = dict(query='coffee', city='Singapore')
        first_id = self.submit('first')
        self.submit('second')
        with self.assertRaises(ProductError) as caught:
            self.submit('third')
        self.assertEqual(caught.exception.code, 'concurrency_limit')

        for number in range(49):
            account = self.product.create_account(
                dict(name=f'queue-space-{number}', monthly_limit=2, concurrency=2))
            owner = self.product.authenticate(account['api_key'], rate_limit=False)
            self.jobs.submit(owner, query, 'first')
            self.jobs.submit(owner, query, 'second')

        account = self.product.create_account(dict(name='overflow', monthly_limit=2, concurrency=2))
        owner = self.product.authenticate(account['api_key'], rate_limit=False)
        with self.assertRaises(ProductError) as caught:
            self.jobs.submit(owner, query, 'overflow')
        self.assertEqual(caught.exception.code, 'maps_queue_full')
        self.assertEqual(self.product.usage(owner['id'])['reserved'], 0)
        self.assertEqual(self.submit('first'), first_id)

    def test_concurrent_accounts_cannot_overbook_the_last_queue_slot(self):
        import threading
        from concurrent.futures import ThreadPoolExecutor
        self.submit('one');self.submit('two')
        owners=[]
        for name in ('race-a','race-b'):
            account=self.product.create_account(dict(name=name,monthly_limit=10,concurrency=2))
            owners.append(self.product.authenticate(account['api_key'],rate_limit=False))
        self.jobs.submit(owners[0],dict(query='coffee',city='Singapore'),'third')
        barrier=threading.Barrier(2)
        def submit(owner):
            barrier.wait(timeout=10)
            try:self.jobs.submit(owner,dict(query='coffee',city='Singapore'),'last-slot');return 'accepted'
            except ProductError as e:return e.code
        with ThreadPoolExecutor(max_workers=2) as pool:results=list(pool.map(submit,owners))
        self.assertCountEqual(results,['accepted','maps_queue_full'])
        with self.product.base.connect() as db:
            self.assertEqual(db.execute("SELECT count(*) n FROM sf_google_local_jobs WHERE status='queued'").fetchone()['n'],4)

    def test_parallel_runner_executes_100_bound_jobs_once_per_tick(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier, Event, Lock

        from realtime.maps_worker import ParallelMapsRunner, active_maps_load
        from realtime.middle_direct import SCHEMA as DIRECT_SCHEMA

        self.maps_config['global_active_limit'] = 100
        query = dict(query='coffee', city='Singapore')
        for number in range(50):
            account = self.product.create_account(
                dict(name=f'execution-space-{number}', monthly_limit=2, concurrency=2))
            owner = self.product.authenticate(account['api_key'], rate_limit=False)
            self.jobs.submit(owner, query, f'maps-{number}-first')
            self.jobs.submit(owner, query, f'maps-{number}-second')
        with self.product.base.connect() as db:
            db.execute(DIRECT_SCHEMA)
            db.execute("""UPDATE sf_google_local_jobs SET status='running',started_at=now(),
                middle_state=jsonb_build_object('task',jsonb_build_object('id',id::text))""")
        self.assertEqual(active_maps_load(self.product.base), 100)
        entered = Barrier(101)
        release = Event()
        lock = Lock()
        executed = []

        def advance(job, state):
            self.assertEqual(state['task']['id'], str(job['id']))
            with lock:
                executed.append(job['id'])
            entered.wait(timeout=30)
            self.assertTrue(release.wait(timeout=30))

        phases = Mock(collector=Mock(agent_id='maps-test-agent'))
        phases.advance.side_effect = advance
        with ThreadPoolExecutor(max_workers=100) as executor:
            runner = ParallelMapsRunner(self.product.base, phases, Mock(), 100, executor)
            try:
                runner.tick()
                entered.wait(timeout=30)
                runner.tick()
                self.assertEqual(len(executed), 100)
                self.assertEqual(len(set(executed)), 100)
            finally:
                release.set()
            for future in runner.jobs.values():
                future.result(timeout=10)

    def test_parallel_runner_prepares_new_task_while_one_executes(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Event

        from realtime.maps_worker import ParallelMapsRunner
        from realtime.middle_direct import SCHEMA as DIRECT_SCHEMA

        first, second = self.submit('one'), self.submit('two')
        with self.product.base.connect() as db:
            db.execute(DIRECT_SCHEMA)
        release = Event()
        running = Event()
        prepared = []

        def advance(job, state, *, prepare_only=False):
            if prepare_only:
                self.assertIsNone(state)
                self.jobs.save_middle_state(job, {'task': {'id': str(job['id'])}})
                prepared.append(str(job['id']))
                return
            if str(job['id']) == first:
                running.set()
                self.assertTrue(release.wait(timeout=10))

        phases = Mock(collector=Mock(agent_id='maps-test-agent'))
        phases.advance.side_effect = advance
        with ThreadPoolExecutor(max_workers=2) as executor:
            runner = ParallelMapsRunner(self.product.base, phases, Mock(), 2, executor)
            try:
                runner.tick()
                next(iter(runner.jobs.values())).result(timeout=10)
                runner.tick()
                runner.jobs[next(job_id for job_id in runner.jobs if str(job_id) == second)].result(timeout=10)
                self.assertTrue(running.wait(timeout=10))
                self.assertEqual(prepared, [first, second])
                runner.tick()
                self.assertEqual(len(runner.jobs), 2)
            finally:
                release.set()
            for future in runner.jobs.values():
                future.result(timeout=10)

    def test_parallel_runner_dispatches_100_distinct_direct_tasks(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier, Event, Lock
        from psycopg.types.json import Jsonb
        from realtime.maps_worker import ParallelMapsRunner
        from realtime.middle_direct import DirectTasks, SCHEMA as DIRECT_SCHEMA

        with self.product.base.connect() as db:
            db.execute(DIRECT_SCHEMA)
            for number in range(100):
                task_id = f'ctask_maps_{number}'
                db.execute("INSERT INTO sf_middle_direct_tasks(task_id,source_platform,state) VALUES(%s,'google_maps',%s)",
                           (task_id, Jsonb({'task': {'id': task_id}})))
        entered, release, lock = Barrier(101), Event(), Lock()
        executed = []
        collector = Mock(agent_id='maps-test-agent')
        direct = DirectTasks(self.product.base, collector, source='google_maps')

        def advance(state):
            with lock:
                executed.append(state['task']['id'])
            entered.wait(timeout=30)
            self.assertTrue(release.wait(timeout=30))

        direct.advance = advance
        with ThreadPoolExecutor(max_workers=100) as executor:
            runner = ParallelMapsRunner(self.product.base, Mock(collector=collector), direct, 100, executor)
            try:
                runner.tick()
                entered.wait(timeout=30)
                runner.tick()
                self.assertEqual(len(executed), 100)
                self.assertEqual(len(set(executed)), 100)
            finally:
                release.set()
            for future in runner.direct_jobs.values():
                future.result(timeout=10)

    def test_middle_worker_persists_private_state_and_charges_only_after_readback(self):
        from unittest.mock import Mock
        from realtime.middle_maps_runtime import process_middle_pending
        jid = self.submit()
        phases = Mock()
        phases.advance.return_value = None
        process_middle_pending(self.product.base, phases)
        job = phases.advance.call_args.args[0]
        self.jobs.save_middle_state(job, dict(middle_query_id='lq_test', stage='ingest_pending'))
        self.assertNotIn('middle_state', self.jobs.job(self.owner['id'], jid))
        self.assertEqual(self.product.usage(self.owner['id'])['used'], 0)
        phases.advance.return_value = dict(middle_verified=True, middle_query_id='lq_test',
            payload=dict(places=[], provider=dict(name='gosom', version='1.18.2'), ordering='distance'))
        process_middle_pending(self.product.base, phases)
        self.assertEqual(phases.advance.call_args.args[1]['middle_query_id'], 'lq_test')
        stored = self.jobs.job(self.owner['id'], jid, include_results=True)
        self.assertTrue(stored['result_cache']['middle_verified'])
        self.assertEqual(self.product.usage(self.owner['id'])['used'], 1)
        self.assertEqual(self.product.usage(self.owner['id'])['reserved'], 0)

    def test_middle_rate_limit_cooldown_survives_next_iteration(self):
        from unittest.mock import Mock
        from realtime.middle_maps_runtime import process_middle_pending
        jid = self.submit()
        phases = Mock()
        error = ProductError('middle_rate_limited', 'limited', 429)
        error.retry_after = 45
        phases.advance.side_effect = error
        process_middle_pending(self.product.base, phases)
        process_middle_pending(self.product.base, phases)
        self.assertEqual(phases.advance.call_count, 1)
        with self.product.base.connect() as db:
            state = db.execute('SELECT middle_state FROM sf_google_local_jobs WHERE id=%s', (jid,)).fetchone()['middle_state']
        self.assertIn('retry_not_before', state)
        self.assertEqual(self.product.usage(self.owner['id'])['reserved'], 1)
        self.assertEqual(self.product.usage(self.owner['id'])['used'], 0)
