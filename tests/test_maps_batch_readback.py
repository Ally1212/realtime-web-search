from copy import deepcopy
import unittest
from unittest.mock import Mock

from realtime.google_data import digest
from realtime.middle_platform_client import MapsMiddlePlatformClient
from realtime.product import ProductError


class MapsBatchReadbackTests(unittest.TestCase):
    def test_daily_quota_is_not_a_retryable_rate_limit(self):
        response = Mock(status_code=429)
        response.json.return_value = {'code': 'quota_exceeded', 'message': 'private upstream detail'}
        session = Mock()
        session.request.return_value = response
        client = MapsMiddlePlatformClient('https://middle.test', 'test-only', session=session)
        with self.assertRaises(ProductError) as caught:
            client._request('POST', '/v1/live-queries', payload={})
        self.assertEqual(caught.exception.code, 'middle_daily_quota_exceeded')
        self.assertNotIn('private upstream detail', str(caught.exception))

    def test_transient_429_remains_retryable(self):
        response = Mock(status_code=429)
        response.json.return_value = {'code': 'rate_limited'}
        session = Mock()
        session.request.return_value = response
        client = MapsMiddlePlatformClient('https://middle.test', 'test-only', session=session)
        with self.assertRaises(ProductError) as caught:
            client._request('GET', '/v1/portal/me')
        self.assertEqual(caught.exception.code, 'middle_rate_limited')

    def fixture(self, count=20):
        client = MapsMiddlePlatformClient('https://middle.test', 'test-only')
        items, versions = [], []
        for index in range(count):
            payload = {'place': {'name': f'Cafe {index}'}}
            identity = dict(document_id=f'doc_{index}', version_id=f'ver_{index}')
            hashed = 'sha256:' + digest(payload)
            items.append(dict(identity, expected_payload=payload, expected_hash=hashed))
            versions.append(dict(identity, version=dict(identity, raw_payload_hash=hashed),
                                 platform_payload=deepcopy(payload)))
        client._request = Mock(return_value={'versions': versions})
        return client, items, versions

    def test_twenty_places_use_one_pinned_version_request(self):
        client, items, _ = self.fixture()
        payloads = client.read_place_versions(items)
        self.assertEqual(payloads, [item['expected_payload'] for item in items])
        client._request.assert_called_once_with('POST', '/v1/versions/batch-get', payload={
            'items': [dict(document_id=item['document_id'], version_id=item['version_id'])
                      for item in items]})

    def test_wrong_identity_hash_payload_and_partial_responses_fail_closed(self):
        for mutation in ('document', 'version', 'nested_document', 'nested_version', 'hash',
                         'payload', 'missing_payload', 'missing_row', 'extra_row', 'duplicate',
                         'reordered', 'error', 'malformed'):
            with self.subTest(mutation=mutation):
                client, items, versions = self.fixture(2)
                if mutation == 'document':
                    versions[0]['document_id'] = 'foreign'
                elif mutation == 'version':
                    versions[0]['version_id'] = 'foreign'
                elif mutation == 'nested_document':
                    versions[0]['version']['document_id'] = 'foreign'
                elif mutation == 'nested_version':
                    versions[0]['version']['version_id'] = 'foreign'
                elif mutation == 'hash':
                    versions[0]['version']['raw_payload_hash'] = 'sha256:wrong'
                elif mutation == 'payload':
                    versions[0]['platform_payload']['extra'] = 'changed'
                elif mutation == 'missing_payload':
                    versions[0].pop('platform_payload')
                elif mutation == 'missing_row':
                    versions.pop()
                elif mutation == 'extra_row':
                    versions.append(versions[0])
                elif mutation == 'duplicate':
                    versions[1] = versions[0]
                elif mutation == 'reordered':
                    versions.reverse()
                elif mutation == 'error':
                    versions[0] = {'error': {'code': 'forbidden'}}
                else:
                    versions[0] = None
                with self.assertRaises(ProductError):
                    client.read_place_versions(items)

    def test_missing_version_is_retryable_without_accepting_partial_batch(self):
        client, items, versions = self.fixture(2)
        versions[1] = {'error': {'code': 'not_found'}}
        with self.assertRaises(ProductError) as caught:
            client.read_place_versions(items)
        self.assertEqual(caught.exception.code, 'middle_snapshot_unavailable')

    def test_empty_batch_and_invalid_limits_never_call_upstream(self):
        client, _, _ = self.fixture()
        self.assertEqual(client.read_place_versions([]), [])
        client._request.assert_not_called()
        _, items, _ = self.fixture(101)
        with self.assertRaises(ProductError):
            client.read_place_versions(items)
        client._request.assert_not_called()

    def test_duplicate_requests_are_rejected_before_upstream_deduplicates_them(self):
        client, items, _ = self.fixture(1)
        with self.assertRaises(ProductError):
            client.read_place_versions(items * 2)
        client._request.assert_not_called()
