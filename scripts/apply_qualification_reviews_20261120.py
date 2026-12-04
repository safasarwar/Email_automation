"""Records the 2026-11-20 client-authorized qualification review decisions.

Input: data/audits/qualification_review_decisions_20261120.txt
    domain | Q:camps | R:camps | reason
For every lead whose company domain matches, writes one qualification_reviews
row per listed campaign (QUALIFIED or REJECTED) with the reason, the evidence
(company website + its title from the cached read) and the reviewer.

Append-only and idempotent: a pair already carrying the same decision from
this review is skipped. Never deletes or edits anything. A QUALIFIED review
only resolves a NEEDS_REVIEW pair - it cannot overturn an automatic REJECTED
(leadgen/verification/qualification.py apply_review). Campaigns not listed
for a company keep the automatic outcome (NEEDS_REVIEW stays NEEDS_REVIEW).

Usage: .venv/Scripts/python.exe scripts/apply_qualification_reviews_20261120.py [--apply]
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from leadgen.verification.homepage_evidence import CACHE_PROVIDER  # noqa: E402
from leadgen.verification.qualification import QUALIFIED, REJECTED, record_review  # noqa: E402

REVIEWER = "Claude review (client-authorized, 2026-11-20)"
DECISIONS = ROOT / "data" / "audits" / "qualification_review_decisions_20261120.txt"


def parse(path: Path) -> list[tuple[str, list[str], list[str], str]]:
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip() or line.startswith("#"):
            continue
        domain, q, r, reason = [p.strip() for p in line.split("|", 3)]
        camps = lambda s: [f"camp-{c.strip()}" for c in s.split(":", 1)[1].split(",") if c.strip()]  # noqa: E731
        out.append((domain.lower(), camps(q), camps(r), reason))
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--db", default=str(ROOT / "data" / "leadgen.db"))
    args = ap.parse_args()
    conn = sqlite3.connect(args.db)
    stats = {"companies": 0, "reviews_written": 0, "already_recorded": 0, "no_matching_lead": 0}
    for domain, qualified, rejected, reason in parse(DECISIONS):
        stats["companies"] += 1
        leads = [r[0] for r in conn.execute(
            "SELECT lead_id FROM leads WHERE lower(replace(company_domain, 'www.', '')) = ?", (domain,))]
        if not leads:
            stats["no_matching_lead"] += 1
            continue
        row = conn.execute("SELECT result_json FROM provider_cache WHERE provider=? AND cache_key=?",
                           (CACHE_PROVIDER, domain)).fetchone()
        title = json.loads(row[0]).get("title", "")[:150] if row else ""
        evidence = f"https://{domain}/ - site title: {title!r}"
        for decision, camps in ((QUALIFIED, qualified), (REJECTED, rejected)):
            for cid in camps:
                for lead_id in leads:
                    dup = conn.execute(
                        "SELECT 1 FROM qualification_reviews WHERE lead_id=? AND campaign_id=? AND decision=? "
                        "AND reviewed_by=? ORDER BY id DESC LIMIT 1", (lead_id, cid, decision, REVIEWER)).fetchone()
                    if dup:
                        stats["already_recorded"] += 1
                        continue
                    if args.apply:
                        record_review(conn, lead_id=lead_id, campaign_id=cid, decision=decision, reason=reason,
                                      evidence=evidence, reviewed_by=REVIEWER)
                    stats["reviews_written"] += 1
    print(json.dumps({"applied": args.apply, **stats}, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
