"""Read saved source-specific observations without initiating a new collection."""
import copy
from datetime import datetime

def trends_series_view(record):
    series = []
    issues = []
    snapshots = record.get('page_observations') or [record]
    for snapshot in snapshots:
        if snapshot.get('source') != 'google_trends':
            continue
        if snapshot.get('classification') != 'results':
            issues.append(dict(request_id=snapshot.get('request_id'), reason='trends_source_not_successful'))
            continue
        for topic in snapshot.get('topics') or []:
            saved = topic.get('numeric_trend_series')
            if saved is None:
                continue
            try:
                if (saved['query'] != snapshot['query'] or saved['region'] != (
                        snapshot.get('search_parameters') or {}).get('geo')
                        or saved['measurement'] != 'relative_interest_index_0_100'
                        or saved['time_range'] != (snapshot.get('search_parameters') or {}).get('time')
                        or not isinstance(saved['points'], list) or len(saved['points']) > 2000
                        or type(saved['point_count']) is not int
                        or saved['point_count'] != len(saved['points'])):
                    raise ValueError()
                previous = None
                points = []
                for point in saved['points']:
                    stamp = datetime.fromisoformat(point['timestamp'].replace('Z', '+00:00'))
                    if (stamp.tzinfo is None or previous is not None and stamp <= previous
                            or type(point['value']) is not int or not 0 <= point['value'] <= 100
                            or type(point['is_partial']) is not bool
                            or point.get('has_data') is not None and type(point['has_data']) is not bool):
                        raise ValueError()
                    previous = stamp
                    available = point.get('has_data') is not False
                    points.append(dict(timestamp=point['timestamp'], value=point['value'] if available else None,
                                       source_value=point['value'], is_partial=point['is_partial'],
                                       has_data=point.get('has_data'), availability='available' if available else 'not_observed'))
                series.append(dict(request_id=snapshot['request_id'], topic_id=topic['topic_observation_id'],
                    query=saved['query'], region=saved['region'], time_range=saved['time_range'],
                    observed_at=saved.get('observed_at'), source_response_hash=snapshot.get('source_response_hash'),
                    measurement=saved['measurement'], absolute_search_volume=None, points=points,
                    availability='available' if points else 'not_observed',
                    source_fields=copy.deepcopy(saved)))
            except (KeyError, ValueError, TypeError, AttributeError):
                issues.append(dict(request_id=snapshot.get('request_id'), reason='invalid_saved_trends_series'))
    available = bool(series) and any(value['points'] for value in series) and not issues
    return dict(kind='trends_series', availability='available' if available else 'unknown',
                series=series, issues=issues, combined_scale=False,
                source='saved_google_trends_keyword_observations', generated_points=False)
