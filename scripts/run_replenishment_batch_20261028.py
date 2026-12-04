"""2026-10-28 first paid replenishment batch - PREPARED, executes only with
--execute after explicit client authorization (max $0.40 for 8 calls).

Two workflow runs of four keyword leads-finder calls each:
  group 08 (camp-08): "soap company", "handmade soap", "bath bomb", "goat milk soap"
  group 07 (camp-07): "candle company", "soy candle", "wax melt", "candle"
Every term is derived from the campaign's OWN configured keywords and the
configured business suffixes (config/keyword_discovery.yaml) - checked here.

Each call: one term, whole USA, the campaign's buyer titles, Actor
emailStatus "verified", 15 results, companyKeywordMode NOT sent (production
default, phrase mode stays off), resetProgress not sent, and
companyDomainExcludes = every company domain already held in production, for
ANY campaign or industry (2026-10-29; it was the campaign's industry only),
plus every domain found earlier in this batch
(leadgen/sourcing/domain_exclusion.py).

Isolation (client instruction: dry run only): the pipeline runs against a
COPY of the database (data/replenishment_batch_20261028.db) with dry_run and
an in-memory sheet writer - nothing is exported, no email is sent, and no
production lead/assignment/export/review/suppression row is written. The
only production writes are budget accounting (paid-call ledger rows, task
"replenishment_batch_20261028", and the free account-usage refresh).

Safeguards: account 3 only; one attempt per paid call (never retried);
cost reconciliation must SETTLE each call before the next
(leadgen/common/apify_cost_reconciliation.py); budget projection, run locks
and the schedule window checked first; free verification only (no
BounceVerify); manual-review, suppression, dedup and routing gates as in
production. Domain-filter stop rule: a group stops after its first call if
that call returned any excluded domain, or if more than half of its results
were already in the database - the filter is then not doing its job.

Usage:
  .venv/Scripts/python.exe scripts/run_replenishment_batch_20261028.py                 # preview, no calls
  .venv/Scripts/python.exe scripts/run_replenishment_batch_20261028.py --group 08 --execute
  .venv/Scripts/python.exe scripts/run_replenishment_batch_20261028.py --report        # no calls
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
from leadgen.export.google_sheets import InMemorySheetWriter  # noqa: E402
from leadgen.pipeline import run_pipeline  # noqa: E402
from leadgen.sourcing.base import SourcingResult  # noqa: E402
from leadgen.sourcing.domain_exclusion import build_exclusion_list, normalize_exclusion_domain  # noqa: E402
from leadgen.sourcing.keyword_variations import (  # noqa: E402
    generate_query_variations, load_keyword_discovery_config, normalize_term,
)
from leadgen.sourcing.leadsfinder_keyword_source import KeywordLeadsFinderSource  # noqa: E402
from leadgen.storage import repository  # noqa: E402

PROD_DB = REPO_ROOT / "data" / "leadgen.db"
BATCH_DB = REPO_ROOT / "data" / "replenishment_batch_20261028.db"
REPORT_PATH = REPO_ROOT / "Docs" / "sourcing" / "replenishment_batch_20261028.md"
LOCK_PATHS = (REPO_ROOT / "data" / "locks" / "daily_lead_supply.lock",
              REPO_ROOT / "data" / "locks" / "location_sourcing_cycle.lock")
WORKFLOW_NAME = "replenishment_batch_20261028"
LEDGER_TASK = "replenishment_batch_20261028"
PAID_ACCOUNT = "apify_3"
PER_CALL_CAP_USD = 0.05  # = apify_paid_budgets.token_3.max_spend_per_actor_run_usd; never raised
MAX_ITEMS = 15  # = config/pipeline.yaml leadsfinder_keyword_max_items_per_campaign
SCHEDULE_WINDOW_LOCAL_HOURS = (6, 12)
FILTER_MAX_KNOWN_SHARE = 0.5  # first call of a group: > this share already known -> filter not working, stop

GROUPS = {
    "08": ("camp-08", ["soap company", "handmade soap", "bath bomb", "goat milk soap"]),
    "07": ("camp-07", ["candle company", "soy candle", "wax melt", "candle"]),
    # 2026-10-29 PROPOSED follow-up (not authorized, not run): only the terms
    # that carried the 2026-10-28 yield, best first. With the GLOBAL exclusion
    # list each is a new saved search over companies not yet held.
    "07b": ("camp-07", ["candle", "candle company"]),
    "08b": ("camp-08", ["soap company"]),
    # 2026-10-30 LIVE groups (--live: production pipeline + export) - each a
    # campaign's own configured terms, best-yielding first; searched by
    # no title list and no seniority filter - irrelevant functions only (LIVE_ROLE_FILTER).
    "07L": ("camp-07", ["candle", "candle company", "home fragrance", "wax melt"]),
    "08L": ("camp-08", ["soap company", "soap", "bath and body", "handmade skincare"]),
    "06L": ("camp-06", ["cigar", "tobacco", "cigarette", "rolling papers"]),
    "05L": ("camp-05", ["e-liquid", "vape", "vape juice", "e-cigarette"]),
    # 2026-11-02 client-approved batch (hard cap $0.30 for the whole batch, see
    # BATCHES): ONLY the previously productive terms. Round 2 = one call per
    # term; a later round repeats a term only after it produced a qualified
    # lead - the global domain exclusion makes each repeat return companies
    # not yet held (never the same results again).
    "07L2": ("camp-07", ["candle", "candle company"]),
    "06L2": ("camp-06", ["cigar"]),
    "07L3": ("camp-07", ["candle", "candle company"]),
    "06L3": ("camp-06", ["cigar"]),
}
def is_live_group(group: str) -> bool:
    """*L groups (and their numbered rounds *L2, *L3 ...) run only with --live."""
    import re

    return re.search(r"L\d*$", group) is not None


# A batch-wide spend cap across groups (2026-11-02). Before EVERY paid call:
# spent so far (actual reconciled cost; a call without one counts at the full
# per-call cap) + one more call at the per-call cap must stay <= cap_usd.
BATCHES = {
    "20261102": {"groups": frozenset({"07L2", "06L2", "07L3", "06L3"}), "cap_usd": 0.30},
}
LIVE_DB = REPO_ROOT / "data" / "replenishment_live_20261030.db"
# Published input-schema enums (seniorityIncludes / functionExcludes).
# 2026-10-30 (client: usable contacts at relevant product businesses, not only
# executives): no seniority filter - only clearly irrelevant departments are
# excluded at the source. Irrelevant titles (HR, recruiter, IT, accountant,
# sales rep, customer service, administrative) are still rejected downstream
# by each campaign's word-boundary `exclusions` rule.
LIVE_ROLE_FILTER = {"function_excludes": ["human_resources", "information_technology", "support", "education"]}
STOP_AFTER_EMPTY_CALLS = 2  # live groups: two calls in a row with no new lead -> the path is spent
QUALIFIED_STATUSES = frozenset({"assigned", "outreach_selected", "retained_for_future", "campaign_prepared",
                                "exported", "export_pending"})

_SCHEMA = """
CREATE TABLE IF NOT EXISTS batch_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS batch_baseline (kind TEXT NOT NULL, value TEXT NOT NULL, PRIMARY KEY (kind, value));
CREATE TABLE IF NOT EXISTS batch_calls (
    id INTEGER PRIMARY KEY AUTOINCREMENT, group_id TEXT NOT NULL, campaign_id TEXT NOT NULL, term TEXT NOT NULL,
    call_order INTEGER NOT NULL, workflow_run_id TEXT NOT NULL, ledger_id INTEGER, apify_run_id TEXT,
    status TEXT NOT NULL, actual_cost_usd REAL, items_returned INTEGER, excluded_domains_sent INTEGER,
    actor_input_json TEXT NOT NULL, pipeline_run_id TEXT, error TEXT, started_at TEXT NOT NULL, finished_at TEXT);
CREATE TABLE IF NOT EXISTS batch_items (
    call_id INTEGER NOT NULL REFERENCES batch_calls(id), email TEXT, source_record_id TEXT, company_name TEXT,
    company_domain TEXT, job_title TEXT, classification TEXT NOT NULL, domain_was_excluded INTEGER NOT NULL,
    lead_id TEXT);
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _norm(value: str | None) -> str | None:
    value = (value or "").strip().lower()
    return value or None


# --- plan ----------------------------------------------------------------------

def configured_terms(campaign, kd_config) -> set[str]:
    """Every term derivable from the campaign's own keywords + configured
    suffixes, WITHOUT the per-campaign cap (which only limits rotation)."""
    from dataclasses import replace

    uncapped = replace(kd_config, max_terms_per_campaign=10_000)
    return {v.term for v in generate_query_variations(campaign.leadsfinder_keywords.company_keyword_includes, uncapped)}


def known_domains(conn, batch_conn=None, extra_batch_paths=()):
    """2026-10-29: GLOBAL - every company domain held in production (any
    campaign/industry) plus every domain found earlier in this batch
    (leadgen/sourcing/domain_exclusion.py), plus (2026-10-30) every domain
    an earlier isolated batch already paid for. -> ExclusionList."""
    batch = [r[0] for r in batch_conn.execute(
        "SELECT DISTINCT company_domain FROM batch_items WHERE company_domain IS NOT NULL")] if batch_conn else []
    for path in extra_batch_paths:
        if Path(path).exists():
            extra = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
            try:
                batch += [r[0] for r in extra.execute(
                    "SELECT DISTINCT company_domain FROM batch_items WHERE company_domain IS NOT NULL")]
            finally:
                extra.close()
    return build_exclusion_list(conn, batch)


def build_adapter(runner, campaign, term: str, excluded: list[str], actor_id: str, role_filter=None,
                  domain_chunk: list[str] | None = None):
    from scripts.run_location_sourcing_cycle import _KEYWORD_LEADS_FINDER_FIELD_MAP, _campaign_buyer_titles

    if domain_chunk:
        # 2026-11-06 domain group: contacts ONLY at these already-vetted company
        # domains (exact match) - no keyword, no title list, irrelevant functions excluded.
        return KeywordLeadsFinderSource(
            runner, actor_id=actor_id, field_map=_KEYWORD_LEADS_FINDER_FIELD_MAP,
            company_keyword_includes=[], company_name_includes=[],
            canonical_industry=campaign.leadsfinder_keywords.stamp_industry, campaign_id=campaign.campaign_id,
            state=None, title_includes=[], reset_progress=False, max_items=MAX_ITEMS,
            max_total_charge_usd=PER_CALL_CAP_USD, company_keyword_mode=None, company_domain_excludes=excluded,
            company_domain_includes=domain_chunk, **(role_filter or {}))
    if role_filter:
        return KeywordLeadsFinderSource(
            runner, actor_id=actor_id, field_map=_KEYWORD_LEADS_FINDER_FIELD_MAP,
            company_keyword_includes=[term], company_name_includes=[],
            canonical_industry=campaign.leadsfinder_keywords.stamp_industry, campaign_id=campaign.campaign_id,
            state=None, title_includes=[], reset_progress=False, max_items=MAX_ITEMS,
            max_total_charge_usd=PER_CALL_CAP_USD, company_keyword_mode=None, company_domain_excludes=excluded,
            **role_filter)
    return KeywordLeadsFinderSource(
        runner, actor_id=actor_id, field_map=_KEYWORD_LEADS_FINDER_FIELD_MAP,
        company_keyword_includes=[term], company_name_includes=[],
        canonical_industry=campaign.leadsfinder_keywords.stamp_industry, campaign_id=campaign.campaign_id,
        state=None, title_includes=_campaign_buyer_titles(campaign), reset_progress=False,
        max_items=MAX_ITEMS, max_total_charge_usd=PER_CALL_CAP_USD,
        company_keyword_mode=None,  # production default (broad); phrase mode stays off
        company_domain_excludes=excluded,
    )


def preview(conn, campaigns_by_id, kd_config, actor_id: str) -> list[dict]:
    rows = []
    for group, (cid, terms) in GROUPS.items():
        campaign = campaigns_by_id[cid]
        allowed = configured_terms(campaign, kd_config)
        live = is_live_group(group)
        excluded = known_domains(conn, extra_batch_paths=[BATCH_DB] if live else ()).domains
        for order, term in enumerate(terms, 1):
            actor_input = build_adapter(None, campaign, term, excluded, actor_id,
                                        role_filter=LIVE_ROLE_FILTER if live else None)._actor_input()
            shown = {k: v for k, v in actor_input.items() if k not in ("personTitleIncludes", "companyDomainExcludes")}
            if "personTitleIncludes" in actor_input:
                shown["personTitleIncludes"] = f"{len(actor_input['personTitleIncludes'])} buyer titles"
            shown["companyDomainExcludes"] = (f"{len(actor_input.get('companyDomainExcludes', []))} known domains, "
                                              "all campaigns (+ any found earlier in this batch)")
            rows.append({"group": group, "campaign": cid, "order": order, "term": term, "live": live,
                         "term_from_config": normalize_term(term) in allowed, "actor_input": shown})
    return rows


# --- preflight -------------------------------------------------------------------

def preflight_problems(prod_conn, cost_policy, *, group: str, batch_conn, now_local: datetime,
                       keyword_config_path: Path, account_selector, campaigns_by_id, unsettled_costs,
                       resume: bool = False) -> list[str]:
    """`unsettled_costs()` -> {ledger_id: reason} for paid calls whose Apify run
    exists but whose cost has not settled (the reconciler's own `pending`,
    read-only). A call that never reached Apify has no run and keeps counting
    at its estimate - not unsettled."""
    problems: list[str] = []
    kd = load_keyword_discovery_config(keyword_config_path)
    if kd.company_keyword_mode is not None:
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
            problems.append("per-call cap is below the batch's $0.05 - refusing rather than exceeding it")
        failed = [k for k, ok in project_planned_run(prod_conn, budget, planned_calls=4,
                                                     per_call_usd=PER_CALL_CAP_USD)["checks"].items() if not ok]
        if failed:
            problems.append(f"budget projection failed: {failed}")
    try:
        pending = unsettled_costs()
    except Exception as exc:  # noqa: BLE001 - cannot establish costs -> do not spend
        problems.append(f"cost reconciliation unavailable ({type(exc).__name__}) - not spending")
    else:
        if pending is None:
            problems.append("cost reconciliation unavailable - not spending")
        elif pending:
            problems.append(f"{len(pending)} paid call(s) with an unsettled cost - reconcile first: {pending}")
    cid, terms = GROUPS[group]
    allowed = configured_terms(campaigns_by_id[cid], kd)
    for term in terms:
        if normalize_term(term) not in allowed:
            problems.append(f"{cid} {term!r} is not derived from the campaign's configured keywords")
    if batch_conn is not None and not resume and batch_conn.execute(
            "SELECT 1 FROM batch_calls WHERE group_id = ? AND status != 'not_run'", (group,)).fetchone():
        problems.append(f"group {group} already ran - not repeating paid searches")
    if batch_conn is not None and resume:
        open_calls = [r[0] for r in batch_conn.execute(
            "SELECT id FROM batch_calls WHERE group_id = ? AND status NOT IN ('completed', 'not_run')", (group,))]
        if open_calls:
            problems.append(f"group {group} has unfinished call(s) {open_calls} - finish them with --resume-call first")
    return problems


# --- isolated database --------------------------------------------------------------

def ensure_batch_db(prod_conn, path: Path):
    from leadgen.storage.db import connect, init_db

    fresh = not path.exists()
    if fresh:
        target = sqlite3.connect(str(path))
        prod_conn.backup(target)
        target.close()
    conn = connect(path)
    init_db(conn)
    conn.executescript(_SCHEMA)
    if fresh:
        conn.execute("INSERT INTO batch_baseline (kind, value) SELECT DISTINCT 'email', lower(trim(email)) FROM leads "
                     "WHERE email IS NOT NULL AND trim(email) != ''")
        conn.execute("INSERT OR IGNORE INTO batch_baseline (kind, value) SELECT DISTINCT 'source_record_id', "
                     "lower(trim(source_record_id)) FROM lead_sources WHERE source_record_id IS NOT NULL "
                     "AND trim(source_record_id) != ''")
        conn.execute("INSERT INTO batch_meta (key, value) VALUES ('snapshot_at', ?)", (_now(),))
        conn.commit()
    return conn


def ensure_tracking_db(prod_conn, path: Path):
    """LIVE mode (2026-10-30): only the batch_* tracking tables plus a
    baseline of every email / source record already in production - the
    leads themselves go to production."""
    fresh = not path.exists()
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    conn.executescript(_SCHEMA)
    if fresh:
        conn.executemany("INSERT OR IGNORE INTO batch_baseline (kind, value) VALUES ('email', ?)",
                         [(r[0],) for r in prod_conn.execute(
                             "SELECT DISTINCT lower(trim(email)) FROM leads WHERE email IS NOT NULL AND trim(email) != ''")])
        conn.executemany("INSERT OR IGNORE INTO batch_baseline (kind, value) VALUES ('source_record_id', ?)",
                         [(r[0],) for r in prod_conn.execute(
                             "SELECT DISTINCT lower(trim(source_record_id)) FROM lead_sources "
                             "WHERE source_record_id IS NOT NULL AND trim(source_record_id) != ''")])
        conn.execute("INSERT INTO batch_meta (key, value) VALUES ('snapshot_at', ?)", (_now(),))
        conn.commit()
    return conn


def _in_baseline(conn, email, record_id) -> bool:
    return any(value and conn.execute("SELECT 1 FROM batch_baseline WHERE kind = ? AND value = ?",
                                      (kind, value)).fetchone()
               for kind, value in (("email", _norm(email)), ("source_record_id", _norm(record_id))))


def _seen_in_batch(conn, email, record_id) -> str | None:
    row = conn.execute("SELECT lead_id FROM batch_items WHERE (email IS NOT NULL AND email = ?) OR "
                       "(source_record_id IS NOT NULL AND source_record_id = ?) ORDER BY rowid LIMIT 1",
                       (_norm(email), _norm(record_id))).fetchone()
    return None if row is None else (row["lead_id"] or "")


class _StaticAdapter:
    def __init__(self, leads):
        self.leads = leads

    def fetch(self):
        return SourcingResult(status=ProviderStatus.AVAILABLE, leads=list(self.leads))


# --- execution --------------------------------------------------------------------------

@dataclass
class GroupOutcome:
    calls: list[dict] = field(default_factory=list)
    stopped_reason: str | None = None


def _ledger_rows(prod_conn, workflow_run_id):
    return {r.id: r for r in repository.list_apify_paid_budget_calls_for_run(prod_conn, workflow_run_id)}


def execute_group(group: str, *, prod_conn, batch_conn, campaigns, pipeline_config, cost_policy, data_policy,
                  runner_for, reconcile_costs, verification, workflow_run_id: str, actor_id: str,
                  live=None) -> GroupOutcome:
    """live (2026-10-30): None = isolated dry run (the batch database is
    also the pipeline database). Otherwise {"pipeline_conn": production,
    "sheet_writer": the real writer, "role_filter": ..., "extra_batch_paths":
    [...]} - leads go through the production pipeline and are exported."""
    from scripts.run_location_sourcing_cycle import _EmptyContentStore, _NotConfiguredEnrichmentProvider

    by_id = {c.campaign_id: c for c in campaigns}
    cid, terms = GROUPS[group]
    campaign = by_id[cid]
    budget = cost_policy.apify_paid_budgets["token_3"]
    outcome = GroupOutcome()

    batch = next((b for b in BATCHES.values() if group in b["groups"]), None)
    empty_streak = 0
    done_terms = {r[0] for r in batch_conn.execute(
        "SELECT term FROM batch_calls WHERE group_id = ? AND status = 'completed'", (group,))}
    for index, term in enumerate(terms):
        if term in done_terms:
            continue  # already searched and paid for in this group (resumed run) - never repeated
        exclusion = known_domains(prod_conn, batch_conn, (live or {}).get("extra_batch_paths", ()))
        excluded = exclusion.domains
        print(f"  {cid} {term!r}: excluding {len(excluded)} known domain(s) - {exclusion.from_production} in "
              f"production, {exclusion.from_batch} found earlier in this batch, {exclusion.dropped_invalid} "
              "unusable value(s) skipped")
        chunk = ((live or {}).get("domain_chunks") or {}).get(term)
        adapter = build_adapter(runner_for(cid), campaign, term, excluded, actor_id,
                                role_filter=(live or {}).get("role_filter"), domain_chunk=chunk)
        call_id = batch_conn.execute(
            "INSERT INTO batch_calls (group_id, campaign_id, term, call_order, workflow_run_id, status, "
            "excluded_domains_sent, actor_input_json, started_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (group, cid, term, index + 1, workflow_run_id, "started", len(excluded),
             json.dumps(adapter._actor_input(), sort_keys=True), _now())).lastrowid
        batch_conn.commit()

        def _finish(status, **values):
            values.update(status=status, finished_at=_now())
            cols = ", ".join(f"{k} = ?" for k in values)
            batch_conn.execute(f"UPDATE batch_calls SET {cols} WHERE id = ?", (*values.values(), call_id))
            batch_conn.commit()
            outcome.calls.append({"call_id": call_id, "term": term, **values})

        failed = [k for k, ok in project_planned_run(prod_conn, budget, planned_calls=len(terms) - index,
                                                     per_call_usd=PER_CALL_CAP_USD)["checks"].items() if not ok]
        if failed:
            _finish("not_run", error=f"budget check failed before the call: {failed}")
            outcome.stopped_reason = f"budget check failed: {failed}"
            return outcome
        if batch is not None:
            spent = batch_spent_usd(batch_conn, batch["groups"], exclude_call_id=call_id)
            if spent + PER_CALL_CAP_USD > batch["cap_usd"] + 1e-9:
                _finish("not_run", error=f"batch cap: ${spent:.5f} spent + ${PER_CALL_CAP_USD} > ${batch['cap_usd']}")
                outcome.stopped_reason = (f"batch cap ${batch['cap_usd']} would be exceeded "
                                          f"(${spent:.5f} spent, next call up to ${PER_CALL_CAP_USD})")
                return outcome
        unsettled_check = (live or {}).get("unsettled")
        if unsettled_check is not None:
            try:
                pending = unsettled_check()
            except Exception as exc:  # noqa: BLE001 - cannot establish costs -> do not spend
                pending = None
                print(f"  cost reconciliation check failed: {type(exc).__name__}")
            if pending is None or pending:
                _finish("not_run", error=f"cost reconciliation unsettled/unavailable before the call: {pending}")
                outcome.stopped_reason = "an earlier paid call's cost is unsettled (or unknown) - not spending"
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

        reconcile_costs()  # waits (bounded) until the run's cost is SETTLED
        row = _ledger_rows(prod_conn, workflow_run_id)[ledger.id]

        known, excluded_hits = _process_results(
            batch_conn, call_id, result.leads, set(excluded), campaigns=campaigns, pipeline_config=pipeline_config,
            cost_policy=cost_policy, data_policy=data_policy, verification=verification,
            enrichment=_NotConfiguredEnrichmentProvider(), content_store=_EmptyContentStore(),
            pipeline_conn=(live or {}).get("pipeline_conn"), sheet_writer=(live or {}).get("sheet_writer"))
        common = dict(ledger_id=ledger.id, items_returned=adapter.items_returned)
        if row.actual_cost_usd is None:
            _finish("cost_missing", error="cost not settled within the reconciliation timeout", **common)
            outcome.stopped_reason = "actual cost could not be recorded - stopping"
            return outcome
        _finish("completed", actual_cost_usd=row.actual_cost_usd, apify_run_id=row.apify_run_id, **common)

        if adapter.outside_include_hits:  # 2026-11-06 domain groups: results must be at the requested domains
            outcome.stopped_reason = (f"domain include filter not honoured: {adapter.outside_include_hits} result(s) "
                                      "outside the requested domains - remaining calls not made")
            return outcome
        if excluded_hits:  # 2026-11-02: checked after EVERY call, not only the first
            outcome.stopped_reason = (f"domain filter not honoured: {excluded_hits} result(s) at excluded domains "
                                      "- remaining calls not made")
            return outcome
        if index == 0:
            returned = len(result.leads)
            if returned and known / returned > FILTER_MAX_KNOWN_SHARE:
                outcome.stopped_reason = (f"{known}/{returned} results already in the database - the filter is not "
                                          "cutting duplicates; remaining calls not made")
                return outcome
        new = batch_conn.execute("SELECT COUNT(*) FROM batch_items WHERE call_id = ? AND classification = 'new'",
                                 (call_id,)).fetchone()[0]
        empty_streak = 0 if new else empty_streak + 1
        if live is not None and empty_streak >= STOP_AFTER_EMPTY_CALLS:
            outcome.stopped_reason = f"{empty_streak} calls in a row produced no new lead - this path is spent"
            return outcome
    return outcome


def batch_spent_usd(batch_conn, groups, *, exclude_call_id=None) -> float:
    """Spend of every paid call made in these groups: its reconciled actual
    cost, or - when it has none (unsettled, failed, error) - the full per-call
    cap, so an unknown cost can never let the batch overspend."""
    placeholders = ",".join("?" for _ in groups)
    total = 0.0
    for status, actual in batch_conn.execute(
            f"SELECT status, actual_cost_usd FROM batch_calls WHERE group_id IN ({placeholders}) AND id != ? "
            "AND status NOT IN ('not_run', 'blocked')", (*sorted(groups), exclude_call_id or -1)):
        total += actual if actual is not None else PER_CALL_CAP_USD
    return total


def _process_results(batch_conn, call_id, leads, excluded: set[str], *, campaigns, pipeline_config, cost_policy,
                     data_policy, verification, enrichment, content_store, pipeline_conn=None,
                     sheet_writer=None) -> tuple[int, int]:
    """-> (results already known before the batch, results at an excluded domain).
    pipeline_conn/sheet_writer given = LIVE: the production pipeline runs
    (dry_run False) and exports through `sheet_writer`."""
    live = pipeline_conn is not None
    pipeline_conn = pipeline_conn or batch_conn
    to_process, known, excluded_hits = [], 0, 0
    for raw in leads:
        email, record_id = _norm(raw.email), _norm(raw.source_record_id)
        domain = normalize_exclusion_domain(raw.company_domain) or _norm(raw.company_domain)
        was_excluded = int(bool(domain and domain in excluded))
        excluded_hits += was_excluded
        if _in_baseline(batch_conn, email, record_id):
            classification, lead_id = "previously_discovered", None
            known += 1
        else:
            lead_id = _seen_in_batch(batch_conn, email, record_id)
            if lead_id is not None:
                classification = "seen_in_batch"
            else:
                classification, lead_id = "new", None
                to_process.append(raw)
        batch_conn.execute(
            "INSERT INTO batch_items (call_id, email, source_record_id, company_name, company_domain, job_title, "
            "classification, domain_was_excluded, lead_id) VALUES (?,?,?,?,?,?,?,?,?)",
            (call_id, email, record_id, raw.company_name, domain, raw.job_title, classification, was_excluded,
             lead_id or None))
    batch_conn.commit()
    if to_process:
        ver_name, ver_provider, ver_mapping = verification
        run = run_pipeline(
            pipeline_conn, source_adapters=[_StaticAdapter(to_process)], campaigns=campaigns,
            pipeline_config=pipeline_config, cost_policy=cost_policy, data_policy=data_policy,
            enrichment_provider_name="no_real_enrichment_provider_configured", enrichment_provider=enrichment,
            verification_provider_name=ver_name, verification_provider=ver_provider,
            verification_status_mapping=ver_mapping, content_store=content_store,
            sheet_writer=sheet_writer if live else InMemorySheetWriter(), dry_run=not live,
        )
        batch_conn.execute("UPDATE batch_calls SET pipeline_run_id = ? WHERE id = ?", (run.run_id, call_id))
        for raw in to_process:
            lead = ((repository.find_lead_by_source_record(pipeline_conn, raw.source, raw.source_record_id)
                     if raw.source_record_id else None) or repository.find_lead_by_email(pipeline_conn, _norm(raw.email)))
            if lead is not None:
                batch_conn.execute("UPDATE batch_items SET lead_id = ? WHERE call_id = ? AND email = ? "
                                   "AND classification = 'new'", (lead.lead_id, call_id, _norm(raw.email)))
        batch_conn.commit()
    return known, excluded_hits


def resume_call(call_id: int, *, prod_conn, batch_conn, transport, token: str, campaigns, pipeline_config,
                cost_policy, data_policy, verification, live) -> dict:
    """2026-10-30: finish a call whose process stopped after the PAID Actor
    run completed. Its results are read back from Apify's stored dataset
    (free GETs - no Actor is started), parsed by the same adapter, and
    processed exactly as execute_group() would have. Production dedup keeps
    anything already inserted from being inserted or exported twice."""
    from scripts.run_location_sourcing_cycle import _EmptyContentStore, _NotConfiguredEnrichmentProvider
    from leadgen.sourcing.apify_client import BASE_URL
    from leadgen.sourcing.apify_company_discovery import ApifyRunResult

    call = batch_conn.execute("SELECT * FROM batch_calls WHERE id = ?", (call_id,)).fetchone()
    if call is None or call["status"] == "completed":
        raise SystemExit(f"call {call_id}: nothing to resume")
    rows = list(_ledger_rows(prod_conn, call["workflow_run_id"]).values())
    if len(rows) != 1 or rows[0].actual_cost_usd is None or not rows[0].apify_run_id:
        raise SystemExit(f"call {call_id}: no single settled ledger row with an Apify run - not resumable")
    ledger = rows[0]
    headers = {"Authorization": f"Bearer {token}"}
    run = transport.request("GET", f"{BASE_URL}/actor-runs/{ledger.apify_run_id}", headers=headers, params={},
                            json_body=None).json_body["data"]
    items = transport.request("GET", f"{BASE_URL}/datasets/{run['defaultDatasetId']}/items", headers=headers,
                              params={"clean": "true"}, json_body=None).json_body
    by_id = {c.campaign_id: c for c in campaigns}

    class _Stored:
        def run(self, actor_id, actor_input, *, max_items, max_total_charge_usd):
            return ApifyRunResult(201, items)

    excluded = json.loads(call["actor_input_json"]).get("companyDomainExcludes", [])
    adapter = build_adapter(_Stored(), by_id[call["campaign_id"]], call["term"], excluded, "stored",
                            role_filter=(live or {}).get("role_filter"))
    result = adapter.fetch()
    batch_conn.execute("DELETE FROM batch_items WHERE call_id = ?", (call_id,))  # this call's own tracking rows
    batch_conn.commit()
    known, excluded_hits = _process_results(
        batch_conn, call_id, result.leads, set(excluded), campaigns=campaigns, pipeline_config=pipeline_config,
        cost_policy=cost_policy, data_policy=data_policy, verification=verification,
        enrichment=_NotConfiguredEnrichmentProvider(), content_store=_EmptyContentStore(),
        pipeline_conn=(live or {}).get("pipeline_conn"), sheet_writer=(live or {}).get("sheet_writer"))
    batch_conn.execute("UPDATE batch_calls SET status = 'completed', ledger_id = ?, apify_run_id = ?, "
                       "actual_cost_usd = ?, items_returned = ?, finished_at = ?, error = ? WHERE id = ?",
                       (ledger.id, ledger.apify_run_id, ledger.actual_cost_usd, adapter.items_returned, _now(),
                        "resumed from Apify's stored dataset after the process stopped", call_id))
    batch_conn.commit()
    return {"call_id": call_id, "items": adapter.items_returned, "known": known, "excluded_hits": excluded_hits,
            "cost_usd": ledger.actual_cost_usd}


# --- report ---------------------------------------------------------------------------

def build_report(batch_conn, campaigns, pipeline_conn=None) -> dict:
    by_id = {c.campaign_id: c for c in campaigns}
    leads_conn = pipeline_conn or batch_conn
    calls = []
    for call in batch_conn.execute("SELECT * FROM batch_calls ORDER BY id").fetchall():
        items = batch_conn.execute("SELECT * FROM batch_items WHERE call_id = ?", (call["id"],)).fetchall()
        outcome = {"qualified": 0, "verified": 0, "reasons": {}, "qualified_leads": []}
        for it in items:
            if it["classification"] != "new" or not it["lead_id"]:
                continue
            lead = repository.get_lead(leads_conn, it["lead_id"])
            if lead is None:
                continue
            if lead.email_verification_status == "verified":
                outcome["verified"] += 1
            current = {a.campaign_id: a for a in repository.list_current_assignments(leads_conn, lead.lead_id)}
            target = current.get(call["campaign_id"])
            if target is not None and target.assignment_status in QUALIFIED_STATUSES:
                outcome["qualified"] += 1
                outcome["qualified_leads"].append(f"{lead.company_name} ({lead.company_domain}) - {lead.job_title}")
            else:
                reason = ((target.score_breakdown or {}).get("rejected_reason") if target is not None else None) or \
                    f"lead {lead.status}; email {lead.email_verification_status}"
                outcome["reasons"][reason] = outcome["reasons"].get(reason, 0) + 1
        n = len(items)
        known = sum(it["classification"] == "previously_discovered" for it in items)
        calls.append({
            "group": call["group_id"], "campaign": call["campaign_id"], "term": call["term"], "status": call["status"],
            "cost_usd": call["actual_cost_usd"], "returned": n, "excluded_domains_sent": call["excluded_domains_sent"],
            "results_at_excluded_domains": sum(it["domain_was_excluded"] for it in items),
            "previously_known": known, "known_share": round(known / n, 3) if n else None,
            "new": sum(it["classification"] == "new" for it in items),
            "seen_in_batch": sum(it["classification"] == "seen_in_batch" for it in items),
            **outcome, "error": call["error"],
        })
    paid = [c for c in calls if c["status"] == "completed"]
    cost = round(sum(c["cost_usd"] or 0 for c in paid), 5)
    qualified = sum(c["qualified"] for c in paid)
    return {"calls": calls, "totals": {
        "paid_calls": len(paid), "cost_usd": cost, "returned": sum(c["returned"] for c in paid),
        "previously_known": sum(c["previously_known"] for c in paid), "new": sum(c["new"] for c in paid),
        "verified": sum(c["verified"] for c in paid), "qualified": qualified,
        "qualified_per_paid_call": round(qualified / len(paid), 2) if paid else None,
        "cost_per_qualified_usd": round(cost / qualified, 4) if qualified else None,
        "campaigns_known": sorted(by_id)}}


# --- main -------------------------------------------------------------------------------

def main(argv=None) -> int:
    from dotenv import load_dotenv

    from leadgen.campaigns.loader import load_campaigns, load_cost_policy, load_data_policy, load_pipeline_config
    from leadgen.common.apify_cost_reconciliation import reconcile_paid_account
    from leadgen.common.apify_paid_budget import BudgetGuardedApifyRunner
    from leadgen.common.cost_policy import evaluate_provider
    from leadgen.sourcing.apify_client import (
        ApifyClient, RequestsHttpTransport, refresh_apify_budget_pool, select_apify_account,
    )
    from leadgen.sourcing.apify_company_discovery import RealApifyRunner
    from leadgen.storage.db import connect
    from scripts.run_phrase_mode_comparison_20261027 import (
        _free_verification_chain, pipeline_config_actor_id, single_attempt_client,
    )

    parser = argparse.ArgumentParser()
    parser.add_argument("--group", choices=sorted(GROUPS))
    parser.add_argument("--execute", action="store_true", help="make the group's 4 PAID calls (needs authorization)")
    parser.add_argument("--report", action="store_true")
    parser.add_argument("--resume", action="store_true", help="continue a group, skipping its completed terms")
    parser.add_argument("--resume-call", type=int, help="finish an interrupted call from Apify's stored results (free)")
    parser.add_argument("--live", action="store_true",
                        help="2026-10-30: production pipeline + export for the *L groups (needs authorization)")
    args = parser.parse_args(argv)
    if args.group and args.live != is_live_group(args.group):
        parser.error("the *L groups run only with --live, and --live only with an *L group")
    tracking_path = LIVE_DB if args.live else BATCH_DB
    load_dotenv(REPO_ROOT / ".env")
    config_dir = REPO_ROOT / "config"
    _, campaigns = load_campaigns(config_dir / "campaigns.yaml")
    by_id = {c.campaign_id: c for c in campaigns}
    pipeline_config = load_pipeline_config(config_dir / "pipeline.yaml")
    cost_policy = load_cost_policy(config_dir / "cost_policy.yaml")
    data_policy = load_data_policy(config_dir / "data_policy.yaml")
    kd = load_keyword_discovery_config(config_dir / "keyword_discovery.yaml")
    actor_id = pipeline_config_actor_id()

    def unsettled():
        # free and read-only: Apify run list/detail GETs matched against the ledger
        # on a read-only connection (apply=False writes nothing, waits for nothing)
        import os

        from leadgen.common.apify_cost_reconciliation import reconcile_account
        from leadgen.common.apify_paid_budget import _current_period_start

        token = os.environ.get("APIFY_API_TOKEN_3")
        budget = cost_policy.apify_paid_budgets.get("token_3")
        if not token or budget is None:
            return None
        start = _current_period_start(budget, datetime.now(timezone.utc).date())
        since = datetime.combine(start, datetime.min.time(), tzinfo=timezone.utc).isoformat()
        ro = sqlite3.connect(f"file:{PROD_DB}?mode=ro", uri=True)
        ro.row_factory = sqlite3.Row
        try:
            return reconcile_account(ro, ApifyClient(token, RequestsHttpTransport(timeout_seconds=30)),
                                     account_label=budget.account_label, since_iso=since, apply=False).pending
        finally:
            ro.close()

    if args.report and args.live:
        tracking = sqlite3.connect(str(LIVE_DB))
        tracking.row_factory = sqlite3.Row
        report = build_report(tracking, campaigns, pipeline_conn=connect(PROD_DB))
        LIVE_REPORT = REPO_ROOT / "Docs" / "sourcing" / "replenishment_live_20261030.md"
        LIVE_REPORT.write_text("# Live replenishment 2026-10-30\n\n```json\n" + json.dumps(report, indent=1)
                               + "\n```\n", encoding="utf-8")
        print(json.dumps(report["totals"], indent=1))
        return 0
    if args.report:
        report = build_report(connect(BATCH_DB), campaigns)
        REPORT_PATH.write_text("# Replenishment batch 2026-10-28\n\n```json\n" + json.dumps(report, indent=1)
                               + "\n```\n", encoding="utf-8")
        print(json.dumps(report["totals"], indent=1))
        return 0

    if args.resume_call is not None:
        import os

        from leadgen import config as leadgen_config
        from leadgen.export.google_sheets_gspread import GoogleSheetsWriter

        if not args.live:
            parser.error("--resume-call is only for live groups")
        for lock in LOCK_PATHS:
            if lock.exists():
                print(f"STOP: production run lock present: {lock.name}")
                return 2
        prod_conn = connect(PROD_DB)
        tracking = sqlite3.connect(str(LIVE_DB))
        tracking.row_factory = sqlite3.Row
        locks = [RunLock(p) for p in LOCK_PATHS]
        for lock in locks:
            lock.acquire()
        try:
            selection = select_apify_account(prod_conn, cost_policy)
            live = {"pipeline_conn": prod_conn,
                    "sheet_writer": GoogleSheetsWriter(leadgen_config.google_sheets_credentials_file()),
                    "role_filter": LIVE_ROLE_FILTER, "extra_batch_paths": [BATCH_DB]}
            out = resume_call(args.resume_call, prod_conn=prod_conn, batch_conn=tracking,
                              transport=RequestsHttpTransport(timeout_seconds=60), token=os.environ["APIFY_API_TOKEN_3"],
                              campaigns=campaigns, pipeline_config=pipeline_config, cost_policy=selection.cost_policy,
                              data_policy=data_policy, verification=_free_verification_chain(prod_conn, selection.cost_policy),
                              live=live)
        finally:
            for lock in reversed(locks):
                lock.release()
        print(json.dumps(out))
        return 0

    prod_ro = sqlite3.connect(f"file:{PROD_DB}?mode=ro", uri=True)
    prod_ro.row_factory = sqlite3.Row
    if not args.execute:
        print(json.dumps(preview(prod_ro, by_id, kd, actor_id), indent=1))
        if args.group:
            batch_conn = None
            if tracking_path.exists():
                batch_conn = sqlite3.connect(str(tracking_path))
                batch_conn.row_factory = sqlite3.Row
                batch_conn.executescript(_SCHEMA)
            problems = preflight_problems(prod_ro, cost_policy, group=args.group, batch_conn=batch_conn,
                                          now_local=datetime.now(), keyword_config_path=config_dir / "keyword_discovery.yaml",
                                          account_selector=select_apify_account, campaigns_by_id=by_id,
                                          unsettled_costs=unsettled, resume=args.resume)
            print("PREFLIGHT " + ("OK" if not problems else "FAIL: " + "; ".join(problems)))
        print("(preview only - no paid call made)")
        return 0
    if args.group is None:
        parser.error("--execute needs --group")

    prod_conn = connect(PROD_DB)
    batch_conn = None
    if tracking_path.exists():
        batch_conn = sqlite3.connect(str(tracking_path))
        batch_conn.row_factory = sqlite3.Row
        batch_conn.executescript(_SCHEMA)
    problems = preflight_problems(prod_conn, cost_policy, group=args.group, batch_conn=batch_conn,
                                  now_local=datetime.now(), keyword_config_path=config_dir / "keyword_discovery.yaml",
                                  account_selector=select_apify_account, campaigns_by_id=by_id,
                                  unsettled_costs=unsettled, resume=args.resume)
    if not evaluate_provider(KeywordLeadsFinderSource.NAME, cost_policy).allowed:
        problems.append("cost policy blocks apify_keyword_leads_finder")
    if problems:
        for p in problems:
            print(f"  PREFLIGHT FAIL: {p}")
        return 2

    locks = [RunLock(p) for p in LOCK_PATHS]
    for lock in locks:
        lock.acquire()
    try:
        selection = select_apify_account(prod_conn, cost_policy)
        if selection.quota_account != PAID_ACCOUNT:
            print(f"STOP: account {selection.quota_account!r} selected, not {PAID_ACCOUNT!r}")
            return 2
        client = single_attempt_client(selection.api_token, RequestsHttpTransport())
        refresh_apify_budget_pool(prod_conn, client, quota_account=PAID_ACCOUNT)
        batch_conn = ensure_tracking_db(prod_conn, LIVE_DB) if args.live else ensure_batch_db(prod_conn, BATCH_DB)
        label = next((f"live_{k}" for k, b in BATCHES.items() if args.group in b["groups"]),
                     "live_20261030" if args.live else "20261028")
        workflow_run_id = f"replenish_{label}_g{args.group}_{uuid.uuid4().hex[:8]}"
        budget = selection.cost_policy.apify_paid_budgets["token_3"]

        def runner_for(campaign_id):
            return BudgetGuardedApifyRunner(RealApifyRunner(client), prod_conn, budget, selection.cost_policy,
                                            run_id=workflow_run_id, workflow_name=WORKFLOW_NAME,
                                            campaign_id=campaign_id, task=LEDGER_TASK)

        def reconcile_costs():
            _, problem = reconcile_paid_account(prod_conn, selection.cost_policy, apply=True)
            if problem:
                print(f"  cost reconciliation problem: {problem}")

        live = None
        if args.live:
            from leadgen import config as leadgen_config
            from leadgen.export.google_sheets_gspread import GoogleSheetsWriter

            live = {"pipeline_conn": prod_conn,
                    "sheet_writer": GoogleSheetsWriter(leadgen_config.google_sheets_credentials_file()),
                    "role_filter": LIVE_ROLE_FILTER, "extra_batch_paths": [BATCH_DB],
                    "unsettled": unsettled}  # re-checked before every paid call
        outcome = execute_group(
            args.group, prod_conn=prod_conn, batch_conn=batch_conn, campaigns=campaigns,
            pipeline_config=pipeline_config, cost_policy=selection.cost_policy, data_policy=data_policy,
            runner_for=runner_for, reconcile_costs=reconcile_costs,
            verification=_free_verification_chain(prod_conn if args.live else batch_conn, selection.cost_policy),
            workflow_run_id=workflow_run_id, actor_id=actor_id, live=live)
    finally:
        for lock in reversed(locks):
            lock.release()
    for call in outcome.calls:
        print(f"  {call['term']!r}: {call['status']} cost={call.get('actual_cost_usd')} "
              f"returned={call.get('items_returned')} {call.get('error') or ''}")
    if outcome.stopped_reason:
        print(f"STOPPED: {outcome.stopped_reason}")
        return 3
    print(f"group {args.group} completed (workflow {workflow_run_id})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
