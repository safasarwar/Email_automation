"""2026-10-29 PREPARED (not executed) import of reviewed leads from the
isolated replenishment batch (data/replenishment_batch_20261028.db) into
production - only with --apply, after explicit client approval.

Why not the existing importers (scripts/run_manual_*_import_*.py): they feed
leads back through the live pipeline, which re-verifies every email (it
could change the stored verification) and EXPORTS to Google Sheets. Both are
forbidden here. This copies exactly what the batch produced instead:

  * the lead row as verified in the batch (status, verification result,
    provider, timestamp, chain - unchanged, never relabelled), its
    lead_sources row(s), and ONE "assigned" campaign_assignments row for the
    destination campaign carrying the batch's routing evidence;
  * plus an OPEN manual-review entry (the 2026-10-28 hold convention), so
    no outreach, retry, recovery or export route can use the lead until the
    client resolves it. Nothing is exported and nothing is sent.

Refused per row (nothing written for it) when production already holds the
lead_id, the same email (any status), the same source record, the same
company domain, a matching suppression entry, or when the email is not a
fresh `verified` (CLAUDE.md 12A TTL) at import time. Production rows are
never updated, so newer production data can never be overwritten.

--apply: a verified backup first (SQLite online backup + integrity_check),
then ONE transaction for every row - all or nothing. Idempotent: a re-run
finds the rows already present and writes nothing.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from leadgen.campaigns.loader import load_pipeline_config  # noqa: E402
from leadgen.common.ids import now_iso  # noqa: E402
from leadgen.sourcing.domain_exclusion import normalize_exclusion_domain  # noqa: E402
from leadgen.storage import repository  # noqa: E402
from leadgen.verification.email_verify import needs_verification  # noqa: E402

PROD_DB = REPO_ROOT / "data" / "leadgen.db"
BATCH_DB = REPO_ROOT / "data" / "replenishment_batch_20261028.db"
MANIFEST_PATH = REPO_ROOT / "Docs" / "reviews" / "2026-10-29_batch_import_manifest.json"
REPORT_PATH = REPO_ROOT / "Docs" / "reviews" / "2026-10-29_batch_lead_audit.md"
RUN_ID = "batch_import_20261029"
HOLD_CATEGORY = "ambiguous_assignment"

# Audit decisions (2026-10-29) - lead_id -> (decision, destination, reason).
DECISIONS = {
    # camp-08
    "06d3340e70354abeabba14e3c5d639ee": ("import", "camp-08", "Soap on a Rope - the company name is a soap product; owner"),
    "15de28d787b44e8d93fd3d21c8eef074": ("import", "camp-08", "Naples Soap Company - soap maker by name; CEO; first of two contacts"),
    "641341fe3a2448948ffcf3d198160b6b": ("hold", "camp-08", "Naples Soap Company second contact (also CEO) - one contact per company in the first import"),
    "44ce5bd2136c4959bd786081f648cfd9": ("import", "camp-08", "Oregon Soap Company - soap maker by name; President"),
    # camp-07
    "af0430b5f2ed4056bee99fd463829371": ("import", "camp-07", "Harlem Candle Co. - candle maker by name; Founder/CEO"),
    "bfd29a1098d64f6e8be912409e825d65": ("import", "camp-07", "Kalamazoo Candle Company - candle maker by name; CEO/Founder"),
    "5109596ce0e944d78e5fe0f7895145ed": ("import", "camp-07", "Barn Candle Company - candle maker by name; Owner"),
    "a110f7e088f54a8e8bcdb944b15aa162": ("import", "camp-07", "Candle Warmers Etc. - the one selected contact: owner and chief operations officer"),
    "09dc82df694c4159823686fd82baef54": ("hold", "camp-07", "Candle Warmers Etc. additional contact - one contact per company"),
    "a2d6f612e1b3471fa43058c3294da0d0": ("hold", "camp-07", "Candle Warmers Etc. additional contact - one contact per company"),
    "7a4461976e5f4eaab7235994419e2de5": ("hold", "camp-07", "Candle Warmers Etc. additional contact (secondary-tier title) - one contact per company"),
    "84a59b8e1f344e8ca8c86bd4d158e3ac": ("hold", "camp-07", "The Roman Candle - the name alone does not establish a candle or product business"),
}


def _ro(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def row_checks(prod, lead, sources, ttl_days: int) -> list[str]:
    """Why this lead must NOT be imported into `prod` right now (empty = ok)."""
    problems = []
    if prod.execute("SELECT 1 FROM leads WHERE lead_id = ?", (lead.lead_id,)).fetchone():
        problems.append("lead_id already in production")
    for email in {e.lower() for e in (lead.email, lead.verified_email) if e}:
        if prod.execute("SELECT 1 FROM leads WHERE lower(email) = ? OR lower(verified_email) = ?", (email, email)).fetchone():
            problems.append("same email already in production")
        if prod.execute("SELECT 1 FROM suppression_entries WHERE type = 'email' AND lower(value) = ?", (email,)).fetchone():
            problems.append("email suppressed")
    domain = normalize_exclusion_domain(lead.company_domain)
    if domain:
        if any(normalize_exclusion_domain(d) == domain for (d,) in prod.execute(
                "SELECT company_domain FROM leads WHERE company_domain IS NOT NULL")):
            problems.append("company domain already in production")
        if prod.execute("SELECT 1 FROM suppression_entries WHERE type = 'domain' AND lower(value) = ?", (domain,)).fetchone():
            problems.append("domain suppressed")
    for s in sources:
        if s.source_record_id and prod.execute("SELECT 1 FROM lead_sources WHERE source = ? AND source_record_id = ?",
                                               (s.source, s.source_record_id)).fetchone():
            problems.append("same source record already in production")
    if lead.suppressed:
        problems.append("suppressed in the batch")
    if needs_verification(lead, ttl_days):
        problems.append(f"email not a fresh verified result ({lead.email_verification_status}, {lead.email_verified_at})")
    return sorted(set(problems))


def plan(prod, batch, ttl_days: int) -> list[dict]:
    rows = []
    for lead_id, (decision, destination, reason) in DECISIONS.items():
        lead = repository.get_lead(batch, lead_id)
        if lead is None:
            rows.append({"lead_id": lead_id, "decision": "missing", "reason": "not in the batch database"})
            continue
        sources = repository.list_lead_sources(batch, lead_id)
        assignment = repository.get_current_assignment(batch, lead_id, destination)
        problems = row_checks(prod, lead, sources, ttl_days)
        rows.append({
            "lead_id": lead_id, "decision": decision if not (decision == "import" and problems) else "blocked",
            "destination": destination, "reason": reason, "blocking_checks": problems,
            "company": lead.company_name, "domain": lead.company_domain, "contact": f"{lead.first_name} {lead.last_name}",
            "job_title": lead.job_title, "industry": lead.industry,
            "verification": {"status": lead.email_verification_status, "provider": lead.email_verification_provider,
                             "reason": lead.email_verification_reason, "verified_at": lead.email_verified_at},
            "batch_assignment": None if assignment is None else {
                "status": assignment.assignment_status, "score": (assignment.score_breakdown or {}).get("score"),
                "title_tier": (assignment.score_breakdown or {}).get("title_tier_matched"),
                "matched_rules": (assignment.score_breakdown or {}).get("matched_rules")},
            "would_insert": None if decision != "import" else {
                "leads": "1 row - the batch lead copied unchanged except status='blocked' (review-hold convention)",
                "lead_sources": [{"source": s.source, "source_record_id": s.source_record_id} for s in sources],
                "campaign_assignments": {"campaign_id": destination, "assignment_status": "assigned",
                                         "run_id": RUN_ID, "score_breakdown": "batch routing evidence + phase"},
                "quarantine_entries": {"reason_category": HOLD_CATEGORY, "resolved": 0},
            },
        })
    return rows


def _verified_backup(prod_path: Path) -> Path:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    target = prod_path.with_name(f"leadgen_before_batch_import_{stamp}.db")
    src, dst = sqlite3.connect(f"file:{prod_path}?mode=ro", uri=True), sqlite3.connect(str(target))
    try:
        src.backup(dst)
        if dst.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise RuntimeError("backup failed its integrity check - nothing imported")
        for table in ("leads", "campaign_assignments", "export_records", "quarantine_entries"):
            if src.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] != dst.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]:
                raise RuntimeError(f"backup row count differs for {table} - nothing imported")
    finally:
        src.close()
        dst.close()
    return target


def apply(prod_path: Path, batch, rows: list[dict], ttl_days: int, *, backup=_verified_backup) -> dict:
    """One transaction for every importable row; re-checks each row inside it."""
    from leadgen.storage.repository import _LEAD_COLUMNS, _lead_to_params

    todo = [r for r in rows if r["decision"] == "import"]
    if not todo:
        return {"imported": 0, "backup": None}
    backup_path = backup(prod_path)
    conn = sqlite3.connect(str(prod_path), isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    imported = 0
    try:
        conn.execute("BEGIN IMMEDIATE")
        for r in todo:
            lead = repository.get_lead(batch, r["lead_id"])
            sources = repository.list_lead_sources(batch, r["lead_id"])
            if row_checks(conn, lead, sources, ttl_days):
                continue  # changed since the plan - skipped, never forced
            assignment = repository.get_current_assignment(batch, r["lead_id"], r["destination"])
            lead.status = "blocked"
            lead.updated_at = now_iso()
            conn.execute(f"INSERT INTO leads ({', '.join(_LEAD_COLUMNS)}) VALUES ({', '.join('?' for _ in _LEAD_COLUMNS)})",
                         _lead_to_params(lead))
            for s in sources:
                conn.execute("INSERT INTO lead_sources (lead_id, source, source_record_id, raw_payload_json, ingested_at) "
                             "VALUES (?, ?, ?, ?, ?)", (s.lead_id, s.source, s.source_record_id,
                                                        json.dumps(s.raw_payload) if s.raw_payload is not None else None,
                                                        s.ingested_at))
            evidence = {**(assignment.score_breakdown or {}), "phase": RUN_ID,
                        "batch_status": assignment.assignment_status, "audit_reason": r["reason"]}
            conn.execute("INSERT INTO campaign_assignments (lead_id, campaign_id, assignment_status, score_breakdown_json, "
                         "personalization_json, template_id, prepared_at, run_id, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                         (r["lead_id"], r["destination"], "assigned", json.dumps(evidence), None, None, None, RUN_ID, now_iso()))
            conn.execute("INSERT INTO quarantine_entries (lead_id, reason_category, details, created_at, resolved, "
                         "resolved_at, resolution_note) VALUES (?,?,?,?,0,NULL,NULL)",
                         (r["lead_id"], HOLD_CATEGORY,
                          f"HOLD: imported {now_iso()[:10]} from the 2026-10-28 dry-run batch for {r['destination']}; "
                          "held until the client approves release. Resolve to release.", now_iso()))
            imported += 1
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()
    return {"imported": imported, "backup": str(backup_path)}


def render(rows: list[dict]) -> str:
    lines = ["# Batch lead audit and proposed import, 2026-10-29", "",
             "Source: the isolated dry-run batch (`data/replenishment_batch_20261028.db`). Evidence is what the batch "
             "recorded: the Actor matched the search term in the company's own keywords/name, the company name/domain "
             "names the campaign's product (the router's evidence rule), and the router's ICP score and title tier. "
             "No website was checked. Every email was verified by the free chain (EmailAwesome VALID) on 2026-10-28; "
             "under the 30-day rule it stays exportable until 2026-11-27.", "",
             "| decision | lead_id | company | domain | contact | title | destination | score / tier | email | in production? | reason |",
             "|---|---|---|---|---|---|---|---|---|---|---|"]
    for r in rows:
        a = r.get("batch_assignment") or {}
        v = r.get("verification") or {}
        prod = "; ".join(r.get("blocking_checks") or []) or "no (no lead, email, domain or source match)"
        lines.append(f"| {r['decision']} | `{r['lead_id']}` | {r.get('company')} | {r.get('domain')} | {r.get('contact')} | "
                     f"{r.get('job_title')} | {r.get('destination')} | {a.get('score')} / {a.get('title_tier')} | "
                     f"{v.get('status')} {str(v.get('verified_at'))[:10]} | {prod} | {r['reason']} |")
    lines += ["", "Suppressed: none. Open review entries: none. Exported anywhere: none.", "",
              "Import (not executed): leads + lead_sources + one `assigned` assignment + an OPEN review hold per row, "
              "in one transaction after a verified backup - see the JSON manifest beside this file."]
    return "\n".join(lines) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--apply", action="store_true", help="import the approved rows (needs client approval)")
    args = parser.parse_args()
    ttl = load_pipeline_config(REPO_ROOT / "config" / "pipeline.yaml").email_verification_ttl_days
    prod, batch = _ro(PROD_DB), _ro(BATCH_DB)
    try:
        rows = plan(prod, batch, ttl)
    finally:
        prod.close()
    MANIFEST_PATH.write_text(json.dumps({"generated_at": now_iso(), "run_id": RUN_ID, "rows": rows}, indent=1),
                             encoding="utf-8")
    REPORT_PATH.write_text(render(rows), encoding="utf-8")
    print(json.dumps({d: sum(r["decision"] == d for r in rows) for d in ("import", "hold", "blocked", "missing")}))
    print(f"manifest: {MANIFEST_PATH}\nreport: {REPORT_PATH}")
    if args.apply:
        print(json.dumps(apply(PROD_DB, batch, rows, ttl)))
    else:
        print("(report only - nothing imported)")
    batch.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
