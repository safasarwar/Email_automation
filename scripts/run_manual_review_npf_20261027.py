"""2026-10-27: put ONE lead - National Psoriasis Foundation - into the existing
manual-review queue (leadgen/quarantine/review_queue.py, CLAUDE.md §28).

Production audit 2026-10-27: a patient-advocacy nonprofit, labelled
"CBD & Wellness" only by the contact-discovery source, scored 100 and was
exported to camp-01..05. That label is not evidence of packaging fit.

Identified by its stable lead_id (never a sheet row number) and checked
against its domain before anything is written. Uses quarantine_lead()
unchanged: an open quarantine_entries row + lead status 'blocked' (which
stops the pipeline reprocessing/re-qualifying it). Nothing else is touched:
no assignment, export record or Google Sheet row is changed or deleted.

Default is a report only; --apply writes. Idempotent: an open entry for the
lead means nothing more is written.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from leadgen.quarantine.review_queue import list_open, quarantine_lead  # noqa: E402
from leadgen.storage import repository  # noqa: E402
from leadgen.storage.db import connect, init_db  # noqa: E402

LEAD_ID = "2923a19de465459c856e87ba4a5c9337"
EXPECTED_DOMAIN = "psoriasis.org"
REASON_CATEGORY = "suspicious_data"
DETAILS = (
    "Manual fit review (2026-10-27 production audit): National Psoriasis Foundation is a patient-advocacy "
    "nonprofit; its 'CBD & Wellness' industry is only the contact-discovery source's label, so the ICP score "
    "of 100 is not evidence of packaging fit. Already exported to camp-01..camp-05 - those rows and records "
    "are left unchanged pending a human decision; do not re-qualify on the industry label."
)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--apply", action="store_true", help="write the review entry (default: report only)")
    parser.add_argument("--db", default=str(REPO_ROOT / "data" / "leadgen.db"))
    args = parser.parse_args()

    conn = connect(Path(args.db))
    init_db(conn)
    try:
        lead = repository.get_lead(conn, LEAD_ID)
        if lead is None or (lead.company_domain or "").lower() != EXPECTED_DOMAIN:
            print(f"STOP: lead {LEAD_ID} not found or its domain is not {EXPECTED_DOMAIN} - nothing written.")
            return 2
        print(f"lead {LEAD_ID}: {lead.company_name!r} {lead.company_domain} industry={lead.industry!r} "
              f"status={lead.status!r}")
        for a in repository.list_current_assignments(conn, LEAD_ID):
            print(f"  {a.campaign_id}: {a.assignment_status}")
        existing = [e for e in list_open(conn) if e.lead_id == LEAD_ID]
        if existing:
            print(f"already in manual review (entry {existing[0].id}, {existing[0].reason_category}) - nothing written.")
            return 0
        if not args.apply:
            print(f"report only - would add a '{REASON_CATEGORY}' review entry. Re-run with --apply.")
            return 0
        entry = quarantine_lead(conn, lead, reason_category=REASON_CATEGORY, details=DETAILS)
        print(f"added manual-review entry {entry.id} ({REASON_CATEGORY}); lead status now 'blocked'.")
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
