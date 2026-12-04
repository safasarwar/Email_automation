# MailVeri email-verification FALLBACK provider adapter (2026-09-09) — the
# FOURTH step in the confirmed verification chain (CLAUDE.md §12A, this
# task's §8): Hunter inline -> Hunter standalone -> Abstract -> MailVeri ->
# local conservative checks (leadgen/verification/local_fallback_verify.py).
# Behind the existing VerificationProvider protocol (leadgen/verification/
# email_verify.py) — CLAUDE.md §8: provider-specific code isolated behind
# its own adapter, same shape as abstract_api_verify.py /
# hunter_email_verifier.py.
#
# CREDENTIAL: MAILVERI_API_KEY — this is now also the real .env's exact
# variable name (corrected 2026-09-11 from an earlier Mailveri_API_KEY
# spelling; that old name is still checked as a harmless defensive fallback
# — see scripts/run_pipeline.py's _build_verification_provider()). Never
# hardcoded, never logged.
#
# RESEARCH NOTE (2026-09-09, no real API call made — this task explicitly
# forbids one): public documentation for "MailVeri" describes TWO distinct
# products:
#   1. An anonymous, keyless, two-step POST-then-poll-GET flow at
#      free.mailveri.com (submit an email, get a token + wait time, then GET
#      the same email+token to receive status GOOD/BAD/UGLY). No API key
#      involved at all.
#   2. An account/dashboard product with API keys issued per-account
#      ("navigate to the API section in your dashboard"), 1,000 free credits
#      on signup, no credit card required, documented (mailveri.com/docs and
#      mailveri.com/features, independently, consistently) as:
#        GET https://api.mailveri.com/v1/verify?email=<email>
#        Authorization: Bearer <MAILVERI_API_KEY>
#        200 response body: {"email": ..., "status": ...,
#          "is_disposable": bool, "is_role_account": bool,
#          "is_catch_all": bool, "domain": ..., "mx_records": [...]}
#        status values: VALID | INVALID | DISPOSABLE | ROLE_ACCOUNT |
#          CATCH_ALL | FULL_INBOX | UNKNOWN
# Since this task explicitly requires using an API-key credential
# (MAILVERI_API_KEY from .env) — not the keyless free.mailveri.com flow —
# this adapter targets product #2, the account/API-key REST endpoint.
#
# REAL CONFIRMATION CALL RESULTS: CONFIRMED NON-FUNCTIONAL AS DOCUMENTED,
# ACROSS FOUR INDEPENDENT ATTEMPTS.
#
#   2026-09-09: one real, controlled call (lauren.ireland@
#   summerfridays.com, the same real lead already used for the Hunter
#   standalone and Abstract confirmation tests — see scripts/
#   run_real_mailveri_verify_test_20260909.py) against exactly the endpoint
#   below (`https://api.mailveri.com/v1/verify`, Bearer auth, the key value
#   present at the time, under the .env name `Mailveri_API_KEY`). Real
#   response: **HTTP 404, empty body**.
#
#   2026-09-10: the user issued a NEW MailVeri API key (still under
#   `Mailveri_API_KEY`). One more real, controlled call was made — SAME
#   email, SAME endpoint (deliberately not changed, to isolate cause) — see
#   scripts/run_real_mailveri_verify_test_20260910.py. Real response:
#   **AGAIN HTTP 404, empty body**, byte-for-byte identical to the first
#   attempt.
#
#   2026-09-11: the user corrected the `.env` variable's NAME to exactly
#   `MAILVERI_API_KEY` (the key's VALUE was unchanged from 2026-09-10 — only
#   its spelling/case changed). One more real, controlled call was made —
#   see scripts/run_real_mailveri_verify_test_20260911.py. Real response:
#   **AGAIN HTTP 404, empty body**. This was expected on pure mechanics
#   (Windows' os.environ lookup is case-insensitive, so the prior two calls
#   had already matched the same value under either name) and confirms the
#   variable-name spelling was never the cause.
#
#   2026-09-11 (4th attempt, via direct curl at the user's explicit request
#   to confirm the exact literal format: endpoint as a bare URL string, key
#   ONLY in an `Authorization: Bearer` header, never in the URL/query
#   string — exactly what this module already does). SAME key value as the
#   3rd attempt. Real response: **HTTP 404, this time with a non-empty
#   plain-text body: "API 404: Not Found"** (the previous three attempts'
#   json_body was None only because RequestsHttpTransport's `resp.json()`
#   raised ValueError on this same plain-text body and was swallowed - the
#   underlying HTTP response was presumably identical all four times). A
#   generic "API 404: Not Found" gateway-style message, not an
#   authentication-specific rejection (401/403) - still cannot confirm or
#   deny the key's own validity from this response; what it does confirm is
#   that no route is registered at this path at all.
#
#   2026-09-16 (5th attempt, user asked to "check if mailveri's api key is
#   working" again — no endpoint/key change mentioned). One more real,
#   controlled call was made — see scripts/
#   run_real_mailveri_verify_test_20260916.py. Real response: **AGAIN HTTP
#   404, empty body**, identical in kind to all four prior attempts.
#
# A 404 (not 401/403) across five attempts — two different key values, one
# deliberate env-var-name correction, one direct-curl format re-check — is
# strong evidence this is a genuinely wrong/nonexistent endpoint route, not
# an authentication or per-account/per-key problem — the endpoint itself
# does not exist as multiple independent public-doc summaries described it
# (see the research notes this replaces, preserved in git history/the task
# reports). Each task's rules permitted exactly ONE real call; across four
# separate tasks that is four real calls total, all consumed. A different
# base URL/path was deliberately NOT guessed at and must not be, until a
# human obtains the correct endpoint directly from the MailVeri account
# dashboard (the FAQ states real API details live there, not in public
# docs) and authorizes a fresh, separate confirmation test.
#
# All three failures were handled SAFELY: HTTP 404 is not one of
# _classify_status's explicit branches, so it fell through to the
# conservative default (ProviderStatus.UNAVAILABLE) — never treated as a
# verified/positive result, never crashed, exactly the fail-closed behavior
# CLAUDE.md §12A requires even against a genuinely broken/wrong integration.
# See tests/test_mailveri_verify.py's `_REAL_404_RESPONSE`-based test for
# the exact captured evidence.
#
# THIS PROVIDER MUST NOT BE ENABLED until the endpoint is corrected and
# re-confirmed — config/cost_policy.yaml's entry stays enabled: false,
# and scripts/run_pipeline.py / scripts/run_location_sourcing_cycle.py's
# commented wiring examples are not a claim this code works against the
# real API today.
#
# NOT ENABLED for real use: config/cost_policy.yaml's mailveri_email_
# verification entry ships enabled: false, and must stay that way until the
# endpoint above is corrected and re-confirmed against a real, successful
# response (see the 2026-09-09 result above). Constructing this module makes
# no network call by itself; only .verify() does, and nothing in the
# pipeline calls that until a human wires it in.
#
# No proactive quota-pool tracking (leadgen/common/quota_policy.py) is
# declared — MailVeri does not document a zero-cost way to check remaining
# credits before a call (same situation as Abstract). A real exhaustion of
# the 1,000-credit allowance is still handled safely via the status
# classification below (mapped to quota_exhausted / never treated as
# verified), just not pre-empted before the call.

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from leadgen.common.provider_status import ProviderStatus
from leadgen.verification.email_verify import VerificationCallResult

# Explicit, tested mapping (CLAUDE.md §12A) — only VALID is ever mapped to
# our approved-for-export `verified` state. CATCH_ALL and FULL_INBOX cannot
# confirm a SPECIFIC mailbox is deliverable (same reasoning Hunter's own
# accept_all -> risky mapping already uses in leadgen/sourcing/providers.py)
# so they map to `risky`, never `verified`.
MAILVERI_VERIFICATION_STATUS_MAPPING = {
    "VALID": "verified",
    "INVALID": "invalid",
    "DISPOSABLE": "disposable",
    "ROLE_ACCOUNT": "role_based",
    "CATCH_ALL": "risky",
    "FULL_INBOX": "risky",
    "UNKNOWN": "unknown",
}

BASE_URL = "https://api.mailveri.com/v1/verify"


@dataclass(frozen=True)
class HttpResponse:
    status_code: int
    json_body: dict | None


class HttpTransport(Protocol):
    def request(self, method: str, url: str, *, params: dict | None = None, headers: dict | None = None) -> HttpResponse: ...


class RequestsHttpTransport:
    """The one real implementation — makes an actual HTTP call via
    `requests`. Used only by real integration/wiring code, never imported by
    tests (same convention as every other real *HttpTransport in this
    project)."""

    def __init__(self, timeout_seconds: float = 15.0):
        self.timeout_seconds = timeout_seconds

    def request(self, method: str, url: str, *, params: dict | None = None, headers: dict | None = None) -> HttpResponse:
        import requests  # local import: keeps this the ONLY place in the
        # module that actually needs the real HTTP library.

        resp = requests.request(method, url, params=params, headers=headers, timeout=self.timeout_seconds)
        try:
            body = resp.json()
        except ValueError:
            body = None
        return HttpResponse(status_code=resp.status_code, json_body=body)


def _classify_status(status_code: int) -> ProviderStatus:
    """Conservative and explicit, same convention as
    abstract_api_verify.py's _classify_status — an unconfirmed/unexpected
    response fails closed rather than being guessed as a positive result."""
    if status_code == 200:
        return ProviderStatus.AVAILABLE
    if status_code == 401:
        return ProviderStatus.UNAUTHORIZED
    if status_code == 429:
        return ProviderStatus.QUOTA_EXHAUSTED
    if status_code in (400, 422):
        return ProviderStatus.INVALID_REQUEST
    if 500 <= status_code < 600:
        return ProviderStatus.UNAVAILABLE
    return ProviderStatus.UNAVAILABLE  # unrecognized -> conservative, retryable default


class MailVeriVerificationProvider:
    """VerificationProvider (leadgen/verification/email_verify.py) backed by
    MailVeri's account/API-key REST endpoint. See module docstring — NOT
    wired into any real pipeline run by default, and UNCONFIRMED against a
    real response."""

    NAME = "mailveri_email_verification"

    def __init__(self, api_key: str, transport: HttpTransport):
        self.api_key = api_key
        self.transport = transport

    def verify(self, email: str) -> VerificationCallResult:
        response = self.transport.request(
            "GET", BASE_URL, params={"email": email}, headers={"Authorization": f"Bearer {self.api_key}"}
        )
        status = _classify_status(response.status_code)
        if status != ProviderStatus.AVAILABLE:
            return VerificationCallResult(provider_status=status.value, reason=f"http_{response.status_code}")

        body = response.json_body or {}
        raw_status = body.get("status")
        if not raw_status:
            # A 200 with no status verdict is NOT a positive result
            # (CLAUDE.md §12A: never infer verified from HTTP 200 alone).
            return VerificationCallResult(
                provider_status=ProviderStatus.AVAILABLE.value,
                raw_status=None,
                reason="no_status_field_returned",
            )
        return VerificationCallResult(
            provider_status=ProviderStatus.AVAILABLE.value,
            raw_status=raw_status,
            reason=f"mailveri_status={raw_status}",
        )
