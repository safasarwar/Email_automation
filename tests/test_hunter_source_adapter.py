"""Integration tests: HunterSourceAdapter composing company/contact/email
discovery, fed straight into the REAL leadgen/pipeline.py run_pipeline() —
proving the integration point actually works end to end. Every Hunter-
shaped provider here is a fake; no real network call anywhere in this file.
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
from leadgen.common.provider_status import ProviderStatus
from leadgen.enrichment.enrich import EnrichmentResult
from leadgen.export.google_sheets import InMemorySheetWriter
from leadgen.pipeline import run_pipeline
from leadgen.sourcing.company_discovery import CompanyCandidate, CompanyDiscoveryResult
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
        "company_size": ["icp_scoring", "export"],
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
        retry=RetryConfig(max_attempts=2, base_delay_seconds=0, max_delay_seconds=0),
        dry_run_default=False,
    )


def _campaign() -> Campaign:
    return Campaign(
        campaign_id="camp-01", campaign_name="Test", domain="example.com", google_sheet_id="sheet-1",
        sheet_tab="Leads", priority=10, active=True, config_version=1, mailboxes=["a@example.com"],
        icp_rules=ICPRules(geography_in=["United States"]), minimum_score=1, exclusions=[], template_ids=TemplateIds(),
    )


def _tiers() -> TitleTierLists:
    return TitleTierLists(primary=["Packaging Engineer", "Buyer"], secondary=[], executive=["Founder"])


class _FakeCompanyDiscovery:
    def __init__(self, companies):
        self.companies = companies

    def discover(self):
        return CompanyDiscoveryResult(status=ProviderStatus.AVAILABLE, companies=self.companies)


class _FakeContactDiscovery:
    """Stands in for HunterDomainSearchProvider - returns a contact WITH
    email+verification already populated, exactly like the real one does."""

    def __init__(self, candidate: ContactCandidate | None):
        self.candidate = candidate
        self.calls = 0

    def discover(self, company_name, company_domain):
        self.calls += 1
        return ContactDiscoveryResult(status=ProviderStatus.AVAILABLE, candidates=[self.candidate] if self.candidate else [])


class _NeverCalledEmailFinder:
    """Used to prove Email Finder is never invoked when Domain Search
    already supplied an email — the confirmed secondary/fallback role."""

    def find_email(self, **kwargs):
        raise AssertionError("Email Finder must not be called when the contact already has an email")


def _cost_policy() -> CostPolicyConfig:
    def free(name):
        return name, CostPolicyProvider(enabled=True, approved=True, cost_tier="free", paid_usage_authorized=False)

    return CostPolicyConfig(providers=dict([
        free("hunter_discover"), free("hunter_domain_search"), free("hunter_email_finder"),
        free("enrich"), free("verify"), free("website_team_page_scraper"),
        free("la_open_data_company_discovery"),
    ]))


class _EnrichmentProvider:
    def fetch(self, lead, fields):
        return EnrichmentResult(status=ProviderStatus.AVAILABLE, fields={})


class _VerificationProvider:
    def verify(self, email):
        raise AssertionError("verify() must not be called - the pre-seeded Hunter verification should be fresh")


class _EmptyContentStore:
    def get_template(self, template_id):
        return None

    def get_sequence(self, sequence_id):
        return None


def test_hunter_source_adapter_end_to_end_through_real_pipeline(tmp_path):
    """Company discovery -> contact discovery (with inline email +
    verification, like Domain Search) -> RawLead -> the REAL run_pipeline()
    -> export. No enrichment or verification provider call needed because
    Hunter already supplied a fresh, verified email."""
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        from leadgen.common.ids import now_iso

        contact = ContactCandidate(
            company_domain="examplecandleco.com", company_name="Example Candle Co",
            first_name="Shantaija", last_name="Rice", job_title="Packaging Engineer",
            source="hunter_domain_search", source_url="https://linkedin.com/x",
            email="s.rice@examplecandleco.com",
            email_verification_status="verified",
            email_verification_provider="hunter_domain_search",
            email_verified_at=now_iso(),
            email_verification_reason="hunter_status=valid",
        )
        contact_provider = _FakeContactDiscovery(contact)
        adapter = HunterSourceAdapter(
            conn,
            HunterSourceAdapterConfig(
                company_discovery_provider_name="hunter_discover",
                company_discovery_provider=_FakeCompanyDiscovery(
                    [CompanyCandidate(domain="examplecandleco.com", name="Example Candle Co", source="hunter_discover", country="United States", industry="Candles & Home Fragrance")]
                ),
                contact_discovery_providers=[("hunter_domain_search", contact_provider)],
                email_finder_provider_name="hunter_email_finder",
                email_finder_provider=_NeverCalledEmailFinder(),
                tiers=_tiers(),
                cost_policy=_cost_policy(),
            ),
        )

        sheet_writer = InMemorySheetWriter()
        run = run_pipeline(
            conn,
            source_adapters=[adapter],
            campaigns=[_campaign()],
            pipeline_config=_pipeline_config(),
            cost_policy=_cost_policy(),
            data_policy=DATA_POLICY,
            enrichment_provider_name="enrich",
            enrichment_provider=_EnrichmentProvider(),
            verification_provider_name="verify",
            verification_provider=_VerificationProvider(),
            verification_status_mapping={},
            content_store=_EmptyContentStore(),
            sheet_writer=sheet_writer,
        )

        assert contact_provider.calls == 1
        stored = repository.list_leads(conn)
        assert len(stored) == 1
        lead = stored[0]
        assert lead.email == "s.rice@examplecandleco.com"
        assert lead.email_verification_status == "verified"
        assert lead.industry == "Candles & Home Fragrance"  # stamped from company discovery, free
        assert lead.status == "assigned"

        assignment = repository.get_current_assignment(conn, lead.lead_id, "camp-01")
        assert assignment.assignment_status == "exported"
        assert run.counts["exported"] == 1
        assert sheet_writer.rows[("sheet-1", "Leads")][0]["email"] == "s.rice@examplecandleco.com"
    finally:
        conn.close()


def test_hunter_source_adapter_falls_back_to_email_finder_when_contact_has_no_email(tmp_path):
    """A name-only contact (e.g. from the free scraper fallback) correctly
    triggers Email Finder as the secondary step."""
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        name_only_contact = ContactCandidate(
            company_domain="examplecandleco.com", company_name="Example Candle Co",
            first_name="Shantaija", last_name="Rice", job_title="Packaging Engineer",
            source="website_team_page", source_url="https://examplecandleco.com/about",
        )

        class _FoundEmailFinder:
            def find_email(self, *, first_name, last_name, company_domain):
                return EmailFinderResult(
                    status=ProviderStatus.AVAILABLE,
                    candidate=ContactCandidate(
                        company_domain=company_domain, first_name=first_name, last_name=last_name,
                        email="s.rice@examplecandleco.com",
                        email_verification_status="verified",
                        email_verification_provider="hunter_email_finder",
                        email_verified_at="2026-01-01T00:00:00+00:00",
                    ),
                )

        adapter = HunterSourceAdapter(
            conn,
            HunterSourceAdapterConfig(
                company_discovery_provider_name="hunter_discover",
                company_discovery_provider=_FakeCompanyDiscovery(
                    [CompanyCandidate(domain="examplecandleco.com", name="Example Candle Co", source="hunter_discover", country="United States")]
                ),
                contact_discovery_providers=[("website_team_page_scraper", _FakeContactDiscovery(name_only_contact))],
                email_finder_provider_name="hunter_email_finder",
                email_finder_provider=_FoundEmailFinder(),
                tiers=_tiers(),
                cost_policy=_cost_policy(),
            ),
        )

        result = adapter.fetch()

        assert len(result.leads) == 1
        assert result.leads[0].email == "s.rice@examplecandleco.com"
        assert result.leads[0].source == "website_team_page"  # provenance preserved from original discovery
    finally:
        conn.close()


def test_hunter_source_adapter_skips_company_when_no_contact_found(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        adapter = HunterSourceAdapter(
            conn,
            HunterSourceAdapterConfig(
                company_discovery_provider_name="hunter_discover",
                company_discovery_provider=_FakeCompanyDiscovery(
                    [CompanyCandidate(domain="noone-relevant.com", name="Nobody Co", source="hunter_discover")]
                ),
                contact_discovery_providers=[("hunter_domain_search", _FakeContactDiscovery(None))],
                email_finder_provider_name="hunter_email_finder",
                email_finder_provider=_NeverCalledEmailFinder(),
                tiers=_tiers(),
                cost_policy=_cost_policy(),
            ),
        )

        result = adapter.fetch()

        assert result.leads == []
        assert result.status == ProviderStatus.AVAILABLE  # empty is not a failure
    finally:
        conn.close()


# =========================================================================
# 2026-09-09 production-readiness: Hunter company-discovery FAILURE must
# never be silently reported as success, and must never trigger any
# contact-discovery fallback attempt (there is no company-discovery
# scraping fallback - see Docs/sourcing/hunter_industry_mapping_audit.md's
# 2026-09-09 addendum).
# =========================================================================


class _FailingCompanyDiscovery:
    """Simulates a genuine Hunter Discover failure (quota exhaustion,
    provider outage, etc.) - status != AVAILABLE, zero companies."""

    def __init__(self, status: ProviderStatus):
        self.status = status

    def discover(self):
        return CompanyDiscoveryResult(status=self.status, companies=[])


class _MustNotBeCalledContactDiscovery:
    def discover(self, company_name, company_domain):
        raise AssertionError("contact discovery must never run - company discovery found nothing to iterate")


def test_company_discovery_quota_exhaustion_yields_zero_leads_never_fabricated_success(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        adapter = HunterSourceAdapter(
            conn,
            HunterSourceAdapterConfig(
                company_discovery_provider_name="hunter_discover",
                company_discovery_provider=_FailingCompanyDiscovery(ProviderStatus.QUOTA_EXHAUSTED),
                contact_discovery_providers=[("website_team_page_scraper", _MustNotBeCalledContactDiscovery())],
                email_finder_provider_name="hunter_email_finder",
                email_finder_provider=_NeverCalledEmailFinder(),
                tiers=_tiers(),
                cost_policy=_cost_policy(),
            ),
        )

        result = adapter.fetch()

        # Genuinely zero leads, honestly reported - never a fabricated
        # "sourcing worked via scraping" outcome, and the overall fetch()
        # status stays AVAILABLE (the real failure is recorded via
        # errors_module.record_error inside discover_companies(), not by
        # forging a SourcingResult-level failure or a fake success).
        assert result.leads == []
        errors = repository.list_processing_errors(conn)
        assert any(e.error_type == "quota_exhausted" and e.stage == "company_discovery" for e in errors)
    finally:
        conn.close()


def test_company_discovery_unavailable_never_triggers_any_contact_discovery_attempt(tmp_path):
    """Even with a contact-discovery fallback configured, it must never be
    invoked when company discovery itself produced nothing - there are no
    companies to run it against."""
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        adapter = HunterSourceAdapter(
            conn,
            HunterSourceAdapterConfig(
                company_discovery_provider_name="hunter_discover",
                company_discovery_provider=_FailingCompanyDiscovery(ProviderStatus.UNAVAILABLE),
                contact_discovery_providers=[
                    ("hunter_domain_search", _MustNotBeCalledContactDiscovery()),
                    ("website_team_page_scraper", _MustNotBeCalledContactDiscovery()),
                ],
                email_finder_provider_name="hunter_email_finder",
                email_finder_provider=_NeverCalledEmailFinder(),
                tiers=_tiers(),
                cost_policy=_cost_policy(),
            ),
        )

        adapter.fetch()  # would raise via _MustNotBeCalledContactDiscovery if this were violated
    finally:
        conn.close()


# =========================================================================
# 2026-09-16 "genuinely solve the Hunter operational dependency" addition:
# a company discovered with domain=None (e.g. from the LA open-data
# source) must never crash contact discovery, and must never be guessed at
# - it is either resolved via an explicit DomainResolutionProvider or
# safely skipped and recorded.
# =========================================================================


def test_company_with_no_domain_and_no_resolver_is_skipped_and_recorded(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        adapter = HunterSourceAdapter(
            conn,
            HunterSourceAdapterConfig(
                company_discovery_provider_name="la_open_data_company_discovery",
                company_discovery_provider=_FakeCompanyDiscovery(
                    [CompanyCandidate(domain=None, name="Some Registered Business", source="la_open_data_company_discovery")]
                ),
                contact_discovery_providers=[("hunter_domain_search", _MustNotBeCalledContactDiscovery())],
                email_finder_provider_name="hunter_email_finder",
                email_finder_provider=_NeverCalledEmailFinder(),
                tiers=_tiers(),
                cost_policy=_cost_policy(),
            ),
        )

        result = adapter.fetch()

        assert result.leads == []
        errors = repository.list_processing_errors(conn)
        assert any(
            e.error_type == "no_domain_available" and e.provider == "la_open_data_company_discovery"
            for e in errors
        )
    finally:
        conn.close()


def test_company_with_no_domain_is_resolved_when_a_resolver_supplies_one(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        class _FakeResolver:
            def resolve(self, candidate):
                return "resolved-example.com"

        contact = ContactCandidate(
            company_domain="resolved-example.com", company_name="Some Registered Business",
            first_name="Alex", last_name="Rivera", job_title="Buyer",
            source="hunter_domain_search", source_url="https://linkedin.com/x",
        )
        contact_provider = _FakeContactDiscovery(contact)

        from leadgen.sourcing.email_discovery import EmailFinderResult

        class _FoundEmailFinder:
            def find_email(self, *, first_name, last_name, company_domain):
                return EmailFinderResult(
                    status=ProviderStatus.AVAILABLE,
                    candidate=ContactCandidate(
                        company_domain=company_domain, first_name=first_name, last_name=last_name,
                        email="a.rivera@resolved-example.com",
                        email_verification_status="verified",
                        email_verification_provider="hunter_email_finder",
                        email_verified_at="2026-01-01T00:00:00+00:00",
                    ),
                )

        adapter = HunterSourceAdapter(
            conn,
            HunterSourceAdapterConfig(
                company_discovery_provider_name="la_open_data_company_discovery",
                company_discovery_provider=_FakeCompanyDiscovery(
                    [CompanyCandidate(domain=None, name="Some Registered Business", source="la_open_data_company_discovery")]
                ),
                contact_discovery_providers=[("hunter_domain_search", contact_provider)],
                email_finder_provider_name="hunter_email_finder",
                email_finder_provider=_FoundEmailFinder(),
                tiers=_tiers(),
                cost_policy=_cost_policy(),
                domain_resolution_provider=_FakeResolver(),
            ),
        )

        result = adapter.fetch()

        assert contact_provider.calls == 1
        assert len(result.leads) == 1
        assert result.leads[0].email == "a.rivera@resolved-example.com"
        errors = repository.list_processing_errors(conn)
        assert not any(e.error_type == "no_domain_available" for e in errors)
    finally:
        conn.close()


def test_resolver_returning_none_still_safely_skips_never_guesses(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        class _AlwaysFailsResolver:
            def resolve(self, candidate):
                return None

        adapter = HunterSourceAdapter(
            conn,
            HunterSourceAdapterConfig(
                company_discovery_provider_name="la_open_data_company_discovery",
                company_discovery_provider=_FakeCompanyDiscovery(
                    [CompanyCandidate(domain=None, name="Some Registered Business", source="la_open_data_company_discovery")]
                ),
                contact_discovery_providers=[("hunter_domain_search", _MustNotBeCalledContactDiscovery())],
                email_finder_provider_name="hunter_email_finder",
                email_finder_provider=_NeverCalledEmailFinder(),
                tiers=_tiers(),
                cost_policy=_cost_policy(),
                domain_resolution_provider=_AlwaysFailsResolver(),
            ),
        )

        result = adapter.fetch()

        assert result.leads == []
        errors = repository.list_processing_errors(conn)
        assert any(e.error_type == "no_domain_available" for e in errors)
    finally:
        conn.close()


def test_contact_discovery_fallback_provider_is_never_usable_as_a_company_discovery_provider():
    """Structural guarantee (this task's §2 "important correction"):
    WebsiteTeamPageProvider satisfies ContactDiscoveryProvider.discover(self,
    company_name, company_domain) - a fundamentally different signature from
    CompanyDiscoveryProvider.discover(self) (no args). It can never be
    accidentally substituted for Hunter Discover."""
    import inspect

    from leadgen.sourcing.scraping import WebsiteTeamPageProvider

    sig = inspect.signature(WebsiteTeamPageProvider.discover)
    params = list(sig.parameters)
    assert params == ["self", "company_name", "company_domain"]
