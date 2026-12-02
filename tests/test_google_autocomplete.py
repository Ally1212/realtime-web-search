import copy
from datetime import datetime, timezone
import json
from pathlib import Path
from unittest.mock import MagicMock, Mock
from urllib.parse import urlencode

import pytest
import requests

from realtime.google_autocomplete import ENDPOINT, MAX_BYTES, collect, observation
from realtime.product import ProductError


def evidence(region='US'):
    return dict(exit_country=region, exit_verified_at=datetime.now(timezone.utc).isoformat(),
                verification_method='provider_exit_probe', egress_ref='a' * 64)


def saved(query='battery', suggestions=None, region='US', language='en'):
    proof = evidence(region)
    return observation([query, ['battery life'] if suggestions is None else suggestions],
        query=query, region=region, language=language, observed_at=datetime.now(timezone.utc).isoformat(),
        source_url=ENDPOINT + '?' + urlencode(dict(client='firefox', q=query, gl=region.lower(), hl=language)),
        exit_evidence=proof)


def transport(payload=None, status=200):
    response = MagicMock(status_code=status)
    response.__enter__.return_value = response
    response.url = ENDPOINT + '?' + urlencode(dict(client='firefox', q='battery', gl='us', hl='en'))
    response.iter_content.return_value = [json.dumps(['battery', ['battery life']] if payload is None else payload).encode()]
    session = Mock()
    session.get.return_value = response
    return session, response


def test_observed_suggestion_order_and_exact_text_are_not_search_volume():
    observed = saved(suggestions=['battery life', 'Battery life', 'battery price'])
    assert [item['observed_order'] for item in observed['items']] == [1, 2, 3]
    assert [item['suggestion'] for item in observed['items']] == ['battery life', 'Battery life', 'battery price']
    assert observed['measurement'] == 'observed_suggestion_order_not_search_volume'
    assert saved(suggestions=[])['availability'] == 'true_zero'


def test_real_sg_firefox_response_retains_auxiliary_fields_and_response_hash():
    payload = json.loads((Path(__file__).parent / 'fixtures/google-autocomplete-sg-20261128.json').read_text())
    proof = evidence('SG')
    result = observation(payload, query='sodium ion battery', region='SG', language='en',
        observed_at=datetime.now(timezone.utc).isoformat(), exit_evidence=proof,
        source_url=ENDPOINT + '?' + urlencode(dict(client='firefox', q='sodium ion battery', gl='sg', hl='en')))
    assert len(result['items']) == 10
    assert result['source_fields'] == payload
    assert result['source_response_hash'] == '76e44758c255feb8b5cd48a72a5d746655d1ca45335507e946b1e8a1c554eeb6'


@pytest.mark.parametrize('payload', [['different', ['battery life']], ['battery', ['']],
                                    ['battery', [1]], ['battery', ['x' * 1001]],
                                    {'suggestions': ['not a firefox response']}])
def test_malformed_or_wrong_query_never_becomes_successful_empty(payload):
    session, _ = transport(payload)
    with pytest.raises(ProductError) as error:
        collect(session, query='battery', verify=lambda *_: evidence())
    assert error.value.code == 'autocomplete_invalid_response'
    session.get.assert_called_once()


def test_source_request_locks_locale_and_does_not_follow_redirects_or_environment_proxy():
    session, _ = transport()
    observed = collect(session, query='battery', proxy_url='http://relay.test:1234', verify=lambda *_: evidence())
    assert observed['availability'] == 'available'
    assert session.trust_env is False
    kwargs = session.get.call_args.kwargs
    assert kwargs['params'] == dict(client='firefox', q='battery', gl='us', hl='en')
    assert kwargs['allow_redirects'] is False
    assert kwargs['proxies'] == {'http': 'http://relay.test:1234', 'https': 'http://relay.test:1234'}


def test_unsupported_locale_is_rejected_before_verification_and_transport():
    session, _ = transport()
    verify = Mock(return_value=evidence())
    with pytest.raises(ProductError) as error:
        collect(session, query='battery', region='unsupported', verify=verify)
    assert error.value.code == 'invalid_parameter'
    verify.assert_not_called()
    session.get.assert_not_called()


def test_wrong_exit_country_does_not_start_a_source_request():
    session, _ = transport()
    with pytest.raises(ProductError) as error:
        collect(session, query='battery', verify=lambda *_: evidence('HK'))
    assert error.value.code == 'google_region_mismatch'
    session.get.assert_not_called()


@pytest.mark.parametrize('status', [302, 403, 429, 500])
def test_source_failure_has_no_retry_or_invented_suggestions(status):
    session, _ = transport(status=status)
    with pytest.raises(ProductError) as error:
        collect(session, query='battery', verify=lambda *_: evidence())
    assert error.value.code == ('autocomplete_rate_limited' if status == 429 else 'autocomplete_source_error')
    session.get.assert_called_once()


def test_byte_limit_and_transport_failure_do_not_expose_provider_text():
    session, response = transport()
    response.iter_content.return_value = [b'x' * (MAX_BYTES + 1)]
    with pytest.raises(ProductError) as error:
        collect(session, query='battery', verify=lambda *_: evidence())
    assert error.value.code == 'autocomplete_response_too_large'
    session.get.side_effect = requests.Timeout('sensitive upstream details')
    with pytest.raises(ProductError) as error:
        collect(session, query='battery', verify=lambda *_: evidence())
    assert error.value.code == 'autocomplete_transport_unknown'
    assert 'sensitive' not in str(error.value)


def test_region_drift_or_wrong_final_host_is_rejected():
    session, response = transport()
    for mutate in ('country', 'host'):
        proof = copy.deepcopy(evidence())
        if mutate == 'country':
            proof['exit_country'] = 'HK'
        else:
            response.url = response.url.replace('suggestqueries.google.com', 'google.com.hk')
        with pytest.raises(ProductError):
            collect(session, query='battery', verify=lambda *_: proof)
