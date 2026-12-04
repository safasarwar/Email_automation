"""Releases the 2026-12-02 client-approved website-reviewed leads (held-back
Soap & Bath / Candles leads whose company website shows they make their own
products).

Input: data/audits/website_review_decisions_20261202.txt
    domain | campaign | what the website shows

For every UNMATCHED, verified, unsuppressed lead on a listed domain:
  1. records a QUALIFIED qualification_review for the listed campaign
     (leadgen/verification/qualification.py record_review - append-only;
     a review only resolves NEEDS_REVIEW, it can never overturn an automatic
     REJECTED);
  2. refreshes the company's homepage evidence through the pipeline's own
     gather_business_evidence() (free; cost-policy gated) - the review is
     applied there, so the lead only qualifies if the fresh automatic
     decision is NEEDS_REVIEW or QUALIFIED;
  3. only if the listed campaign is now QUALIFIED: re-verifies the email if it
     is past the TTL (FREE verifiers only - the paid BounceVerify leg is
     removed and de-authorized in memory, exactly as
     scripts/run_reverify_stuck_leads.py), and, only if freshly verified,
     re-routes under the current rules (_reroute_under_current_rules).
Nothing is exported here: the next outreach cycle exports through every
existing gate (verification, suppression, cross-campaign, qualification).

Default: read-only plan (no network, no writes). --apply performs 1-3.
Holds both the outreach and sourcing run locks.

Usage: .venv/Scripts/python.exe scripts/release_website_reviewed_leads_20261202.py [--apply]
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from dotenv import load_dotenv  # noqa: E402

load_dotenv(REPO_ROOT / ".env")

from leadgen.campaigns.loader import load_campaigns, load_cost_policy, load_pipeline_config  # noqa: E402
from leadgen.campaigns.validate import ConfigValidationError, run_startup_validation  # noqa: E402
from leadgen.common.run_lock import RunLock, RunLockHeld  # noqa: E402
from leadgen.observability.run_log import RunCounters, finish_run, start_run  # noqa: E402
from leadgen.pipeline import _reroute_under_current_rules  # noqa: E402
from leadgen.storage import repository  # noqa: E402
from leadgen.storage.db import connect, init_db  # noqa: E402
from leadgen.verification.business_evidence import gather_business_evidence  # noqa: E402
from leadgen.verification.email_verify import needs_verification, verify_email  # noqa: E402
from leadgen.verification.qualification import NEEDS_REVIEW, QUALIFIED, current_decision, record_review  # noqa: E402
from dataclasses import replace  # noqa: E402
from leadgen.common.ids import now_iso  # noqa: E402

REVIEWER = "Claude website review (client-approved, 2026-12-02)"
DECISIONS = REPO_ROOT / "data" / "audits" / "website_review_decisions_20261202.txt"


def _load(name):
    spec = importlib.util.spec_from_file_location(f"_{name}", REPO_ROOT / "scripts" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def parse(path: Path) -> list[tuple[str, str, str]]:
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip() and not line.startswith("#"):
            domain, cid, shows = [p.strip() for p in line.split("|", 2)]
            out.append((domain.lower(), cid, shows))
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--decisions", default=str(DECISIONS),
                    help="decisions file (default: the 2026-12-02 soap/candle file)")
    args = ap.parse_args()
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass

    config_dir = REPO_ROOT / "config"
    _, campaigns = load_campaigns(config_dir / "campaigns.yaml")
    campaigns_by_id = {c.campaign_id: c for c in campaigns}
    pipeline_config = load_pipeline_config(config_dir / "pipeline.yaml")
    reverify = _load("run_reverify_stuck_leads")
    cost_policy = reverify._free_only_policy(load_cost_policy(config_dir / "cost_policy.yaml"))
    try:
        run_startup_validation(campaigns, pipeline_config, ["GOOGLE_SHEETS_CREDENTIALS_FILE"], cost_policy=cost_policy)
    except ConfigValidationError as exc:
        print(f"FATAL: configuration invalid - nothing processed: {exc.errors}")
        return 2
    decisions = parse(Path(args.decisions))
    for _, cid, _ in decisions:
        if cid not in campaigns_by_id:
            print(f"FATAL: unknown campaign {cid} in decisions file")
            return 2

    cycle = _load("run_location_sourcing_cycle")
    outreach = _load("run_outreach_cycle")
    locks, held = [RunLock(outreach._LOCK_PATH), RunLock(cycle._LOCK_PATH)], []
    try:
        for lock in locks:
            lock.acquire()
            held.append(lock)
    except RunLockHeld as exc:
        print(f"NOTE: a scheduled cycle is running ({exc}) - try again later. Nothing processed.")
        for lock in held:
            lock.release()
        return 0

    ttl = pipeline_config.email_verification_ttl_days
    results = []
    try:
        conn = connect(REPO_ROOT / "data" / "leadgen.db")
        init_db(conn)
        provider_name = provider = mapping = None
        run = None
        if args.apply:
            provider_name, provider, mapping = cycle._build_verification_provider(
                conn, cost_policy, pipeline_config.verification_mode)
            if hasattr(provider, "bounceverify_provider"):
                provider.bounceverify_provider = None  # free verifiers only
            run = start_run(conn, pipeline_version=pipeline_config.pipeline_version,
                            config_version=pipeline_config.pipeline_version, dry_run=False)
        for domain, cid, shows in decisions:
            lead_ids = [r[0] for r in conn.execute(
                "SELECT lead_id FROM leads WHERE lower(replace(company_domain, 'www.', '')) = ? "
                "AND status = 'unmatched' AND suppressed = 0 AND email_verification_status = 'verified'", (domain,))]
            if not lead_ids:
                results.append({"domain": domain, "campaign": cid, "result": "no_matching_unmatched_lead"})
                continue
            for lead_id in lead_ids:
                lead = repository.get_lead(conn, lead_id)
                rec = {"domain": domain, "campaign": cid, "lead_id": lead_id, "email": lead.verified_email,
                       "verification_stale": needs_verification(lead, ttl)}
                if not args.apply:
                    rec["result"] = "would_review_and_refresh"
                    results.append(rec)
                    continue
                dup = conn.execute("SELECT 1 FROM qualification_reviews WHERE lead_id=? AND campaign_id=? AND decision=? "
                                   "AND reviewed_by=?", (lead_id, cid, QUALIFIED, REVIEWER)).fetchone()
                if not dup:
                    record_review(conn, lead_id=lead_id, campaign_id=cid, decision=QUALIFIED,
                                  reason="company website shows it makes its own products for this campaign",
                                  evidence=f"https://{domain}/ - {shows}", reviewed_by=REVIEWER)
                lead = gather_business_evidence(conn, lead, campaigns, cost_policy, run_id=run.run_id)
                q = ((lead.business_evidence or {}).get("qualification") or {}).get(cid) or {}
                if q.get("outcome") != QUALIFIED and lead.business_evidence:
                    # Evidence was already current, so gather_business_evidence() skipped the
                    # refresh and never applied the new review (or a rule fix since the stored
                    # decision - 2026-12-03 nonprofit fix). Recompute this campaign's decision
                    # exactly as the export gate does (cached evidence + review); a decision
                    # the current rules still reject stays rejected.
                    d = current_decision(conn, lead, campaigns_by_id[cid])
                    if d.outcome == QUALIFIED:
                        ev = dict(lead.business_evidence)
                        ev["qualification"] = {**(ev.get("qualification") or {}), cid: d.to_dict()}
                        lead = replace(lead, business_evidence=ev, updated_at=now_iso())
                        repository.update_lead(conn, lead)
                        q = d.to_dict()
                rec["evidence_status"] = (lead.business_evidence or {}).get("status")
                rec["qualification"] = q.get("outcome")
                if q.get("outcome") != QUALIFIED:
                    rec["result"] = "not_released_qualification_" + str(q.get("outcome"))
                    rec["reason"] = (q.get("reason") or "")[:160]
                    results.append(rec)
                    continue
                if needs_verification(lead, ttl):
                    lead = verify_email(conn, lead, provider_name=provider_name, provider=provider,
                                        cost_policy=cost_policy, status_mapping=mapping, ttl_days=ttl,
                                        config_version=pipeline_config.pipeline_version, run_id=run.run_id)
                rec["verification"] = lead.email_verification_status
                if lead.email_verification_status != "verified" or lead.suppressed or needs_verification(lead, ttl):
                    rec["result"] = "not_released_verification_" + str(lead.email_verification_status)
                    results.append(rec)
                    continue
                lead = _reroute_under_current_rules(conn, lead, campaigns_by_id, pipeline_config,
                                                    run_id=run.run_id, cost_policy=cost_policy)
                assigned = [a.campaign_id for a in repository.list_campaign_assignments(conn, lead_id)
                            if a.run_id == run.run_id and a.assignment_status == "assigned"]
                rec["status_after"] = lead.status
                rec["assigned_now"] = assigned
                rec["result"] = "released" if cid in assigned else "rerouted_but_not_assigned_to_target"
                results.append(rec)
        if run is not None:
            run = finish_run(conn, run, status="completed", counters=RunCounters())
            run.counts = {**run.counts, "cycle_type": "website_review_release_20261202"}
            repository.update_run(conn, run)
    finally:
        for lock in held:
            lock.release()

    summary = {}
    for r in results:
        summary[r["result"]] = summary.get(r["result"], 0) + 1
    for r in results:
        print(json.dumps(r, ensure_ascii=False))
    print(json.dumps({"applied": args.apply, "summary": summary}, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
