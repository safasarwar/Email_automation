"""2026-11-02 interrupted daily run: the machine crashed mid-run (unclean
reboot), the end-of-run summary was never written, the lock file stayed, and
the run row had already been marked 'interrupted' by its own outreach step
(run_log.finalize_interrupted_runs). Also: the supply report counted leads
under manual review as "waiting". Local SQLite / fakes only - no subprocess,
no network, no Sheets, no paid call."""

from __future__ import annotations

import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone

import pytest

from leadgen.common.ids import now_iso
from leadgen.common.run_lock import RunLock, RunLockHeld
from leadgen.export.google_sheets import InMemorySheetWriter
from leadgen.observability.run_log import finalize_interrupted_runs, start_run
from leadgen.observability.supply_report import build_supply_report
from leadgen.pipeline import retry_stranded_exports, run_outreach_cycle
from leadgen.quarantine.review_queue import quarantine_lead
from leadgen.storage import repository
from leadgen.storage.models import ExportRecord
from tests.test_daily_lead_supply import _Recorder, _args, _load, _no_hunter
from tests.test_deficit_aware_campaign_selection import _db, _lead
from tests.test_export_recovery import _Store, _add, _pc, _two_campaigns
from tests.test_stranded_export_retry import _RETRY, _campaign, _strand
from tests.test_stranded_export_retry import _db as _db_one
from tests.test_stranded_export_retry import _lead as _verified_lead

DEAD_PID = 999_999_999  # never a running process


@pytest.fixture
def daily():
    return _load("run_daily_lead_supply")


def _daily_row(conn):
    row = conn.execute("SELECT * FROM runs WHERE counts_json LIKE '%\"cycle_type\": \"daily_lead_supply\"%'").fetchone()
    return row, json.loads(row["counts_json"])


# --- lock -----------------------------------------------------------------------------------

def test_a_crashed_runs_lock_is_reclaimed_by_the_normal_acquire(tmp_path):
    path = tmp_path / "daily_lead_supply.lock"
    path.write_text(f"{DEAD_PID}:{time.time() - 13 * 3600}", encoding="utf-8")  # today's shape: dead PID, 13h old
    lock = RunLock(path)
    lock.acquire()
    assert path.read_text(encoding="utf-8").startswith(f"{os.getpid()}:")
    lock.release()
    assert not path.exists()


def test_a_live_runs_lock_is_never_taken_over(tmp_path):
    path = tmp_path / "daily_lead_supply.lock"
    path.write_text(f"{os.getpid()}:{time.time()}", encoding="utf-8")
    with pytest.raises(RunLockHeld):
        RunLock(path).acquire()
    assert path.read_text(encoding="utf-8").startswith(f"{os.getpid()}:")  # untouched


# --- a child step never finalizes its live parent ---------------------------------------

def _running(conn, owner_pid=None, started_at=None):
    run = start_run(conn, pipeline_version=1, config_version=1, dry_run=False)
    if owner_pid is not None:
        run.counts = {"cycle_type": "daily_lead_supply", "owner_pid": owner_pid}
    repository.update_run(conn, run)
    if started_at:
        with conn:
            conn.execute("UPDATE runs SET started_at = ? WHERE run_id = ?", (started_at, run.run_id))
    return run.run_id


def test_finalize_skips_a_run_whose_owner_process_is_alive(tmp_path):
    conn = _db(tmp_path, _two_campaigns())
    try:
        live = _running(conn, owner_pid=os.getpid())
        dead = _running(conn, owner_pid=DEAD_PID)
        legacy = _running(conn)
        old = _running(conn, owner_pid=os.getpid(),
                       started_at=(datetime.now(timezone.utc) - timedelta(hours=7)).isoformat())
        assert set(finalize_interrupted_runs(conn)) == {dead, legacy, old}
        status = {r["run_id"]: r["status"] for r in conn.execute("SELECT run_id, status FROM runs")}
        assert status[live] == "running" and status[dead] == status[legacy] == status[old] == "interrupted"
    finally:
        conn.close()


# --- the daily run records itself from the start and always finalizes -------------------

def test_the_run_row_exists_and_checkpoints_while_steps_run(tmp_path, daily, monkeypatch):
    _no_hunter(monkeypatch, daily)
    campaigns = _two_campaigns()
    conn = _db(tmp_path, campaigns)
    seen = {}
    try:
        recorder = _Recorder(daily, conn, sourcing_progress=False)

        def watching(name, argv):
            if name == "outreach_cycle":
                # what a crash at this moment would leave behind
                row, counts = _daily_row(conn)
                seen.update(status=row["status"], steps=[s["name"] for s in counts["steps"]],
                            finalized=counts["finalization_completed"], attempts=daily.attempts_today(conn),
                            survives_child_finalize=finalize_interrupted_runs(conn) == [])
            return recorder(name, argv)

        daily.run_daily(conn, campaigns=campaigns, pipeline_config=_pc(), cost_policy=None, args=_args(),
                        step_runner=watching)
        assert seen["status"] == "running" and seen["finalized"] is False
        assert seen["steps"] == ["hunter_quota_refresh", "recover_existing_leads", "reverify_stuck_leads"]
        assert seen["attempts"] == 1  # a crashed attempt still counts against --max-daily-attempts
        assert seen["survives_child_finalize"]  # the outreach step's startup cleanup leaves it alone
        row, counts = _daily_row(conn)
        assert row["status"] == "completed" and counts["finalization_completed"] is True and row["ended_at"]
    finally:
        conn.close()


def test_finalization_after_exports_records_per_campaign_counts(tmp_path, daily, monkeypatch):
    _no_hunter(monkeypatch, daily)
    campaigns = _two_campaigns()
    conn = _db(tmp_path, campaigns)
    try:
        recorder = _Recorder(daily, conn, sourcing_progress=False)

        def exporting(name, argv):
            if name == "outreach_cycle":
                for i in range(3):
                    repository.insert_lead(conn, _lead(f"x{i}"))
                    _add(conn, f"x{i}", "camp-02", "retained_for_future")
                run_outreach_cycle(conn, {c.campaign_id: c for c in campaigns}, _Store(), InMemorySheetWriter(),
                                   _pc().retry)
            return recorder(name, argv)

        summary = daily.run_daily(conn, campaigns=campaigns, pipeline_config=_pc(), cost_policy=None,
                                  args=_args(), step_runner=exporting)
        assert summary["exports_this_run_by_campaign"] == {"camp-02": 3}
        assert summary["exports_this_run_total"] == 3
        assert summary["export_failed_this_run"] == {} and summary["export_blocked_this_run"] == {}
        _, counts = _daily_row(conn)
        assert counts["exports_this_run_by_campaign"] == {"camp-02": 3} and counts["finalization_completed"]
    finally:
        conn.close()


def test_a_failure_mid_run_is_recorded_and_raised_never_silent(tmp_path, daily, monkeypatch):
    _no_hunter(monkeypatch, daily)
    campaigns = _two_campaigns()
    conn = _db(tmp_path, campaigns)
    try:
        recorder = _Recorder(daily, conn, sourcing_progress=False)

        def crashing(name, argv):
            if name == "sourcing_pass":
                raise RuntimeError("simulated crash in sourcing")
            return recorder(name, argv)

        with pytest.raises(RuntimeError):
            daily.run_daily(conn, campaigns=campaigns, pipeline_config=_pc(), cost_policy=None, args=_args(),
                            step_runner=crashing)
        row, counts = _daily_row(conn)
        assert row["status"] == "failed" and row["ended_at"]
        assert counts["failure"]["error_type"] == "RuntimeError"
        assert counts["failure"]["after_step"] == "reconcile_apify_costs"
        assert "outreach_cycle" in [s["name"] for s in counts["steps"]]  # completed work is kept
        assert not daily.already_ran_today(conn)  # a failed run never ends the day
    finally:
        conn.close()


def test_main_releases_the_lock_when_the_run_or_closing_fails(tmp_path, daily, monkeypatch):
    import leadgen.campaigns.validate as validate
    import leadgen.storage.db as db

    campaigns = _two_campaigns()
    lock_path = tmp_path / "locks" / "daily_lead_supply.lock"
    monkeypatch.setattr(daily, "LOCK_PATH", lock_path)
    monkeypatch.setattr(validate, "run_startup_validation", lambda *a, **k: None)
    monkeypatch.setattr(daily, "wait_for_network", lambda **k: [])
    monkeypatch.setattr(sys, "argv", ["run_daily_lead_supply.py"])

    class _Closing:
        def __init__(self, conn):
            self._conn = conn

        def __getattr__(self, name):
            return getattr(self._conn, name)

        def close(self):
            self._conn.close()
            raise OSError("simulated close failure")

    real_db = _db(tmp_path, campaigns)
    monkeypatch.setattr(db, "connect", lambda path: _Closing(real_db))
    monkeypatch.setattr(db, "init_db", lambda conn: None)

    def boom(*a, **k):
        assert lock_path.exists()  # held while the run works
        raise RuntimeError("simulated crash")

    monkeypatch.setattr(daily, "run_daily", boom)
    with pytest.raises((RuntimeError, OSError)):
        daily.main()
    assert not lock_path.exists()


# --- exports after an interruption ------------------------------------------------------

class _DedupWriter(InMemorySheetWriter):
    """The real adapter's contract (google_sheets_gspread): an export_id
    already in the tab is never appended again."""

    def append_row(self, *, sheet_id, tab, headers, row):
        existing = self.rows.get((sheet_id, tab), [])
        for i, r in enumerate(existing):
            if r.get("export_id") == row.get("export_id"):
                return f"{sheet_id}:{tab}:row{i + 2}"
        return super().append_row(sheet_id=sheet_id, tab=tab, headers=headers, row=row)


def test_a_write_that_landed_before_a_crash_is_recognised_not_repeated(tmp_path):
    camp = _campaign()
    conn = _db_one(tmp_path, camp)
    try:
        _strand(conn, _verified_lead("l1"), "camp-03", assignment_status="campaign_prepared",
                record_status="export_pending", attempts=1)
        writer = _DedupWriter()
        # Google committed the row; the process died before export_records was updated
        writer.rows[("SHEET_camp-03", "Leads")] = [{"export_id": "exp-l1", "lead_id": "l1"}]

        assert retry_stranded_exports(conn, {"camp-03": camp}, writer, _RETRY, run_id="r2")[1] == 1
        assert len(writer.rows[("SHEET_camp-03", "Leads")]) == 1  # recognised, not appended again
        assert repository.get_export_record_by_key(conn, "camp-03:l1").status == "exported"
        assert retry_stranded_exports(conn, {"camp-03": camp}, writer, _RETRY, run_id="r3") == (0, 0, 0)
    finally:
        conn.close()


def test_a_second_daily_cycle_neither_re_exports_nor_inflates_the_daily_count(tmp_path):
    from leadgen.campaigns.target_tracking import compute_all_campaign_target_statuses

    campaigns = _two_campaigns()
    conn = _db(tmp_path, campaigns)
    try:
        for i in range(2):
            repository.insert_lead(conn, _lead(f"d{i}"))
            _add(conn, f"d{i}", "camp-02", "retained_for_future")
        writer = InMemorySheetWriter()
        by_id = {c.campaign_id: c for c in campaigns}
        run_outreach_cycle(conn, by_id, _Store(), writer, _pc().retry)
        before = compute_all_campaign_target_statuses(conn, campaigns, _pc())["camp-02"].daily_exported
        run_outreach_cycle(conn, by_id, _Store(), writer, _pc().retry)  # the retry
        after = compute_all_campaign_target_statuses(conn, campaigns, _pc())["camp-02"].daily_exported
        assert before == after == 2
        assert len(writer.rows[("SHEET_camp-02", "Leads")]) == 2
        assert conn.execute("SELECT COUNT(*) FROM export_records WHERE status = 'exported'").fetchone()[0] == 2
    finally:
        conn.close()


# --- start-of-day counts match what export selection will actually take -----------------

def test_review_held_leads_are_not_counted_as_waiting_or_inventory(tmp_path):
    campaigns = _two_campaigns()
    conn = _db(tmp_path, campaigns)
    try:
        for i in range(3):
            repository.insert_lead(conn, _lead(f"h{i}"))
            _add(conn, f"h{i}", "camp-02", "assigned")
        for i in range(2):
            quarantine_lead(conn, repository.get_lead(conn, f"h{i}"), reason_category="ambiguous_assignment")
        report = build_supply_report(conn, campaigns, _pc(), run_started_at=now_iso())
        waiting = {s.campaign_id: s.waiting_eligible for s in report.campaigns}
        assert waiting["camp-02"] == 1  # only the un-held lead
        inventory = repository.count_exportable_current_assignments_for_campaign(
            conn, "camp-02", ["assigned", "retained_for_future"], 30)
        assert inventory == 1
    finally:
        conn.close()


def test_startup_waiting_count_equals_what_the_outreach_cycle_exports(tmp_path):
    campaigns = _two_campaigns()
    conn = _db(tmp_path, campaigns)
    try:
        cases = {
            "ok1": {}, "ok2": {},
            "held": {}, "suppressed": {"suppressed": True},
            "unverified": {"email_verification_status": "unknown"},
            "stale": {"email_verified_at": (datetime.now(timezone.utc) - timedelta(days=40)).isoformat()},
        }
        for lead_id, over in cases.items():
            lead = _lead(lead_id)
            for k, v in over.items():
                setattr(lead, k, v)
            repository.insert_lead(conn, lead)
            _add(conn, lead_id, "camp-02", "assigned")
        quarantine_lead(conn, repository.get_lead(conn, "held"), reason_category="ambiguous_assignment")
        repository.insert_export_record(conn, ExportRecord(
            export_id="e-x", lead_id="ok2", campaign_id="camp-03", export_key="camp-03:ok2", status="export_pending"))

        report = build_supply_report(conn, campaigns, _pc(), run_started_at=now_iso())
        predicted = {s.campaign_id: s.waiting_eligible for s in report.campaigns}["camp-02"]
        writer = InMemorySheetWriter()
        result = run_outreach_cycle(conn, {c.campaign_id: c for c in campaigns}, _Store(), writer, _pc().retry,
                                    pipeline_config=_pc())
        exported = len(writer.rows.get(("SHEET_camp-02", "Leads"), []))
        # 2026-11-16: ok2 already has a (pending) export to camp-03, so the
        # global cross-campaign restriction keeps it out of camp-02 - and the
        # startup count says so too.
        assert predicted == exported == 1, (predicted, exported, result)
    finally:
        conn.close()
