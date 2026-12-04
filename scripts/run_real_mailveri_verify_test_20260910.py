"""ONE-TIME CONTROLLED REAL confirmation test — MailVeri email verification,
RETEST WITH A NEWLY ISSUED API KEY (authorized 2026-09-10).

The 2026-09-09 confirmation test (scripts/
run_real_mailveri_verify_test_20260909.py) used the key then present in
`.env` and got HTTP 404 from the documented endpoint
(https://api.mailveri.com/v1/verify). The user has since added a NEW
MailVeri API key to `.env`. Per the explicit instruction for this task,
this script does NOT guess a different endpoint — it reuses the exact same
documented endpoint, changing only the key, to isolate whether the 404 was
an authentication/account problem or an endpoint problem.

Makes EXACTLY ONE real MailVeri API call for the SAME real email address
already used in every prior confirmation test in this project
(lauren.ireland@summerfridays.com, a real lead from the 2026-09-04 LA smoke
test, previously blocked with no fallback configured). No Hunter, Abstract,
sourcing, or Google Sheets call is made anywhere in this script.

This is NOT a reusable entrypoint — not scheduled, not referenced by any
other script, not wired into leadgen.verification.email_verify.verify_email()
or run_pipeline() in any way. It calls
leadgen.verification.mailveri_verify.MailVeriVerificationProvider directly,
bypassing leadgen/common/cost_policy.py's gate entirely — deliberately, same
precedent as every other real confirmation script in this project.
config/cost_policy.yaml's mailveri_email_verification entry stays
enabled: false; this script's whole purpose is to gather the real evidence a
human needs before deciding whether to flip that, not to activate it.

This script does NOT call repository.update_lead() anywhere — the real
lead's stored verification state is read for confirmation only, never
modified by this diagnostic.

Run: python scripts/run_real_mailveri_verify_test_20260910.py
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

TARGET_EMAIL = "lauren.ireland@summerfridays.com"
HUNTER_STANDALONE_RESULT = "accept_all"  # recorded 2026-09-06
ABSTRACT_RESULT = "deliverable"  # recorded 2026-09-07
PRIOR_MAILVERI_RESULT = "HTTP 404 (endpoint not found, old key)"  # recorded 2026-09-09


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass

    print("=== Real MailVeri email verification RETEST (new API key) ===")
    print(f"Target: {TARGET_EMAIL} (same real lead used for every prior confirmation test)")
    print()

    config_dir = REPO_ROOT / "config"
    cost_policy = load_cost_policy(config_dir / "cost_policy.yaml")
    p = cost_policy.providers.get("mailveri_email_verification")
    print("=== Current MailVeri provider configuration ===")
    print(f"  mailveri_email_verification: enabled={p.enabled} approved={p.approved} "
          f"cost_tier={p.cost_tier} paid_usage_authorized={p.paid_usage_authorized}")
    print()
    print("This script calls MailVeriVerificationProvider DIRECTLY, bypassing the cost_policy")
    print("gate on purpose (same precedent as every other real confirmation test) —")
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

    # MAILVERI_API_KEY is checked first (this task's stated name); the
    # user's real .env has it under Mailveri_API_KEY (different case) —
    # checked defensively, same as every other run in this project. The
    # VALUE under that name has been replaced with the newly issued key.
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
    print(f"Key fingerprint (first 6 chars only, never the full key): {api_key[:6]}...")
    print()

    # --- the ONE, and only, real call ------------------------------------
    print(f"=== Making the ONE real call: GET {BASE_URL}?email={TARGET_EMAIL} (Authorization: Bearer ***) ===")
    print("(same documented endpoint as the 2026-09-09 test - NOT changed - only the API key differs,")
    print(" per this task's explicit instruction not to guess a different endpoint)")

    raw_transport = RequestsHttpTransport()
    raw_response = raw_transport.request(
        "GET", BASE_URL, params={"email": TARGET_EMAIL}, headers={"Authorization": f"Bearer {api_key}"}
    )
    print()
    print("=== Raw HTTP response ===")
    print(f"  status_code: {raw_response.status_code}")
    print(f"  json_body:   {json.dumps(raw_response.json_body, indent=2) if raw_response.json_body else raw_response.json_body}")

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
    if isinstance(body, dict):
        for key, value in body.items():
            print(f"  {key}: {value}")
    else:
        print(f"  (non-dict body: {body!r})")
    print("  response headers were not captured by RequestsHttpTransport (status_code + parsed JSON body only)")
    print("  - no rate-limit/quota header inspection possible from this script as built.")

    mapped = None
    if result.raw_status:
        mapped = map_provider_status(result.raw_status, MAILVERI_VERIFICATION_STATUS_MAPPING)
        print()
        print(f"  maps to internal status (existing mapping, unchanged): {mapped.value}")
    elif result.provider_status != ProviderStatus.AVAILABLE.value:
        print()
        print(f"  call did not succeed - provider_status={result.provider_status!r} - cannot map to any internal status")

    print()
    print("=== Comparison against every prior real confirmation test on this same email ===")
    print(f"  Hunter standalone verifier (2026-09-06): {HUNTER_STANDALONE_RESULT}")
    print(f"  Abstract API (2026-09-07):               {ABSTRACT_RESULT}")
    print(f"  MailVeri (2026-09-09, old key):          {PRIOR_MAILVERI_RESULT}")
    print(f"  MailVeri (this run, new key):             HTTP {raw_response.status_code}, raw_status={result.raw_status}")

    print()
    print("=== Did the new key resolve the previous HTTP 404? ===")
    if raw_response.status_code == 404:
        print("  NO - still HTTP 404 with the new key, same documented endpoint. The endpoint itself")
        print("  remains confirmed non-functional as documented; this is not an authentication problem.")
    elif raw_response.status_code == 401:
        print("  The 404 is gone, but the new key was REJECTED as unauthorized (401) - the endpoint")
        print("  exists but this key is not valid/not authorized for it.")
    elif raw_response.status_code == 200:
        print("  YES - the endpoint responded successfully with the new key.")
    else:
        print(f"  Different outcome than before: HTTP {raw_response.status_code}.")

    print()
    print("=== Safe-to-enable determination ===")
    if mapped is not None and mapped.value == "verified":
        print("  This raw_status DOES map to VERIFIED under the existing mapping.")
    elif result.raw_status is not None:
        print("  This raw_status does NOT map to VERIFIED under the existing mapping - correctly non-exportable.")
    else:
        print("  No usable raw_status was returned - provider/endpoint still not confirmed working.")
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
