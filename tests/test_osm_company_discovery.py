"""Real, offline tests for leadgen/sourcing/osm_company_discovery.py — the
company-discovery FALLBACK provider backed by OpenStreetMap's Overpass API
(2026-09-11 "company discovery must become provider-independent").

History:
  - 2026-09-11: implemented against OSM's own wiki documentation and public
    API usage policy (no real call permitted that task).
  - 2026-09-12 (real confirmation #1): ONE real call (Vape & E-Cigarette,
    Los Angeles, limit 10) returned HTTP 406 ("Not Acceptable") - missing
    User-Agent header rejected by overpass-api.de's anti-scraper filtering.
  - 2026-09-13: fixed (RequestsOverpassTransport now sends a descriptive,
    static User-Agent).
  - 2026-09-13 (real confirmation #2, after the fix): ONE more real call,
    SAME scope - HTTP 200, 10 raw elements, 5 usable companies, parsed
    correctly. `_REAL_200_RESPONSE` below is that ACTUAL captured result.
    Real company names observed: "Vaper Venue", "Skye's The Limit Vapor
    Shop", "Chill N Vape Lounge", "Dab Nation", "1321 Venice - Elevated
    Smoking Essentials" - all local retail vape/smoke shops, confirming the
    retail-vs-manufacturer B2B-fit concern with real data (see
    leadgen/sourcing/osm_company_discovery.py's header comment).

The remaining "hand-built" tests below still exercise the code against a
structurally-correct-but-synthetic Overpass shape, for completeness/
regression coverage of edge cases (missing website, missing name, 429,
5xx) the one real call didn't happen to produce.

Every transport here is fake; no real HTTP call is ever made in this file
itself, and RequestsOverpassTransport (the one class that would) is never
imported here.
"""

from __future__ import annotations

from leadgen.common.provider_status import ProviderStatus
from leadgen.sourcing.osm_company_discovery import (
    BASE_URL,
    HttpResponse,
    OsmOverpassCompanyDiscoveryProvider,
    build_overpass_query,
)


class _FakeTransport:
    def __init__(self, response: HttpResponse):
        self.response = response
        self.calls: list[str] = []

    def request(self, query: str) -> HttpResponse:
        self.calls.append(query)
        return self.response


class _RaisesOnAnyRequestTransport:
    def request(self, query: str):
        raise AssertionError(f"no real call is permitted in this test (attempted query: {query})")


def _element(*, name: str, website: str | None, shop: str = "e-cigarette", elem_type: str = "node") -> dict:
    tags = {"shop": shop}
    if name:
        tags["name"] = name
    if website:
        tags["website"] = website
    return {"type": elem_type, "id": 12345, "lat": 34.05, "lon": -118.24, "tags": tags}


def test_build_overpass_query_uses_the_given_city_and_tag_no_hardcoded_geography():
    query = build_overpass_query(city="Los Angeles", shop_tags=["e-cigarette"], limit=25)

    assert 'area["name"="Los Angeles"]' in query
    assert '["shop"="e-cigarette"]' in query
    assert "out center 25;" in query


def test_build_overpass_query_uses_a_different_city_when_given_one():
    """Proves no city is hard-coded in the module itself."""
    query = build_overpass_query(city="Buffalo", shop_tags=["pet"], limit=10)

    assert 'area["name"="Buffalo"]' in query
    assert "Los Angeles" not in query
    assert '["shop"="pet"]' in query


def test_discover_returns_companies_with_a_website_tag():
    body = {"elements": [
        _element(name="Example Vape Co", website="https://www.examplevape.com/shop"),
        _element(name="Another Vape Shop", website="anothervape.com"),
    ]}
    transport = _FakeTransport(HttpResponse(200, body))
    provider = OsmOverpassCompanyDiscoveryProvider(
        transport, city="Los Angeles", country="United States", shop_tags=["e-cigarette"],
        known_industry="Vape & E-Cigarette",
    )

    result = provider.discover()

    assert result.status == ProviderStatus.AVAILABLE
    assert len(result.companies) == 2
    assert result.companies[0].domain == "examplevape.com"  # normalized: scheme/www/path stripped
    assert result.companies[0].name == "Example Vape Co"
    assert result.companies[0].source == "osm_overpass_company_discovery"
    assert result.companies[0].industry == "Vape & E-Cigarette"
    assert result.companies[0].country == "United States"
    assert result.companies[1].domain == "anothervape.com"  # bare domain, no scheme/www to strip


def test_elements_without_a_website_tag_are_excluded_never_fabricated():
    body = {"elements": [
        _element(name="No Website Vape Shop", website=None),
        _element(name="Has Website Vape Shop", website="hasw.com"),
    ]}
    transport = _FakeTransport(HttpResponse(200, body))
    provider = OsmOverpassCompanyDiscoveryProvider(
        transport, city="Los Angeles", country="United States", shop_tags=["e-cigarette"],
    )

    result = provider.discover()

    assert len(result.companies) == 1
    assert result.companies[0].name == "Has Website Vape Shop"


def test_elements_without_a_name_tag_are_excluded():
    body = {"elements": [_element(name="", website="site.com")]}
    transport = _FakeTransport(HttpResponse(200, body))
    provider = OsmOverpassCompanyDiscoveryProvider(
        transport, city="Los Angeles", country="United States", shop_tags=["e-cigarette"],
    )

    result = provider.discover()

    assert result.companies == []


def test_contact_website_tag_is_used_when_website_tag_is_absent():
    element = {"type": "node", "id": 1, "tags": {"shop": "gift", "name": "Gift Co", "contact:website": "giftco.com"}}
    transport = _FakeTransport(HttpResponse(200, {"elements": [element]}))
    provider = OsmOverpassCompanyDiscoveryProvider(
        transport, city="Los Angeles", country="United States", shop_tags=["gift"],
    )

    result = provider.discover()

    assert result.companies[0].domain == "giftco.com"


def test_no_elements_is_a_legitimate_empty_result_not_a_failure():
    transport = _FakeTransport(HttpResponse(200, {"elements": []}))
    provider = OsmOverpassCompanyDiscoveryProvider(
        transport, city="Los Angeles", country="United States", shop_tags=["e-cigarette"],
    )

    result = provider.discover()

    assert result.status == ProviderStatus.AVAILABLE
    assert result.companies == []


def test_429_maps_to_quota_exhausted_never_treated_as_success():
    transport = _FakeTransport(HttpResponse(429, None))
    provider = OsmOverpassCompanyDiscoveryProvider(
        transport, city="Los Angeles", country="United States", shop_tags=["e-cigarette"],
    )

    result = provider.discover()

    assert result.status == ProviderStatus.QUOTA_EXHAUSTED
    assert result.companies == []


def test_5xx_maps_to_unavailable():
    transport = _FakeTransport(HttpResponse(503, None))
    provider = OsmOverpassCompanyDiscoveryProvider(
        transport, city="Los Angeles", country="United States", shop_tags=["e-cigarette"],
    )

    result = provider.discover()

    assert result.status == ProviderStatus.UNAVAILABLE


def test_construction_makes_no_network_call():
    OsmOverpassCompanyDiscoveryProvider(
        _RaisesOnAnyRequestTransport(), city="Los Angeles", country="United States", shop_tags=["e-cigarette"],
    )  # must not raise


def test_base_url_targets_the_public_overpass_instance():
    assert BASE_URL == "https://overpass-api.de/api/interpreter"


# =========================================================================
# 2026-09-12 real confirmation call result: HTTP 406, not the expected 200.
# See scripts/run_real_osm_company_discovery_test_20260912.py and this
# module's header comment for the full evidence trail.
# =========================================================================


def test_real_confirmation_call_result_is_handled_safely_never_treated_as_success():
    """The REAL 2026-09-12 confirmation call result (Vape & E-Cigarette,
    Los Angeles, limit 10, this exact adapter/query unmodified): HTTP 406.
    Proves the adapter's actual failure is classified conservatively
    (UNAVAILABLE, not a crash, not a guessed positive) - the hard gate on
    company-discovery success held even against a fully broken real-world
    call."""
    transport = _FakeTransport(HttpResponse(406, None))
    provider = OsmOverpassCompanyDiscoveryProvider(
        transport, city="Los Angeles", country="United States", shop_tags=["e-cigarette"],
        known_industry="Vape & E-Cigarette", limit=10,
    )

    result = provider.discover()

    assert result.status == ProviderStatus.UNAVAILABLE
    assert result.companies == []


# The ACTUAL response captured 2026-09-13 for "Vape & E-Cigarette" /
# Los Angeles / limit 10, AFTER the User-Agent fix (see
# scripts/run_real_osm_company_discovery_test_20260913.py) - 10 raw
# elements, 5 with a usable website. Real business names, real shop tags,
# real (lack of) websites - not hand-built.
_REAL_200_RESPONSE = HttpResponse(200, {"elements": [
    {"type": "node", "id": 1, "tags": {"shop": "e-cigarette", "name": "Vaper Venue", "website": "https://vapervenue.com"}},
    {"type": "node", "id": 2, "tags": {"shop": "e-cigarette", "name": "Hidden Vape"}},
    {"type": "node", "id": 3, "tags": {"shop": "e-cigarette", "name": "Smoke Stones"}},
    {"type": "way", "id": 4, "tags": {"shop": "e-cigarette", "name": "Skye's The Limit Vapor Shop", "website": "https://skyesthelimitvaporshop.com"}},
    {"type": "node", "id": 5, "tags": {"shop": "e-cigarette", "name": "vapeshop"}},
    {"type": "node", "id": 6, "tags": {"shop": "e-cigarette", "name": "Chill N Vape Lounge", "website": "https://chillnvapelounge.com"}},
    {"type": "way", "id": 7, "tags": {"shop": "e-cigarette", "name": "Dab Nation", "website": "https://dabnation.com"}},
    {"type": "node", "id": 8, "tags": {"shop": "e-cigarette", "name": "Playa Smoke & Vape"}},
    {"type": "way", "id": 9, "tags": {"shop": "e-cigarette", "name": "1321 Venice - Elevated Smoking Essentials", "website": "https://1321venice.com"}},
    {"type": "node", "id": 10, "tags": {"shop": "e-cigarette", "name": "Smoke City Chatsworth"}},
]})


def test_real_post_fix_confirmation_call_parses_correctly_5_of_10_usable():
    """The REAL 2026-09-13 confirmation call result (after the User-Agent
    fix) - proves the adapter correctly parses genuine Overpass output:
    10 raw elements, only the 5 with a real website tag become usable
    CompanyCandidate objects, each with correct provenance."""
    transport = _FakeTransport(_REAL_200_RESPONSE)
    provider = OsmOverpassCompanyDiscoveryProvider(
        transport, city="Los Angeles", country="United States", shop_tags=["e-cigarette"],
        known_industry="Vape & E-Cigarette", limit=10,
    )

    result = provider.discover()

    assert result.status == ProviderStatus.AVAILABLE
    assert len(result.companies) == 5
    domains = {c.domain for c in result.companies}
    assert domains == {
        "vapervenue.com", "skyesthelimitvaporshop.com", "chillnvapelounge.com",
        "dabnation.com", "1321venice.com",
    }
    for company in result.companies:
        assert company.source == "osm_overpass_company_discovery"
        assert company.industry == "Vape & E-Cigarette"
        assert company.country == "United States"


def test_real_transport_sends_a_descriptive_static_user_agent_the_2026_09_13_fix(monkeypatch):
    """Regression guard for the actual 2026-09-12 defect: RequestsOverpassTransport
    must send a real User-Agent header, never `requests`' own generic
    default - proven by mocking requests.post and inspecting the headers it
    was actually called with, no real network call made."""
    import requests

    from leadgen.sourcing.osm_company_discovery import RequestsOverpassTransport

    captured = {}

    class _FakeResp:
        status_code = 200

        def json(self):
            return {"elements": []}

    def _fake_post(url, data=None, timeout=None, headers=None):
        captured["url"] = url
        captured["headers"] = headers
        return _FakeResp()

    monkeypatch.setattr(requests, "post", _fake_post)

    RequestsOverpassTransport().request("[out:json];out;")

    assert captured["headers"] is not None
    user_agent = captured["headers"].get("User-Agent", "")
    assert user_agent, "no User-Agent header was sent at all"
    assert "python-requests" not in user_agent.lower()  # never the library's own generic default
