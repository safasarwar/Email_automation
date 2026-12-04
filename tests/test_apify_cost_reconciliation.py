"""2026-10-26 actual Apify cost accounting: ledger rows matched to Apify's own
run records (usageTotalUsd) only when unambiguous; estimates kept - and
labelled - otherwise; the account-wide meter kept separate; the existing
budget caps then measure actual spend. Fake client / local SQLite only."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from leadgen.common import apify_paid_budget as budget
from leadgen.common.apify_cost_reconciliation import (
    ACTUAL_COST_SOURCE,
    match_runs_to_ledger,
    parse_runs,
    reconcile_account,
    reconcile_until_settled,
    settlement_problem,
)
from leadgen.sourcing.apify_client import HttpResponse
from leadgen.storage import repository
from leadgen.storage.db import connect, init_db
from leadgen.storage.models import ApifyPaidBudgetCall

T0 = datetime(2026, 10, 25, 0, 0, 0, tzinfo=timezone.utc)


def _iso(seconds: float) -> str:
    return (T0 + timedelta(seconds=seconds)).isoformat()


def _apify(seconds: float) -> str:
    return (T0 + timedelta(seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _row(conn, created, resolved, status="completed", est=0.05):
    ledger_id = repository.insert_apify_paid_budget_call(conn, ApifyPaidBudgetCall(
        account_label="apify_3", run_id="wf", workflow_name="w", campaign_id=None, actor_id="a", task="t",
        status="reserved", estimated_cost_usd=est, created_at=_iso(created)))
    if status != "reserved":
        repository.resolve_apify_paid_budget_call(conn, ledger_id, status=status, resolved_at=_iso(resolved),
                                                  actual_cost_usd=None, items_returned=1,
                                                  unique_new_candidates=None, qualified_leads_produced=None)
    return ledger_id


def _run(run_id, started, usd=0.03001, status="SUCCEEDED", leads=15):
    """A list item; _Client serves the same dict (plus the detail-only
    fields) as GET /v2/actor-runs/<id>. Settled: finished long before now."""
    return {"id": run_id, "startedAt": _apify(started), "finishedAt": _apify(started + 4), "status": status,
            "usageTotalUsd": usd, "pricingInfo": {"pricingModel": "PAY_PER_EVENT"},
            "chargedEventCounts": {"apify-actor-start": 1, "lead-returned": leads},
            "accountedChargedEventCounts": {"apify-actor-start": 1, "lead-returned": leads}}


_LIST_KEYS = ("id", "startedAt", "finishedAt", "status", "usageTotalUsd")


class _Client:
    """details: optional {run_id: [detail, detail, ...]} served one per
    get_actor_run call (the last one repeats) - a run whose cost settles later."""

    def __init__(self, items, details=None):
        self.items, self.details, self.detail_reads = items, details or {}, []

    def list_actor_runs(self, *, offset=0, limit=100):
        page = sorted(self.items, key=lambda i: i["startedAt"], reverse=True)[offset:offset + limit]
        return HttpResponse(200, {"data": {"items": [{k: i.get(k) for k in _LIST_KEYS} for i in page],
                                           "total": len(self.items)}})

    def get_actor_run(self, run_id):
        self.detail_reads.append(run_id)
        queue = self.details.get(run_id)
        if queue:
            detail = queue.pop(0) if len(queue) > 1 else queue[0]
            return detail if isinstance(detail, HttpResponse) else HttpResponse(200, {"data": detail})
        item = next((i for i in self.items if i["id"] == run_id), None)
        return HttpResponse(404, {"error": "not found"}) if item is None else HttpResponse(200, {"data": item})


def _db(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    return conn


def test_each_call_is_matched_to_the_run_inside_its_own_window(tmp_path):
    conn = _db(tmp_path)
    try:
        a = _row(conn, 0, 4)
        b = _row(conn, 4.07, 8)  # next call starts 0.07 s after the previous resolved (real minimum)
        client = _Client([_run("R1", 1.1, 0.03001), _run("R2", 5.0, 0.01201)])
        report = reconcile_account(conn, client, account_label="apify_3", since_iso=_iso(-60), apply=True)
        assert sorted(report.matched) == sorted([(a, "R1", 0.03001), (b, "R2", 0.01201)])
        rows = {r.id: r for r in repository.list_apify_paid_budget_calls_since(conn, "apify_3", _iso(-60))}
        assert rows[a].actual_cost_usd == 0.03001 and rows[a].apify_run_id == "R1"
        assert rows[a].actual_cost_source == ACTUAL_COST_SOURCE
        assert report.unattributed_runs == [] and report.run_records_usd == round(0.03001 + 0.01201, 6)
    finally:
        conn.close()


def test_a_call_with_no_run_keeps_its_estimate_and_is_never_zeroed(tmp_path):
    conn = _db(tmp_path)
    try:
        lost = _row(conn, 0, 3, status="failed")  # e.g. DNS failure - the request never reached Apify
        report = reconcile_account(conn, _Client([]), account_label="apify_3", since_iso=_iso(-60), apply=True)
        assert lost in report.unmatched_rows and "no Apify run" in report.unmatched_rows[lost]
        row = repository.list_apify_paid_budget_calls_since(conn, "apify_3", _iso(-60))[0]
        assert row.actual_cost_usd is None and row.actual_cost_source is None  # estimate, not confirmed spend
        assert report.ledger_estimate_only_usd == 0.05 and report.ledger_actual_usd == 0.0
    finally:
        conn.close()


def test_ambiguous_windows_are_left_as_estimates():
    class R:
        def __init__(self, id, created, resolved):
            self.id, self.created_at, self.resolved_at = id, _iso(created), _iso(resolved)
            self.status, self.actual_cost_usd = "completed", None

    rows = [R(1, 0, 10)]
    runs = parse_runs([_run("R1", 2), _run("R2", 6)])  # two runs inside one call's window
    matches, unmatched = match_runs_to_ledger(rows, runs)
    assert matches == [] and "ambiguous" in unmatched[1]


def test_an_unfinished_or_costless_run_is_not_recorded(tmp_path):
    conn = _db(tmp_path)
    try:
        for run in (_run("R1", 1, status="RUNNING"), _run("R1", 1, usd=None)):
            a = _row(conn, 0, 5)
            report = reconcile_account(conn, _Client([run]), account_label="apify_3", since_iso=_iso(-60),
                                       apply=True)
            assert report.matched == [] and a in report.pending
            conn.execute("DELETE FROM apify_paid_budget_calls")
        assert "not finished" in settlement_problem(_run("R1", 1, status="RUNNING"), now=T0 + timedelta(hours=1))
        assert "usageTotalUsd" in settlement_problem(_run("R1", 1, usd=None), now=T0 + timedelta(hours=1))
    finally:
        conn.close()


def test_reconciliation_is_idempotent_and_never_overwrites(tmp_path):
    conn = _db(tmp_path)
    try:
        a = _row(conn, 0, 4)
        client = _Client([_run("R1", 1.1, 0.03001)])
        reconcile_account(conn, client, account_label="apify_3", since_iso=_iso(-60), apply=True)
        again = reconcile_account(conn, client, account_label="apify_3", since_iso=_iso(-60), apply=True)
        assert again.matched == [] and again.already_actual == 1
        assert repository.record_apify_call_actual_cost(conn, a, actual_cost_usd=9.99, apify_run_id="R1",
                                                        source="x") is False
    finally:
        conn.close()


def test_report_only_mode_writes_nothing(tmp_path):
    conn = _db(tmp_path)
    try:
        _row(conn, 0, 4)
        report = reconcile_account(conn, _Client([_run("R1", 1.1)]), account_label="apify_3",
                                   since_iso=_iso(-60), apply=False)
        assert len(report.matched) == 1
        assert repository.list_apify_paid_budget_calls_since(conn, "apify_3", _iso(-60))[0].actual_cost_usd is None
    finally:
        conn.close()


def test_a_run_not_belonging_to_any_call_is_reported_not_attributed(tmp_path):
    conn = _db(tmp_path)
    try:
        report = reconcile_account(conn, _Client([_run("STRAY", 100)]), account_label="apify_3",
                                   since_iso=_iso(-60), apply=True)
        assert [r.run_id for r in report.unattributed_runs] == ["STRAY"]
    finally:
        conn.close()


def test_the_account_meter_is_reported_separately_never_split_into_runs(tmp_path):
    conn = _db(tmp_path)
    try:
        _row(conn, 0, 4)
        repository.set_quota_pool(conn, "apify_3", "monthly_usage_usd_x100", used=155, limit_value=1900, source="t")
        report = reconcile_account(conn, _Client([]), account_label="apify_3", since_iso=_iso(-60), apply=True)
        assert report.meter_usd == 1.55
        row = repository.list_apify_paid_budget_calls_since(conn, "apify_3", _iso(-60))[0]
        assert row.actual_cost_usd is None  # the meter never becomes a per-run cost
    finally:
        conn.close()


def test_the_daily_cap_counts_actual_cost_once_recorded_and_estimates_otherwise(tmp_path):
    conn = _db(tmp_path)
    try:
        today = datetime.now(timezone.utc)

        def row_now(offset):
            created = (today.replace(hour=0, minute=0, second=1, microsecond=0) + timedelta(seconds=offset)).isoformat()
            lid = repository.insert_apify_paid_budget_call(conn, ApifyPaidBudgetCall(
                account_label="apify_3", run_id="wf", workflow_name="w", campaign_id=None, actor_id="a", task="t",
                status="reserved", estimated_cost_usd=0.05, created_at=created))
            repository.resolve_apify_paid_budget_call(conn, lid, status="completed", resolved_at=created,
                                                      actual_cost_usd=None, items_returned=1,
                                                      unique_new_candidates=None, qualified_leads_produced=None)
            return lid

        a, _b = row_now(0), row_now(10)

        class Cfg:
            account_label = "apify_3"

        assert abs(budget._today_spend(conn, Cfg, today.date()) - 0.10) < 1e-9  # both at estimate
        repository.record_apify_call_actual_cost(conn, a, actual_cost_usd=0.012, apify_run_id="R1",
                                                 source=ACTUAL_COST_SOURCE)
        assert abs(budget._today_spend(conn, Cfg, today.date()) - 0.062) < 1e-9  # actual + remaining estimate
    finally:
        conn.close()


# --- 2026-10-28 settlement fix --------------------------------------------------------
# Real defect: the four phrase-experiment runs were read seconds after they
# finished and recorded at $0.00001 (start fee) although they settled at
# $0.03001/$0.03001/$0.03001/$0.02801.

def _early(run_id, started, *, accounted_leads=0, usd=0.00001):
    """What the early read looked like: final status, but the per-lead charges not in yet."""
    detail = _run(run_id, started, usd=usd, leads=14)
    detail["accountedChargedEventCounts"] = {"apify-actor-start": 1, "lead-returned": accounted_leads}
    return detail


class _Clock:
    """Fake monotonic clock + wall clock advanced only by sleep()."""

    def __init__(self, start):
        self.t, self.start, self.sleeps = 0.0, start, []

    def clock(self):
        return self.t

    def now(self):
        return self.start + timedelta(seconds=self.t)

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.t += seconds


def _settle(conn, client, clock, **kw):
    return reconcile_until_settled(conn, client, account_label="apify_3", since_iso=_iso(-60), clock=clock.clock,
                                   sleep=clock.sleep, now_fn=clock.now, **kw)


def test_a_delayed_final_cost_is_waited_for_and_the_early_value_is_never_recorded(tmp_path):
    conn = _db(tmp_path)
    try:
        a = _row(conn, 0, 4)
        settled = _run("R1", 1.1, usd=0.02801, leads=14)
        # The run LIST shows the early $0.00001 throughout (the real defect read it from there).
        client = _Client([_early("R1", 1.1)], details={"R1": [_early("R1", 1.1), _early("R1", 1.1), settled]})
        clock = _Clock(T0 + timedelta(seconds=10))  # 5 s after the run finished

        report = _settle(conn, client, clock, poll_seconds=30)

        assert report.matched == [(a, "R1", 0.02801)] and not report.pending and not report.timed_out
        row = repository.list_apify_paid_budget_calls_since(conn, "apify_3", _iso(-60))[0]
        assert row.actual_cost_usd == 0.02801  # never 0.00001
    finally:
        conn.close()


def test_a_final_status_read_too_soon_after_finishing_stays_pending():
    detail = _run("R1", 0, usd=0.00001, leads=0)  # looks complete, but finished 2 s ago
    assert "not settled" in settlement_problem(detail, now=T0 + timedelta(seconds=6))
    assert settlement_problem(detail, now=T0 + timedelta(seconds=4 + 181)) is None


def test_incomplete_cost_data_is_pending_and_nothing_is_written(tmp_path):
    late = T0 + timedelta(hours=1)
    no_finish = {**_run("R1", 0), "finishedAt": None}
    no_counts = {**_run("R1", 0), "chargedEventCounts": None}
    unaccounted = _early("R1", 0, accounted_leads=3, usd=0.00601)
    assert "finishedAt" in settlement_problem(no_finish, now=late)
    assert "charged-event counts" in settlement_problem(no_counts, now=late)
    assert "not fully accounted" in settlement_problem(unaccounted, now=late)
    assert settlement_problem(None, now=late) == "run detail unavailable"

    conn = _db(tmp_path)
    try:
        a = _row(conn, 0, 4)
        client = _Client([_run("R1", 1.1)], details={"R1": [HttpResponse(500, {"error": "boom"})]})
        report = reconcile_account(conn, client, account_label="apify_3", since_iso=_iso(-60), apply=True)
        assert report.pending == {a: "run detail unavailable"} and report.matched == []
        row = repository.list_apify_paid_budget_calls_since(conn, "apify_3", _iso(-60))[0]
        assert row.actual_cost_usd is None and report.ledger_estimate_only_usd == 0.05  # still at its estimate
    finally:
        conn.close()


def test_a_settled_zero_or_start_fee_only_run_is_a_real_cost_not_missing_data(tmp_path):
    conn = _db(tmp_path)
    try:
        a = _row(conn, 0, 4)
        b = _row(conn, 10, 14)
        client = _Client([_run("R1", 1.1, usd=0.0, leads=0), _run("R2", 11, usd=0.00001, leads=0)])
        report = reconcile_account(conn, client, account_label="apify_3", since_iso=_iso(-60), apply=True)
        assert sorted(report.matched) == [(a, "R1", 0.0), (b, "R2", 0.00001)] and not report.pending
        rows = {r.id: r for r in repository.list_apify_paid_budget_calls_since(conn, "apify_3", _iso(-60))}
        assert rows[a].actual_cost_usd == 0.0 and rows[a].actual_cost_source == ACTUAL_COST_SOURCE
    finally:
        conn.close()


def test_an_unsettled_cost_times_out_bounded_and_stays_pending(tmp_path):
    conn = _db(tmp_path)
    try:
        a = _row(conn, 0, 4)
        client = _Client([_run("R1", 1.1)], details={"R1": [_early("R1", 1.1)]})  # never settles
        clock = _Clock(T0 + timedelta(hours=1))

        report = _settle(conn, client, clock, timeout_seconds=120, poll_seconds=30)

        assert report.timed_out and a in report.pending and report.matched == []
        assert sum(clock.sleeps) == 120 and len(client.detail_reads) == 5  # bounded: t=0,30,60,90,120
        assert repository.list_apify_paid_budget_calls_since(conn, "apify_3", _iso(-60))[0].actual_cost_usd is None
    finally:
        conn.close()


def test_settled_reconciliation_is_idempotent_and_counts_spend_once(tmp_path):
    conn = _db(tmp_path)
    try:
        a = _row(conn, 0, 4)
        b = _row(conn, 10, 14)
        client = _Client([_run("R1", 1.1, usd=0.03001), _run("R2", 11, usd=0.02801, leads=14)])
        clock = _Clock(T0 + timedelta(hours=1))
        first = _settle(conn, client, clock)
        second = _settle(conn, client, clock)
        assert sorted(first.matched) == [(a, "R1", 0.03001), (b, "R2", 0.02801)]
        assert second.matched == [] and second.already_actual == 2 and not second.pending
        rows = repository.list_apify_paid_budget_calls_since(conn, "apify_3", _iso(-60))
        assert len(rows) == 2 and round(sum(r.actual_cost_usd for r in rows), 5) == 0.05802
        assert second.ledger_actual_usd == 0.05802 and second.ledger_estimate_only_usd == 0.0
    finally:
        conn.close()


def test_report_only_mode_does_not_poll(tmp_path):
    conn = _db(tmp_path)
    try:
        _row(conn, 0, 4)
        clock = _Clock(T0 + timedelta(seconds=6))
        report = _settle(conn, _Client([_run("R1", 1.1)]), clock, apply=False)
        assert clock.sleeps == [] and report.pending and not report.timed_out
    finally:
        conn.close()


def _load_correction_script():
    import importlib.util
    from pathlib import Path

    path = Path(__file__).resolve().parents[1] / "scripts" / "run_correct_experiment_ledger_costs_20261028.py"
    spec = importlib.util.spec_from_file_location("_ledger_fix_under_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _seed_experiment_rows(conn, fix, *, value=0.00001):
    for ledger_id, (run_id, _usd) in fix.CORRECTIONS.items():
        conn.execute(
            "INSERT INTO apify_paid_budget_calls (id, account_label, run_id, workflow_name, actor_id, task, status, "
            "estimated_cost_usd, actual_cost_usd, apify_run_id, actual_cost_source, created_at) "
            "VALUES (?, 'apify_3', ?, 'w', 'a', ?, 'completed', 0.05, ?, ?, ?, ?)",
            (ledger_id, fix.WORKFLOW_RUN_ID, fix.TASK, value, run_id, ACTUAL_COST_SOURCE, _iso(ledger_id)))
    conn.execute("INSERT INTO apify_paid_budget_calls (id, account_label, run_id, workflow_name, actor_id, task, "
                 "status, estimated_cost_usd, actual_cost_usd, apify_run_id, actual_cost_source, created_at) "
                 "VALUES (9, 'apify_3', 'other', 'w', 'a', 'keyword_leads_finder', 'completed', 0.05, 0.00001, "
                 "'OTHER', ?, ?)", (ACTUAL_COST_SOURCE, _iso(1)))
    conn.commit()


def test_the_one_off_correction_updates_only_the_four_verified_rows(tmp_path):
    fix = _load_correction_script()
    conn = _db(tmp_path)
    try:
        _seed_experiment_rows(conn, fix)
        details = {run_id: _run(run_id, 0, usd=usd) for run_id, usd in fix.CORRECTIONS.values()}
        assert fix.check(conn, details.get, T0 + timedelta(hours=1)) == []
        assert fix.apply(conn) == 4
        got = dict(conn.execute("SELECT id, actual_cost_usd FROM apify_paid_budget_calls").fetchall())
        assert got == {1272: 0.03001, 1273: 0.03001, 1274: 0.03001, 1275: 0.02801, 9: 0.00001}
        assert round(sum(v for k, v in got.items() if k != 9), 5) == 0.11804
        assert fix.check(conn, details.get, T0 + timedelta(hours=1))  # rerun refused: no longer the early value
        try:
            fix.apply(conn)
        except RuntimeError:
            pass
        assert dict(conn.execute("SELECT id, actual_cost_usd FROM apify_paid_budget_calls").fetchall()) == got
    finally:
        conn.close()


def test_the_correction_refuses_an_unsettled_or_different_cost(tmp_path):
    fix = _load_correction_script()
    conn = _db(tmp_path)
    try:
        _seed_experiment_rows(conn, fix)
        details = {run_id: _run(run_id, 0, usd=usd) for run_id, usd in fix.CORRECTIONS.values()}
        details["SXWh58Kmh5Y9Q0fGi"] = _run("SXWh58Kmh5Y9Q0fGi", 0, usd=0.03001)  # disagrees with 0.02801
        details["dawYv2W2PrkcmOX7X"] = _early("dawYv2W2PrkcmOX7X", 0)  # not settled
        problems = fix.check(conn, details.get, T0 + timedelta(hours=1))
        assert any("1275" in p and "expected 0.02801" in p for p in problems)
        assert any("1272" in p and "not settled" in p for p in problems)
    finally:
        conn.close()
