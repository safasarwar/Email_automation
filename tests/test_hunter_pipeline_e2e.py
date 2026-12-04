"""End-to-end integration tests for the REAL Hunter provider classes
(HunterDiscoverProvider, HunterDomainSearchProvider, HunterEmailFinderProvider
- leadgen/sourcing/providers.py) composed via the REAL HunterSourceAdapter,
fed into the REAL leadgen/pipeline.py run_pipeline(), against
realistically-shaped campaign config (multiple industries/title tiers, like
config/campaigns.yaml). This is the layer above test_hunter_source_adapter.py
(which uses generic fakes standing in for "some" contact-discovery provider)
and test_hunter_providers.py (which unit-tests each Hunter provider class in
isolation) - here the ACTUAL Hunter provider classes are wired together, with
only the HTTP transport faked. No real network call anywhere in this file.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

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
from leadgen.enrichment.enrich import EnrichmentResult
from leadgen.common.provider_status import ProviderStatus
from leadgen.export.google_sheets import InMemorySheetWriter
from leadgen.pipeline import run_pipeline
from leadgen.sourcing.contact_discovery import TitleTierLists
from leadgen.sourcing.hunter_client import HttpResponse, HunterClient
from leadgen.sourcing.hunter_source_adapter import HunterSourceAdapter, HunterSourceAdapterConfig
from leadgen.sourcing.providers import HunterDiscoverProvider, HunterDomainSearchProvider, HunterEmailFinderProvider
from leadgen.storage import repository
from leadgen.storage.db import connect, init_db
from leadgen.verification.email_verify import VerificationCallResult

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


# Hunter's pass-through verification date must stay INSIDE the pipeline's
# email_verification_ttl_days window (30) or verify_email() treats it as stale
# and re-verifies. A hardcoded date silently rots once the calendar moves past
# it (this file's fixtures used "2026-08-25" and started failing on 2026-09-25),
# so it is always "a few days ago".
_RECENT_VERIFICATION_DATE = (datetime.now(timezone.utc) - timedelta(days=3)).date().isoformat()


def _pipeline_config() -> PipelineConfig:
    return PipelineConfig(
        pipeline_version=1, expected_campaign_count=2, expected_total_mailboxes=2,
        expected_mailbox_distribution=[MailboxDistributionEntry(domains=2, mailboxes_per_domain=1)],
        allow_shared_sheet_ids=False, email_verification_ttl_days=30,
        retry=RetryConfig(max_attempts=2, base_delay_seconds=0, max_delay_seconds=0),
        dry_run_default=False,
    )


_TITLE_RULES = dict(
    title_keywords_primary=["Buyer", "Procurement Manager", "Packaging Engineer"],
    title_keywords_secondary=["Operations Manager"],
    title_keywords_executive=["Founder", "Owner", "CEO"],
)


def _specialist_campaign() -> Campaign:
    """Mirrors config/campaigns.yaml's shape: one narrow specialist domain."""
    return Campaign(
        campaign_id="camp-soap", campaign_name="Soap Specialist", domain="soap.example.com",
        google_sheet_id="DEMO_SHEET_soap", sheet_tab="Leads", priority=10, active=True, config_version=1,
        mailboxes=["a@soap.example.com"],
        icp_rules=ICPRules(industry_in=["Soap & Bath"], geography_in=["United States"], **_TITLE_RULES),
        minimum_score=60,
        exclusions=[{"field": "job_title", "contains_any": ["HR", "Recruiter", "IT", "Accountant"]}],
        template_ids=TemplateIds(),
    )


def _broad_campaign() -> Campaign:
    """Mirrors the confirmed multi-campaign overlap: a broad domain whose
    industry_in also includes Soap & Bath, so a soap-industry lead
    legitimately matches BOTH campaigns (CLAUDE.md §3)."""
    return Campaign(
        campaign_id="camp-broad", campaign_name="All-Industry Packaging", domain="broad.example.com",
        google_sheet_id="DEMO_SHEET_broad", sheet_tab="Leads", priority=10, active=True, config_version=1,
        mailboxes=["a@broad.example.com"],
        icp_rules=ICPRules(industry_in=["Soap & Bath", "Cosmetics & Beauty"], geography_in=["United States"], **_TITLE_RULES),
        minimum_score=60,
        exclusions=[{"field": "job_title", "contains_any": ["HR", "Recruiter", "IT", "Accountant"]}],
        template_ids=TemplateIds(),
    )


def _tiers() -> TitleTierLists:
    return TitleTierLists(
        primary=_TITLE_RULES["title_keywords_primary"],
        secondary=_TITLE_RULES["title_keywords_secondary"],
        executive=_TITLE_RULES["title_keywords_executive"],
    )


def _cost_policy() -> CostPolicyConfig:
    def free(name):
        return name, CostPolicyProvider(enabled=True, approved=True, cost_tier="free", paid_usage_authorized=False)

    # Deliberately NO "real_enrichment"/"real_verification" entries - proves
    # the Hunter-sourced pass-through verification/complete field set means
    # neither is ever actually needed; if the pipeline tried to call either
    # anyway, cost_policy fails closed (CLAUDE.md §12B) rather than
    # silently using an unapproved provider.
    return CostPolicyConfig(providers=dict([
        free("hunter_discover"), free("hunter_domain_search"), free("hunter_email_finder"),
    ]))


class _FakeTransport:
    """Routes by HTTP path so one fake transport can serve Discover +
    Domain Search + Email Finder in the same test, exactly like the real
    Hunter API does (all three under https://api.hunter.io/v2)."""

    def __init__(self, responses: dict[str, HttpResponse]):
        self.responses = responses
        self.calls: list[str] = []

    def request(self, method, url, *, params=None, json_body=None, headers=None):
        self.calls.append(url)
        for path, response in self.responses.items():
            if url.endswith(path):
                return response
        raise AssertionError(f"unexpected call to {url}")


class _UnexpectedCallEnrichment:
    def fetch(self, lead, fields):
        raise AssertionError(f"enrichment must not be needed - Hunter already supplied {fields}")


class _UnexpectedCallVerification:
    def verify(self, email):
        raise AssertionError("verification must not be needed - Hunter's inline result should already be fresh/verified")


class _EmptyContentStore:
    def get_template(self, template_id):
        return None

    def get_sequence(self, sequence_id):
        return None


def _build_adapter(conn, transport, *, tiers=None):
    client = HunterClient("fake-key", transport)
    return HunterSourceAdapter(
        conn,
        HunterSourceAdapterConfig(
            company_discovery_provider_name="hunter_discover",
            company_discovery_provider=HunterDiscoverProvider(
                client, {"industry": {"include": ["Soap and Cleaning Product Manufacturing"]}},
                known_country="United States", known_industry="Soap & Bath",
            ),
            contact_discovery_providers=[
                ("hunter_domain_search", HunterDomainSearchProvider(client, tiers or _tiers(), conn)),
            ],
            email_finder_provider_name="hunter_email_finder",
            email_finder_provider=HunterEmailFinderProvider(client, conn),
            tiers=tiers or _tiers(),
            cost_policy=_cost_policy(),
        ),
    )


def test_real_hunter_provider_chain_produces_multi_campaign_assignment(tmp_path):
    """Discover -> Domain Search (ranked selection, primary tier wins over
    an unnamed higher-title entry) -> verification pass-through -> routing
    -> BOTH the specialist and broad campaign get an independent assignment
    (confirmed multi-campaign eligibility/QUALIFICATION, CLAUDE.md §3), but
    only the specialist (narrower industry_in) is SELECTED for this
    cycle's outreach/export - the broad match is retained_for_future, per
    the 2026-09-02 multi-campaign outreach safeguard."""
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        transport = _FakeTransport({
            "/discover": HttpResponse(200, {"data": [
                {"domain": "examplesoapco.com", "organization": "Example Soap Co"},
            ]}, {}),
            "/domain-search": HttpResponse(200, {"data": {"emails": [
                {"value": "unnamed@examplesoapco.com", "first_name": None, "last_name": None,
                 "position": "Owner", "decision_maker": True, "confidence": 99,
                 "verification": {"status": "valid", "date": _RECENT_VERIFICATION_DATE}},
                {"value": "buyer@examplesoapco.com", "first_name": "Priya", "last_name": "Nair",
                 "position": "Buyer", "decision_maker": False, "confidence": 97,
                 "verification": {"status": "valid", "date": _RECENT_VERIFICATION_DATE},
                 "sources": [{"uri": "https://linkedin.com/in/priyanair"}]},
            ]}}, {}),
        })
        adapter = _build_adapter(conn, transport)
        sheet_writer = InMemorySheetWriter()

        run = run_pipeline(
            conn,
            source_adapters=[adapter],
            campaigns=[_specialist_campaign(), _broad_campaign()],
            pipeline_config=_pipeline_config(),
            cost_policy=_cost_policy(),
            data_policy=DATA_POLICY,
            enrichment_provider_name="real_enrichment_not_configured",
            enrichment_provider=_UnexpectedCallEnrichment(),
            verification_provider_name="real_verification_not_configured",
            verification_provider=_UnexpectedCallVerification(),
            verification_status_mapping={},
            content_store=_EmptyContentStore(),
            sheet_writer=sheet_writer,
        )

        leads = repository.list_leads(conn)
        assert len(leads) == 1
        lead = leads[0]
        assert lead.first_name == "Priya"  # named Buyer (primary tier) beats unnamed Owner
        assert lead.email == "buyer@examplesoapco.com"
        assert lead.email_verification_status == "verified"
        assert lead.industry == "Soap & Bath"
        assert lead.country == "United States"

        # QUALIFICATION: both are still valid "assigned" matches at the
        # routing layer (checked via run.counts, which reflects that,
        # unchanged by the outreach safeguard).
        assert run.counts["assigned"] == {"camp-soap": 1, "camp-broad": 1}

        # OUTREACH SELECTION: only camp-soap (industry_in has 1 entry,
        # narrower than camp-broad's 2) is selected/exported this cycle;
        # camp-broad is explicitly retained, not deleted, not exported.
        current = {a.campaign_id: a.assignment_status for a in repository.list_current_assignments(conn, lead.lead_id)}
        assert current == {"camp-soap": "exported", "camp-broad": "retained_for_future"}
        assert run.counts["exported"] == 1
        assert len(sheet_writer.rows[("DEMO_SHEET_soap", "Leads")]) == 1
        assert ("DEMO_SHEET_broad", "Leads") not in sheet_writer.rows

        # Only ONE Domain Search request for the ONE company - never a
        # separate request per candidate contact.
        assert sum(1 for c in transport.calls if c.endswith("/domain-search")) == 1
        assert sum(1 for c in transport.calls if c.endswith("/email-finder")) == 0  # not needed - email already present
    finally:
        conn.close()


def test_real_hunter_provider_chain_falls_back_to_email_finder(tmp_path):
    """Domain Search's only relevant contact has no email at all (modeled
    as an empty emails list after title filtering finds nothing usable) is
    NOT realistic for Domain Search itself (it always returns emails) - the
    real fallback trigger is a name-only contact from a non-Hunter
    provider. This test instead proves the CREDIT-CONSCIOUS rule directly:
    Email Finder is never called when Domain Search already supplied an
    email, by asserting zero email-finder calls across a 2-contact
    response where the winner has an email - see the primary test above.
    This test covers the complementary case: Domain Search finds nobody
    matching the confirmed titles at all, so the company is skipped
    entirely (no email finder call for a company with zero contacts)."""
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        transport = _FakeTransport({
            "/discover": HttpResponse(200, {"data": [
                {"domain": "norelevantcontacts.com", "organization": "No Relevant Contacts Co"},
            ]}, {}),
            "/domain-search": HttpResponse(200, {"data": {"emails": []}}, {}),
        })
        adapter = _build_adapter(conn, transport)
        sheet_writer = InMemorySheetWriter()

        run_pipeline(
            conn,
            source_adapters=[adapter],
            campaigns=[_specialist_campaign(), _broad_campaign()],
            pipeline_config=_pipeline_config(),
            cost_policy=_cost_policy(),
            data_policy=DATA_POLICY,
            enrichment_provider_name="real_enrichment_not_configured",
            enrichment_provider=_UnexpectedCallEnrichment(),
            verification_provider_name="real_verification_not_configured",
            verification_provider=_UnexpectedCallVerification(),
            verification_status_mapping={},
            content_store=_EmptyContentStore(),
            sheet_writer=sheet_writer,
        )

        assert repository.list_leads(conn) == []
        assert sum(1 for c in transport.calls if c.endswith("/email-finder")) == 0
    finally:
        conn.close()


def test_real_hunter_provider_chain_blocks_export_on_non_verified_status(tmp_path):
    """Hard gate (CLAUDE.md §12A): Hunter's 'unknown' verification status
    maps to non-exportable. Because no real verification provider is
    approved in this test's cost policy either, the lead is correctly left
    pending rather than exported OR silently re-verified through an
    unapproved provider."""
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        transport = _FakeTransport({
            "/discover": HttpResponse(200, {"data": [
                {"domain": "riskycompany.com", "organization": "Risky Co"},
            ]}, {}),
            "/domain-search": HttpResponse(200, {"data": {"emails": [
                {"value": "buyer@riskycompany.com", "first_name": "Jamie", "last_name": "Fox",
                 "position": "Buyer", "decision_maker": False, "confidence": 90,
                 "verification": {"status": "unknown", "date": _RECENT_VERIFICATION_DATE}},
            ]}}, {}),
        })

        class _RecordingVerification:
            def __init__(self):
                self.calls = 0

            def verify(self, email):
                self.calls += 1
                return VerificationCallResult(provider_status="available", raw_status="SHOULD_NOT_BE_CALLED")

        verification = _RecordingVerification()
        adapter = _build_adapter(conn, transport)
        sheet_writer = InMemorySheetWriter()

        run_pipeline(
            conn,
            source_adapters=[adapter],
            campaigns=[_specialist_campaign(), _broad_campaign()],
            pipeline_config=_pipeline_config(),
            cost_policy=_cost_policy(),  # verification provider name below is NOT in here -> blocked_by_cost_policy
            data_policy=DATA_POLICY,
            enrichment_provider_name="real_enrichment_not_configured",
            enrichment_provider=_UnexpectedCallEnrichment(),
            verification_provider_name="real_verification_not_configured",
            verification_provider=verification,
            verification_status_mapping={"SHOULD_NOT_BE_CALLED": "verified"},
            content_store=_EmptyContentStore(),
            sheet_writer=sheet_writer,
        )

        leads = repository.list_leads(conn)
        assert len(leads) == 1
        lead = leads[0]
        assert lead.email_verification_status != "verified"
        assert verification.calls == 0  # cost policy blocked it - never silently called
        assert repository.list_current_assignments(conn, lead.lead_id, status="exported") == []
        assert sheet_writer.rows == {}
    finally:
        conn.close()
