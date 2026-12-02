import copy
import importlib.util
import os
from pathlib import Path
import unittest

from realtime.product_http import openapi


class PublicContractTests(unittest.TestCase):
    def setUp(self):
        directory = Path(os.environ.get('AIAPP124_CONTRACT_DIR', 'realtime'))
        spec = importlib.util.spec_from_file_location('contract_under_test', directory / 'api_guide.py')
        self.guide = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.guide)
        self.document = self.guide.extend_contract(copy.deepcopy(openapi()))

    def test_new_single_and_batch_requests_exclude_images(self):
        for path in ('/v1/search', '/v1/search/batch'):
            with self.subTest(path=path):
                schema = self.document['paths'][path]['post']['requestBody']['content']['application/json']['schema']
                if path.endswith('/batch'):
                    schema = schema['properties']['searches']['items']
                self.assertNotIn('google_images', schema['properties']['source']['enum'])

    def test_both_submission_routes_document_retirement_response(self):
        for path in ('/v1/search', '/v1/search/batch'):
            with self.subTest(path=path):
                response = self.document['paths'][path]['post']['responses']['410']
                body = response['content']['application/json']
                self.assertEqual(body['example']['code'], 'google_images_retired')
                self.assertIn('不预留', response['description'])
                self.assertIn('google_images_retired', body['schema']['properties']['code']['enum'])
                self.assertEqual(set(body['schema']['required']), {'code', 'error', 'request_id'})
                self.assertTrue(set(body['schema']['required']) <= set(body['example']))

    def test_history_keeps_images_and_workflow_catalog_keeps_17_routes(self):
        catalog = self.guide.essential_data_catalog(self.document)
        self.assertEqual(len(catalog['paths']), 17)
        parameters = catalog['paths']['/v1/data/requests']['get']['parameters']
        source = next(parameter for parameter in parameters if parameter['name'] == 'source')
        self.assertIn('google_images', source['schema']['enum'])
        group = next(group for group in catalog['x-searchflow-groups'] if group['id'] == 'search')
        self.assertNotIn('图片', group['title'])
        self.assertIn('历史', group['description'])

    def test_guide_distinguishes_retired_collection_from_existing_history(self):
        text = self.guide.guide_text()
        self.assertNotIn('采集网页、新闻、图片和趋势', text)
        self.assertIn('410 google_images_retired', text)
        self.assertIn('不预留搜索额度', text)
        self.assertIn('已存图片', text)
        self.assertIn('读取与导出', text)


if __name__ == '__main__':
    unittest.main()
