"""Views of observed SERP modules; absence is not evidence of zero citations."""
from urllib.parse import urlsplit

from .serp_fields import normalize_serp_url, public_serp_url


def feature_view(record, kind):
    types = {'paa': {'people_also_ask', 'related_questions'},
             'aio_citations': {'ai_summary', 'ai_overview'}}[kind]
    features = (record.get('field_adaptation') or {}).get('features') or []
    observed = [feature for feature in features if feature.get('feature_type') in types]
    rows = []
    complete = True
    for feature in observed:
        identity = dict(request_id=feature['request_id'], feature_id=feature['feature_id'])
        if kind == 'paa':
            previous_count = len(rows)
            for child in feature.get('children') or []:
                question = child.get('title')
                if isinstance(question, str) and question.strip():
                    rows.append(dict(identity, question=question, answer=child.get('answer_text'),
                                     answer_availability=child.get('answer_availability', 'unknown'),
                                     source_url=child.get('target_url'), observed_order=child['ordinal']))
            if not feature.get('children') and feature.get('title'):
                rows.append(dict(identity, question=feature['title'], answer=None,
                                 answer_availability='unknown', source_url=None,
                                 observed_order=feature.get('observed_order')))
            if len(rows) == previous_count:
                complete = False
        else:
            complete = complete and feature.get('citation_availability') in ('available', 'true_zero')
            complete = complete and not feature.get('citations_partial')
            for order, url in enumerate(feature.get('citation_urls') or [], 1):
                if not isinstance(url, str) or not public_serp_url(url):
                    complete = False
                    continue
                canonical = normalize_serp_url(url)
                rows.append(dict(identity, order=order, domain=urlsplit(canonical).hostname,
                                 canonical_url=canonical, source_url=url))
    availability = ('unknown' if not observed or not complete else
                    'available' if rows else 'true_zero')
    return dict(kind=kind, availability=availability, items=rows,
                observation_count=len(observed), source='saved_serp_feature_observations',
                generated_citations=False, publisher_article_body_collected=False)
