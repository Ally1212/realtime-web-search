"""Review source adaptation for the existing keyword task runner."""
from __future__ import annotations

from .google_local_jobs import parameters
from .middle_ingest import canonical_hash
from .middle_keyword import KeywordTaskError, timestamp
from .product import ProductError


CHINESE_MAPS_LOCALES = {'HK': 'zh-hant', 'TW': 'zh-hant', 'CN': 'zh-hans'}
CHINESE_LANGUAGE_ALIASES = {'zh-cn': 'zh-hans', 'zh-hk': 'zh-hant', 'zh-tw': 'zh-hant'}
VISIBLE_COVERAGE_WARNINGS = frozenset({
    'google_maps_places_unconfirmed', 'google_maps_reviews_unconfirmed',
    'google_maps_review_count_unknown', 'google_maps_review_identity_unknown',
    'google_maps_review_identity_conflict', 'google_maps_place_identity_unknown',
    'google_maps_publication_unknown',
})
VISIBLE_COMPLETION_MESSAGE = '本次可见结果采集已完成；地点或评论覆盖有限，未推进完整采集水位'


def completion_policy():
    from .maps_provider import config
    policy = config().get('keyword_completion_policy', 'strict')
    if policy not in ('strict', 'visible_results'):
        raise ValueError('Invalid Maps keyword completion policy')
    return policy


def visible_coverage_warnings(state):
    if (state['task'].get('source_platform') != 'google_maps'
            or state.get('maps_completion_policy') != 'visible_results'):
        return None
    coverage = state.get('maps_coverage') or {}
    warnings = {state.get('window_error')}
    for term in coverage.values():
        if (not isinstance(term, dict)
                or (term.get('coverage') or {}).get('provider_timed_out') is not False):
            return None
        if term.get('error'):
            warnings.add(term['error'])
        if not state.get('rows'):
            window = term.get('visible_review_window') or {}
            count = window.get('verified_reviews')
            if type(count) is not int or count < 1 or window.get('at_or_before_since') != count:
                return None
    if not coverage or not warnings or warnings - VISIBLE_COVERAGE_WARNINGS:
        return None
    return sorted(warnings)


def search_parameters(payload, term):
    options = payload.get('options', {})
    legacy = payload.get('source_options', {})
    if (any(not isinstance(value, dict) or set(value) - {'city', 'location', 'radius_m', 'max_places'}
            for value in (options, legacy)) or payload.get('conditions')):
        raise KeywordTaskError('invalid_maps_keyword_options')
    if options and legacy and canonical_hash(options) != canonical_hash(legacy):
        raise KeywordTaskError('invalid_maps_keyword_options')
    options = options or legacy
    region, language = payload.get('region'), payload.get('language')
    if ((region is not None and not isinstance(region, str))
            or (language is not None and not isinstance(language, str))):
        raise KeywordTaskError('invalid_keyword_locale')
    language = (language or '').lower()
    language = CHINESE_LANGUAGE_ALIASES.get(language, language)
    region = (region or '').upper() or {'zh': 'SG', 'zh-hans': 'SG', 'zh-hant': 'HK'}.get(language, 'US')
    if not language:
        language = CHINESE_MAPS_LOCALES.get(region, 'en')
    elif language == 'zh':
        language = CHINESE_MAPS_LOCALES.get(region, 'zh-hans')
    provider_language = 'zh' if language in ('zh-hans', 'zh-hant') else language
    try:
        result = parameters(dict(options, query=term, region=region, language=provider_language))
    except ProductError as exc:
        raise KeywordTaskError('invalid_maps_keyword_options') from exc
    if not result['location'] and not result['city']:
        from .maps_location import location_text
        try:
            inferred = location_text(term)
            if not 1 <= len(inferred) <= 200 or any(ord(char) < 32 for char in inferred):
                raise KeywordTaskError('invalid_maps_keyword_options')
            result.update(city=inferred, geocode_region=(payload.get('region') or '').upper())
        except ProductError as exc:
            raise KeywordTaskError('maps_keyword_location_required') from exc
    return result, f'{region}:{language}'


def review_feed(result, term, *, keep_partial=False):
    coverage = result.get('coverage') or {}
    places = result.get('places')
    timed_out = coverage.get('provider_timed_out')
    partial = keep_partial and (timed_out is True or (timed_out is False and (
        coverage.get('truncated') is True or coverage.get('coverage_complete') is False)))
    coverage_error = ('maps_timeout' if timed_out else 'google_maps_places_unconfirmed') if partial else None
    if (not isinstance(places, list) or (not partial and (
            timed_out is not False or coverage.get('truncated') is not False
            or coverage.get('coverage_complete') is not True))):
        raise KeywordTaskError('google_maps_places_unconfirmed', retry=True)
    if not places and not partial and not (type(coverage.get('provider_occurrence_count')) is int
                                           and coverage['provider_occurrence_count'] > 0
                                           and coverage['provider_occurrence_count'] == coverage.get(
                                               'out_of_radius_occurrence_count')):
        raise KeywordTaskError('google_maps_places_unconfirmed', retry=True)

    def mark_incomplete(error):
        nonlocal coverage_error
        if not keep_partial:
            raise KeywordTaskError(error, retry=True) from None
        coverage_error = coverage_error or error

    items = []
    review_collection_limits = []
    for place in places:
        raw = place.get('source_fields') or {}
        count = raw.get('review_count')
        count_known = type(count) is int and (count > 0 or (
            count == 0 and raw.get('review_count_explicit_zero') is True))
        if not count_known:
            mark_incomplete('google_maps_review_count_unknown')
        reviews = {}
        conflicts = set()
        for field in ('user_reviews', 'user_reviews_extended'):
            values = raw.get(field) or []
            if not isinstance(values, list):
                mark_incomplete('google_maps_reviews_unconfirmed')
                continue
            for review in values:
                if not isinstance(review, dict) or not isinstance(review.get('review_id'), str) or not review['review_id']:
                    mark_incomplete('google_maps_review_identity_unknown')
                    continue
                identity = review['review_id']
                if identity in reviews and reviews[identity].get('published_at') != review.get('published_at'):
                    mark_incomplete('google_maps_review_identity_conflict')
                    conflicts.add(identity)
                reviews.setdefault(identity, review)
        if count_known and len(reviews) != count:
            mark_incomplete('google_maps_reviews_unconfirmed')
        if not isinstance(place.get('data_id'), str) or not place['data_id'] or not place.get('google_maps_uri'):
            mark_incomplete('google_maps_place_identity_unknown')
            continue
        collection = raw.get('review_collection')
        if isinstance(collection, dict) and (
                collection.get('status') == 'limited' or collection.get('reason') == 'limited_view'):
            mark_incomplete('google_maps_reviews_unconfirmed')
            limit = dict(place_data_id=place['data_id'], status='limited')
            if collection.get('reason') == 'limited_view':
                limit['reason'] = 'limited_view'
            review_collection_limits.append(limit)
        for identity, review in reviews.items():
            if identity in conflicts:
                continue
            published = review.get('published_at')
            try:
                timestamp(published)
            except (ValueError, OverflowError):
                mark_incomplete('google_maps_publication_unknown')
                continue
            text = review.get('text_original') or review.get('Description')
            rating = review.get('rating_float') or review.get('Rating')
            items.append(dict(
                title=place.get('name'), link=place['google_maps_uri'], date=published,
                content_type='review', identity_seed=canonical_hash([place['data_id'], identity]),
                source_fields=dict(place_data_id=place['data_id'], review_id=identity, rating=rating),
                snippet=text if isinstance(text, str) else None,
                publication_basis='google_maps_review_published_at', matched_term=term,
            ))
    feed = dict(news_results=items, feed_parse_issues=[])
    if coverage_error:
        feed['coverage_error'] = coverage_error
    if review_collection_limits:
        feed['review_collection_limits'] = review_collection_limits
    return feed
