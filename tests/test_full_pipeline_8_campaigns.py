"""Full local/mock end-to-end proof, at REAL 8-campaign scale: sourcing ->
normalization -> dedup -> eligibility -> enrichment -> verification ->
multi-campaign assignment -> campaign_prep -> export, run against the
REAL config/campaigns.yaml (8 real campaigns, real ICP rules, real title
hierarchy) with 8 DISTINCT in-memory sheet IDs overlaid (config/campaigns.yaml
itself is never touched - mirrors scripts/run_pipeline_demo.py's established
pattern) and InMemorySheetWriter (no real Google API call anywhere in this
file).

This is the automated, assertions-based counterpart to
scripts/run_pipeline_demo.py (which remains useful as a human-readable
demo) - promoting that same scenario into the test suite so multi-campaign
export correctness at full scale is checked on every run, not just
eyeballed manually.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from leadgen.campaigns.loader import load_campaigns, load_data_policy, load_pipeline_config
from leadgen.campaigns.schema import CostPolicyConfig, CostPolicyProvider, RetryConfig
from leadgen.campaigns.validate import validate_campaign_config
from leadgen.common.provider_status import ProviderStatus
from leadgen.enrichment.enrich import EnrichmentResult
from leadgen.export.google_sheets import InMemorySheetWriter
from leadgen.pipeline import run_pipeline
from leadgen.sourcing.base import RawLead, SourcingResult
from leadgen.storage import repository
from leadgen.storage.db import connect, init_db
from leadgen.suppression import suppression_list
from leadgen.verification.email_verify import VerificationCallResult

REPO_ROOT = Path(__file__).resolve().parents[1]
CONFIG_DIR = REPO_ROOT / "config"


def _eight_campaigns_with_distinct_test_sheet_ids():
    """The real 8 campaigns from config/campaigns.yaml, with 8 distinct,
    obviously-test-only sheet ids overlaid in memory - the file itself is
    never written to. Proves, alongside test_config_validate.py's
    validation-only check, that the export layer itself also treats all 8
    as genuinely independent destinations once ids exist."""
    _, campaigns = load_campaigns(CONFIG_DIR / "campaigns.yaml")
    # 2026-11-16: production now requires homepage product evidence for EVERY
    # lead (qualification.require_business_evidence_for_all_leads); that gate
    # needs a homepage fetch and is covered by test_business_type_
    # qualification.py / test_business_relevance_20261030.py. This file tests
    # multi-campaign routing/export at 8-campaign scale, so its in-memory
    # copies keep the evidence gate off - the config file itself is unchanged.
    return [replace(c, google_sheet_id=f"TEST_SHEET_{c.campaign_id}", require_business_evidence=False,
                    require_business_evidence_for_all=False) for c in campaigns]


class _FixedSourceAdapter:
    def __init__(self, leads: list[RawLead]):
        self.leads = leads

    def fetch(self) -> SourcingResult:
        return SourcingResult(status=ProviderStatus.AVAILABLE, leads=self.leads)


class _DeterministicEnrichmentProvider:
    """Fills in company_domain deterministically from company_name - no
    network call, mirrors scripts/run_pipeline_demo.py's mock."""

    def fetch(self, lead, fields):
        result_fields = {}
        if "company_domain" in fields and lead.company_name:
            slug = lead.company_name.lower().replace(" ", "")
            result_fields["company_domain"] = f"{slug}.example.com"
        return EnrichmentResult(status=ProviderStatus.AVAILABLE, fields=result_fields)


class _DeterministicVerificationProvider:
    """Treats any syntactically-plausible email as deliverable - no
    network call."""

    def verify(self, email: str) -> VerificationCallResult:
        if email and "@" in email:
            return VerificationCallResult(provider_status="available", raw_status="MOCK_DELIVERABLE")
        return VerificationCallResult(provider_status="available", raw_status="MOCK_UNDELIVERABLE")


class _EmptyContentStore:
    def get_template(self, template_id):
        return None

    def get_sequence(self, sequence_id):
        return None


def _synthetic_leads() -> list[RawLead]:
    return [
        # Candle company buyer, US -> confirmed multi-campaign overlap:
        # candle specialist (camp-07) + every broad domain whose
        # industry_in includes Candles & Home Fragrance.
        RawLead(
            source="test_source", source_record_id="rec-1",
            first_name="Ada", last_name="Lovelace", email="ada@examplecandleco.com",
            company_name="Example Candle Co", industry="Candles & Home Fragrance",
            country="US", job_title="Buyer",
        ),
        # Soap company founder, US -> executive tier, soap specialist
        # (camp-08) + broad domains.
        RawLead(
            source="test_source", source_record_id="rec-2",
            first_name="Sam", last_name="Rivera", email="sam@examplesoapco.com",
            company_name="Example Soap Co", industry="Soap & Bath",
            country="US", job_title="Founder",
        ),
        # HR title -> confirmed irrelevant-role exclusion disqualifies
        # every matching campaign regardless of industry/geography match.
        RawLead(
            source="test_source", source_record_id="rec-3",
            first_name="Jordan", last_name="Lee", email="jordan@examplevapeco.com",
            company_name="Example Vape Co", industry="Vape & E-Cigarette",
            country="US", job_title="HR Manager",
        ),
        # Non-US -> ruled out at Phase 1 by every campaign's geography_in;
        # must never reach enrichment/verification/export.
        RawLead(
            source="test_source", source_record_id="rec-4",
            first_name="Taylor", last_name="Kim", email="taylor@examplecbdco.co.uk",
            company_name="Example CBD Co", industry="CBD & Wellness",
            country="United Kingdom", job_title="Procurement Manager",
        ),
        # Suppressed -> must never reach routing or export regardless of
        # otherwise-valid data.
        RawLead(
            source="test_source", source_record_id="rec-5",
            first_name="Morgan", last_name="Diaz", email="morgan@blockedcompany.com",
            company_name="Blocked Company", industry="Retail & FMCG",
            country="US", job_title="Purchasing Manager",
        ),
    ]


def _cost_policy() -> CostPolicyConfig:
    return CostPolicyConfig(providers={
        "test_enrichment": CostPolicyProvider(enabled=True, approved=True, cost_tier="free", paid_usage_authorized=False),
        "test_verification": CostPolicyProvider(enabled=True, approved=True, cost_tier="free", paid_usage_authorized=False),
    })


def _run(conn, campaigns, sheet_writer, *, dry_run=False):
    pipeline_config = load_pipeline_config(CONFIG_DIR / "pipeline.yaml")
    data_policy = load_data_policy(CONFIG_DIR / "data_policy.yaml")
    return run_pipeline(
        conn,
        source_adapters=[_FixedSourceAdapter(_synthetic_leads())],
        campaigns=campaigns,
        pipeline_config=pipeline_config,
        cost_policy=_cost_policy(),
        data_policy=data_policy,
        enrichment_provider_name="test_enrichment",
        enrichment_provider=_DeterministicEnrichmentProvider(),
        verification_provider_name="test_verification",
        verification_provider=_DeterministicVerificationProvider(),
        verification_status_mapping={"MOCK_DELIVERABLE": "verified", "MOCK_UNDELIVERABLE": "invalid"},
        content_store=_EmptyContentStore(),
        sheet_writer=sheet_writer,
        dry_run=dry_run,
    )


def test_real_8_campaign_config_now_fully_valid_with_real_sheet_ids():
    """As of 2026-09-01 all 8 real campaigns carry real, distinct,
    title-cross-checked google_sheet_id values - config/campaigns.yaml
    alone (no in-memory overlay) now passes startup validation cleanly."""
    _, campaigns = load_campaigns(CONFIG_DIR / "campaigns.yaml")
    pipeline_config = load_pipeline_config(CONFIG_DIR / "pipeline.yaml")
    result = validate_campaign_config(campaigns, pipeline_config)
    assert result.is_valid
    assert result.errors == []
    sheet_ids = [c.google_sheet_id for c in campaigns]
    assert len(set(sheet_ids)) == 8
    assert all(sheet_ids)


def test_wrong_sheet_protection_against_the_real_8_campaign_config(tmp_path):
    """Mocked/in-memory check (CLAUDE.md: never deliberately write to the
    wrong real sheet to prove this) using the REAL campaign objects/real
    sheet_id values loaded straight from config/campaigns.yaml - proves
    export_lead() derives the destination only from the assignment's own
    campaign_id, never from whichever Campaign object a caller happens to
    pass, even when both are real, valid, fully-configured campaigns."""
    from leadgen.common.ids import now_iso
    from leadgen.export.google_sheets import export_lead
    from leadgen.storage.models import CampaignAssignment, Lead

    _, campaigns = load_campaigns(CONFIG_DIR / "campaigns.yaml")
    campaigns_by_id = {c.campaign_id: c for c in campaigns}
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        repository.sync_campaigns(conn, campaigns)
        lead = Lead(
            lead_id="l1", status="assigned", created_at=now_iso(), updated_at=now_iso(),
            email="a@testjewelry.com", verified_email="a@testjewelry.com", email_verification_status="verified",
            company_domain="testjewelry.com",
        )
        repository.insert_lead(conn, lead)
        # 2026-11-19: the export gate re-derives qualification from the cached
        # website - a real-looking jewelry brand qualifies for camp-03
        from tests.qualification_helpers import seed_site
        seed_site(conn, "testjewelry.com", "jewelry")
        assignment = CampaignAssignment(
            lead_id="l1", campaign_id="camp-03", assignment_status="assigned",
            score_breakdown={"score": 100}, created_at=now_iso(),
        )
        assignment.id = repository.insert_campaign_assignment(conn, assignment)
        writer = InMemorySheetWriter()

        # Attempt to export a camp-03 assignment using camp-06's config object.
        result = export_lead(conn, lead, campaigns_by_id["camp-06"], assignment, writer, RetryConfig(max_attempts=1, base_delay_seconds=0, max_delay_seconds=0))

        assert result.assignment_status == "export_blocked"
        assert writer.rows == {}

        # The correct pairing still works, into camp-03's OWN real sheet.
        result_correct = export_lead(conn, lead, campaigns_by_id["camp-03"], assignment, writer, RetryConfig(max_attempts=1, base_delay_seconds=0, max_delay_seconds=0))
        assert result_correct.assignment_status == "exported"
        assert writer.rows[(campaigns_by_id["camp-03"].google_sheet_id, "Leads")][0]["lead_id"] == "l1"
        # And it never landed in camp-06's sheet.
        assert (campaigns_by_id["camp-06"].google_sheet_id, "Leads") not in writer.rows
    finally:
        conn.close()


def test_eight_campaigns_have_distinct_configured_destinations():
    campaigns = _eight_campaigns_with_distinct_test_sheet_ids()
    pipeline_config = load_pipeline_config(CONFIG_DIR / "pipeline.yaml")
    result = validate_campaign_config(campaigns, pipeline_config)
    assert result.is_valid
    sheet_ids = [c.google_sheet_id for c in campaigns]
    assert len(sheet_ids) == 8
    assert len(set(sheet_ids)) == 8  # all distinct - no collisions


def test_full_pipeline_multi_campaign_assignment_and_export_at_8_campaign_scale(tmp_path):
    """2026-09-02 multi-campaign outreach safeguard: QUALIFICATION still
    retains every valid match (camp-07 specialist + all 4 broad campaigns
    for the candle lead; camp-08 specialist + all 4 broad for the soap
    lead), but only the SPECIALIST — the narrowest industry_in among each
    lead's matches — is selected and exported THIS cycle. The 4 broad
    matches are retained_for_future: not deleted, not exported, not
    requiring manual review."""
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        campaigns = _eight_campaigns_with_distinct_test_sheet_ids()
        suppression_list.add_email(conn, "morgan@blockedcompany.com", reason="test: existing customer")
        sheet_writer = InMemorySheetWriter()

        run = _run(conn, campaigns, sheet_writer)

        assert run.status == "completed"
        assert run.counts["suppressed"] == 1
        assert run.counts["unmatched"] == 2  # HR-excluded + non-US

        # QUALIFICATION (unchanged): both leads still validly match all 5
        # campaigns - reflected in the per-campaign "assigned" counts.
        assert run.counts["assigned"]["camp-07"] == 1
        assert run.counts["assigned"]["camp-08"] == 1
        for broad in ("camp-01", "camp-02", "camp-03", "camp-04"):
            assert run.counts["assigned"][broad] == 2  # both Ada and Sam

        # Candle lead: camp-07 (specialist, narrowest industry_in) selected
        # for THIS cycle's outreach; the 4 broad matches retained.
        ada = next(l for l in repository.list_leads(conn) if l.email == "ada@examplecandleco.com")
        ada_current = {a.campaign_id: a.assignment_status for a in repository.list_current_assignments(conn, ada.lead_id)}
        assert ada_current["camp-07"] == "exported"
        for broad in ("camp-01", "camp-02", "camp-03", "camp-04"):
            assert ada_current[broad] == "retained_for_future"

        # Soap lead: camp-08 (specialist) selected; same broad campaigns retained.
        sam = next(l for l in repository.list_leads(conn) if l.email == "sam@examplesoapco.com")
        sam_current = {a.campaign_id: a.assignment_status for a in repository.list_current_assignments(conn, sam.lead_id)}
        assert sam_current["camp-08"] == "exported"
        for broad in ("camp-01", "camp-02", "camp-03", "camp-04"):
            assert sam_current[broad] == "retained_for_future"

        # Each selected assignment landed in its OWN campaign's sheet.
        for lead, campaign_id in [(ada, "camp-07"), (sam, "camp-08")]:
            sheet_id = f"TEST_SHEET_{campaign_id}"
            rows = sheet_writer.rows.get((sheet_id, "Leads"), [])
            assert any(r["lead_id"] == lead.lead_id and r["campaign_id"] == campaign_id for r in rows)

        # Total exported rows = 1 (Ada -> camp-07) + 1 (Sam -> camp-08).
        assert run.counts["exported"] == 2
        assert sum(len(rows) for rows in sheet_writer.rows.values()) == 2

        # The retained broad matches were never written to ANY sheet.
        assert ("TEST_SHEET_camp-01", "Leads") not in sheet_writer.rows
        assert ("TEST_SHEET_camp-02", "Leads") not in sheet_writer.rows
        assert ("TEST_SHEET_camp-03", "Leads") not in sheet_writer.rows
        assert ("TEST_SHEET_camp-04", "Leads") not in sheet_writer.rows

        # Excluded/suppressed/unmatched leads never appear in ANY sheet.
        all_emails_exported = {
            row["email"] for rows in sheet_writer.rows.values() for row in rows
        }
        assert "jordan@examplevapeco.com" not in all_emails_exported
        assert "taylor@examplecbdco.co.uk" not in all_emails_exported
        assert "morgan@blockedcompany.com" not in all_emails_exported

        # Sheets that had no matching lead this run stay untouched, not
        # written with empty/placeholder rows.
        assert ("TEST_SHEET_camp-05", "Leads") not in sheet_writer.rows
        assert ("TEST_SHEET_camp-06", "Leads") not in sheet_writer.rows
    finally:
        conn.close()


def test_full_pipeline_retained_broad_matches_are_never_used_after_the_specialist_export(tmp_path):
    """2026-11-16 client rule (leadgen/campaigns/company_claims.py): once the
    specialist campaign has exported the lead, a later explicit cycle must
    NOT export it to any broad campaign - the retained matches are recorded
    as rejected (with the reason), no new row is written, no lead duplicated."""
    from leadgen.pipeline import run_outreach_cycle_for_lead

    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        campaigns = _eight_campaigns_with_distinct_test_sheet_ids()
        campaigns_by_id = {c.campaign_id: c for c in campaigns}
        sheet_writer = InMemorySheetWriter()

        _run(conn, campaigns, sheet_writer)
        ada = next(l for l in repository.list_leads(conn) if l.email == "ada@examplecandleco.com")
        assert repository.get_current_assignment(conn, ada.lead_id, "camp-07").assignment_status == "exported"

        pipeline_config = load_pipeline_config(CONFIG_DIR / "pipeline.yaml")
        next_assignment = run_outreach_cycle_for_lead(
            conn, ada.lead_id, campaigns_by_id, _EmptyContentStore(), sheet_writer, pipeline_config.retry,
        )

        assert next_assignment is None
        current = {a.campaign_id: a.assignment_status for a in repository.list_current_assignments(conn, ada.lead_id)}
        assert current["camp-07"] == "exported"
        for broad in ("camp-01", "camp-02", "camp-03", "camp-04"):
            assert current[broad] == "rejected"
        rows_with_ada = [r for rows in sheet_writer.rows.values() for r in rows if r["lead_id"] == ada.lead_id]
        assert len(rows_with_ada) == 1

        # No new lead row was created for this reuse.
        assert len([l for l in repository.list_leads(conn) if l.email == "ada@examplecandleco.com"]) == 1
    finally:
        conn.close()


def test_full_pipeline_rerun_is_idempotent_at_8_campaign_scale(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        campaigns = _eight_campaigns_with_distinct_test_sheet_ids()
        suppression_list.add_email(conn, "morgan@blockedcompany.com", reason="test: existing customer")
        sheet_writer = InMemorySheetWriter()

        _run(conn, campaigns, sheet_writer)
        run2 = _run(conn, campaigns, sheet_writer)  # exact same synthetic source, second time

        assert run2.counts["exported"] == 0  # nothing NEW exported
        assert sum(len(rows) for rows in sheet_writer.rows.values()) == 2  # still exactly 2 (1 per lead), no duplicates
    finally:
        conn.close()


def test_full_pipeline_dry_run_writes_nothing_at_8_campaign_scale(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        campaigns = _eight_campaigns_with_distinct_test_sheet_ids()
        suppression_list.add_email(conn, "morgan@blockedcompany.com", reason="test: existing customer")
        sheet_writer = InMemorySheetWriter()

        run = _run(conn, campaigns, sheet_writer, dry_run=True)

        assert run.dry_run is True
        assert sheet_writer.rows == {}  # no real (mocked) write of any kind
        assert run.counts["exported"] == 2  # "would export" (1 per lead, this cycle's selection) - counted, never written
    finally:
        conn.close()
