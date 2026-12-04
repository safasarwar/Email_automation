"""2026-10-27 controlled broad-vs-phrase comparison (client-approved) for the
keyword leads-finder Actor's companyKeywordMode, camp-07 and camp-08 only.

Six multi-word terms from the campaigns' OWN keyword lists, each searched
once in "broad" and once in "phrase" mode - identical input otherwise
(single term, whole USA, the campaign's buyer titles, no company-name
filter, 15 results, resetProgress=true so both calls start from the first
page of the Actor's saved search). Three groups of two pairs = four paid
calls per invocation (the paid account allows five per workflow run).

Safeguards (each one enforced here, not merely documented):
  * production phrase mode stays OFF - config/keyword_discovery.yaml is only
    read, and must still say disabled; the mode is a per-call argument;
  * ISOLATED: the pipeline runs against a copy of the database
    (data/phrase_experiment_20261027.db) in dry-run mode with an in-memory
    sheet writer - no production lead, assignment, status, export, review
    entry or Google Sheet is touched. A result whose email/record id already
    exists in production is counted "previously discovered" and never
    processed at all;
  * the ONLY production writes are budget accounting: the paid-call ledger
    rows (apify_paid_budget_calls, task "phrase_mode_experiment", so they
    stay out of keyword statistics) and the free account-usage refresh -
    the daily/per-run/per-call/reserve caps must see this spend;
  * free verification only - the chain is built WITHOUT BounceVerify;
  * account 3 only; the Apify client makes ONE attempt (no automatic retry
    of an uncertain paid call); every call's real cost must be matched from
    Apify's run record before the next call, else the run stops;
  * outside the scheduled job's window, holding both production run locks.

Usage:
  .venv/Scripts/python.exe scripts/run_phrase_mode_comparison_20261027.py --group 1            # preflight only
  .venv/Scripts/python.exe scripts/run_phrase_mode_comparison_20261027.py --group 1 --execute  # paid calls
  .venv/Scripts/python.exe scripts/run_phrase_mode_comparison_20261027.py --report             # no calls
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from leadgen.common.apify_paid_budget import project_planned_run  # noqa: E402
from leadgen.common.provider_status import ProviderStatus  # noqa: E402
from leadgen.common.run_lock import RunLock  # noqa: E402
from leadgen.export.final_validation import validate_for_export  # noqa: E402
from leadgen.export.google_sheets import InMemorySheetWriter  # noqa: E402
from leadgen.pipeline import run_pipeline  # noqa: E402
from leadgen.sourcing.base import SourcingResult  # noqa: E402
from leadgen.sourcing.keyword_variations import load_keyword_discovery_config  # noqa: E402
from leadgen.sourcing.leadsfinder_keyword_source import KeywordLeadsFinderSource  # noqa: E402
from leadgen.storage import repository  # noqa: E402

PROD_DB = REPO_ROOT / "data" / "leadgen.db"
EXP_DB = REPO_ROOT / "data" / "phrase_experiment_20261027.db"
REPORT_PATH = REPO_ROOT / "Docs" / "sourcing" / "phrase_mode_comparison_20261027.md"
LOCK_PATHS = (REPO_ROOT / "data" / "locks" / "daily_lead_supply.lock",
              REPO_ROOT / "data" / "locks" / "location_sourcing_cycle.lock")

WORKFLOW_NAME = "phrase_mode_experiment_20261027"
LEDGER_TASK = "phrase_mode_experiment"  # distinct from keyword_leads_finder - kept out of keyword statistics
PAID_ACCOUNT = "apify_3"
PER_CALL_CAP_USD = 0.05  # = apify_paid_budgets.token_3.max_spend_per_actor_run_usd; never raised
MAX_ITEMS = 15  # = config/pipeline.yaml leadsfinder_keyword_max_items_per_campaign
# Scheduled tasks: 07:00 and 08:00 local, Mon-Fri, start-when-available.
SCHEDULE_WINDOW_LOCAL_HOURS = (6, 12)

# (group, term, campaign_id, first mode). Phrase goes first for three terms
# and broad for the other three, so neither mode always claims shared leads.
PAIRS = [
    (1, "home fragrance", "camp-07", "phrase"),
    (1, "body wash", "camp-08", "broad"),
    (2, "wax melt", "camp-07", "broad"),
    (2, "bath bomb", "camp-08", "phrase"),
    (3, "scented candle", "camp-07", "phrase"),
    (3, "body butter", "camp-08", "broad"),
]
MODES = ("broad", "phrase")
QUALIFIED_STATUSES = frozenset({"assigned", "outreach_selected", "retained_for_future", "campaign_prepared",
                                "exported", "export_pending"})

_SCHEMA = """
CREATE TABLE IF NOT EXISTS phrase_experiment_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS phrase_experiment_baseline (kind TEXT NOT NULL, value TEXT NOT NULL,
    PRIMARY KEY (kind, value));
CREATE TABLE IF NOT EXISTS phrase_experiment_calls (
    id INTEGER PRIMARY KEY AUTOINCREMENT, group_no INTEGER NOT NULL, term TEXT NOT NULL,
    campaign_id TEXT NOT NULL, mode TEXT NOT NULL, call_order INTEGER NOT NULL, workflow_run_id TEXT NOT NULL,
    ledger_id INTEGER, apify_run_id TEXT, status TEXT NOT NULL, actual_cost_usd REAL, items_returned INTEGER,
    slice_exhausted INTEGER, actor_input_json TEXT NOT NULL, pipeline_run_id TEXT, error TEXT,
    started_at TEXT NOT NULL, finished_at TEXT);
CREATE TABLE IF NOT EXISTS phrase_experiment_items (
    call_id INTEGER NOT NULL REFERENCES phrase_experiment_calls(id), email TEXT, source_record_id TEXT,
    company_name TEXT, company_domain TEXT, job_title TEXT, classification TEXT NOT NULL, lead_id TEXT);
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _norm(value: str | None) -> str | None:
    value = (value or "").strip().lower()
    return value or None


# --- setup -------------------------------------------------------------------

def ensure_experiment_db(prod_conn: sqlite3.Connection, exp_path: Path) -> sqlite3.Connection:
    """Copies production ONCE (sqlite backup API, read-only on the source)
    and records the baseline of every pre-existing email / record id. Later
    groups reuse the same copy so dedup across groups stays consistent."""
    from leadgen.storage.db import connect, init_db

    fresh = not exp_path.exists()
    if fresh:
        exp_path.parent.mkdir(parents=True, exist_ok=True)
        target = sqlite3.connect(str(exp_path))
        prod_conn.backup(target)
        target.close()
    conn = connect(exp_path)
    init_db(conn)
    conn.executescript(_SCHEMA)
    if fresh:
        conn.execute("INSERT INTO phrase_experiment_baseline (kind, value) "
                     "SELECT DISTINCT 'email', lower(trim(email)) FROM leads WHERE email IS NOT NULL AND trim(email) != ''")
        conn.execute("INSERT OR IGNORE INTO phrase_experiment_baseline (kind, value) "
                     "SELECT DISTINCT 'source_record_id', lower(trim(source_record_id)) FROM lead_sources "
                     "WHERE source_record_id IS NOT NULL AND trim(source_record_id) != ''")
        conn.execute("INSERT INTO phrase_experiment_meta (key, value) VALUES ('snapshot_at', ?)", (_now(),))
        conn.commit()
    return conn


def _in_baseline(conn, email, record_id) -> bool:
    for kind, value in (("email", _norm(email)), ("source_record_id", _norm(record_id))):
        if value and conn.execute("SELECT 1 FROM phrase_experiment_baseline WHERE kind = ? AND value = ?",
                                  (kind, value)).fetchone():
            return True
    return False


def _seen_in_experiment(conn, email, record_id) -> tuple[str | None, set[str]]:
    """-> (lead_id of the first experiment sighting, {"term|mode", ...})."""
    rows = conn.execute(
        """SELECT i.lead_id, c.term, c.mode FROM phrase_experiment_items i
           JOIN phrase_experiment_calls c ON c.id = i.call_id
           WHERE (i.email IS NOT NULL AND i.email = ?) OR (i.source_record_id IS NOT NULL AND i.source_record_id = ?)
           ORDER BY i.rowid""", (_norm(email), _norm(record_id))).fetchall()
    lead_id = next((r["lead_id"] for r in rows if r["lead_id"]), None)
    return lead_id, {f"{r['term']}|{r['mode']}" for r in rows}


# --- preflight -----------------------------------------------------------------

def preflight_problems(prod_conn, cost_policy, *, group: int, exp_conn, now_local: datetime,
                       keyword_config_path: Path, account_selector) -> list[str]:
    problems: list[str] = []
    if load_keyword_discovery_config(keyword_config_path).company_keyword_mode is not None:
        problems.append("config/keyword_discovery.yaml phrase_mode is ENABLED - production must stay broad")
    start, end = SCHEDULE_WINDOW_LOCAL_HOURS
    if now_local.weekday() < 5 and start <= now_local.hour < end:
        problems.append(f"inside the scheduled job's window ({start:02d}:00-{end:02d}:00 local, Mon-Fri)")
    for lock in LOCK_PATHS:
        if lock.exists():
            problems.append(f"production run lock present: {lock.name}")

    selection = account_selector(prod_conn, cost_policy)
    if selection.quota_account != PAID_ACCOUNT or not selection.api_token:
        problems.append(f"selected Apify account is {selection.quota_account!r}, not {PAID_ACCOUNT!r} - stop")
    budget = cost_policy.apify_paid_budgets.get("token_3")
    if budget is None or not budget.enabled:
        problems.append("apify_paid_budgets.token_3 missing/disabled - budget cannot be established")
    else:
        if budget.max_spend_per_actor_run_usd < PER_CALL_CAP_USD:
            problems.append("per-call cap is below the experiment's $0.05 - refusing rather than exceeding it")
        projection = project_planned_run(prod_conn, budget, planned_calls=4, per_call_usd=PER_CALL_CAP_USD)
        failed = [k for k, ok in projection["checks"].items() if not ok]
        if failed:
            problems.append(f"budget projection failed: {failed} ({projection})")

    pending = prod_conn.execute(
        "SELECT COUNT(*) FROM apify_paid_budget_calls WHERE task = ? AND status != 'blocked' "
        "AND actual_cost_usd IS NULL", (LEDGER_TASK,)).fetchone()[0]
    if pending:
        problems.append(f"{pending} earlier experiment call(s) still have no recorded actual cost")

    for g, term, cid, _first in PAIRS:
        if g != group:
            continue
        row = prod_conn.execute("SELECT times_searched FROM leadsfinder_query_terms WHERE campaign_id = ? AND term = ?",
                                (cid, term)).fetchone()
        if row is None:
            problems.append(f"{cid} {term!r} is not one of the campaign's configured query terms")
        elif row["times_searched"]:
            problems.append(f"{cid} {term!r} was already searched in production - progress not equivalent")
        if exp_conn is not None and exp_conn.execute(
                "SELECT 1 FROM phrase_experiment_calls WHERE term = ? AND status != 'not_run'", (term,)).fetchone():
            problems.append(f"{term!r} already has experiment calls - not rerunning an identical search")
    return problems


# --- execution -----------------------------------------------------------------

class _StaticAdapter:
    def __init__(self, leads):
        self.leads = leads

    def fetch(self):
        return SourcingResult(status=ProviderStatus.AVAILABLE, leads=list(self.leads))


@dataclass
class GroupOutcome:
    calls: list[dict] = field(default_factory=list)
    stopped_reason: str | None = None


def _ledger_rows(prod_conn, workflow_run_id):
    return {r.id: r for r in repository.list_apify_paid_budget_calls_for_run(prod_conn, workflow_run_id)}


def execute_group(group: int, *, prod_conn, exp_conn, campaigns, pipeline_config, cost_policy, data_policy,
                  runner_for, reconcile_costs, verification, workflow_run_id: str) -> GroupOutcome:
    """runner_for(campaign_id) -> a BudgetGuardedApifyRunner (single-attempt
    client); reconcile_costs() -> matches real costs into the production
    ledger (free reads). Stops at the FIRST problem - never retries a paid call."""
    from scripts.run_location_sourcing_cycle import (
        _KEYWORD_LEADS_FINDER_FIELD_MAP, _campaign_buyer_titles, _EmptyContentStore, _NotConfiguredEnrichmentProvider,
    )

    by_id = {c.campaign_id: c for c in campaigns}
    budget = cost_policy.apify_paid_budgets["token_3"]
    ver_name, ver_provider, ver_mapping = verification
    planned = []
    for g, term, cid, first in PAIRS:
        if g == group:
            second = "broad" if first == "phrase" else "phrase"
            planned += [(term, cid, first, 1), (term, cid, second, 2)]
    outcome = GroupOutcome()

    for index, (term, cid, mode, order) in enumerate(planned):
        campaign = by_id[cid]
        adapter = KeywordLeadsFinderSource(
            runner_for(cid), actor_id=pipeline_config_actor_id(), field_map=_KEYWORD_LEADS_FINDER_FIELD_MAP,
            company_keyword_includes=[term], company_name_includes=[],
            canonical_industry=campaign.leadsfinder_keywords.stamp_industry, campaign_id=cid, state=None,
            title_includes=_campaign_buyer_titles(campaign), reset_progress=True,
            max_items=MAX_ITEMS, max_total_charge_usd=PER_CALL_CAP_USD, company_keyword_mode=mode,
        )
        actor_input = adapter._actor_input()
        call_id = exp_conn.execute(
            "INSERT INTO phrase_experiment_calls (group_no, term, campaign_id, mode, call_order, workflow_run_id, "
            "status, actor_input_json, started_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (group, term, cid, mode, order, workflow_run_id, "started", json.dumps(actor_input, sort_keys=True), _now()),
        ).lastrowid
        exp_conn.commit()

        def _finish(status, **values):
            values.update(status=status, finished_at=_now())
            cols = ", ".join(f"{k} = ?" for k in values)
            exp_conn.execute(f"UPDATE phrase_experiment_calls SET {cols} WHERE id = ?", (*values.values(), call_id))
            exp_conn.commit()
            outcome.calls.append({"call_id": call_id, "term": term, "mode": mode, **values})

        projection = project_planned_run(prod_conn, budget, planned_calls=len(planned) - index,
                                         per_call_usd=PER_CALL_CAP_USD)
        failed = [k for k, ok in projection["checks"].items() if not ok]
        if failed:
            _finish("not_run", error=f"budget check failed before the call: {failed}")
            outcome.stopped_reason = f"budget check failed: {failed}"
            return outcome

        before = set(_ledger_rows(prod_conn, workflow_run_id))
        try:
            result = adapter.fetch()
        except Exception as exc:  # recorded and surfaced; NOT retried (an uncertain paid call)
            _finish("error", error=f"{type(exc).__name__}: {exc}"[:500])
            outcome.stopped_reason = f"paid call raised {type(exc).__name__} - not retried"
            return outcome
        new_rows = [r for i, r in _ledger_rows(prod_conn, workflow_run_id).items() if i not in before]
        if len(new_rows) != 1:
            _finish("error", error=f"expected exactly one ledger row for this call, found {len(new_rows)}")
            outcome.stopped_reason = "ledger row missing/ambiguous - cost cannot be recorded"
            return outcome
        ledger = new_rows[0]
        if ledger.status == "blocked":
            _finish("blocked", ledger_id=ledger.id, error=f"budget guard blocked: {ledger.block_reason}")
            outcome.stopped_reason = f"budget guard blocked the call ({ledger.block_reason})"
            return outcome
        if result.status != ProviderStatus.AVAILABLE or ledger.status != "completed":
            _finish("failed", ledger_id=ledger.id, error=f"provider status {result.status.value}, ledger {ledger.status}")
            outcome.stopped_reason = f"paid call did not complete ({result.status.value}) - not retried"
            return outcome

        # reconcile_costs() itself waits (bounded) for the run's cost to SETTLE
        # (leadgen/common/apify_cost_reconciliation.py, 2026-10-28) - an early
        # start-fee-only read is never recorded.
        reconcile_costs()
        row = _ledger_rows(prod_conn, workflow_run_id)[ledger.id]
        actual = row if row.actual_cost_usd is not None else None

        pipeline_run_id = _process_results(exp_conn, call_id, result.leads, campaigns=campaigns,
                                           pipeline_config=pipeline_config, cost_policy=cost_policy,
                                           data_policy=data_policy, verification=(ver_name, ver_provider, ver_mapping),
                                           enrichment=_NotConfiguredEnrichmentProvider(),
                                           content_store=_EmptyContentStore())
        common = dict(ledger_id=ledger.id, items_returned=adapter.items_returned,
                      slice_exhausted=int(adapter.slice_exhausted), pipeline_run_id=pipeline_run_id)
        if actual is None:
            _finish("cost_missing", error="real cost not settled in Apify's run record within the reconciliation timeout", **common)
            outcome.stopped_reason = "actual cost could not be recorded - stopping"
            return outcome
        _finish("completed", actual_cost_usd=actual.actual_cost_usd, apify_run_id=actual.apify_run_id, **common)
    return outcome


def pipeline_config_actor_id() -> str:
    import yaml

    with open(REPO_ROOT / "config" / "apify_actors.yaml", "r", encoding="utf-8") as fh:
        return yaml.safe_load(fh)["contact_discovery_actors"]["pipelinelabs_leads_finder"]["actor_id"]


def _process_results(exp_conn, call_id, leads, *, campaigns, pipeline_config, cost_policy, data_policy,
                     verification, enrichment, content_store) -> str | None:
    to_process = []
    for raw in leads:
        email, record_id = _norm(raw.email), _norm(raw.source_record_id)
        if _in_baseline(exp_conn, email, record_id):
            classification, lead_id = "previously_discovered", None
        else:
            lead_id, sightings = _seen_in_experiment(exp_conn, email, record_id)
            if sightings:
                classification = "seen_in_experiment"
            else:
                classification, lead_id = "new", None
                to_process.append(raw)
        exp_conn.execute(
            "INSERT INTO phrase_experiment_items (call_id, email, source_record_id, company_name, company_domain, "
            "job_title, classification, lead_id) VALUES (?,?,?,?,?,?,?,?)",
            (call_id, email, record_id, raw.company_name, raw.company_domain, raw.job_title, classification, lead_id))
    exp_conn.commit()
    if not to_process:
        return None
    ver_name, ver_provider, ver_mapping = verification
    run = run_pipeline(
        exp_conn, source_adapters=[_StaticAdapter(to_process)], campaigns=campaigns, pipeline_config=pipeline_config,
        cost_policy=cost_policy, data_policy=data_policy,
        enrichment_provider_name="no_real_enrichment_provider_configured", enrichment_provider=enrichment,
        verification_provider_name=ver_name, verification_provider=ver_provider,
        verification_status_mapping=ver_mapping, content_store=content_store,
        sheet_writer=InMemorySheetWriter(), dry_run=True,
    )
    for raw in to_process:
        lead = (repository.find_lead_by_source_record(exp_conn, raw.source, raw.source_record_id)
                if raw.source_record_id else None) or repository.find_lead_by_email(exp_conn, _norm(raw.email))
        if lead is not None:
            exp_conn.execute("UPDATE phrase_experiment_items SET lead_id = ? WHERE call_id = ? AND email = ? "
                             "AND classification = 'new'", (lead.lead_id, call_id, _norm(raw.email)))
    exp_conn.commit()
    return run.run_id


# --- report ----------------------------------------------------------------------

def lead_outcome(exp_conn, lead_id: str | None, campaign_id: str, campaigns_by_id) -> dict:
    if not lead_id:
        return {"status": "not_persisted"}
    lead = repository.get_lead(exp_conn, lead_id)
    if lead is not None and lead.status == "duplicate" and lead.duplicate_of_lead_id:
        lead = repository.get_lead(exp_conn, lead.duplicate_of_lead_id)
    if lead is None:
        return {"status": "not_persisted"}
    current = {a.campaign_id: a for a in repository.list_current_assignments(exp_conn, lead.lead_id)}
    target = current.get(campaign_id)
    qualified = target is not None and target.assignment_status in QUALIFIED_STATUSES
    under_review = repository.has_open_quarantine_entry(exp_conn, lead.lead_id)
    verified = lead.email_verification_status == "verified" and lead.status != "suppressed" and not under_review
    # "would export" only for the pair the dry run actually prepared this cycle;
    # a waiting match is counted as qualified+verified, not as an export.
    would_export = False
    if qualified and verified and target.assignment_status == "campaign_prepared":
        would_export, _ = validate_for_export(lead, campaigns_by_id[campaign_id], target,
                                              under_manual_review=under_review)
    if qualified:
        reason = None
    elif target is not None:
        breakdown = target.score_breakdown or {}
        reason = breakdown.get("rejected_reason") or breakdown.get("exclusion_reason") or target.assignment_status
    else:
        reason = f"lead {lead.status}; email {lead.email_verification_status}"
    return {
        "status": lead.status, "verification": lead.email_verification_status, "verified_usable": verified,
        "qualified": qualified, "would_export": bool(would_export), "reason": reason,
        "other_campaigns": sorted(c for c, a in current.items()
                                  if c != campaign_id and a.assignment_status in QUALIFIED_STATUSES),
        "company": lead.company_name, "domain": lead.company_domain, "title": lead.job_title,
    }


def build_report(exp_conn, campaigns) -> dict:
    by_id = {c.campaign_id: c for c in campaigns}
    calls = [dict(r) for r in exp_conn.execute("SELECT * FROM phrase_experiment_calls ORDER BY id")]
    report = {"calls": [], "pairs": [], "totals": {m: {} for m in MODES}}
    for call in calls:
        items = [dict(r) for r in exp_conn.execute("SELECT * FROM phrase_experiment_items WHERE call_id = ?",
                                                   (call["id"],))]
        outcomes = [lead_outcome(exp_conn, it["lead_id"], call["campaign_id"], by_id) | {"classification": it["classification"]}
                    for it in items if it["classification"] != "previously_discovered"]
        reasons: dict[str, int] = {}
        for o in outcomes:
            if not o.get("qualified") and o.get("reason"):
                reasons[o["reason"]] = reasons.get(o["reason"], 0) + 1
        with_email = len(items)
        prev = sum(it["classification"] == "previously_discovered" for it in items)
        summary = {
            "term": call["term"], "campaign_id": call["campaign_id"], "mode": call["mode"], "order": call["call_order"],
            "status": call["status"], "cost_usd": call["actual_cost_usd"], "items_returned": call["items_returned"],
            "with_email": with_email, "previously_discovered": prev,
            "new": sum(it["classification"] == "new" for it in items),
            "seen_in_experiment": sum(it["classification"] == "seen_in_experiment" for it in items),
            "duplicate_rate": round(prev / with_email, 3) if with_email else None,
            "verified_usable": sum(bool(o.get("verified_usable")) for o in outcomes),
            "qualified": sum(bool(o.get("qualified")) for o in outcomes),
            "qualified_and_verified": sum(bool(o.get("qualified") and o.get("verified_usable")) for o in outcomes),
            "would_export": sum(bool(o.get("would_export")) for o in outcomes),
            "other_campaign_matches": sum(bool(o.get("other_campaigns")) for o in outcomes),
            "rejection_reasons": reasons, "error": call["error"],
            "qualified_leads": [f"{o['company']} ({o['domain']}) - {o['title']}" for o in outcomes if o.get("qualified")],
            "slice_exhausted": bool(call["slice_exhausted"]), "actor_input": json.loads(call["actor_input_json"]),
        }
        report["calls"].append(summary)

    for _g, term, cid, _first in PAIRS:
        pair = {m: next((c for c in report["calls"] if c["term"] == term and c["mode"] == m), None) for m in MODES}
        if not any(pair.values()):
            continue
        problems = []
        for m in MODES:
            c = pair[m]
            if c is None or c["status"] != "completed":
                problems.append(f"{m} call {'missing' if c is None else c['status']}")
            elif c["slice_exhausted"]:
                problems.append(f"{m} call hit end-of-saved-search")
            elif not c["actor_input"].get("resetProgress"):
                problems.append(f"{m} call did not reset progress")
        if pair["broad"] and pair["phrase"]:
            a = {k: v for k, v in pair["broad"]["actor_input"].items() if k != "companyKeywordMode"}
            b = {k: v for k, v in pair["phrase"]["actor_input"].items() if k != "companyKeywordMode"}
            if a != b:
                problems.append("inputs differ beyond companyKeywordMode")
        broad_ids = _call_identities(exp_conn, term, "broad")
        phrase_ids = _call_identities(exp_conn, term, "phrase")
        report["pairs"].append({"term": term, "campaign_id": cid, "conclusive": not problems, "problems": problems,
                                "overlap": len(broad_ids & phrase_ids), "broad_only": len(broad_ids - phrase_ids),
                                "phrase_only": len(phrase_ids - broad_ids)})

    for m in MODES:
        mc = [c for c in report["calls"] if c["mode"] == m and c["status"] == "completed"]
        t = {k: sum(c[k] or 0 for c in mc) for k in ("items_returned", "with_email", "previously_discovered", "new",
                                                     "seen_in_experiment", "verified_usable", "qualified",
                                                     "qualified_and_verified", "would_export")}
        t["paid_calls"] = len(mc)
        t["cost_usd"] = round(sum(c["cost_usd"] or 0 for c in mc), 5)
        t["duplicate_rate"] = round(t["previously_discovered"] / t["with_email"], 3) if t["with_email"] else None
        t["qualified_per_paid_call"] = round(t["qualified"] / t["paid_calls"], 2) if t["paid_calls"] else None
        t["qualified_verified_per_paid_call"] = (round(t["qualified_and_verified"] / t["paid_calls"], 2)
                                                 if t["paid_calls"] else None)
        report["totals"][m] = t
    return report


def _call_identities(exp_conn, term, mode) -> set[str]:
    return {r[0] for r in exp_conn.execute(
        "SELECT coalesce(i.source_record_id, i.email) FROM phrase_experiment_items i JOIN phrase_experiment_calls c "
        "ON c.id = i.call_id WHERE c.term = ? AND c.mode = ?", (term, mode))}


def render_markdown(report: dict) -> str:
    lines = ["# Phrase-mode comparison, 2026-10-27 (camp-07 / camp-08)", "",
             "Isolated experiment: dry-run pipeline against a copy of the database; no production lead, export or "
             "sheet changed. Qualified = assigned to the term's campaign by full routing (never the keyword match "
             "alone). Duplicate rate = share of results already in production before the experiment.", "",
             "## Totals by mode", "", "| measure | broad | phrase |", "|---|---|---|"]
    for key in ("paid_calls", "cost_usd", "items_returned", "with_email", "previously_discovered", "duplicate_rate",
                "new", "seen_in_experiment", "verified_usable", "qualified", "qualified_and_verified", "would_export",
                "qualified_per_paid_call", "qualified_verified_per_paid_call"):
        lines.append(f"| {key} | {report['totals']['broad'].get(key)} | {report['totals']['phrase'].get(key)} |")
    lines += ["", "## Calls", "", "| term | mode | order | status | cost | returned | prev. | new | seen | verified | "
              "qualified | rejection reasons |", "|---|---|---|---|---|---|---|---|---|---|---|---|"]
    for c in report["calls"]:
        lines.append(f"| {c['term']} | {c['mode']} | {c['order']} | {c['status']} | {c['cost_usd']} | "
                     f"{c['items_returned']} | {c['previously_discovered']} | {c['new']} | {c['seen_in_experiment']} | "
                     f"{c['verified_usable']} | {c['qualified']} | {json.dumps(c['rejection_reasons'])} |")
    lines += ["", "## Pairs", "", "| term | conclusive | broad-only | phrase-only | both | problems |",
              "|---|---|---|---|---|---|"]
    for p in report["pairs"]:
        lines.append(f"| {p['term']} | {p['conclusive']} | {p['broad_only']} | {p['phrase_only']} | {p['overlap']} | "
                     f"{'; '.join(p['problems']) or '-'} |")
    lines += ["", "## Qualified leads", ""]
    for c in report["calls"]:
        for q in c["qualified_leads"]:
            lines.append(f"- {c['term']} / {c['mode']}: {q}")
    return "\n".join(lines) + "\n"


# --- main ------------------------------------------------------------------------

def _free_verification_chain(exp_conn, cost_policy):
    """The production chain WITHOUT BounceVerify (bounceverify_provider=None):
    EmailAwesome -> Hunter verifier -> Abstract -> local. Never paid."""
    import os

    from leadgen.sourcing.hunter_client import HunterClient, RequestsHttpTransport
    from leadgen.verification.abstract_api_verify import AbstractApiVerificationProvider
    from leadgen.verification.abstract_api_verify import RequestsHttpTransport as AbstractHttpTransport
    from leadgen.verification.chained_verification import CHAINED_VERIFICATION_STATUS_MAPPING, ChainedVerificationProvider
    from leadgen.verification.emailawesome_verify import EmailAwesomeVerificationProvider
    from leadgen.verification.emailawesome_verify import RequestsHttpTransport as EmailAwesomeHttpTransport
    from leadgen.verification.hunter_email_verifier import HunterEmailVerifierProvider
    from leadgen.verification.local_fallback_verify import CachingMxResolver, DnsPythonMxResolver
    from leadgen.verification.mx_provider import DnsPythonMxHostLookup

    hunter_key = os.environ.get("HUNTER_API_KEY")
    abstract_key = os.environ.get("ABSTRACT_API_KEY") or os.environ.get("ABSTRACT_API_EMAIL_VALIDATION_KEY")
    ea_key = os.environ.get("EMAILAWESOME_API_KEY") or os.environ.get("emailawesome_api_key")
    chain = ChainedVerificationProvider(
        exp_conn, cost_policy,
        hunter_provider=HunterEmailVerifierProvider(HunterClient(hunter_key, RequestsHttpTransport())) if hunter_key else None,
        abstract_provider=AbstractApiVerificationProvider(abstract_key, AbstractHttpTransport()) if abstract_key else None,
        emailawesome_provider=EmailAwesomeVerificationProvider(ea_key, EmailAwesomeHttpTransport()) if ea_key else None,
        mailveri_provider=None, bounceverify_provider=None,
        mx_host_lookup=DnsPythonMxHostLookup(), mx_resolver=CachingMxResolver(DnsPythonMxResolver()),
    )
    return "verification_fallback_chain", chain, CHAINED_VERIFICATION_STATUS_MAPPING


def single_attempt_client(token: str, transport):
    """ONE attempt: a transport error mid-run is never retried - the run may
    already have started and been charged."""
    from leadgen.campaigns.schema import RetryConfig
    from leadgen.sourcing.apify_client import ApifyClient

    return ApifyClient(token, transport, retry_config=RetryConfig(max_attempts=1, base_delay_seconds=0,
                                                                  max_delay_seconds=0))


def main(argv=None) -> int:
    from dotenv import load_dotenv

    from leadgen.campaigns.loader import load_campaigns, load_cost_policy, load_data_policy, load_pipeline_config
    from leadgen.common.apify_cost_reconciliation import reconcile_paid_account
    from leadgen.common.apify_paid_budget import BudgetGuardedApifyRunner
    from leadgen.common.cost_policy import evaluate_provider
    from leadgen.sourcing.apify_client import RequestsHttpTransport, refresh_apify_budget_pool, select_apify_account
    from leadgen.sourcing.apify_company_discovery import RealApifyRunner
    from leadgen.storage.db import connect

    parser = argparse.ArgumentParser()
    parser.add_argument("--group", type=int, choices=(1, 2, 3))
    parser.add_argument("--execute", action="store_true", help="make the group's 4 paid calls")
    parser.add_argument("--report", action="store_true", help="write the report from recorded results (no calls)")
    args = parser.parse_args(argv)
    load_dotenv(REPO_ROOT / ".env")

    config_dir = REPO_ROOT / "config"
    _, campaigns = load_campaigns(config_dir / "campaigns.yaml")
    pipeline_config = load_pipeline_config(config_dir / "pipeline.yaml")
    cost_policy = load_cost_policy(config_dir / "cost_policy.yaml")
    data_policy = load_data_policy(config_dir / "data_policy.yaml")

    if args.report:
        exp_conn = connect(EXP_DB)
        report = build_report(exp_conn, campaigns)
        REPORT_PATH.parent.mkdir(parents=True, exist_ok=True)
        REPORT_PATH.write_text(render_markdown(report), encoding="utf-8")
        print(json.dumps({k: report[k] for k in ("totals", "pairs")}, indent=1))
        print(f"report written: {REPORT_PATH}")
        return 0
    if args.group is None:
        parser.error("--group is required unless --report")

    prod_conn = connect(PROD_DB)
    exp_conn = connect(EXP_DB) if EXP_DB.exists() else None
    if exp_conn is not None:
        exp_conn.executescript(_SCHEMA)
    problems = preflight_problems(prod_conn, cost_policy, group=args.group, exp_conn=exp_conn,
                                  now_local=datetime.now(), keyword_config_path=config_dir / "keyword_discovery.yaml",
                                  account_selector=select_apify_account)
    if not evaluate_provider(KeywordLeadsFinderSource.NAME, cost_policy).allowed:
        problems.append("cost policy blocks apify_keyword_leads_finder")
    for p in problems:
        print(f"  PREFLIGHT FAIL: {p}")
    if problems:
        return 2
    plan = [(t, c, f) for g, t, c, f in PAIRS if g == args.group]
    print(f"preflight OK for group {args.group}: {plan} - 4 calls x ${PER_CALL_CAP_USD} cap, account {PAID_ACCOUNT}")
    if not args.execute:
        print("(preflight only - pass --execute to make the paid calls)")
        return 0

    locks = [RunLock(p) for p in LOCK_PATHS]
    for lock in locks:
        lock.acquire()  # raises RunLockHeld if a scheduled run holds it
    try:
        selection = select_apify_account(prod_conn, cost_policy)
        if selection.quota_account != PAID_ACCOUNT:
            print(f"STOP: account {selection.quota_account!r} selected, not {PAID_ACCOUNT!r}")
            return 2
        client = single_attempt_client(selection.api_token, RequestsHttpTransport())
        refresh_apify_budget_pool(prod_conn, client, quota_account=PAID_ACCOUNT)  # free, read-only
        exp_conn = ensure_experiment_db(prod_conn, EXP_DB)
        workflow_run_id = f"phrase_exp_20261027_g{args.group}_{uuid.uuid4().hex[:8]}"
        budget = selection.cost_policy.apify_paid_budgets["token_3"]

        def runner_for(campaign_id):
            return BudgetGuardedApifyRunner(RealApifyRunner(client), prod_conn, budget, selection.cost_policy,
                                            run_id=workflow_run_id, workflow_name=WORKFLOW_NAME,
                                            campaign_id=campaign_id, task=LEDGER_TASK)

        def reconcile_costs():
            report, problem = reconcile_paid_account(prod_conn, selection.cost_policy, apply=True)
            if problem:
                print(f"  cost reconciliation problem: {problem}")

        outcome = execute_group(
            args.group, prod_conn=prod_conn, exp_conn=exp_conn, campaigns=campaigns, pipeline_config=pipeline_config,
            cost_policy=selection.cost_policy, data_policy=data_policy, runner_for=runner_for,
            reconcile_costs=reconcile_costs, verification=_free_verification_chain(exp_conn, selection.cost_policy),
            workflow_run_id=workflow_run_id,
        )
    finally:
        for lock in reversed(locks):
            lock.release()
    for call in outcome.calls:
        print(f"  {call['term']!r} {call['mode']}: {call['status']} cost={call.get('actual_cost_usd')} "
              f"returned={call.get('items_returned')} {call.get('error') or ''}")
    if outcome.stopped_reason:
        print(f"STOPPED: {outcome.stopped_reason}")
        return 3
    print(f"group {args.group} completed (workflow {workflow_run_id})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
