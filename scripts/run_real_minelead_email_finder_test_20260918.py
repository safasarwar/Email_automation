"""ONE-TIME CONTROLLED REAL confirmation test — Minelead Email Finder
(authorized 2026-09-18, "final production-completion pass" task, §27:
"Exactly ONE real email-finder test... one existing real contact, known
first name, known last name, known company/domain").

Target: lauren.ireland@summerfridays.com - the SAME real lead used for
every prior real confirmation test in this project (Hunter standalone,
Abstract, MailVeri x5). Reusing it here (rather than inventing a new
target) keeps this test controlled and consistent with that established
precedent - it does NOT matter that this lead's email is already known;
the point is to confirm Minelead's real, documented /find contract
actually behaves as published, not to discover anything new.

Makes EXACTLY ONE real Minelead API call. No Hunter/Abstract/MailVeri/
Apify/Sheets call anywhere in this script. Does NOT modify the real lead's
stored data.

Run: python scripts/run_real_minelead_email_finder_test_20260918.py
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from dotenv import load_dotenv

load_dotenv(REPO_ROOT / ".env")

from leadgen.campaigns.loader import load_cost_policy
from leadgen.sourcing.minelead_email_finder import MineleadEmailFinderProvider, RequestsHttpTransport
from leadgen.storage import repository
from leadgen.storage.db import connect, init_db

TARGET_EMAIL = "lauren.ireland@summerfridays.com"


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass

    print("=== Real Minelead Email Finder confirmation test ===")
    print(f"Target: {TARGET_EMAIL} (same real lead used for every prior confirmation test)")
    print()

    config_dir = REPO_ROOT / "config"
    cost_policy = load_cost_policy(config_dir / "cost_policy.yaml")
    p = cost_policy.providers.get("minelead_email_finder")
    print("=== Current provider configuration ===")
    print(f"  minelead_email_finder: enabled={p.enabled} approved={p.approved} "
          f"cost_tier={p.cost_tier} paid_usage_authorized={p.paid_usage_authorized}")
    print()

    db_path = REPO_ROOT / "data" / "leadgen.db"
    conn = connect(db_path)
    init_db(conn)

    lead = repository.find_lead_by_email(conn, TARGET_EMAIL)
    if lead is None:
        print(f"FATAL: {TARGET_EMAIL} not found in the real database - refusing to invent a target.")
        conn.close()
        return 2
    print(f"  lead_id={lead.lead_id} first_name={lead.first_name!r} last_name={lead.last_name!r} "
          f"company_domain={lead.company_domain!r}")
    print()

    api_key = os.environ.get("MINELEAD_API_KEY")
    if not api_key:
        print("FATAL: MINELEAD_API_KEY not found in .env - refusing to invent one.")
        conn.close()
        return 2
    print(f"Key fingerprint (first 6 chars only, never the full key): {api_key[:6]}...")
    print()

    # A throwaway scratch database for the provider's cache table only -
    # NEVER the real database, so this confirmation call cannot leave any
    # trace in the real leads/cache tables.
    import tempfile
    scratch_dir = tempfile.mkdtemp(prefix="minelead_real_test_")
    scratch_conn = connect(Path(scratch_dir) / "scratch.db")
    init_db(scratch_conn)

    provider = MineleadEmailFinderProvider(api_key, RequestsHttpTransport(), scratch_conn)

    print(f"=== Making the ONE real call: GET https://api.minelead.io/v1/find/ ===")
    print(f"  domain={lead.company_domain} firstname={lead.first_name} lastname={lead.last_name}")
    print()

    result = provider.find_email(first_name=lead.first_name, last_name=lead.last_name, company_domain=lead.company_domain)

    print("=== Result ===")
    print(f"  provider_status: {result.status}")
    if result.candidate is not None:
        print(f"  email returned: {result.candidate.email}")
        print(f"  email_verification_status: {result.candidate.email_verification_status!r} (must be None - not auto-verified)")
    else:
        print("  no candidate returned (either genuinely not found, or the call failed - see provider_status above)")

    print()
    print("=== Can this result enter the existing email-verification workflow? ===")
    if result.candidate is not None and result.candidate.email:
        print("  YES - email present, email_verification_status is None, so leadgen/verification/email_verify.py's")
        print("  needs_verification() will correctly force a REAL verification attempt through the existing,")
        print("  unmodified chain (Hunter inline -> Hunter standalone -> Abstract -> MailVeri if/when usable ->")
        print("  local conservative checks -> hard export gate) before this email could ever be exported.")
    else:
        print("  N/A - no email was returned by this call.")

    print()
    print("=== IMPORTANT: this script did NOT modify the real lead's stored data ===")
    print("=== IMPORTANT: config/cost_policy.yaml was NOT modified by this script ===")

    conn.close()
    scratch_conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
