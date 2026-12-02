import copy
from datetime import datetime, timedelta, timezone

import pytest

from realtime.discovery import GoogleBlocked
from realtime.google_serp_locale import validate_locale

NOW = datetime(2026, 11, 28, 12, tzinfo=timezone.utc)


def observed():
    return dict(query=dict(text='battery', region='US', lang='EN'), meta={'serp_locale': dict(
        version='google-serp-locale-1', final_url='https://www.google.com/search?q=battery&gl=us&hl=en',
        exit_country='US', exit_verified_at=NOW.isoformat(), verification_method='provider_exit_probe',
        egress_ref='a' * 64)})


def test_observed_country_final_search_url_and_request_echo_are_all_required():
    assert validate_locale(observed(), 'US', 'en', now=NOW)['status'] == 'verified'
    with pytest.raises(GoogleBlocked) as error:
        validate_locale(dict(query=dict(region='US', lang='EN')), 'US', 'en', now=NOW)
    assert error.value.reason == 'serp_locale_unverified'


@pytest.mark.parametrize('suffix', ['&start=10', '&start=0&start=10', '&start=', '&start=-10'])
def test_first_page_must_not_be_a_later_or_ambiguous_page(suffix):
    payload = observed()
    payload['meta']['serp_locale']['final_url'] += suffix
    with pytest.raises(GoogleBlocked, match='serp_page1_blocked'):
        validate_locale(payload, 'US', 'en', now=NOW)


def test_second_page_has_to_prove_its_own_offset():
    payload = observed()
    with pytest.raises(GoogleBlocked, match='serp_locale_unverified'):
        validate_locale(payload, 'US', 'en', page=2, now=NOW)
    payload['meta']['serp_locale']['final_url'] += '&start=10'
    assert validate_locale(payload, 'US', 'en', page=2, now=NOW)['page'] == 2


@pytest.mark.parametrize('changes', [
    {'final_url': 'https://www.google.com.hk/search?q=battery&gl=us&hl=en'},
    {'final_url': 'https://www.google.com/search?q=battery&gl=hk&hl=en'},
    {'final_url': 'https://www.google.com/search?q=battery&gl=us&gl=hk&hl=en'},
    {'final_url': 'https://www.google.com/search?q=battery&gl=us&hl=zh'},
    {'final_url': 'https://www.google.com/search?q=different&gl=us&hl=en'},
    {'final_url': 'https://www.google.com.attacker.test/search?q=battery&gl=us&hl=en'},
    {'final_url': 'https://user:secret@www.google.com/search?q=battery&gl=us&hl=en'},
    {'final_url': 'https://www.google.com:8443/search?q=battery&gl=us&hl=en'},
    {'exit_country': 'HK'},
])
def test_drift_and_ambiguous_conditions_fail_closed(changes):
    payload = observed()
    payload['meta']['serp_locale'].update(changes)
    with pytest.raises(GoogleBlocked) as error:
        validate_locale(payload, 'US', 'en', now=NOW)
    assert error.value.reason == 'google_region_mismatch'


@pytest.mark.parametrize('changes', [
    {'verification_method': 'requested_region_parameter'},
    {'exit_verified_at': (NOW - timedelta(days=1, seconds=1)).isoformat()},
    {'exit_verified_at': (NOW + timedelta(seconds=1)).isoformat()},
    {'exit_verified_at': '2026-11-28T12:00:00'},
    {'egress_ref': 'proxy credentials are not an identity hash'},
])
def test_unverified_or_stale_exit_inventory_is_not_region_proof(changes):
    payload = observed()
    payload['meta']['serp_locale'].update(changes)
    before = copy.deepcopy(payload)
    with pytest.raises(GoogleBlocked) as error:
        validate_locale(payload, 'US', 'en', now=NOW)
    assert error.value.reason == 'serp_locale_unverified'
    assert payload == before
