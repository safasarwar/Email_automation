"""2026-10-30: a SMALL, controlled re-check of homepage evidence for leads
whose website could not be read only because of a TEMPORARY failure
(HTTP 429 / 5xx / timeout) - never an indiscriminate retry of old failures.

Selected (all must hold): verified + inside the freshness window, not
suppressed, no open manual-review entry, lead status 'unmatched', stored
evidence status temporary (fetch_failed / rate_limited - never 401/403,
robots.txt disallow or robots unreadable), a US company domain (not .au/.uk
etc. - every campaign is USA-only), at most --limit leads, oldest failure
first.

Each site is requested through the normal HomepageFetcher, so its retry
policy applies (config/homepage_classifier.yaml fetch.retry_*): a site still
inside its backoff, or at its attempt limit, is NOT requested. Requests are
paced --pause seconds apart, one domain at a time; robots.txt is respected.
Free (cost-policy gate homepage_evidence_live_qualification).

Default: evidence only - the result is stored on the lead (provider_cache +
leads.business_evidence_json, exactly what the pipeline itself stores) and
the leads that would now qualify are listed. Nothing is routed, assigned or
exported. --reroute (needs separate approval): re-routes ONLY the leads whose
fresh evidence is "relevant", under the current rules (the pipeline's own
_reroute_under_current_rules); the next outreach cycle would then export
them through every existing gate.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from leadgen.campaigns.loader import load_campaigns, load_cost_policy, load_pipeline_config  # noqa: E402
from leadgen.storage import repository  # noqa: E402
from leadgen.storage.db import connect, init_db  # noqa: E402
from leadgen.suppression.suppression_list import check_suppression  # noqa: E402
from leadgen.verification import business_evidence  # noqa: E402
from leadgen.verification.homepage_evidence import (  # noqa: E402
    TRANSIENT_FETCH_STATUSES,
    HomepageFetcher,
    load_classifier_config,
)

PROD_DB = REPO_ROOT / "data" / "leadgen.db"
LOCK_PATHS = [REPO_ROOT / "data" / "locks" / "pipeline.lock", REPO_ROOT / "data" / "locks" / "daily_lead_supply.lock"]
NON_US_SUFFIXES = (".au", ".uk", ".ca", ".nz", ".ie", ".de", ".fr", ".in")


def select_candidates(conn, *, ttl_days: int, now: datetime, limit: int) -> list[tuple]:
    rows = conn.execute(
        "SELECT lead_id, company_name, company_domain, industry, email, email_verified_at, business_evidence_json "
        "FROM leads WHERE status = 'unmatched' AND email_verification_status = 'verified' AND suppressed = 0 "
        "AND business_evidence_json IS NOT NULL").fetchall()
    out = []
    for lead_id, company, domain, industry, email, verified_at, ev_json in rows:
        ev = json.loads(ev_json)
        if ev.get("status") not in TRANSIENT_FETCH_STATUSES or "HTTP 40" in (ev.get("reason") or ""):
            continue  # only temporary failures; a 401/403 is access denial
        if not domain or domain.lower().endswith(NON_US_SUFFIXES):
            continue
        if not verified_at or now - datetime.fromisoformat(verified_at) > timedelta(days=ttl_days):
            continue
        if repository.has_open_quarantine_entry(conn, lead_id):
            continue
        if check_suppression(conn, email=email, company_domain=domain)[0]:
            continue
        out.append((ev.get("checked_at") or "", lead_id, company, domain, industry))
    return sorted(out)[:limit]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--limit", type=int, default=8)
    parser.add_argument("--pause", type=float, default=15.0, help="seconds between two sites")
    parser.add_argument("--reroute", action="store_true", help="re-route leads whose evidence is now relevant")
    args = parser.parse_args()

    for lock in LOCK_PATHS:
        if lock.exists():
            print(f"STOP: production run lock present: {lock.name} - nothing done.")
            return 2
    config_dir = REPO_ROOT / "config"
    _, campaigns = load_campaigns(config_dir / "campaigns.yaml")
    campaigns_by_id = {c.campaign_id: c for c in campaigns}
    pipeline_config = load_pipeline_config(config_dir / "pipeline.yaml")
    cost_policy = load_cost_policy(config_dir / "cost_policy.yaml")
    now = datetime.now(timezone.utc)

    conn = connect(PROD_DB)
    init_db(conn)
    try:
        candidates = select_candidates(conn, ttl_days=pipeline_config.email_verification_ttl_days, now=now,
                                       limit=args.limit)
        print(f"{len(candidates)} lead(s) selected (limit {args.limit})")
        fetcher = HomepageFetcher(conn, load_classifier_config(business_evidence.CONFIG_PATH))
        results, relevant = [], []
        for i, (_, lead_id, company, domain, industry) in enumerate(candidates):
            before = fetcher.network_requests
            lead = business_evidence.gather_business_evidence(
                conn, repository.get_lead(conn, lead_id), campaigns, cost_policy, fetcher=fetcher)
            ev = lead.business_evidence or {}
            requested = fetcher.network_requests - before
            results.append({"company": company, "domain": domain, "industry": industry, "requests": requested,
                            "status": ev.get("status"), "outcome": ev.get("outcome"), "reason": ev.get("reason"),
                            "attempts": ev.get("attempts"), "retry_after": ev.get("retry_after"),
                            "title": ev.get("title")})
            print(json.dumps(results[-1]))
            if ev.get("outcome") == "relevant":
                relevant.append(lead_id)
            if requested and i < len(candidates) - 1:
                time.sleep(args.pause)

        if args.reroute and relevant:
            from leadgen.observability.run_log import start_run
            from leadgen.pipeline import _reroute_under_current_rules

            run = start_run(conn, pipeline_version=pipeline_config.pipeline_version, config_version=None,
                            dry_run=False)
            for lead_id in relevant:
                lead = _reroute_under_current_rules(conn, repository.get_lead(conn, lead_id), campaigns_by_id,
                                                    pipeline_config, run_id=run.run_id, cost_policy=cost_policy)
                print(f"rerouted {lead.company_name}: " + json.dumps(
                    {a.campaign_id: a.assignment_status for a in repository.list_current_assignments(conn, lead_id)
                     if a.campaign_id}))
        summary = {
            "selected": len(candidates),
            "requested": sum(1 for r in results if r["requests"]),
            "skipped_in_backoff": sum(1 for r in results if not r["requests"]),
            "relevant": len(relevant),
            "by_status": {s: sum(1 for r in results if r["status"] == s) for s in {r["status"] for r in results}},
            "rerouted": len(relevant) if args.reroute else 0,
        }
        print("summary: " + json.dumps(summary))
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
