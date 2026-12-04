"""Real tests for industry-scoped geographic sourcing and the 2026-09-03
safety fixes that came with it:

  - the unsafe location-only fallback is GONE from campaign sourcing
  - an unmapped industry is reported, never silently substituted
  - one Discover operation per unique canonical industry, not per campaign
  - each operation stays independently cost/quota gated
  - industry provenance reaches routing and is never overwritten by a later
    duplicate discovery
  - an ambiguous (industry=None) lead cannot become a campaign lead

Every Hunter taxonomy value used below is a REAL value from
config/hunter_industries_reference.json. No real Hunter/API call anywhere in
this file — either no transport is invoked at all, or a fake transport is
used (the same established pattern as tests/test_hunter_pipeline_e2e.py).
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from pathlib import Path

from leadgen.campaigns.loader import load_campaigns, load_hunter_industry_mapping, load_location_coverage_config
from leadgen.campaigns.schema import (
    Campaign,
    CostPolicyConfig,
    CostPolicyProvider,
    DataPolicyConfig,
    HunterIndustryMappingConfig,
    ICPRules,
    MailboxDistributionEntry,
    PipelineConfig,
    RetryConfig,
    TemplateIds,
)
from leadgen.common.ids import now_iso
from leadgen.export.google_sheets import InMemorySheetWriter
from leadgen.pipeline import run_location_sourcing_cycle, run_pipeline
from leadgen.sourcing.contact_discovery import TitleTierLists
from leadgen.sourcing.hunter_client import HttpResponse, HunterClient
from leadgen.sourcing.hunter_location_source import plan_hunter_sourcing_for_location
from leadgen.storage import repository
from leadgen.storage.db import connect, init_db
from leadgen.storage.models import LocationCoverage

REPO_ROOT = Path(__file__).resolve().parents[1]
CONFIG_DIR = REPO_ROOT / "config"

_TITLE_RULES = dict(
    title_keywords_primary=["Buyer", "Procurement Manager"],
    title_keywords_secondary=["Operations Manager"],
    title_keywords_executive=["Founder", "Owner", "CEO"],
)

# Real Hunter taxonomy values (verified in tests/test_hunter_industry_mapping.py).
SOAP_HUNTER = "Soap and Cleaning Product Manufacturing"
COSMETICS_HUNTER = "Cosmetics"


# Pass-through verification dates must stay INSIDE the pipeline's
# email_verification_ttl_days window or verify_email() treats them as stale and
# re-verifies; a hardcoded date rots as the calendar moves (this exact thing
# broke tests/test_hunter_pipeline_e2e.py on 2026-09-25), so use "a few days ago".
_RECENT_VERIFICATION_DATE = (datetime.now(timezone.utc) - timedelta(days=3)).date().isoformat()


def _campaign(campaign_id: str, *, industries: list[str], active: bool = True, priority: int = 10) -> Campaign:
    return Campaign(
        campaign_id=campaign_id, campaign_name=campaign_id, domain=f"{campaign_id}.example.com",
        google_sheet_id=f"SHEET_{campaign_id}", sheet_tab="Leads", priority=priority, active=active,
        config_version=1, mailboxes=[f"a@{campaign_id}.example.com"],
        icp_rules=ICPRules(industry_in=industries, geography_in=["United States"], **_TITLE_RULES),
        minimum_score=60, exclusions=[], template_ids=TemplateIds(),
    )


def _tiers() -> TitleTierLists:
    return TitleTierLists(
        primary=_TITLE_RULES["title_keywords_primary"],
        secondary=_TITLE_RULES["title_keywords_secondary"],
        executive=_TITLE_RULES["title_keywords_executive"],
    )


def _la_location() -> LocationCoverage:
    return LocationCoverage(
        country="United States", state="CA", coverage_status="in_progress", sequence_index=0,
        created_at=now_iso(), updated_at=now_iso(), city_or_area="Los Angeles",
    )


def _cost_policy(**overrides) -> CostPolicyConfig:
    def free(name):
        return name, CostPolicyProvider(enabled=True, approved=True, cost_tier="free", paid_usage_authorized=False)

    providers = dict([free("hunter_discover"), free("hunter_domain_search"), free("hunter_email_finder")])
    providers.update(overrides)
    return CostPolicyConfig(providers=providers)


def _pipeline_config(n_campaigns: int) -> PipelineConfig:
    return PipelineConfig(
        pipeline_version=1, expected_campaign_count=n_campaigns, expected_total_mailboxes=n_campaigns,
        expected_mailbox_distribution=[MailboxDistributionEntry(domains=n_campaigns, mailboxes_per_domain=1)],
        allow_shared_sheet_ids=False, email_verification_ttl_days=30,
        retry=RetryConfig(max_attempts=1, base_delay_seconds=0, max_delay_seconds=0),
        dry_run_default=False,
    )


DATA_POLICY = DataPolicyConfig(
    fields={
        "company_name": ["personalization", "export"],
        "company_domain": ["icp_scoring", "email_selection", "email_verification", "export"],
        "industry": ["icp_scoring", "export"],
        "country": ["icp_scoring", "suppression", "export"],
        "first_name": ["personalization", "export"],
        "last_name": ["personalization", "export"],
        "job_title": ["icp_scoring", "personalization", "export"],
        "email": ["email_selection", "email_verification", "suppression", "export"],
    },
    optional_fields={},
)


class _EmptyContentStore:
    def get_template(self, template_id):
        return None

    def get_sequence(self, sequence_id):
        return None


class _UnexpectedCallEnrichment:
    def __init__(self):
        self.calls = 0

    def fetch(self, lead, fields):
        self.calls += 1
        raise AssertionError(f"enrichment must not be needed - Hunter already supplied {fields}")


class _UnexpectedCallVerification:
    def verify(self, email):
        raise AssertionError("verification must not be needed - Hunter's inline result is already fresh/verified")


class _RaisesOnAnyRequestTransport:
    def request(self, method, url, *, params=None, json_body=None, headers=None):
        raise AssertionError(f"no real Hunter/API call is permitted here (attempted {method} {url})")


class _IndustryAwareFakeTransport:
    """Routes /discover by its request body's industry.include filter (not
    just the URL path) so several industry-scoped Discover calls in one test
    each get their OWN, correctly-attributed response. /domain-search is
    routed by the requested `domain` query param."""

    def __init__(self, *, discover_by_industry: dict[str, HttpResponse], domain_search_by_domain: dict[str, HttpResponse]):
        self.discover_by_industry = discover_by_industry
        self.domain_search_by_domain = domain_search_by_domain
        self.discover_calls: list[list[str]] = []
        self.domain_search_calls: list[str] = []

    def request(self, method, url, *, params=None, json_body=None, headers=None):
        if url.endswith("/discover"):
            include = ((json_body or {}).get("industry") or {}).get("include") or []
            assert include, "a location-only Discover call (no industry filter) must never happen"
            self.discover_calls.append(include)
            for key, response in self.discover_by_industry.items():
                if key in include:
                    return response
            raise AssertionError(f"unexpected /discover industry filter: {include}")
        if url.endswith("/domain-search"):
            domain = (params or {}).get("domain")
            self.domain_search_calls.append(domain)
            if domain in self.domain_search_by_domain:
                return self.domain_search_by_domain[domain]
            raise AssertionError(f"unexpected /domain-search domain: {domain}")
        raise AssertionError(f"unexpected call to {url}")


def _domain_search_response(email: str, first_name: str, last_name: str, title: str = "Buyer") -> HttpResponse:
    return HttpResponse(200, {"data": {"emails": [
        {"value": email, "first_name": first_name, "last_name": last_name,
         "position": title, "decision_maker": False, "confidence": 97,
         "verification": {"status": "valid", "date": _RECENT_VERIFICATION_DATE}},
    ]}}, {})


def _discover_response(domain: str, organization: str) -> HttpResponse:
    return HttpResponse(200, {"data": [{"domain": domain, "organization": organization}]}, {})


def _run(conn, adapters, campaigns, *, enrichment=None, verification=None, sheet_writer=None, cost_policy=None):
    return run_pipeline(
        conn, source_adapters=adapters, campaigns=campaigns,
        pipeline_config=_pipeline_config(len(campaigns)),
        cost_policy=cost_policy or _cost_policy(), data_policy=DATA_POLICY,
        enrichment_provider_name="not_configured", enrichment_provider=enrichment or _UnexpectedCallEnrichment(),
        verification_provider_name="not_configured", verification_provider=verification or _UnexpectedCallVerification(),
        verification_status_mapping={}, content_store=_EmptyContentStore(),
        sheet_writer=sheet_writer or InMemorySheetWriter(),
    )


# =========================================================================
# 5/6/7. sourcing safety — no location-only fallback, ever
# =========================================================================


def test_mapped_industry_and_location_produce_an_industry_scoped_request(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        campaigns = [_campaign("camp-soap", industries=["Soap & Bath"])]
        mapping = HunterIndustryMappingConfig(mapping={"Soap & Bath": [SOAP_HUNTER]})
        client = HunterClient("fake-key-never-used", _RaisesOnAnyRequestTransport())

        plan = plan_hunter_sourcing_for_location(
            _la_location(), client, _tiers(), conn, _cost_policy(),
            campaigns=campaigns, industry_mapping=mapping,
        )

        assert len(plan.adapters) == 1
        filters = plan.adapters[0].config.company_discovery_provider.filters
        assert filters == {
            "headquarters_location": {"include": [{"country": "US", "state": "CA", "city": "Los Angeles"}]},
            "industry": {"include": [SOAP_HUNTER]},
        }
        assert plan.sourced_scopes == ["Soap & Bath"]
        assert plan.skipped_scopes == []
    finally:
        conn.close()


def test_unmapped_industry_does_not_fall_back_to_location_only_sourcing(tmp_path):
    """The primary 2026-09-03 fix: an unmapped industry produces NO adapter
    at all — never a location-only one."""
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        campaigns = [_campaign("camp-candle", industries=["Candles & Home Fragrance", "Soap & Bath"])]
        mapping = HunterIndustryMappingConfig(mapping={"Soap & Bath": [SOAP_HUNTER]})
        client = HunterClient("fake-key-never-used", _RaisesOnAnyRequestTransport())

        plan = plan_hunter_sourcing_for_location(
            _la_location(), client, _tiers(), conn, _cost_policy(),
            campaigns=campaigns, industry_mapping=mapping,
        )

        assert plan.sourced_scopes == ["Soap & Bath"]
        assert plan.skipped_scopes == ["Candles & Home Fragrance"]
        # Exactly one adapter (the mapped scope) - no extra "catch the rest"
        # search, and every adapter carries an industry filter.
        assert len(plan.adapters) == 1
        for adapter in plan.adapters:
            assert adapter.config.company_discovery_provider.filters.get("industry")
            assert adapter.config.company_discovery_provider.known_industry is not None
    finally:
        conn.close()


def test_empty_mapping_produces_no_adapters_at_all(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        campaigns = [_campaign("c1", industries=["Soap & Bath", "Candles & Home Fragrance"])]
        client = HunterClient("fake-key-never-used", _RaisesOnAnyRequestTransport())

        plan = plan_hunter_sourcing_for_location(
            _la_location(), client, _tiers(), conn, _cost_policy(),
            campaigns=campaigns, industry_mapping=HunterIndustryMappingConfig(mapping={}),
        )

        assert plan.adapters == []
        assert plan.sourced_scopes == []
        assert plan.skipped_scopes == ["Candles & Home Fragrance", "Soap & Bath"]
    finally:
        conn.close()


def test_cycle_with_nothing_mapped_sources_nothing_and_does_not_complete_the_location(tmp_path):
    """A location that could not be sourced must not be recorded as covered
    — otherwise it would be skipped forever once mappings are added."""
    from leadgen.campaigns.schema import LocationCoverageConfig, StateCoverageConfig
    from leadgen.sourcing.base import LocationSourcingPlan

    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        campaigns = [_campaign("c1", industries=["Candles & Home Fragrance"])]
        config = LocationCoverageConfig(
            country="United States", starting_state="CA",
            states=[StateCoverageConfig(state="CA", cities=["Los Angeles"])],
        )

        def factory(location):
            return LocationSourcingPlan(adapters=[], sourced_scopes=[], skipped_scopes=["Candles & Home Fragrance"])

        result = run_location_sourcing_cycle(
            conn, config, factory,
            campaigns=campaigns, pipeline_config=_pipeline_config(1), cost_policy=_cost_policy(),
            data_policy=DATA_POLICY, enrichment_provider_name="not_configured",
            enrichment_provider=_UnexpectedCallEnrichment(),
            verification_provider_name="not_configured", verification_provider=_UnexpectedCallVerification(),
            verification_status_mapping={}, content_store=_EmptyContentStore(),
            sheet_writer=InMemorySheetWriter(),
        )

        assert result.status == "no_mapped_industries"
        assert result.run is None  # the pipeline never ran, no leads were created
        assert result.skipped_scopes == ["Candles & Home Fragrance"]
        assert repository.list_leads(conn) == []

        stored = repository.list_location_coverage_for_state(conn, "United States", "CA")[0]
        assert stored.coverage_status == "in_progress"  # NOT completed

        errors = repository.list_processing_errors(conn)
        error_types = {e.error_type for e in errors}
        assert "no_mapped_sourcing_industries" in error_types
        assert "industry_scope_not_sourceable" in error_types
    finally:
        conn.close()


def test_partially_mapped_cycle_sources_the_mapped_scopes_and_reports_the_rest(tmp_path):
    from leadgen.campaigns.schema import LocationCoverageConfig, StateCoverageConfig
    from leadgen.sourcing.base import LocationSourcingPlan

    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        campaigns = [_campaign("camp-soap", industries=["Soap & Bath"])]
        config = LocationCoverageConfig(
            country="United States", starting_state="CA",
            states=[StateCoverageConfig(state="CA", cities=["Los Angeles"])],
        )
        transport = _IndustryAwareFakeTransport(
            discover_by_industry={SOAP_HUNTER: _discover_response("soapmaker.com", "Soap Maker Co")},
            domain_search_by_domain={"soapmaker.com": _domain_search_response("buyer@soapmaker.com", "Priya", "Nair")},
        )
        client = HunterClient("fake-key", transport)

        def factory(location):
            plan = plan_hunter_sourcing_for_location(
                location, client, _tiers(), conn, _cost_policy(),
                campaigns=campaigns, industry_mapping=HunterIndustryMappingConfig(
                    mapping={"Soap & Bath": [SOAP_HUNTER]}
                ),
            )
            return LocationSourcingPlan(
                adapters=plan.adapters, sourced_scopes=plan.sourced_scopes,
                skipped_scopes=["Candles & Home Fragrance"],  # a scope this cycle could not cover
            )

        result = run_location_sourcing_cycle(
            conn, config, factory,
            campaigns=campaigns, pipeline_config=_pipeline_config(1), cost_policy=_cost_policy(),
            data_policy=DATA_POLICY, enrichment_provider_name="not_configured",
            enrichment_provider=_UnexpectedCallEnrichment(),
            verification_provider_name="not_configured", verification_provider=_UnexpectedCallVerification(),
            verification_status_mapping={}, content_store=_EmptyContentStore(),
            sheet_writer=InMemorySheetWriter(),
        )

        assert result.status == "sourced"
        assert result.sourced_scopes == ["Soap & Bath"]
        assert result.skipped_scopes == ["Candles & Home Fragrance"]

        lead = next(l for l in repository.list_leads(conn))
        assert lead.industry == "Soap & Bath"

        skipped_errors = [e for e in repository.list_processing_errors(conn) if e.error_type == "industry_scope_not_sourceable"]
        assert len(skipped_errors) == 1
        assert "Candles & Home Fragrance" in (skipped_errors[0].message or "")

        stored = repository.list_location_coverage_for_state(conn, "United States", "CA")[0]
        assert stored.coverage_status == "completed"  # real sourcing did happen for the mapped scope
    finally:
        conn.close()


# =========================================================================
# 8/9. credit efficiency and per-operation gating
# =========================================================================


def test_four_campaigns_sharing_one_industry_produce_one_operation(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        campaigns = [
            _campaign("c1", industries=["Cosmetics & Beauty", "Soap & Bath"]),
            _campaign("c2", industries=["Cosmetics & Beauty"]),
            _campaign("c3", industries=["Cosmetics & Beauty"]),
            _campaign("c4", industries=["Cosmetics & Beauty", "Soap & Bath"]),
        ]
        mapping = HunterIndustryMappingConfig(mapping={
            "Cosmetics & Beauty": [COSMETICS_HUNTER],
            "Soap & Bath": [SOAP_HUNTER],
        })
        client = HunterClient("fake-key-never-used", _RaisesOnAnyRequestTransport())

        plan = plan_hunter_sourcing_for_location(
            _la_location(), client, _tiers(), conn, _cost_policy(),
            campaigns=campaigns, industry_mapping=mapping,
        )

        # 4 campaigns, 6 campaign-industry pairs, 2 unique industries -> 2 operations.
        assert len(plan.adapters) == 2
        assert plan.sourced_scopes == ["Cosmetics & Beauty", "Soap & Bath"]
    finally:
        conn.close()


def test_each_industry_operation_is_independently_cost_policy_gated(tmp_path):
    """Every adapter's Discover call goes through discover_companies()'s own
    gate — N operations means N gate checks, never one blanket approval for
    the whole cycle."""
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        campaigns = [_campaign("c1", industries=["Cosmetics & Beauty", "Soap & Bath"])]
        mapping = HunterIndustryMappingConfig(mapping={
            "Cosmetics & Beauty": [COSMETICS_HUNTER],
            "Soap & Bath": [SOAP_HUNTER],
        })
        transport = _IndustryAwareFakeTransport(discover_by_industry={}, domain_search_by_domain={})
        client = HunterClient("fake-key", transport)

        blocked = _cost_policy(hunter_discover=CostPolicyProvider(
            enabled=False, approved=False, cost_tier="free", paid_usage_authorized=False,
        ))
        plan = plan_hunter_sourcing_for_location(
            _la_location(), client, _tiers(), conn, blocked,
            campaigns=campaigns, industry_mapping=mapping,
        )
        assert len(plan.adapters) == 2

        _run(conn, plan.adapters, campaigns, cost_policy=blocked)

        # Neither operation reached the network, and BOTH were recorded as
        # blocked - one error per operation, not one for the whole cycle.
        assert transport.discover_calls == []
        blocked_errors = [
            e for e in repository.list_processing_errors(conn)
            if e.error_type == "blocked_by_cost_policy" and e.stage == "company_discovery"
        ]
        assert len(blocked_errors) == 2
    finally:
        conn.close()


# =========================================================================
# 10/11/12/13. provenance and deduplication
# =========================================================================


def test_industry_provenance_reaches_the_lead_and_routing_layer(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        soap_campaign = _campaign("camp-soap", industries=["Soap & Bath"])
        cosmetics_campaign = _campaign("camp-cosmetics", industries=["Cosmetics & Beauty"])
        campaigns = [soap_campaign, cosmetics_campaign]
        mapping = HunterIndustryMappingConfig(mapping={
            "Cosmetics & Beauty": [COSMETICS_HUNTER],
            "Soap & Bath": [SOAP_HUNTER],
        })
        transport = _IndustryAwareFakeTransport(
            discover_by_industry={
                SOAP_HUNTER: _discover_response("soapmaker.com", "Soap Maker Co"),
                COSMETICS_HUNTER: _discover_response("beautybrand.com", "Beauty Brand Co"),
            },
            domain_search_by_domain={
                "soapmaker.com": _domain_search_response("buyer@soapmaker.com", "Priya", "Nair"),
                "beautybrand.com": _domain_search_response("buyer@beautybrand.com", "Sam", "Lee"),
            },
        )
        client = HunterClient("fake-key", transport)

        plan = plan_hunter_sourcing_for_location(
            _la_location(), client, _tiers(), conn, _cost_policy(),
            campaigns=campaigns, industry_mapping=mapping,
        )
        _run(conn, plan.adapters, campaigns)

        leads = {l.company_domain: l for l in repository.list_leads(conn)}
        assert leads["soapmaker.com"].industry == "Soap & Bath"
        assert leads["beautybrand.com"].industry == "Cosmetics & Beauty"

        # Attribution genuinely reaches Phase 3 routing, not just storage:
        # each lead routes to its own specialist campaign only.
        soap_assignments = {a.campaign_id for a in repository.list_current_assignments(conn, leads["soapmaker.com"].lead_id)}
        cosmetics_assignments = {a.campaign_id for a in repository.list_current_assignments(conn, leads["beautybrand.com"].lead_id)}
        assert soap_assignments == {"camp-soap"}
        assert cosmetics_assignments == {"camp-cosmetics"}

        assert len(transport.discover_calls) == 2
        assert sorted(transport.domain_search_calls) == ["beautybrand.com", "soapmaker.com"]
    finally:
        conn.close()


def test_same_company_in_two_industry_scopes_dedupes_and_keeps_first_attribution(tmp_path):
    """A company surfaced by two industry scopes must resolve to ONE
    canonical lead whose industry is NOT rewritten by whichever scope ran
    last — that value is what its campaign assignments rest on. The losing
    record keeps its own industry, so the second scope's provenance is
    preserved rather than lost, and the conflict is recorded."""
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        broad_1 = _campaign("broad-1", industries=["Soap & Bath", "Cosmetics & Beauty"])
        broad_2 = _campaign("broad-2", industries=["Soap & Bath", "Cosmetics & Beauty"])
        campaigns = [broad_1, broad_2]
        mapping = HunterIndustryMappingConfig(mapping={
            "Cosmetics & Beauty": [COSMETICS_HUNTER],
            "Soap & Bath": [SOAP_HUNTER],
        })
        # The SAME company is returned by BOTH industry-scoped searches.
        same_company = _discover_response("multiproductco.com", "Multi Product Co")
        transport = _IndustryAwareFakeTransport(
            discover_by_industry={SOAP_HUNTER: same_company, COSMETICS_HUNTER: same_company},
            domain_search_by_domain={
                "multiproductco.com": _domain_search_response("buyer@multiproductco.com", "Alex", "Kim"),
            },
        )
        client = HunterClient("fake-key", transport)
        enrichment = _UnexpectedCallEnrichment()

        plan = plan_hunter_sourcing_for_location(
            _la_location(), client, _tiers(), conn, _cost_policy(),
            campaigns=campaigns, industry_mapping=mapping,
        )
        run = _run(conn, plan.adapters, campaigns, enrichment=enrichment)

        all_leads = repository.list_leads(conn)
        canonical = [l for l in all_leads if l.status != "duplicate"]
        losers = [l for l in all_leads if l.status == "duplicate"]
        assert len(canonical) == 1
        assert run.counts["duplicates"] == 1

        # Cosmetics & Beauty sorts first, so it ran first and owns the
        # canonical attribution; the later Soap & Bath discovery did NOT
        # overwrite it.
        assert canonical[0].industry == "Cosmetics & Beauty"
        assert [l.industry for l in losers] == ["Soap & Bath"]  # provenance of the 2nd scope survives
        assert losers[0].duplicate_of_lead_id == canonical[0].lead_id

        conflict_errors = [
            e for e in repository.list_processing_errors(conn)
            if e.error_type == "conflicting_industry_kept_existing"
        ]
        assert len(conflict_errors) == 1

        # Multi-campaign qualification is unaffected.
        assigned = {a.campaign_id for a in repository.list_current_assignments(conn, canonical[0].lead_id)}
        assert assigned == {"broad-1", "broad-2"}

        # Duplicate discovery cost nothing extra downstream: Domain Search's
        # existing per-domain cache served the second scope, and enrichment
        # was never called.
        assert transport.domain_search_calls.count("multiproductco.com") == 1
        assert enrichment.calls == 0
    finally:
        conn.close()


def test_a_later_duplicate_never_rewrites_an_exported_leads_industry(tmp_path):
    """Direct regression test for the merge defect found on 2026-09-03:
    merge_into_canonical() used the generic "newest non-empty wins" rule for
    `industry`, so a second discovery silently rewrote the attribute the
    canonical's existing assignments/exports were made on."""
    from leadgen.dedup.rules import merge_into_canonical
    from leadgen.storage.models import Lead

    canonical = Lead(
        lead_id="canonical", status="exported", created_at=now_iso(), updated_at=now_iso(),
        email="buyer@multiproductco.com", company_domain="multiproductco.com", industry="Soap & Bath",
    )
    incoming = Lead(
        lead_id="incoming", status="normalized", created_at=now_iso(), updated_at=now_iso(),
        email="buyer@multiproductco.com", company_domain="multiproductco.com", industry="Cosmetics & Beauty",
    )

    merged = merge_into_canonical(canonical, incoming)

    assert merged.industry == "Soap & Bath"
    assert incoming.industry == "Cosmetics & Beauty"  # the incoming record is not mutated either


def test_an_empty_canonical_industry_is_still_filled_in_by_a_duplicate():
    """Protection is "never OVERWRITE", not "never fill" — a canonical with
    no industry at all still benefits from a later record that has one."""
    from leadgen.dedup.rules import merge_into_canonical
    from leadgen.storage.models import Lead

    canonical = Lead(lead_id="c", status="normalized", created_at=now_iso(), updated_at=now_iso(), industry=None)
    incoming = Lead(lead_id="i", status="normalized", created_at=now_iso(), updated_at=now_iso(), industry="Soap & Bath")

    assert merge_into_canonical(canonical, incoming).industry == "Soap & Bath"


# =========================================================================
# 14/15/16/17/18. routing safety
# =========================================================================


def test_ambiguous_industry_lead_cannot_become_a_campaign_lead(tmp_path):
    """The verified defect: with industry_in/title/geography applicable and
    minimum_score 60, a lead with industry=None matching title+geography
    scored 67 and was ASSIGNED. It must now be rejected, with the reason
    recorded for audit."""
    from leadgen.campaigns.router import route_lead
    from leadgen.storage.models import Lead

    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        campaign = _campaign("camp-soap", industries=["Soap & Bath"])
        repository.sync_campaigns(conn, [campaign])
        lead = Lead(
            lead_id="l1", status="verified", created_at=now_iso(), updated_at=now_iso(),
            email="buyer@unknownindustry.com", verified_email="buyer@unknownindustry.com",
            email_verification_status="verified", company_domain="unknownindustry.com",
            country="United States", job_title="Buyer", industry=None,
            candidate_campaign_ids=["camp-soap"],
        )
        repository.insert_lead(conn, lead)

        routed = route_lead(conn, lead, {"camp-soap": campaign})

        assert routed.status == "unmatched"
        assignments = repository.list_campaign_assignments(conn, "l1")
        rejected = [a for a in assignments if a.campaign_id == "camp-soap"]
        assert len(rejected) == 1
        assert rejected[0].assignment_status == "rejected"
        assert rejected[0].score_breakdown["rejected_reason"] == "missing_industry_data"
        # The score itself is untouched - only the assertion is refused.
        assert rejected[0].score_breakdown["score"] >= 60
    finally:
        conn.close()


def test_a_properly_industry_scoped_lead_still_routes_normally(tmp_path):
    from leadgen.campaigns.router import route_lead
    from leadgen.storage.models import Lead

    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        campaign = _campaign("camp-soap", industries=["Soap & Bath"])
        repository.sync_campaigns(conn, [campaign])
        lead = Lead(
            lead_id="l1", status="verified", created_at=now_iso(), updated_at=now_iso(),
            email="buyer@soapmaker.com", verified_email="buyer@soapmaker.com",
            email_verification_status="verified", company_domain="soapmaker.com",
            country="United States", job_title="Buyer", industry="Soap & Bath",
            candidate_campaign_ids=["camp-soap"],
        )
        repository.insert_lead(conn, lead)

        routed = route_lead(conn, lead, {"camp-soap": campaign})

        assert routed.status == "assigned"
        current = repository.list_current_assignments(conn, "l1", status="assigned")
        assert [a.campaign_id for a in current] == ["camp-soap"]
    finally:
        conn.close()


def test_the_gate_does_not_apply_to_a_campaign_with_no_industry_rules(tmp_path):
    """A campaign that does not define industry_in is not industry-defined,
    so an unknown industry cannot make its match unassertable — the gate is
    scoped to campaigns whose relevance actually rests on industry."""
    from leadgen.campaigns.router import route_lead
    from leadgen.storage.models import Lead

    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        campaign = _campaign("camp-any", industries=[])
        repository.sync_campaigns(conn, [campaign])
        lead = Lead(
            lead_id="l1", status="verified", created_at=now_iso(), updated_at=now_iso(),
            email="buyer@somewhere.com", verified_email="buyer@somewhere.com",
            email_verification_status="verified", company_domain="somewhere.com",
            country="United States", job_title="Buyer", industry=None,
            candidate_campaign_ids=["camp-any"],
        )
        repository.insert_lead(conn, lead)

        assert route_lead(conn, lead, {"camp-any": campaign}).status == "assigned"
    finally:
        conn.close()


def test_multi_campaign_assignment_and_outreach_selection_are_unchanged(tmp_path):
    """A properly industry-scoped lead still qualifies for every campaign it
    matches, and still gets exactly ONE of them selected for this cycle's
    outreach, with the rest retained."""
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        specialist = _campaign("camp-soap", industries=["Soap & Bath"])
        broad = _campaign("camp-broad", industries=["Soap & Bath", "Cosmetics & Beauty"])
        campaigns = [specialist, broad]
        mapping = HunterIndustryMappingConfig(mapping={"Soap & Bath": [SOAP_HUNTER]})
        transport = _IndustryAwareFakeTransport(
            discover_by_industry={SOAP_HUNTER: _discover_response("soapmaker.com", "Soap Maker Co")},
            domain_search_by_domain={"soapmaker.com": _domain_search_response("buyer@soapmaker.com", "Priya", "Nair")},
        )
        client = HunterClient("fake-key", transport)
        sheet_writer = InMemorySheetWriter()

        plan = plan_hunter_sourcing_for_location(
            _la_location(), client, _tiers(), conn, _cost_policy(),
            campaigns=campaigns, industry_mapping=mapping,
        )
        run = _run(conn, plan.adapters, campaigns, sheet_writer=sheet_writer)

        lead = next(l for l in repository.list_leads(conn))
        assert run.counts["assigned"] == {"camp-soap": 1, "camp-broad": 1}  # multi-campaign qualification intact
        current = {a.campaign_id: a.assignment_status for a in repository.list_current_assignments(conn, lead.lead_id)}
        assert current == {"camp-soap": "exported", "camp-broad": "retained_for_future"}
        assert len(sheet_writer.rows[("SHEET_camp-soap", "Leads")]) == 1
        assert ("SHEET_camp-broad", "Leads") not in sheet_writer.rows
    finally:
        conn.close()


def test_title_hierarchy_scoring_is_unchanged(tmp_path):
    """The gate must not have perturbed scoring itself: an irrelevant-title
    lead is scored exactly as before — the title dimension does not match
    and is recorded in excluded_rules. As of 2026-09-04 this case is also
    correctly REJECTED by the mandatory-title gate (router.py
    _has_no_approved_title_match — see tests/
    test_mandatory_title_qualification.py for the dedicated coverage); the
    industry gate specifically plays no part, since industry is known."""
    from leadgen.campaigns.router import route_lead
    from leadgen.storage.models import Lead

    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        campaign = _campaign("camp-soap", industries=["Soap & Bath"])
        repository.sync_campaigns(conn, [campaign])
        lead = Lead(
            lead_id="l1", status="verified", created_at=now_iso(), updated_at=now_iso(),
            email="pr@soapmaker.com", verified_email="pr@soapmaker.com",
            email_verification_status="verified", company_domain="soapmaker.com",
            country="United States", job_title="Senior VP of Public Relations", industry="Soap & Bath",
            candidate_campaign_ids=["camp-soap"],
        )
        repository.insert_lead(conn, lead)

        routed = route_lead(conn, lead, {"camp-soap": campaign})

        breakdown = repository.list_campaign_assignments(conn, "l1")[0].score_breakdown
        assert "title_keywords" in breakdown["excluded_rules"]  # PR title still scores 0 on titles
        assert breakdown["title_tier_matched"] is None
        assert breakdown["score"] >= 60  # still would have passed on score alone
        assert routed.status == "unmatched"
        assert breakdown["rejected_reason"] == "no_approved_title_match"  # the mandatory-title gate, not industry
    finally:
        conn.close()


def test_a_single_failed_dimension_still_clears_minimum_score_by_design(tmp_path):
    """Pins a REAL characteristic of the shipped scoring config that this
    task deliberately did NOT change (§5: do not invent a new scoring
    system). With three applicable dimensions (industry/title/geography) and
    minimum_score 60, any ONE of them failing still yields 67 and assigns.

    The industry case is now closed by the router's ambiguous-industry gate
    — an unknown industry can no longer ride title+geography into a
    campaign. The title case remains open by design: it is a business
    threshold decision (raise minimum_score above 67, or make a relevant
    title mandatory), not something to change unilaterally here. This test
    exists so that behavior is visible and deliberate rather than a
    surprise in a future production run."""
    from leadgen.campaigns.loader import load_pipeline_config
    from leadgen.scoring.icp import score_lead
    from leadgen.storage.models import Lead

    _, campaigns = load_campaigns(CONFIG_DIR / "campaigns.yaml")
    pipeline_config = load_pipeline_config(CONFIG_DIR / "pipeline.yaml")
    campaign = next(c for c in campaigns if c.campaign_id == "camp-08")

    def _score(**fields):
        lead = Lead(lead_id="x", status="v", created_at=now_iso(), updated_at=now_iso(), **fields)
        return score_lead(lead, campaign.icp_rules, campaign.exclusions, pipeline_config.title_tier_weights)

    assert campaign.minimum_score == 60
    everything = _score(industry="Soap & Bath", country="United States", job_title="Buyer")
    assert everything.score == 100

    irrelevant_title = _score(industry="Soap & Bath", country="United States", job_title="Senior VP of Public Relations")
    assert irrelevant_title.score == 67  # still clears 60 - the open business decision

    unknown_industry = _score(industry=None, country="United States", job_title="Buyer")
    assert unknown_industry.score == 67  # scores the same, but the router gate now refuses to assign it


# =========================================================================
# 19/20/21. location configuration
# =========================================================================


def test_los_angeles_still_comes_from_configuration_and_completes(tmp_path):
    from leadgen.sourcing.base import LocationSourcingPlan
    from leadgen.sourcing.base import SourcingResult
    from leadgen.common.provider_status import ProviderStatus

    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        location_config = load_location_coverage_config(CONFIG_DIR / "location_coverage.yaml")
        assert location_config.country == "United States"
        assert location_config.starting_state == "CA"
        # 2026-09-08 "USA-wide campaign-demand-driven sourcing" task: Los
        # Angeles stays FIRST (this test's own point - the location this
        # cycle actually selects/completes below is unaffected), but the
        # real config now queues more cities after it.
        assert location_config.states[0].cities[0] == "Los Angeles"
        # 2026-09-08: now the client's real, confirmed tracking sheet ID -
        # irrelevant to this test either way, since sourcing/coverage never
        # reads this field regardless of whether it's set.
        assert location_config.tracking_google_sheet_id

        campaigns = [_campaign("c1", industries=["Soap & Bath"])]

        class _NoResultsAdapter:
            def fetch(self):
                return SourcingResult(status=ProviderStatus.AVAILABLE, leads=[])

        result = run_location_sourcing_cycle(
            conn, location_config,
            lambda location: LocationSourcingPlan(
                adapters=[_NoResultsAdapter()], sourced_scopes=["Soap & Bath"], skipped_scopes=[],
            ),
            campaigns=campaigns, pipeline_config=_pipeline_config(1), cost_policy=_cost_policy(),
            data_policy=DATA_POLICY, enrichment_provider_name="not_configured",
            enrichment_provider=_UnexpectedCallEnrichment(),
            verification_provider_name="not_configured", verification_provider=_UnexpectedCallVerification(),
            verification_status_mapping={}, content_store=_EmptyContentStore(),
            sheet_writer=InMemorySheetWriter(),
        )

        assert result.location.state == "CA"
        assert result.location.city_or_area == "Los Angeles"
        assert result.status == "sourced"

        stored = repository.list_location_coverage_for_state(conn, "United States", "CA")[0]
        assert stored.coverage_status == "completed"  # coverage state persisted
    finally:
        conn.close()


def test_tracking_sheet_id_does_not_break_config_loading_or_coverage(tmp_path):
    location_config = load_location_coverage_config(CONFIG_DIR / "location_coverage.yaml")
    industry_mapping = load_hunter_industry_mapping(CONFIG_DIR / "hunter_industry_mapping.yaml")

    assert location_config.tracking_google_sheet_id  # real, confirmed value as of 2026-09-08
    assert location_config.tracking_sheet_tab == "Coverage"
    assert industry_mapping.mapping  # the rest of configuration loads fine regardless

    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        from leadgen.sourcing.location_coverage import select_next_sourcing_location

        location = select_next_sourcing_location(conn, location_config)
        assert location.city_or_area == "Los Angeles"  # SQLite coverage works with no tracking Sheet
    finally:
        conn.close()
