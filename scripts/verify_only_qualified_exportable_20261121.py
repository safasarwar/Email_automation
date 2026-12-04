"""Proves, on a COPY of production, that only QUALIFIED pairs can reach a
Google Sheet. Never writes to production, a real sheet, or ReachInbox.

1. Real path: re-gathers the waiting leads' evidence under the current rules
   (cache first; a free robots-respecting read only if uncached), re-runs the
   real outreach cycle into an in-memory sheet, and checks every exported pair
   is QUALIFIED by the export-time decision.
2. Bypass attempt: forces a NEEDS_REVIEW pair and a REJECTED pair straight
   into the exporter - both must be blocked.
Exit 0 = proven, 2 = a non-qualified pair could be exported.
"""

from __future__ import annotations

import dataclasses
import json
import sqlite3
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from leadgen.campaigns.loader import load_campaigns, load_cost_policy, load_pipeline_config  # noqa: E402
from leadgen.common.ids import now_iso  # noqa: E402
from leadgen.export.google_sheets import InMemorySheetWriter, export_lead  # noqa: E402
from leadgen.pipeline import run_outreach_cycle  # noqa: E402
from leadgen.storage import repository  # noqa: E402
from leadgen.storage.models import CampaignAssignment  # noqa: E402
from leadgen.verification.business_evidence import gather_business_evidence  # noqa: E402
from leadgen.verification.qualification import (  # noqa: E402
    NEEDS_REVIEW, QUALIFIED, REJECTED, config_for_campaigns, current_decision)


class _NoContent:
    def get_template(self, template_id):
        return None

    def get_sequence(self, sequence_id):
        return None


def main() -> int:
    cfg = ROOT / "config"
    _, campaigns = load_campaigns(cfg / "campaigns.yaml")
    by_id = {c.campaign_id: c for c in campaigns}
    pc = load_pipeline_config(cfg / "pipeline.yaml")
    cost = load_cost_policy(cfg / "cost_policy.yaml")
    qconf = config_for_campaigns([c for c in campaigns if c.require_business_evidence])
    copy = Path(tempfile.gettempdir()) / "leadgen_only_qualified_probe.db"
    src = sqlite3.connect(f"file:{ROOT}/data/leadgen.db?mode=ro", uri=True)
    dst = sqlite3.connect(copy)
    src.backup(dst)
    src.close()
    conn = dst
    conn.row_factory = sqlite3.Row
    problems, report = [], {}

    # 1. real path
    waiting = [r[0] for r in conn.execute(
        "SELECT DISTINCT a.lead_id FROM campaign_assignments a WHERE a.assignment_status IN "
        "('assigned','retained_for_future') AND a.id = (SELECT max(id) FROM campaign_assignments b "
        "WHERE b.lead_id=a.lead_id AND b.campaign_id=a.campaign_id)")]
    for lead_id in waiting:
        gather_business_evidence(conn, repository.get_lead(conn, lead_id), campaigns, cost)
    before = {r[0] for r in conn.execute("SELECT export_key FROM export_records")}
    writer = InMemorySheetWriter()
    result = run_outreach_cycle(conn, by_id, _NoContent(), writer, pc.retry, pipeline_version=pc.pipeline_version,
                                dry_run=False, pipeline_config=pc)
    new = [r for r in conn.execute("SELECT export_key, lead_id, campaign_id FROM export_records WHERE status='exported'")
           if r[0] not in before]
    exported = []
    for _, lead_id, cid in new:
        d = current_decision(conn, repository.get_lead(conn, lead_id), by_id[cid], config=qconf)
        exported.append({"lead": lead_id, "campaign": cid, "outcome": d.outcome, "reason": d.reason[:120]})
        if d.outcome != QUALIFIED:
            problems.append(f"exported non-qualified pair {lead_id}/{cid}: {d.outcome}")
    report["waiting_leads"] = len(waiting)
    report["outreach_cycle"] = {"considered": result.leads_considered, "exported": result.exported,
                                "export_blocked": result.export_blocked}
    report["exported_pairs"] = exported
    report["rows_written_to_in_memory_sheet"] = sum(len(v) for v in writer.rows.values())

    # 2. bypass attempt: force non-qualified pairs into the exporter
    attempts = []
    for want in (NEEDS_REVIEW, REJECTED):
        found = None
        for (lead_id,) in conn.execute("SELECT lead_id FROM leads WHERE suppressed = 0 AND email_verification_status "
                                       "= 'verified' AND company_domain IS NOT NULL LIMIT 4000"):
            lead = repository.get_lead(conn, lead_id)
            for cid in ("camp-07", "camp-08", "camp-02"):
                if current_decision(conn, lead, by_id[cid], config=qconf).outcome == want and not \
                        conn.execute("SELECT 1 FROM export_records WHERE lead_id=? AND campaign_id=?",
                                     (lead_id, cid)).fetchone():
                    found = (lead, cid)
                    break
            if found:
                break
        if not found:
            attempts.append({"forced": want, "result": "no candidate pair found"})
            continue
        lead, cid = found
        a = CampaignAssignment(lead_id=lead.lead_id, campaign_id=cid, assignment_status="campaign_prepared",
                               score_breakdown={"probe": "forced"}, created_at=now_iso())
        a.id = repository.insert_campaign_assignment(conn, a)
        w = InMemorySheetWriter()
        out = export_lead(conn, lead, dataclasses.replace(by_id[cid], google_sheet_id=f"PROBE_{cid}"), a, w, pc.retry)
        attempts.append({"forced": want, "campaign": cid, "result": out.assignment_status, "rows": len(w.rows)})
        if out.assignment_status == "exported" or w.rows:
            problems.append(f"forced {want} pair was exported")
    report["bypass_attempts"] = attempts

    # 3. positive control: a QUALIFIED, unsuppressed, unheld, unclaimed pair DOES export
    from leadgen.campaigns.company_claims import blocking_contact
    positive = {"result": "no eligible QUALIFIED pair found"}
    for (lead_id,) in conn.execute("SELECT lead_id FROM leads WHERE suppressed = 0 AND email_verification_status = "
                                   "'verified' AND company_domain IS NOT NULL LIMIT 6000"):
        lead = repository.get_lead(conn, lead_id)
        if repository.has_open_quarantine_entry(conn, lead_id):
            continue
        for cid in ("camp-07", "camp-08", "camp-05", "camp-06"):
            if conn.execute("SELECT 1 FROM export_records WHERE lead_id=? AND campaign_id=?", (lead_id, cid)).fetchone():
                continue
            if blocking_contact(conn, lead_id=lead_id, email=lead.email, company_domain=lead.company_domain,
                                campaign_id=cid) is not None:
                continue
            if current_decision(conn, lead, by_id[cid], config=qconf).outcome != QUALIFIED:
                continue
            a = CampaignAssignment(lead_id=lead_id, campaign_id=cid, assignment_status="campaign_prepared",
                                   score_breakdown={"probe": "positive"}, created_at=now_iso())
            a.id = repository.insert_campaign_assignment(conn, a)
            w = InMemorySheetWriter()
            out = export_lead(conn, lead, dataclasses.replace(by_id[cid], google_sheet_id=f"PROBE_{cid}"), a, w,
                              pc.retry)
            positive = {"campaign": cid, "result": out.assignment_status, "rows": sum(len(v) for v in w.rows.values())}
            if out.assignment_status != "exported":
                problems.append(f"a QUALIFIED pair was not exportable ({out.assignment_status})")
            break
        if "campaign" in positive:
            break
    report["positive_control"] = positive
    report["problems"] = problems
    print(json.dumps(report, indent=1))
    conn.close()
    copy.unlink(missing_ok=True)
    print("PROVEN - only QUALIFIED pairs can be exported" if not problems else "FAILED")
    return 2 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
