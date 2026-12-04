"""Real tests for leadgen/sourcing/la_open_data_company_discovery.py's
LaOpenDataCompanyDiscoveryProvider (2026-09-16 "genuinely solve the Hunter
operational dependency" task). No real HTTP call anywhere in this file
except the fixture capturing the actual 2026-09-16 real confirmation call's
response (see scripts/run_real_la_open_data_company_discovery_test_20260916.py).
"""

from __future__ import annotations

from leadgen.common.provider_status import ProviderStatus
from leadgen.sourcing.la_open_data_company_discovery import (
    HttpResponse,
    LaOpenDataCompanyDiscoveryProvider,
    _classify_status,
    build_soql_params,
)


class _FakeTransport:
    def __init__(self, response: HttpResponse):
        self.response = response
        self.calls: list[dict] = []

    def request(self, params):
        self.calls.append(params)
        return self.response


def test_status_classification_matches_documented_socrata_codes():
    assert _classify_status(200) == ProviderStatus.AVAILABLE
    assert _classify_status(429) == ProviderStatus.QUOTA_EXHAUSTED
    assert _classify_status(400) == ProviderStatus.INVALID_REQUEST
    assert _classify_status(500) == ProviderStatus.UNAVAILABLE
    assert _classify_status(599) == ProviderStatus.UNAVAILABLE


def test_build_soql_params_scopes_city_naics_and_active_only():
    params = build_soql_params(city="Los Angeles", naics_codes=["339930"], limit=25)

    assert "upper(city) = upper('Los Angeles')" in params["$where"]
    assert "naics in ('339930')" in params["$where"]
    assert "location_end_date IS NULL" in params["$where"]
    assert params["$limit"] == "25"


def test_soql_string_literal_escaping():
    """A city name containing a single quote must not break the SoQL
    query (SoQL's documented escaping: double the embedded quote)."""
    params = build_soql_params(city="O'Fallon", naics_codes=["339930"])
    assert "upper('O''Fallon')" in params["$where"]


def test_no_domain_is_ever_fabricated():
    """This dataset never supplies a website - every returned candidate
    must have domain=None, never a guessed one."""
    rows = [{"business_name": "Example Toy Co", "location_account": "123-456"}]
    transport = _FakeTransport(HttpResponse(status_code=200, json_body=rows))
    provider = LaOpenDataCompanyDiscoveryProvider(
        transport, city="Los Angeles", naics_codes=["339930"], known_industry="Toys & Games",
    )

    result = provider.discover()

    assert len(result.companies) == 1
    assert result.companies[0].domain is None
    assert result.companies[0].name == "Example Toy Co"
    assert result.companies[0].source == "la_open_data_company_discovery"
    assert result.companies[0].source_record_id == "123-456"
    assert result.companies[0].country == "United States"
    assert result.companies[0].industry == "Toys & Games"


def test_prefers_dba_name_over_legal_business_name():
    rows = [{"business_name": "EXAMPLE TOY CO LLC", "dba_name": "Example Toys", "location_account": "1"}]
    transport = _FakeTransport(HttpResponse(status_code=200, json_body=rows))
    provider = LaOpenDataCompanyDiscoveryProvider(transport, city="Los Angeles", naics_codes=["339930"])

    result = provider.discover()

    assert result.companies[0].name == "Example Toys"


def test_row_with_no_usable_name_is_skipped_not_fabricated():
    rows = [{"business_name": "", "dba_name": "", "location_account": "1"}]
    transport = _FakeTransport(HttpResponse(status_code=200, json_body=rows))
    provider = LaOpenDataCompanyDiscoveryProvider(transport, city="Los Angeles", naics_codes=["339930"])

    result = provider.discover()

    assert result.companies == []
    assert result.status == ProviderStatus.AVAILABLE  # empty is a legitimate result, not a failure


def test_non_200_response_returns_empty_never_fabricated_success():
    transport = _FakeTransport(HttpResponse(status_code=500, json_body=None))
    provider = LaOpenDataCompanyDiscoveryProvider(transport, city="Los Angeles", naics_codes=["339930"])

    result = provider.discover()

    assert result.status == ProviderStatus.UNAVAILABLE
    assert result.companies == []


def test_known_industry_is_stamped_from_the_search_filter_never_inferred():
    """Two different searches, two different known_industry values - proves
    the stamped industry is a fact from the CALLER's search intent, not
    something read out of the row's own content."""
    rows = [{"business_name": "Same Shape Row Co", "location_account": "1"}]

    toys_provider = LaOpenDataCompanyDiscoveryProvider(
        _FakeTransport(HttpResponse(200, rows)), city="Los Angeles", naics_codes=["339930"], known_industry="Toys & Games",
    )
    stationery_provider = LaOpenDataCompanyDiscoveryProvider(
        _FakeTransport(HttpResponse(200, rows)), city="Los Angeles", naics_codes=["322230"], known_industry="Stationery",
    )

    assert toys_provider.discover().companies[0].industry == "Toys & Games"
    assert stationery_provider.discover().companies[0].industry == "Stationery"


# =============================================================================
# 2026-09-16 REAL CONFIRMATION CALL fixture — see
# scripts/run_real_la_open_data_company_discovery_test_20260916.py. Captured
# from the ONE real HTTP request this task's controlled validation
# permitted: Toys & Games (NAICS 339930), Los Angeles, limit 5. Real
# response: HTTP 200, 5 rows, every one a genuine NAICS-339930-classified
# business (no retail-shop noise, unlike OSM's real result) - including one
# well-known, sizeable, real toy manufacturer ("JAZWARES, LLC") alongside
# smaller/individual-registered businesses - see this module's own
# docstring and Docs/sourcing/hunter_industry_mapping_audit.md's 2026-09-16
# addendum for the full quality discussion. None of the 5 include a
# website/domain field - confirmed, not a parsing defect.
# =============================================================================

_REAL_ROWS_20260916 = [
    {
        "location_account": "0003561477-0001-5", "business_name": "BISON SYNDICATE GAMES, LLC",
        "street_address": "4146 MANTOVA DRIVE", "city": "LOS ANGELES", "zip_code": "90008-1129",
        "naics": "339930", "primary_naics_description": "Doll, Toy, and Game Manufacturing",
        "council_district": "10", "location_start_date": "2026-01-01T00:00:00.000",
    },
    {
        "location_account": "0003587996-0001-5", "business_name": "YOONIQUE LLC",
        "street_address": "1761 N NEW HAMPSHIRE AVENUE", "city": "LOS ANGELES", "zip_code": "90027-4207",
        "naics": "339930", "primary_naics_description": "Doll, Toy, and Game Manufacturing",
        "council_district": "4", "location_start_date": "2026-03-03T00:00:00.000",
    },
    {
        "location_account": "0003587788-0001-4", "business_name": "JOUSEPH VARGAS", "dba_name": "J.Y.S.S 3D PRINTS",
        "street_address": "4155 MENLO AVENUE APT #4155", "city": "LOS ANGELES", "zip_code": "90037-1931",
        "naics": "339930", "primary_naics_description": "Doll, Toy, and Game Manufacturing",
        "council_district": "9", "location_start_date": "2026-05-28T00:00:00.000",
    },
    {
        "location_account": "0003482105-0001-1", "business_name": "JAZWARES, LLC",
        "street_address": "6060 CENTER DRIVE FLOOR #4", "city": "LOS ANGELES", "zip_code": "90045-1596",
        "naics": "339930", "primary_naics_description": "Doll, Toy, and Game Manufacturing",
        "council_district": "11", "location_start_date": "2023-09-01T00:00:00.000",
    },
    {
        "location_account": "0003493942-0001-1", "business_name": "ART BY JOEY LLC",
        "street_address": "2046 NORWALK AVENUE", "city": "LOS ANGELES", "zip_code": "90041-2726",
        "naics": "339930", "primary_naics_description": "Doll, Toy, and Game Manufacturing",
        "council_district": "14", "location_start_date": "2022-06-09T00:00:00.000",
    },
]
_REAL_RESPONSE_20260916 = HttpResponse(status_code=200, json_body=_REAL_ROWS_20260916)


def test_real_20260916_confirmation_call_parses_correctly_5_of_5_usable():
    transport = _FakeTransport(_REAL_RESPONSE_20260916)
    provider = LaOpenDataCompanyDiscoveryProvider(
        transport, city="Los Angeles", naics_codes=["339930"], known_industry="Toys & Games", limit=5,
    )

    result = provider.discover()

    assert result.status == ProviderStatus.AVAILABLE
    assert len(result.companies) == 5
    names = {c.name for c in result.companies}
    assert names == {
        "BISON SYNDICATE GAMES, LLC", "YOONIQUE LLC", "J.Y.S.S 3D PRINTS", "JAZWARES, LLC", "ART BY JOEY LLC",
    }
    # DBA name preferred where present (JOUSEPH VARGAS -> J.Y.S.S 3D PRINTS).
    assert all(c.domain is None for c in result.companies)  # confirmed: this dataset never supplies one
    assert all(c.industry == "Toys & Games" for c in result.companies)
    assert all(c.country == "United States" for c in result.companies)
    assert all(c.source_record_id for c in result.companies)
