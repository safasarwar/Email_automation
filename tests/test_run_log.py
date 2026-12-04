"""Real tests for leadgen/observability/run_log.py's
find_duplicate_exports_for_run() (2026-09-11) — the fix for a real
diagnostic-reporting defect: a prior real smoke-test script (scripts/
run_real_hunter_smoke_test_20260911.py) queried the ENTIRE leads table for
its "duplicate export" check, so it reported unrelated historical
multi-campaign exports from earlier real tests as if they were findings
from that specific run. This function scopes correctly to one run_id via
repository.list_campaign_assignments_for_run() — these tests are the
regression guard for that fix (CLAUDE.md §13/§24: add a regression test
before considering the fix complete).
"""

from __future__ import annotations

from leadgen.campaigns.schema import Campaign, ICPRules, TemplateIds
from leadgen.common.ids import now_iso
from leadgen.observability.run_log import RunCounters, finalize_interrupted_runs, find_duplicate_exports_for_run, finish_run, start_run
from leadgen.storage import repository
from leadgen.storage.db import connect, init_db
from leadgen.storage.models import CampaignAssignment, Lead


def _campaign(campaign_id: str) -> Campaign:
    return Campaign(
        campaign_id=campaign_id, campaign_name=campaign_id, domain=f"{campaign_id}.example.com",
        google_sheet_id=f"SHEET_{campaign_id}", sheet_tab="Leads", priority=10, active=True, config_version=1,
        mailboxes=[f"a@{campaign_id}.example.com"],
        icp_rules=ICPRules(industry_in=["Cosmetics & Beauty"], geography_in=["United States"]),
        minimum_score=60, exclusions=[], template_ids=TemplateIds(),
    )


def _seed(conn, *, lead_ids: list[str], campaign_ids: list[str]) -> None:
    repository.sync_campaigns(conn, [_campaign(cid) for cid in campaign_ids])
    for lead_id in lead_ids:
        repository.insert_lead(conn, Lead(lead_id=lead_id, status="assigned", created_at=now_iso(), updated_at=now_iso()))


def _assignment(lead_id, campaign_id, status, run_id):
    return CampaignAssignment(
        lead_id=lead_id, campaign_id=campaign_id, assignment_status=status,
        run_id=run_id, created_at=now_iso(),
    )


def test_no_duplicates_in_the_current_run_returns_empty_dict(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        _seed(conn, lead_ids=["lead-1"], campaign_ids=["camp-a"])
        repository.insert_campaign_assignment(conn, _assignment("lead-1", "camp-a", "exported", "run-current"))

        result = find_duplicate_exports_for_run(conn, "run-current")

        assert result == {}
    finally:
        conn.close()


def test_multi_campaign_export_within_the_same_run_is_detected(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        _seed(conn, lead_ids=["lead-1"], campaign_ids=["camp-a", "camp-b"])
        repository.insert_campaign_assignment(conn, _assignment("lead-1", "camp-a", "exported", "run-current"))
        repository.insert_campaign_assignment(conn, _assignment("lead-1", "camp-b", "exported", "run-current"))

        result = find_duplicate_exports_for_run(conn, "run-current")

        assert result == {"lead-1": ["camp-a", "camp-b"]}
    finally:
        conn.close()


def test_historical_multi_campaign_exports_from_a_DIFFERENT_run_are_never_included(tmp_path):
    """The exact regression this fix addresses: a lead exported to multiple
    campaigns in an EARLIER, unrelated run must never contaminate the
    current run's diagnostic - only rows carrying the CURRENT run_id count."""
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        campaign_ids = ["camp-01", "camp-02", "camp-03", "camp-04"]
        _seed(conn, lead_ids=["lead-historical", "lead-new"], campaign_ids=campaign_ids + ["camp-a"])

        # Historical: a different run, long before "run-current", exported
        # this same lead to 4 campaigns - a real, legitimate PAST result.
        for campaign_id in campaign_ids:
            repository.insert_campaign_assignment(conn, _assignment("lead-historical", campaign_id, "exported", "run-old-2026-09-04"))

        # The CURRENT run exported nothing at all for this lead.
        repository.insert_campaign_assignment(conn, _assignment("lead-new", "camp-a", "assigned", "run-current"))

        result = find_duplicate_exports_for_run(conn, "run-current")

        assert result == {}  # the historical lead must NOT appear here
    finally:
        conn.close()


def test_non_exported_statuses_are_never_counted_as_duplicate_exports(tmp_path):
    """retained_for_future / rejected / export_blocked rows for the same
    lead+run must not be mistaken for actual duplicate EXPORTS."""
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        _seed(conn, lead_ids=["lead-1"], campaign_ids=["camp-a", "camp-b", "camp-c"])
        repository.insert_campaign_assignment(conn, _assignment("lead-1", "camp-a", "exported", "run-current"))
        repository.insert_campaign_assignment(conn, _assignment("lead-1", "camp-b", "retained_for_future", "run-current"))
        repository.insert_campaign_assignment(conn, _assignment("lead-1", "camp-c", "export_blocked", "run-current"))

        result = find_duplicate_exports_for_run(conn, "run-current")

        assert result == {}
    finally:
        conn.close()


def test_a_run_with_no_assignments_at_all_returns_empty_dict(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        result = find_duplicate_exports_for_run(conn, "run-that-never-happened")
        assert result == {}
    finally:
        conn.close()


# --- finalize_interrupted_runs (2026-09-21 "interrupted production run" fix) -
#
# A real bounded geographic-sourcing run crashed with an uncaught provider
# exception, leaving its `runs` row stuck at status="running" forever -
# indistinguishable from a run genuinely still in progress. These tests
# cover finalize_interrupted_runs() (the startup-sweep safety net) and
# run_pipeline()'s own try/except (the immediate, in-process fix) —
# see tests/test_pipeline.py for the latter.


def _insert_running_run(conn, run_id: str, *, started_at: str | None = None) -> None:
    from leadgen.storage.models import Run
    repository.insert_run(conn, Run(
        run_id=run_id, started_at=started_at or now_iso(), status="running",
        pipeline_version=1, config_version=1, dry_run=False,
    ))


def test_finalize_interrupted_runs_marks_stuck_running_rows_as_interrupted(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        _insert_running_run(conn, "stuck-run-1")

        finalized = finalize_interrupted_runs(conn)

        assert finalized == ["stuck-run-1"]
        row = repository.get_run(conn, "stuck-run-1")
        assert row.status == "interrupted"
        assert row.ended_at is not None
    finally:
        conn.close()


def test_finalize_interrupted_runs_preserves_started_at_and_other_fields(tmp_path):
    """CLAUDE.md §17: never delete historical processing information -
    finalizing must only ever touch status/ended_at."""
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        _insert_running_run(conn, "stuck-run-2", started_at="2026-09-06T20:57:37.409208+00:00")

        finalize_interrupted_runs(conn)

        row = repository.get_run(conn, "stuck-run-2")
        assert row.started_at == "2026-09-06T20:57:37.409208+00:00"
        assert row.pipeline_version == 1
    finally:
        conn.close()


def test_finalize_interrupted_runs_does_not_touch_completed_runs(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        run = start_run(conn, pipeline_version=1, config_version=1, dry_run=False)
        finish_run(conn, run, status="completed", counters=RunCounters(discovered=3))

        finalized = finalize_interrupted_runs(conn)

        assert finalized == []
        row = repository.get_run(conn, run.run_id)
        assert row.status == "completed"
    finally:
        conn.close()


def test_finalize_interrupted_runs_is_idempotent(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        _insert_running_run(conn, "stuck-run-3")

        first = finalize_interrupted_runs(conn)
        second = finalize_interrupted_runs(conn)

        assert first == ["stuck-run-3"]
        assert second == []  # already interrupted - not re-finalized/re-touched
    finally:
        conn.close()


def test_finalize_interrupted_runs_handles_multiple_stuck_runs(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        _insert_running_run(conn, "stuck-a")
        _insert_running_run(conn, "stuck-b")
        run = start_run(conn, pipeline_version=1, config_version=1, dry_run=False)
        finish_run(conn, run, status="completed", counters=RunCounters())

        finalized = finalize_interrupted_runs(conn)

        assert set(finalized) == {"stuck-a", "stuck-b"}
        assert repository.get_run(conn, run.run_id).status == "completed"
    finally:
        conn.close()


def test_finalize_interrupted_runs_returns_empty_list_when_nothing_stuck(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        assert finalize_interrupted_runs(conn) == []
    finally:
        conn.close()
