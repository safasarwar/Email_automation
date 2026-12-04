"""2026-09-21: stranded-export retry. Outreach selection never re-selects a
pair whose latest assignment is export_failed, so a verified lead whose sheet
write gave up on a Google Sheets rate limit was never retried by any cycle
(11 leads sat stranded up to 10 days). retry_stranded_exports() runs at the
start of every live outreach cycle. InMemorySheetWriter / fakes only."""

from __future__ import annotations

from leadgen.campaigns.schema import Campaign, ICPRules, RetryConfig, TemplateIds
from leadgen.common.ids import now_iso
from leadgen.export.google_sheets import InMemorySheetWriter, SheetWriteError
from leadgen.pipeline import STRANDED_EXPORT_MAX_ATTEMPTS, retry_stranded_exports, run_outreach_cycle
from leadgen.storage import repository
from leadgen.storage.db import connect, init_db
from leadgen.storage.models import CampaignAssignment, ExportRecord, Lead

_RETRY = RetryConfig(max_attempts=1, base_delay_seconds=0, max_delay_seconds=0)


class _EmptyContentStore:
    def get_template(self, template_id):
        return None

    def get_sequence(self, sequence_id):
        return None


def _campaign(cid="camp-03", *, active=True, sheet=True) -> Campaign:
    return Campaign(
        campaign_id=cid, campaign_name=cid, domain=f"{cid}.example.com",
        google_sheet_id=f"SHEET_{cid}" if sheet else "", sheet_tab="Leads", priority=10, active=active,
        config_version=1, mailboxes=[f"a@{cid}.example.com"],
        icp_rules=ICPRules(industry_in=["A"], geography_in=["United States"]),
        minimum_score=60, exclusions=[], template_ids=TemplateIds(),
    )


def _db(tmp_path, campaign):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    repository.sync_campaigns(conn, [campaign])
    return conn


def _lead(lead_id="l1", **overrides) -> Lead:
    defaults = dict(
        lead_id=lead_id, status="assigned", created_at=now_iso(), updated_at=now_iso(),
        email=f"{lead_id}@example.com", verified_email=f"{lead_id}@example.com",
        email_verification_status="verified", first_name="A", last_name="B", company_name="Co",
        industry="A", country="United States", job_title="Owner",
    )
    defaults.update(overrides)
    return Lead(**defaults)


def _assignment(lead_id, campaign_id, status):
    return CampaignAssignment(
        lead_id=lead_id, campaign_id=campaign_id, assignment_status=status,
        score_breakdown={"score": 80}, prepared_at=now_iso(), created_at=now_iso(),
    )


def _strand(conn, lead, campaign_id, *, assignment_status="export_failed", record_status="export_failed", attempts=1):
    repository.insert_lead(conn, lead)
    for st in ["assigned", "campaign_prepared", assignment_status] if assignment_status != "campaign_prepared" \
            else ["assigned", "campaign_prepared"]:
        repository.insert_campaign_assignment(conn, _assignment(lead.lead_id, campaign_id, st))
    repository.insert_export_record(conn, ExportRecord(
        export_id=f"exp-{lead.lead_id}", lead_id=lead.lead_id, campaign_id=campaign_id,
        export_key=f"{campaign_id}:{lead.lead_id}", status=record_status, attempt_count=attempts,
        last_error="gave up after 5 attempt(s): APIError: [429]: Quota exceeded" if record_status == "export_failed" else None,
    ))


def test_a_stranded_export_failed_lead_is_retried_and_exported(tmp_path):
    camp = _campaign()
    conn = _db(tmp_path, camp)
    try:
        _strand(conn, _lead("l1"), "camp-03")
        writer = InMemorySheetWriter()

        retried, exported, still_failed = retry_stranded_exports(conn, {"camp-03": camp}, writer, _RETRY, run_id="r1")

        assert (retried, exported, still_failed) == (1, 1, 0)
        assert len(writer.rows[("SHEET_camp-03", "Leads")]) == 1
        assert repository.get_current_assignment(conn, "l1", "camp-03").assignment_status == "exported"
        record = repository.get_export_record_by_key(conn, "camp-03:l1")
        assert record.status == "exported" and record.attempt_count == 2
    finally:
        conn.close()


def test_a_crash_interrupted_pending_export_is_retried_too(tmp_path):
    camp = _campaign()
    conn = _db(tmp_path, camp)
    try:
        _strand(conn, _lead("l1"), "camp-03", assignment_status="campaign_prepared", record_status="export_pending", attempts=0)
        writer = InMemorySheetWriter()

        assert retry_stranded_exports(conn, {"camp-03": camp}, writer, _RETRY, run_id="r1") == (1, 1, 0)
        assert repository.get_current_assignment(conn, "l1", "camp-03").assignment_status == "exported"
    finally:
        conn.close()


def test_retry_is_idempotent_a_second_pass_finds_nothing(tmp_path):
    camp = _campaign()
    conn = _db(tmp_path, camp)
    try:
        _strand(conn, _lead("l1"), "camp-03")
        writer = InMemorySheetWriter()
        retry_stranded_exports(conn, {"camp-03": camp}, writer, _RETRY, run_id="r1")

        assert retry_stranded_exports(conn, {"camp-03": camp}, writer, _RETRY, run_id="r2") == (0, 0, 0)
        assert len(writer.rows[("SHEET_camp-03", "Leads")]) == 1  # never a duplicate row
    finally:
        conn.close()


def test_a_retry_that_fails_again_is_recorded_not_raised_and_counts_an_attempt(tmp_path):
    camp = _campaign()
    conn = _db(tmp_path, camp)
    try:
        _strand(conn, _lead("l1"), "camp-03")

        class _Failing:
            def append_row(self, **kwargs):
                raise ConnectionError("still rate limited")

        retried, exported, still_failed = retry_stranded_exports(conn, {"camp-03": camp}, _Failing(), _RETRY, run_id="r1")

        assert (retried, exported, still_failed) == (1, 0, 1)
        assert repository.get_current_assignment(conn, "l1", "camp-03").assignment_status == "export_failed"
        assert repository.get_export_record_by_key(conn, "camp-03:l1").attempt_count == 2
        assert conn.execute("SELECT COUNT(*) FROM processing_errors WHERE stage='export'").fetchone()[0] == 1
    finally:
        conn.close()


def test_retries_are_bounded_by_max_attempts(tmp_path):
    camp = _campaign()
    conn = _db(tmp_path, camp)
    try:
        _strand(conn, _lead("l1"), "camp-03", attempts=STRANDED_EXPORT_MAX_ATTEMPTS)
        writer = InMemorySheetWriter()

        assert retry_stranded_exports(conn, {"camp-03": camp}, writer, _RETRY, run_id="r1") == (0, 0, 0)
        assert writer.rows == {}
    finally:
        conn.close()


def test_the_verification_gate_still_applies_to_a_retry(tmp_path):
    """A stranded lead that is no longer exportable (here: since suppressed)
    is blocked by the same final validation as a first attempt - a retry can
    never bypass the gate (CLAUDE.md §12A/§13)."""
    camp = _campaign()
    conn = _db(tmp_path, camp)
    try:
        _strand(conn, _lead("l1", suppressed=True), "camp-03")
        writer = InMemorySheetWriter()

        retried, exported, still_failed = retry_stranded_exports(conn, {"camp-03": camp}, writer, _RETRY, run_id="r1")

        assert (retried, exported, still_failed) == (1, 0, 1)
        assert writer.rows == {}
        assert repository.get_current_assignment(conn, "l1", "camp-03").assignment_status == "export_blocked"
    finally:
        conn.close()


def test_an_unverified_lead_is_never_exported_by_a_retry(tmp_path):
    camp = _campaign()
    conn = _db(tmp_path, camp)
    try:
        _strand(conn, _lead("l1", email_verification_status="risky"), "camp-03")
        writer = InMemorySheetWriter()
        retry_stranded_exports(conn, {"camp-03": camp}, writer, _RETRY, run_id="r1")
        assert writer.rows == {}
    finally:
        conn.close()


def test_a_retry_only_writes_to_that_campaigns_own_sheet(tmp_path):
    camp3, camp4 = _campaign("camp-03"), _campaign("camp-04")
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    repository.sync_campaigns(conn, [camp3, camp4])
    try:
        _strand(conn, _lead("l1"), "camp-04")
        writer = InMemorySheetWriter()
        retry_stranded_exports(conn, {"camp-03": camp3, "camp-04": camp4}, writer, _RETRY, run_id="r1")
        assert list(writer.rows) == [("SHEET_camp-04", "Leads")]
    finally:
        conn.close()


def test_a_pair_whose_campaign_is_no_longer_configured_is_skipped_not_crashed(tmp_path):
    camp = _campaign()
    conn = _db(tmp_path, camp)
    try:
        _strand(conn, _lead("l1"), "camp-03")
        assert retry_stranded_exports(conn, {}, InMemorySheetWriter(), _RETRY, run_id="r1") == (0, 0, 0)
    finally:
        conn.close()


def test_a_dry_run_leftover_prepared_assignment_without_an_export_record_is_not_touched(tmp_path):
    camp = _campaign()
    conn = _db(tmp_path, camp)
    try:
        lead = _lead("l1")
        repository.insert_lead(conn, lead)
        for st in ["assigned", "campaign_prepared"]:
            repository.insert_campaign_assignment(conn, _assignment("l1", "camp-03", st))
        assert repository.list_stranded_export_pairs(conn, max_attempts=5) == []
    finally:
        conn.close()


def test_only_the_latest_assignment_row_counts(tmp_path):
    """A pair that failed but was LATER exported (latest row exported) must
    not be re-listed even though an old export_failed row exists in history."""
    camp = _campaign()
    conn = _db(tmp_path, camp)
    try:
        _strand(conn, _lead("l1"), "camp-03")
        repository.insert_campaign_assignment(conn, _assignment("l1", "camp-03", "exported"))
        assert repository.list_stranded_export_pairs(conn, max_attempts=5) == []
    finally:
        conn.close()


def test_run_outreach_cycle_retries_stranded_exports_first_and_reports_them(tmp_path):
    camp = _campaign()
    conn = _db(tmp_path, camp)
    try:
        _strand(conn, _lead("l1"), "camp-03")
        writer = InMemorySheetWriter()

        result = run_outreach_cycle(conn, {"camp-03": camp}, _EmptyContentStore(), writer, _RETRY)

        assert (result.stranded_retried, result.stranded_exported, result.stranded_still_failed) == (1, 1, 0)
        assert len(writer.rows[("SHEET_camp-03", "Leads")]) == 1
        run = repository.get_run(conn, result.run_id) if hasattr(repository, "get_run") else None
        counts = run.counts if run else None
        if counts is not None:
            assert counts["stranded_exported"] == 1
    finally:
        conn.close()


def test_a_dry_run_cycle_never_retries_stranded_exports(tmp_path):
    camp = _campaign()
    conn = _db(tmp_path, camp)
    try:
        _strand(conn, _lead("l1"), "camp-03")
        writer = InMemorySheetWriter()

        result = run_outreach_cycle(conn, {"camp-03": camp}, _EmptyContentStore(), writer, _RETRY, dry_run=True)

        assert result.stranded_retried == 0
        assert writer.rows == {}
    finally:
        conn.close()
