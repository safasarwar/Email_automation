"""2026-10-23 scripts/run_daily_lead_supply.py - the ONE ordered daily job:
step order, one outreach cycle per daily run, bounded/adaptive sourcing
passes, the same-day guard, and the per-campaign supply report. Fake step
runner / local SQLite only - no subprocess, no network, no paid call."""

from __future__ import annotations

import argparse
import importlib.util
import sys
from pathlib import Path

import pytest

from leadgen.common.ids import now_iso
from leadgen.export.google_sheets import InMemorySheetWriter
from leadgen.observability.supply_report import build_supply_report
from leadgen.pipeline import run_outreach_cycle
from leadgen.storage import repository
from leadgen.storage.models import ExportRecord
from tests.test_deficit_aware_campaign_selection import _campaign, _db, _lead
from tests.test_export_recovery import _Store, _add, _pc, _two_campaigns

REPO_ROOT = Path(__file__).resolve().parents[1]


def _load(name):
    spec = importlib.util.spec_from_file_location(f"_{name}_under_test", REPO_ROOT / "scripts" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses resolve annotations through sys.modules
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def daily():
    return _load("run_daily_lead_supply")


def _args(**over):
    d = dict(max_sourcing_passes=3, units_per_pass=8, locations_per_pass=4, recovery_max_leads=50,
             reverify_max_leads=40, reverify_since="2026-08-01", force_same_day=False,
             reconcile=lambda conn, cost_policy, apply=True: (None, "test - no Apify access"))
    d.update(over)
    return argparse.Namespace(**d)


class _Recorder:
    """Fake step runner: records every step; optionally simulates a sourcing
    pass making real progress (a completed paid call + a discovered lead)."""

    def __init__(self, daily, conn, *, sourcing_progress=True):
        self.daily, self.conn, self.progress = daily, conn, sourcing_progress
        self.calls: list[tuple[str, list[str]]] = []

    def __call__(self, name, argv):
        self.calls.append((name, argv))
        if name == "sourcing_pass" and self.progress:
            self.conn.execute(
                "INSERT INTO apify_paid_budget_calls (account_label, workflow_name, actor_id, status, "
                "estimated_cost_usd, created_at) VALUES ('apify_3', 'w', 'a', 'completed', 0.05, ?)", (now_iso(),))
            self.conn.commit()
        started = now_iso()
        return self.daily.StepResult(name, 0, started, now_iso())


def _no_hunter(monkeypatch, daily):
    monkeypatch.setattr(daily, "refresh_hunter_quota", lambda conn, cost_policy: "skipped (test)")


def test_steps_run_in_the_required_order_with_one_outreach_cycle(tmp_path, daily, monkeypatch):
    _no_hunter(monkeypatch, daily)
    campaigns = _two_campaigns()
    conn = _db(tmp_path, campaigns)
    try:
        recorder = _Recorder(daily, conn, sourcing_progress=False)
        summary = daily.run_daily(conn, campaigns=campaigns, pipeline_config=_pc(), cost_policy=None,
                                  args=_args(), step_runner=recorder)
        names = [n for n, _ in recorder.calls]
        assert names[:3] == ["recover_existing_leads", "reverify_stuck_leads", "outreach_cycle"]
        assert names.count("outreach_cycle") == 1 and names[3:] == ["sourcing_pass", "website_inbox_supply"]
        argv = dict(recorder.calls)
        assert "--no-outreach" in argv["recover_existing_leads"]  # recovery never runs its own outreach cycle
        assert "--routable-only" in argv["reverify_stuck_leads"]
        exclude = argv["outreach_cycle"][argv["outreach_cycle"].index("--exclude-leads-exported-since") + 1]
        daily_started = conn.execute(
            "SELECT started_at FROM runs WHERE counts_json LIKE '%daily_lead_supply%'").fetchone()["started_at"]
        # one campaign per lead per DAY: everything exported since 00:00 UTC
        # today is excluded, even by an outreach cycle that ran before this job
        assert exclude == daily.start_of_utc_day(daily_started) and exclude.endswith("T00:00:00+00:00")
        assert summary["steps"][0]["name"] == "hunter_quota_refresh"
        assert summary["emails_sent"] == 0
    finally:
        conn.close()


def test_the_website_inbox_step_runs_from_the_daily_job_and_can_be_skipped(tmp_path, daily, monkeypatch):
    """2026-11-07: the camp-05..08 business-inbox step runs after the sourcing
    passes, under the daily job's own lock (--from-daily-job); a flag skips it."""
    _no_hunter(monkeypatch, daily)
    campaigns = _two_campaigns()
    conn = _db(tmp_path, campaigns)
    try:
        recorder = _Recorder(daily, conn, sourcing_progress=False)
        daily.run_daily(conn, campaigns=campaigns, pipeline_config=_pc(), cost_policy=None, args=_args(),
                        step_runner=recorder)
        argv = dict(recorder.calls)["website_inbox_supply"]
        assert argv[-2:] == ["--daily", "--from-daily-job"] and argv[-3].endswith("run_website_inbox_supply.py")
    finally:
        conn.close()
    conn = _db(tmp_path / "skip", campaigns) if (tmp_path / "skip").mkdir() is None else None
    try:
        recorder = _Recorder(daily, conn, sourcing_progress=False)
        daily.run_daily(conn, campaigns=campaigns, pipeline_config=_pc(), cost_policy=None,
                        args=_args(skip_website_inbox=True), step_runner=recorder)
        assert "website_inbox_supply" not in [n for n, _ in recorder.calls]
    finally:
        conn.close()


def test_sourcing_passes_are_bounded_even_while_progress_continues(tmp_path, daily, monkeypatch):
    _no_hunter(monkeypatch, daily)
    campaigns = _two_campaigns()
    conn = _db(tmp_path, campaigns)
    try:
        recorder = _Recorder(daily, conn, sourcing_progress=True)
        summary = daily.run_daily(conn, campaigns=campaigns, pipeline_config=_pc(), cost_policy=None,
                                  args=_args(max_sourcing_passes=2), step_runner=recorder)
        assert [n for n, _ in recorder.calls].count("sourcing_pass") == 2
        assert summary["sourcing_passes"][-1]["reason"].startswith("reached --max-sourcing-passes")
    finally:
        conn.close()


@pytest.mark.parametrize("outcome,passes,expected,reason_start", [
    (dict(real_paid_calls=3, discovered=5, budget_blocked=0, campaigns_with_deficit=2), 1, True, "deficits remain"),
    (dict(real_paid_calls=3, discovered=5, budget_blocked=0, campaigns_with_deficit=0), 1, False, "every campaign"),
    (dict(real_paid_calls=0, discovered=0, budget_blocked=0, campaigns_with_deficit=2), 1, False, "the last pass made no"),
    (dict(real_paid_calls=0, discovered=2, budget_blocked=9, campaigns_with_deficit=2), 1, False, "the paid-discovery budget"),
    (dict(real_paid_calls=3, discovered=5, budget_blocked=0, campaigns_with_deficit=2), 3, False, "reached"),
])
def test_should_run_another_pass_stops_safely(daily, outcome, passes, expected, reason_start):
    again, why = daily.should_run_another_pass(daily.PassOutcome(**outcome), passes, 3)
    assert again is expected and why.startswith(reason_start)


def test_a_completed_daily_run_blocks_a_second_one_the_same_day(tmp_path, daily, monkeypatch):
    _no_hunter(monkeypatch, daily)
    campaigns = _two_campaigns()
    conn = _db(tmp_path, campaigns)
    try:
        assert not daily.already_ran_today(conn)
        daily.run_daily(conn, campaigns=campaigns, pipeline_config=_pc(), cost_policy=None, args=_args(),
                        step_runner=_Recorder(daily, conn, sourcing_progress=False))
        assert daily.already_ran_today(conn)
    finally:
        conn.close()


def test_a_failed_step_is_recorded_and_the_run_continues(tmp_path, daily, monkeypatch):
    _no_hunter(monkeypatch, daily)
    campaigns = _two_campaigns()
    conn = _db(tmp_path, campaigns)
    try:
        recorder = _Recorder(daily, conn, sourcing_progress=False)

        def failing(name, argv):
            result = recorder(name, argv)
            if name == "reverify_stuck_leads":
                result.returncode = 2
            return result

        summary = daily.run_daily(conn, campaigns=campaigns, pipeline_config=_pc(), cost_policy=None,
                                  args=_args(), step_runner=failing)
        assert [n for n, _ in recorder.calls][2] == "outreach_cycle"  # later steps still ran
        status = conn.execute("SELECT status FROM runs WHERE counts_json LIKE '%daily_lead_supply%'").fetchone()
        assert status["status"] == "partial" and any(s.get("returncode") == 2 for s in summary["steps"])
    finally:
        conn.close()


# --- one campaign per lead per daily run ------------------------------------------


def test_outreach_skips_leads_already_exported_earlier_in_the_same_daily_run(tmp_path):
    campaigns = _two_campaigns()
    conn = _db(tmp_path, campaigns)
    try:
        repository.insert_lead(conn, _lead("l1"))
        _add(conn, "l1", "camp-03", "retained_for_future")
        writer = InMemorySheetWriter()
        result = run_outreach_cycle(conn, {c.campaign_id: c for c in campaigns}, _Store(), writer, _pc().retry,
                                    pipeline_version=1, dry_run=False, pipeline_config=_pc(),
                                    exclude_lead_ids={"l1"})
        assert result.leads_considered == 0 and not writer.rows
        assert repository.get_current_assignment(conn, "l1", "camp-03").assignment_status == "retained_for_future"
    finally:
        conn.close()


# 2026-10-27 real production finding: the daily exclusion was built BEFORE the
# stranded-export retries, so a lead a retry exported to camp-02 was then
# selected for camp-03 in the same daily run (National Psoriasis Foundation,
# Pet Food Express).


def _full_lead(lead_id):
    return _lead(lead_id, industry="A", country="United States", job_title="Owner",
                 first_name="A", last_name="B", company_name=f"Co {lead_id}", company_domain=f"{lead_id}.example")


def _stranded_plus_waiting(conn, lead_id, stranded_campaign, waiting_campaign):
    """A lead whose export to `stranded_campaign` failed earlier (export
    record + export_failed assignment) and which also has a waiting match."""
    repository.insert_lead(conn, _full_lead(lead_id))
    for status in ("assigned", "campaign_prepared", "export_failed"):
        _add(conn, lead_id, stranded_campaign, status)
    repository.insert_export_record(conn, ExportRecord(
        export_id=f"exp-{lead_id}", lead_id=lead_id, campaign_id=stranded_campaign,
        export_key=f"{stranded_campaign}:{lead_id}", status="export_failed", attempt_count=1,
        last_error="gave up after 5 attempt(s): TransportError: Failed to resolve 'oauth2.googleapis.com'"))
    _add(conn, lead_id, waiting_campaign, "retained_for_future")


def _daily_cycle(conn, campaigns, writer, exclude):
    return run_outreach_cycle(conn, {c.campaign_id: c for c in campaigns}, _Store(), writer, _pc().retry,
                              pipeline_version=1, dry_run=False, pipeline_config=_pc(), exclude_lead_ids=exclude)


def _sheet_rows(writer):
    return {key: len(rows) for key, rows in writer.rows.items()}


def test_a_lead_exported_by_a_retry_is_not_given_a_second_campaign_the_same_day(tmp_path):
    campaigns = _two_campaigns()
    conn = _db(tmp_path, campaigns)
    try:
        _stranded_plus_waiting(conn, "l1", "camp-02", "camp-03")
        writer = InMemorySheetWriter()
        # the daily job passes the exclusion ON, with nothing exported yet today
        result = _daily_cycle(conn, campaigns, writer, exclude=set())

        assert (result.stranded_retried, result.stranded_exported) == (1, 1)
        assert result.exported == 0 and result.leads_considered == 0
        assert _sheet_rows(writer) == {("SHEET_camp-02", "Leads"): 1}
        assert repository.get_current_assignment(conn, "l1", "camp-02").assignment_status == "exported"
        # the second match is kept for a later day, not used and not rejected
        assert repository.get_current_assignment(conn, "l1", "camp-03").assignment_status == "retained_for_future"
    finally:
        conn.close()


def test_leads_not_exported_by_a_retry_stay_eligible(tmp_path):
    campaigns = _two_campaigns()
    conn = _db(tmp_path, campaigns)
    try:
        _stranded_plus_waiting(conn, "l1", "camp-02", "camp-03")
        repository.insert_lead(conn, _full_lead("l2"))
        _add(conn, "l2", "camp-03", "retained_for_future")
        writer = InMemorySheetWriter()
        result = _daily_cycle(conn, campaigns, writer, exclude=set())

        assert result.stranded_exported == 1 and result.exported == 1
        assert repository.get_current_assignment(conn, "l2", "camp-03").assignment_status == "exported"
        assert repository.get_current_assignment(conn, "l1", "camp-03").assignment_status == "retained_for_future"
        assert _sheet_rows(writer) == {("SHEET_camp-02", "Leads"): 1, ("SHEET_camp-03", "Leads"): 1}
    finally:
        conn.close()


def test_a_lead_whose_retry_fails_again_is_still_not_sent_to_a_second_campaign(tmp_path):
    """2026-11-16 client rule: an export_failed record means the row MAY be in
    camp-02's sheet (a timed-out write can still land), so the lead's camp-03
    match is rejected rather than exported - never two campaigns."""
    campaigns = _two_campaigns()
    conn = _db(tmp_path, campaigns)
    try:
        _stranded_plus_waiting(conn, "l1", "camp-02", "camp-03")

        class _Camp02Down(InMemorySheetWriter):
            def append_row(self, *, sheet_id, **kwargs):
                if sheet_id == "SHEET_camp-02":
                    raise ConnectionError("simulated outage")
                return super().append_row(sheet_id=sheet_id, **kwargs)

        writer = _Camp02Down()
        result = _daily_cycle(conn, campaigns, writer, exclude=set())

        assert result.stranded_still_failed == 1 and result.exported == 0
        camp03 = repository.get_current_assignment(conn, "l1", "camp-03")
        assert camp03.assignment_status == "rejected"
        assert camp03.score_breakdown["cross_campaign_block"]["blocking_campaign_id"] == "camp-02"
    finally:
        conn.close()


def test_rerunning_the_daily_cycle_never_duplicates_a_completed_export(tmp_path):
    campaigns = _two_campaigns()
    conn = _db(tmp_path, campaigns)
    try:
        _stranded_plus_waiting(conn, "l1", "camp-02", "camp-03")
        writer = InMemorySheetWriter()
        _daily_cycle(conn, campaigns, writer, exclude=set())
        exported_today = {r[0] for r in conn.execute("SELECT lead_id FROM export_records WHERE status = 'exported'")}
        again = _daily_cycle(conn, campaigns, writer, exclude=exported_today)

        assert (again.stranded_retried, again.exported) == (0, 0)
        assert _sheet_rows(writer) == {("SHEET_camp-02", "Leads"): 1}
        assert conn.execute("SELECT COUNT(*) FROM export_records").fetchone()[0] == 1
    finally:
        conn.close()


def test_without_the_daily_exclusion_the_global_restriction_still_allows_one_campaign(tmp_path):
    """exclude_lead_ids=None (the option off): the retry is exported; the
    waiting camp-03 match is rejected by the 2026-11-16 global cross-campaign
    restriction (it no longer depends on the daily exclusion)."""
    campaigns = _two_campaigns()
    conn = _db(tmp_path, campaigns)
    try:
        _stranded_plus_waiting(conn, "l1", "camp-02", "camp-03")
        writer = InMemorySheetWriter()
        result = _daily_cycle(conn, campaigns, writer, exclude=None)

        assert result.stranded_exported == 1 and result.exported == 0 and result.leads_considered == 1
        assert _sheet_rows(writer) == {("SHEET_camp-02", "Leads"): 1}
        assert repository.get_current_assignment(conn, "l1", "camp-03").assignment_status == "rejected"
    finally:
        conn.close()


# --- per-campaign supply report -------------------------------------------------------


def _report(conn, campaigns, started):
    report = build_supply_report(conn, campaigns, _pc(), run_started_at=started)
    return report, {s.campaign_id: s for s in report.campaigns}


def test_waiting_leads_never_count_as_exported_or_met(tmp_path):
    campaigns = _two_campaigns()
    conn = _db(tmp_path, campaigns)
    try:
        started = now_iso()
        for i in range(8):  # more waiting matches than camp-02's whole daily target
            repository.insert_lead(conn, _lead(f"w{i}"))
            _add(conn, f"w{i}", "camp-02", "retained_for_future")
        _, by_id = _report(conn, campaigns, started)
        r = by_id["camp-02"]
        assert r.exported_today_confirmed == 0 and r.remaining_target_gap == r.target_today
        assert r.waiting_eligible == 8
        assert r.status == "gap_covered_by_waiting_leads_next_cycle"  # never "target_met" from waiting leads
        assert any("next outreach cycle" in a for a in r.next_actions)
        assert by_id["camp-03"].status == "no_new_supply" and by_id["camp-03"].detail
    finally:
        conn.close()


def test_a_lead_waiting_for_two_campaigns_is_reported_as_shared_not_double_counted(tmp_path):
    campaigns = _two_campaigns()
    conn = _db(tmp_path, campaigns)
    try:
        repository.insert_lead(conn, _lead("both"))
        _add(conn, "both", "camp-02", "retained_for_future")
        _add(conn, "both", "camp-03", "retained_for_future")
        report, by_id = _report(conn, campaigns, now_iso())
        assert by_id["camp-02"].waiting_eligible == 1 and by_id["camp-02"].waiting_shared_with_other_campaigns == 1
        assert by_id["camp-03"].waiting_shared_with_other_campaigns == 1
        assert report.distinct_waiting_leads == 1
    finally:
        conn.close()


def test_target_met_only_from_confirmed_sheet_exports(tmp_path):
    campaigns = _two_campaigns()
    conn = _db(tmp_path, campaigns)
    try:
        started = now_iso()
        writer = InMemorySheetWriter()
        target = _report(conn, campaigns, started)[1]["camp-02"].target_today
        for i in range(target):
            repository.insert_lead(conn, _lead(f"e{i}"))
            _add(conn, f"e{i}", "camp-02", "retained_for_future")
        run_outreach_cycle(conn, {c.campaign_id: c for c in campaigns}, _Store(), writer, _pc().retry,
                           pipeline_version=1, dry_run=False, pipeline_config=_pc())
        r = _report(conn, campaigns, started)[1]["camp-02"]
        assert r.exported_today_confirmed == target and r.remaining_target_gap == 0 and r.status == "target_met"

        # an export record WITHOUT a Sheets row reference is not a confirmed export
        conn.execute("UPDATE export_records SET sheet_row_ref = NULL WHERE export_key = ?", (f"camp-02:e0",))
        conn.commit()
        r = _report(conn, campaigns, started)[1]["camp-02"]
        assert r.exported_today_confirmed == target - 1 and r.status != "target_met"
    finally:
        conn.close()


# --- --skip-keyword-pass (manual flag) ----------------------------------------------


@pytest.mark.parametrize("skip,only,expected", [
    (False, False, "run"), (True, False, "skip"), (False, True, "run"), (True, True, "invalid"),
])
def test_skip_keyword_pass_flag_decision(skip, only, expected):
    module = _load("run_location_sourcing_cycle")
    assert module.keyword_pass_decision(argparse.Namespace(skip_keyword_pass=skip, keyword_pass_only=only)) == expected


def _live_lines(path):
    return [l for l in path.read_text(encoding="utf-8").splitlines() if l.strip() and not l.lstrip().upper().startswith("REM")]


def test_the_scheduled_command_runs_the_daily_job_not_the_two_separate_scripts():
    """Both existing scheduled tasks (07:00 outreach, 08:00 sourcing) run
    these .cmd files; each must now start ONLY the ordered daily job."""
    daily_cmd = _live_lines(REPO_ROOT / "scripts" / "run_daily_lead_supply.cmd")
    assert any("run_daily_lead_supply.py" in l for l in daily_cmd)
    for legacy in ("run_outreach_cycle.cmd", "run_location_sourcing_cycle.cmd"):
        lines = _live_lines(REPO_ROOT / "scripts" / legacy)
        assert any("run_daily_lead_supply.cmd" in l for l in lines), legacy
        assert not any(".py" in l for l in lines), legacy  # never the old script directly


def test_a_partial_daily_run_also_counts_for_the_same_day_guard(tmp_path, daily, monkeypatch):
    _no_hunter(monkeypatch, daily)
    campaigns = _two_campaigns()
    conn = _db(tmp_path, campaigns)
    try:
        def failing(name, argv):
            return daily.StepResult(name, 1, now_iso(), now_iso())

        daily.run_daily(conn, campaigns=campaigns, pipeline_config=_pc(), cost_policy=None, args=_args(),
                        step_runner=failing)
        assert daily.already_ran_today(conn)  # the 08:00 safety-net start must not run everything again
    finally:
        conn.close()


def test_campaign_filter_is_passed_only_to_the_sourcing_passes(daily):
    commands = daily.build_step_commands(
        "2026-10-24T16:00:00+00:00", reverify_since="2026-08-01", recovery_max_leads=50, reverify_max_leads=40,
        units_per_pass=8, locations_per_pass=4, sourcing_campaigns=["camp-01", "camp-05"],
    )
    assert commands["sourcing_pass"][-2:] == ["--campaigns", "camp-01,camp-05"]
    for name in ("recover_existing_leads", "reverify_stuck_leads", "outreach_cycle"):
        assert "--campaigns" not in commands[name]
    unfiltered = daily.build_step_commands(
        "2026-10-24T16:00:00+00:00", reverify_since="2026-08-01", recovery_max_leads=50, reverify_max_leads=40,
        units_per_pass=8, locations_per_pass=4,
    )
    assert "--campaigns" not in unfiltered["sourcing_pass"]  # the scheduled run is unchanged



# --- 2026-10-26 outage-aware same-day guard ---------------------------------------


def _record_error(conn, message, error_type="sheet_write_failed"):
    from leadgen.common import errors as errors_module

    errors_module.record_error(conn, stage="export", error_type=error_type, message=message, retryable=True)


def test_a_dns_outage_during_the_run_does_not_end_the_day(tmp_path, daily, monkeypatch):
    """Real incident 2026-10-26: no DNS for ~6 minutes, every call failed,
    the run ended 'partial' and the 08:00 safety net then skipped."""
    _no_hunter(monkeypatch, daily)
    campaigns = _two_campaigns()
    conn = _db(tmp_path, campaigns)
    try:
        def outage(name, argv):
            if name == "outreach_cycle":
                _record_error(conn, "gave up after 5 attempt(s): TransportError: HTTPSConnectionPool(host="
                                    "'oauth2.googleapis.com', port=443): Max retries exceeded (Caused by "
                                    "NameResolutionError(... Failed to resolve 'oauth2.googleapis.com'))")
                return daily.StepResult(name, 1, now_iso(), now_iso())
            return daily.StepResult(name, 0, now_iso(), now_iso())

        summary = daily.run_daily(conn, campaigns=campaigns, pipeline_config=_pc(), cost_policy=None, args=_args(),
                                  step_runner=outage)
        assert summary["run_status"] == daily.INFRA_FAILURE_STATUS
        assert not daily.already_ran_today(conn)  # the next scheduled start may re-attempt
        assert daily.attempts_today(conn) == 1
    finally:
        conn.close()


def test_a_non_network_step_failure_still_ends_the_day(tmp_path, daily, monkeypatch):
    _no_hunter(monkeypatch, daily)
    campaigns = _two_campaigns()
    conn = _db(tmp_path, campaigns)
    try:
        def failing(name, argv):
            if name == "outreach_cycle":
                _record_error(conn, "export blocked: verification not approved", error_type="export_blocked")
                return daily.StepResult(name, 1, now_iso(), now_iso())
            return daily.StepResult(name, 0, now_iso(), now_iso())

        summary = daily.run_daily(conn, campaigns=campaigns, pipeline_config=_pc(), cost_policy=None, args=_args(),
                                  step_runner=failing)
        assert summary["run_status"] == "partial" and daily.already_ran_today(conn)  # no automatic re-run
    finally:
        conn.close()


def test_a_clean_run_is_completed_and_ends_the_day(tmp_path, daily, monkeypatch):
    _no_hunter(monkeypatch, daily)
    campaigns = _two_campaigns()
    conn = _db(tmp_path, campaigns)
    try:
        summary = daily.run_daily(conn, campaigns=campaigns, pipeline_config=_pc(), cost_policy=None, args=_args(),
                                  step_runner=_Recorder(daily, conn, sourcing_progress=False))
        assert summary["run_status"] == "completed" and daily.already_ran_today(conn)
    finally:
        conn.close()


def test_network_preflight_reports_unresolvable_hosts_without_sending_requests(daily):
    calls = []

    def resolver(host, port):
        calls.append((host, port))
        if host == "api.apify.com":
            raise OSError("getaddrinfo failed")
        return [("ok",)]

    assert daily.network_preflight(resolver=resolver) == ["api.apify.com"]
    assert {h for h, _ in calls} == set(daily.REQUIRED_HOSTS)


def test_wait_for_network_is_bounded_and_recovers(daily):
    state = {"n": 0}
    naps = []

    def flaky(host, port):
        if state["n"] < 2:
            raise OSError("no dns")
        return [("ok",)]

    def nap(seconds):
        naps.append(seconds)
        state["n"] += 1

    assert daily.wait_for_network(attempts=6, interval_seconds=30, resolver=flaky, sleep=nap) == []
    assert naps == [30, 30]  # recovered on the 3rd try

    naps.clear()
    def down(host, port):
        raise OSError("no dns")
    assert daily.wait_for_network(attempts=3, interval_seconds=5, resolver=down, sleep=naps.append)
    assert naps == [5, 5]  # bounded: 3 tries, 2 waits, then gives up


def test_a_preflight_failure_is_recorded_and_not_counted_as_the_days_run(tmp_path, daily):
    campaigns = _two_campaigns()
    conn = _db(tmp_path, campaigns)
    try:
        daily.record_infrastructure_failure(conn, _pc(), ["oauth2.googleapis.com"])
        assert not daily.already_ran_today(conn) and daily.attempts_today(conn) == 1
        row = conn.execute("SELECT status FROM runs WHERE counts_json LIKE '%daily_lead_supply%'").fetchone()
        assert row["status"] == daily.INFRA_FAILURE_STATUS
    finally:
        conn.close()


def test_attempts_are_capped_per_day(tmp_path, daily):
    campaigns = _two_campaigns()
    conn = _db(tmp_path, campaigns)
    try:
        for _ in range(3):
            daily.record_infrastructure_failure(conn, _pc(), ["api.apify.com"])
        assert daily.attempts_today(conn) == 3  # main() refuses a 4th attempt with the default limit
    finally:
        conn.close()


def test_a_rerun_after_an_outage_never_duplicates_an_export(tmp_path):
    """The retried pieces are idempotent: an export whose first write failed
    is retried once and lands exactly once; an already-exported pair is
    never written again; leads exported earlier today are not offered a
    second campaign (exclusion by UTC day)."""
    from leadgen.export.google_sheets import InMemorySheetWriter
    from tests.test_export_recovery import _FailingWriter, _cycle

    campaigns = _two_campaigns()
    conn = _db(tmp_path, campaigns)
    try:
        repository.insert_lead(conn, _lead("l1"))
        _add(conn, "l1", "camp-02", "retained_for_future")
        assert _cycle(conn, campaigns, _FailingWriter()).export_failed == 1  # the outage
        writer = InMemorySheetWriter()
        retry = _cycle(conn, campaigns, writer)  # the re-attempt
        assert retry.stranded_exported == 1
        _cycle(conn, campaigns, writer)  # a third start the same day
        assert len(writer.rows[("SHEET_camp-02", "Leads")]) == 1
    finally:
        conn.close()


# --- 2026-10-28: unsettled Apify costs stop further paid work ----------------------

def _reconcile_report(pending=None):
    from leadgen.common.apify_cost_reconciliation import ReconciliationReport

    return ReconciliationReport(account_label="apify_3", pending=pending or {})


def test_an_unsettled_apify_cost_stops_further_sourcing_passes(tmp_path, daily, monkeypatch):
    _no_hunter(monkeypatch, daily)
    campaigns = _two_campaigns()
    conn = _db(tmp_path, campaigns)
    try:
        reports = iter([_reconcile_report(), _reconcile_report({7: "finished 3s ago - final cost not settled until 180s"})])
        recorder = _Recorder(daily, conn, sourcing_progress=True)
        summary = daily.run_daily(conn, campaigns=campaigns, pipeline_config=_pc(), cost_policy=None,
                                  args=_args(reconcile=lambda conn, cost_policy, apply=True: (next(reports), None)),
                                  step_runner=recorder)
        assert [n for n, _ in recorder.calls].count("sourcing_pass") == 1  # pass 2 never started
        last = summary["sourcing_passes"][-1]
        assert last["run_another"] is False and "not settled" in last["reason"]
        assert any(s.get("stop_paid_work") for s in summary["steps"] if s["name"] == "reconcile_apify_costs")
    finally:
        conn.close()


def test_a_failed_reconciliation_starts_no_paid_pass(tmp_path, daily, monkeypatch):
    _no_hunter(monkeypatch, daily)
    campaigns = _two_campaigns()
    conn = _db(tmp_path, campaigns)

    def broken(conn, cost_policy, apply=True):
        raise OSError("Apify unreachable")

    try:
        recorder = _Recorder(daily, conn)
        daily.run_daily(conn, campaigns=campaigns, pipeline_config=_pc(), cost_policy=None,
                        args=_args(reconcile=broken), step_runner=recorder)
        assert "sourcing_pass" not in [n for n, _ in recorder.calls]
    finally:
        conn.close()


def test_settled_costs_let_the_passes_continue_as_before(tmp_path, daily, monkeypatch):
    _no_hunter(monkeypatch, daily)
    campaigns = _two_campaigns()
    conn = _db(tmp_path, campaigns)
    try:
        recorder = _Recorder(daily, conn, sourcing_progress=True)
        daily.run_daily(conn, campaigns=campaigns, pipeline_config=_pc(), cost_policy=None,
                        args=_args(reconcile=lambda conn, cost_policy, apply=True: (_reconcile_report(), None)),
                        step_runner=recorder)
        assert [n for n, _ in recorder.calls].count("sourcing_pass") == 3  # bounded by max_sourcing_passes
    finally:
        conn.close()


# --- 2026-11-13 client decision: lift the one-campaign-per-day rule ----------------


def _pc_all_matches():
    import dataclasses

    return dataclasses.replace(_pc(), one_campaign_per_lead_per_day=False)


def test_even_with_the_rule_lifted_a_lead_is_never_exported_to_a_second_campaign(tmp_path):
    """2026-11-13 the per-day rule was lifted; 2026-11-16 the global
    cross-campaign restriction makes the setting irrelevant for a second
    campaign: the multi-pick loop stops at the rejected second match."""
    campaigns = _two_campaigns()
    conn = _db(tmp_path, campaigns)
    try:
        repository.insert_lead(conn, _full_lead("l1"))
        _add(conn, "l1", "camp-02", "assigned")
        _add(conn, "l1", "camp-03", "assigned")
        writer = InMemorySheetWriter()
        result = run_outreach_cycle(conn, {c.campaign_id: c for c in campaigns}, _Store(), writer, _pc().retry,
                                    pipeline_version=1, dry_run=False, pipeline_config=_pc_all_matches())
        assert result.exported == 1 and result.no_eligible_match == 0
        assert sum(_sheet_rows(writer).values()) == 1
        statuses = {repository.get_current_assignment(conn, "l1", c).assignment_status for c in ("camp-02", "camp-03")}
        assert statuses == {"exported", "rejected"}
        again = InMemorySheetWriter()  # re-running exports nothing twice
        rerun = run_outreach_cycle(conn, {c.campaign_id: c for c in campaigns}, _Store(), again, _pc().retry,
                                   pipeline_version=1, dry_run=False, pipeline_config=_pc_all_matches())
        assert rerun.exported == 0 and not again.rows
    finally:
        conn.close()


def test_with_the_rule_kept_a_lead_still_gets_one_campaign_per_cycle(tmp_path):
    campaigns = _two_campaigns()
    conn = _db(tmp_path, campaigns)
    try:
        repository.insert_lead(conn, _full_lead("l1"))
        _add(conn, "l1", "camp-02", "assigned")
        _add(conn, "l1", "camp-03", "assigned")
        writer = InMemorySheetWriter()
        result = run_outreach_cycle(conn, {c.campaign_id: c for c in campaigns}, _Store(), writer, _pc().retry,
                                    pipeline_version=1, dry_run=False, pipeline_config=_pc())
        assert result.exported == 1 and sum(_sheet_rows(writer).values()) == 1
        statuses = {repository.get_current_assignment(conn, "l1", c).assignment_status for c in ("camp-02", "camp-03")}
        assert statuses == {"exported", "retained_for_future"}
    finally:
        conn.close()


def test_with_the_rule_lifted_a_suppressed_lead_is_exported_nowhere(tmp_path):
    campaigns = _two_campaigns()
    conn = _db(tmp_path, campaigns)
    try:
        lead = _full_lead("l1")
        lead.suppressed, lead.suppression_reason = True, "unsubscribe"
        repository.insert_lead(conn, lead)
        _add(conn, "l1", "camp-02", "assigned")
        _add(conn, "l1", "camp-03", "assigned")
        writer = InMemorySheetWriter()
        result = run_outreach_cycle(conn, {c.campaign_id: c for c in campaigns}, _Store(), writer, _pc().retry,
                                    pipeline_version=1, dry_run=False, pipeline_config=_pc_all_matches())
        assert result.exported == 0 and not writer.rows
    finally:
        conn.close()


def test_with_the_rule_lifted_the_daily_job_drops_the_exclusion_and_runs_a_final_outreach_cycle(
        tmp_path, daily, monkeypatch):
    _no_hunter(monkeypatch, daily)
    campaigns = _two_campaigns()
    conn = _db(tmp_path, campaigns)
    try:
        recorder = _Recorder(daily, conn, sourcing_progress=False)
        daily.run_daily(conn, campaigns=campaigns, pipeline_config=_pc_all_matches(), cost_policy=None,
                        args=_args(), step_runner=recorder)
        names = [n for n, _ in recorder.calls]
        assert names == ["recover_existing_leads", "reverify_stuck_leads", "outreach_cycle", "sourcing_pass",
                         "website_inbox_supply", "outreach_cycle"]
        assert all("--exclude-leads-exported-since" not in argv for n, argv in recorder.calls if n == "outreach_cycle")
    finally:
        conn.close()


def test_production_config_has_the_rule_restored():
    """2026-11-16: restored by client instruction after the ReachInbox audit."""
    from leadgen.campaigns.loader import load_pipeline_config

    assert load_pipeline_config(REPO_ROOT / "config" / "pipeline.yaml").one_campaign_per_lead_per_day is True
