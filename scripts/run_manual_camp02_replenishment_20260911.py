"""ONE-TIME MANUAL replenishment for camp-02 (customboxesplace.com) —
2026-09-11. NOT a scheduled entrypoint, NOT wired into the automated
pipeline. Deliberately does NOT run scripts/run_outreach_cycle.py (the
07:00 scheduled outreach-reuse job) or scripts/run_location_sourcing_
cycle.py (the 08:00 scheduled sourcing job) — so neither scheduled job's
own lock, checkpoints, or "today's" counters are touched by this script.

WHY THIS APPROACH: camp-02 is a BROAD campaign (22 industries, no single
product keyword — CLAUDE.md/config/campaigns.yaml's own note) with 44
"usable_inventory" leads right now: real, already-sourced, already-
verified, already-routed leads that legitimately match camp-02's ICP
(CLAUDE.md 3 multi-campaign eligibility — most of these were originally
sourced for a specialist campaign like camp-05/06/07/08 and, because
camp-02's own icp_rules.industry_in genuinely includes their industry too,
also carry a valid, currently-unused camp-02 match). Rather than spend new
Apify/verification budget sourcing fresh companies, this script exports
exactly enough of that REAL, ALREADY-QUALIFIED backlog to camp-02 to meet
the client's >= 15 request — zero new sourcing, zero new provider calls,
zero cost.

Per lead this re-checks (defense in depth, nothing is assumed stale):
  - suppression (enforce_suppression)
  - the email is still the project's own approved VERIFIED state
    (CLAUDE.md 12A — the existing verification result is REUSED, never
    re-run, because it is still fresh; a genuinely stale one would fail
    export_lead()'s own re-validation regardless)
  - the camp-02 assignment's OWN existing score_breakdown (from the real
    Phase-3 routing that already happened) is carried forward AS-IS — no
    re-scoring, since the ICP match was already honestly computed once
    and nothing here second-guesses it

Then: promote that campaign-02 assignment retained_for_future -> assigned
(directly, WITHOUT running the general cross-campaign
select_outreach_campaign() — deliberately, so this campaign's export is
never silently redirected to a different campaign this same lead might
ALSO match; a broad campaign like camp-02 would rarely win that general
selection against a narrower specialist campaign anyway, which is
precisely why these 44 leads are sitting unused for camp-02 in the first
place) -> prepare_campaign_content() -> export_lead(). export_lead()
re-runs the verification + suppression + final-validation gates itself
(defense in depth) and is idempotent on export_key = campaign_id + lead_id.
No other campaign's assignment is read or written by this script.

Uses the real GoogleSheetsWriter, its own run_id, and the SAME
location-sourcing lock every other real run in this project respects.

Run: python scripts/run_manual_camp02_replenishment_20260911.py [--dry-run] [--target N]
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

CAMP_ID = "camp-02"
_EXPORTABLE = ("assigned", "campaign_prepared", "outreach_selected", "export_failed")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--target", type=int, default=15, help="minimum new exports to reach (default 15)")
    args = ap.parse_args()
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass

    print(f"=== ONE-TIME MANUAL camp-02 REPLENISHMENT starting: {now_iso()} ({'DRY RUN' if args.dry_run else 'LIVE'}) ===")
    print("Manual run. Does NOT modify Task Scheduler. Does NOT run run_outreach_cycle.py or")
    print("run_location_sourcing_cycle.py - neither scheduled job's lock/checkpoints/counters are touched.")
    print("Zero new sourcing, zero new provider calls: exports existing, already-verified, already-routed")
    print(f"camp-02 inventory only, targeting >= {args.target} new exports.")

    config_dir = REPO_ROOT / "config"
    _, campaigns = load_campaigns(config_dir / "campaigns.yaml")
    pipeline_config = load_pipeline_config(config_dir / "pipeline.yaml")
    campaigns_by_id = {c.campaign_id: c for c in campaigns}
    camp02 = campaigns_by_id[CAMP_ID]

    lock = RunLock(sourcing_wiring._LOCK_PATH)
    try:
        lock.acquire()
    except RunLockHeld as exc:
        print(f"NOTE: sourcing lock held ({exc}) - refusing to start.")
        return 0
    try:
        return _run(camp02, pipeline_config, args.target, args.dry_run)
    finally:
        lock.release()


def _run(camp02, pipeline_config, target, dry_run) -> int:
    conn = connect(REPO_ROOT / "data" / "leadgen.db")
    init_db(conn)
    finalize_interrupted_runs(conn)

    exported_before = repository.count_current_exported_assignments_for_campaign(conn, CAMP_ID, since_iso=None)
    print(f"\ncamp-02 cumulative exported BEFORE: {exported_before}")

    # The real, current usable (never-exported) camp-02 backlog.
    candidates = conn.execute(
        """
        SELECT DISTINCT a.lead_id FROM campaign_assignments a
        WHERE a.campaign_id = ? AND a.assignment_status IN ('assigned', 'retained_for_future')
          AND a.id = (SELECT MAX(id) FROM campaign_assignments a2
                      WHERE a2.lead_id = a.lead_id AND a2.campaign_id = a.campaign_id)
        """,
        (CAMP_ID,),
    ).fetchall()
    lead_ids = [r["lead_id"] for r in candidates]
    print(f"camp-02 usable (never-exported) inventory found: {len(lead_ids)} leads")

    writer = GoogleSheetsWriter(leadgen_config.google_sheets_credentials_file())
    run = start_run(conn, pipeline_version=pipeline_config.pipeline_version,
                    config_version=pipeline_config.pipeline_version, dry_run=dry_run)
    print(f"run_id: {run.run_id}\n")

    exported: list[str] = []
    skipped: list[tuple[str, str]] = []

    for lead_id in lead_ids:
        if len(exported) >= target:
            break
        lead = repository.get_lead(conn, lead_id)
        if lead is None:
            continue
        lead = enforce_suppression(conn, lead)
        if lead.suppressed:
            skipped.append((lead.email, f"suppressed ({lead.suppression_reason})"))
            continue
        if lead.email_verification_status != "verified":
            skipped.append((lead.email, f"verification={lead.email_verification_status!r}"))
            continue

        cur = repository.get_current_assignment(conn, lead_id, CAMP_ID)
        if cur is None:
            continue
        if cur.assignment_status == "exported":
            skipped.append((lead.email, "already exported (idempotent) - not counted as new"))
            continue

        if dry_run:
            print(f"  {lead.email:40} WOULD export to camp-02 (currently {cur.assignment_status})")
            exported.append(lead.email)
            continue

        if cur.assignment_status not in _EXPORTABLE:
            repository.insert_campaign_assignment(conn, CampaignAssignment(
                lead_id=lead_id, campaign_id=CAMP_ID, assignment_status="assigned",
                score_breakdown=cur.score_breakdown, run_id=run.run_id, created_at=now_iso(),
            ))
            cur = repository.get_current_assignment(conn, lead_id, CAMP_ID)

        if cur.assignment_status in ("assigned", "outreach_selected"):
            cur = prepare_campaign_content(conn, lead, camp02, cur, sourcing_wiring._EmptyContentStore(), run_id=run.run_id)

        sources = repository.list_lead_sources(conn, lead_id)
        cur = export_lead(conn, lead, camp02, cur, writer, pipeline_config.retry, sources=sources, run_id=run.run_id)
        print(f"  {lead.email:40} export: {cur.assignment_status}")
        if cur.assignment_status == "exported":
            exported.append(lead.email)
        else:
            skipped.append((lead.email, f"export outcome: {cur.assignment_status}"))

    run.ended_at = now_iso()
    run.status = "completed"
    run.counts = {"cycle_type": "manual_camp02_replenishment", "exported": len(exported)}
    repository.update_run(conn, run)

    exported_after = repository.count_current_exported_assignments_for_campaign(conn, CAMP_ID, since_iso=None)
    print(f"\ncamp-02 cumulative exported: {exported_before} -> {exported_after}  (net new: {exported_after - exported_before})")
    print(f"exported/would-export this run ({len(exported)}): {exported}")
    print(f"\nskipped ({len(skipped)}):")
    for email, reason in skipped:
        print(f"  {email:40} :: {reason}")

    other = conn.execute(
        "SELECT campaign_id, COUNT(*) n FROM campaign_assignments WHERE run_id=? AND assignment_status='exported' "
        "AND campaign_id != ? GROUP BY campaign_id", (run.run_id, CAMP_ID)
    ).fetchall()
    print(f"\nexports to non-camp-02 campaigns by this run: {[dict(r) for r in other] or 'none'}")
    conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
