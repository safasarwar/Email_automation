"""ONE-TIME CONTROLLED REAL confirmation test for EmailAwesome's email
verification API (2026-09-10). NOT a scheduled entrypoint.

Context: the client added EMAILAWESOME_API_KEY to .env (1,000 free
verifications, no card) and asked for it in the verification fallback
chain "when hunter and abstract are exhausted".

CONFIRMED 2026-09-10 via the real calls this script makes. The API is
async, submit-then-poll:

  POST https://api.emailawesome.com/api/validations/email_validation
       {"email": "<addr>"}   headers: x-api-key, Content-Type: application/json
    -> HTTP 201
       {"id": "<uuid>", "status": "PENDING_BILLING",
        "email_address": "<addr>", "email_address_status": "PENDING", ...}
       ("PENDING_BILLING" is NOT an error - it self-resolves to COMPLETE on
        the free tier within ~5-25s.)

  GET  https://api.emailawesome.com/api/validations/email_validation/<id>
       headers: x-api-key
    -> HTTP 200
       {"id": "<uuid>", "status": "COMPLETE",
        "email_address_status": "VALID" | "INVALID" | "UNKNOWN"
                              | "CATCH_ALL" | ...}

Observed `email_address_status` verdicts (real): VALID (support@stripe.com),
INVALID (nonexistent mailbox / nonexistent domain / gmail+microsoft which
block SMTP callout - conservative, which §12A wants), UNKNOWN
(test@mailinator.com), CATCH_ALL (lauren.ireland@summerfridays.com). ONLY
VALID maps to this project's `verified` state
(EMAILAWESOME_VERIFICATION_STATUS_MAPPING).

The first probes on 2026-09-10 got an API-Gateway IP deny - because they
used the WRONG path (/v1/validate). The correct path above works from both
the agent environment and the client's machine.

This script exercises leadgen/verification/emailawesome_verify.py's real
adapter (POST + poll, with real HTTP) against a few addresses and prints
each provider_status / raw_status / mapped result. No config change, no
pipeline run, no DB write.

Run: python scripts/run_real_emailawesome_verify_test_20260910.py [email ...]
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from dotenv import load_dotenv

load_dotenv(REPO_ROOT / ".env")

from leadgen.verification.emailawesome_verify import (  # noqa: E402
    EMAILAWESOME_VERIFICATION_STATUS_MAPPING,
    EmailAwesomeVerificationProvider,
    RequestsHttpTransport,
)
from leadgen.verification.status import map_provider_status  # noqa: E402

KEY = os.environ.get("EMAILAWESOME_API_KEY") or os.environ.get("emailawesome_api_key")
DEFAULT_EMAILS = [
    "support@stripe.com",                                # expect VALID
    "no-such-mailbox-9284175@stripe.com",                # expect INVALID
    "lauren.ireland@summerfridays.com",                  # expect CATCH_ALL
    "test@mailinator.com",                               # expect UNKNOWN
]


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass
    if not KEY:
        print("FATAL: EMAILAWESOME_API_KEY not in .env - refusing to invent one.")
        return 2
    print(f"key fingerprint (first 4 only): {KEY[:4]}...\n")

    provider = EmailAwesomeVerificationProvider(KEY, RequestsHttpTransport())
    emails = sys.argv[1:] or DEFAULT_EMAILS
    for email in emails:
        result = provider.verify(email)
        mapped = map_provider_status(result.raw_status, EMAILAWESOME_VERIFICATION_STATUS_MAPPING) if result.raw_status else None
        print(f"{email:44} provider_status={result.provider_status:14} raw={result.raw_status!r:12} -> mapped={mapped}   ({result.reason})")

    print("\n=== IMPORTANT: no config change, no pipeline run, no DB write ===")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
