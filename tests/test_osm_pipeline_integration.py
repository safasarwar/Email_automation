"""Real, end-to-end tests proving an OSM-discovered company is treated
EXACTLY like a Hunter-discovered one by every downstream pipeline stage
(2026-09-12 "validate the B2B quality concern" / "verify filtering and
provenance" requirements) — dedup, industry provenance, and the mandatory
approved-title gate all apply identically regardless of which company-
discovery source found the company. No real OSM/Hunter/HTTP call anywhere
in this file.
"""

from __future__ import annotations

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
from leadgen.sourcing.base import RawLead, SourcingResult
from leadgen.sourcing.company_discovery import CompanyCandidate, CompanyDiscoveryResult
from leadgen.sourcing.company_discovery_fallback import FallbackCompanyDiscoveryProvider
from leadgen.sourcing.contact_discovery import ContactCandidate, ContactDiscoveryResult, TitleTierLists
from leadgen.sourcing.email_discovery import EmailFinderResult
from leadgen.sourcing.hunter_source_adapter import HunterSourceAdapter, HunterSourceAdapterConfig
from leadgen.storage import repository
from leadgen.storage.db import connect, init_db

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


def _campaign() -> Campaign:
    return Campaign(
        campaign_id="camp-05", campaign_name="camp-05", domain="eliquidboxes.com",
        google_sheet_id="SHEET_camp-05", sheet_tab="Leads", priority=10, active=True, config_version=1,
        mailboxes=["a@eliquidboxes.com"],
        icp_rules=ICPRules(
            industry_in=["Vape & E-Cigarette"], geography_in=["United States"],
            title_keywords_primary=["Buyer", "Purchasing Manager", "Owner"],
        ),
        minimum_score=60, exclusions=[], template_ids=TemplateIds(),
    )


def _tiers() -> TitleTierLists:
    return TitleTierLists(primary=["Buyer", "Purchasing Manager", "Owner"], secondary=[], executive=[])


class _EmptyContentStore:
    def get_template(self, template_id):
        return None

    def get_sequence(self, sequence_id):
        return None


class _UnexpectedEnrichment:
    def fetch(self, lead, fields):
        raise AssertionError("enrichment not expected")


class _UnexpectedVerification:
    def verify(self, email):
        raise AssertionError("verification not expected - lead should never reach it if rejected earlier")


class _FakeOsmSource:
    """Stands in for OsmOverpassCompanyDiscoveryProvider - same
    CompanyDiscoveryProvider protocol, real class not needed for this test."""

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


def _cost_policy() -> CostPolicyConfig:
    def free(name):
        return name, CostPolicyProvider(enabled=True, approved=True, cost_tier="free", paid_usage_authorized=False)

    return CostPolicyConfig(providers=dict([
        free("hunter_discover"), free("hunter_domain_search"), free("hunter_email_finder"),
        free("osm_overpass_company_discovery"), free("company_discovery_fallback_chain"),
    ]))


def test_osm_discovered_lead_with_no_approved_title_is_rejected_not_assigned(tmp_path):
    """The exact mandatory-title-gate scenario, run against an OSM-sourced
    company: industry + geography are both fine, but the contact's title is
    irrelevant - must be rejected, never assigned merely because industry
    provenance came from OSM instead of Hunter."""
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        company = CompanyCandidate(
            domain="examplevapeshop.com", name="Example Vape Shop",
            source="osm_overpass_company_discovery", country="United States", industry="Vape & E-Cigarette",
        )
        irrelevant_contact = ContactCandidate(
            company_domain="examplevapeshop.com", company_name="Example Vape Shop",
            first_name="Pat", last_name="Smith", job_title="Marketing Coordinator",
            source="hunter_domain_search", email="pat@examplevapeshop.com",
            email_verification_status="verified", email_verification_provider="hunter_domain_search",
            email_verified_at=now_iso(),
        )
        company_discovery_provider = FallbackCompanyDiscoveryProvider(
            conn, _cost_policy(),
            sources=[("hunter_discover", None), ("osm_overpass_company_discovery", _FakeOsmSource([company]))],
        )
        adapter = HunterSourceAdapter(
            conn,
            HunterSourceAdapterConfig(
                company_discovery_provider_name="company_discovery_fallback_chain",
                company_discovery_provider=company_discovery_provider,
                contact_discovery_providers=[("hunter_domain_search", _FakeContactDiscovery(irrelevant_contact))],
                email_finder_provider_name="hunter_email_finder",
                email_finder_provider=_NeverCalledEmailFinder(),
                tiers=_tiers(),
                cost_policy=_cost_policy(),
            ),
        )

        run = run_pipeline(
            conn, source_adapters=[adapter], campaigns=[_campaign()], pipeline_config=_pipeline_config(),
            cost_policy=_cost_policy(), data_policy=DATA_POLICY,
            enrichment_provider_name="not_configured", enrichment_provider=_UnexpectedEnrichment(),
            verification_provider_name="not_configured", verification_provider=_UnexpectedVerification(),
            verification_status_mapping={}, content_store=_EmptyContentStore(), sheet_writer=InMemorySheetWriter(),
        )

        assert run.counts["exported"] == 0
        lead = next(l for l in repository.list_leads(conn))
        assignments = repository.list_current_assignments(conn, lead.lead_id)
        assert not any(a.assignment_status == "assigned" for a in assignments)
    finally:
        conn.close()


def test_osm_discovered_lead_with_approved_title_and_industry_can_still_be_assigned(tmp_path):
    """Positive counterpart: same OSM-sourced company, but a genuinely
    approved title - proves the gate isn't blanket-rejecting OSM leads,
    only ones that fail the SAME rules every other lead is held to."""
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        company = CompanyCandidate(
            domain="examplevapeco.com", name="Example Vape Co",
            source="osm_overpass_company_discovery", country="United States", industry="Vape & E-Cigarette",
        )
        approved_contact = ContactCandidate(
            company_domain="examplevapeco.com", company_name="Example Vape Co",
            first_name="Jamie", last_name="Lee", job_title="Purchasing Manager",
            source="hunter_domain_search", email="jamie@examplevapeco.com",
            email_verification_status="verified", email_verification_provider="hunter_domain_search",
            email_verified_at=now_iso(),
        )
        company_discovery_provider = FallbackCompanyDiscoveryProvider(
            conn, _cost_policy(),
            sources=[("hunter_discover", None), ("osm_overpass_company_discovery", _FakeOsmSource([company]))],
        )
        adapter = HunterSourceAdapter(
            conn,
            HunterSourceAdapterConfig(
                company_discovery_provider_name="company_discovery_fallback_chain",
                company_discovery_provider=company_discovery_provider,
                contact_discovery_providers=[("hunter_domain_search", _FakeContactDiscovery(approved_contact))],
                email_finder_provider_name="hunter_email_finder",
                email_finder_provider=_NeverCalledEmailFinder(),
                tiers=_tiers(),
                cost_policy=_cost_policy(),
            ),
        )

        run = run_pipeline(
            conn, source_adapters=[adapter], campaigns=[_campaign()], pipeline_config=_pipeline_config(),
            cost_policy=_cost_policy(), data_policy=DATA_POLICY,
            enrichment_provider_name="not_configured", enrichment_provider=_UnexpectedEnrichment(),
            verification_provider_name="not_configured", verification_provider=_UnexpectedVerification(),
            verification_status_mapping={}, content_store=_EmptyContentStore(), sheet_writer=InMemorySheetWriter(),
        )

        assert run.counts["exported"] == 1
        lead = next(l for l in repository.list_leads(conn))
        assert lead.industry == "Vape & E-Cigarette"
    finally:
        conn.close()


def test_company_found_by_osm_and_later_by_hunter_deduplicates_to_one_canonical_lead(tmp_path):
    """Cross-source dedup: the SAME real-world company (same domain+contact
    identity), discovered once via OSM and once via Hunter (e.g. across two
    different location cycles), must remain ONE canonical lead - the
    EXISTING pre-enrichment dedup (domain+contact match) is source-agnostic
    and requires no change for this."""
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        contact = ContactCandidate(
            company_domain="samecompany.com", company_name="Same Company",
            first_name="Jamie", last_name="Lee", job_title="Purchasing Manager",
            source="hunter_domain_search", email="jamie@samecompany.com",
            email_verification_status="verified", email_verification_provider="hunter_domain_search",
            email_verified_at=now_iso(),
        )
        osm_company = CompanyCandidate(domain="samecompany.com", name="Same Company", source="osm_overpass_company_discovery", country="United States", industry="Vape & E-Cigarette")
        hunter_company = CompanyCandidate(domain="samecompany.com", name="Same Company", source="hunter_discover", country="United States", industry="Vape & E-Cigarette")

        osm_adapter = HunterSourceAdapter(
            conn,
            HunterSourceAdapterConfig(
                company_discovery_provider_name="company_discovery_fallback_chain",
                company_discovery_provider=FallbackCompanyDiscoveryProvider(
                    conn, _cost_policy(), sources=[("hunter_discover", None), ("osm_overpass_company_discovery", _FakeOsmSource([osm_company]))],
                ),
                contact_discovery_providers=[("hunter_domain_search", _FakeContactDiscovery(contact))],
                email_finder_provider_name="hunter_email_finder", email_finder_provider=_NeverCalledEmailFinder(),
                tiers=_tiers(), cost_policy=_cost_policy(),
            ),
        )
        hunter_adapter = HunterSourceAdapter(
            conn,
            HunterSourceAdapterConfig(
                company_discovery_provider_name="hunter_discover",
                company_discovery_provider=_FakeOsmSource([hunter_company]),  # any CompanyDiscoveryProvider works here
                contact_discovery_providers=[("hunter_domain_search", _FakeContactDiscovery(contact))],
                email_finder_provider_name="hunter_email_finder", email_finder_provider=_NeverCalledEmailFinder(),
                tiers=_tiers(), cost_policy=_cost_policy(),
            ),
        )

        run = run_pipeline(
            conn, source_adapters=[osm_adapter, hunter_adapter], campaigns=[_campaign()], pipeline_config=_pipeline_config(),
            cost_policy=_cost_policy(), data_policy=DATA_POLICY,
            enrichment_provider_name="not_configured", enrichment_provider=_UnexpectedEnrichment(),
            verification_provider_name="not_configured", verification_provider=_UnexpectedVerification(),
            verification_status_mapping={}, content_store=_EmptyContentStore(), sheet_writer=InMemorySheetWriter(),
        )

        # CLAUDE.md §12: the duplicate ROW itself is preserved (terminal
        # status="duplicate", never deleted) - list_leads() legitimately
        # returns both rows. The real assertion is exactly ONE CANONICAL
        # (non-duplicate) lead, with the other pointing at it.
        all_leads = repository.list_leads(conn)
        canonical_leads = [l for l in all_leads if l.status != "duplicate"]
        duplicate_leads = [l for l in all_leads if l.status == "duplicate"]
        assert len(canonical_leads) == 1
        assert len(duplicate_leads) == 1
        assert duplicate_leads[0].duplicate_of_lead_id == canonical_leads[0].lead_id
        assert run.counts["duplicates"] == 1
        assert run.counts["exported"] == 1  # exactly one canonical lead exported, never twice
    finally:
        conn.close()


def test_fallback_orchestrator_calls_osm_at_most_once_per_discover_call(tmp_path):
    """No internal retry loop: one .discover() call on the chain makes AT
    MOST one real OSM call, never more - proven with a call-counting fake,
    not just structural inspection."""
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        class _CountingOsmSource:
            def __init__(self):
                self.calls = 0

            def discover(self):
                self.calls += 1
                return CompanyDiscoveryResult(status=ProviderStatus.AVAILABLE, companies=[
                    CompanyCandidate(domain="x.com", name="X", source="osm_overpass_company_discovery"),
                ])

        osm = _CountingOsmSource()
        chain = FallbackCompanyDiscoveryProvider(conn, _cost_policy(), sources=[("hunter_discover", None), ("osm_overpass_company_discovery", osm)])

        result = chain.discover()

        assert osm.calls == 1
        assert len(result.companies) == 1

        chain.discover()  # a second, separate .discover() invocation
        assert osm.calls == 2  # exactly one MORE real call, never a retry-loop multiple
    finally:
        conn.close()


def test_osm_discovered_lead_can_match_multiple_campaigns(tmp_path):
    """Existing multi-campaign eligibility (CLAUDE.md §3) is completely
    unaffected by which source discovered the company - an OSM-sourced
    lead matching two campaigns' ICP gets BOTH assignments, exactly like a
    Hunter-sourced one would."""
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        specialist = _campaign()  # camp-05, Vape & E-Cigarette only
        broad = Campaign(
            campaign_id="camp-02", campaign_name="camp-02", domain="customboxesplace.com",
            google_sheet_id="SHEET_camp-02", sheet_tab="Leads", priority=10, active=True, config_version=1,
            mailboxes=["a@customboxesplace.com"],
            icp_rules=ICPRules(
                industry_in=["Vape & E-Cigarette", "Cosmetics & Beauty"], geography_in=["United States"],
                title_keywords_primary=["Buyer", "Purchasing Manager", "Owner"],
            ),
            minimum_score=60, exclusions=[], template_ids=TemplateIds(),
        )

        company = CompanyCandidate(
            domain="examplevapeco2.com", name="Example Vape Co Two",
            source="osm_overpass_company_discovery", country="United States", industry="Vape & E-Cigarette",
        )
        contact = ContactCandidate(
            company_domain="examplevapeco2.com", company_name="Example Vape Co Two",
            first_name="Robin", last_name="Chen", job_title="Purchasing Manager",
            source="hunter_domain_search", email="robin@examplevapeco2.com",
            email_verification_status="verified", email_verification_provider="hunter_domain_search",
            email_verified_at=now_iso(),
        )
        adapter = HunterSourceAdapter(
            conn,
            HunterSourceAdapterConfig(
                company_discovery_provider_name="company_discovery_fallback_chain",
                company_discovery_provider=FallbackCompanyDiscoveryProvider(
                    conn, _cost_policy(), sources=[("hunter_discover", None), ("osm_overpass_company_discovery", _FakeOsmSource([company]))],
                ),
                contact_discovery_providers=[("hunter_domain_search", _FakeContactDiscovery(contact))],
                email_finder_provider_name="hunter_email_finder", email_finder_provider=_NeverCalledEmailFinder(),
                tiers=_tiers(), cost_policy=_cost_policy(),
            ),
        )

        two_campaign_pipeline_config = PipelineConfig(
            pipeline_version=1, expected_campaign_count=2, expected_total_mailboxes=2,
            expected_mailbox_distribution=[MailboxDistributionEntry(domains=2, mailboxes_per_domain=1)],
            allow_shared_sheet_ids=False, email_verification_ttl_days=30,
            retry=RetryConfig(max_attempts=1, base_delay_seconds=0, max_delay_seconds=0), dry_run_default=False,
        )

        run = run_pipeline(
            conn, source_adapters=[adapter], campaigns=[specialist, broad], pipeline_config=two_campaign_pipeline_config,
            cost_policy=_cost_policy(), data_policy=DATA_POLICY,
            enrichment_provider_name="not_configured", enrichment_provider=_UnexpectedEnrichment(),
            verification_provider_name="not_configured", verification_provider=_UnexpectedVerification(),
            verification_status_mapping={}, content_store=_EmptyContentStore(), sheet_writer=InMemorySheetWriter(),
        )

        # Both campaigns matched during routing (run.counts["assigned"] is
        # the per-campaign counter populated at that phase) - by the time
        # the full cycle completes, one is "exported" (this cycle's
        # outreach selection) and the other "retained_for_future" (the
        # existing, correct multi-campaign-reuse behavior, unrelated to
        # which source discovered the company).
        assert run.counts["assigned"] == {"camp-05": 1, "camp-02": 1}
        lead = next(l for l in repository.list_leads(conn))
        assignments = repository.list_current_assignments(conn, lead.lead_id)
        statuses = {a.campaign_id: a.assignment_status for a in assignments}
        assert set(statuses) == {"camp-05", "camp-02"}
        assert set(statuses.values()) == {"exported", "retained_for_future"}
    finally:
        conn.close()
