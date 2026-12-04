"""End-to-end tests for leadgen/pipeline.py's run_pipeline() orchestrator,
wiring every generic stage together with mocked/fake providers and
synthetic leads/campaigns. No real Apollo/scraping/verification-vendor/
Google API calls anywhere in this file.
"""

from __future__ import annotations

import pytest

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
from leadgen.sourcing.base import RawLead, SourcingResult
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

STATUS_MAPPING = {"OK": "verified", "BAD": "invalid"}


def _pipeline_config(**overrides) -> PipelineConfig:
    defaults = dict(
        pipeline_version=1,
        expected_campaign_count=1,
        expected_total_mailboxes=1,
        expected_mailbox_distribution=[MailboxDistributionEntry(domains=1, mailboxes_per_domain=1)],
        allow_shared_sheet_ids=False,
        email_verification_ttl_days=30,
        retry=RetryConfig(max_attempts=2, base_delay_seconds=0, max_delay_seconds=0),
        dry_run_default=False,
    )
    defaults.update(overrides)
    return PipelineConfig(**defaults)


def _campaign(campaign_id="camp-01", *, priority=10, **icp_overrides) -> Campaign:
    return Campaign(
        campaign_id=campaign_id,
        campaign_name=f"Campaign {campaign_id}",
        domain="example.com",
        google_sheet_id=f"sheet-{campaign_id}",
        sheet_tab="Leads",
        priority=priority,
        active=True,
        config_version=1,
        mailboxes=["a@example.com"],
        icp_rules=ICPRules(**icp_overrides),
        minimum_score=1,
        exclusions=[],
        template_ids=TemplateIds(),
    )


def _cost_policy(**providers) -> CostPolicyConfig:
    return CostPolicyConfig(providers=providers or {
        "enrich": CostPolicyProvider(enabled=True, approved=True, cost_tier="free", paid_usage_authorized=False),
        "verify": CostPolicyProvider(enabled=True, approved=True, cost_tier="free", paid_usage_authorized=False),
    })


class _FakeSourceAdapter:
    def __init__(self, leads: list[RawLead], status: ProviderStatus = ProviderStatus.AVAILABLE):
        self.leads = leads
        self.status = status

    def fetch(self):
        return SourcingResult(status=self.status, leads=self.leads)


class _CountingEnrichmentProvider:
    def __init__(self, fields: dict | None = None, status=ProviderStatus.AVAILABLE):
        self.fields = fields or {}
        self.status = status
        self.calls = 0

    def fetch(self, lead, fields):
        self.calls += 1
        return EnrichmentResult(status=self.status, fields=self.fields)


class _CountingVerificationProvider:
    def __init__(self, raw_status="OK", provider_status="available"):
        self.raw_status = raw_status
        self.provider_status = provider_status
        self.calls = 0

    def verify(self, email):
        self.calls += 1
        return VerificationCallResult(provider_status=self.provider_status, raw_status=self.raw_status)


class _EmptyContentStore:
    def get_template(self, template_id):
        return None

    def get_sequence(self, sequence_id):
        return None


def _run(
    tmp_path,
    *,
    leads,
    campaigns,
    enrichment_provider=None,
    verification_provider=None,
    pipeline_config=None,
    dry_run=None,
    sheet_writer=None,
):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    sheet_writer = sheet_writer or InMemorySheetWriter()
    run = run_pipeline(
        conn,
        source_adapters=[_FakeSourceAdapter(leads)],
        campaigns=campaigns,
        pipeline_config=pipeline_config or _pipeline_config(),
        cost_policy=_cost_policy(),
        data_policy=DATA_POLICY,
        enrichment_provider_name="enrich",
        enrichment_provider=enrichment_provider or _CountingEnrichmentProvider(),
        verification_provider_name="verify",
        verification_provider=verification_provider or _CountingVerificationProvider(),
        verification_status_mapping=STATUS_MAPPING,
        content_store=_EmptyContentStore(),
        sheet_writer=sheet_writer,
        dry_run=dry_run,
    )
    return conn, run, sheet_writer


# --- full happy path ---------------------------------------------------


def test_full_happy_path_sources_through_export(tmp_path):
    campaigns = [_campaign(geography_in=["United States"])]
    enrichment = _CountingEnrichmentProvider(fields={"company_domain": "example.com"})
    verification = _CountingVerificationProvider(raw_status="OK")
    leads = [
        RawLead(
            source="mock_source", source_record_id="rec-1",
            first_name="Ada", last_name="Lovelace", email="ADA@Example.com ",
            company_name="Example Inc", country="US", job_title="VP Sales",
        )
    ]

    conn, run, writer = _run(tmp_path, leads=leads, campaigns=campaigns, enrichment_provider=enrichment, verification_provider=verification)
    try:
        stored = repository.list_leads(conn)
        assert len(stored) == 1
        lead = stored[0]
        assert lead.email == "ada@example.com"  # normalized
        assert lead.status == "assigned"  # lead-level: routing outcome only
        assignment = repository.get_current_assignment(conn, lead.lead_id, "camp-01")
        assert assignment.assignment_status == "exported"
        assert enrichment.calls == 1  # company_domain was missing pre-enrichment
        assert verification.calls == 1
        assert writer.rows[("sheet-camp-01", "Leads")][0]["email"] == "ada@example.com"
        assert run.status == "completed"
        assert run.counts["exported"] == 1
        assert run.counts["assigned"] == {"camp-01": 1}
    finally:
        conn.close()


# --- pre-enrichment dedup duplicate does not reprocess the canonical ----
# (regression: a real live test found a later same-domain/same-name
# duplicate caused the ALREADY fully-processed, already-exported canonical
# to be run back through enrichment/verification/routing a second time
# within the same run, wasting provider calls and — via the old
# merge_into_canonical() email-overwrite — corrupting its email)


def test_pass1_duplicate_does_not_reprocess_or_reverify_the_canonical(tmp_path):
    campaigns = [_campaign(geography_in=["United States"])]
    enrichment = _CountingEnrichmentProvider(fields={"company_domain": "example.com"})
    verification = _CountingVerificationProvider(raw_status="OK")
    leads = [
        RawLead(
            source="mock_source", source_record_id="rec-1",
            first_name="Ada", last_name="Lovelace", email="ada@example.com",
            country="US", job_title="VP Sales",
        ),
        # Same identity (domain + name, filled in by enrichment on lead 1)
        # but a DIFFERENT email - matches Pass 1's conservative domain+name
        # rule, not an exact-email match.
        RawLead(
            source="mock_source", source_record_id="rec-2",
            first_name="Ada", last_name="Lovelace", email="ada.alt@example.com",
            company_domain="example.com", country="US", job_title="VP Sales",
        ),
    ]

    conn, run, writer = _run(tmp_path, leads=leads, campaigns=campaigns, enrichment_provider=enrichment, verification_provider=verification)
    try:
        stored = [l for l in repository.list_leads(conn) if l.status != "duplicate"]
        assert len(stored) == 1
        canonical = stored[0]
        assert canonical.email == "ada@example.com"  # kept - never silently overwritten
        assert enrichment.calls == 1  # not called again for the duplicate
        assert verification.calls == 1  # not re-verified because of the later duplicate
        assert run.counts["duplicates"] == 1
        assert len(writer.rows[("sheet-camp-01", "Leads")]) == 1  # no second/corrupted export
        errors = repository.list_processing_errors(conn)
        assert any(e.error_type == "conflicting_email_kept_existing" for e in errors)
    finally:
        conn.close()


# --- zero candidate campaigns short-circuit -----------------------------


def test_zero_candidate_campaigns_skips_enrichment_and_verification_entirely(tmp_path):
    campaigns = [_campaign(geography_in=["United States"])]  # only campaign requires US
    enrichment = _CountingEnrichmentProvider()
    verification = _CountingVerificationProvider()
    leads = [RawLead(source="mock_source", source_record_id="rec-1", email="a@example.com", country="Germany")]

    conn, run, writer = _run(tmp_path, leads=leads, campaigns=campaigns, enrichment_provider=enrichment, verification_provider=verification)
    try:
        stored = repository.list_leads(conn)
        assert stored[0].status == "unmatched"
        assert enrichment.calls == 0
        assert verification.calls == 0
        assert writer.rows == {}
        assert run.counts["unmatched"] == 1
    finally:
        conn.close()


# --- suppression ---------------------------------------------------------


def test_suppressed_lead_never_reaches_export(tmp_path):
    campaigns = [_campaign()]
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    from leadgen.suppression import suppression_list

    suppression_list.add_email(conn, "blocked@example.com", reason="unsubscribe")

    writer = InMemorySheetWriter()
    run = run_pipeline(
        conn,
        source_adapters=[_FakeSourceAdapter([RawLead(source="mock_source", email="blocked@example.com")])],
        campaigns=campaigns,
        pipeline_config=_pipeline_config(),
        cost_policy=_cost_policy(),
        data_policy=DATA_POLICY,
        enrichment_provider_name="enrich",
        enrichment_provider=_CountingEnrichmentProvider(),
        verification_provider_name="verify",
        verification_provider=_CountingVerificationProvider(),
        verification_status_mapping=STATUS_MAPPING,
        content_store=_EmptyContentStore(),
        sheet_writer=writer,
    )
    try:
        stored = repository.list_leads(conn)
        assert stored[0].status == "suppressed"
        assert writer.rows == {}
        assert run.counts["suppressed"] == 1
    finally:
        conn.close()


# --- zero-cost policy blocking -------------------------------------------


def test_disabled_enrichment_provider_blocks_enrichment_but_pipeline_continues(tmp_path):
    campaigns = [_campaign(geography_in=["United States"])]
    enrichment = _CountingEnrichmentProvider(fields={"company_domain": "example.com"})
    verification = _CountingVerificationProvider()
    leads = [RawLead(source="mock_source", email="a@example.com", country="US")]

    conn = connect(tmp_path / "t.db")
    init_db(conn)
    writer = InMemorySheetWriter()
    blocked_cost_policy = CostPolicyConfig(
        providers={
            "enrich": CostPolicyProvider(enabled=False, approved=True, cost_tier="free", paid_usage_authorized=False),
            "verify": CostPolicyProvider(enabled=True, approved=True, cost_tier="free", paid_usage_authorized=False),
        }
    )

    run_pipeline(
        conn,
        source_adapters=[_FakeSourceAdapter(leads)],
        campaigns=campaigns,
        pipeline_config=_pipeline_config(),
        cost_policy=blocked_cost_policy,
        data_policy=DATA_POLICY,
        enrichment_provider_name="enrich",
        enrichment_provider=enrichment,
        verification_provider_name="verify",
        verification_provider=verification,
        verification_status_mapping=STATUS_MAPPING,
        content_store=_EmptyContentStore(),
        sheet_writer=writer,
    )
    try:
        assert enrichment.calls == 0
        errors = repository.list_processing_errors(conn)
        assert any(e.error_type == "blocked_by_cost_policy" and e.stage == "enrichment" for e in errors)
        # company_domain never got filled in, but the pipeline still ran to
        # completion for this lead rather than crashing
        stored = repository.list_leads(conn)
        assert stored[0].company_domain is None
    finally:
        conn.close()


# --- dry run ---------------------------------------------------------------


def test_dry_run_does_not_write_to_sheet_or_create_export_records(tmp_path):
    campaigns = [_campaign(geography_in=["United States"])]
    leads = [RawLead(source="mock_source", source_record_id="rec-1", email="a@example.com", country="US")]

    conn, run, writer = _run(
        tmp_path, leads=leads, campaigns=campaigns,
        enrichment_provider=_CountingEnrichmentProvider(fields={"company_domain": "example.com"}),
        verification_provider=_CountingVerificationProvider(raw_status="OK"),
        dry_run=True,
    )
    try:
        assert writer.rows == {}
        stored = repository.list_leads(conn)
        assert stored[0].status == "assigned"  # lead-level: routing outcome only
        assignment = repository.get_current_assignment(conn, stored[0].lead_id, "camp-01")
        assert assignment.assignment_status == "campaign_prepared"  # prepared, not exported
        assert run.dry_run is True
        assert run.counts["exported"] == 1  # "would export"

        export_records = conn.execute("SELECT COUNT(*) FROM export_records").fetchone()[0]
        assert export_records == 0
    finally:
        conn.close()


def test_dry_run_never_touches_the_real_google_sheets_adapter_at_all(tmp_path):
    """Stronger structural proof than "the mock writer's rows stayed
    empty": wires the ACTUAL production leadgen.export.google_sheets_gspread
    .GoogleSheetsWriter, whose client factory raises if it is ever called
    for real auth - proving dry_run=True never even attempts to reach
    Google, not merely that a mock happened not to record anything."""
    from leadgen.export.google_sheets_gspread import GoogleSheetsWriter

    def _must_not_authenticate():
        raise AssertionError("dry run must never construct/authenticate a real Sheets client")

    real_shaped_writer = GoogleSheetsWriter(None, client_factory=_must_not_authenticate)

    campaigns = [_campaign(geography_in=["United States"])]
    leads = [RawLead(source="mock_source", source_record_id="rec-1", email="a@example.com", country="US")]

    conn, run, writer = _run(
        tmp_path, leads=leads, campaigns=campaigns,
        enrichment_provider=_CountingEnrichmentProvider(fields={"company_domain": "example.com"}),
        verification_provider=_CountingVerificationProvider(raw_status="OK"),
        dry_run=True,
        sheet_writer=real_shaped_writer,
    )
    try:
        assert run.dry_run is True
        assert run.counts["exported"] == 1  # "would export"
    finally:
        conn.close()


# --- rerun idempotency -----------------------------------------------------


def test_rerunning_same_source_record_does_not_duplicate_leads_or_exports(tmp_path):
    campaigns = [_campaign(geography_in=["United States"])]
    leads = [
        RawLead(
            source="mock_source", source_record_id="rec-1", email="a@example.com",
            country="US", first_name="Ada", last_name="Lovelace",
        )
    ]
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    writer = InMemorySheetWriter()

    def _one_run():
        return run_pipeline(
            conn,
            source_adapters=[_FakeSourceAdapter(leads)],
            campaigns=campaigns,
            pipeline_config=_pipeline_config(),
            cost_policy=_cost_policy(),
            data_policy=DATA_POLICY,
            enrichment_provider_name="enrich",
            enrichment_provider=_CountingEnrichmentProvider(fields={"company_domain": "example.com"}),
            verification_provider_name="verify",
            verification_provider=_CountingVerificationProvider(raw_status="OK"),
            verification_status_mapping=STATUS_MAPPING,
            content_store=_EmptyContentStore(),
            sheet_writer=writer,
        )

    try:
        _one_run()
        _one_run()

        all_leads = repository.list_leads(conn)
        canonical_leads = [lead for lead in all_leads if lead.status != "duplicate"]
        assert len(canonical_leads) == 1
        assert len(all_leads) == 2  # second run's raw record became a tracked duplicate row

        assert len(writer.rows[("sheet-camp-01", "Leads")]) == 1  # exported exactly once
    finally:
        conn.close()


def test_wrong_sheet_protection_end_to_end(tmp_path):
    """Two campaigns, two leads each matching only their own campaign —
    proves the pipeline never crosses a lead into the other campaign's
    sheet."""
    camp_a = _campaign("camp-a", industry_in=["SaaS"])
    camp_b = _campaign("camp-b", industry_in=["Retail"])
    leads = [
        RawLead(source="mock_source", source_record_id="a", email="a@example.com", industry="SaaS"),
        RawLead(source="mock_source", source_record_id="b", email="b@example.com", industry="Retail"),
    ]

    two_campaign_config = _pipeline_config(
        expected_campaign_count=2,
        expected_total_mailboxes=2,
        expected_mailbox_distribution=[MailboxDistributionEntry(domains=2, mailboxes_per_domain=1)],
    )
    conn, run, writer = _run(
        tmp_path, leads=leads, campaigns=[camp_a, camp_b],
        enrichment_provider=_CountingEnrichmentProvider(fields={"company_domain": "example.com"}),
        verification_provider=_CountingVerificationProvider(raw_status="OK"),
        pipeline_config=two_campaign_config,
    )
    try:
        assert writer.rows[("sheet-camp-a", "Leads")][0]["email"] == "a@example.com"
        assert writer.rows[("sheet-camp-b", "Leads")][0]["email"] == "b@example.com"
        assert len(writer.rows[("sheet-camp-a", "Leads")]) == 1
        assert len(writer.rows[("sheet-camp-b", "Leads")]) == 1
    finally:
        conn.close()


# --- source-supplied verification pass-through (Hunter Domain Search/Email Finder) --


def test_fresh_source_supplied_verification_skips_redundant_verification_call(tmp_path):
    """A RawLead carrying an already-verified result (Hunter Domain Search
    verifies inline) must not trigger a second, redundant verification
    call — leadgen/verification/email_verify.py's existing TTL-based
    needs_verification() check is what makes this work, unchanged."""
    campaigns = [_campaign(geography_in=["United States"])]
    verification = _CountingVerificationProvider()
    from leadgen.common.ids import now_iso

    leads = [
        RawLead(
            source="hunter_domain_search", email="a@example.com", country="US",
            first_name="Ada", last_name="Lovelace", job_title="Buyer",
            email_verification_status="verified",
            email_verification_provider="hunter_domain_search",
            email_verified_at=now_iso(),
            email_verification_reason="hunter_status=valid",
        )
    ]
    conn, run, writer = _run(
        tmp_path, leads=leads, campaigns=campaigns,
        enrichment_provider=_CountingEnrichmentProvider(fields={"company_domain": "example.com"}),
        verification_provider=verification,
    )
    try:
        assert verification.calls == 0  # skipped - already fresh & verified
        stored = repository.list_leads(conn)
        assert stored[0].email_verification_status == "verified"
        assert stored[0].status == "assigned"
        assignment = repository.get_current_assignment(conn, stored[0].lead_id, "camp-01")
        assert assignment.assignment_status == "exported"
    finally:
        conn.close()


def test_stale_source_supplied_verification_still_forces_real_reverification(tmp_path):
    campaigns = [_campaign(geography_in=["United States"])]
    verification = _CountingVerificationProvider(raw_status="OK")

    leads = [
        RawLead(
            source="hunter_domain_search", email="a@example.com", country="US",
            first_name="Ada", last_name="Lovelace", job_title="Buyer",
            email_verification_status="verified",
            email_verification_provider="hunter_domain_search",
            email_verified_at="2020-01-01T00:00:00+00:00",  # long past any reasonable TTL
            email_verification_reason="hunter_status=valid",
        )
    ]
    conn, run, writer = _run(
        tmp_path, leads=leads, campaigns=campaigns,
        enrichment_provider=_CountingEnrichmentProvider(fields={"company_domain": "example.com"}),
        verification_provider=verification,
        pipeline_config=_pipeline_config(email_verification_ttl_days=30),
    )
    try:
        assert verification.calls == 1  # stale - re-verified for real
    finally:
        conn.close()


# --- interrupted run recovery (2026-09-21 real-production-failure fix) -----
#
# A real bounded geographic-sourcing run crashed with an uncaught provider
# exception (since fixed at every fallback-chain boundary - see
# tests/test_contact_discovery.py etc.), leaving its `runs` row stuck at
# status="running" forever. run_pipeline() now finalizes its OWN run as
# status="interrupted" before re-raising - the immediate, in-process half
# of the fix (leadgen/observability/run_log.py's finalize_interrupted_runs()
# is the second, startup-sweep half, for the "process was killed outright"
# case this try/except cannot itself cover).


class _RaisingSourceAdapter:
    def fetch(self):
        raise RuntimeError("simulated adapter crash - not a classified ProviderStatus")


def test_run_pipeline_finalizes_interrupted_status_on_uncaught_exception(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        with pytest.raises(RuntimeError):
            run_pipeline(
                conn,
                source_adapters=[_RaisingSourceAdapter()],
                campaigns=[_campaign()],
                pipeline_config=_pipeline_config(),
                cost_policy=_cost_policy(),
                data_policy=DATA_POLICY,
                enrichment_provider_name="enrich",
                enrichment_provider=_CountingEnrichmentProvider(),
                verification_provider_name="verify",
                verification_provider=_CountingVerificationProvider(),
                verification_status_mapping=STATUS_MAPPING,
                content_store=_EmptyContentStore(),
                sheet_writer=InMemorySheetWriter(),
            )

        rows = conn.execute("SELECT * FROM runs").fetchall()
        assert len(rows) == 1  # exactly the one run start_run() created
        row = dict(rows[0])
        assert row["status"] == "interrupted"
        assert row["ended_at"] is not None  # finalized immediately, not left stuck
    finally:
        conn.close()


def test_run_pipeline_reraises_the_original_exception_unchanged(tmp_path):
    """Callers (e.g. leadgen.pipeline.run_bounded_location_sourcing_cycle())
    must still see the real failure - finalizing the run record must never
    swallow it."""
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        with pytest.raises(RuntimeError, match="simulated adapter crash"):
            run_pipeline(
                conn,
                source_adapters=[_RaisingSourceAdapter()],
                campaigns=[_campaign()],
                pipeline_config=_pipeline_config(),
                cost_policy=_cost_policy(),
                data_policy=DATA_POLICY,
                enrichment_provider_name="enrich",
                enrichment_provider=_CountingEnrichmentProvider(),
                verification_provider_name="verify",
                verification_provider=_CountingVerificationProvider(),
                verification_status_mapping=STATUS_MAPPING,
                content_store=_EmptyContentStore(),
                sheet_writer=InMemorySheetWriter(),
            )
    finally:
        conn.close()


def test_run_pipeline_preserves_partial_counters_on_interruption(tmp_path):
    """Whatever counters DID accumulate before the crash (e.g. an earlier
    adapter in the list succeeded first) must be preserved, not discarded -
    CLAUDE.md §17: never delete historical processing information."""
    good_adapter = _FakeSourceAdapter([RawLead(source="test", email="a@example.com", company_domain="example.com")])
    campaigns = [_campaign()]

    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        with pytest.raises(RuntimeError):
            run_pipeline(
                conn,
                source_adapters=[good_adapter, _RaisingSourceAdapter()],
                campaigns=campaigns,
                pipeline_config=_pipeline_config(),
                cost_policy=_cost_policy(),
                data_policy=DATA_POLICY,
                enrichment_provider_name="enrich",
                enrichment_provider=_CountingEnrichmentProvider(),
                verification_provider_name="verify",
                verification_provider=_CountingVerificationProvider(),
                verification_status_mapping=STATUS_MAPPING,
                content_store=_EmptyContentStore(),
                sheet_writer=InMemorySheetWriter(),
            )

        rows = conn.execute("SELECT * FROM runs").fetchall()
        row = dict(rows[0])
        assert row["status"] == "interrupted"
        import json
        counts = json.loads(row["counts_json"])
        assert counts["discovered"] == 1  # the first, successful adapter's lead was counted before the crash
    finally:
        conn.close()


def test_retrying_an_interrupted_run_does_not_duplicate_already_processed_leads(tmp_path):
    """The real resumability guarantee at the lead level: a crash partway
    through a run (one adapter succeeded and its lead was already inserted,
    a second adapter then crashed) followed by a retry that re-sources the
    SAME first company must not create a duplicate lead - the existing
    pre-enrichment dedup (CLAUDE.md §12) already guarantees this; this is
    the regression test proving the interaction holds for the NEW
    interrupted-run recovery design."""
    campaigns = [_campaign(geography_in=["United States"])]
    lead_a = RawLead(
        source="mock_source", source_record_id="rec-a",
        first_name="Ada", last_name="Lovelace", email="ada@example.com",
        company_name="Example Inc", company_domain="example.com", country="US", job_title="VP Sales",
    )

    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        with pytest.raises(RuntimeError):
            run_pipeline(
                conn,
                source_adapters=[_FakeSourceAdapter([lead_a]), _RaisingSourceAdapter()],
                campaigns=campaigns,
                pipeline_config=_pipeline_config(),
                cost_policy=_cost_policy(),
                data_policy=DATA_POLICY,
                enrichment_provider_name="enrich",
                enrichment_provider=_CountingEnrichmentProvider(fields={"company_domain": "example.com"}),
                verification_provider_name="verify",
                verification_provider=_CountingVerificationProvider(raw_status="OK"),
                verification_status_mapping=STATUS_MAPPING,
                content_store=_EmptyContentStore(),
                sheet_writer=InMemorySheetWriter(),
            )

        assert len(repository.list_leads(conn)) == 1

        # Retry: the SAME company is re-sourced (a real re-run would call
        # Hunter/Apify again, discovering the same company) - must dedupe,
        # not duplicate - while a genuinely NEW lead from the second
        # (now-working) adapter is processed normally.
        lead_b = RawLead(
            source="mock_source", source_record_id="rec-b",
            first_name="Grace", last_name="Hopper", email="grace@newcompany.com",
            company_name="New Company", company_domain="newcompany.com", country="US", job_title="VP Sales",
        )
        run2 = run_pipeline(
            conn,
            source_adapters=[_FakeSourceAdapter([lead_a]), _FakeSourceAdapter([lead_b])],
            campaigns=campaigns,
            pipeline_config=_pipeline_config(),
            cost_policy=_cost_policy(),
            data_policy=DATA_POLICY,
            enrichment_provider_name="enrich",
            enrichment_provider=_CountingEnrichmentProvider(fields={"company_domain": "example.com"}),
            verification_provider_name="verify",
            verification_provider=_CountingVerificationProvider(raw_status="OK"),
            verification_status_mapping=STATUS_MAPPING,
            content_store=_EmptyContentStore(),
            sheet_writer=InMemorySheetWriter(),
        )

        all_leads = repository.list_leads(conn)
        # The retry's re-sourced "ada@example.com" is correctly recorded as
        # a NEW row marked status="duplicate" (CLAUDE.md §12's own design -
        # dedup does not skip insertion, it marks the LOSING record
        # terminal) - never a second CANONICAL lead for the same person.
        canonical_ada = [l for l in all_leads if l.email == "ada@example.com" and l.status != "duplicate"]
        duplicate_ada = [l for l in all_leads if l.email == "ada@example.com" and l.status == "duplicate"]
        assert len(canonical_ada) == 1  # exactly one canonical record - never duplicated
        assert len(duplicate_ada) == 1  # the retry's re-processing correctly recognized as a duplicate
        assert any(l.email == "grace@newcompany.com" for l in all_leads)
        assert run2.counts["duplicates"] == 1
        assert run2.status == "completed"
    finally:
        conn.close()
