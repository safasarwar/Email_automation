"""ONE-TIME CONTROLLED REAL confirmation test — MailVeri email verification
(authorized 2026-09-09), directly comparable to the 2026-09-06 Hunter
standalone-verifier and 2026-09-07 Abstract API confirmation tests.

Makes EXACTLY ONE real MailVeri API call for the SAME real email address
already tested against Hunter's standalone verifier and Abstract
(lauren.ireland@summerfridays.com, a real lead from the 2026-09-04 LA smoke
test, previously blocked with no fallback configured). No Hunter Discover/
Domain Search/Email Finder/standalone-verifier call, no Abstract call, no
sourcing call, and no Google Sheets call is made anywhere in this script.

This is NOT a reusable entrypoint — not scheduled, not referenced by any
other script, not wired into leadgen.verification.email_verify.verify_email()
or run_pipeline() in any way. It calls
leadgen.verification.mailveri_verify.MailVeriVerificationProvider directly,
bypassing leadgen/common/cost_policy.py's gate entirely — deliberately,
exactly mirroring the Hunter/Abstract confirmation scripts' own precedent
(config/cost_policy.yaml's mailveri_email_verification entry stays
enabled: false; this script's whole purpose is to gather the real evidence a
human needs before deciding whether to flip that, not to activate it).

Per this task's explicit instruction, this script does NOT call
repository.update_lead() anywhere — the real lead's stored verification
state is read for confirmation only, never modified by this diagnostic.

Run: python scripts/run_real_mailveri_verify_test_20260909.py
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
from leadgen.common.provider_status import ProviderStatus
from leadgen.storage import repository
from leadgen.storage.db import connect, init_db
from leadgen.verification.mailveri_verify import (
    BASE_URL,
    MAILVERI_VERIFICATION_STATUS_MAPPING,
    MailVeriVerificationProvider,
    RequestsHttpTransport,
)
from leadgen.verification.status import map_provider_status

# The ONE real, existing lead this test targets — the SAME email already
# tested against Hunter's standalone verifier (2026-09-06) and Abstract API
# (2026-09-07), per the task's explicit instruction to reuse a previously
# blocked real lead's already-known email.
TARGET_EMAIL = "lauren.ireland@summerfridays.com"
HUNTER_STANDALONE_RESULT = "accept_all"  # recorded 2026-09-06
ABSTRACT_RESULT = "deliverable"  # recorded 2026-09-07


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass

    print("=== Real MailVeri email verification confirmation test ===")
    print(f"Target: {TARGET_EMAIL} (same real lead already tested against Hunter standalone + Abstract)")
    print()

    # --- pre-flight -------------------------------------------------
    config_dir = REPO_ROOT / "config"
    cost_policy = load_cost_policy(config_dir / "cost_policy.yaml")
    p = cost_policy.providers.get("mailveri_email_verification")
    print("=== Current MailVeri provider configuration ===")
    print(f"  mailveri_email_verification: enabled={p.enabled} approved={p.approved} "
          f"cost_tier={p.cost_tier} paid_usage_authorized={p.paid_usage_authorized}")
    print()
    print("This script calls MailVeriVerificationProvider DIRECTLY, bypassing the cost_policy")
    print("gate on purpose (same precedent as the Hunter/Abstract confirmation tests) —")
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

    # api_key: checks both names this task/project has referenced for it —
    # the user's real .env has it under `Mailveri_API_KEY`; this task
    # requires `MAILVERI_API_KEY` — first match wins.
    candidate_names = ["MAILVERI_API_KEY", "Mailveri_API_KEY"]
    api_key = None
    used_name = None
    for name in candidate_names:
        if os.environ.get(name):
            api_key = os.environ[name]
            used_name = name
            break
    if not api_key:
        print(f"FATAL: no MailVeri API key found under any of {candidate_names} — refusing to invent one.")
        conn.close()
        return 2
    print(f"API key found under env var: {used_name}")
    print()
    print("Estimated exposure: ONE real request. Public docs describe 1,000 free credits on signup,")
    print("no card required. No paid usage is possible: config/cost_policy.yaml's entry has")
    print("paid_usage_authorized: false and this script never touches that file.")
    print()

    # --- the ONE, and only, real call ------------------------------------
    provider = MailVeriVerificationProvider(api_key, RequestsHttpTransport())

    print(f"=== Making the ONE real call: GET {BASE_URL}?email={TARGET_EMAIL} (Authorization: Bearer ***) ===")
    print("(this endpoint/shape is UNCONFIRMED prior to this call — taken from public docs only;")
    print(" see leadgen/verification/mailveri_verify.py's header comment)")

    # Use the transport directly first so we can print the RAW response
    # (status code + full body) before the provider's own interpretation —
    # same two-step reporting style as the Abstract confirmation script.
    raw_transport = RequestsHttpTransport()
    raw_response = raw_transport.request(
        "GET", BASE_URL, params={"email": TARGET_EMAIL}, headers={"Authorization": f"Bearer {api_key}"}
    )
    print()
    print("=== Raw HTTP response ===")
    print(f"  status_code: {raw_response.status_code}")
    print(f"  json_body:   {json.dumps(raw_response.json_body, indent=2) if raw_response.json_body else raw_response.json_body}")

    # Interpret the SAME already-fetched response exactly as
    # MailVeriVerificationProvider.verify() would, without a second call.
    from leadgen.verification.mailveri_verify import _classify_status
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
            result = VerificationCallResult(provider_status=ProviderStatus.AVAILABLE.value, raw_status=raw_status, reason=f"mailveri_status={raw_status}")

    print()
    print("=== Provider-interpreted VerificationCallResult (MailVeriVerificationProvider's own logic) ===")
    print(f"  provider_status: {result.provider_status}")
    print(f"  raw_status:      {result.raw_status}")
    print(f"  reason:          {result.reason}")

    print()
    print("=== Other useful fields in the raw response (quality/risk, quota hints) ===")
    body = raw_response.json_body or {}
    for key in ("is_disposable", "is_role_account", "is_catch_all", "domain", "mx_records",
                "credits_remaining", "credits_used", "quota", "error", "message"):
        if key in body:
            print(f"  {key}: {body[key]}")
    print("  response headers were not captured by RequestsHttpTransport (it only returns status_code")
    print("  + parsed JSON body) - no rate-limit/quota header inspection possible from this script as built.")

    mapped = None
    if result.raw_status:
        mapped = map_provider_status(result.raw_status, MAILVERI_VERIFICATION_STATUS_MAPPING)
        print()
        print(f"  maps to internal status (existing mapping, unchanged): {mapped.value}")
    elif result.provider_status != ProviderStatus.AVAILABLE.value:
        print()
        print(f"  call did not succeed - provider_status={result.provider_status!r} - cannot map to any internal status")

    print()
    print("=== Comparison against the same email's prior real confirmation tests ===")
    print(f"  Hunter standalone verifier (2026-09-06): {HUNTER_STANDALONE_RESULT}")
    print(f"  Abstract API (2026-09-07):               {ABSTRACT_RESULT}")
    print(f"  MailVeri (this run):                     {result.raw_status}")

    print()
    print("=== Safe-to-enable determination ===")
    if mapped is not None and mapped.value == "verified":
        print("  This raw_status DOES map to VERIFIED under the existing mapping.")
    elif result.raw_status is not None:
        print("  This raw_status does NOT map to VERIFIED under the existing mapping - correctly non-exportable.")
    else:
        print("  No usable raw_status was returned - provider/endpoint could not be confirmed working this call.")
    print("  config/cost_policy.yaml's mailveri_email_verification entry was NOT modified by this script -")
    print("  enabling it remains a deliberate, separate human decision regardless of this result.")

    print()
    print("=== IMPORTANT: this script did NOT modify the real lead's stored verification state ===")
    print("(no repository.update_lead() call anywhere in this script)")
    print("=== IMPORTANT: config/cost_policy.yaml was NOT modified by this script ===")

    conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
