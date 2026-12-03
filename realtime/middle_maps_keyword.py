"""Review source adaptation for the existing keyword task runner."""
from __future__ import annotations

from .google_local_jobs import parameters
from .middle_ingest import canonical_hash
from .middle_keyword import KeywordTaskError, timestamp
from .product import ProductError


CHINESE_MAPS_LOCALES = {'HK': 'zh-hant', 'TW': 'zh-hant', 'CN': 'zh-hans'}
CHINESE_LANGUAGE_ALIASES = {'zh-cn': 'zh-hans', 'zh-hk': 'zh-hant', 'zh-tw': 'zh-hant'}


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


def review_feed(result, term):
    coverage = result.get('coverage') or {}
    places = result.get('places')
    if (not isinstance(places, list) or coverage.get('provider_timed_out') is not False
            or coverage.get('truncated') is not False or coverage.get('coverage_complete') is not True):
        raise KeywordTaskError('google_maps_places_unconfirmed', retry=True)
    if not places and not (type(coverage.get('provider_occurrence_count')) is int
                           and coverage['provider_occurrence_count'] > 0
                           and coverage['provider_occurrence_count'] == coverage.get('out_of_radius_occurrence_count')):
        raise KeywordTaskError('google_maps_places_unconfirmed', retry=True)
    items = []
    for place in places:
        raw = place.get('source_fields') or {}
        count = raw.get('review_count')
        if (type(count) is not int or count < 0
                or (count == 0 and raw.get('review_count_explicit_zero') is not True)):
            raise KeywordTaskError('google_maps_review_count_unknown', retry=True)
        reviews = {}
        for field in ('user_reviews', 'user_reviews_extended'):
            values = raw.get(field) or []
            if not isinstance(values, list):
                raise KeywordTaskError('google_maps_reviews_unconfirmed', retry=True)
            for review in values:
                if not isinstance(review, dict) or not isinstance(review.get('review_id'), str) or not review['review_id']:
                    raise KeywordTaskError('google_maps_review_identity_unknown', retry=True)
                identity = review['review_id']
                if identity in reviews and reviews[identity].get('published_at') != review.get('published_at'):
                    raise KeywordTaskError('google_maps_review_identity_conflict', retry=True)
                reviews.setdefault(identity, review)
        if len(reviews) != count:
            raise KeywordTaskError('google_maps_reviews_unconfirmed', retry=True)
        if not isinstance(place.get('data_id'), str) or not place['data_id'] or not place.get('google_maps_uri'):
            raise KeywordTaskError('google_maps_place_identity_unknown', retry=True)
        for identity, review in reviews.items():
            published = review.get('published_at')
            try:
                timestamp(published)
            except (ValueError, OverflowError):
                raise KeywordTaskError('google_maps_publication_unknown', retry=True) from None
            text = review.get('text_original') or review.get('Description')
            rating = review.get('rating_float') or review.get('Rating')
            items.append(dict(
                title=place.get('name'), link=place['google_maps_uri'], date=published,
                content_type='review', identity_seed=canonical_hash([place['data_id'], identity]),
                source_fields=dict(place_data_id=place['data_id'], review_id=identity, rating=rating),
                snippet=text if isinstance(text, str) else None,
                publication_basis='google_maps_review_published_at', matched_term=term,
            ))
    return dict(news_results=items, feed_parse_issues=[])
