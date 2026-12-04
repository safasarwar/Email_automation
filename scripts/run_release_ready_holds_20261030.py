"""2026-10-30: release EXACTLY the five review holds the client approved as
"Ready" (Docs/reviews/2026-10-30_held_leads_review.md) and export them
through the existing outreach/export path - nothing else.

Each lead is identified by its stable lead_id + expected domain + campaign
(never a sheet row). Before anything is written, every lead is re-checked:

  * an open manual-review entry exists for it (the one being released);
  * its domain and campaign are the reviewed ones; the reviewed campaign's
    latest assignment is still 'assigned'; no OTHER campaign holds a live
    (non-rejected) assignment for it (no conflicting assignment);
  * email verified, the verified address is the current email, and the
    result is inside the configured freshness window;
  * neither email nor domain is suppressed;
  * no export record already exists for that (lead, campaign);
  * no other non-duplicate lead carries the same email (no duplicate);
  * FRESH homepage evidence (the free, robots.txt-respecting classifier) is
    still "relevant", and the pair passes today's routing rules
    (router.passes_current_routing_rules - the same re-check the daily
    outreach cycle applies to a waiting pair).

A lead failing any check stays held and is reported with the reason.

Default: report only, run on a throw-away COPY of the database (the
evidence check stores its result on the lead, so even that write never
reaches production in report mode). --apply: backs up production, then per
passing lead resolves its review entry (note records the checks + previous
lead status), restores lead status 'assigned', and calls
run_outreach_cycle_for_lead() - the existing selection -> preparation ->
export_lead() path with its own verification/suppression gates - writing
through the real GoogleSheetsWriter. Export results are read back from
export_records afterwards. Idempotent: a lead with no open entry is skipped.
"""

from __future__ import annotations

import argparse
import json
import shutil
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from leadgen import config as leadgen_config  # noqa: E402
from leadgen.campaigns.router import passes_current_routing_rules  # noqa: E402
from leadgen.campaigns.loader import load_campaigns, load_cost_policy, load_pipeline_config  # noqa: E402
from leadgen.quarantine.review_queue import list_open, resolve  # noqa: E402
from leadgen.storage import repository  # noqa: E402
from leadgen.storage.db import connect, init_db  # noqa: E402
from leadgen.suppression.suppression_list import check_suppression  # noqa: E402
from leadgen.verification.business_evidence import gather_business_evidence  # noqa: E402

PROD_DB = REPO_ROOT / "data" / "leadgen.db"
LOCK_PATHS = [REPO_ROOT / "data" / "locks" / "pipeline.lock", REPO_ROOT / "data" / "locks" / "daily_lead_supply.lock"]

# (lead_id, expected domain, reviewed campaign) - the client-approved Ready list only.
READY = [
    ("44ce5bd2136c4959bd786081f648cfd9", "oregonsoapcompany.com", "camp-08"),   # Oregon Soap Company
    ("5109596ce0e944d78e5fe0f7895145ed", "barncandles.com", "camp-07"),         # Barn Candle Company
    ("bfd29a1098d64f6e8be912409e825d65", "kalamazoocandle.com", "camp-07"),     # Kalamazoo Candle Company
    ("a110f7e088f54a8e8bcdb944b15aa162", "candlewarmers.com", "camp-07"),       # Candle Warmers Etc.
    ("6ba95676ab464a108ced7f61d5639e84", "renegadecandles.com", "camp-07"),     # Renegade Candles
]
LIVE = ("assigned", "retained_for_future", "outreach_selected", "campaign_prepared", "export_pending",
        "exported", "export_failed")


def check_lead(conn, lead_id, domain, campaign_id, campaigns_by_id, pipeline_config, cost_policy, now):
    """Returns (problems, info). Runs the evidence check (writes evidence on
    the lead in `conn`)."""
    problems: list[str] = []
    lead = repository.get_lead(conn, lead_id)
    if lead is None:
        return ["lead not found"], {}
    info = {"company": lead.company_name, "email": lead.email, "status": lead.status}
    if (lead.company_domain or "").lower() != domain:
        problems.append(f"domain is {lead.company_domain!r}, reviewed {domain}")
    entries = [e for e in list_open(conn) if e.lead_id == lead_id]
    if not entries:
        problems.append("no open review entry (already released or never held)")
    info["entry_ids"] = [e.id for e in entries]
    campaign = campaigns_by_id.get(campaign_id)
    if campaign is None or not campaign.active:
        problems.append(f"{campaign_id} missing or inactive")
    current = {a.campaign_id: a.assignment_status for a in repository.list_current_assignments(conn, lead_id)
               if a.campaign_id}
    info["assignments"] = current
    if current.get(campaign_id) != "assigned":
        problems.append(f"{campaign_id} latest assignment is {current.get(campaign_id)!r}, not 'assigned'")
    others = sorted(c for c, s in current.items() if c != campaign_id and s in LIVE)
    if others:
        problems.append(f"conflicting live assignment(s) in {others}")
    if lead.email_verification_status != "verified":
        problems.append(f"email status {lead.email_verification_status!r}")
    if (lead.verified_email or "").lower() != (lead.email or "").lower():
        problems.append("verified address differs from the current email")
    ttl = pipeline_config.email_verification_ttl_days
    verified_at = datetime.fromisoformat(lead.email_verified_at) if lead.email_verified_at else None
    if verified_at is None or now - verified_at > timedelta(days=ttl):
        problems.append(f"verification not fresh ({lead.email_verified_at}, ttl {ttl}d)")
    else:
        info["fresh_until"] = (verified_at + timedelta(days=ttl)).date().isoformat()
    suppressed, reason = check_suppression(conn, email=lead.email, company_domain=lead.company_domain)
    if suppressed or lead.suppressed:
        problems.append(f"suppressed ({reason or lead.suppression_reason})")
    if conn.execute("SELECT 1 FROM export_records WHERE lead_id = ? AND campaign_id = ?",
                    (lead_id, campaign_id)).fetchone():
        problems.append(f"an export record already exists for {campaign_id}")
    dupes = [r[0] for r in conn.execute(
        "SELECT lead_id FROM leads WHERE lower(email) = lower(?) AND lead_id != ? AND status != 'duplicate'",
        (lead.email, lead_id))]
    if dupes:
        problems.append(f"same email on other lead(s) {dupes}")
    if campaign is not None:
        lead = gather_business_evidence(conn, lead, list(campaigns_by_id.values()), cost_policy)
        ev = lead.business_evidence or {}
        info["evidence"] = {k: ev.get(k) for k in ("outcome", "status", "reason", "title", "checked_at")}
        if ev.get("outcome") != "relevant":
            problems.append(f"fresh homepage evidence is {ev.get('outcome')!r} ({ev.get('reason')})")
        sources = repository.list_lead_sources(conn, lead_id)
        if not passes_current_routing_rules(lead, campaign, sources, pipeline_config.title_tier_weights):
            problems.append("fails today's routing rules")
    return problems, info


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--apply", action="store_true", help="release + export the passing leads (default: report)")
    parser.add_argument("--scratch", default=None, help="report mode: where to put the throw-away DB copy")
    args = parser.parse_args()

    config_dir = REPO_ROOT / "config"
    _, campaigns = load_campaigns(config_dir / "campaigns.yaml")
    campaigns_by_id = {c.campaign_id: c for c in campaigns}
    pipeline_config = load_pipeline_config(config_dir / "pipeline.yaml")
    cost_policy = load_cost_policy(config_dir / "cost_policy.yaml")
    now = datetime.now(timezone.utc)

    for lock in LOCK_PATHS:
        if lock.exists():
            print(f"STOP: production run lock present: {lock.name} - nothing done.")
            return 2

    if args.apply:
        stamp = now.strftime("%Y%m%dT%H%M%SZ")
        backup = REPO_ROOT / "data" / f"leadgen_before_ready_release_{stamp}.db"
        src = sqlite3.connect(str(PROD_DB))
        dst = sqlite3.connect(str(backup))
        src.backup(dst)
        dst.close()
        src.close()
        print(f"backup: {backup.name}")
        db_path = PROD_DB
    else:
        scratch = Path(args.scratch) if args.scratch else REPO_ROOT / "data" / "_release_preview_copy.db"
        shutil.copyfile(PROD_DB, scratch)
        db_path = scratch
        print(f"REPORT ONLY - checks run on a copy ({scratch}); production is not written.")

    conn = connect(db_path)
    init_db(conn)
    passed = []
    try:
        for lead_id, domain, campaign_id in READY:
            problems, info = check_lead(conn, lead_id, domain, campaign_id, campaigns_by_id, pipeline_config,
                                        cost_policy, now)
            verdict = "PASS" if not problems else "STAYS HELD"
            print(f"\n{verdict}: {info.get('company')} ({domain}) -> {campaign_id}")
            print("  " + json.dumps(info, default=str))
            for p in problems:
                print(f"  - {p}")
            if not problems:
                passed.append((lead_id, campaign_id, info))

        if not args.apply:
            print(f"\n{len(passed)}/{len(READY)} would be released. Re-run with --apply.")
            return 0

        from leadgen.export.google_sheets_gspread import GoogleSheetsWriter
        from leadgen.common.ids import now_iso
        from leadgen.observability.run_log import start_run
        from leadgen.pipeline import run_outreach_cycle_for_lead
        from scripts.run_outreach_cycle import _EmptyContentStore

        writer = GoogleSheetsWriter(str(leadgen_config.google_sheets_credentials_file()))
        run = start_run(conn, pipeline_version=pipeline_config.pipeline_version, config_version=None, dry_run=False)
        results = []
        for lead_id, campaign_id, info in passed:
            note = (f"RELEASED 2026-10-30 on explicit client approval (Ready list, "
                    f"Docs/reviews/2026-10-30_held_leads_review.md). Re-checked before release: campaign "
                    f"{campaign_id} assigned, no conflicting assignment, verified + fresh, not suppressed, not "
                    f"exported, no duplicate email, fresh homepage evidence relevant, passes current routing "
                    f"rules. Lead status was {info['status']!r} -> 'assigned'.")
            for entry_id in info["entry_ids"]:
                resolve(conn, entry_id, note=note)
            lead = repository.get_lead(conn, lead_id)
            lead.status = "assigned"
            repository.update_lead(conn, lead)
            outcome = run_outreach_cycle_for_lead(
                conn, lead_id, campaigns_by_id, _EmptyContentStore(), writer, pipeline_config.retry,
                run_id=run.run_id, ttl_days=pipeline_config.email_verification_ttl_days)
            rec = conn.execute("SELECT campaign_id, status, sheet_row_ref, exported_at, last_error FROM export_records "
                               "WHERE lead_id = ?", (lead_id,)).fetchall()
            results.append({"lead_id": lead_id, "company": info["company"], "campaign": campaign_id,
                            "outcome": outcome.assignment_status if outcome else None,
                            "export_records": [tuple(r) for r in rec]})
        run.ended_at = now_iso()
        run.status = "completed"
        run.counts = {"cycle_type": "ready_hold_release_20261030", "released": len(passed),
                      "exported": sum(1 for r in results if r["outcome"] == "exported")}
        repository.update_run(conn, run)
        print("\n=== release results ===")
        for r in results:
            print(json.dumps(r, default=str))
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
