"""READ-ONLY: every exported (lead, campaign) pair that does NOT qualify for
its assigned campaign under the current rules (latest cached website
evidence + recorded reviews), split by whether the contact can still be
emailed in ReachInbox.

ReachInbox state comes from the 2026-11-17/18 captures:
  * data/reachinbox/pending_duplicate_audit_20261117.csv  (pending rows at audit)
  * data/reachinbox/cleanup_targets_20261117.json         (what was paused)
A pair is "still active" when it was pending at the audit and was NOT paused
in the cleanup (i.e. a keep lead). Everything else had completed its sequence,
was blocked, or was already paused - nothing left to stop.

Output: data/audits/failing_exported_contacts_20261120.csv (+ JSON summary).
Changes nothing in the database or in ReachInbox.
"""

from __future__ import annotations

import collections
import csv
import json
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from leadgen.campaigns.loader import load_campaigns  # noqa: E402
from leadgen.storage import repository  # noqa: E402
from leadgen.verification.qualification import QUALIFIED, config_for_campaigns, current_decision  # noqa: E402


def main() -> int:
    _, campaigns = load_campaigns(ROOT / "config" / "campaigns.yaml")
    by_id = {c.campaign_id: c for c in campaigns}
    conf = config_for_campaigns([c for c in campaigns if c.require_business_evidence])
    conn = sqlite3.connect(f"file:{ROOT}/data/leadgen.db?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row

    pending = {}
    for r in csv.DictReader(open(ROOT / "data" / "reachinbox" / "pending_duplicate_audit_20261117.csv", encoding="utf-8")):
        pending[(r["campaign"], r["email"].lower())] = r["state"]
    targets = json.load(open(ROOT / "data" / "reachinbox" / "cleanup_targets_20261117.json", encoding="utf-8"))
    paused = {(c, e.lower()) for c, emails in targets["targets"].items() for e in emails}
    paused |= {("camp-04", e.lower()) for e in targets["hold"]}

    rows, stats = [], collections.Counter()
    for e in conn.execute("SELECT e.lead_id, e.campaign_id, e.exported_at FROM export_records e "
                          "WHERE e.status = 'exported' ORDER BY e.campaign_id, e.exported_at"):
        lead = repository.get_lead(conn, e["lead_id"])
        d = current_decision(conn, lead, by_id[e["campaign_id"]], config=conf)
        if d.outcome == QUALIFIED:
            stats["qualified"] += 1
            continue
        key = (e["campaign_id"], (lead.email or "").lower())
        if key in pending and key not in paused:
            ri = f"STILL ACTIVE ({pending[key]})"
        elif key in paused:
            ri = "already paused 2026-11-18"
        else:
            ri = "sequence completed / blocked - nothing to stop"
        stats[f"{d.outcome}|{ri.split(' (')[0]}"] += 1
        rows.append({"campaign_id": e["campaign_id"], "email": lead.email, "company": lead.company_name,
                     "domain": lead.company_domain, "outcome": d.outcome, "reviewed": d.reviewed,
                     "business_type": d.business_type, "reason": d.reason[:200],
                     "reachinbox_status": ri, "lead_id": lead.lead_id, "exported_at": e["exported_at"]})
    out = ROOT / "data" / "audits" / "failing_exported_contacts_20261120.csv"
    with out.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)
    print(json.dumps(dict(stats), indent=1))
    print(f"report: {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
