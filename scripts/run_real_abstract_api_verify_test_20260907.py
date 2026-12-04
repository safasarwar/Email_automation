"""ONE-TIME CONTROLLED REAL confirmation test — Abstract API Email
Validation (authorized 2026-09-07), directly comparable to the 2026-09-06
Hunter standalone verifier confirmation test.

Makes EXACTLY ONE real Abstract API call for the SAME real email address
already tested against Hunter's standalone verifier
(lauren.ireland@summerfridays.com, a real lead from the 2026-09-04 LA smoke
test, previously blocked with no fallback configured — Hunter's standalone
verifier separately re-confirmed `accept_all` for it on 2026-09-06). No
Hunter Discover/Domain Search/Email Finder/standalone-verifier call, and no
Google Sheets call, is made anywhere in this script.

This is NOT a reusable entrypoint — not scheduled, not referenced by any
other script, not wired into leadgen.verification.email_verify.verify_email()
or run_pipeline() in any way. It calls
leadgen.verification.abstract_api_verify.AbstractApiVerificationProvider
directly, bypassing leadgen/common/cost_policy.py's gate entirely —
deliberately, exactly mirroring the Hunter standalone-verifier confirmation
script's own precedent (config/cost_policy.yaml's
abstract_api_email_verification entry stays enabled: false; this script's
whole purpose is to gather the real evidence a human needs before deciding
whether to flip that, not to activate it).

Run: python scripts/run_real_abstract_api_verify_test_20260907.py
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from dotenv import load_dotenv

load_dotenv(REPO_ROOT / ".env")

from leadgen.campaigns.loader import load_cost_policy
from leadgen.storage import repository
from leadgen.storage.db import connect, init_db
from leadgen.verification.abstract_api_verify import (
    ABSTRACT_API_VERIFICATION_STATUS_MAPPING,
    RequestsHttpTransport,
)
from leadgen.verification.status import map_provider_status

# The ONE real, existing lead this test targets — the SAME email already
# tested against Hunter's standalone verifier on 2026-09-06, per the task's
# explicit instruction to compare the two on identical input.
TARGET_EMAIL = "lauren.ireland@summerfridays.com"
HUNTER_STANDALONE_RESULT = "accept_all"  # recorded 2026-09-06, for the comparison printed below


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass

    print("=== Real Abstract API Email Validation confirmation test ===")
    print(f"Target: {TARGET_EMAIL} (same real lead already tested against Hunter's standalone verifier)")
    print()

    # --- pre-flight -------------------------------------------------
    config_dir = REPO_ROOT / "config"
    cost_policy = load_cost_policy(config_dir / "cost_policy.yaml")
    p = cost_policy.providers.get("abstract_api_email_verification")
    print("=== Current Abstract provider configuration ===")
    print(f"  abstract_api_email_verification: enabled={p.enabled} approved={p.approved} "
          f"cost_tier={p.cost_tier} paid_usage_authorized={p.paid_usage_authorized}")
    print()
    print("This script calls AbstractApiVerificationProvider DIRECTLY, bypassing the cost_policy")
    print("gate on purpose (same precedent as the 2026-09-06 Hunter standalone-verifier test) —")
    print("config/cost_policy.yaml stays enabled: false; nothing here changes that.")
    print()

    db_path = REPO_ROOT / "data" / "leadgen.db"
    conn = connect(db_path)
    init_db(conn)

    print("=== Confirm target lead is real, already in the project's data ===")
    lead = repository.find_lead_by_email(conn, TARGET_EMAIL)
    if lead is None:
        print(f"FATAL: {TARGET_EMAIL} not found in the real database — refusing to invent a target.")
        conn.close()
        return 2
    print(f"  lead_id={lead.lead_id} company_domain={lead.company_domain} "
          f"current email_verification_status={lead.email_verification_status!r}")
    print()

    # api_key: checks every name this project has used for it (the user's
    # real .env has it under `Abstract_API_KEY`; `.env.example` documents
    # `ABSTRACT_API_KEY`; `ABSTRACT_API_EMAIL_VALIDATION_KEY` was the
    # original, now-corrected name) — first match wins.
    candidate_names = ["Abstract_API_KEY", "ABSTRACT_API_KEY", "ABSTRACT_API_EMAIL_VALIDATION_KEY"]
    api_key = None
    used_name = None
    for name in candidate_names:
        if os.environ.get(name):
            api_key = os.environ[name]
            used_name = name
            break
    if not api_key:
        print(f"FATAL: no Abstract API key found under any of {candidate_names} — refusing to invent one.")
        conn.close()
        return 2
    print(f"API key found under env var: {used_name}")
    print()
    print("Estimated exposure: ONE real request against Abstract's confirmed permanently-free tier")
    print("(100/month, no card — see Docs/verification/verification_architecture_review.md). No paid")
    print("usage is possible: config/cost_policy.yaml's entry has paid_usage_authorized: false and this")
    print("script never touches that file.")
    print()

    # --- the ONE, and only, real call ------------------------------------
    from leadgen.verification.abstract_api_verify import BASE_URL

    transport = RequestsHttpTransport()

    print(f"=== Making the ONE real call: GET {BASE_URL}?email={TARGET_EMAIL} ===")
    print("(2026-09-07 correction: targets Abstract's Email Reputation product, not the")
    print(" older Email Validation product a prior run of this script 401'd against)")
    raw_response = transport.request("GET", BASE_URL, params={"api_key": api_key, "email": TARGET_EMAIL})
    print()
    print("=== Raw HTTP response ===")
    print(f"  status_code: {raw_response.status_code}")
    print(f"  json_body:   {json.dumps(raw_response.json_body, indent=2) if raw_response.json_body else raw_response.json_body}")

    # Interpret the SAME already-fetched response exactly as
    # AbstractApiVerificationProvider.verify() would, without a second call.
    from leadgen.common.provider_status import ProviderStatus
    from leadgen.verification.abstract_api_verify import _classify_status
    from leadgen.verification.email_verify import VerificationCallResult

    status = _classify_status(raw_response.status_code)
    if status != ProviderStatus.AVAILABLE:
        result = VerificationCallResult(provider_status=status.value, reason=f"http_{raw_response.status_code}")
    else:
        body = raw_response.json_body or {}
        raw_status = body.get("status")
        if not raw_status:
            result = VerificationCallResult(provider_status=ProviderStatus.AVAILABLE.value, raw_status=None, reason="no_status_field_returned")
        else:
            result = VerificationCallResult(provider_status=ProviderStatus.AVAILABLE.value, raw_status=raw_status, reason=f"abstract_api_status={raw_status}")

    print()
    print("=== Provider-interpreted VerificationCallResult (AbstractApiVerificationProvider's own logic) ===")
    print(f"  provider_status: {result.provider_status}")
    print(f"  raw_status:      {result.raw_status}")
    print(f"  reason:          {result.reason}")
    print(f"  request_id:      {result.request_id}")

    mapped = None
    if result.raw_status:
        mapped = map_provider_status(result.raw_status, ABSTRACT_API_VERIFICATION_STATUS_MAPPING)
        print(f"  maps to internal status (existing mapping, unchanged): {mapped.value}")

    print()
    print("=== Comparison ===")
    print(f"  Hunter standalone verifier (2026-09-06): {HUNTER_STANDALONE_RESULT}")
    print(f"  Abstract API (this run):                 {result.raw_status}")
    print(f"  Agreement: {'SAME general non-positive verdict' if result.raw_status != 'deliverable' else 'DISAGREE - Abstract says deliverable, Hunter said accept_all'}")

    print()
    print("=== IMPORTANT: this script did NOT modify the real lead's stored verification state ===")
    print("(no repository.update_lead() call anywhere in this script)")
    print("=== IMPORTANT: config/cost_policy.yaml was NOT modified by this script ===")

    conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
