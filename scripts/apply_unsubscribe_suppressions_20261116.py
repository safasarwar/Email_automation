"""One-off, client-authorized 2026-11-16: suppress the three unsubscribe
replies found in the ReachInbox audit (Onebox, Primary inbox).

Each entry keeps the verbatim opt-out sentence, the reply date, the campaign
replied to and the sending mailbox in its suppression reason (the audit
record). Scope follows exactly what was asked:
  * passionplanner.com contact asked "Please unsubscribe me" -> that EMAIL only;
  * DoSomething.org asked to "take DoSomething off your mailing list" ->
    the whole DOMAIN (the reply came from a staff member, the outreach had
    gone to the organisation's donations inbox);
  * Bathing Culture asked to "unsubscribe this email and remove our domain"
    -> the whole DOMAIN.

Idempotent (suppression_list.add_* skip an existing entry). After adding,
every lead matching an entry is marked suppressed, and the script verifies
that no matching lead can pass check_suppression().

  python scripts/apply_unsubscribe_suppressions_20261116.py          # dry run
  python scripts/apply_unsubscribe_suppressions_20261116.py --apply
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from leadgen.storage import repository  # noqa: E402
from leadgen.storage.db import connect, init_db  # noqa: E402
from leadgen.suppression.suppression_list import add_domain, add_email, check_suppression, enforce_suppression  # noqa: E402

DB = REPO_ROOT / "data" / "leadgen.db"
SOURCE = "reachinbox_onebox_reply_audit_20261116"

REQUESTS = [
    {"type": "email", "value": "angelia@passionplanner.com",
     "reply": {"date": "2026-11-03", "campaign": "camp-03 (Wholesale Custom Boxes)",
               "mailbox": "bryan@wholesalecustomboxes.com", "from": "Angelia Trinidad",
               "subject": "Re: Transform Your Packaging Strategy",
               "opt_out_text": "Please unsubscribe me from your mailing list."}},
    {"type": "domain", "value": "dosomething.org",
     "reply": {"date": "2026-10-02", "campaign": "camp-06 (Custom Cigarette Packaging)",
               "mailbox": "bryan (camp-06 sender; outreach went to donate@dosomething.org)",
               "from": "Katie Tynes, VP Development, DoSomething.org",
               "subject": "Re: Quick Follow-Up on Our Packaging Solutions",
               "opt_out_text": "Could you please take DoSomething off your mailing list?"}},
    {"type": "domain", "value": "bathingculture.com",
     "reply": {"date": "2026-09-22", "campaign": "camp-08 (Custom Soap Packaging)",
               "mailbox": "adam (camp-08 sender)", "from": "Tim Hollinger, Bathing Culture",
               "subject": "Re: First impressions matter (especially for soap)",
               "opt_out_text": "Please unsubscribe this email and remove our domain from your list."}},
]


def matching_leads(conn, entry) -> list:
    if entry["type"] == "email":
        rows = conn.execute("SELECT lead_id FROM leads WHERE lower(email) = ?", (entry["value"],)).fetchall()
    else:
        d = entry["value"]
        rows = conn.execute("SELECT lead_id FROM leads WHERE lower(company_domain) IN (?, ?) OR lower(email) LIKE ?",
                            (d, "www." + d, "%@" + d)).fetchall()
    return [r[0] for r in rows]


def main(argv=None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)
    conn = connect(DB)
    init_db(conn)
    report = []
    for entry in REQUESTS:
        reason = "unsubscribe request (verbatim reply): " + json.dumps(entry["reply"], ensure_ascii=False)
        lead_ids = matching_leads(conn, entry)
        exported = conn.execute(
            f"SELECT campaign_id, count(*) FROM export_records WHERE lead_id IN ({','.join('?' * len(lead_ids))}) "
            "GROUP BY campaign_id", lead_ids).fetchall() if lead_ids else []
        if args.apply:
            (add_email if entry["type"] == "email" else add_domain)(conn, entry["value"], reason=reason, source=SOURCE)
            for lead_id in lead_ids:
                lead = repository.get_lead(conn, lead_id)
                lead = enforce_suppression(conn, lead)
                repository.update_lead(conn, lead)
        unblocked = [lid for lid in lead_ids
                     if not check_suppression(conn, email=repository.get_lead(conn, lid).email,
                                              company_domain=repository.get_lead(conn, lid).company_domain)[0]]
        report.append({"scope": entry["type"], "value": entry["value"], "matching_leads": len(lead_ids),
                       "exported_to": {r[0]: r[1] for r in exported}, "still_unblocked": len(unblocked)})
    print(json.dumps({"applied": args.apply, "entries": report}, indent=1))
    if args.apply and any(r["still_unblocked"] for r in report):
        print("ERROR: some matching leads are not blocked")
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
