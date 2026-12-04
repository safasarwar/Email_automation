"""Real tests for leadgen/export/{final_validation,google_sheets,sheet_schema}.py
(CLAUDE.md §5, §12A defense-in-depth, §16). InMemorySheetWriter stands in
for a real Google Sheets client — no real API calls, per the current
project constraint of not connecting to the client's real sheets yet.

Export now operates per (lead, campaign) assignment — confirmed
multi-campaign architecture — not per lead.
"""

from __future__ import annotations

import pytest

from leadgen.campaigns.schema import Campaign, ICPRules, RetryConfig, TemplateIds
from leadgen.common.ids import now_iso
from leadgen.export import sheet_schema
from leadgen.export.final_validation import validate_for_export
from leadgen.export.google_sheets import InMemorySheetWriter, SheetWriteError, export_lead
from leadgen.storage import repository
from leadgen.storage.db import connect, init_db
from leadgen.storage.models import CampaignAssignment, Lead


def _campaign(campaign_id="camp-01", *, google_sheet_id="sheet-1", sheet_tab="Leads", active=True) -> Campaign:
    return Campaign(
        campaign_id=campaign_id,
        campaign_name=f"Campaign {campaign_id}",
        domain="example.com",
        google_sheet_id=google_sheet_id,
        sheet_tab=sheet_tab,
        priority=10,
        active=active,
        config_version=1,
        mailboxes=["a@example.com"],
        icp_rules=ICPRules(),
        minimum_score=60,
        exclusions=[],
        template_ids=TemplateIds(),
    )


def _verified_lead(**overrides) -> Lead:
    defaults = dict(
        lead_id="l1",
        status="assigned",
        created_at=now_iso(),
        updated_at=now_iso(),
        email="a@example.com",
        verified_email="a@example.com",
        email_verification_status="verified",
    )
    defaults.update(overrides)
    return Lead(**defaults)


def _assignment(**overrides) -> CampaignAssignment:
    defaults = dict(
        lead_id="l1",
        campaign_id="camp-01",
        assignment_status="assigned",
        score_breakdown={"score": 100},
        created_at=now_iso(),
    )
    defaults.update(overrides)
    return CampaignAssignment(**defaults)


def _retry_config() -> RetryConfig:
    return RetryConfig(max_attempts=3, base_delay_seconds=0, max_delay_seconds=0)


def _db(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    return conn


def _seed(conn, lead, campaign, assignment):
    repository.sync_campaigns(conn, [campaign])
    repository.insert_lead(conn, lead)
    assignment_id = repository.insert_campaign_assignment(conn, assignment)
    assignment.id = assignment_id
    return assignment


# --- final_validation.py ------------------------------------------------


def test_verified_assigned_lead_passes_validation():
    ok, reason = validate_for_export(_verified_lead(), _campaign(), _assignment())
    assert ok is True
    assert reason is None


def test_suppressed_lead_is_blocked():
    lead = _verified_lead(suppressed=True)
    ok, reason = validate_for_export(lead, _campaign(), _assignment())
    assert ok is False
    assert reason == "suppressed"


def test_risky_status_is_blocked():
    lead = _verified_lead(email_verification_status="risky")
    ok, reason = validate_for_export(lead, _campaign(), _assignment())
    assert ok is False
    assert "verification_status_not_approved" in reason


def test_unknown_status_is_blocked():
    lead = _verified_lead(email_verification_status="unknown")
    ok, _ = validate_for_export(lead, _campaign(), _assignment())
    assert ok is False


def test_invalid_status_is_blocked():
    lead = _verified_lead(email_verification_status="invalid")
    ok, _ = validate_for_export(lead, _campaign(), _assignment())
    assert ok is False


def test_valid_status_without_explicit_approval_is_blocked():
    """CLAUDE.md §12A: a provider's 'valid' status must be explicitly
    mapped and approved before it can pass — it is not approved by
    default, only 'verified' is."""
    lead = _verified_lead(email_verification_status="valid")
    ok, _ = validate_for_export(lead, _campaign(), _assignment())
    assert ok is False


def test_email_changed_since_verification_is_blocked():
    lead = _verified_lead(email="new@example.com", verified_email="old@example.com")
    ok, reason = validate_for_export(lead, _campaign(), _assignment())
    assert ok is False
    assert reason == "email_changed_since_verification"


def test_no_current_assignment_is_blocked():
    ok, reason = validate_for_export(_verified_lead(), _campaign(), None)
    assert ok is False
    assert reason == "no_current_assignment"


def test_rejected_assignment_is_blocked():
    ok, reason = validate_for_export(_verified_lead(), _campaign(), _assignment(assignment_status="rejected"))
    assert ok is False
    assert "assignment_not_approved" in reason


def test_export_failed_assignment_is_retryable():
    """A prior transient failure should be retried, not permanently
    blocked."""
    ok, _ = validate_for_export(_verified_lead(), _campaign(), _assignment(assignment_status="export_failed"))
    assert ok is True


def test_inactive_campaign_is_blocked():
    ok, reason = validate_for_export(_verified_lead(), _campaign(active=False), _assignment())
    assert ok is False
    assert reason == "campaign_inactive"


def test_missing_sheet_id_is_blocked():
    ok, reason = validate_for_export(_verified_lead(), _campaign(google_sheet_id=""), _assignment())
    assert ok is False
    assert reason == "missing_google_sheet_id"


def test_campaign_mismatch_is_blocked():
    """An assignment for camp-01 cannot be validated against camp-02's
    config — direct proof of 'Campaign A cannot write to Campaign B's
    sheet' at the validation layer."""
    ok, reason = validate_for_export(
        _verified_lead(), _campaign(campaign_id="camp-02"), _assignment(campaign_id="camp-01")
    )
    assert ok is False
    assert reason == "campaign_mismatch"


# --- sheet_schema.py -------------------------------------------------------


def test_build_row_includes_all_required_headers():
    row = sheet_schema.build_row(_verified_lead(), _campaign(), _assignment())
    sheet_schema.validate_headers(row)  # must not raise


def test_build_row_uses_assignment_scoped_data_not_lead_level():
    lead = _verified_lead()
    assignment = _assignment(
        campaign_id="camp-01",
        personalization={"subject": "Hi Ada"},
        template_id="seq-1",
        score_breakdown={"score": 80},
    )
    row = sheet_schema.build_row(lead, _campaign(), assignment)
    assert row["subject"] == "Hi Ada"
    assert row["sequence_template_id"] == "seq-1"
    assert row["icp_score"] == 80
    assert row["campaign_id"] == "camp-01"
    headers = sheet_schema.headers_for_row(row)
    assert "subject" in headers
    assert headers[: len(sheet_schema.REQUIRED_HEADERS)] == sheet_schema.REQUIRED_HEADERS


def test_validate_headers_raises_on_missing_required_header():
    row = sheet_schema.build_row(_verified_lead(), _campaign(), _assignment())
    del row["email_status"]
    try:
        sheet_schema.validate_headers(row)
        assert False, "expected MissingRequiredHeaderError"
    except sheet_schema.MissingRequiredHeaderError:
        pass


# --- google_sheets.py: export_lead --------------------------------------


def test_export_lead_writes_to_correct_campaigns_sheet(tmp_path):
    conn = _db(tmp_path)
    try:
        campaign = _campaign()
        lead = _verified_lead()
        assignment = _seed(conn, lead, campaign, _assignment())
        writer = InMemorySheetWriter()

        result = export_lead(conn, lead, campaign, assignment, writer, _retry_config())

        assert result.assignment_status == "exported"
        assert writer.rows[("sheet-1", "Leads")][0]["lead_id"] == "l1"
    finally:
        conn.close()


def test_campaign_a_cannot_write_to_campaign_bs_sheet(tmp_path):
    """An assignment scoped to camp-01 is rejected outright if called with
    camp-02's config — the exporter derives the destination from the
    assignment's own campaign_id, never accepts one from the caller."""
    conn = _db(tmp_path)
    try:
        camp_a = _campaign("camp-01", google_sheet_id="sheet-a")
        camp_b = _campaign("camp-02", google_sheet_id="sheet-b")
        repository.sync_campaigns(conn, [camp_a, camp_b])
        lead = _verified_lead()
        repository.insert_lead(conn, lead)
        assignment = _assignment(campaign_id="camp-01")
        assignment.id = repository.insert_campaign_assignment(conn, assignment)
        writer = InMemorySheetWriter()

        result = export_lead(conn, lead, camp_b, assignment, writer, _retry_config())

        assert result.assignment_status == "export_blocked"
        assert writer.rows == {}
    finally:
        conn.close()


def test_direct_exporter_call_with_unverified_lead_is_blocked(tmp_path):
    conn = _db(tmp_path)
    try:
        campaign = _campaign()
        lead = _verified_lead(email_verification_status="risky")
        assignment = _seed(conn, lead, campaign, _assignment())
        writer = InMemorySheetWriter()

        result = export_lead(conn, lead, campaign, assignment, writer, _retry_config())

        assert result.assignment_status == "export_blocked"
        assert writer.rows == {}
    finally:
        conn.close()


def test_repeated_export_is_idempotent_no_duplicate_row(tmp_path):
    conn = _db(tmp_path)
    try:
        campaign = _campaign()
        lead = _verified_lead()
        assignment = _seed(conn, lead, campaign, _assignment())
        writer = InMemorySheetWriter()

        export_lead(conn, lead, campaign, assignment, writer, _retry_config())
        export_lead(conn, lead, campaign, assignment, writer, _retry_config())

        assert len(writer.rows[("sheet-1", "Leads")]) == 1
    finally:
        conn.close()


def test_export_success_commits_export_record_and_assignment_atomically(tmp_path):
    """2026-10-13 real production bug (confirmed in data/leadgen.db, run
    5a44490427d64656a644a6cc05a36244, status='interrupted'): export_lead()
    used to commit the export_records update and the "exported"
    campaign_assignments row as two SEPARATE transactions. A crash between
    them left export_records at 'exported' (the real Sheets write had
    already succeeded) while campaign_assignments stayed stranded at
    'campaign_prepared' forever — no later cycle ever revisits that state
    (list_stranded_export_pairs() requires export_records.status IN
    ('export_failed','export_pending'); outreach_selection.py's
    _ELIGIBLE_FOR_SELECTION excludes 'campaign_prepared').

    Simulates that exact crash point by making the SECOND of the two raw
    writes inside repository.finalize_export_success()'s single `with
    conn:` block fail (an unserializable score_breakdown blows up the
    campaign_assignments INSERT's own json.dumps(), AFTER the export_records
    UPDATE already executed but before either is committed), and proves the
    FIRST write (export_records) rolled back with it — i.e. the two writes
    are now one atomic unit, not two independent commits."""
    conn = _db(tmp_path)
    try:
        campaign = _campaign()
        lead = _verified_lead()
        assignment = _seed(conn, lead, campaign, _assignment())
        writer = InMemorySheetWriter()

        # Mutate the in-memory assignment (not yet re-written to DB) to
        # something NOT JSON-serializable, AFTER seeding - this raises
        # inside finalize_export_success()'s json.dumps() call for the
        # SECOND (campaign_assignments) write, right after the FIRST
        # (export_records) write already ran, uncommitted, in the same
        # `with conn:` block.
        assignment.score_breakdown = {"bad": object()}

        with pytest.raises(TypeError):
            export_lead(conn, lead, campaign, assignment, writer, _retry_config())

        # The simulated crash happened AFTER the Sheets write succeeded but
        # DURING the atomic DB commit — the export_records row must not be
        # left at "exported" on its own; both writes rolled back together.
        record = repository.get_export_record_by_key(conn, "camp-01:l1")
        assert record.status != "exported"
        current = repository.get_current_assignment(conn, "l1", "camp-01")
        assert current.assignment_status != "exported"

        # A later retry with a serializable assignment (the real recovery
        # path - retry_stranded_exports()) succeeds cleanly once the data
        # problem is fixed — confirming this isn't left permanently stuck.
        assignment.score_breakdown = {"score": 100}
        result = export_lead(conn, lead, campaign, assignment, writer, _retry_config())
        assert result.assignment_status == "exported"
    finally:
        conn.close()


def test_retry_after_timeout_does_not_duplicate(tmp_path):
    conn = _db(tmp_path)
    try:
        campaign = _campaign()
        lead = _verified_lead()
        assignment = _seed(conn, lead, campaign, _assignment())

        class FlakyThenOkWriter(InMemorySheetWriter):
            def __init__(self):
                super().__init__()
                self.attempts = 0

            def append_row(self, **kwargs):
                self.attempts += 1
                if self.attempts == 1:
                    raise TimeoutError("simulated timeout")
                return super().append_row(**kwargs)

        writer = FlakyThenOkWriter()
        result = export_lead(
            conn, lead, campaign, assignment, writer,
            RetryConfig(max_attempts=3, base_delay_seconds=0, max_delay_seconds=0),
        )

        assert result.assignment_status == "exported"
        assert len(writer.rows[("sheet-1", "Leads")]) == 1
        assert writer.attempts == 2
    finally:
        conn.close()


def test_export_failure_after_exhausted_retries_marks_export_failed(tmp_path):
    conn = _db(tmp_path)
    try:
        campaign = _campaign()
        lead = _verified_lead()
        assignment = _seed(conn, lead, campaign, _assignment())

        class AlwaysFailsWriter(InMemorySheetWriter):
            def append_row(self, **kwargs):
                raise ConnectionError("always fails")

        writer = AlwaysFailsWriter()
        result = export_lead(
            conn, lead, campaign, assignment, writer,
            RetryConfig(max_attempts=2, base_delay_seconds=0, max_delay_seconds=0),
        )

        assert result.assignment_status == "export_failed"
        record = repository.get_export_record_by_key(conn, "camp-01:l1")
        assert record.status == "export_failed"
        assert record.attempt_count == 1
    finally:
        conn.close()


def test_permanent_sheet_write_error_is_not_retried_and_marks_export_failed(tmp_path):
    """A real adapter (e.g. leadgen/export/google_sheets_gspread.py) raises
    SheetWriteError for a PERMANENT failure (bad credentials, missing
    header, spreadsheet not found) - never retried (unlike
    ConnectionError/TimeoutError), and never crashes the run."""
    conn = _db(tmp_path)
    try:
        campaign = _campaign()
        lead = _verified_lead()
        assignment = _seed(conn, lead, campaign, _assignment())

        class PermanentlyFailingWriter(InMemorySheetWriter):
            def __init__(self):
                super().__init__()
                self.attempts = 0

            def append_row(self, **kwargs):
                self.attempts += 1
                raise SheetWriteError("missing required header(s): ['email']")

        writer = PermanentlyFailingWriter()
        result = export_lead(
            conn, lead, campaign, assignment, writer,
            RetryConfig(max_attempts=5, base_delay_seconds=0, max_delay_seconds=0),
        )

        assert result.assignment_status == "export_failed"
        assert writer.attempts == 1  # never retried - it's permanent
        record = repository.get_export_record_by_key(conn, "camp-01:l1")
        assert record.status == "export_failed"
        errors = repository.list_processing_errors(conn)
        matching = [e for e in errors if e.error_type == "sheet_write_failed"]
        assert matching and matching[0].retryable is False
    finally:
        conn.close()


def test_missing_sheet_configuration_blocks_without_touching_other_campaigns_sheet(tmp_path):
    conn = _db(tmp_path)
    try:
        campaign = _campaign(google_sheet_id="")
        lead = _verified_lead()
        assignment = _seed(conn, lead, campaign, _assignment())
        writer = InMemorySheetWriter()

        result = export_lead(conn, lead, campaign, assignment, writer, _retry_config())

        assert result.assignment_status == "export_blocked"
        assert writer.rows == {}
    finally:
        conn.close()


def test_all_eight_campaign_exports_enforce_same_verification_gate(tmp_path):
    """Parametrized across 8 synthetic campaigns: none of them accept an
    unverified lead, and no campaign config can weaken this."""
    conn = _db(tmp_path)
    try:
        campaigns = [_campaign(f"camp-{i:02d}", google_sheet_id=f"sheet-{i}") for i in range(1, 9)]
        repository.sync_campaigns(conn, campaigns)
        writer = InMemorySheetWriter()

        for i, campaign in enumerate(campaigns, start=1):
            lead = _verified_lead(lead_id=f"l{i}", email_verification_status="not_verified")
            repository.insert_lead(conn, lead)
            assignment = _assignment(lead_id=f"l{i}", campaign_id=campaign.campaign_id)
            assignment.id = repository.insert_campaign_assignment(conn, assignment)

            result = export_lead(conn, lead, campaign, assignment, writer, _retry_config())
            assert result.assignment_status == "export_blocked"

        assert writer.rows == {}
    finally:
        conn.close()


def test_the_exporter_itself_refuses_a_second_campaign_for_the_same_lead(tmp_path):
    """2026-11-16 client rule, enforced in the exporter as defense in depth: a
    lead already exported to camp-a is blocked for camp-b even when a caller
    hands the exporter an approved camp-b assignment directly."""
    conn = _db(tmp_path)
    try:
        camp_a = _campaign("camp-a", google_sheet_id="sheet-a")
        camp_b = _campaign("camp-b", google_sheet_id="sheet-b")
        repository.sync_campaigns(conn, [camp_a, camp_b])
        lead = _verified_lead()
        repository.insert_lead(conn, lead)
        assignment_a = _assignment(campaign_id="camp-a")
        assignment_a.id = repository.insert_campaign_assignment(conn, assignment_a)
        assignment_b = _assignment(campaign_id="camp-b")
        assignment_b.id = repository.insert_campaign_assignment(conn, assignment_b)
        writer = InMemorySheetWriter()

        result_a = export_lead(conn, lead, camp_a, assignment_a, writer, _retry_config())
        result_b = export_lead(conn, lead, camp_b, assignment_b, writer, _retry_config())

        assert result_a.assignment_status == "exported"
        assert result_b.assignment_status == "export_blocked"
        assert len(writer.rows[("sheet-a", "Leads")]) == 1
        assert ("sheet-b", "Leads") not in writer.rows
        assert repository.get_export_record_by_key(conn, "camp-a:l1") is not None
        assert repository.get_export_record_by_key(conn, "camp-b:l1") is None
    finally:
        conn.close()


# =========================================================================
# 2026-10-09 "opt-in local-evidence export policy" (client-approved,
# explicit, default-disabled pilot - config/pipeline.yaml
# allow_local_evidence_export / PipelineConfig field of the same name).
# CLAUDE.md §12A's hard gate remains the unconditional default behavior.
# =========================================================================


def _locally_plausible_lead(**overrides) -> Lead:
    defaults = dict(
        lead_id="l1", status="normalized", created_at=now_iso(), updated_at=now_iso(),
        email="buyer@realcompany.com", verified_email="buyer@realcompany.com",
        email_verification_status="unknown",
        email_local_evidence_level="locally_plausible",
    )
    defaults.update(overrides)
    return Lead(**defaults)


# --- 1/2. setting defaults to false / strict mode unchanged --------------


def test_allow_local_evidence_export_defaults_to_false():
    from leadgen.campaigns.schema import PipelineConfig

    import inspect
    assert inspect.signature(PipelineConfig).parameters["allow_local_evidence_export"].default is False


def test_locally_plausible_lead_still_blocked_when_flag_omitted():
    """Strict mode (the default - flag omitted entirely) must behave
    byte-for-byte as before this feature existed."""
    ok, reason = validate_for_export(_locally_plausible_lead(), _campaign(), _assignment())
    assert ok is False
    assert reason == "verification_status_not_approved:unknown"


def test_locally_plausible_lead_still_blocked_when_flag_explicitly_false():
    ok, reason = validate_for_export(
        _locally_plausible_lead(), _campaign(), _assignment(), allow_local_evidence_export=False,
    )
    assert ok is False
    assert reason == "verification_status_not_approved:unknown"


# --- 3. enabling permits a genuinely locally_plausible lead ---------------


def test_locally_plausible_lead_passes_when_flag_enabled():
    ok, reason = validate_for_export(
        _locally_plausible_lead(), _campaign(), _assignment(), allow_local_evidence_export=True,
    )
    assert ok is True
    assert reason is None


# --- 4. invalid/disposable/role_based/inconclusive/unknown/missing -------


def test_invalid_status_still_blocked_even_with_flag_enabled():
    lead = _locally_plausible_lead(email_verification_status="invalid", email_local_evidence_level=None)
    ok, reason = validate_for_export(lead, _campaign(), _assignment(), allow_local_evidence_export=True)
    assert ok is False


def test_disposable_status_still_blocked_even_with_flag_enabled():
    lead = _locally_plausible_lead(email_verification_status="disposable", email_local_evidence_level=None)
    ok, reason = validate_for_export(lead, _campaign(), _assignment(), allow_local_evidence_export=True)
    assert ok is False


def test_role_based_status_still_blocked_even_with_flag_enabled():
    lead = _locally_plausible_lead(email_verification_status="role_based", email_local_evidence_level=None)
    ok, reason = validate_for_export(lead, _campaign(), _assignment(), allow_local_evidence_export=True)
    assert ok is False


def test_plain_unknown_with_no_local_evidence_level_still_blocked_with_flag_enabled():
    """unknown status alone (e.g. a provider's own ambiguous verdict, or an
    inconclusive local check) is NOT the same as a recorded locally_plausible
    result - must still be blocked even with the policy enabled."""
    lead = _locally_plausible_lead(email_local_evidence_level=None)
    ok, reason = validate_for_export(lead, _campaign(), _assignment(), allow_local_evidence_export=True)
    assert ok is False
    assert reason == "verification_status_not_approved:unknown"


def test_missing_local_evidence_entirely_still_blocked_with_flag_enabled():
    lead = Lead(
        lead_id="l1", status="normalized", created_at=now_iso(), updated_at=now_iso(),
        email="a@example.com", verified_email="a@example.com", email_verification_status="unknown",
    )
    ok, reason = validate_for_export(lead, _campaign(), _assignment(), allow_local_evidence_export=True)
    assert ok is False


def test_an_inconclusive_local_evidence_level_value_never_passes():
    """Belt-and-suspenders: even if some other, non-"locally_plausible"
    string ever ended up in this column, it must not accidentally pass -
    only the exact literal "locally_plausible" is accepted."""
    for bogus in ["inconclusive", "inconclusive_dns_timeout", "no_mx_record", "unknown", ""]:
        lead = _locally_plausible_lead(email_local_evidence_level=bogus)
        ok, _reason = validate_for_export(lead, _campaign(), _assignment(), allow_local_evidence_export=True)
        assert ok is False, f"{bogus!r} must not pass the local-evidence check"


# --- 5. locally assessed leads retain their real non-verified status -----


def test_locally_plausible_lead_keeps_its_real_unknown_status_after_passing():
    lead = _locally_plausible_lead()
    ok, _reason = validate_for_export(lead, _campaign(), _assignment(), allow_local_evidence_export=True)
    assert ok is True
    assert lead.email_verification_status == "unknown"  # never rewritten to "verified"


# --- 6. local evidence survives DB persistence and reload ----------------


def test_local_evidence_level_survives_persistence_and_reload(tmp_path):
    conn = _db(tmp_path)
    try:
        repository.insert_lead(conn, _locally_plausible_lead())
        reloaded = repository.get_lead(conn, "l1")
        assert reloaded.email_local_evidence_level == "locally_plausible"
        assert reloaded.email_verification_status == "unknown"

        ok, _reason = validate_for_export(reloaded, _campaign(), _assignment(), allow_local_evidence_export=True)
        assert ok is True
    finally:
        conn.close()


def test_previously_stored_lead_without_evidence_column_populated_remains_ineligible(tmp_path):
    """A lead saved BEFORE this feature existed (email_local_evidence_level
    NULL/None) must not become eligible just because the policy is now
    enabled - the column defaults to None, which never passes."""
    conn = _db(tmp_path)
    try:
        old_lead = Lead(
            lead_id="l1", status="normalized", created_at=now_iso(), updated_at=now_iso(),
            email="a@example.com", verified_email="a@example.com", email_verification_status="unknown",
        )
        repository.insert_lead(conn, old_lead)
        reloaded = repository.get_lead(conn, "l1")
        assert reloaded.email_local_evidence_level is None

        ok, _reason = validate_for_export(reloaded, _campaign(), _assignment(), allow_local_evidence_export=True)
        assert ok is False
    finally:
        conn.close()


# --- 7. other export-validation gates remain enforced ---------------------


def test_suppressed_locally_plausible_lead_still_blocked():
    lead = _locally_plausible_lead(suppressed=True)
    ok, reason = validate_for_export(lead, _campaign(), _assignment(), allow_local_evidence_export=True)
    assert ok is False
    assert reason == "suppressed"


def test_locally_plausible_lead_still_blocked_if_assignment_not_approved():
    lead = _locally_plausible_lead()
    rejected = _assignment(assignment_status="rejected")
    ok, reason = validate_for_export(lead, _campaign(), rejected, allow_local_evidence_export=True)
    assert ok is False
    assert reason.startswith("assignment_not_approved")


def test_locally_plausible_lead_still_blocked_for_inactive_campaign():
    lead = _locally_plausible_lead()
    ok, reason = validate_for_export(lead, _campaign(active=False), _assignment(), allow_local_evidence_export=True)
    assert ok is False
    assert reason == "campaign_inactive"


def test_locally_plausible_lead_still_blocked_without_a_sheet_id():
    lead = _locally_plausible_lead()
    ok, reason = validate_for_export(
        lead, _campaign(google_sheet_id=""), _assignment(), allow_local_evidence_export=True,
    )
    assert ok is False
    assert reason == "missing_google_sheet_id"


def test_locally_plausible_lead_still_blocked_if_email_changed_since_check():
    lead = _locally_plausible_lead(email="new@realcompany.com")  # verified_email stays the OLD address
    ok, reason = validate_for_export(lead, _campaign(), _assignment(), allow_local_evidence_export=True)
    assert ok is False
    assert reason == "email_changed_since_verification"


def test_locally_plausible_lead_exports_end_to_end_through_export_lead(tmp_path):
    """Full path through export_lead() itself, not just validate_for_export()
    in isolation - confirms the flag is correctly threaded all the way
    through, idempotency still works, and the exported row is correctly
    labeled."""
    conn = _db(tmp_path)
    try:
        campaign = _campaign()
        lead = _locally_plausible_lead()
        assignment = _seed(conn, lead, campaign, _assignment())
        writer = InMemorySheetWriter()

        result = export_lead(
            conn, lead, campaign, assignment, writer, _retry_config(), allow_local_evidence_export=True,
        )

        assert result.assignment_status == "exported"
        rows = writer.rows[("sheet-1", "Leads")]
        assert len(rows) == 1
        assert rows[0]["email_status"] == "unknown"  # real status, never rewritten
        assert rows[0]["email_evidence_level"] == "locally_plausible"

        # idempotent - a second call does not duplicate (returns the current
        # assignment as-is once export_records already shows "exported",
        # same convention as every other idempotency test in this file)
        export_lead(conn, lead, campaign, assignment, writer, _retry_config(), allow_local_evidence_export=True)
        assert len(writer.rows[("sheet-1", "Leads")]) == 1
    finally:
        conn.close()


def test_locally_plausible_lead_is_blocked_by_export_lead_when_flag_is_false(tmp_path):
    conn = _db(tmp_path)
    try:
        campaign = _campaign()
        lead = _locally_plausible_lead()
        assignment = _seed(conn, lead, campaign, _assignment())
        writer = InMemorySheetWriter()

        result = export_lead(conn, lead, campaign, assignment, writer, _retry_config())  # default False

        assert result.assignment_status == "export_blocked"
        assert writer.rows == {}
    finally:
        conn.close()


# --- 8. exported records accurately identify the evidence level ----------


def test_sheet_row_labels_externally_verified_leads_correctly():
    row = sheet_schema.build_row(_verified_lead(), _campaign(), _assignment(), include_evidence_level=True)
    assert row["email_evidence_level"] == "externally_verified"


def test_sheet_row_labels_locally_plausible_leads_correctly():
    row = sheet_schema.build_row(_locally_plausible_lead(), _campaign(), _assignment(), include_evidence_level=True)
    assert row["email_evidence_level"] == "locally_plausible"


def test_sheet_row_omits_evidence_level_column_entirely_when_not_requested():
    """Default behavior (include_evidence_level=False) - the real
    production-safety reason this defaults to False: a real destination
    sheet without this column must never receive it unexpectedly."""
    row = sheet_schema.build_row(_verified_lead(), _campaign(), _assignment())
    assert "email_evidence_level" not in row
    assert "email_evidence_level" not in sheet_schema.headers_for_row(row)


def test_sheet_row_evidence_level_is_an_extra_column_never_a_required_header():
    assert "email_evidence_level" not in sheet_schema.REQUIRED_HEADERS


# --- 9. existing provider-chain verification still works normally --------


def test_genuinely_verified_lead_unaffected_by_the_new_policy_either_way():
    for flag in (False, True):
        ok, reason = validate_for_export(_verified_lead(), _campaign(), _assignment(), allow_local_evidence_export=flag)
        assert ok is True
        assert reason is None


# --- 10. the policy can be disabled without a database reset -------------


def test_policy_can_be_disabled_without_a_database_reset(tmp_path):
    """The SAME stored lead/DB: export succeeds while the flag is True,
    then is correctly blocked again once the flag is flipped back to False
    on a later call - no schema change, no data migration, no reset."""
    conn = _db(tmp_path)
    try:
        campaign = _campaign()
        lead = _locally_plausible_lead()
        assignment = _seed(conn, lead, campaign, _assignment())

        ok_enabled, _ = validate_for_export(lead, campaign, assignment, allow_local_evidence_export=True)
        assert ok_enabled is True

        ok_disabled, reason_disabled = validate_for_export(lead, campaign, assignment, allow_local_evidence_export=False)
        assert ok_disabled is False
        assert reason_disabled == "verification_status_not_approved:unknown"
    finally:
        conn.close()
