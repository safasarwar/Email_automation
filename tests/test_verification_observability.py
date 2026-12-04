"""Real tests for the 2026-09-05 verification observability fix and the
verification architecture review it came from:

  - leadgen/storage/schema.py migration 2 (email_verification_source_*)
  - leadgen/pipeline.py _build_normalized_lead()'s immutable source capture
  - leadgen/verification/email_verify.py's hard gate, UNCHANGED behavior
  - leadgen/verification/abstract_api_verify.py, the candidate fallback
    provider (implemented, shipped disabled)

Every fixture reproduces the ACTUAL shapes seen in the 2026-09-04 real Los
Angeles Hunter smoke test (Summer Fridays/Aspire Bakeries/The Wonderful
Company/Wolfgang Puck -> non-`valid`, fallback blocked; Aii Beauty/Puff Bar
-> `valid`, exported) using synthetic emails/domains only. No real Hunter/
API call anywhere in this file.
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
from leadgen.sourcing.providers import HUNTER_VERIFICATION_STATUS_MAPPING, _map_hunter_verification
from leadgen.storage import repository
from leadgen.storage.db import connect, init_db
from leadgen.verification.abstract_api_verify import (
    ABSTRACT_API_VERIFICATION_STATUS_MAPPING,
    AbstractApiVerificationProvider,
    HttpResponse,
)
from leadgen.verification.email_verify import VerificationCallResult

_TITLE_RULES = dict(
    title_keywords_primary=["Co-Founder", "Business Owner", "Chief Executive Officer", "CEO", "Buyer"],
    title_keywords_secondary=["Director of Supply Chain", "Director of Operations"],
    title_keywords_executive=["COO"],
)


def _campaign(campaign_id="camp-01", *, industries=None) -> Campaign:
    return Campaign(
        campaign_id=campaign_id, campaign_name=campaign_id, domain=f"{campaign_id}.example.com",
        google_sheet_id=f"SHEET_{campaign_id}", sheet_tab="Leads", priority=10, active=True,
        config_version=1, mailboxes=[f"a@{campaign_id}.example.com"],
        icp_rules=ICPRules(industry_in=industries or ["Cosmetics & Beauty"], geography_in=["United States"], **_TITLE_RULES),
        minimum_score=60, exclusions=[], template_ids=TemplateIds(),
    )


def _pipeline_config() -> PipelineConfig:
    return PipelineConfig(
        pipeline_version=1, expected_campaign_count=1, expected_total_mailboxes=1,
        expected_mailbox_distribution=[MailboxDistributionEntry(domains=1, mailboxes_per_domain=1)],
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
    def fetch(self, lead, fields):
        raise AssertionError(f"enrichment must not be needed - already have {fields}")


class _MustNotBeCalledVerification:
    """Mirrors the real smoke test's guard exactly: no fallback configured
    at all (provider_name has no cost_policy entry), so this must never
    even be reached — evaluate_provider() refuses first."""

    def verify(self, email):
        raise AssertionError("verification must not be reached - provider_name has no cost_policy entry")


def _cost_policy_no_fallback() -> CostPolicyConfig:
    return CostPolicyConfig(providers={})  # exactly the real smoke test's shape: nothing configured


def _fake_hunter_raw_lead(*, email, first_name, last_name, title, company_domain, company_name, industry, hunter_raw_status,
                          hunter_age_days=2):
    """Reproduces EXACTLY how a real HunterSourceAdapter builds a RawLead —
    via the same _map_hunter_verification() the real adapter uses — so this
    test's fixtures are the real transformation, not a hand-approximated
    shortcut."""
    # Relative to the test's own run date (was a hardcoded "2026-09-04",
    # which silently aged past the real 30-day verification TTL and broke
    # these tests on 2026-10-04 - the TTL itself is unchanged and still
    # enforced; this only keeps the fixture's Hunter date "recent").
    from datetime import date, timedelta

    recent = (date.today() - timedelta(days=hunter_age_days)).isoformat()
    verification_fields = _map_hunter_verification({"status": hunter_raw_status, "date": recent}, "hunter_domain_search")
    return RawLead(
        source="hunter_domain_search", source_record_id=company_domain,
        first_name=first_name, last_name=last_name, email=email,
        company_name=company_name, company_domain=company_domain, industry=industry,
        country="United States", job_title=title,
        email_verification_status=verification_fields["email_verification_status"],
        email_verification_provider=verification_fields["email_verification_provider"],
        email_verified_at=verification_fields["email_verified_at"],
        email_verification_reason=verification_fields["email_verification_reason"],
    )


class _FakeAdapter:
    def __init__(self, leads):
        self.leads = leads

    def fetch(self):
        return SourcingResult(status=ProviderStatus.AVAILABLE, leads=self.leads)


def _run(conn, raw_leads, *, verification_provider=None, verification_provider_name="must_not_be_called",
         cost_policy=None, verification_status_mapping=None, sheet_writer=None):
    campaign = _campaign()
    return run_pipeline(
        conn, source_adapters=[_FakeAdapter(raw_leads)], campaigns=[campaign],
        pipeline_config=_pipeline_config(), cost_policy=cost_policy or _cost_policy_no_fallback(),
        data_policy=DATA_POLICY,
        enrichment_provider_name="not_configured", enrichment_provider=_UnexpectedCallEnrichment(),
        verification_provider_name=verification_provider_name,
        verification_provider=verification_provider or _MustNotBeCalledVerification(),
        verification_status_mapping=verification_status_mapping or {},
        content_store=_EmptyContentStore(), sheet_writer=sheet_writer or InMemorySheetWriter(),
    )


# =========================================================================
# 1-4. Hunter status handling, unchanged (the export gate itself)
# =========================================================================


def test_hunter_valid_reaches_internal_verified_and_exports(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        raw = _fake_hunter_raw_lead(
            email="zvi@aiibeauty.test", first_name="Zvi", last_name="Ryzman", title="Business Owner",
            company_domain="aiibeauty.test", company_name="Aii Beauty", industry="Cosmetics & Beauty",
            hunter_raw_status="valid",
        )
        sheet_writer = InMemorySheetWriter()
        run = _run(conn, [raw], sheet_writer=sheet_writer)

        lead = next(l for l in repository.list_leads(conn))
        assert lead.email_verification_status == "verified"
        assert run.counts["exported"] == 1
        assert len(sheet_writer.rows[("SHEET_camp-01", "Leads")]) == 1
    finally:
        conn.close()


def test_hunter_accept_all_does_not_pass_the_export_gate(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        raw = _fake_hunter_raw_lead(
            email="lauren@summerfridays.test", first_name="Lauren", last_name="Ireland", title="Co-Founder",
            company_domain="summerfridays.test", company_name="Summer Fridays", industry="Cosmetics & Beauty",
            hunter_raw_status="accept_all",
        )
        run = _run(conn, [raw])

        lead = next(l for l in repository.list_leads(conn))
        assert lead.email_verification_status != "verified"
        assert run.counts["exported"] == 0
        assert repository.list_current_assignments(conn, lead.lead_id, status="exported") == []
    finally:
        conn.close()


def test_hunter_unknown_does_not_pass_the_export_gate(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        raw = _fake_hunter_raw_lead(
            email="rogelio@wonderful.test", first_name="Rogelio", last_name="Pelayo", title="Director of Operations",
            company_domain="wonderful.test", company_name="The Wonderful Company", industry="Cosmetics & Beauty",
            hunter_raw_status="unknown",
        )
        run = _run(conn, [raw])

        lead = next(l for l in repository.list_leads(conn))
        assert lead.email_verification_status != "verified"
        assert run.counts["exported"] == 0
    finally:
        conn.close()


def test_hunter_invalid_does_not_pass_the_export_gate(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        raw = _fake_hunter_raw_lead(
            email="douglas@wolfgangpuck.test", first_name="Douglas", last_name="Vesper",
            title="Chief Executive Officer", company_domain="wolfgangpuck.test", company_name="Wolfgang Puck",
            industry="Cosmetics & Beauty", hunter_raw_status="invalid",
        )
        run = _run(conn, [raw])

        lead = next(l for l in repository.list_leads(conn))
        assert lead.email_verification_status != "verified"
        assert run.counts["exported"] == 0
    finally:
        conn.close()


def test_missing_inline_verification_does_not_pass(tmp_path):
    """A lead with an email but NO inline verification result at all (e.g. a
    non-Hunter source) must not pass merely because nothing said it failed."""
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        raw = RawLead(
            source="some_other_source", source_record_id="x", email="a@example.test",
            first_name="A", last_name="B", company_domain="example.test", company_name="Example",
            industry="Cosmetics & Beauty", country="United States", job_title="Buyer",
        )
        run = _run(conn, [raw])

        lead = next(l for l in repository.list_leads(conn))
        assert lead.email_verification_status != "verified"
        assert lead.email_verification_source_status is None  # nothing was ever supplied inline
        assert run.counts["exported"] == 0
    finally:
        conn.close()


# =========================================================================
# 6/7. fallback only attempted when configured/allowed; blocked = clear
# =========================================================================


def test_fallback_is_not_attempted_when_provider_has_no_cost_policy_entry(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        raw = _fake_hunter_raw_lead(
            email="denny@aspirebakeries.test", first_name="Denny", last_name="Nhan",
            title="Director of Supply Chain", company_domain="aspirebakeries.test", company_name="Aspire Bakeries",
            industry="Cosmetics & Beauty", hunter_raw_status="accept_all",
        )
        # _MustNotBeCalledVerification (default) raises if .verify() is ever
        # actually invoked - the run completing without raising IS the proof.
        run = _run(conn, [raw])
        assert run.counts["discovered"] == 1

        errors = repository.list_processing_errors(conn)
        blocked = [e for e in errors if e.stage == "email_verification" and e.error_type == "blocked_by_cost_policy"]
        assert len(blocked) == 1
    finally:
        conn.close()


def test_fallback_blocked_by_cost_policy_produces_a_clear_final_block(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        raw = _fake_hunter_raw_lead(
            email="denny@aspirebakeries.test", first_name="Denny", last_name="Nhan",
            title="Director of Supply Chain", company_domain="aspirebakeries.test", company_name="Aspire Bakeries",
            industry="Cosmetics & Beauty", hunter_raw_status="accept_all",
        )
        _run(conn, [raw])

        lead = next(l for l in repository.list_leads(conn))
        assert lead.email_verification_status == "verification_failed"
        assert lead.email_verification_reason.startswith("blocked_by_cost_policy:")
    finally:
        conn.close()


# =========================================================================
# 8. THE observability fix itself — original evidence survives the block
# =========================================================================


def test_original_hunter_status_is_preserved_when_fallback_is_blocked(tmp_path):
    """THE defect this task fixes: before this fix, the fallback-blocked
    branch overwrote email_verification_status/_reason, losing what Hunter
    originally reported. Now the source_* fields keep it independently."""
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        raw = _fake_hunter_raw_lead(
            email="lauren@summerfridays.test", first_name="Lauren", last_name="Ireland", title="Co-Founder",
            company_domain="summerfridays.test", company_name="Summer Fridays", industry="Cosmetics & Beauty",
            hunter_raw_status="accept_all",
        )
        _run(conn, [raw])

        lead = next(l for l in repository.list_leads(conn))
        # FINAL decision - the gate's own authoritative verdict, unchanged behavior.
        assert lead.email_verification_status == "verification_failed"
        assert lead.email_verification_reason == "blocked_by_cost_policy:provider_not_configured"
        # ORIGINAL evidence - preserved, never overwritten by the block above.
        assert lead.email_verification_source_status == "risky"  # accept_all -> risky, per HUNTER_VERIFICATION_STATUS_MAPPING
        assert lead.email_verification_source_provider == "hunter_domain_search"
        assert lead.email_verification_source_reason == "hunter_status=accept_all"
    finally:
        conn.close()


def test_original_status_is_preserved_for_every_real_smoke_test_shape(tmp_path):
    """Reproduces all 4 blocked real leads from the 2026-09-04 batch in one
    pass, proving the fix generalizes, not just for one status value."""
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        fixtures = [
            ("lauren@summerfridays.test", "Lauren", "Ireland", "Co-Founder", "summerfridays.test", "Summer Fridays", "accept_all", "risky"),
            ("denny@aspirebakeries.test", "Denny", "Nhan", "Director of Supply Chain", "aspirebakeries.test", "Aspire Bakeries", "accept_all", "risky"),
            ("rogelio@wonderful.test", "Rogelio", "Pelayo", "Director of Operations", "wonderful.test", "The Wonderful Company", "unknown", "unknown"),
            ("douglas@wolfgangpuck.test", "Douglas", "Vesper", "Chief Executive Officer", "wolfgangpuck.test", "Wolfgang Puck", "invalid", "invalid"),
        ]
        raws = [
            _fake_hunter_raw_lead(
                email=email, first_name=fn, last_name=ln, title=title, company_domain=domain,
                company_name=name, industry="Cosmetics & Beauty", hunter_raw_status=raw_status,
            )
            for email, fn, ln, title, domain, name, raw_status, _expected_source in fixtures
        ]
        run = _run(conn, raws)

        assert run.counts["discovered"] == 4
        assert run.counts["exported"] == 0
        leads_by_domain = {l.company_domain: l for l in repository.list_leads(conn)}
        for _email, _fn, _ln, _title, domain, _name, _raw, expected_source in fixtures:
            lead = leads_by_domain[domain]
            assert lead.email_verification_status == "verification_failed"
            assert lead.email_verification_source_status == expected_source
            assert lead.email_verification_source_provider == "hunter_domain_search"
    finally:
        conn.close()


# =========================================================================
# 9. a fallback result only passes if explicitly approved by configuration
# =========================================================================


def test_configured_fallback_can_export_a_lead_hunter_could_not(tmp_path):
    """A real-shaped scenario: Hunter's inline result was not `valid`, but a
    CONFIGURED fallback (here: AbstractApiVerificationProvider, fake
    transport, never a real call) independently confirms it deliverable -
    proving the gate is genuinely capable of rescuing a lead once a fallback
    is actually wired in, unlike the smoke test's deliberately-unconfigured
    state."""
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        raw = _fake_hunter_raw_lead(
            email="lauren@summerfridays.test", first_name="Lauren", last_name="Ireland", title="Co-Founder",
            company_domain="summerfridays.test", company_name="Summer Fridays", industry="Cosmetics & Beauty",
            hunter_raw_status="accept_all",
        )
        fallback_transport_response = HttpResponse(200, {"email_deliverability": {"status": "deliverable"}})

        class _FakeTransport:
            def request(self, method, url, *, params=None):
                return fallback_transport_response

        fallback_provider = AbstractApiVerificationProvider("fake-key-never-real", _FakeTransport())
        cost_policy = CostPolicyConfig(providers={
            "abstract_api_email_verification": CostPolicyProvider(
                enabled=True, approved=True, cost_tier="free", paid_usage_authorized=False,
            ),
        })

        run = _run(
            conn, [raw],
            verification_provider_name="abstract_api_email_verification",
            verification_provider=fallback_provider,
            cost_policy=cost_policy,
            verification_status_mapping=ABSTRACT_API_VERIFICATION_STATUS_MAPPING,
        )

        lead = next(l for l in repository.list_leads(conn))
        assert lead.email_verification_status == "verified"
        assert lead.email_verification_provider == "abstract_api_email_verification"
        # Original Hunter evidence is STILL preserved even though the lead
        # ultimately exported via the fallback - source_* is immutable.
        assert lead.email_verification_source_status == "risky"
        assert run.counts["exported"] == 1
    finally:
        conn.close()


def test_fallback_result_not_in_the_approved_mapping_still_fails_closed(tmp_path):
    """The provider/status pairing must be EXPLICITLY approved - a fallback
    call that succeeds but returns a status not in the caller-supplied
    mapping must still fail closed to unknown, never verified."""
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        raw = _fake_hunter_raw_lead(
            email="lauren@summerfridays.test", first_name="Lauren", last_name="Ireland", title="Co-Founder",
            company_domain="summerfridays.test", company_name="Summer Fridays", industry="Cosmetics & Beauty",
            hunter_raw_status="accept_all",
        )

        class _FakeTransport:
            def request(self, method, url, *, params=None):
                return HttpResponse(200, {"email_deliverability": {"status": "deliverable"}})

        fallback_provider = AbstractApiVerificationProvider("fake-key-never-real", _FakeTransport())
        cost_policy = CostPolicyConfig(providers={
            "abstract_api_email_verification": CostPolicyProvider(
                enabled=True, approved=True, cost_tier="free", paid_usage_authorized=False,
            ),
        })

        run = _run(
            conn, [raw],
            verification_provider_name="abstract_api_email_verification",
            verification_provider=fallback_provider,
            cost_policy=cost_policy,
            verification_status_mapping={},  # deliberately NOT approving "deliverable"
        )

        lead = next(l for l in repository.list_leads(conn))
        assert lead.email_verification_status == "unknown"
        assert run.counts["exported"] == 0
    finally:
        conn.close()


# =========================================================================
# 10. no paid provider path can be invoked accidentally
# =========================================================================


def test_real_shipped_cost_policy_has_the_fallback_activated_but_never_paid():
    """2026-09-11: abstract_api_email_verification (and hunter_email_verifier/
    verification_fallback_chain alongside it) were deliberately activated -
    both already real-call-confirmed working against the primary accounts
    before being turned on (see Docs/verification/
    verification_architecture_review.md). What must NEVER change,
    activated or not, is that no paid usage is introduced by that decision."""
    from pathlib import Path

    from leadgen.campaigns.loader import load_cost_policy

    config_dir = Path(__file__).resolve().parents[1] / "config"
    policy = load_cost_policy(config_dir / "cost_policy.yaml")
    provider = policy.providers["abstract_api_email_verification"]

    assert provider.enabled is True
    assert provider.approved is True
    assert provider.cost_tier == "free"
    assert provider.paid_usage_authorized is False  # activation never authorizes paid usage


def test_a_paid_cost_tier_without_authorization_is_never_called(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        raw = _fake_hunter_raw_lead(
            email="lauren@summerfridays.test", first_name="Lauren", last_name="Ireland", title="Co-Founder",
            company_domain="summerfridays.test", company_name="Summer Fridays", industry="Cosmetics & Beauty",
            hunter_raw_status="accept_all",
        )

        class _MustNotBeCalled:
            def verify(self, email):
                raise AssertionError("a paid, unauthorized provider must never actually be called")

        cost_policy = CostPolicyConfig(providers={
            "some_paid_verifier": CostPolicyProvider(
                enabled=True, approved=True, cost_tier="paid", paid_usage_authorized=False,
            ),
        })

        run = _run(
            conn, [raw], verification_provider_name="some_paid_verifier",
            verification_provider=_MustNotBeCalled(), cost_policy=cost_policy,
        )
        assert run.counts["exported"] == 0

        lead = next(l for l in repository.list_leads(conn))
        assert lead.email_verification_status == "verification_failed"
    finally:
        conn.close()


# =========================================================================
# 11/12/13. existing hard gates and idempotency, unchanged
# =========================================================================


def test_sheets_export_gate_still_rejects_a_directly_unverified_lead(tmp_path):
    from leadgen.export.final_validation import validate_for_export
    from leadgen.storage.models import CampaignAssignment, Lead

    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        campaign = _campaign()
        repository.sync_campaigns(conn, [campaign])
        lead = Lead(
            lead_id="l1", status="assigned", created_at=now_iso(), updated_at=now_iso(),
            email="a@example.test", verified_email="a@example.test", email_verification_status="unknown",
        )
        assignment = CampaignAssignment(
            lead_id="l1", campaign_id=campaign.campaign_id, assignment_status="assigned",
            score_breakdown={"score": 100}, created_at=now_iso(),
        )
        ok, reason = validate_for_export(lead, campaign, assignment)
        assert ok is False
        assert "verif" in reason.lower()
    finally:
        conn.close()


def test_suppression_still_blocks_regardless_of_inline_verification_status(tmp_path):
    from leadgen.suppression import suppression_list

    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        raw = _fake_hunter_raw_lead(
            email="zvi@aiibeauty.test", first_name="Zvi", last_name="Ryzman", title="Business Owner",
            company_domain="aiibeauty.test", company_name="Aii Beauty", industry="Cosmetics & Beauty",
            hunter_raw_status="valid",  # would otherwise export cleanly
        )
        suppression_list.add_email(conn, "zvi@aiibeauty.test", reason="test: existing customer")

        run = _run(conn, [raw])

        assert run.counts["suppressed"] == 1
        assert run.counts["exported"] == 0
        lead = next(l for l in repository.list_leads(conn))
        assert lead.suppressed is True
    finally:
        conn.close()


def test_rerun_with_the_same_lead_remains_idempotent(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        raw = _fake_hunter_raw_lead(
            email="patrick@puffbar.test", first_name="Patrick", last_name="Beltran",
            title="Chief Executive Officer", company_domain="puffbar.test", company_name="Puff Bar",
            industry="Cosmetics & Beauty", hunter_raw_status="valid",
        )
        sheet_writer = InMemorySheetWriter()
        _run(conn, [raw], sheet_writer=sheet_writer)
        _run(conn, [raw], sheet_writer=sheet_writer)  # exact same source_record_id, same email

        canonical = [l for l in repository.list_leads(conn) if l.status != "duplicate"]
        assert len(canonical) == 1
        assert len(sheet_writer.rows[("SHEET_camp-01", "Leads")]) == 1  # not duplicated
    finally:
        conn.close()


def test_a_hunter_valid_result_older_than_the_ttl_is_not_exported(tmp_path):
    """The 30-day TTL (CLAUDE.md §12A) still applies to a source-supplied
    Hunter verdict: 40 days old -> re-verification required -> with no
    verifier configured, never exported."""
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        raw = _fake_hunter_raw_lead(
            email="zvi@aiibeauty.test", first_name="Zvi", last_name="Ryzman", title="Business Owner",
            company_domain="aiibeauty.test", company_name="Aii Beauty", industry="Cosmetics & Beauty",
            hunter_raw_status="valid", hunter_age_days=40,
        )
        sheet_writer = InMemorySheetWriter()
        run = _run(conn, [raw], sheet_writer=sheet_writer)
        lead = next(l for l in repository.list_leads(conn))
        assert lead.email_verification_status != "verified"
        assert run.counts["exported"] == 0 and not sheet_writer.rows
    finally:
        conn.close()
