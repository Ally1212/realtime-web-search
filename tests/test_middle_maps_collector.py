import unittest
from unittest.mock import Mock
import requests
from realtime.middle_maps_collector import MapsCollector
from realtime.product import ProductError


class MapsCollectorTests(unittest.TestCase):
    def test_existing_maps_collector_can_advertise_both_modes_without_new_identity(self):
        session = Mock()
        session.get.return_value = Mock(status_code=200, json=lambda: dict(
            agent_id='same-maps-agent', allowed_platforms=['google_maps'],
            allowed_dataset_ids=['google_maps_raw'], allowed_task_types=['live_query', 'keyword_search']))
        session.post.return_value = Mock(status_code=200, json=lambda: {'agent_id': 'same-maps-agent'})
        client = MapsCollector('https://middle.test', 'private-key', session=session,
                               supported_task_types=('live_query', 'keyword_search'))
        client.register()
        self.assertEqual(session.post.call_args.kwargs['json']['supported_task_types'],
                         ['live_query', 'keyword_search'])
        self.assertEqual(client.agent_id, 'same-maps-agent')
        client.preflight_ingest = Mock()
        client.post('/v1/documents/bulk', [], ingest_class='normal')
        self.assertEqual(session.post.call_args.kwargs['headers']['X-Ingest-Class'], 'normal')

    def test_existing_maps_key_without_subscription_scope_does_not_register(self):
        session = Mock()
        session.get.return_value = Mock(status_code=200, json=lambda: dict(
            agent_id='same-maps-agent', allowed_platforms=['google_maps'],
            allowed_dataset_ids=['google_maps_raw'], allowed_task_types=['live_query']))
        client = MapsCollector('https://middle.test', 'private-key', session=session,
                               supported_task_types=('live_query', 'keyword_search'))
        with self.assertRaises(ProductError) as caught:
            client.register()
        self.assertEqual(caught.exception.code, 'middle_entitlement_denied')
        session.post.assert_not_called()

    def test_dedicated_registration_and_realtime_upload(self):
        session = Mock()
        session.post.return_value = Mock(status_code=200)
        session.post.return_value.json.return_value = dict(agent_id='agent_maps')
        client = MapsCollector('https://middle.test', 'private-key', session=session,
                               max_concurrency=100, load=lambda: 70)
        client.register()
        payload = session.post.call_args.kwargs['json']
        self.assertEqual(payload['supported_platforms'], ['google_maps'])
        self.assertEqual(payload['supported_task_types'], ['live_query'])
        self.assertIn('condition:location', payload['declared_capabilities'])
        self.assertEqual(payload['max_concurrency'], 100)
        self.assertEqual(payload['current_load'], 70)
        client.heartbeat(1)
        self.assertEqual(session.post.call_args.kwargs['json']['current_load'], 70)
        session.post.return_value.json.return_value = [{'status': 'queued'}]
        client.preflight_ingest = Mock()
        client.upload_realtime([{'event': 'stable'}])
        self.assertEqual(session.post.call_args.kwargs['headers']['X-Ingest-Class'], 'realtime')
        self.assertFalse(session.post.call_args.kwargs['allow_redirects'])

    def test_timeout_does_not_repeat_upload_or_disclose_secret(self):
        session = Mock()
        session.post.side_effect = requests.Timeout('private-key')
        client = MapsCollector('https://middle.test', 'private-key', session=session)
        client.preflight_ingest = Mock()
        with self.assertRaises(ProductError) as caught:
            client.upload_realtime([{}])
        session.post.assert_called_once()
        self.assertNotIn('private-key', str(caught.exception))

    def test_rate_limit_retains_retry_after_without_retrying_mutation(self):
        session = Mock()
        session.post.return_value = Mock(status_code=429, headers={'Retry-After': '45'})
        client = MapsCollector('https://middle.test', 'private-key', session=session)
        client.preflight_ingest = Mock()
        with self.assertRaises(ProductError) as caught:
            client.upload_realtime([{}])
        self.assertEqual(caught.exception.retry_after, 45)
        session.post.assert_called_once()
