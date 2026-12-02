from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

import os

import psycopg
import pytest
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from realtime.analysis_modules import _coverage, _images, _news, _web, parameters
from realtime.site_research import handle


@pytest.fixture
def history():
    with psycopg.connect(os.environ['TEST_DATABASE_URL'], row_factory=dict_row) as db:
        db.execute("""
            CREATE TEMP TABLE serp_task_options(campaign_id uuid, options jsonb);
            CREATE TEMP TABLE serp_requests(request_id uuid, campaign_id uuid, source text, query text,
                page integer, classification text, completed_at timestamptz, response jsonb);
            CREATE TEMP TABLE sf_analytics_requests(request_id uuid, campaign_id uuid, source text, query text,
                page integer, classification text, completed_at timestamptz, provider text,
                region text, language text, device text, error_code text);
            CREATE TEMP TABLE sf_analytics_items(request_id uuid,ordinal integer,child_ordinal integer,
                title text,snippet text,url text,host text,rank integer,publisher text,published_at text);
        """)
        before = datetime(2026, 11, 10, tzinfo=timezone.utc)
        after = before + timedelta(days=1)

        def add(source, query, stamp, classification='results', private=False):
            request, campaign = uuid4(), uuid4()
            if private:
                db.execute('INSERT INTO serp_task_options VALUES(%s,%s)', (campaign, Jsonb({'customer_private': True})))
            fields = [request, campaign, source, query, 1, classification, stamp]
            db.execute("INSERT INTO sf_analytics_requests VALUES(%s,%s,%s,%s,%s,%s,%s,'openserp','US','en',NULL,NULL)", fields)
            response = Jsonb({'search_parameters': {'gl': 'us', 'hl': 'en'},
                'image_results': [{'image_url': 'https://example.com/image.jpg',
                    'source_url': 'https://example.com/', 'width': 1400, 'height': 800}]})
            db.execute('INSERT INTO serp_requests VALUES(%s,%s,%s,%s,%s,%s,%s,%s)', [*fields, response])
            if classification == 'results':
                db.execute("INSERT INTO sf_analytics_items VALUES(%s,1,0,'Result','Summary','https://example.com/','example.com',1,'Example',NULL)", (request,))
            return request

        old = add('google_web', 'battery projects', before)
        gap = add('google_web', 'battery projects', after, 'empty')
        add('google_web', 'battery projects', after + timedelta(hours=1), private=True)
        add('google_web', 'battery research', after)
        add('google_web', 'battery private', after, private=True)
        add('google_news', 'battery projects', after)
        add('google_news', 'battery projects more words', after)
        add('google_news', 'battery projects', after + timedelta(hours=1), private=True)
        add('google_images', 'battery diagram', after)
        add('google_images', 'battery diagram private', after, private=True)
        yield db, before, old, gap


def test_latest_public_history_and_proof(history):
    db, before, old, gap = history
    web = _web(db, before, 'us', 'en', 'battery')
    assert len(web['rows']) == 2
    assert {row['query'] for row in web['rows']} == {'battery projects', 'battery research'}
    assert next(row for row in web['rows'] if row['query'] == 'battery projects')['request_id'] == old
    coverage = _coverage(db, before, 'us', 'en', 'battery')
    assert (coverage['requests'], coverage['gaps']) == (2, 1)
    assert coverage['rows'][0]['request_id'] == str(gap)
    assert coverage['rows'][0]['lastHit']['requestId'] == str(old)
    assert _coverage(db, before + timedelta(days=1), 'us', 'en', 'battery')['rows'][0]['previous_hits'] == 0


def test_news_exact_match_and_image_scope(history):
    db, before, _, _ = history
    assert len(_news(db, before, 'us', 'en', 'BATTERY PROJECTS')['rows']) == 1
    images = _images(db, before, 'us', 'en', 'battery')['rows']
    assert len(images) == 1 and images[0]['items'][0]['width'] == 1400
    assert not _images(db, before, 'gb', 'en', 'battery')['rows']


@pytest.mark.parametrize('query', [
    'kind=web&q=a', 'kind=web&q=aa&days=999', 'kind=web&q=aa&q=bb',
    'kind=web&q=aa&country=123', 'kind=web&q=aa&scope=own',
])
def test_module_parameters_reject_invalid_or_private_scope(query):
    with pytest.raises(ValueError):
        parameters('/api/site/research/analysis-modules?' + query)


def test_site_route_requires_existing_read_authorization():
    path = '/api/site/research/analysis-modules'
    handler = SimpleNamespace(path=path, headers={}, client_address=('127.0.0.1', 1), send_json=Mock(),
                              config=SimpleNamespace(database_url='fixture'))
    with patch('realtime.site_research.settings', return_value=(str(uuid4()), b'k'*32)), patch(
        'realtime.site_research.ProductStore') as store, patch('realtime.analysis_modules.handle') as read:
        handle(handler, 'POST', path)
        assert handler.send_json.call_args.args[1] == 404
        handle(handler, 'GET', path)
        assert handler.send_json.call_args.args[1] == 401
        read.assert_not_called()
        with patch('realtime.site_research.proof_valid', return_value=True):
            handle(handler, 'GET', path)
        read.assert_called_once_with(handler, store.return_value)
