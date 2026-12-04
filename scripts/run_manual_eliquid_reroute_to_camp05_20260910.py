"""ONE-TIME REPAIR for the 2026-09-10 manual e-liquid replenishment.

What happened: scripts/run_manual_eliquid_apify_import_20260910.py was run
in two pipeline passes. Pass 1 (California) exported 12 e-liquid leads to
camp-05 and, in doing so, pushed camp-05 to 19 cumulative exports - past
its daily target of 12. Pass 2 (nationwide) then ran through the SAME
production pipeline, whose outreach-selection step is deficit-aware
(leadgen/campaigns/outreach_selection.py level 0): with camp-05 no longer
carrying a deficit, the 16 verified pass-2 leads were routed to whichever
still-deficient campaign they also legitimately matched - camp-06
(Vape & E-Cigarette is in camp-06's ICP) for 12, camp-01 (broad) for 4.
Those are valid multi-campaign matches, but they are NOT what this manual,
single-target run intended: the client asked for these e-liquid leads in
camp-05's Sheet only, and the same contact must not sit in two campaigns'
Sheets at once.

This script fixes that, using only tested pipeline functions + a direct
gspread row delete (there is no exporter "un-export" path):

  PART A - revert the 16 mis-routed camp-01/camp-06 exports:
    * delete the appended row from that campaign's real Google Sheet
      (located by export_id, deleted in descending row order so numbers
      don't shift underneath us; every row's identity is re-verified
      against the DB before the delete)
    * mark the export_record status "reverted" (with a reason)
    * append a superseding campaign_assignments row -> "retained_for_future"
      (append-only/latest-row-wins, same convention as every other writer)

  PART B - export those 16 to camp-05:
    * select_outreach_campaign() WITHOUT campaign_deficits -> reproduces
      the structural-only selection (module docstring): camp-05's
      industry_in breadth of 2 is the narrowest of every campaign the lead
      matches, so camp-05 wins deterministically. The reverted camp-01/
      camp-06 assignments are eligible again but lose on breadth.
    * prepare_campaign_content() -> export_lead() to camp-05's own Sheet.
      export_lead re-runs the verification + suppression + final-validation
      gates itself (defense in depth) and is idempotent on
      export_key = campaign_id + lead_id.

Nets: camp-05 gains 16 (12 pass-1 + 16 = 28 genuine e-liquid leads from
this manual run); camp-06 and camp-01 go back to exactly their
pre-pass-2 Sheet contents; no lead is left in two campaigns' Sheets.

Run: python scripts/run_manual_eliquid_reroute_to_camp05_20260910.py [--dry-run]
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
from leadgen.campaigns.outreach_selection import select_outreach_campaign  # noqa: E402
from leadgen.common.ids import now_iso  # noqa: E402
from leadgen.common.run_lock import RunLock, RunLockHeld  # noqa: E402
from leadgen.export.google_sheets import export_lead  # noqa: E402
from leadgen.export.google_sheets_gspread import GoogleSheetsWriter  # noqa: E402
from leadgen.observability.run_log import finalize_interrupted_runs, start_run  # noqa: E402
from leadgen.storage import repository  # noqa: E402
from leadgen.storage.db import connect, init_db  # noqa: E402
from leadgen.storage.models import CampaignAssignment  # noqa: E402
from leadgen.suppression.suppression_list import enforce_suppression  # noqa: E402

CAMP_ID = "camp-05"
BATCH2_RUN = "1a022ac34c4f47149bdcb7c17ade66e4"


def _canonical_lead(conn, lead_id: str):
    for l in repository.list_leads(conn):
        if l.lead_id == lead_id:
            return l
    return None


def _delete_sheet_rows(writer: GoogleSheetsWriter, sheet_id: str, tab: str, wanted: dict[str, str], dry: bool) -> list[str]:
    """wanted = {export_id: email} we expect to remove. Returns list of
    'deleted export_id (row N)' strings. Deletes in descending row order."""
    client = writer._get_client()
    ws = client.open_by_key(sheet_id).worksheet(tab)
    values = ws.get_all_values()
    header = values[0]
    eid_col = header.index("export_id")
    email_col = header.index("email")
    hits: list[tuple[int, str, str]] = []
    for rownum, row in enumerate(values, start=1):
        if rownum == 1:
            continue
        eid = row[eid_col] if len(row) > eid_col else ""
        if eid in wanted:
            email = row[email_col] if len(row) > email_col else ""
            if wanted[eid] and email and email.lower() != wanted[eid].lower():
                raise RuntimeError(f"SAFETY: {sheet_id} row {rownum} export_id {eid} has email {email!r}, expected {wanted[eid]!r}")
            hits.append((rownum, eid, email))
    found_ids = {eid for _, eid, _ in hits}
    missing = set(wanted) - found_ids
    if missing:
        print(f"    NOTE: {len(missing)} expected export_id(s) not present in {sheet_id} (already gone?): {sorted(missing)}")
    out: list[str] = []
    for rownum, eid, email in sorted(hits, key=lambda t: -t[0]):
        if dry:
            out.append(f"WOULD delete row {rownum} ({email}, {eid})")
        else:
            ws.delete_rows(rownum)
            out.append(f"deleted row {rownum} ({email}, {eid})")
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    dry = args.dry_run
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass

    print(f"=== MANUAL E-LIQUID RE-ROUTE TO camp-05: {now_iso()} ({'DRY RUN' if dry else 'LIVE'}) ===")

    cfg = REPO_ROOT / "config"
    _, campaigns = load_campaigns(cfg / "campaigns.yaml")
    pipeline_config = load_pipeline_config(cfg / "pipeline.yaml")
    campaigns_by_id = {c.campaign_id: c for c in campaigns}
    camp05 = campaigns_by_id[CAMP_ID]

    lock = RunLock(sourcing_wiring._LOCK_PATH)
    try:
        lock.acquire()
    except RunLockHeld as exc:
        print(f"NOTE: sourcing lock held ({exc}) - refusing to start.")
        return 0
    try:
        return _run(campaigns, campaigns_by_id, camp05, pipeline_config, dry)
    finally:
        lock.release()


def _run(campaigns, campaigns_by_id, camp05, pipeline_config, dry) -> int:
    conn = connect(REPO_ROOT / "data" / "leadgen.db")
    init_db(conn)
    repository.sync_campaigns(conn, campaigns)
    finalize_interrupted_runs(conn)

    # The 16 (lead_id, mis-routed campaign) pairs from the batch-2 run.
    rows = conn.execute(
        "SELECT DISTINCT a.lead_id, a.campaign_id FROM campaign_assignments a "
        "WHERE a.run_id=? AND a.assignment_status='exported'", (BATCH2_RUN,)
    ).fetchall()
    misrouted = [(r["lead_id"], r["campaign_id"]) for r in rows]
    print(f"mis-routed exports to revert: {len(misrouted)} "
          f"({sorted({c for _, c in misrouted})})")
    if not misrouted:
        print("nothing to do.")
        return 0

    run = start_run(conn, pipeline_version=pipeline_config.pipeline_version,
                    config_version=pipeline_config.pipeline_version, dry_run=dry)
    print(f"repair run_id: {run.run_id}\n")

    writer = GoogleSheetsWriter(leadgen_config.google_sheets_credentials_file())

    c05_before = repository.count_current_exported_assignments_for_campaign(conn, CAMP_ID, since_iso=None)

    # ---------- PART A: revert mis-routed exports ----------
    by_campaign: dict[str, dict[str, str]] = {}
    lead_by_id: dict[str, object] = {}
    for lead_id, wrong_cid in misrouted:
        lead = _canonical_lead(conn, lead_id)
        lead_by_id[lead_id] = lead
        key = f"{wrong_cid}:{lead_id}"
        rec = repository.get_export_record_by_key(conn, key)
        if rec is None or rec.status != "exported":
            print(f"  {lead.email:38} {wrong_cid}: export_record status={rec.status if rec else None} - skipping revert")
            continue
        by_campaign.setdefault(wrong_cid, {})[rec.export_id] = lead.email

    print("PART A - delete mis-routed Sheet rows:")
    for wrong_cid, wanted in by_campaign.items():
        wc = campaigns_by_id[wrong_cid]
        print(f"  {wrong_cid} ({wc.domain} / {wc.google_sheet_id}) - {len(wanted)} row(s)")
        for line in _delete_sheet_rows(writer, wc.google_sheet_id, wc.sheet_tab, wanted, dry):
            print(f"    {line}")

    print("\nPART A - void export records + supersede assignments -> retained_for_future:")
    for lead_id, wrong_cid in misrouted:
        lead = lead_by_id[lead_id]
        key = f"{wrong_cid}:{lead_id}"
        rec = repository.get_export_record_by_key(conn, key)
        if rec is None or rec.status != "exported":
            continue
        cur = repository.get_current_assignment(conn, lead_id, wrong_cid)
        if not dry:
            rec.status = "reverted"
            rec.last_error = ("manual revert 2026-09-10: mis-routed by deficit-aware outreach selection; "
                              "this manual single-target run intends camp-05 only")
            repository.update_export_record(conn, rec)
            repository.insert_campaign_assignment(conn, CampaignAssignment(
                lead_id=lead_id, campaign_id=wrong_cid, assignment_status="retained_for_future",
                score_breakdown=(cur.score_breakdown if cur else None), run_id=run.run_id, created_at=now_iso(),
            ))
        print(f"  {lead.email:38} {wrong_cid}: export_record -> reverted, assignment -> retained_for_future")

    # ---------- PART B: export the 16 to camp-05 ----------
    # camp-05 currently sits at "retained_for_future" for each of these
    # (outreach selection demoted it when the deficit-aware pick chose
    # camp-06/01). A no-deficit select_outreach_campaign() re-picks camp-05
    # deterministically (narrowest industry_in). If a prior run of THIS
    # script (or a dry run) already advanced camp-05 to
    # outreach_selected/assigned/campaign_prepared, skip the re-selection
    # and finish from there - never call select again, since camp-06/01
    # (just reverted to retained_for_future) would then be the only
    # eligible options.
    _READY = ("assigned", "outreach_selected", "campaign_prepared")
    print("\nPART B - camp-05 -> prepare -> export:")
    exported: list[str] = []
    for lead_id in sorted({lid for lid, _ in misrouted}):
        lead = _canonical_lead(conn, lead_id)
        lead = enforce_suppression(conn, lead)
        if lead.suppressed:
            print(f"  {lead.email:38} SUPPRESSED ({lead.suppression_reason}) - not exported")
            continue
        if lead.email_verification_status != "verified":
            print(f"  {lead.email:38} verification={lead.email_verification_status!r} - not exported")
            continue

        cur = repository.get_current_assignment(conn, lead_id, CAMP_ID)
        st = cur.assignment_status if cur else None
        if st == "exported":
            print(f"  {lead.email:38} camp-05 already exported (idempotent)")
            exported.append(lead.email)
            continue

        if dry:
            note = "already " + st if st in _READY else f"select camp-05 (from {st})"
            print(f"  {lead.email:38} WOULD {note} -> prepare -> export to camp-05")
            continue

        if st not in _READY:
            sel = select_outreach_campaign(conn, lead, campaigns_by_id, run_id=run.run_id)
            if sel is None or sel.campaign_id != CAMP_ID:
                print(f"  {lead.email:38} outreach selection picked {sel.campaign_id if sel else None!r}, not camp-05 - NOT exporting")
                continue
            cur = repository.get_current_assignment(conn, lead_id, CAMP_ID)

        if cur.assignment_status in ("assigned", "outreach_selected"):
            cur = prepare_campaign_content(conn, lead, camp05, cur, sourcing_wiring._EmptyContentStore(), run_id=run.run_id)
        sources = repository.list_lead_sources(conn, lead_id)
        cur = export_lead(conn, lead, camp05, cur, writer, pipeline_config.retry, sources=sources, run_id=run.run_id)
        print(f"  {lead.email:38} camp-05 export: {cur.assignment_status}")
        if cur.assignment_status == "exported":
            exported.append(lead.email)

    run.ended_at = now_iso()
    run.status = "completed"
    run.counts = {"cycle_type": "manual_eliquid_reroute_to_camp05", "camp05_exported": len(exported)}
    repository.update_run(conn, run)

    c05_after = repository.count_current_exported_assignments_for_campaign(conn, CAMP_ID, since_iso=None)
    print(f"\ncamp-05 cumulative exported: {c05_before} -> {c05_after}")
    print(f"camp-05 exported/would-export this repair ({len(exported)}): {exported}")
    for cid in ("camp-01", "camp-06"):
        n = repository.count_current_exported_assignments_for_campaign(conn, cid, since_iso=None)
        print(f"  {cid} cumulative exported now: {n}")
    conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
