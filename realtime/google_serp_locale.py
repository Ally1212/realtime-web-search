"""Validate observed search locale, never treating requested hints as proof."""
from datetime import datetime, timezone
import re
from urllib.parse import parse_qs, urlsplit

from .discovery import GoogleBlocked

GOOGLE_HOSTS = {
    'US': {'google.com', 'www.google.com'},
    'GB': {'google.co.uk', 'www.google.co.uk'},
    'CA': {'google.ca', 'www.google.ca'},
    'AU': {'google.com.au', 'www.google.com.au'},
    'DE': {'google.de', 'www.google.de'},
    'FR': {'google.fr', 'www.google.fr'},
    'ES': {'google.es', 'www.google.es'},
    'JP': {'google.co.jp', 'www.google.co.jp'},
    'IN': {'google.co.in', 'www.google.co.in'},
    'SG': {'google.com.sg', 'www.google.com.sg'},
    'HK': {'google.com.hk', 'www.google.com.hk'},
    'TW': {'google.com.tw', 'www.google.com.tw'},
}
VERIFICATION_METHODS = {'provider_exit_probe', 'pinned_geo_database', 'approved_exit_inventory'}


def validate_locale(payload, region, language, *, page=1, now=None):
    try:
        evidence = payload['meta']['serp_locale']
        if not isinstance(evidence, dict) or evidence.get('version') != 'google-serp-locale-1':
            raise KeyError('version')
        final = urlsplit(evidence['final_url'])
        allowed = GOOGLE_HOSTS.get(region, set()) | GOOGLE_HOSTS['US']
        if (final.scheme != 'https' or final.hostname not in allowed or final.username or final.password
                or final.port not in (None, 443) or final.path != '/search' or final.fragment):
            raise GoogleBlocked('google_region_mismatch')
        effective = parse_qs(final.query, keep_blank_values=True)
        if (effective.get('gl') != [region.lower()] or effective.get('hl') != [language]
                or evidence['exit_country'] != region):
            raise GoogleBlocked('google_region_mismatch')
        if type(page) is not int or page < 1:
            raise ValueError('invalid page')
        expected_start = str((page - 1) * 10)
        if effective.get('start', ['0']) != [expected_start]:
            raise GoogleBlocked('serp_page1_blocked' if page == 1 else 'serp_locale_unverified')
        if (evidence['verification_method'] not in VERIFICATION_METHODS
                or not isinstance(evidence.get('egress_ref'), str)
                or not re.fullmatch('[a-f0-9]{64}', evidence['egress_ref'])):
            raise KeyError('verification_method')
        observed = datetime.fromisoformat(evidence['exit_verified_at'].replace('Z', '+00:00'))
        clock = now or datetime.now(timezone.utc)
        if observed.tzinfo is None or not 0 <= (clock - observed).total_seconds() <= 86400:
            raise KeyError('exit_verified_at')
        echo = payload['query']
        if (str(echo['region']).upper() != region or str(echo['lang']).lower() != language
                or effective.get('q') != [echo['text']]):
            raise GoogleBlocked('google_region_mismatch')
        return dict(version=evidence['version'], final_url=evidence['final_url'],
                    exit_country=region, exit_verified_at=observed.isoformat(),
                    verification_method=evidence['verification_method'], egress_ref=evidence['egress_ref'],
                    requested_region=region, requested_language=language, page=page, status='verified')
    except GoogleBlocked:
        raise
    except (KeyError, ValueError, TypeError, AttributeError):
        raise GoogleBlocked('serp_locale_unverified') from None
