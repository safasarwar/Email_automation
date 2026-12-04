"""Real tests for leadgen/sourcing/apify_company_discovery.py's
ApifyCompanyDiscoveryProvider (2026-09-18 "final production-completion
pass" task). No real Apify/HTTP call anywhere in this file except the
fixture capturing the actual 2026-09-18 real confirmation call's response
(see scripts/run_real_apify_company_discovery_test_20260918.py).
"""

from __future__ import annotations

from leadgen.common.provider_status import ProviderStatus
from leadgen.sourcing.apify_company_discovery import ApifyCompanyDiscoveryProvider, ApifyRunResult

FIELD_MAP = {"name": "name", "website": "website", "source_record_id": "osmId"}


class _FakeRunner:
    def __init__(self, result: ApifyRunResult | None = None, raises: Exception | None = None):
        self.result = result
        self.raises = raises
        self.calls: list[dict] = []

    def run(self, actor_id, actor_input, *, max_items, max_total_charge_usd):
        self.calls.append({
            "actor_id": actor_id, "actor_input": actor_input,
            "max_items": max_items, "max_total_charge_usd": max_total_charge_usd,
        })
        if self.raises is not None:
            raise self.raises
        return self.result


def _provider(runner, **overrides):
    kwargs = dict(
        actor_id="some/actor", actor_input={"query": "toys"}, field_map=FIELD_MAP,
        known_industry="Toys & Games", country="United States", max_items=5, max_total_charge_usd=1.0,
    )
    kwargs.update(overrides)
    return ApifyCompanyDiscoveryProvider(runner, **kwargs)


def test_required_quota_units_derived_from_max_total_charge_usd():
    """2026-09-20: the generic quota gate (leadgen/sourcing/
    company_discovery_fallback.py) reads this attribute to check THIS
    call's bounded cost against the tracked free-budget pool (whole
    US-cents, matching config/cost_policy.yaml's monthly_usage_usd_x100
    pool)."""
    provider = _provider(_FakeRunner(ApifyRunResult(201, [])), max_total_charge_usd=0.05)
    assert provider.required_quota_units == 5

    provider = _provider(_FakeRunner(ApifyRunResult(201, [])), max_total_charge_usd=1.0)
    assert provider.required_quota_units == 100


def test_budget_and_item_cap_passed_through_to_runner():
    runner = _FakeRunner(ApifyRunResult(201, []))
    provider = _provider(runner, max_items=3, max_total_charge_usd=0.5)

    provider.discover()

    assert runner.calls[0]["max_items"] == 3
    assert runner.calls[0]["max_total_charge_usd"] == 0.5
    assert runner.calls[0]["actor_id"] == "some/actor"
    assert runner.calls[0]["actor_input"] == {"query": "toys"}


def test_parses_mapped_fields_into_company_candidate():
    runner = _FakeRunner(ApifyRunResult(201, [{"name": "Example Toy Co", "website": "http://www.exampletoyco.com/", "osmId": "n123"}]))
    provider = _provider(runner)

    result = provider.discover()

    assert len(result.companies) == 1
    c = result.companies[0]
    assert c.name == "Example Toy Co"
    assert c.domain == "exampletoyco.com"
    assert c.source_record_id == "n123"
    assert c.source == "apify_company_discovery"
    assert c.industry == "Toys & Games"
    assert c.country == "United States"


def test_no_website_leaves_domain_none_never_fabricated():
    runner = _FakeRunner(ApifyRunResult(201, [{"name": "Example Toy Co"}]))
    provider = _provider(runner)

    result = provider.discover()

    assert result.companies[0].domain is None


def test_item_with_no_name_is_skipped():
    runner = _FakeRunner(ApifyRunResult(201, [{"website": "http://x.com"}]))
    provider = _provider(runner)

    result = provider.discover()

    assert result.companies == []


def test_error_payload_row_is_skipped_not_treated_as_a_company():
    """A real observed case (2026-09-19): a free-plan API restriction on
    some Actors returns a dataset with one {"error": "..."} row instead of
    real data."""
    runner = _FakeRunner(ApifyRunResult(201, [{"error": "Users on the free Apify plan can run the actor through the UI and not via other methods."}]))
    provider = _provider(runner)

    result = provider.discover()

    assert result.companies == []
    assert result.status == ProviderStatus.AVAILABLE
    assert result.status == ProviderStatus.AVAILABLE


def test_401_maps_to_unauthorized():
    runner = _FakeRunner(ApifyRunResult(401, None))
    provider = _provider(runner)

    result = provider.discover()

    assert result.status == ProviderStatus.UNAUTHORIZED
    assert result.companies == []


def test_402_maps_to_quota_exhausted():
    runner = _FakeRunner(ApifyRunResult(402, None))
    provider = _provider(runner)

    result = provider.discover()

    assert result.status == ProviderStatus.QUOTA_EXHAUSTED


def test_408_sync_timeout_maps_to_unavailable():
    runner = _FakeRunner(ApifyRunResult(408, None))
    provider = _provider(runner)

    result = provider.discover()

    assert result.status == ProviderStatus.UNAVAILABLE


def test_transport_os_error_is_handled_safely():
    runner = _FakeRunner(raises=OSError("simulated real transient network error"))
    provider = _provider(runner)

    result = provider.discover()

    assert result.status == ProviderStatus.UNAVAILABLE
    assert result.companies == []


def test_empty_dataset_is_a_legitimate_empty_result():
    runner = _FakeRunner(ApifyRunResult(201, []))
    provider = _provider(runner)

    result = provider.discover()

    assert result.status == ProviderStatus.AVAILABLE
    assert result.companies == []


# =============================================================================
# 2026-09-18 REAL CONFIRMATION CALL fixture — see
# scripts/run_real_apify_company_discovery_test_20260918.py. Captured from
# the ONE real Actor run this task's controlled validation permitted:
# logiover/openstreetmap-business-poi-scraper, category=toy_shop, city=Los
# Angeles, maxResults=5. Real HTTP status was 201 (Created) — the
# documented success code for run-sync-get-dataset-items, NOT 200 (this
# was a real bug this exact confirmation call caught and fixed — see
# _classify_status's own docstring). Real result: 5 named LA toy shops
# (all consumer retail storefronts — the SAME B2B-unsuitability already
# confirmed for OSM data directly in leadgen/sourcing/osm_company_discovery.py),
# none with a website field.
# =============================================================================

_REAL_ITEMS_20260918 = [
    {"osmId": "3827585026", "name": "Puzzle Zoo", "shop": "toys", "website": None},
    {"osmId": "4116710780", "name": "CAL Toys", "shop": "toys", "website": None},
    {"osmId": "4116725952", "name": "TPN Toy Co.", "shop": "toys", "website": None},
    {"osmId": "4116769713", "name": "Downtown Baby", "shop": "toys", "website": None},
    {"osmId": "4810513599", "name": "FAO Schwartz", "shop": "toys", "website": None},
]


def test_real_20260918_confirmation_call_parses_correctly_5_of_5_no_domains():
    runner = _FakeRunner(ApifyRunResult(201, _REAL_ITEMS_20260918))
    provider = _provider(runner)

    result = provider.discover()

    assert result.status == ProviderStatus.AVAILABLE
    assert len(result.companies) == 5
    names = {c.name for c in result.companies}
    assert names == {"Puzzle Zoo", "CAL Toys", "TPN Toy Co.", "Downtown Baby", "FAO Schwartz"}
    assert all(c.domain is None for c in result.companies)  # confirmed real: none had a website field


# =============================================================================
# 2026-09-19 REAL CONFIRMATION CALL fixture — pipelinelabs/leads-finder-
# with-emails-apollo-lusha-zoominfo (see scripts/
# run_real_apify_pipelinelabs_leads_finder_test_20260919.py). Confirms the
# real, correct field name is `companyDomain`, NOT `companyWebsite` (a real
# bug this exact confirmation call caught and fixed - the earlier field-map
# guess was wrong). Company name/domain/industry are real, public business
# information already visible in the source dataset.
# =============================================================================

_REAL_PIPELINELABS_COMPANY_FIELD_MAP = {
    "name": "companyName", "website": "companyDomain", "source_record_id": "companyLinkedinUrl",
}
_REAL_PIPELINELABS_ITEM_20260919 = {
    "companyName": "beach house group", "companyDomain": "frenchtoastproducts.com",
    "companyIndustry": ["consumer goods"], "companyCity": "el segundo", "companyState": "California",
    "companyCountry": "United States", "companyLinkedinUrl": "linkedin.com/company/4858847",
    "companySize": 27,
}


def test_real_20260919_confirmation_fixture_uses_companyDomain_not_companyWebsite():
    runner = _FakeRunner(ApifyRunResult(201, [_REAL_PIPELINELABS_ITEM_20260919]))
    provider = _provider(runner, field_map=_REAL_PIPELINELABS_COMPANY_FIELD_MAP)

    result = provider.discover()

    assert len(result.companies) == 1
    c = result.companies[0]
    assert c.name == "beach house group"
    assert c.domain == "frenchtoastproducts.com"  # confirmed real: companyDomain, never companyWebsite
    assert c.source_record_id == "linkedin.com/company/4858847"
