# Zero-cost email-verification FALLBACK provider adapter (2026-09-05,
# corrected 2026-09-07), behind the existing VerificationProvider protocol
# (leadgen/verification/email_verify.py) — CLAUDE.md §8: provider-specific
# code isolated behind its own adapter.
#
# WHY THIS PROVIDER: found during a 2026-09-05 review of the "no configured
# verification fallback" bottleneck a real 2026-09-04 Los Angeles smoke test
# exposed.
#
# 2026-09-07 CORRECTION #1: this module originally targeted Abstract's
# "Email Validation" product (emailvalidation.abstractapi.com). A real
# confirmation call against that endpoint returned HTTP 401 — the account
# provisioned for this project only has access to Abstract's current
# **Email Reputation** product (emailreputation.abstractapi.com), which is
# what new Abstract signups now receive; "Email Validation" was apparently
# superseded. This module now targets Email Reputation:
#   - https://www.abstractapi.com/api/email-reputation-api : "100 requests"
#     free, "No credit card required" (stated explicitly, multiple times),
#     presented as a permanent tier alongside paid ones, not a trial.
# This fits CLAUDE.md §12B's permanent $0 policy on its own terms — it was
# not chosen merely because of a trial, promotional credits, or a card-gated
# signup (the things this project is explicitly forbidden from accepting).
#
# 2026-09-07 CORRECTION #2: a second real call against the corrected
# endpoint succeeded (HTTP 200), but the REAL response shape does not match
# what Abstract's own docs page appeared to describe (a flat top-level
# `status` field) — the real body nests everything under category objects:
#
#   { "email_deliverability": {"status": "...", "status_detail": "...",
#                               "is_smtp_valid": ..., "is_mx_valid": ..., ...},
#     "email_sender": {...}, "email_domain": {...},
#     "email_quality": {"score": ..., "is_disposable": ..., ...},
#     "email_risk": {"address_risk_status": ..., "domain_risk_status": ...},
#     "email_breaches": {"total_breaches": ..., ...} }
#
# The deliverability verdict is at `email_deliverability.status`, NOT a
# top-level `status` (the code below was fixed to read the nested path
# after this was discovered against real data — CLAUDE.md: "when a
# third-party API behaves differently from documentation, isolate the
# behavior in its adapter and document the observed behavior"). The VALUES
# at that path are still exactly "deliverable" | "undeliverable" |
# "unknown", so no change was needed to the mapping below, only to where
# the field is read from.
#
# ACTIVATED 2026-09-11 for real production use (config/cost_policy.yaml's
# abstract_api_email_verification entry: enabled/approved true, cost_tier
# free) — a deliberate human decision. Constructing or importing this
# module still makes no network call by itself; only .verify() does
# (mirrors leadgen/sourcing/hunter_client.py's own "no real call on import"
# convention).
#
# UNCONFIRMED: Abstract's public docs did not state what HTTP status is
# returned once the 100/month allowance is exhausted, or the exact behavior
# of an unpaid account beyond that limit. _classify_status below therefore
# treats every non-200 response conservatively (never AVAILABLE, never a
# verified verdict) — an unconfirmed/unexpected response fails closed rather
# than being guessed.
#
# No proactive quota-pool tracking (leadgen/common/quota_policy.py) is
# declared for this provider — Abstract does not document a zero-cost way to
# check remaining monthly quota before a call, and CLAUDE.md forbids
# inventing one. A real exhaustion of the 100/month allowance is still
# handled safely via the status classification below (mapped to
# quota_exhausted / never treated as verified), just not pre-empted before
# the call the way Hunter's declared quota_pools pre-empt a call here.

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from leadgen.common.provider_status import ProviderStatus
from leadgen.verification.email_verify import VerificationCallResult

# Confirmed via a real call (2026-09-07, lauren.ireland@summerfridays.com):
# the real `email_deliverability.status` value observed was "deliverable" —
# Abstract's docs additionally document "undeliverable" and "unknown" as the
# only other values for this field (a separate `status_detail` field
# carries finer detail, e.g. "invalid_mailbox"/"dns_record_not_found" - not
# read here, since only `status` determines our normalized verdict, same
# principle as leadgen/sourcing/providers.py's Hunter mapping). Only
# "deliverable" is mapped to our approved-for-export `verified` state
# (leadgen/verification/status.py APPROVED_FOR_EXPORT); CLAUDE.md §12A
# requires this mapping to be explicit and tested, never inferred from HTTP
# 200 alone.
#
# 2026-09-12 BOUNCE-INVESTIGATION FIX: a "deliverable" verdict ALONE is not
# sufficient evidence a specific mailbox exists — Abstract's own real
# response (see tests/test_abstract_api_verify.py's captured fixture) also
# returns `email_quality.is_catchall` and `email_risk.{address,domain}_
# risk_status`, and this adapter was NOT reading either before this fix.
# Real, reproduced evidence a real call this session: a deliberately
# fabricated, nonexistent address at a real corporate domain
# (definitely-invalid-xyz999@stripe.com) came back `deliverable` — a
# catch-all mail server accepts the SMTP handshake for ANY local-part, so a
# real-time check cannot confirm THIS specific mailbox exists; the bounce
# only surfaces later, when the sending platform actually delivers
# (CLAUDE.md §12A: "Do NOT claim an email is verified solely because... an
# SMTP connection succeeded without sufficient evidence of mailbox
# validity"). Every OTHER provider in this project's chain already treats
# this exact situation conservatively — Hunter maps accept_all -> risky
# (leadgen/sourcing/providers.py), EmailAwesome maps CATCH_ALL -> risky
# (leadgen/verification/emailawesome_verify.py) — Abstract was the one gap.
#
# Fix: `_effective_raw_status()` below downgrades a "deliverable" verdict to
# one of these two new synthetic (never provider-returned) statuses when
# Abstract's OWN accompanying signals contradict it — both map to `risky`,
# never `verified`, exactly like every other tier's accept_all/catch-all
# handling:
#   "deliverable_catchall"  - email_quality.is_catchall is explicitly True
#   "deliverable_high_risk" - email_risk.address_risk_status or
#                              domain_risk_status is "medium" or "high"
# A MISSING/None risk value is never treated as elevated (Abstract's own
# real captured response for a genuine, correctly-verified lead has
# is_catchall: None and address_risk_status: "low" - only an EXPLICIT
# positive/elevated value downgrades the verdict, never an absence of data,
# so the real, working case above still verifies unchanged).
ABSTRACT_API_VERIFICATION_STATUS_MAPPING = {
    "deliverable": "verified",
    "deliverable_catchall": "risky",
    "deliverable_high_risk": "risky",
    "undeliverable": "invalid",
    "unknown": "unknown",
}

_ELEVATED_RISK_VALUES = {"medium", "high"}


def _effective_raw_status(deliverability_status: str, body: dict) -> tuple[str, str | None]:
    """Returns (raw_status, downgrade_reason). downgrade_reason is None
    unless a "deliverable" verdict was downgraded - see module docstring's
    2026-09-12 fix note. Only ever downgrades "deliverable"; undeliverable/
    unknown pass through unchanged (they are never verified anyway)."""
    if deliverability_status != "deliverable":
        return deliverability_status, None

    quality = body.get("email_quality") or {}
    risk = body.get("email_risk") or {}

    if quality.get("is_catchall") is True:
        return "deliverable_catchall", "is_catchall=true"

    address_risk = risk.get("address_risk_status")
    domain_risk = risk.get("domain_risk_status")
    if address_risk in _ELEVATED_RISK_VALUES or domain_risk in _ELEVATED_RISK_VALUES:
        return "deliverable_high_risk", f"address_risk_status={address_risk!r} domain_risk_status={domain_risk!r}"

    return "deliverable", None

BASE_URL = "https://emailreputation.abstractapi.com/v1/"


@dataclass(frozen=True)
class HttpResponse:
    status_code: int
    json_body: dict | None


class HttpTransport(Protocol):
    def request(self, method: str, url: str, *, params: dict | None = None) -> HttpResponse: ...


class RequestsHttpTransport:
    """The one real implementation — makes an actual HTTP call via
    `requests`. Used only by real integration/wiring code, never imported by
    tests (same convention as leadgen/sourcing/hunter_client.py)."""

    def __init__(self, timeout_seconds: float = 15.0):
        self.timeout_seconds = timeout_seconds

    def request(self, method: str, url: str, *, params: dict | None = None) -> HttpResponse:
        import requests  # local import: keeps this the ONLY place in the

        # module that actually needs the real HTTP library.
        resp = requests.request(method, url, params=params, timeout=self.timeout_seconds)
        try:
            body = resp.json()
        except ValueError:
            body = None
        return HttpResponse(status_code=resp.status_code, json_body=body)


def _classify_status(status_code: int) -> ProviderStatus:
    """Conservative and explicit — see module docstring's UNCONFIRMED note.
    Only 200 is ever AVAILABLE; every other code is a known-safe non-verified
    outcome, never a guess at a positive result."""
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


class AbstractApiVerificationProvider:
    """VerificationProvider (leadgen/verification/email_verify.py) backed by
    Abstract API's Email Reputation endpoint. See module docstring — NOT
    wired into any real pipeline run by default."""

    NAME = "abstract_api_email_verification"

    def __init__(self, api_key: str, transport: HttpTransport):
        self.api_key = api_key
        self.transport = transport

    def verify(self, email: str) -> VerificationCallResult:
        response = self.transport.request("GET", BASE_URL, params={"api_key": self.api_key, "email": email})
        status = _classify_status(response.status_code)
        if status != ProviderStatus.AVAILABLE:
            return VerificationCallResult(provider_status=status.value, reason=f"http_{response.status_code}")

        body = response.json_body or {}
        deliverability_status = (body.get("email_deliverability") or {}).get("status")
        if not deliverability_status:
            # A 200 with no status verdict is NOT a positive result
            # (CLAUDE.md §12A: never infer verified from HTTP 200 alone —
            # the actual verification status must be inspected).
            return VerificationCallResult(
                provider_status=ProviderStatus.AVAILABLE.value,
                raw_status=None,
                reason="no_status_field_returned",
            )

        raw_status, downgrade_reason = _effective_raw_status(deliverability_status, body)
        if downgrade_reason:
            reason = f"abstract_api_status={deliverability_status}_downgraded({downgrade_reason})"
        else:
            reason = f"abstract_api_status={raw_status}"
        return VerificationCallResult(
            provider_status=ProviderStatus.AVAILABLE.value,
            raw_status=raw_status,
            reason=reason,
        )
