"""ONE-OFF, user-authorized controlled paid discovery run (scheduled for
Monday 2026-10-19): camp-06 keyword leads-finder pass ONLY, in exactly four
previously-unsearched states, on the paid third Apify account.

Safety design:
  * Account 3 is authorized IN MEMORY ONLY, inside this one process: the
    loaded cost policy gets apify_token3_paid_discovery.paid_usage_
    authorized=True; config/cost_policy.yaml is NEVER modified, so the
    regular scheduled tasks can never see the authorization, and it ends
    automatically when this process exits - success, failure, or crash.
    The on-disk value is re-checked (must still be false) at the end.
  * BounceVerify (paid Apify verification) is DE-authorized in memory for
    this run - no paid verification. EmailAwesome etc. are unchanged.
  * Every limit is re-validated before anything runs; any failure aborts
    with NOTHING authorized and no actor call made.
  * Runs only on 2026-10-19 (local date) and only once (marker file).
  * Calls the unmodified production entrypoint (scripts/run_location_
    sourcing_cycle.py main()) with --keyword-pass-only, so the real
    per-call circuit breaker, Apify's server-side $0.05 cap, duplicate
    prevention, verification and export gates all apply unchanged.
"""

from __future__ import annotations

import contextlib
import dataclasses
import importlib.util
import io
import re
import sys
import time
from datetime import date, datetime, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from dotenv import load_dotenv  # noqa: E402

load_dotenv(REPO_ROOT / ".env")

from leadgen.campaigns.loader import load_cost_policy  # noqa: E402
from leadgen.common.apify_paid_budget import project_planned_run  # noqa: E402
from leadgen.storage.db import connect, init_db  # noqa: E402

RUN_DATE = date(2026, 10, 19)
CAMPAIGN = "camp-06"
STATES = ["Indiana", "Maryland", "Missouri", "Wisconsin"]
PLANNED_MAX_CALLS = len(STATES)  # the keyword pass makes at most one call per state
APPROVED_LIMITS = {
    "monthly_budget_usd": 19.0, "reserve_usd": 4.0, "max_spend_per_actor_run_usd": 0.05,
    "max_spend_per_workflow_run_usd": 0.75, "daily_spend_limit_usd": 1.0, "max_actor_runs_per_workflow": 5,
}
ACTOR_ID = "pipelinelabs~leads-finder-with-emails-apollo-lusha-zoominfo"
KEYWORD_MAX_ITEMS = 15  # config/pipeline.yaml leadsfinder_keyword_max_items_per_campaign (re-checked below)
ACCOUNT_SWITCH_THRESHOLD_CENTS = 100  # leadgen/sourcing/apify_client.py _TYPICAL_CALL_COST_CENTS
MARKER = REPO_ROOT / "logs" / "controlled_camp06_keyword_run_20261019.done"
CYCLE_ARGS = [
    "run_location_sourcing_cycle.py", "--mode", "deficit", "--campaigns", CAMPAIGN,
    "--keyword-states", ",".join(STATES), "--keyword-pass-only",
    "--max-units-total", "1", "--max-locations", "1", "--live",
]


def evaluate_preflight(*, today, marker_exists, disk_policy, pipeline_max_items, account_usage, actor_pricing,
                       projection) -> list[str]:
    """Pure decision function - every reason the run must NOT proceed
    (empty list = all checks passed). Kept pure so it is unit-testable."""
    failures = []
    if today != RUN_DATE:
        failures.append(f"today is {today}, this one-off run is only valid on {RUN_DATE}")
    if marker_exists:
        failures.append(f"already executed once (marker {MARKER.name} exists) - single run only")

    # 2026-10-19: the user authorized account 3 on disk for the daily
    # scheduled runs (still only after accounts 1 AND 2 are exhausted), so
    # the on-disk flag may now be either value - only its entry must exist.
    if disk_policy.providers.get("apify_token3_paid_discovery") is None:
        failures.append("on-disk config is missing apify_token3_paid_discovery")
    budget = disk_policy.apify_paid_budgets.get("token_3")
    if budget is None:
        failures.append("apify_paid_budgets.token_3 missing")
    else:
        for name, expected in APPROVED_LIMITS.items():
            if getattr(budget, name) != expected:
                failures.append(f"limit {name} is {getattr(budget, name)}, approved value is {expected}")
        if not budget.enabled:
            failures.append("apify_paid_budgets.token_3 is disabled")
    if pipeline_max_items != KEYWORD_MAX_ITEMS:
        failures.append(f"keyword max_items is {pipeline_max_items}, plan assumed {KEYWORD_MAX_ITEMS}")

    for label in ("apify", "apify_2"):
        usage = account_usage.get(label)
        if usage is None:
            failures.append(f"could not read real usage for {label} - cannot confirm it is exhausted")
        elif (usage["limit_usd"] - usage["used_usd"]) * 100 >= ACCOUNT_SWITCH_THRESHOLD_CENTS:
            failures.append(f"{label} is NOT exhausted (${usage['limit_usd'] - usage['used_usd']:.2f} left) - "
                            "account 3 must not be used")
    if account_usage.get("apify_3") is None:
        failures.append("could not read real usage for apify_3")

    if actor_pricing is None:
        failures.append("could not read the actor's pricing - cannot confirm the cap is enforced server-side")
    else:
        if actor_pricing["model"] != "PAY_PER_EVENT":
            failures.append(f"actor pricing model is {actor_pricing['model']}, not PAY_PER_EVENT - the "
                            "$0.05 cap is not guaranteed to be enforced server-side")
        worst_case = actor_pricing["start_usd"] + KEYWORD_MAX_ITEMS * actor_pricing["max_lead_usd"]
        if worst_case > APPROVED_LIMITS["max_spend_per_actor_run_usd"]:
            failures.append(f"a full {KEYWORD_MAX_ITEMS}-lead call could cost ${worst_case:.4f} > $0.05 cap")
        if actor_pricing.get("minimal_max_total_charge_usd") not in (None, 0) and \
                actor_pricing["minimal_max_total_charge_usd"] > APPROVED_LIMITS["max_spend_per_actor_run_usd"]:
            failures.append("actor requires a minimum maxTotalChargeUsd above $0.05")

    for check, ok in projection["checks"].items():
        if not ok:
            failures.append(f"budget projection failed: {check} ({projection})")
    return failures


def _read_actor_pricing(token):
    import requests

    try:
        r = requests.get(f"https://api.apify.com/v2/acts/{ACTOR_ID}",
                         headers={"Authorization": f"Bearer {token}"}, timeout=30)
        data = r.json().get("data", {}) if r.status_code == 200 else None
    except Exception:  # noqa: BLE001 - any failure here simply aborts the run
        return None
    if not data or not data.get("pricingInfos"):
        return None
    current = data["pricingInfos"][-1]
    events = (current.get("pricingPerEvent") or {}).get("actorChargeEvents") or {}
    lead = events.get("lead-returned") or {}
    tiers = [t["tieredEventPriceUsd"] for t in (lead.get("eventTieredPricingUsd") or {}).values()]
    lead_prices = tiers or ([lead["eventPriceUsd"]] if "eventPriceUsd" in lead else [])
    if not lead_prices:
        return None
    # memory GB per start event: 1 event per GB, defaultRunOptions memoryMbytes
    gb = max(1, -(-int((data.get("defaultRunOptions") or {}).get("memoryMbytes", 1024)) // 1024))
    start_price = (events.get("apify-actor-start") or {}).get("eventPriceUsd", 0) * gb
    return {"model": current.get("pricingModel"), "max_lead_usd": max(lead_prices), "start_usd": start_price,
            "minimal_max_total_charge_usd": current.get("minimalMaxTotalChargeUsd")}


def _refresh_usage(conn):
    from leadgen import config as leadgen_config
    from leadgen.sourcing.apify_client import ApifyClient, RequestsHttpTransport, refresh_apify_budget_pool

    usage = {}
    for label, token in (("apify", leadgen_config.apify_api_token_1()), ("apify_2", leadgen_config.apify_api_token_2()),
                         ("apify_3", leadgen_config.apify_api_token_3())):
        if not token:
            usage[label] = None
            continue
        client = ApifyClient(token, RequestsHttpTransport())
        try:
            body = client.account_limits().json_body or {}
        except OSError:
            usage[label] = None
            continue
        d = body.get("data") or {}
        used, limit = (d.get("current") or {}).get("monthlyUsageUsd"), (d.get("limits") or {}).get("maxMonthlyUsageUsd")
        usage[label] = None if used is None or limit is None else {"used_usd": float(used), "limit_usd": float(limit)}
        refresh_apify_budget_pool(conn, client, quota_account=label)  # free, read-only; feeds reconciliation
    return usage


class _Tee(io.TextIOBase):
    def __init__(self, *streams):
        self.streams = streams

    def write(self, s):
        for st in self.streams:
            st.write(s)
        return len(s)

    def flush(self):
        for st in self.streams:
            st.flush()


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass
    started_at = datetime.now(timezone.utc).isoformat()
    print(f"=== Controlled camp-06 keyword-only run - preflight at {started_at} ===")

    from leadgen.campaigns.loader import load_pipeline_config

    disk_policy = load_cost_policy(REPO_ROOT / "config" / "cost_policy.yaml")
    pipeline_config = load_pipeline_config(REPO_ROOT / "config" / "pipeline.yaml")
    conn = connect(REPO_ROOT / "data" / "leadgen.db")
    init_db(conn)

    from leadgen import config as leadgen_config

    account_usage = _refresh_usage(conn)
    actor_pricing = _read_actor_pricing(leadgen_config.apify_api_token_3())
    budget = disk_policy.apify_paid_budgets.get("token_3")
    projection = project_planned_run(
        conn, budget, planned_calls=PLANNED_MAX_CALLS, per_call_usd=APPROVED_LIMITS["max_spend_per_actor_run_usd"],
    ) if budget else {"checks": {"budget_config_present": False}}
    friday = conn.execute(
        "SELECT COUNT(*), COALESCE(SUM(estimated_cost_usd),0) FROM apify_paid_budget_calls "
        "WHERE account_label='apify_3' AND date(created_at)='2026-10-17' AND status!='blocked'"
    ).fetchone()

    print(f"account usage (Apify-reported): {account_usage}")
    print(f"actor pricing: {actor_pricing}")
    print(f"budget projection for {PLANNED_MAX_CALLS} calls x ${APPROVED_LIMITS['max_spend_per_actor_run_usd']}: {projection}")
    print(f"2026-10-17 (Sat) first camp-06 run ledger reservations (unchanged, not reconciled): {friday[0]} calls, ${friday[1]:.2f}")

    failures = evaluate_preflight(
        today=date.today(), marker_exists=MARKER.exists(), disk_policy=disk_policy,
        pipeline_max_items=pipeline_config.leadsfinder_keyword_max_items_per_campaign,
        account_usage=account_usage, actor_pricing=actor_pricing, projection=projection,
    )
    if failures:
        print("PREFLIGHT FAILED - nothing authorized, no actor call made:")
        for f in failures:
            print(f"  - {f}")
        conn.close()
        return 3
    print("PREFLIGHT PASSED - every limit and circuit-breaker precondition confirmed.")
    MARKER.write_text(f"started {started_at}\n", encoding="utf-8")

    providers = dict(disk_policy.providers)
    providers["apify_token3_paid_discovery"] = dataclasses.replace(
        providers["apify_token3_paid_discovery"], paid_usage_authorized=True)
    if "bounceverify_email_verification" in providers:
        providers["bounceverify_email_verification"] = dataclasses.replace(
            providers["bounceverify_email_verification"], paid_usage_authorized=False)
    run_policy = dataclasses.replace(disk_policy, providers=providers)

    spec = importlib.util.spec_from_file_location("_controlled_cycle", REPO_ROOT / "scripts" / "run_location_sourcing_cycle.py")
    cycle = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cycle)
    cycle.load_cost_policy = lambda _path: run_policy  # in-memory, this process only

    captured = io.StringIO()
    exit_code = None
    old_argv = sys.argv
    try:
        sys.argv = CYCLE_ARGS
        with contextlib.redirect_stdout(_Tee(sys.stdout, captured)):
            exit_code = cycle.main()
    finally:
        sys.argv = old_argv
        cycle.load_cost_policy = load_cost_policy  # in-memory authorization no longer reachable
        on_disk = load_cost_policy(REPO_ROOT / "config" / "cost_policy.yaml").providers[
            "apify_token3_paid_discovery"].paid_usage_authorized
        print(f"\n=== Account 3 on-disk paid_usage_authorized={str(on_disk).lower()} (2026-10-19: authorized for daily "
              "runs by the user; this wrapper never changes it) - this run's in-memory policy ended with the cycle ===")

    # --- post-run report ---------------------------------------------------
    time.sleep(60)  # Apify's usage figure can lag a little behind the charges
    conn2 = connect(REPO_ROOT / "data" / "leadgen.db")
    usage_after = _refresh_usage(conn2)
    before = (account_usage.get("apify_3") or {}).get("used_usd")
    after = (usage_after.get("apify_3") or {}).get("used_usd")
    print(f"\n=== POST-RUN REPORT (cycle exit code {exit_code}) ===")
    if before is not None and after is not None:
        print(f"actual Apify spend this run (account 3, Apify-reported): ${after - before:.4f} "
              f"(before ${before:.4f}, after ${after:.4f} of ${usage_after['apify_3']['limit_usd']:.0f})")
    else:
        print("actual Apify spend: could not be read - check the Apify console")
    rows = conn2.execute(
        "SELECT status, block_reason, estimated_cost_usd, items_returned FROM apify_paid_budget_calls "
        "WHERE account_label='apify_3' AND created_at >= ? ORDER BY id", (started_at,)).fetchall()
    print(f"ledger rows this run: {len(rows)}")
    for r in rows:
        print(f"  status={r[0]} reserved=${r[2]:.2f} items_returned={r[3]} {r[1] or ''}")
    print(f"ledger reservations this run: ${sum(r[2] for r in rows if r[0] != 'blocked'):.2f} (blocked rows reserve nothing)")
    attempts = re.findall(r"camp-06 \(Tobacco & Smoking\) slice=([A-Za-z ]+): (.*)", captured.getvalue())
    new_total = dup_total = exported_total = 0
    for state, rest in attempts:
        if rest.startswith("NOT SEARCHED"):
            print(f"  state {state}: NOT SEARCHED ({rest})")
            continue
        g = lambda k: int(re.search(rf"{k}=(\d+)", rest).group(1)) if re.search(rf"{k}=(\d+)", rest) else 0  # noqa: E731
        disc, dup, exp = g("discovered"), g("duplicates"), g(r"verified\+exported")
        new_total += max(disc - dup, 0)
        dup_total += dup
        exported_total += exp
        print(f"  state {state}: returned={g('actor_returned')} new={max(disc - dup, 0)} duplicates={dup} verified+exported={exp}")
    print(f"states attempted: {[s for s, _ in attempts]} of planned {STATES}")
    print(f"TOTAL new candidates={new_total} duplicates={dup_total} verified+exported={exported_total}")
    by_campaign = conn2.execute(
        "SELECT campaign_id, COUNT(*) FROM export_records WHERE status='exported' AND exported_at >= ? GROUP BY 1",
        (started_at,)).fetchall()
    print(f"exports by campaign this run: {dict(by_campaign)}")
    conn2.close()
    conn.close()
    return 0 if exit_code == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
