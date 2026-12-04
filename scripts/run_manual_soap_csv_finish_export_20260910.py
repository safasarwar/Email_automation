"""ONE-TIME RECOVERY / FINISH step for the manual soap CSV import
(2026-09-10). NOT a scheduled entrypoint, NOT recurring.

Context: scripts/run_manual_soap_csv_import_20260910.py was first run with
--dry-run to preview the soap-relevance filter + real verification/ICP
outcomes. A dry run in this project still PERSISTS leads, verification
results and routing decisions (only the Google Sheets write is skipped),
and a subsequent real run is then blocked by pre-enrichment dedup (same
emails). It also surfaced a real title-column bug (read `functional`, which
is near-always empty, instead of `functions/0`) that wrongly left a few
genuine President/CEO/Operations-Manager contacts unmatched.

This script FINISHES the pipeline for those already-persisted leads,
composing only the existing, tested pipeline functions - no deletes, no
new sourcing, no new provider calls beyond what the verification cache
already holds:

  - re-checks the suppression + verification hard gates on each lead
  - for a lead wrongly rejected on title: corrects job_title from the
    CSV's real `functions/0`/`functions/1`, recomputes Phase-1 candidacy,
    re-runs authoritative routing (route_lead) - honest ICP re-scoring,
    never a bypass; a lead with no qualifying role stays rejected
  - for every lead now validly assigned/prepared for camp-08: outreach
    selection (camp-08 wins on structural specificity - narrowest
    industry_in), campaign prep, and the real export_lead() to camp-08's
    own Google Sheet (customsoappackaging.com). export_lead() re-runs the
    verification + assignment gates itself (defense in depth) and is
    idempotent on export_key = campaign_id + lead_id.

Only camp-08's Sheet is written. camp-01/02/03/04 keep their
retained_for_future assignments for auditability (multi-campaign
eligibility) and are never exported here.

Run: python scripts/run_manual_soap_csv_finish_export_20260910.py [--dry-run]
"""

from __future__ import annotations

import argparse
import csv
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from dotenv import load_dotenv

load_dotenv(REPO_ROOT / ".env")

import scripts.run_location_sourcing_cycle as sourcing_wiring  # noqa: E402
import scripts.run_manual_soap_csv_import_20260910 as soap_import  # noqa: E402 - reuse its _INCLUDED map + _derive_title

import leadgen.campaigns.target_tracking as target_tracking  # noqa: E402
from leadgen import config as leadgen_config  # noqa: E402
from leadgen.campaigns.eligibility import compute_and_store_candidates  # noqa: E402
from leadgen.campaigns.loader import load_campaigns, load_cost_policy, load_data_policy, load_pipeline_config  # noqa: E402
from leadgen.campaigns.outreach_selection import select_outreach_campaign  # noqa: E402
from leadgen.campaigns.router import route_lead  # noqa: E402
from leadgen.scoring.icp import _title_tier_match  # noqa: E402 - preview a title against camp-08's real tiers
from leadgen.campaign_prep.sequence import prepare_campaign_content  # noqa: E402
from leadgen.common.ids import now_iso  # noqa: E402
from leadgen.common.run_lock import RunLock, RunLockHeld  # noqa: E402
from leadgen.export.google_sheets import export_lead  # noqa: E402
from leadgen.export.google_sheets_gspread import GoogleSheetsWriter  # noqa: E402
from leadgen.observability.run_log import RunCounters, finalize_interrupted_runs, finish_run, start_run  # noqa: E402
from leadgen.storage import repository  # noqa: E402
from leadgen.storage.db import connect, init_db  # noqa: E402
from leadgen.suppression.suppression_list import enforce_suppression  # noqa: E402

CSV_PATH = soap_import.CSV_PATH
CAMP_ID = "camp-08"


def _csv_titles_by_email() -> dict[str, str]:
    out: dict[str, str] = {}
    with open(CSV_PATH, "r", encoding="utf-8-sig", newline="") as fh:
        for row in csv.DictReader(fh):
            email = (row.get("email") or "").strip().lower()
            if email in soap_import._INCLUDED:
                out[email] = soap_import._derive_title(
                    row.get("position", ""), row.get("functions/0", ""), row.get("functions/1", ""), row.get("seniority", ""),
                )
    return out


def _canonical_lead(conn, email: str):
    rows = [
        l for l in repository.list_leads(conn)
        if (l.email == email or l.verified_email == email) and l.status != "duplicate"
    ]
    return rows[0] if rows else None


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass

    print(f"=== MANUAL SOAP CSV IMPORT - FINISH/EXPORT step: {now_iso()} ({'DRY RUN' if args.dry_run else 'LIVE'}) ===")

    cfg = REPO_ROOT / "config"
    _, campaigns = load_campaigns(cfg / "campaigns.yaml")
    pipeline_config = load_pipeline_config(cfg / "pipeline.yaml")
    cost_policy = load_cost_policy(cfg / "cost_policy.yaml")
    campaigns_by_id = {c.campaign_id: c for c in campaigns}
    camp08 = campaigns_by_id[CAMP_ID]
    csv_titles = _csv_titles_by_email()

    lock = RunLock(sourcing_wiring._LOCK_PATH)
    try:
        lock.acquire()
    except RunLockHeld as exc:
        print(f"NOTE: location-sourcing lock held ({exc}) - refusing to start. Try again once clear.")
        return 0

    try:
        return _run(campaigns, campaigns_by_id, camp08, pipeline_config, csv_titles, args.dry_run)
    finally:
        lock.release()


def _run(campaigns, campaigns_by_id, camp08, pipeline_config, csv_titles, dry_run) -> int:
    conn = connect(REPO_ROOT / "data" / "leadgen.db")
    init_db(conn)
    repository.sync_campaigns(conn, campaigns)
    interrupted = finalize_interrupted_runs(conn)
    if interrupted:
        print(f"Finalized {len(interrupted)} interrupted run(s): {interrupted}")

    exported_before = repository.count_current_exported_assignments_for_campaign(conn, CAMP_ID, since_iso=None)
    print(f"\ncamp-08 cumulative exported BEFORE: {exported_before}")
    print(f"camp-08 Sheet: {camp08.domain} -> {camp08.google_sheet_id}\n")

    credentials_path = leadgen_config.google_sheets_credentials_file()
    sheet_writer = GoogleSheetsWriter(credentials_path)

    run = start_run(conn, pipeline_version=pipeline_config.pipeline_version,
                    config_version=pipeline_config.pipeline_version, dry_run=dry_run)
    counters = RunCounters()
    exported_emails: list[str] = []

    for email, soap_reason in soap_import._INCLUDED.items():
        lead = _canonical_lead(conn, email)
        if lead is None:
            print(f"  {email:38} NO LEAD ROW - skipped")
            continue

        lead = enforce_suppression(conn, lead)
        if lead.suppressed:
            print(f"  {email:38} SUPPRESSED ({lead.suppression_reason}) - not exported")
            continue
        if lead.email_verification_status != "verified":
            print(f"  {email:38} VERIFICATION={lead.email_verification_status!r} (not the approved VERIFIED state) - not exported")
            continue

        cur = repository.get_current_assignment(conn, lead.lead_id, CAMP_ID)
        st = cur.assignment_status if cur else None

        if st == "exported":
            print(f"  {email:38} already exported (idempotent) - no action")
            exported_emails.append(email)
            continue

        # camp-08 not currently on a valid assigned/prepared state: bring
        # the job_title up to the CSV's real functions/0 evidence if the
        # persisted lead's is weaker, then RE-RUN authoritative routing.
        # (A prior dry run's dedup-merge may already have fixed the title
        # but left a STALE 'rejected' assignment - it must be re-scored,
        # not trusted.) A lead whose source data still carries no
        # qualifying role stays rejected - honest ICP, never a bypass.
        if st not in ("assigned", "campaign_prepared", "outreach_selected"):
            csv_title = (csv_titles.get(email) or "").strip()
            best_title = lead.job_title or csv_title or None
            if csv_title and not (lead.job_title or "").strip():
                best_title = csv_title

            tier = _title_tier_match(best_title, camp08.icp_rules)
            if tier is None:
                print(f"  {email:38} REJECTED by camp-08 ICP - no approved title match (title={best_title!r})")
                continue

            print(f"  {email:38} title={best_title!r} -> camp-08 tier '{tier}'; re-routing")
            if dry_run:
                print(f"  {email:38} WOULD export to camp-08 (verified, title tier '{tier}')")
                exported_emails.append(email)
                continue
            if best_title != lead.job_title:
                lead.job_title = best_title
                repository.update_lead(conn, lead)
            lead = compute_and_store_candidates(conn, lead, campaigns, run_id=run.run_id)
            lead = route_lead(conn, lead, campaigns_by_id, pipeline_config.title_tier_weights, run_id=run.run_id)
            cur = repository.get_current_assignment(conn, lead.lead_id, CAMP_ID)
            st = cur.assignment_status if cur else None
            if st != "assigned":
                print(f"  {email:38} still REJECTED after re-route (title={lead.job_title!r}, status={lead.status})")
                continue

        if dry_run:
            print(f"  {email:38} WOULD export to camp-08 (verified, passes ICP)")
            exported_emails.append(email)
            continue

        # Finish: outreach selection (camp-08 wins on specificity) -> prep -> export.
        if st == "assigned":
            deficits = target_tracking.compute_daily_deficits(conn, campaigns, pipeline_config)
            selected = select_outreach_campaign(conn, lead, campaigns_by_id, run_id=run.run_id, campaign_deficits=deficits)
            if selected is None or selected.campaign_id != CAMP_ID:
                print(f"  {email:38} outreach selection picked {selected.campaign_id if selected else None!r}, not camp-08 - NOT exporting (would be wrong Sheet)")
                continue
            cur = repository.get_current_assignment(conn, lead.lead_id, CAMP_ID)

        if cur.assignment_status in ("assigned", "outreach_selected"):
            cur = prepare_campaign_content(conn, lead, camp08, cur, sourcing_wiring._EmptyContentStore(), run_id=run.run_id)

        sources = repository.list_lead_sources(conn, lead.lead_id)
        cur = export_lead(conn, lead, camp08, cur, sheet_writer, pipeline_config.retry, sources=sources, run_id=run.run_id)
        print(f"  {email:38} -> camp-08 export: {cur.assignment_status}")
        if cur.assignment_status == "exported":
            exported_emails.append(email)
            counters.exported += 1

    run.ended_at = now_iso()
    run.status = "completed"
    run.counts = {"cycle_type": "manual_soap_csv_finish_export", "exported": counters.exported}
    repository.update_run(conn, run)

    exported_after = repository.count_current_exported_assignments_for_campaign(conn, CAMP_ID, since_iso=None)
    print(f"\n=== run_id {run.run_id} ===")
    print(f"camp-08 cumulative exported: {exported_before} -> {exported_after}  (net new: {exported_after - exported_before})")
    print(f"exported/would-export ({len(exported_emails)}): {exported_emails}")

    other = conn.execute(
        "SELECT campaign_id, COUNT(*) n FROM campaign_assignments WHERE run_id=? AND assignment_status='exported' "
        "AND campaign_id != ? GROUP BY campaign_id", (run.run_id, CAMP_ID)
    ).fetchall()
    print(f"exports to OTHER campaigns by this run: {[dict(r) for r in other] or 'none'}")
    conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
