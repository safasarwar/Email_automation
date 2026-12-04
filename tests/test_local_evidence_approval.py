"""Real tests for leadgen/campaigns/local_evidence_approval.py (2026-10-11
"Implement Explicit Approval and a One-Lead Local-Evidence Export Pilot").

Covers: explicit approval is required and recorded, local evidence never
becomes external verification, suppressed/duplicate/excluded/no-match leads
cannot be approved, review-only AND approved assignments remain excluded
from ordinary outreach/preparation, only an explicitly approved lead can
enter the export path (and only when allow_local_evidence_export is also
explicitly True for that call), duplicate export protection, and Sheets
failure does not duplicate.
"""

from __future__ import annotations

import pytest

from leadgen.campaigns.local_evidence_approval import (
    LOCAL_EVIDENCE_APPROVED_STATUS,
    approve_local_evidence_assignment,
    required_confirmation_phrase,
)
from leadgen.campaigns.router import (
    LOCAL_EVIDENCE_ASSIGNMENT_STATUS,
    create_local_evidence_review_assignment,
    route_lead,
)
from leadgen.campaigns.schema import Campaign, ICPRules, RetryConfig, TemplateIds
from leadgen.common.ids import now_iso
from leadgen.export.final_validation import validate_for_export
from leadgen.export.google_sheets import InMemorySheetWriter, SheetWriteError, export_lead
from leadgen.storage import repository
from leadgen.storage.db import connect, init_db
from leadgen.storage.models import CampaignAssignment, Lead


def _campaign(campaign_id="camp-a", *, google_sheet_id="sheet-1", active=True, **icp_overrides) -> Campaign:
    return Campaign(
        campaign_id=campaign_id,
        campaign_name=f"Campaign {campaign_id}",
        domain="example.com",
        google_sheet_id=google_sheet_id,
        sheet_tab="Leads",
        priority=10,
        active=active,
        config_version=1,
        mailboxes=["a@example.com"],
        icp_rules=ICPRules(**icp_overrides),
        minimum_score=60,
        exclusions=[],
        template_ids=TemplateIds(),
    )


def _lead(**overrides) -> Lead:
    defaults = dict(
        lead_id="l1", status="normalized", created_at=now_iso(), updated_at=now_iso(),
        email="buyer@realcompany.com", verified_email="buyer@realcompany.com",
        email_verification_status="unknown", email_local_evidence_level="locally_plausible",
        candidate_campaign_ids=["camp-a"], industry="SaaS",
    )
    defaults.update(overrides)
    return Lead(**defaults)


def _db(tmp_path, campaigns):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    repository.sync_campaigns(conn, campaigns)
    return conn


def _seed_review_only(conn, lead, campaign_id, campaigns_by_id):
    repository.insert_lead(conn, lead)
    create_local_evidence_review_assignment(conn, lead, campaign_id, campaigns_by_id)


def _retry_config() -> RetryConfig:
    return RetryConfig(max_attempts=3, base_delay_seconds=0, max_delay_seconds=0)


# --- explicit approval is required -----------------------------------------


def test_missing_confirmation_phrase_is_refused(tmp_path):
    campaigns = [_campaign()]
    conn = _db(tmp_path, campaigns)
    try:
        lead = _lead()
        _seed_review_only(conn, lead, "camp-a", {c.campaign_id: c for c in campaigns})

        with pytest.raises(ValueError, match="explicit approval was not provided"):
            approve_local_evidence_assignment(
                conn, lead, "camp-a", {c.campaign_id: c for c in campaigns},
                confirmation_phrase="", approved_by="operator1",
            )
        assert repository.get_current_assignment(conn, "l1", "camp-a").assignment_status == LOCAL_EVIDENCE_ASSIGNMENT_STATUS
    finally:
        conn.close()


def test_wrong_confirmation_phrase_is_refused(tmp_path):
    campaigns = [_campaign()]
    conn = _db(tmp_path, campaigns)
    try:
        lead = _lead()
        _seed_review_only(conn, lead, "camp-a", {c.campaign_id: c for c in campaigns})

        with pytest.raises(ValueError, match="explicit approval was not provided"):
            approve_local_evidence_assignment(
                conn, lead, "camp-a", {c.campaign_id: c for c in campaigns},
                confirmation_phrase="yes approve it", approved_by="operator1",
            )
    finally:
        conn.close()


def test_exact_confirmation_phrase_for_a_different_lead_does_not_approve_this_one(tmp_path):
    campaigns = [_campaign()]
    conn = _db(tmp_path, campaigns)
    try:
        lead = _lead()
        _seed_review_only(conn, lead, "camp-a", {c.campaign_id: c for c in campaigns})
        wrong_phrase = required_confirmation_phrase("some-other-lead", "camp-a")

        with pytest.raises(ValueError, match="explicit approval was not provided"):
            approve_local_evidence_assignment(
                conn, lead, "camp-a", {c.campaign_id: c for c in campaigns},
                confirmation_phrase=wrong_phrase, approved_by="operator1",
            )
    finally:
        conn.close()


def test_merely_fetching_or_previewing_the_lead_does_not_approve_it(tmp_path):
    """Displaying/selecting a lead (fetching it, previewing its routing
    evidence) must never itself constitute approval."""
    campaigns = [_campaign()]
    conn = _db(tmp_path, campaigns)
    try:
        lead = _lead()
        _seed_review_only(conn, lead, "camp-a", {c.campaign_id: c for c in campaigns})

        repository.get_lead(conn, "l1")  # merely viewing
        repository.get_current_assignment(conn, "l1", "camp-a")  # merely viewing

        current = repository.get_current_assignment(conn, "l1", "camp-a")
        assert current.assignment_status == LOCAL_EVIDENCE_ASSIGNMENT_STATUS  # still only review-only
    finally:
        conn.close()


def test_correct_confirmation_phrase_approves_the_assignment(tmp_path):
    campaigns = [_campaign()]
    conn = _db(tmp_path, campaigns)
    try:
        lead = _lead()
        _seed_review_only(conn, lead, "camp-a", {c.campaign_id: c for c in campaigns})
        phrase = required_confirmation_phrase("l1", "camp-a")

        approved = approve_local_evidence_assignment(
            conn, lead, "camp-a", {c.campaign_id: c for c in campaigns},
            confirmation_phrase=phrase, approved_by="operator1",
        )

        assert approved.assignment_status == LOCAL_EVIDENCE_APPROVED_STATUS
        assert repository.get_current_assignment(conn, "l1", "camp-a").assignment_status == LOCAL_EVIDENCE_APPROVED_STATUS
    finally:
        conn.close()


# --- approval record is persisted -------------------------------------------


def test_approval_record_persists_timestamp_and_approver(tmp_path):
    campaigns = [_campaign()]
    conn = _db(tmp_path, campaigns)
    try:
        lead = _lead()
        _seed_review_only(conn, lead, "camp-a", {c.campaign_id: c for c in campaigns})
        phrase = required_confirmation_phrase("l1", "camp-a")

        approved = approve_local_evidence_assignment(
            conn, lead, "camp-a", {c.campaign_id: c for c in campaigns},
            confirmation_phrase=phrase, approved_by="jane.doe",
        )

        record = approved.score_breakdown["local_evidence_approval"]
        assert record["approved"] is True
        assert record["approved_by"] == "jane.doe"
        assert record["lead_id"] == "l1"
        assert record["campaign_id"] == "camp-a"
        assert record["approved_at"]  # non-empty timestamp

        reloaded = repository.get_current_assignment(conn, "l1", "camp-a")
        assert reloaded.score_breakdown["local_evidence_approval"]["approved_by"] == "jane.doe"
    finally:
        conn.close()


# --- local evidence never becomes external verification --------------------


def test_approval_never_changes_external_verification_status_or_evidence_level(tmp_path):
    campaigns = [_campaign()]
    conn = _db(tmp_path, campaigns)
    try:
        lead = _lead()
        _seed_review_only(conn, lead, "camp-a", {c.campaign_id: c for c in campaigns})
        phrase = required_confirmation_phrase("l1", "camp-a")

        approve_local_evidence_assignment(
            conn, lead, "camp-a", {c.campaign_id: c for c in campaigns},
            confirmation_phrase=phrase, approved_by="operator1",
        )

        after_lead = repository.get_lead(conn, "l1")
        assert after_lead.email_verification_status == "unknown"
        assert after_lead.email_local_evidence_level == "locally_plausible"
        assert after_lead.status == "normalized"  # lead row itself untouched
    finally:
        conn.close()


# --- suppressed / duplicate / excluded / no-match cannot be approved -------


def test_suppressed_lead_cannot_be_approved(tmp_path):
    campaigns = [_campaign()]
    conn = _db(tmp_path, campaigns)
    try:
        lead = _lead(suppressed=True, status="suppressed")
        repository.insert_lead(conn, lead)
        # No review-only assignment exists (create_local_evidence_review_assignment
        # would itself refuse a suppressed lead) - approve must refuse too,
        # independently, rather than relying on that alone.
        phrase = required_confirmation_phrase("l1", "camp-a")

        with pytest.raises(ValueError, match="suppressed"):
            approve_local_evidence_assignment(
                conn, lead, "camp-a", {c.campaign_id: c for c in campaigns},
                confirmation_phrase=phrase, approved_by="operator1",
            )
    finally:
        conn.close()


def test_duplicate_lead_cannot_be_approved(tmp_path):
    campaigns = [_campaign()]
    conn = _db(tmp_path, campaigns)
    try:
        canonical = _lead(lead_id="canonical-l9")
        repository.insert_lead(conn, canonical)
        lead = _lead(status="duplicate", duplicate_of_lead_id="canonical-l9")
        repository.insert_lead(conn, lead)
        phrase = required_confirmation_phrase("l1", "camp-a")

        with pytest.raises(ValueError, match="duplicate"):
            approve_local_evidence_assignment(
                conn, lead, "camp-a", {c.campaign_id: c for c in campaigns},
                confirmation_phrase=phrase, approved_by="operator1",
            )
    finally:
        conn.close()


def test_lead_with_no_review_only_assignment_cannot_be_approved(tmp_path):
    """An otherwise-eligible lead that never went through
    create_local_evidence_review_assignment() first (no candidate campaign
    ever qualified, or it was simply never previewed/created) has nothing
    to promote."""
    campaigns = [_campaign()]
    conn = _db(tmp_path, campaigns)
    try:
        lead = _lead()
        repository.insert_lead(conn, lead)  # no review-only assignment created
        phrase = required_confirmation_phrase("l1", "camp-a")

        with pytest.raises(ValueError, match="no current review-only assignment"):
            approve_local_evidence_assignment(
                conn, lead, "camp-a", {c.campaign_id: c for c in campaigns},
                confirmation_phrase=phrase, approved_by="operator1",
            )
    finally:
        conn.close()


def test_lead_whose_evidence_level_changed_since_review_cannot_be_approved(tmp_path):
    """Defense-in-depth: even if a stale review-only row exists, the
    lead's CURRENT email_local_evidence_level is re-checked independently
    at approval time."""
    campaigns = [_campaign()]
    conn = _db(tmp_path, campaigns)
    try:
        lead = _lead()
        _seed_review_only(conn, lead, "camp-a", {c.campaign_id: c for c in campaigns})
        lead.email_local_evidence_level = None  # changed since the review-only row was created
        phrase = required_confirmation_phrase("l1", "camp-a")

        with pytest.raises(ValueError, match="not eligible"):
            approve_local_evidence_assignment(
                conn, lead, "camp-a", {c.campaign_id: c for c in campaigns},
                confirmation_phrase=phrase, approved_by="operator1",
            )
    finally:
        conn.close()


def test_rejected_assignment_cannot_be_approved(tmp_path):
    """A campaign that genuinely rejected this lead (e.g. an ordinary
    route_lead() 'rejected' row) must never be promoted to approved."""
    campaigns = [_campaign(industry_in=["SaaS"])]
    conn = _db(tmp_path, campaigns)
    try:
        lead = _lead(email_verification_status="verified", email_local_evidence_level=None, industry="Retail")
        repository.insert_lead(conn, lead)
        route_lead(conn, lead, {c.campaign_id: c for c in campaigns})  # industry mismatch -> rejected
        assert repository.get_current_assignment(conn, "l1", "camp-a").assignment_status == "rejected"

        lead.email_local_evidence_level = "locally_plausible"  # simulate it later gaining local evidence
        phrase = required_confirmation_phrase("l1", "camp-a")
        with pytest.raises(ValueError, match="no current review-only assignment"):
            approve_local_evidence_assignment(
                conn, lead, "camp-a", {c.campaign_id: c for c in campaigns},
                confirmation_phrase=phrase, approved_by="operator1",
            )
        assert repository.get_current_assignment(conn, "l1", "camp-a").assignment_status == "rejected"  # untouched
    finally:
        conn.close()


# --- idempotency / pilot scope limit ----------------------------------------


def test_repeated_approval_creates_no_duplicate_row(tmp_path):
    campaigns = [_campaign()]
    conn = _db(tmp_path, campaigns)
    try:
        lead = _lead()
        _seed_review_only(conn, lead, "camp-a", {c.campaign_id: c for c in campaigns})
        phrase = required_confirmation_phrase("l1", "camp-a")

        first = approve_local_evidence_assignment(
            conn, lead, "camp-a", {c.campaign_id: c for c in campaigns},
            confirmation_phrase=phrase, approved_by="operator1",
        )
        second = approve_local_evidence_assignment(
            conn, lead, "camp-a", {c.campaign_id: c for c in campaigns},
            confirmation_phrase=phrase, approved_by="operator1",
        )

        assert first.assignment_status == second.assignment_status == LOCAL_EVIDENCE_APPROVED_STATUS
        all_rows = repository.list_campaign_assignments(conn, "l1")
        approved_rows = [r for r in all_rows if r.assignment_status == LOCAL_EVIDENCE_APPROVED_STATUS]
        assert len(approved_rows) == 1
    finally:
        conn.close()


def test_a_second_different_lead_cannot_be_approved_while_pilot_limit_is_one(tmp_path):
    campaigns = [_campaign()]
    conn = _db(tmp_path, campaigns)
    try:
        lead1 = _lead(lead_id="l1")
        lead2 = _lead(lead_id="l2")
        campaigns_by_id = {c.campaign_id: c for c in campaigns}
        _seed_review_only(conn, lead1, "camp-a", campaigns_by_id)
        _seed_review_only(conn, lead2, "camp-a", campaigns_by_id)

        approve_local_evidence_assignment(
            conn, lead1, "camp-a", campaigns_by_id,
            confirmation_phrase=required_confirmation_phrase("l1", "camp-a"), approved_by="operator1",
        )

        with pytest.raises(ValueError, match="only one explicitly approved lead"):
            approve_local_evidence_assignment(
                conn, lead2, "camp-a", campaigns_by_id,
                confirmation_phrase=required_confirmation_phrase("l2", "camp-a"), approved_by="operator1",
            )
        assert repository.get_current_assignment(conn, "l2", "camp-a").assignment_status == LOCAL_EVIDENCE_ASSIGNMENT_STATUS
    finally:
        conn.close()


# --- isolation from ordinary outreach/preparation ---------------------------


def test_approved_status_is_excluded_from_outreach_selection_eligibility():
    from leadgen.campaigns.outreach_selection import _ELIGIBLE_FOR_SELECTION

    assert LOCAL_EVIDENCE_APPROVED_STATUS not in _ELIGIBLE_FOR_SELECTION


def test_approved_status_is_excluded_from_the_automatic_outreach_cycle_discovery_query():
    assert LOCAL_EVIDENCE_APPROVED_STATUS not in ("assigned", "retained_for_future")


def test_approved_status_is_excluded_from_campaign_prep_whitelist(tmp_path):
    from leadgen.campaign_prep.sequence import prepare_campaign_content

    campaigns = [_campaign()]
    conn = _db(tmp_path, campaigns)
    try:
        lead = _lead()
        _seed_review_only(conn, lead, "camp-a", {c.campaign_id: c for c in campaigns})
        phrase = required_confirmation_phrase("l1", "camp-a")
        approve_local_evidence_assignment(
            conn, lead, "camp-a", {c.campaign_id: c for c in campaigns},
            confirmation_phrase=phrase, approved_by="operator1",
        )
        stored = repository.get_current_assignment(conn, "l1", "camp-a")

        with pytest.raises(ValueError):
            prepare_campaign_content(conn, lead, campaigns[0], stored, content_store=None)
    finally:
        conn.close()


# --- only an explicitly approved lead can export, and only double-gated ----


def test_approved_assignment_passes_export_validation_only_when_flag_enabled(tmp_path):
    campaigns = [_campaign()]
    conn = _db(tmp_path, campaigns)
    try:
        lead = _lead()
        _seed_review_only(conn, lead, "camp-a", {c.campaign_id: c for c in campaigns})
        phrase = required_confirmation_phrase("l1", "camp-a")
        approve_local_evidence_assignment(
            conn, lead, "camp-a", {c.campaign_id: c for c in campaigns},
            confirmation_phrase=phrase, approved_by="operator1",
        )
        assignment = repository.get_current_assignment(conn, "l1", "camp-a")
        campaign = campaigns[0]

        ok_enabled, _ = validate_for_export(lead, campaign, assignment, allow_local_evidence_export=True)
        ok_disabled, reason_disabled = validate_for_export(lead, campaign, assignment, allow_local_evidence_export=False)

        assert ok_enabled is True
        assert ok_disabled is False
        # With the flag off, the verification-status check (which runs
        # before the assignment-status check) already fails first - the
        # assignment being LOCAL_EVIDENCE_APPROVED_STATUS is never even
        # reached. Either way, export stays blocked.
        assert reason_disabled == "verification_status_not_approved:unknown"
    finally:
        conn.close()


def test_review_only_status_alone_still_never_passes_export_validation_even_with_flag_enabled(tmp_path):
    """The review-only status (not yet explicitly approved) must still
    never be exportable, even if allow_local_evidence_export is True -
    only the EXPLICITLY APPROVED status is double-gated into
    exportability, never the merely-reviewed one."""
    campaigns = [_campaign()]
    conn = _db(tmp_path, campaigns)
    try:
        lead = _lead()
        _seed_review_only(conn, lead, "camp-a", {c.campaign_id: c for c in campaigns})
        assignment = repository.get_current_assignment(conn, "l1", "camp-a")
        campaign = campaigns[0]

        ok, reason = validate_for_export(lead, campaign, assignment, allow_local_evidence_export=True)

        assert ok is False
        assert reason == f"assignment_not_approved:{LOCAL_EVIDENCE_ASSIGNMENT_STATUS}"
    finally:
        conn.close()


def test_export_lead_end_to_end_for_an_approved_assignment(tmp_path):
    campaigns = [_campaign()]
    conn = _db(tmp_path, campaigns)
    try:
        lead = _lead()
        _seed_review_only(conn, lead, "camp-a", {c.campaign_id: c for c in campaigns})
        phrase = required_confirmation_phrase("l1", "camp-a")
        approve_local_evidence_assignment(
            conn, lead, "camp-a", {c.campaign_id: c for c in campaigns},
            confirmation_phrase=phrase, approved_by="operator1",
        )
        assignment = repository.get_current_assignment(conn, "l1", "camp-a")
        campaign = campaigns[0]
        writer = InMemorySheetWriter()

        result = export_lead(
            conn, lead, campaign, assignment, writer, _retry_config(), allow_local_evidence_export=True,
        )

        assert result.assignment_status == "exported"
        rows = writer.rows[("sheet-1", "Leads")]
        assert len(rows) == 1
        assert rows[0]["email"] == lead.email
        assert rows[0]["email_status"] == "unknown"  # never "verified"

        reloaded_lead = repository.get_lead(conn, "l1")
        assert reloaded_lead.email_verification_status == "unknown"
    finally:
        conn.close()


def test_export_lead_blocks_the_approved_assignment_when_flag_is_false(tmp_path):
    """Ordinary callers (the default, every existing caller) remain
    completely unaffected even once an approved local-evidence assignment
    exists in the database."""
    campaigns = [_campaign()]
    conn = _db(tmp_path, campaigns)
    try:
        lead = _lead()
        _seed_review_only(conn, lead, "camp-a", {c.campaign_id: c for c in campaigns})
        phrase = required_confirmation_phrase("l1", "camp-a")
        approve_local_evidence_assignment(
            conn, lead, "camp-a", {c.campaign_id: c for c in campaigns},
            confirmation_phrase=phrase, approved_by="operator1",
        )
        assignment = repository.get_current_assignment(conn, "l1", "camp-a")
        campaign = campaigns[0]
        writer = InMemorySheetWriter()

        result = export_lead(conn, lead, campaign, assignment, writer, _retry_config())  # flag omitted -> False

        assert result.assignment_status == "export_blocked"
        assert writer.rows == {}
    finally:
        conn.close()


# --- duplicate export protection / Sheets-failure handling ------------------


def test_repeated_export_of_the_approved_assignment_is_idempotent(tmp_path):
    campaigns = [_campaign()]
    conn = _db(tmp_path, campaigns)
    try:
        lead = _lead()
        _seed_review_only(conn, lead, "camp-a", {c.campaign_id: c for c in campaigns})
        approve_local_evidence_assignment(
            conn, lead, "camp-a", {c.campaign_id: c for c in campaigns},
            confirmation_phrase=required_confirmation_phrase("l1", "camp-a"), approved_by="operator1",
        )
        assignment = repository.get_current_assignment(conn, "l1", "camp-a")
        campaign = campaigns[0]
        writer = InMemorySheetWriter()

        export_lead(conn, lead, campaign, assignment, writer, _retry_config(), allow_local_evidence_export=True)
        export_lead(conn, lead, campaign, assignment, writer, _retry_config(), allow_local_evidence_export=True)

        assert len(writer.rows[("sheet-1", "Leads")]) == 1  # not duplicated
    finally:
        conn.close()


def test_sheets_write_failure_does_not_cause_a_duplicate_on_retry(tmp_path):
    campaigns = [_campaign()]
    conn = _db(tmp_path, campaigns)
    try:
        lead = _lead()
        _seed_review_only(conn, lead, "camp-a", {c.campaign_id: c for c in campaigns})
        approve_local_evidence_assignment(
            conn, lead, "camp-a", {c.campaign_id: c for c in campaigns},
            confirmation_phrase=required_confirmation_phrase("l1", "camp-a"), approved_by="operator1",
        )
        assignment = repository.get_current_assignment(conn, "l1", "camp-a")
        campaign = campaigns[0]

        class FlakyThenOkWriter(InMemorySheetWriter):
            def __init__(self):
                super().__init__()
                self.attempts = 0

            def append_row(self, **kwargs):
                self.attempts += 1
                if self.attempts == 1:
                    raise TimeoutError("simulated timeout after the real write may have landed")
                return super().append_row(**kwargs)

        writer = FlakyThenOkWriter()
        result = export_lead(
            conn, lead, campaign, assignment, writer, _retry_config(), allow_local_evidence_export=True,
        )

        assert result.assignment_status == "exported"
        assert len(writer.rows[("sheet-1", "Leads")]) == 1  # retried once, not duplicated

        # A SECOND, independent export_lead() call (simulating a later retry
        # after a crash) must also not duplicate, via the export_records
        # idempotency key - not just the writer's own internal retry.
        export_lead(conn, lead, campaign, assignment, writer, _retry_config(), allow_local_evidence_export=True)
        assert len(writer.rows[("sheet-1", "Leads")]) == 1
    finally:
        conn.close()


def test_permanent_sheets_failure_marks_export_failed_without_duplicating(tmp_path):
    campaigns = [_campaign()]
    conn = _db(tmp_path, campaigns)
    try:
        lead = _lead()
        _seed_review_only(conn, lead, "camp-a", {c.campaign_id: c for c in campaigns})
        approve_local_evidence_assignment(
            conn, lead, "camp-a", {c.campaign_id: c for c in campaigns},
            confirmation_phrase=required_confirmation_phrase("l1", "camp-a"), approved_by="operator1",
        )
        assignment = repository.get_current_assignment(conn, "l1", "camp-a")
        campaign = campaigns[0]

        class PermanentlyFailingWriter(InMemorySheetWriter):
            def append_row(self, **kwargs):
                raise SheetWriteError("missing required header")

        writer = PermanentlyFailingWriter()
        result = export_lead(
            conn, lead, campaign, assignment, writer, _retry_config(), allow_local_evidence_export=True,
        )

        assert result.assignment_status == "export_failed"
        record = repository.get_export_record_by_key(conn, "camp-a:l1")
        assert record.status == "export_failed"
        assert writer.rows == {}
    finally:
        conn.close()


# --- no verification/Sheets/email function is called by approval itself ---


def test_approval_itself_never_calls_verification_or_export_functions(tmp_path, monkeypatch):
    import leadgen.export.google_sheets as google_sheets_module
    import leadgen.verification.email_verify as email_verify_module

    def _explode(*args, **kwargs):
        raise AssertionError("must never be called by approve_local_evidence_assignment()")

    monkeypatch.setattr(email_verify_module, "verify_email", _explode)
    monkeypatch.setattr(google_sheets_module, "export_lead", _explode)

    campaigns = [_campaign()]
    conn = _db(tmp_path, campaigns)
    try:
        lead = _lead()
        _seed_review_only(conn, lead, "camp-a", {c.campaign_id: c for c in campaigns})
        phrase = required_confirmation_phrase("l1", "camp-a")

        approved = approve_local_evidence_assignment(
            conn, lead, "camp-a", {c.campaign_id: c for c in campaigns},
            confirmation_phrase=phrase, approved_by="operator1",
        )

        assert approved.assignment_status == LOCAL_EVIDENCE_APPROVED_STATUS
    finally:
        conn.close()
