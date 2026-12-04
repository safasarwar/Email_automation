"""2026-10-27: an unresolved manual-review entry (CLAUDE.md §28,
leadgen/quarantine/review_queue.py) makes a lead ineligible for outreach
selection and export on every route - first selection, waiting-match
reuse, the stranded-export retry and the final export check. Resolving
the entry through review_queue.resolve() restores eligibility only when
every other gate still passes.

Regression fixture: the real production lead National Psoriasis Foundation
(lead_id 2923a19de465459c856e87ba4a5c9337), recreated in a temporary
database - the production record and its exports are never touched.
InMemorySheetWriter only; no network."""

from __future__ import annotations

from leadgen.campaigns.outreach_selection import select_outreach_campaign
from leadgen.export.final_validation import validate_for_export
from leadgen.export.google_sheets import InMemorySheetWriter, export_lead
from leadgen.pipeline import retry_stranded_exports, run_outreach_cycle
from leadgen.quarantine.review_queue import list_open, quarantine_lead, resolve
from leadgen.storage import repository
from leadgen.storage.models import ExportRecord
from tests.test_daily_lead_supply import _full_lead
from tests.test_deficit_aware_campaign_selection import _db
from tests.test_export_recovery import _Store, _add, _pc, _two_campaigns

NPF_LEAD_ID = "2923a19de465459c856e87ba4a5c9337"
NPF_REASON = ("patient-advocacy nonprofit; 'CBD & Wellness' is only the contact-discovery source's label - "
              "score 100 is not evidence of packaging fit")


def _npf(**overrides):
    lead = _full_lead(NPF_LEAD_ID)
    lead.company_name, lead.company_domain, lead.job_title = "national psoriasis foundation", "psoriasis.org", "President and CEO"
    for key, value in overrides.items():
        setattr(lead, key, value)
    return lead


def _setup(tmp_path, *, lead=None, review=True):
    campaigns = _two_campaigns()
    conn = _db(tmp_path, campaigns)
    lead = lead or _npf()
    repository.insert_lead(conn, lead)
    if review:
        quarantine_lead(conn, lead, reason_category="suspicious_data", details=NPF_REASON)
    return conn, campaigns, {c.campaign_id: c for c in campaigns}


def _cycle(conn, by_id, writer):
    return run_outreach_cycle(conn, by_id, _Store(), writer, _pc().retry, pipeline_version=1,
                              dry_run=False, pipeline_config=_pc(), exclude_lead_ids=set())


def _rows(conn, lead_id):
    return conn.execute("SELECT COUNT(*) FROM campaign_assignments WHERE lead_id = ?", (lead_id,)).fetchone()[0]


def test_a_lead_under_review_is_never_selected(tmp_path):
    conn, _, by_id = _setup(tmp_path)
    try:
        _add(conn, NPF_LEAD_ID, "camp-02", "assigned")
        before = _rows(conn, NPF_LEAD_ID)
        lead = repository.get_lead(conn, NPF_LEAD_ID)

        assert select_outreach_campaign(conn, lead, by_id) is None
        assert _rows(conn, NPF_LEAD_ID) == before  # no state changed
    finally:
        conn.close()


def test_a_lead_under_review_is_not_exported_through_a_waiting_match(tmp_path):
    conn, _, by_id = _setup(tmp_path)
    try:
        _add(conn, NPF_LEAD_ID, "camp-02", "retained_for_future")
        _add(conn, NPF_LEAD_ID, "camp-03", "retained_for_future")
        writer = InMemorySheetWriter()
        result = _cycle(conn, by_id, writer)

        assert result.exported == 0 and result.no_eligible_match == 1 and not writer.rows
        for cid in ("camp-02", "camp-03"):  # either campaign - still waiting, untouched
            assert repository.get_current_assignment(conn, NPF_LEAD_ID, cid).assignment_status == "retained_for_future"
    finally:
        conn.close()


def _strand(conn, lead_id, campaign_id):
    for status in ("assigned", "campaign_prepared", "export_failed"):
        _add(conn, lead_id, campaign_id, status)
    repository.insert_export_record(conn, ExportRecord(
        export_id=f"exp-{lead_id}", lead_id=lead_id, campaign_id=campaign_id,
        export_key=f"{campaign_id}:{lead_id}", status="export_failed", attempt_count=1,
        last_error="gave up after 5 attempt(s): TransportError: Failed to resolve 'oauth2.googleapis.com'"))


def test_a_failed_export_retry_cannot_bypass_the_review(tmp_path):
    conn, _, by_id = _setup(tmp_path)
    try:
        _strand(conn, NPF_LEAD_ID, "camp-02")
        writer = InMemorySheetWriter()

        assert retry_stranded_exports(conn, by_id, writer, _pc().retry, run_id="r1") == (0, 0, 0)
        assert not writer.rows
        # held, not consumed: still export_failed with the same attempt count
        assert repository.get_current_assignment(conn, NPF_LEAD_ID, "camp-02").assignment_status == "export_failed"
        assert repository.get_export_record_by_key(conn, f"camp-02:{NPF_LEAD_ID}").attempt_count == 1
        assert _cycle(conn, by_id, writer).stranded_retried == 0 and not writer.rows
    finally:
        conn.close()


def test_the_final_export_check_rejects_a_lead_under_review_on_any_route(tmp_path):
    conn, campaigns, by_id = _setup(tmp_path)
    try:
        _add(conn, NPF_LEAD_ID, "camp-03", "assigned")
        lead = repository.get_lead(conn, NPF_LEAD_ID)
        assignment = repository.get_current_assignment(conn, NPF_LEAD_ID, "camp-03")
        writer = InMemorySheetWriter()

        # a direct call that skipped selection entirely
        outcome = export_lead(conn, lead, by_id["camp-03"], assignment, writer, _pc().retry, run_id="r1")

        assert outcome.assignment_status == "export_blocked" and not writer.rows
        err = conn.execute("SELECT message FROM processing_errors WHERE stage = 'export'").fetchone()
        assert err["message"] == "under_manual_review"
        assert validate_for_export(lead, by_id["camp-03"], assignment, under_manual_review=True) == \
            (False, "under_manual_review")
    finally:
        conn.close()


def test_resolving_the_review_restores_eligibility(tmp_path):
    conn, _, by_id = _setup(tmp_path)
    try:
        _add(conn, NPF_LEAD_ID, "camp-02", "retained_for_future")
        writer = InMemorySheetWriter()
        assert _cycle(conn, by_id, writer).exported == 0

        (entry,) = list_open(conn)
        resolve(conn, entry.id, note="human review: confirmed packaging buyer")
        assert not repository.has_open_quarantine_entry(conn, NPF_LEAD_ID)

        assert _cycle(conn, by_id, writer).exported == 1
        assert repository.get_current_assignment(conn, NPF_LEAD_ID, "camp-02").assignment_status == "exported"
    finally:
        conn.close()


def test_resolving_the_review_does_not_bypass_any_other_gate(tmp_path):
    conn, _, by_id = _setup(tmp_path, lead=_npf(email_verification_status="risky"))
    try:
        _add(conn, NPF_LEAD_ID, "camp-02", "retained_for_future")
        (entry,) = list_open(conn)
        resolve(conn, entry.id, note="fit confirmed")
        writer = InMemorySheetWriter()

        assert _cycle(conn, by_id, writer).exported == 0 and not writer.rows  # still unverified
    finally:
        conn.close()


def test_a_resolved_or_unrelated_review_entry_does_not_block(tmp_path):
    conn, _, by_id = _setup(tmp_path, review=False)
    try:
        other = _full_lead("other")
        repository.insert_lead(conn, other)
        quarantine_lead(conn, other, reason_category="suspicious_data", details="unrelated")
        _add(conn, NPF_LEAD_ID, "camp-02", "retained_for_future")
        _strand(conn, "other", "camp-03")
        writer = InMemorySheetWriter()
        result = _cycle(conn, by_id, writer)

        assert result.exported == 1 and result.stranded_retried == 0
        assert list(writer.rows) == [("SHEET_camp-02", "Leads")]
    finally:
        conn.close()


def test_leads_without_review_entries_behave_exactly_as_before(tmp_path):
    conn, _, by_id = _setup(tmp_path, review=False)
    try:
        _add(conn, NPF_LEAD_ID, "camp-02", "retained_for_future")
        repository.insert_lead(conn, _full_lead("l2"))
        _strand(conn, "l2", "camp-03")
        writer = InMemorySheetWriter()
        result = _cycle(conn, by_id, writer)

        assert (result.stranded_exported, result.exported) == (1, 1)
        assert {k: len(v) for k, v in writer.rows.items()} == {("SHEET_camp-02", "Leads"): 1, ("SHEET_camp-03", "Leads"): 1}
    finally:
        conn.close()
