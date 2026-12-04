"""ONE-TIME MANUAL TEST — 2026-10-10 "Implement Isolated Local-Evidence
Routing — One-Lead Test Only". Not a scheduled entrypoint.

Creates EXACTLY ONE review-only campaign_assignments row
(assignment_status = "assigned_local_evidence_pending_review") for ONE
specific, manually selected (lead, campaign) pair, using
leadgen.campaigns.router.create_local_evidence_review_assignment() — the
only function in this project allowed to write that status. Prints a full
preflight summary BEFORE writing anything and stops without writing if the
candidate no longer qualifies.

Selected candidate: MAKEUP BY MARIO (non-tobacco, per the task's explicit
instruction to avoid Cigars International for this first test) -> camp-01
(the first of the 4 broad packaging campaigns it qualifies for, chosen as a
neutral, deterministic tie-break - all 4 scored identically in the prior
preview).

Does NOT touch config/pipeline.yaml, does NOT call any verification
provider, does NOT write to any Google Sheet, does NOT send email.

Run: python scripts/run_local_evidence_review_assignment_pilot_20261010.py
"""

from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from leadgen.campaigns.loader import load_campaigns  # noqa: E402
from leadgen.campaigns.router import LOCAL_EVIDENCE_ASSIGNMENT_STATUS, create_local_evidence_review_assignment, preview_local_evidence_routing  # noqa: E402
from leadgen.storage import repository  # noqa: E402
from leadgen.storage.db import connect  # noqa: E402
from leadgen.suppression.suppression_list import check_suppression  # noqa: E402

SELECTED_LEAD_ID = "03df7aecaae8462691dc4ea28ac1ce83"  # MAKEUP BY MARIO
SELECTED_CAMPAIGN_ID = "camp-01"


def main() -> None:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass

    config_dir = REPO_ROOT / "config"
    _, campaigns = load_campaigns(config_dir / "campaigns.yaml")
    campaigns_by_id = {c.campaign_id: c for c in campaigns}
    selected_campaign = campaigns_by_id.get(SELECTED_CAMPAIGN_ID)

    db_path = REPO_ROOT / "data" / "leadgen.db"
    conn = connect(db_path)

    lead = repository.get_lead(conn, SELECTED_LEAD_ID)
    if lead is None:
        print(f"STOP: lead {SELECTED_LEAD_ID} not found.")
        conn.close()
        return

    suppressed, suppression_reason = check_suppression(conn, email=lead.email, company_domain=lead.company_domain)
    is_duplicate = lead.status == "duplicate" or lead.duplicate_of_lead_id is not None
    previews = preview_local_evidence_routing(conn, lead, campaigns_by_id)
    matching = next((p for p in previews if p.campaign_id == SELECTED_CAMPAIGN_ID), None)

    print("=== PREFLIGHT SUMMARY ===")
    print(f"Selected lead ID: {lead.lead_id}")
    print(f"Business name: {lead.company_name}")
    print(f"Company domain: {lead.company_domain}")
    print(f"Email: {lead.email}")
    print(f"Proposed campaign: {SELECTED_CAMPAIGN_ID} ({selected_campaign.campaign_name if selected_campaign else 'NOT FOUND'})")
    print(f"Campaign domain: {selected_campaign.domain if selected_campaign else 'N/A'}")
    print(f"Current external verification status: {lead.email_verification_status!r}")
    print(f"Local evidence level: {lead.email_local_evidence_level!r}")
    print(f"Job title: {lead.job_title!r} | Industry: {lead.industry!r} | Country: {lead.country!r}")
    print(f"Suppression check (live): suppressed={suppressed} reason={suppression_reason!r}")
    print(f"Duplicate check: status={lead.status!r} duplicate_of_lead_id={lead.duplicate_of_lead_id!r} -> is_duplicate={is_duplicate}")
    if matching is not None:
        print(f"Routing evidence for {SELECTED_CAMPAIGN_ID}: would_pass={matching.would_pass} score={matching.score} "
              f"matched_rules={matching.matched_rules} title_tier_matched={matching.title_tier_matched!r} "
              f"rejected_reason={matching.rejected_reason!r} exclusion_reason={matching.exclusion_reason!r}")
    else:
        print(f"Routing evidence for {SELECTED_CAMPAIGN_ID}: NOT a candidate for this lead (not in "
              f"candidate_campaign_ids, or campaign inactive)")

    existing_rows = conn.execute(
        "SELECT campaign_id, assignment_status, created_at FROM campaign_assignments WHERE lead_id = ? ORDER BY id",
        (lead.lead_id,),
    ).fetchall()
    print(f"Existing assignment rows for this lead (any status, any campaign): {[tuple(r) for r in existing_rows]}")

    eligible = (
        lead.email_local_evidence_level == "locally_plausible"
        and not suppressed
        and not is_duplicate
        and matching is not None
        and matching.would_pass
        and not existing_rows
    )
    print(f"Passes every required eligibility gate: {eligible}")

    if not eligible:
        print()
        print("STOP: candidate does not qualify. No assignment will be created. Report this and wait.")
        conn.close()
        return

    before_total = conn.execute("SELECT COUNT(*) FROM campaign_assignments").fetchone()[0]
    before_lead_rows = conn.execute(
        "SELECT campaign_id, assignment_status FROM campaign_assignments WHERE lead_id = ? ORDER BY id", (lead.lead_id,)
    ).fetchall()
    before_verification_status = lead.email_verification_status
    before_evidence_level = lead.email_local_evidence_level

    print()
    print("=== Preflight passed. Creating exactly one review-only assignment. ===")
    assignment = create_local_evidence_review_assignment(
        conn, lead, SELECTED_CAMPAIGN_ID, campaigns_by_id,
        run_id="local_evidence_review_assignment_pilot_20261010",
    )

    after_total = conn.execute("SELECT COUNT(*) FROM campaign_assignments").fetchone()[0]
    after_lead_rows = conn.execute(
        "SELECT campaign_id, assignment_status FROM campaign_assignments WHERE lead_id = ? ORDER BY id", (lead.lead_id,)
    ).fetchall()
    after_lead = repository.get_lead(conn, lead.lead_id)

    print()
    print("=== RESULT ===")
    print(f"Assignment id: {assignment.id}, status: {assignment.assignment_status!r}")
    print(f"campaign_assignments total count: before={before_total} after={after_total} (delta={after_total - before_total})")
    print(f"This lead's assignment rows before: {[tuple(r) for r in before_lead_rows]}")
    print(f"This lead's assignment rows after:  {[tuple(r) for r in after_lead_rows]}")
    print(f"email_verification_status: before={before_verification_status!r} after={after_lead.email_verification_status!r} "
          f"(must be unchanged: {before_verification_status == after_lead.email_verification_status})")
    print(f"email_local_evidence_level: before={before_evidence_level!r} after={after_lead.email_local_evidence_level!r} "
          f"(must remain 'locally_plausible': {after_lead.email_local_evidence_level == 'locally_plausible'})")
    print(f"assignment_status == LOCAL_EVIDENCE_ASSIGNMENT_STATUS constant: {assignment.assignment_status == LOCAL_EVIDENCE_ASSIGNMENT_STATUS}")

    conn.close()


if __name__ == "__main__":
    main()
