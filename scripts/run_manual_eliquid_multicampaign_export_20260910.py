"""ONE-TIME follow-up to the 2026-09-10 manual e-liquid replenishment.

The 16 nationwide e-liquid leads are now correctly exported to camp-05
(scripts/run_manual_eliquid_reroute_to_camp05_20260910.py). The client has
now explicitly asked for the SAME 16 to ALSO be exported to the campaigns
they legitimately match and that need replenishment:

  * camp-06 (Custom Cigarette Packaging - industry_in includes
    "Vape & E-Cigarette")  -> 12 leads
  * camp-01 (broad display/retail packaging - industry_in includes
    "Vape & E-Cigarette")  -> 4 leads

This is normal CLAUDE.md 3 multi-campaign eligibility: a canonical lead
may be assigned to, and exported to, more than one campaign. The client is
deliberately opting into the multi-campaign export here (they own the
one-contact-one-campaign tradeoff, and ReachInbox pulls per-Sheet).

Each of those 16 pairs currently sits at "retained_for_future" for its
target campaign (the reroute script demoted it there), with a valid
Phase-3 score_breakdown already on file. This script, per pair:

  * re-checks the suppression + verification hard gates on the lead
  * promotes the target-campaign assignment retained_for_future -> assigned
    (append-only, carrying the existing score_breakdown forward - no
    re-scoring, and the ICP match was already established when the pipeline
    first routed + exported it in the batch-2 run)
  * prepare_campaign_content() -> export_lead() to that campaign's own
    Google Sheet. export_lead re-runs verification + suppression + final
    validation itself (defense in depth) and is idempotent on
    export_key = campaign_id + lead_id (the earlier revert set that record
    to "reverted"; a successful write flips it back to "exported").

camp-05's existing exports are untouched.

Run: python scripts/run_manual_eliquid_multicampaign_export_20260910.py [--dry-run]
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from dotenv import load_dotenv

load_dotenv(REPO_ROOT / ".env")

import scripts.run_location_sourcing_cycle as sourcing_wiring  # noqa: E402

from leadgen import config as leadgen_config  # noqa: E402
from leadgen.campaigns.loader import load_campaigns, load_pipeline_config  # noqa: E402
from leadgen.campaign_prep.sequence import prepare_campaign_content  # noqa: E402
from leadgen.common.ids import now_iso  # noqa: E402
from leadgen.common.run_lock import RunLock, RunLockHeld  # noqa: E402
from leadgen.export.google_sheets import export_lead  # noqa: E402
from leadgen.export.google_sheets_gspread import GoogleSheetsWriter  # noqa: E402
from leadgen.observability.run_log import finalize_interrupted_runs, start_run  # noqa: E402
from leadgen.storage import repository  # noqa: E402
from leadgen.storage.db import connect, init_db  # noqa: E402
from leadgen.storage.models import CampaignAssignment  # noqa: E402
from leadgen.suppression.suppression_list import enforce_suppression  # noqa: E402

BATCH2_RUN = "1a022ac34c4f47149bdcb7c17ade66e4"
_EXPORTABLE = ("assigned", "campaign_prepared", "outreach_selected", "export_failed")


def _canonical_lead(conn, lead_id: str):
    for l in repository.list_leads(conn):
        if l.lead_id == lead_id:
            return l
    return None


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    dry = args.dry_run
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass

    print(f"=== MANUAL E-LIQUID MULTI-CAMPAIGN EXPORT (camp-06 / camp-01): {now_iso()} ({'DRY RUN' if dry else 'LIVE'}) ===")

    cfg = REPO_ROOT / "config"
    _, campaigns = load_campaigns(cfg / "campaigns.yaml")
    pipeline_config = load_pipeline_config(cfg / "pipeline.yaml")
    campaigns_by_id = {c.campaign_id: c for c in campaigns}

    lock = RunLock(sourcing_wiring._LOCK_PATH)
    try:
        lock.acquire()
    except RunLockHeld as exc:
        print(f"NOTE: sourcing lock held ({exc}) - refusing to start.")
        return 0
    try:
        return _run(campaigns_by_id, pipeline_config, dry)
    finally:
        lock.release()


def _run(campaigns_by_id, pipeline_config, dry) -> int:
    conn = connect(REPO_ROOT / "data" / "leadgen.db")
    init_db(conn)
    finalize_interrupted_runs(conn)

    rows = conn.execute(
        "SELECT DISTINCT lead_id, campaign_id FROM campaign_assignments "
        "WHERE run_id=? AND assignment_status='exported'", (BATCH2_RUN,)
    ).fetchall()
    pairs = [(r["lead_id"], r["campaign_id"]) for r in rows]
    print(f"pairs to (re-)export: {len(pairs)}  "
          f"{sorted({c for _, c in pairs})}\n")

    counts = {cid: repository.count_current_exported_assignments_for_campaign(conn, cid, since_iso=None)
              for cid in ("camp-01", "camp-05", "camp-06")}
    print("cumulative exported BEFORE:", counts)

    run = start_run(conn, pipeline_version=pipeline_config.pipeline_version,
                    config_version=pipeline_config.pipeline_version, dry_run=dry)
    print(f"run_id: {run.run_id}\n")

    writer = GoogleSheetsWriter(leadgen_config.google_sheets_credentials_file())
    done: dict[str, list[str]] = {"camp-01": [], "camp-06": []}

    for lead_id, target_cid in pairs:
        lead = _canonical_lead(conn, lead_id)
        campaign = campaigns_by_id[target_cid]
        lead = enforce_suppression(conn, lead)
        tag = f"{lead.email:38} -> {target_cid}"
        if lead.suppressed:
            print(f"  {tag}  SUPPRESSED ({lead.suppression_reason}) - not exported")
            continue
        if lead.email_verification_status != "verified":
            print(f"  {tag}  verification={lead.email_verification_status!r} - not exported")
            continue

        cur = repository.get_current_assignment(conn, lead_id, target_cid)
        st = cur.assignment_status if cur else None
        if st == "exported":
            print(f"  {tag}  already exported (idempotent)")
            done[target_cid].append(lead.email)
            continue
        if cur is None:
            print(f"  {tag}  NO assignment for this campaign (never matched) - skipping")
            continue

        if dry:
            print(f"  {tag}  WOULD promote ({st} -> assigned) -> prepare -> export")
            continue

        if st not in _EXPORTABLE:
            repository.insert_campaign_assignment(conn, CampaignAssignment(
                lead_id=lead_id, campaign_id=target_cid, assignment_status="assigned",
                score_breakdown=cur.score_breakdown, run_id=run.run_id, created_at=now_iso(),
            ))
            cur = repository.get_current_assignment(conn, lead_id, target_cid)

        if cur.assignment_status in ("assigned", "outreach_selected"):
            cur = prepare_campaign_content(conn, lead, campaign, cur, sourcing_wiring._EmptyContentStore(), run_id=run.run_id)

        sources = repository.list_lead_sources(conn, lead_id)
        cur = export_lead(conn, lead, campaign, cur, writer, pipeline_config.retry, sources=sources, run_id=run.run_id)
        print(f"  {tag}  export: {cur.assignment_status}")
        if cur.assignment_status == "exported":
            done[target_cid].append(lead.email)

    run.ended_at = now_iso()
    run.status = "completed"
    run.counts = {"cycle_type": "manual_eliquid_multicampaign_export",
                  "camp01_exported": len(done["camp-01"]), "camp06_exported": len(done["camp-06"])}
    repository.update_run(conn, run)

    after = {cid: repository.count_current_exported_assignments_for_campaign(conn, cid, since_iso=None)
             for cid in ("camp-01", "camp-05", "camp-06")}
    print(f"\ncumulative exported AFTER: {after}")
    print(f"camp-06 exported this run ({len(done['camp-06'])}): {done['camp-06']}")
    print(f"camp-01 exported this run ({len(done['camp-01'])}): {done['camp-01']}")
    conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
