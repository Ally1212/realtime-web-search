import unittest
from unittest.mock import MagicMock, Mock, patch

from realtime.config import Config
from realtime.free_google import GoogleBlocked
from realtime.google_images import collect_images, fetch_page, image_result
from realtime.serp_worker import run_serp_campaign


class ImageWorkerRetirementTests(unittest.TestCase):
    def test_image_transport_and_batch_never_contact_source_or_storage(self):
        transport, discovery, store, serp = Mock(), Mock(), Mock(), Mock()
        with self.assertRaises(GoogleBlocked) as error:
            fetch_page(transport, 'battery', 1, None, None)
        self.assertEqual(str(error.exception), 'google_images_retired')
        self.assertEqual(collect_images(discovery, store, serp, 'campaign', ['battery'], Config()),
                         ([], ['google_images_retired']))
        for dependency in (transport, discovery, store, serp):
            self.assertEqual(dependency.mock_calls, [])

    def test_old_mixed_campaign_stops_before_any_discovery(self):
        store, serp = MagicMock(), Mock()
        store.campaign.return_value = dict(status='active', sources=['google_web', 'google_images'])
        with patch('realtime.serp_worker.make_discovery') as discovery:
            result = run_serp_campaign('campaign', Config(), store, serp)
        self.assertEqual(result, ('google_images_retired',))
        discovery.assert_not_called()
        db = store.connect.return_value.__enter__.return_value
        self.assertEqual(db.execute.call_args.args[1], ('google_images_retired', 'campaign'))

    def test_historical_image_metadata_adapter_is_retained(self):
        result = image_result(dict(title='battery', image_url='https://example.org/image.jpg', width=640))
        self.assertEqual(result['title'], 'battery')
        self.assertEqual(result['image_url'], 'https://example.org/image.jpg')
        self.assertEqual(result['width'], 640)


if __name__ == '__main__':
    unittest.main()
