from realtime.google_serp_features import feature_view


def record(feature_type, **changes):
    return {'field_adaptation': {'features': [dict(feature_type=feature_type, feature_id='feature',
        request_id='request', **changes)]}}


def test_paa_preserves_observed_question_without_inventing_answer():
    result = feature_view(record('people_also_ask', children=[dict(title='What is a sodium battery?',
        ordinal=1, answer_text=None, answer_availability='unknown', target_url='https://example.org/a')]), 'paa')
    assert result['availability'] == 'available'
    assert result['items'][0]['question'] == 'What is a sodium battery?'
    assert result['items'][0]['answer'] is None
    assert result['items'][0]['request_id'] == 'request'


def test_aio_only_returns_explicit_citations_not_generic_feature_links():
    unknown = feature_view(record('ai_summary', citation_availability='unknown',
        target_urls=['https://not-a-citation.example/']), 'aio_citations')
    assert unknown['availability'] == 'unknown'
    assert unknown['items'] == []
    observed = feature_view(record('ai_summary', citation_availability='available', citations_partial=False,
        citation_urls=['https://example.org/a?utm_source=google']), 'aio_citations')
    assert observed['availability'] == 'available'
    assert observed['items'][0]['domain'] == 'example.org'
    assert observed['items'][0]['canonical_url'] == 'https://example.org/a'
    assert observed['items'][0]['source_url'] == 'https://example.org/a?utm_source=google'


def test_explicit_zero_and_unobserved_module_are_different():
    assert feature_view({}, 'aio_citations')['availability'] == 'unknown'
    assert feature_view(record('ai_summary', citation_availability='true_zero', citation_urls=[]),
                        'aio_citations')['availability'] == 'true_zero'
    assert feature_view(record('people_also_ask', children=[]), 'paa')['availability'] == 'unknown'


def test_malformed_citation_never_becomes_successful_empty():
    result = feature_view(record('ai_overview', citation_availability='available',
        citation_urls=['http://localhost/private']), 'aio_citations')
    assert result['availability'] == 'unknown'
    assert result['items'] == []
