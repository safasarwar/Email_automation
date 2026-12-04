"""Pre-run safety check for the next export (client-authorized 2026-11-16,
Part 6). READ-ONLY towards production: copies data/leadgen.db to a temporary
file, runs the real outreach cycle against the COPY with an in-memory sheet
writer (no Google Sheets, no provider call), then checks every would-be
export:

  * no suppressed lead / suppressed email or domain is exported;
  * no person or company already exported to another campaign is exported
    (global cross-campaign restriction);
  * no lead under an open review hold is exported;
  * no export_key is duplicated and no historical export record changed;
  * the three 2026-11-16 unsubscribe suppressions are present and block
    every matching lead.

Exit 0 = safe; exit 2 = a safeguard could not be verified (do NOT run the
export). Prints what the next cycle would export per campaign.
"""

from __future__ import annotations

import json
import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from leadgen.campaigns.company_claims import blocking_contact  # noqa: E402
from leadgen.campaigns.loader import load_campaigns, load_pipeline_config  # noqa: E402
from leadgen.export.google_sheets import InMemorySheetWriter  # noqa: E402
from leadgen.pipeline import run_outreach_cycle  # noqa: E402
from leadgen.storage import repository  # noqa: E402
from leadgen.storage.db import connect, init_db  # noqa: E402
from leadgen.suppression.suppression_list import check_suppression  # noqa: E402

PROD_DB = REPO_ROOT / "data" / "leadgen.db"
REQUIRED_SUPPRESSIONS = [("email", "angelia@passionplanner.com"), ("domain", "dosomething.org"),
                         ("domain", "bathingculture.com")]


class _NoContent:
    def get(self, *a, **k):
        return None


def main() -> int:
    problems: list[str] = []
    _, campaigns = load_campaigns(REPO_ROOT / "config" / "campaigns.yaml")
    pipeline_config = load_pipeline_config(REPO_ROOT / "config" / "pipeline.yaml")
    if not pipeline_config.one_campaign_per_lead_per_day:
        problems.append("pipeline.yaml one_campaign_per_lead_per_day is not true")

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        copy = Path(tmp) / "copy.db"
        src = sqlite3.connect(f"file:{PROD_DB}?mode=ro", uri=True)
        dst = sqlite3.connect(str(copy))
        src.backup(dst)
        src.close()
        dst.close()
        conn = connect(copy)
        init_db(conn)

        for kind, value in REQUIRED_SUPPRESSIONS:
            if not conn.execute("SELECT 1 FROM suppression_entries WHERE type=? AND value=?", (kind, value)).fetchone():
                problems.append(f"missing suppression {kind}:{value}")
        unblocked = conn.execute(
            "SELECT lead_id, email, company_domain FROM leads WHERE lower(email)='angelia@passionplanner.com' "
            "OR lower(company_domain) IN ('dosomething.org','bathingculture.com') "
            "OR lower(email) LIKE '%@dosomething.org' OR lower(email) LIKE '%@bathingculture.com'").fetchall()
        for row in unblocked:
            if not check_suppression(conn, email=row["email"], company_domain=row["company_domain"])[0]:
                problems.append(f"lead {row['lead_id']} matches an unsubscribe but is not blocked")

        before = {r["export_key"]: tuple(r) for r in conn.execute("SELECT * FROM export_records")}
        held = {r[0] for r in conn.execute("SELECT DISTINCT lead_id FROM quarantine_entries WHERE resolved = 0")}
        writer = InMemorySheetWriter()
        result = run_outreach_cycle(conn, {c.campaign_id: c for c in campaigns}, _NoContent(), writer,
                                    pipeline_config.retry, pipeline_version=pipeline_config.pipeline_version,
                                    dry_run=False, pipeline_config=pipeline_config)
        after = {r["export_key"]: tuple(r) for r in conn.execute("SELECT * FROM export_records")}
        changed = [k for k, v in before.items() if after.get(k) != v and before[k][4] == "exported"]
        if changed:
            problems.append(f"{len(changed)} historical export record(s) changed")
        dupes = conn.execute("SELECT export_key, count(*) FROM export_records GROUP BY 1 HAVING count(*)>1").fetchall()
        if dupes:
            problems.append(f"duplicate export keys: {[d[0] for d in dupes][:5]}")

        new_keys = [k for k in after if k not in before and after[k][4] == "exported"]
        per_campaign: dict[str, int] = {}
        for key in new_keys:
            campaign_id, lead_id = key.split(":", 1)
            per_campaign[campaign_id] = per_campaign.get(campaign_id, 0) + 1
            lead = repository.get_lead(conn, lead_id)
            if lead.suppressed or check_suppression(conn, email=lead.email, company_domain=lead.company_domain)[0]:
                problems.append(f"would export suppressed lead {lead_id} to {campaign_id}")
            if lead_id in held:
                problems.append(f"would export held lead {lead_id}")
            # the new record itself is excluded: check against everything ELSE
            conn.execute("UPDATE export_records SET status='__probe__' WHERE export_key=?", (key,))
            block = blocking_contact(conn, lead_id=lead_id, email=lead.email, company_domain=lead.company_domain,
                                     campaign_id=campaign_id)
            conn.execute("UPDATE export_records SET status='exported' WHERE export_key=?", (key,))
            if block is not None:
                problems.append(f"would export {lead_id} to {campaign_id} although {block.campaign_id} "
                                f"already contacted it ({block.match})")
            # 2026-11-20: only a QUALIFIED pair (latest website evidence + any
            # recorded review) may ever be exported
            from leadgen.verification.qualification import QUALIFIED, current_decision
            campaign = next(c for c in campaigns if c.campaign_id == campaign_id)
            decision = current_decision(conn, lead, campaign)
            if decision.outcome != QUALIFIED:
                problems.append(f"would export {lead_id} to {campaign_id} although it is {decision.outcome}: "
                                f"{decision.reason}")
        rejected_cross = conn.execute(
            "SELECT count(*) FROM campaign_assignments WHERE run_id=? AND assignment_status='rejected' "
            "AND score_breakdown_json LIKE '%cross_campaign_block%'", (result.run_id,)).fetchone()[0] \
            if "score_breakdown_json" in {r[1] for r in conn.execute("PRAGMA table_info(campaign_assignments)")} else None
        conn.close()

    print(json.dumps({"would_export": per_campaign, "leads_considered": result.leads_considered,
                      "export_blocked": result.export_blocked, "rejected_by_cross_campaign_rule": rejected_cross,
                      "problems": problems}, indent=1))
    if problems:
        print("UNSAFE - do not run the export")
        return 2
    print("SAFE - every safeguard verified against a copy of production")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
