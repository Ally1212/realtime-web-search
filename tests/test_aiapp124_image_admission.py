"""Release-slice guards usable against the frozen production code as well."""
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from realtime.image_collection_config import require_image_collection
from realtime.product import ProductError, ProductStore, capability_payload, parameters
from realtime.serp_console import ConsoleStore, sources


class ImageAdmissionTests(unittest.TestCase):
    def test_images_are_rejected_before_customer_job_or_reservation(self):
        store = object.__new__(ProductStore)
        store.base = Mock()
        for payload in (
            dict(query='landscape', source='google_images'),
            dict(query='landscape', source='google_images', provider='middle'),
        ):
            with self.subTest(payload=payload), self.assertRaises(ProductError) as error:
                store.submit(dict(id=str(uuid4())), payload, 'release-check', Mock())
            self.assertEqual(error.exception.code, 'google_images_retired')
            self.assertEqual(error.exception.status, 410)
        store.base.connect.assert_not_called()

    def test_other_search_sources_keep_existing_parameter_contract(self):
        for source in ('google_web', 'google_news', 'google_trends'):
            with self.subTest(source=source):
                result = parameters(dict(query='battery research', source=source, region='US', language='en'))
                self.assertEqual(result['source'], source)
                self.assertEqual(result['region'], 'US')
                self.assertEqual(result['provider'], 'middle')

    def test_capabilities_keep_history_but_disable_new_images(self):
        with patch('realtime.maps_provider.availability', return_value={}):
            image = next(item for item in capability_payload()['sources'] if item['id'] == 'google_images')
        self.assertIs(image['new_requests_enabled'], False)
        self.assertIs(image['history_available'], True)
        self.assertEqual(image['depth'], [])
        self.assertEqual(image['unavailable_reason'], 'google_images_retired')

    def test_manual_and_mixed_task_sources_cannot_enable_images(self):
        for values in (['google_images'], ['google_web', 'google_images']):
            with self.subTest(values=values), self.assertRaises(ValueError):
                sources(values)
        self.assertEqual(sources(['google_web', 'google_news']), ['google_web', 'google_news'])

    def test_retired_paused_tasks_cannot_resume_or_start(self):
        for operation in ('start', 'resume'):
            with self.subTest(operation=operation):
                db = Mock()
                db.execute.return_value.fetchone.return_value = dict(status='paused', sources=['google_images'])
                console = object.__new__(ConsoleStore)
                console.store = Mock()
                console.store.connect.return_value.__enter__ = Mock(return_value=db)
                console.store.connect.return_value.__exit__ = Mock(return_value=False)
                with self.assertRaises(ValueError):
                    console.action(str(uuid4()), operation)
                self.assertEqual(db.execute.call_count, 1)

    def test_history_filters_do_not_retire_reads(self):
        clauses, values = ConsoleStore.filters(dict(source='google_images'))
        self.assertIn('google_images', values)
        self.assertTrue(clauses)

    def test_retirement_guard_has_no_toggle_bypass(self):
        with patch.dict('os.environ', {'SEARCHFLOW_MIDDLE_IMAGES_ENABLED': 'true'}):
            with self.assertRaises(ProductError) as error:
                require_image_collection()
        self.assertEqual(error.exception.code, 'google_images_retired')


if __name__ == '__main__':
    unittest.main()
