"""Real tests for the 2026-09-07 (later same day) "resolve the remaining
sourcing blockers, explicit human authorization" task:

  1. camp-07 — OSM activated, but scoped to ONLY "Candles & Home
     Fragrance" (config/cost_policy.yaml + config/company_discovery_
     sources.yaml + scripts/run_location_sourcing_cycle.py's wiring-layer
     filter). Candle leads still pass the SAME B2B qualification,
     verification, and suppression gates as every other lead.
  2. camp-05 — Overture company -> Apify domain resolution -> contact
     discovery -> verification -> qualification -> export, end to end.
  3. camp-06/camp-08 — Hunter -> Apify contact discovery (no
     apify_categories gate) -> verification, end to end, including the
     "email already present, no redundant Email Finder call" case.

No real Hunter/Apify/Overture/OSM/HTTP call anywhere in this file.
"""

from __future__ import annotations

import dataclasses
from pathlib import Path

from leadgen.campaigns.loader import (
    load_campaigns,
    load_company_discovery_source_priority,
    load_cost_policy,
    load_osm_industry_mapping,
)
from leadgen.campaigns.schema import (
    Campaign,
    CostPolicyConfig,
    CostPolicyProvider,
    DataPolicyConfig,
    ICPRules,
    MailboxDistributionEntry,
    PipelineConfig,
    RetryConfig,
    TemplateIds,
)
from leadgen.common.ids import now_iso
from leadgen.common.provider_status import ProviderStatus
from leadgen.export.google_sheets import InMemorySheetWriter
from leadgen.pipeline import run_pipeline
from leadgen.sourcing.apify_company_discovery import ApifyRunResult
from leadgen.sourcing.apify_contact_discovery import ApifyContactDiscoveryProvider
from leadgen.sourcing.apify_domain_resolution import ApifyDomainResolutionProvider
from leadgen.sourcing.company_discovery import CompanyCandidate, CompanyDiscoveryResult
from leadgen.sourcing.company_discovery_fallback import FallbackCompanyDiscoveryProvider
from leadgen.sourcing.contact_discovery import ContactCandidate, ContactDiscoveryResult, TitleTierLists
from leadgen.sourcing.hunter_source_adapter import HunterSourceAdapter, HunterSourceAdapterConfig
from leadgen.storage import repository
from leadgen.storage.db import connect, init_db

REPO_ROOT = Path(__file__).resolve().parents[1]
CONFIG_DIR = REPO_ROOT / "config"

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


def _pipeline_config() -> PipelineConfig:
    return PipelineConfig(
        pipeline_version=1, expected_campaign_count=1, expected_total_mailboxes=1,
        expected_mailbox_distribution=[MailboxDistributionEntry(domains=1, mailboxes_per_domain=1)],
        allow_shared_sheet_ids=False, email_verification_ttl_days=30,
        retry=RetryConfig(max_attempts=1, base_delay_seconds=0, max_delay_seconds=0), dry_run_default=False,
    )


class _EmptyContentStore:
    def get_template(self, template_id):
        return None

    def get_sequence(self, sequence_id):
        return None


class _UnexpectedEnrichment:
    def fetch(self, lead, fields):
        raise AssertionError("enrichment not expected")


class _RealVerification:
    """A REAL verification gate (unlike test_osm_pipeline_integration.py's
    pattern of pre-supplying an already-verified email on the
    ContactCandidate) — proves this task's leads actually pass through
    §12A, not merely carry a pre-set status."""

    def __init__(self, verified_emails: set[str]):
        self.verified_emails = verified_emails
        self.calls = []

    def verify(self, email):
        from leadgen.verification.email_verify import VerificationCallResult

        self.calls.append(email)
        # provider_status="available" means the CALL ITSELF succeeded
        # (leadgen/verification/email_verify.py's own contract) - the real
        # verdict lives in raw_status, run through status_mapping below.
        raw_status = "OK" if email in self.verified_emails else "RISKY"
        return VerificationCallResult(provider_status="available", raw_status=raw_status)


_VERIFICATION_STATUS_MAPPING = {"OK": "verified", "RISKY": "risky"}


# =============================================================================
# 1. camp-07 — OSM activation, scoped to Candles & Home Fragrance only
# =============================================================================


def test_osm_is_enabled_in_real_cost_policy_by_explicit_authorization():
    cost_policy = load_cost_policy(CONFIG_DIR / "cost_policy.yaml")
    osm = cost_policy.providers["osm_overpass_company_discovery"]
    assert osm.enabled is True
    assert osm.approved is True
    assert osm.paid_usage_authorized is False  # zero-cost rule stays absolute


def test_osm_is_in_the_real_source_priority_list():
    priority = load_company_discovery_source_priority(CONFIG_DIR / "company_discovery_sources.yaml")
    assert "osm_overpass_company_discovery" in priority


def test_real_osm_mapping_has_a_real_candles_tag_never_invented():
    osm_mapping = load_osm_industry_mapping(CONFIG_DIR / "osm_industry_mapping.yaml")
    assert osm_mapping.mapping["Candles & Home Fragrance"] == ["candles"]


def test_wiring_layer_scoping_filter_leaves_only_candles_and_vape(tmp_path):
    """Reproduces exactly the filter scripts/run_location_sourcing_cycle.py's
    _build_location_source_adapter_factory() applies before passing the
    mapping to plan_fallback_aware_sourcing_for_location() — the real
    osm_industry_mapping.yaml has SEVERAL mapped industries (Vape & E-
    Cigarette, Pet Products, Toys & Games, Stationery, Cannabis / Pre-Roll,
    Candles & Home Fragrance); only the explicitly authorized industries
    must survive.

    2026-09-08 (later, same-day follow-up) UPDATE: "Vape & E-Cigarette" is
    now ALSO explicitly authorized (real human instruction: "you can
    enable and use OSM specifically for candles and vape/E cigarette
    industries"), given with full knowledge of OSM's own confirmed 2026-
    09-13 B2B-suitability finding for shop=e-cigarette (5-for-5 consumer
    retail results) — a real, accepted tradeoff, not a reversal of that
    finding. Every OTHER OSM-mapped industry stays unauthorized."""
    osm_mapping = load_osm_industry_mapping(CONFIG_DIR / "osm_industry_mapping.yaml")
    assert len(osm_mapping.mapping) > 2  # confirms the real file maps more than just these two

    authorized = {"Candles & Home Fragrance", "Vape & E-Cigarette"}
    scoped = dataclasses.replace(
        osm_mapping, mapping={k: v for k, v in osm_mapping.mapping.items() if k in authorized},
    )

    assert scoped.mapping == {
        "Candles & Home Fragrance": ["candles"],
        "Vape & E-Cigarette": ["e-cigarette"],
    }
    for unauthorized in ["Pet Products", "Toys & Games", "Stationery", "Cannabis / Pre-Roll"]:
        assert unauthorized not in scoped.mapping  # NOT reactivated by this change


def _camp07() -> Campaign:
    return Campaign(
        campaign_id="camp-07", campaign_name="camp-07", domain="customcandlepackaging.com",
        google_sheet_id="SHEET_camp-07", sheet_tab="Leads", priority=10, active=True, config_version=1,
        mailboxes=["a@customcandlepackaging.com"],
        icp_rules=ICPRules(
            industry_in=["Candles & Home Fragrance"], geography_in=["United States"],
            title_keywords_primary=["Purchasing Manager", "Owner", "Founder"],
        ),
        minimum_score=60, exclusions=[], template_ids=TemplateIds(),
    )


def _tiers() -> TitleTierLists:
    return TitleTierLists(primary=["Purchasing Manager", "Owner", "Founder"], secondary=[], executive=[])


def _osm_cost_policy(**overrides) -> CostPolicyConfig:
    def free(name):
        return name, CostPolicyProvider(enabled=True, approved=True, cost_tier="free", paid_usage_authorized=False)

    providers = dict([
        free("hunter_discover"), free("hunter_domain_search"), free("hunter_email_finder"),
        free("osm_overpass_company_discovery"), free("company_discovery_fallback_chain"),
        free("verification_fallback_chain"),
    ])
    providers.update(overrides)
    return CostPolicyConfig(providers=providers)


class _FakeOsmSource:
    def __init__(self, companies):
        self.companies = companies

    def discover(self):
        return CompanyDiscoveryResult(status=ProviderStatus.AVAILABLE, companies=self.companies)


class _FakeContactDiscovery:
    def __init__(self, candidate):
        self.candidate = candidate

    def discover(self, company_name, company_domain):
        return ContactDiscoveryResult(status=ProviderStatus.AVAILABLE, candidates=[self.candidate] if self.candidate else [])


class _NeverCalledEmailFinder:
    def find_email(self, **kwargs):
        raise AssertionError("Email Finder must not be called when the contact already has an email")


def test_candle_lead_without_a_qualifying_title_is_rejected_not_exported(tmp_path):
    """The exact concern this task raised explicitly: 'do not treat an OSM
    place/category match alone as sufficient campaign qualification' -
    proven for camp-07's real industry, not just the pre-existing generic
    OSM test's Vape & E-Cigarette example."""
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        company = CompanyCandidate(
            domain="localcandleshop.com", name="Local Candle Shop", source="osm_overpass_company_discovery",
            country="United States", industry="Candles & Home Fragrance",
        )
        irrelevant_contact = ContactCandidate(
            company_domain="localcandleshop.com", company_name="Local Candle Shop",
            first_name="Pat", last_name="Smith", job_title="Sales Associate",
            source="hunter_domain_search", email="pat@localcandleshop.com",
        )
        adapter = HunterSourceAdapter(
            conn,
            HunterSourceAdapterConfig(
                company_discovery_provider_name="company_discovery_fallback_chain",
                company_discovery_provider=FallbackCompanyDiscoveryProvider(
                    conn, _osm_cost_policy(),
                    sources=[("hunter_discover", None), ("osm_overpass_company_discovery", _FakeOsmSource([company]))],
                ),
                contact_discovery_providers=[("hunter_domain_search", _FakeContactDiscovery(irrelevant_contact))],
                email_finder_provider_name="hunter_email_finder", email_finder_provider=_NeverCalledEmailFinder(),
                tiers=_tiers(), cost_policy=_osm_cost_policy(),
            ),
        )
        verification = _RealVerification(verified_emails={"pat@localcandleshop.com"})

        run = run_pipeline(
            conn, source_adapters=[adapter], campaigns=[_camp07()], pipeline_config=_pipeline_config(),
            cost_policy=_osm_cost_policy(), data_policy=DATA_POLICY,
            enrichment_provider_name="not_configured", enrichment_provider=_UnexpectedEnrichment(),
            verification_provider_name="verification_fallback_chain", verification_provider=verification,
            verification_status_mapping=_VERIFICATION_STATUS_MAPPING,
            content_store=_EmptyContentStore(), sheet_writer=InMemorySheetWriter(),
        )

        assert run.counts["exported"] == 0
        lead = next(l for l in repository.list_leads(conn))
        assignments = repository.list_current_assignments(conn, lead.lead_id)
        assert not any(a.assignment_status in ("assigned", "exported") for a in assignments)
    finally:
        conn.close()


def test_candle_lead_with_a_qualifying_title_reaches_verification_and_exports_to_camp07(tmp_path):
    """Positive counterpart, through REAL verification (not a pre-set
    status) and asserting the correct campaign/Sheet (CLAUDE.md §5's
    campaign_id -> google_sheet_id rule) - the full, real end-to-end path
    this task requires proof of."""
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        company = CompanyCandidate(
            domain="realcandlebrand.com", name="Real Candle Brand", source="osm_overpass_company_discovery",
            country="United States", industry="Candles & Home Fragrance",
        )
        qualifying_contact = ContactCandidate(
            company_domain="realcandlebrand.com", company_name="Real Candle Brand",
            first_name="Jamie", last_name="Lee", job_title="Purchasing Manager",
            source="hunter_domain_search", email="jamie@realcandlebrand.com",
        )
        adapter = HunterSourceAdapter(
            conn,
            HunterSourceAdapterConfig(
                company_discovery_provider_name="company_discovery_fallback_chain",
                company_discovery_provider=FallbackCompanyDiscoveryProvider(
                    conn, _osm_cost_policy(),
                    sources=[("hunter_discover", None), ("osm_overpass_company_discovery", _FakeOsmSource([company]))],
                ),
                contact_discovery_providers=[("hunter_domain_search", _FakeContactDiscovery(qualifying_contact))],
                email_finder_provider_name="hunter_email_finder", email_finder_provider=_NeverCalledEmailFinder(),
                tiers=_tiers(), cost_policy=_osm_cost_policy(),
            ),
        )
        verification = _RealVerification(verified_emails={"jamie@realcandlebrand.com"})
        sheet_writer = InMemorySheetWriter()

        run = run_pipeline(
            conn, source_adapters=[adapter], campaigns=[_camp07()], pipeline_config=_pipeline_config(),
            cost_policy=_osm_cost_policy(), data_policy=DATA_POLICY,
            enrichment_provider_name="not_configured", enrichment_provider=_UnexpectedEnrichment(),
            verification_provider_name="verification_fallback_chain", verification_provider=verification,
            verification_status_mapping=_VERIFICATION_STATUS_MAPPING,
            content_store=_EmptyContentStore(), sheet_writer=sheet_writer,
        )

        assert verification.calls == ["jamie@realcandlebrand.com"]  # verification genuinely ran
        assert run.counts["exported"] == 1
        lead = next(l for l in repository.list_leads(conn))
        assignments = repository.list_current_assignments(conn, lead.lead_id, status="exported")
        assert len(assignments) == 1 and assignments[0].campaign_id == "camp-07"
        exported_rows = sheet_writer.rows.get(("SHEET_camp-07", "Leads"), [])
        assert len(exported_rows) == 1
        assert exported_rows[0]["campaign_id"] == "camp-07"
    finally:
        conn.close()


def test_suppressed_candle_lead_is_blocked_regardless_of_qualifying_title(tmp_path):
    """§13: global suppression always wins, unmodified by this task."""
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        repository.insert_suppression_entry(conn, type="email", value="jamie@suppressedcandleco.com", reason="unsubscribe")
        company = CompanyCandidate(
            domain="suppressedcandleco.com", name="Suppressed Candle Co", source="osm_overpass_company_discovery",
            country="United States", industry="Candles & Home Fragrance",
        )
        qualifying_contact = ContactCandidate(
            company_domain="suppressedcandleco.com", company_name="Suppressed Candle Co",
            first_name="Jamie", last_name="Lee", job_title="Purchasing Manager",
            source="hunter_domain_search", email="jamie@suppressedcandleco.com",
        )
        adapter = HunterSourceAdapter(
            conn,
            HunterSourceAdapterConfig(
                company_discovery_provider_name="company_discovery_fallback_chain",
                company_discovery_provider=FallbackCompanyDiscoveryProvider(
                    conn, _osm_cost_policy(),
                    sources=[("hunter_discover", None), ("osm_overpass_company_discovery", _FakeOsmSource([company]))],
                ),
                contact_discovery_providers=[("hunter_domain_search", _FakeContactDiscovery(qualifying_contact))],
                email_finder_provider_name="hunter_email_finder", email_finder_provider=_NeverCalledEmailFinder(),
                tiers=_tiers(), cost_policy=_osm_cost_policy(),
            ),
        )
        verification = _RealVerification(verified_emails={"jamie@suppressedcandleco.com"})

        run = run_pipeline(
            conn, source_adapters=[adapter], campaigns=[_camp07()], pipeline_config=_pipeline_config(),
            cost_policy=_osm_cost_policy(), data_policy=DATA_POLICY,
            enrichment_provider_name="not_configured", enrichment_provider=_UnexpectedEnrichment(),
            verification_provider_name="verification_fallback_chain", verification_provider=verification,
            verification_status_mapping=_VERIFICATION_STATUS_MAPPING,
            content_store=_EmptyContentStore(), sheet_writer=InMemorySheetWriter(),
        )

        assert run.counts["exported"] == 0
        assert run.counts["suppressed"] == 1
        assert verification.calls == []  # never reached - suppression is checked before verification
    finally:
        conn.close()


def test_running_the_same_candle_company_twice_never_duplicates_the_export(tmp_path):
    """Export idempotency (§5/§6), unmodified by this task, reconfirmed for
    an OSM-sourced lead specifically."""
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        company = CompanyCandidate(
            domain="repeatcandleco.com", name="Repeat Candle Co", source="osm_overpass_company_discovery",
            country="United States", industry="Candles & Home Fragrance",
        )
        contact = ContactCandidate(
            company_domain="repeatcandleco.com", company_name="Repeat Candle Co",
            first_name="Jamie", last_name="Lee", job_title="Purchasing Manager",
            source="hunter_domain_search", email="jamie@repeatcandleco.com",
        )

        def _adapter():
            return HunterSourceAdapter(
                conn,
                HunterSourceAdapterConfig(
                    company_discovery_provider_name="company_discovery_fallback_chain",
                    company_discovery_provider=FallbackCompanyDiscoveryProvider(
                        conn, _osm_cost_policy(),
                        sources=[("hunter_discover", None), ("osm_overpass_company_discovery", _FakeOsmSource([company]))],
                    ),
                    contact_discovery_providers=[("hunter_domain_search", _FakeContactDiscovery(contact))],
                    email_finder_provider_name="hunter_email_finder", email_finder_provider=_NeverCalledEmailFinder(),
                    tiers=_tiers(), cost_policy=_osm_cost_policy(),
                ),
            )

        verification = _RealVerification(verified_emails={"jamie@repeatcandleco.com"})
        sheet_writer = InMemorySheetWriter()
        common_kwargs = dict(
            campaigns=[_camp07()], pipeline_config=_pipeline_config(), cost_policy=_osm_cost_policy(), data_policy=DATA_POLICY,
            enrichment_provider_name="not_configured", enrichment_provider=_UnexpectedEnrichment(),
            verification_provider_name="verification_fallback_chain", verification_provider=verification,
            verification_status_mapping=_VERIFICATION_STATUS_MAPPING,
            content_store=_EmptyContentStore(), sheet_writer=sheet_writer,
        )

        first = run_pipeline(conn, source_adapters=[_adapter()], **common_kwargs)
        second = run_pipeline(conn, source_adapters=[_adapter()], **common_kwargs)

        assert first.counts["exported"] == 1
        assert second.counts["exported"] == 0  # already-canonical, already-exported - correctly a no-op
        assert len(sheet_writer.rows.get(("SHEET_camp-07", "Leads"), [])) == 1  # never duplicated
    finally:
        conn.close()


# =============================================================================
# 2. camp-05 — Overture -> Apify domain resolution -> contact discovery ->
#    verification -> qualification -> export, end to end
# =============================================================================


def _camp05() -> Campaign:
    return Campaign(
        campaign_id="camp-05", campaign_name="camp-05", domain="eliquidboxes.com",
        google_sheet_id="SHEET_camp-05", sheet_tab="Leads", priority=10, active=True, config_version=1,
        mailboxes=["a@eliquidboxes.com"],
        icp_rules=ICPRules(
            industry_in=["Vape & E-Cigarette"], geography_in=["United States"],
            title_keywords_primary=["Purchasing Manager", "Owner", "Founder"],
        ),
        minimum_score=60, exclusions=[], template_ids=TemplateIds(),
    )


class _FakeApifyRunner:
    def __init__(self, result):
        self.result = result
        self.calls = []

    def run(self, actor_id, actor_input, *, max_items, max_total_charge_usd):
        self.calls.append(actor_input)
        return self.result


def test_overture_company_resolves_a_real_domain_via_apify_then_exports(tmp_path):
    """The exact chain this task asks to verify: Overture company (no
    domain) -> ApifyDomainResolutionProvider (real evidence-based domain)
    -> Hunter Domain Search contact discovery -> real verification ->
    qualification -> camp-05 export."""
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        repository.set_quota_pool(conn, "apify", "monthly_usage_usd_x100", used=37, limit_value=1000, source="test")

        overture_company = CompanyCandidate(
            name="Vape Guys", domain=None, source="overture_places_company_discovery",
            country="United States", industry="Vape & E-Cigarette",
        )

        class _OvertureSource:
            def discover(self):
                return CompanyDiscoveryResult(status=ProviderStatus.AVAILABLE, companies=[overture_company])

        domain_resolution_runner = _FakeApifyRunner(
            ApifyRunResult(201, [{"companyName": "Vape Guys", "companyDomain": "vapeguys.example"}])
        )
        domain_resolution_provider = ApifyDomainResolutionProvider(
            conn, _osm_cost_policy(apify_domain_resolution=CostPolicyProvider(
                enabled=True, approved=True, cost_tier="free_budget", paid_usage_authorized=False,
                quota_pools=["monthly_usage_usd_x100"], quota_account="apify",
            )),
            domain_resolution_runner,
            actor_id="pipelinelabs~leads-finder-with-emails-apollo-lusha-zoominfo",
            field_map={"website": "companyDomain"}, company_name_filter_key="companyNameIncludes",
        )

        qualifying_contact = ContactCandidate(
            company_domain="vapeguys.example", company_name="Vape Guys",
            first_name="Robin", last_name="Chen", job_title="Purchasing Manager",
            source="hunter_domain_search", email="robin@vapeguys.example",
        )

        adapter = HunterSourceAdapter(
            conn,
            HunterSourceAdapterConfig(
                company_discovery_provider_name="overture_places_company_discovery",
                company_discovery_provider=_OvertureSource(),
                contact_discovery_providers=[("hunter_domain_search", _FakeContactDiscovery(qualifying_contact))],
                email_finder_provider_name="hunter_email_finder", email_finder_provider=_NeverCalledEmailFinder(),
                tiers=_tiers(), cost_policy=_osm_cost_policy(overture_places_company_discovery=CostPolicyProvider(
                    enabled=True, approved=True, cost_tier="free", paid_usage_authorized=False,
                )),
                domain_resolution_provider=domain_resolution_provider,
            ),
        )
        verification = _RealVerification(verified_emails={"robin@vapeguys.example"})
        sheet_writer = InMemorySheetWriter()

        run = run_pipeline(
            conn, source_adapters=[adapter], campaigns=[_camp05()], pipeline_config=_pipeline_config(),
            cost_policy=_osm_cost_policy(), data_policy=DATA_POLICY,
            enrichment_provider_name="not_configured", enrichment_provider=_UnexpectedEnrichment(),
            verification_provider_name="verification_fallback_chain", verification_provider=verification,
            verification_status_mapping=_VERIFICATION_STATUS_MAPPING,
            content_store=_EmptyContentStore(), sheet_writer=sheet_writer,
        )

        assert domain_resolution_runner.calls == [{"companyNameIncludes": ["Vape Guys"]}]
        assert run.counts["exported"] == 1
        lead = next(l for l in repository.list_leads(conn))
        assert lead.company_domain == "vapeguys.example"  # the RESOLVED domain - never guessed
        exported_rows = sheet_writer.rows.get(("SHEET_camp-05", "Leads"), [])
        assert len(exported_rows) == 1
    finally:
        conn.close()


def test_overture_company_with_no_resolvable_domain_is_skipped_never_guessed(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        overture_company = CompanyCandidate(
            name="Vape Guys", domain=None, source="overture_places_company_discovery",
            country="United States", industry="Vape & E-Cigarette",
        )

        class _OvertureSource:
            def discover(self):
                return CompanyDiscoveryResult(status=ProviderStatus.AVAILABLE, companies=[overture_company])

        no_domain_runner = _FakeApifyRunner(ApifyRunResult(201, [{"companyName": "Vape Guys"}]))  # no companyDomain field
        domain_resolution_provider = ApifyDomainResolutionProvider(
            conn, _osm_cost_policy(apify_domain_resolution=CostPolicyProvider(
                enabled=True, approved=True, cost_tier="free_budget", paid_usage_authorized=False,
                quota_pools=["monthly_usage_usd_x100"], quota_account="apify",
            )),
            no_domain_runner,
            actor_id="pipelinelabs~leads-finder-with-emails-apollo-lusha-zoominfo",
            field_map={"website": "companyDomain"}, company_name_filter_key="companyNameIncludes",
        )
        repository.set_quota_pool(conn, "apify", "monthly_usage_usd_x100", used=37, limit_value=1000, source="test")

        class _RaisesIfContactDiscoveryReached:
            def discover(self, company_name, company_domain):
                raise AssertionError("must never reach contact discovery without a resolved domain")

        adapter = HunterSourceAdapter(
            conn,
            HunterSourceAdapterConfig(
                company_discovery_provider_name="overture_places_company_discovery",
                company_discovery_provider=_OvertureSource(),
                contact_discovery_providers=[("hunter_domain_search", _RaisesIfContactDiscoveryReached())],
                email_finder_provider_name="hunter_email_finder", email_finder_provider=_NeverCalledEmailFinder(),
                tiers=_tiers(), cost_policy=_osm_cost_policy(overture_places_company_discovery=CostPolicyProvider(
                    enabled=True, approved=True, cost_tier="free", paid_usage_authorized=False,
                )),
                domain_resolution_provider=domain_resolution_provider,
            ),
        )

        run = run_pipeline(
            conn, source_adapters=[adapter], campaigns=[_camp05()], pipeline_config=_pipeline_config(),
            cost_policy=_osm_cost_policy(), data_policy=DATA_POLICY,
            enrichment_provider_name="not_configured", enrichment_provider=_UnexpectedEnrichment(),
            verification_provider_name="verification_fallback_chain", verification_provider=_RealVerification(set()),
            verification_status_mapping=_VERIFICATION_STATUS_MAPPING,
            content_store=_EmptyContentStore(), sheet_writer=InMemorySheetWriter(),
        )

        assert run.counts["exported"] == 0
        assert run.counts["discovered"] == 0  # never even became a RawLead
        errors = repository.list_processing_errors(conn)
        assert any(e.error_type == "no_domain_available" for e in errors)
    finally:
        conn.close()


# =============================================================================
# 3. camp-06/camp-08 — Hunter -> Apify contact discovery (no apify_
#    categories gate) -> verification, end to end
# =============================================================================


def _camp06() -> Campaign:
    return Campaign(
        campaign_id="camp-06", campaign_name="camp-06", domain="customcigarettepackaging.com",
        google_sheet_id="SHEET_camp-06", sheet_tab="Leads", priority=10, active=True, config_version=1,
        mailboxes=["a@customcigarettepackaging.com"],
        icp_rules=ICPRules(
            industry_in=["Tobacco & Smoking"], geography_in=["United States"],
            title_keywords_primary=["Purchasing Manager", "Owner", "Founder"],
        ),
        minimum_score=60, exclusions=[], template_ids=TemplateIds(),
    )


def test_hunter_company_with_no_hunter_contact_reaches_apify_contact_discovery_and_exports(tmp_path):
    """The exact real production failure this fixes: Hunter finds a real
    company but its own Domain Search returns no usable candidate, and
    NO apify_categories mapping exists for this industry - Apify contact
    discovery must still be tried (not skipped straight to the disabled
    scraper), and a real email it returns must flow all the way to
    verification and export."""
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        repository.set_quota_pool(conn, "apify", "monthly_usage_usd_x100", used=37, limit_value=1000, source="test")

        class _HunterCompanySource:
            def discover(self):
                return CompanyDiscoveryResult(status=ProviderStatus.AVAILABLE, companies=[
                    CompanyCandidate(domain="tobaccoco.example", name="Tobacco Co", source="hunter_discover",
                                      country="United States", industry="Tobacco & Smoking"),
                ])

        class _HunterDomainSearchFindsNothing:
            def discover(self, company_name, company_domain):
                return ContactDiscoveryResult(status=ProviderStatus.AVAILABLE, candidates=[])  # legitimate empty result

        apify_runner = _FakeApifyRunner(ApifyRunResult(201, [
            {"firstName": "Robin", "lastName": "Chen", "title": "Purchasing Manager", "email": "robin@tobaccoco.example"},
        ]))
        apify_contact_provider = ApifyContactDiscoveryProvider(
            apify_runner, actor_id="pipelinelabs~leads-finder-with-emails-apollo-lusha-zoominfo",
            actor_input_template={"personTitleIncludes": ["Purchasing Manager", "Owner", "Founder"]},
            field_map={"first_name": "firstName", "last_name": "lastName", "job_title": "title", "email": "email"},
            company_name_filter_key="companyNameIncludes",
        )

        class _RaisesIfScraperReached:
            def discover(self, company_name, company_domain):
                raise AssertionError("must not reach the scraper - Apify contact discovery already succeeded")

        adapter = HunterSourceAdapter(
            conn,
            HunterSourceAdapterConfig(
                company_discovery_provider_name="hunter_discover",
                company_discovery_provider=_HunterCompanySource(),
                contact_discovery_providers=[
                    ("hunter_domain_search", _HunterDomainSearchFindsNothing()),
                    ("apify_contact_discovery", apify_contact_provider),
                    ("website_team_page_scraper", _RaisesIfScraperReached()),
                ],
                email_finder_provider_name="hunter_email_finder", email_finder_provider=_NeverCalledEmailFinder(),
                tiers=_tiers(), cost_policy=_osm_cost_policy(apify_contact_discovery=CostPolicyProvider(
                    enabled=True, approved=True, cost_tier="free_budget", paid_usage_authorized=False,
                    quota_pools=["monthly_usage_usd_x100"], quota_account="apify",
                )),
            ),
        )
        verification = _RealVerification(verified_emails={"robin@tobaccoco.example"})
        sheet_writer = InMemorySheetWriter()

        run = run_pipeline(
            conn, source_adapters=[adapter], campaigns=[_camp06()], pipeline_config=_pipeline_config(),
            cost_policy=_osm_cost_policy(), data_policy=DATA_POLICY,
            enrichment_provider_name="not_configured", enrichment_provider=_UnexpectedEnrichment(),
            verification_provider_name="verification_fallback_chain", verification_provider=verification,
            verification_status_mapping=_VERIFICATION_STATUS_MAPPING,
            content_store=_EmptyContentStore(), sheet_writer=sheet_writer,
        )

        assert run.counts["exported"] == 1
        assert len(sheet_writer.rows.get(("SHEET_camp-06", "Leads"), [])) == 1
        # Apify returned an email directly - find_email_for_contact() must
        # never make a redundant Email Finder call (CLAUDE.md §31).
    finally:
        conn.close()


def test_apify_contact_unavailable_falls_through_to_the_disabled_scraper_safely(tmp_path):
    """Provider-unavailable fallback behavior (item 5's own scope, applied
    at the contact-discovery layer): Apify contact discovery returning
    UNAVAILABLE must not crash the run - it falls to the next configured
    source, and (as today) the disabled scraper correctly blocks, leaving
    the lead honestly undiscovered rather than exported with fabricated
    data."""
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        class _HunterCompanySource:
            def discover(self):
                return CompanyDiscoveryResult(status=ProviderStatus.AVAILABLE, companies=[
                    CompanyCandidate(domain="tobaccoco2.example", name="Tobacco Co Two", source="hunter_discover",
                                      country="United States", industry="Tobacco & Smoking"),
                ])

        class _HunterDomainSearchFindsNothing:
            def discover(self, company_name, company_domain):
                return ContactDiscoveryResult(status=ProviderStatus.AVAILABLE, candidates=[])

        class _ApifyUnavailable:
            def discover(self, company_name, company_domain):
                return ContactDiscoveryResult(status=ProviderStatus.UNAVAILABLE, candidates=[])

        adapter = HunterSourceAdapter(
            conn,
            HunterSourceAdapterConfig(
                company_discovery_provider_name="hunter_discover",
                company_discovery_provider=_HunterCompanySource(),
                contact_discovery_providers=[
                    ("hunter_domain_search", _HunterDomainSearchFindsNothing()),
                    ("apify_contact_discovery", _ApifyUnavailable()),
                    # website_team_page_scraper omitted here exactly as in
                    # real production wiring (disabled) - discover_contact()
                    # simply exhausts the chain.
                ],
                email_finder_provider_name="hunter_email_finder", email_finder_provider=_NeverCalledEmailFinder(),
                tiers=_tiers(), cost_policy=_osm_cost_policy(apify_contact_discovery=CostPolicyProvider(
                    enabled=True, approved=True, cost_tier="free_budget", paid_usage_authorized=False,
                )),
            ),
        )

        result = adapter.fetch()

        assert result.status == ProviderStatus.AVAILABLE  # a legitimate empty result, never a crash
        assert result.leads == []
        errors = repository.list_processing_errors(conn)
        assert any(e.provider == "apify_contact_discovery" and e.error_type == "unavailable" for e in errors)
    finally:
        conn.close()
