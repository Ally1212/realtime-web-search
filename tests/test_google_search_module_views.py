import copy

import pytest

from realtime.google_search_module_views import trends_series_view


def record(points=None):
    points = [dict(timestamp='2026-11-01T00:00:00+00:00', value=0, is_partial=False, has_data=False),
              dict(timestamp='2026-11-02T00:00:00+00:00', value=42, is_partial=True, has_data=True)] if points is None else points
    return dict(request_id='request', source='google_trends', query='battery', classification='results',
                source_response_hash='hash', search_parameters=dict(geo='US', time='today 3-m'), topics=[
                    dict(topic_observation_id='topic', numeric_trend_series=dict(query='battery', region='US',
                         time_range='today 3-m', measurement='relative_interest_index_0_100',
                         point_count=len(points), points=points))])


def test_series_preserves_scope_partial_and_source_zero_without_filling_missing_data():
    original = record()
    before = copy.deepcopy(original)
    view = trends_series_view(original)
    points = view['series'][0]['points']
    assert points[0]['value'] is None
    assert points[0]['source_value'] == 0
    assert points[0]['availability'] == 'not_observed'
    assert points[1]['value'] == 42
    assert points[1]['is_partial'] is True
    assert view['combined_scale'] is False
    assert view['series'][0]['absolute_search_volume'] is None
    assert original == before


@pytest.mark.parametrize('field,value', [('region', 'HK'), ('query', 'different'),
                                       ('measurement', 'absolute_search_volume'), ('point_count', 5)])
def test_wrong_scope_or_corrupted_series_is_unknown(field, value):
    original = record()
    original['topics'][0]['numeric_trend_series'][field] = value
    view = trends_series_view(original)
    assert view['availability'] == 'unknown'
    assert view['series'] == []
    assert len(view['issues']) == 1


def test_hotlist_empty_and_unavailable_series_do_not_become_zero_interest():
    assert trends_series_view(dict(source='google_trends', topics=[]))['availability'] == 'unknown'
    empty = trends_series_view(record([]))
    assert empty['availability'] == 'unknown'
    assert empty['series'][0]['availability'] == 'not_observed'
    failed = record()
    failed['classification'] = 'error'
    assert trends_series_view(failed)['series'] == []
