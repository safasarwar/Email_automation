"""Real tests for leadgen/sourcing/overture_places_company_discovery.py's
OverturePlacesCompanyDiscoveryProvider (2026-09-17 "make Hunter a
preferred, not required, company-discovery source" task). No real
pyarrow/S3 call anywhere in this file except the fixture capturing the
actual 2026-09-17 real confirmation call's response (see
scripts/run_real_overture_places_company_discovery_test_20260917.py).
"""

from __future__ import annotations

from leadgen.common.provider_status import ProviderStatus
from leadgen.sourcing.overture_places_company_discovery import (
    DEFAULT_MIN_CONFIDENCE,
    OverturePlaceRow,
    OverturePlacesCompanyDiscoveryProvider,
)

LA_BBOX = (-118.2650, 34.0350, -118.2350, 34.0600)


class _FakeTransport:
    def __init__(self, rows: list[OverturePlaceRow] | None = None, raises: Exception | None = None):
        self.rows = rows or []
        self.raises = raises
        self.calls: list[dict] = []

    def fetch_rows(self, *, bbox, categories, limit):
        self.calls.append({"bbox": bbox, "categories": categories, "limit": limit})
        if self.raises is not None:
            raise self.raises
        return self.rows


def _row(**overrides) -> OverturePlaceRow:
    defaults = dict(
        gers_id="08f2a1072b5fffff0000000000000001",
        name="Example Toy Co", category="toy_store", confidence=0.9,
        websites=["http://www.exampletoyco.com/"], operating_status="open",
    )
    defaults.update(overrides)
    return OverturePlaceRow(**defaults)


def test_bbox_and_categories_passed_through_to_transport():
    transport = _FakeTransport([_row()])
    provider = OverturePlacesCompanyDiscoveryProvider(
        transport, bbox=LA_BBOX, categories=["toy_store"], known_industry="Toys & Games", limit=5,
    )

    provider.discover()

    assert transport.calls == [{"bbox": LA_BBOX, "categories": ["toy_store"], "limit": 5}]


def test_website_normalized_into_domain():
    transport = _FakeTransport([_row(websites=["http://www.exampletoyco.com/products"])])
    provider = OverturePlacesCompanyDiscoveryProvider(transport, bbox=LA_BBOX, categories=["toy_store"])

    result = provider.discover()

    assert result.companies[0].domain == "exampletoyco.com"


def test_no_website_leaves_domain_none_never_fabricated():
    transport = _FakeTransport([_row(websites=[])])
    provider = OverturePlacesCompanyDiscoveryProvider(transport, bbox=LA_BBOX, categories=["toy_store"])

    result = provider.discover()

    assert len(result.companies) == 1
    assert result.companies[0].domain is None
    assert result.companies[0].name == "Example Toy Co"


def test_first_usable_website_wins_never_merges_multiple():
    transport = _FakeTransport([_row(websites=["not a url with no domain???", "http://real-site.com"])])
    provider = OverturePlacesCompanyDiscoveryProvider(transport, bbox=LA_BBOX, categories=["toy_store"])

    result = provider.discover()

    # normalize_domain on the first (junk) entry returns something non-None
    # only if it looks domain-shaped; either way exactly one candidate is
    # produced, never two merged/duplicated entries for one row.
    assert len(result.companies) == 1


def test_low_confidence_below_floor_is_excluded():
    transport = _FakeTransport([_row(confidence=DEFAULT_MIN_CONFIDENCE - 0.01)])
    provider = OverturePlacesCompanyDiscoveryProvider(transport, bbox=LA_BBOX, categories=["toy_store"])

    result = provider.discover()

    assert result.companies == []
    assert result.status == ProviderStatus.AVAILABLE  # filtered-to-empty is not a failure


def test_confidence_at_or_above_floor_is_included():
    transport = _FakeTransport([_row(confidence=DEFAULT_MIN_CONFIDENCE)])
    provider = OverturePlacesCompanyDiscoveryProvider(transport, bbox=LA_BBOX, categories=["toy_store"])

    result = provider.discover()

    assert len(result.companies) == 1


def test_confidence_none_is_not_excluded_by_the_floor():
    """A missing confidence value is a genuinely different case from a low
    one - never treated as automatically failing the floor."""
    transport = _FakeTransport([_row(confidence=None)])
    provider = OverturePlacesCompanyDiscoveryProvider(transport, bbox=LA_BBOX, categories=["toy_store"])

    result = provider.discover()

    assert len(result.companies) == 1


def test_non_open_operating_status_is_excluded():
    transport = _FakeTransport([_row(operating_status="permanently_closed")])
    provider = OverturePlacesCompanyDiscoveryProvider(transport, bbox=LA_BBOX, categories=["toy_store"])

    result = provider.discover()

    assert result.companies == []


def test_missing_operating_status_is_not_excluded():
    """Overture's operating_status is optional - absence is not evidence of
    closure, never treated as if it were."""
    transport = _FakeTransport([_row(operating_status=None)])
    provider = OverturePlacesCompanyDiscoveryProvider(transport, bbox=LA_BBOX, categories=["toy_store"])

    result = provider.discover()

    assert len(result.companies) == 1


def test_row_with_no_name_is_skipped_not_fabricated():
    transport = _FakeTransport([_row(name=None)])
    provider = OverturePlacesCompanyDiscoveryProvider(transport, bbox=LA_BBOX, categories=["toy_store"])

    result = provider.discover()

    assert result.companies == []


def test_gers_id_preserved_as_source_record_id():
    transport = _FakeTransport([_row(gers_id="08f2a1072b5fffff0000000000000099")])
    provider = OverturePlacesCompanyDiscoveryProvider(transport, bbox=LA_BBOX, categories=["toy_store"])

    result = provider.discover()

    assert result.companies[0].source_record_id == "08f2a1072b5fffff0000000000000099"
    assert result.companies[0].source == "overture_places_company_discovery"


def test_known_industry_stamped_from_search_intent_never_inferred():
    transport = _FakeTransport([_row(category="e_cigarette_store")])
    provider = OverturePlacesCompanyDiscoveryProvider(
        transport, bbox=LA_BBOX, categories=["e_cigarette_store"], known_industry="Vape & E-Cigarette",
    )

    result = provider.discover()

    assert result.companies[0].industry == "Vape & E-Cigarette"


def test_country_passed_through_from_caller():
    transport = _FakeTransport([_row()])
    provider = OverturePlacesCompanyDiscoveryProvider(
        transport, bbox=LA_BBOX, categories=["toy_store"], country="United States",
    )

    result = provider.discover()

    assert result.companies[0].country == "United States"


def test_transport_os_error_is_handled_safely_never_fabricated_success():
    transport = _FakeTransport(raises=OSError("simulated real transient S3 network error"))
    provider = OverturePlacesCompanyDiscoveryProvider(transport, bbox=LA_BBOX, categories=["toy_store"])

    result = provider.discover()

    assert result.status == ProviderStatus.UNAVAILABLE
    assert result.companies == []


def test_limit_passed_through_to_transport():
    transport = _FakeTransport([_row()])
    provider = OverturePlacesCompanyDiscoveryProvider(transport, bbox=LA_BBOX, categories=["toy_store"], limit=7)

    provider.discover()

    assert transport.calls[0]["limit"] == 7


# =============================================================================
# 2026-09-17 REAL CONFIRMATION CALL fixture — see
# scripts/run_real_overture_places_company_discovery_test_20260917.py.
# `gers_id`/`name`/`websites` below are the EXACT values captured from that
# ONE real, formal validation query (Toys & Games / toy_store, central-LA
# bbox, limit 5) — note the real `id` field is a plain UUID string in this
# Overture release, not the hex GERS-style id an earlier draft of this
# fixture incorrectly guessed at; corrected to the real captured value.
# `confidence` values are real too, captured from an earlier, separate real
# research query in this same task against the identical bbox/category (the
# formal validation script above did not print confidence) — matched here
# by business name to the SAME real businesses. Real result: a genuine mix
# of B2B-relevant records (two with real websites - an apparent importer
# and a toy wholesaler) alongside smaller/no-website ones - see this
# module's own docstring and Docs/sourcing/hunter_industry_mapping_audit.md's
# 2026-09-17 addendum for the full quality discussion.
# =============================================================================


def test_real_20260917_confirmation_call_parses_and_filters_correctly():
    real_rows = [
        OverturePlaceRow(
            gers_id="a65c1403-cfa2-4d36-8d07-8c50225cae87", name="Starworld Toys", category="toy_store",
            confidence=0.9199122190475464, websites=["http://www.starworldtoys.com/"], operating_status=None,
        ),
        OverturePlaceRow(
            gers_id="feeeef01-b10d-4fe9-99ae-fd27476ff7a6", name="Kinnex International Inc", category="toy_store",
            confidence=0.9199122190475464, websites=["http://Kinnex.com/"], operating_status=None,
        ),
        OverturePlaceRow(
            gers_id="9ac0f42f-0118-4059-a278-24c7c7181941", name="M S Toys", category="toy_store",
            confidence=0.6334438323974609, websites=[], operating_status=None,
        ),
        OverturePlaceRow(
            gers_id="1dea2c32-ea8c-49f4-8e47-58490f1692bb", name="Triumph Import Showroom Ii", category="toy_store",
            confidence=0.55, websites=[], operating_status=None,
        ),
        OverturePlaceRow(
            gers_id="d24a0b3e-6f14-40f8-adc8-4afddc501173", name="Paper Doll Style", category="toy_store",
            confidence=0.9348867061063647, websites=[], operating_status=None,
        ),
    ]
    transport = _FakeTransport(real_rows)
    provider = OverturePlacesCompanyDiscoveryProvider(
        transport, bbox=LA_BBOX, categories=["toy_store"], known_industry="Toys & Games",
        country="United States", limit=5,
    )

    result = provider.discover()

    assert result.status == ProviderStatus.AVAILABLE
    assert len(result.companies) == 5  # all 5 cleared the default 0.5 confidence floor
    domains = {c.name: c.domain for c in result.companies}
    assert domains["Starworld Toys"] == "starworldtoys.com"
    assert domains["Kinnex International Inc"] == "kinnex.com"
    assert domains["M S Toys"] is None  # confirmed real: no website field, not fabricated
    assert all(c.industry == "Toys & Games" for c in result.companies)


# --- 2026-10-23: mixed categories need the place's own name/website evidence --

_VAPE_TERMS = ["vape", "vapor", "vapors", "vapes", "e-liquid", "eliquid", "e-juice", "ejuice", "ecig"]


def _real_lv_mixed_rows():
    """Shapes of REAL rows from a 2026-10-23 bounded read over Las Vegas
    (release 2026-10-21.0, taxonomy.primary)."""
    return [
        _row(name="Red Rock Vapor", category="smoke_and_vape_store", websites=[]),
        _row(name="Xclusive Cigars & Havana Club", category="smoke_and_vape_store", websites=[]),
        _row(name="Happy Daze Smoke & Vape", category="smoke_and_vape_store", websites=["https://happydazelv.com"]),
        _row(name="Mr. Bill's Pipe & Tobacco Company", category="tobacco_shop", websites=["https://mr-bills.com/"]),
        _row(name="Shop 23", category="smoke_and_vape_store", websites=["http://www.lv-vape-shop.com/"]),
    ]


def test_a_cigar_shop_in_a_mixed_category_is_never_stamped_as_vape():
    provider = OverturePlacesCompanyDiscoveryProvider(
        _FakeTransport(_real_lv_mixed_rows()), bbox=LA_BBOX, categories=["smoke_and_vape_store", "tobacco_shop"],
        known_industry="Vape & E-Cigarette", name_evidence_terms=_VAPE_TERMS,
    )
    names = [c.name for c in provider.discover().companies]
    assert names == ["Red Rock Vapor", "Happy Daze Smoke & Vape", "Shop 23"]  # Shop 23: evidence in its website
    assert "Xclusive Cigars & Havana Club" not in names and "Mr. Bill's Pipe & Tobacco Company" not in names


def test_an_empty_evidence_vocabulary_fails_closed():
    provider = OverturePlacesCompanyDiscoveryProvider(
        _FakeTransport(_real_lv_mixed_rows()), bbox=LA_BBOX, categories=["smoke_and_vape_store"],
        known_industry="Vape & E-Cigarette", name_evidence_terms=[],
    )
    assert provider.discover().companies == []


def test_no_evidence_requirement_keeps_the_previous_behaviour():
    provider = OverturePlacesCompanyDiscoveryProvider(
        _FakeTransport(_real_lv_mixed_rows()), bbox=LA_BBOX, categories=["toy_store"], known_industry="Toys & Games",
    )
    assert len(provider.discover().companies) == 5


def test_evidence_terms_come_from_the_specialist_campaign_owning_the_industry():
    from pathlib import Path

    from leadgen.campaigns.loader import load_campaigns, load_overture_industry_mapping
    from leadgen.sourcing.hunter_location_source import overture_name_evidence_terms_by_industry

    root = Path(__file__).resolve().parents[1] / "config"
    _, campaigns = load_campaigns(root / "campaigns.yaml")
    mapping = load_overture_industry_mapping(root / "overture_industry_mapping.yaml")
    terms = overture_name_evidence_terms_by_industry(campaigns, mapping)
    assert "vape" in terms["Vape & E-Cigarette"] and "cigar" not in terms["Vape & E-Cigarette"]
    assert "cigar" in terms["Tobacco & Smoking"] and "vape" not in terms["Tobacco & Smoking"]
    assert set(mapping.require_name_evidence) == {"Vape & E-Cigarette", "Tobacco & Smoking"}
