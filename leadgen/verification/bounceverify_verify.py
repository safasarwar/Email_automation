# BounceVerify email-verification provider adapter (2026-10-12, "Integrate
# BounceVerify as the Primary Email Verification Provider with Local
# Verification Fallback" — temporary arrangement while Hunter/Abstract/
# EmailAwesome's quotas are unavailable). A step in the verification chain
# (CLAUDE.md §12A), behind the existing VerificationProvider protocol
# (leadgen/verification/email_verify.py) — same shape as hunter_email_
# verifier.py / abstract_api_verify.py / emailawesome_verify.py /
# mailveri_verify.py.
#
# ACTOR: bounceverify/bounceverify-email-verifier ("Bulk Email Verifier &
# Validator — BounceVerify"). Invoked through the EXISTING, already-tested
# Apify integration — leadgen/sourcing/apify_company_discovery.py's
# ApifyRunner/ApifyRunResult protocol and RealApifyRunner (wrapping the
# project's one real leadgen/sourcing/apify_client.py ApifyClient) — never
# a second/parallel Apify HTTP client.
#
# ================= INPUT/OUTPUT CONTRACT: CONFIRMED, NOT GUESSED =========
# Confirmed 2026-10-12 via Apify's own public, free, read-only actor
# metadata/build/README endpoints (GET /v2/acts/bounceverify~bounceverify-
# email-verifier and .../builds/<latest>) — no paid Actor run was made to
# obtain this.
#
# INPUT (per the Actor's own published JSON input schema):
#   {"emails": [<address>, ...], "skipInvalidSyntax": true}
#   - "emails": up to 5,000 addresses per run; this adapter always sends
#     exactly ONE, since leadgen/verification/email_verify.py's
#     VerificationProvider.verify(email) is a per-email interface (same
#     convention as every other real verification adapter here) — never
#     batches, so "avoid unnecessary duplicate actor runs" per CLAUDE.md
#     §31 is satisfied the same way it already is for Hunter/Abstract/
#     EmailAwesome: verify_email()'s own needs_verification() check
#     upstream skips a call entirely for an already-fresh result.
#   - "skipInvalidSyntax": true (the Actor's own documented default) -
#     a syntactically-invalid address is filtered out BEFORE being charged
#     (confirmed: "not sent to the API, not charged"); this adapter then
#     sees no dataset item for it (see OUTPUT handling below) and correctly
#     falls through to local verification, whose own syntax check already
#     catches this case — cheaper than paying BounceVerify to tell us the
#     same thing.
#
# OUTPUT (per the Actor's own documented/example dataset item - only
# "status": "valid" is actually shown in the docs; no other "status"
# string, nor any "risk_type" value, is documented anywhere found):
#   {"email": str, "status": str, "score": int,
#    "syntax_valid": bool, "domain_exists": bool, "mx_found": bool,
#    "smtp_valid": bool, "is_catch_all": bool, "is_disposable": bool,
#    "is_role_based": bool, "is_free_provider": bool,
#    "risk_type": str | None, "mx_records": list[str], "reason": str,
#    "did_you_mean": str | None, "verified_at": str}
#
# CLASSIFICATION POLICY (deliberately conservative, per this task's
# explicit "do not guess its... output structure" / "do not assume the
# actor's output means an email is verified unless its documented result
# supports that classification"): _classify_result() below reads ONLY the
# self-descriptive BOOLEAN fields (syntax_valid/domain_exists/mx_found/
# smtp_valid/is_disposable/is_role_based/is_catch_all) to produce a
# definitive verdict - the undocumented "status"/"risk_type" free-text
# vocabulary is NEVER relied on alone to decide anything (status=="valid"
# is used only as one ADDITIONAL corroborating signal for the positive
# case, together with smtp_valid=true, never load-bearing by itself).
# A result with no definitive boolean signal at all (nothing to go on, or
# an ambiguous/unexpected combination) is reported as a NON-available
# provider_status, which — via the existing, UNMODIFIED
# ChainedVerificationProvider.verify()'s real_attempts logic — means this
# email is simply not counted as a successful real attempt, and the
# terminal local check becomes the authoritative final result for it. A
# genuinely DEFINITIVE BounceVerify verdict (positive or negative) is
# never overridden by the local check afterward - this is an inherent,
# already-existing property of that chain (the final raw_status is the
# LAST real attempt's raw_status when one exists), not new logic added
# here.
#
# COST: PAY_PER_EVENT, $0.00089/email verified on the free Apify plan
# (confirmed via the Actor's own public pricingInfos - NOT free, NOT
# free_budget like the pipelinelabs sourcing Actor). config/cost_policy.yaml
# declares this provider cost_tier: paid, paid_usage_authorized: false by
# default - CLAUDE.md §12B: only a human editing that file may ever set
# paid_usage_authorized: true for this one provider; no pipeline code path
# here or anywhere else does so. Until a human does, evaluate_provider()
# correctly refuses every call ("paid_not_authorized") and the chain
# behaves exactly as if bounceverify_provider were None (skipped, falls
# straight to local) - safe by construction, not by convention alone.

from __future__ import annotations

from dataclasses import dataclass

from leadgen.common.provider_status import ProviderStatus
from leadgen.sourcing.apify_company_discovery import ApifyRunner, ApifyRunResult
from leadgen.verification.email_verify import VerificationCallResult

# Only entries a real, confident, self-descriptive boolean combination can
# produce (see _classify_result below) - never a guessed free-text status
# string. "bounceverify_confirmed_valid" is the ONLY key that maps to
# verified; every other key maps to a non-exportable-by-default status,
# exactly mirroring every other provider's mapping table convention in
# this project. Every key is prefixed "bounceverify_" deliberately - the
# local fallback checker (leadgen/verification/local_fallback_verify.py
# LOCAL_CHECK_STATUS_MAPPING) coincidentally also has "syntax_invalid"/
# "no_mx_record" keys mapping to the same "invalid" target, which would be
# harmless-but-confusing to merge unprefixed (two different providers'
# raw_status strings would read identically in email_verification_reason/
# the chain_detail log, with no way to tell which one actually produced a
# given final result just by reading that string).
BOUNCEVERIFY_VERIFICATION_STATUS_MAPPING: dict[str, str] = {
    "bounceverify_confirmed_valid": "verified",
    "bounceverify_syntax_invalid": "invalid",
    "bounceverify_domain_not_found": "invalid",
    "bounceverify_no_mx_record": "invalid",
    "bounceverify_smtp_invalid": "invalid",
    "bounceverify_disposable": "disposable",
    "bounceverify_role_based": "role_based",
    "bounceverify_catch_all": "risky",
}


def _classify_result(item: dict) -> tuple[str | None, str]:
    """(derived_raw_status, reason). derived_raw_status is None when the
    result gives no definitive, documented-boolean-backed signal for this
    email — the caller reports that as a non-available provider_status so
    the chain defers entirely to local verification for it, per this
    module's own classification-policy docstring above."""
    syntax_valid = item.get("syntax_valid")
    domain_exists = item.get("domain_exists")
    mx_found = item.get("mx_found")
    smtp_valid = item.get("smtp_valid")
    is_disposable = item.get("is_disposable")
    is_role_based = item.get("is_role_based")
    is_catch_all = item.get("is_catch_all")
    status = item.get("status")

    if syntax_valid is False:
        return "bounceverify_syntax_invalid", "bounceverify: syntax_valid=false"
    if domain_exists is False:
        return "bounceverify_domain_not_found", "bounceverify: domain_exists=false"
    if mx_found is False:
        return "bounceverify_no_mx_record", "bounceverify: mx_found=false"
    if is_disposable is True:
        return "bounceverify_disposable", "bounceverify: is_disposable=true"
    if is_role_based is True:
        return "bounceverify_role_based", "bounceverify: is_role_based=true"
    if is_catch_all is True:
        return "bounceverify_catch_all", "bounceverify: is_catch_all=true"
    if smtp_valid is False:
        return "bounceverify_smtp_invalid", "bounceverify: smtp_valid=false"
    if status == "valid" and smtp_valid is True:
        return "bounceverify_confirmed_valid", "bounceverify: status=valid, smtp_valid=true"
    return None, "bounceverify: no definitive signal in documented fields"


def _classify_http(status_code: int) -> ProviderStatus:
    """Same documented Apify run-sync-get-dataset-items contract every
    other real Apify-backed adapter in this project classifies
    identically (leadgen/sourcing/apify_company_discovery.py/
    apify_contact_discovery.py's own _classify_status(), duplicated here
    rather than imported — matching this project's existing convention of
    each provider-specific adapter owning its own small classifier)."""
    if status_code == 201:
        return ProviderStatus.AVAILABLE
    if status_code == 401:
        return ProviderStatus.UNAUTHORIZED
    if status_code in (402, 429):
        return ProviderStatus.QUOTA_EXHAUSTED
    if status_code in (400, 404, 422):
        return ProviderStatus.INVALID_REQUEST
    if status_code == 408 or 500 <= status_code < 600:
        return ProviderStatus.UNAVAILABLE
    return ProviderStatus.UNAVAILABLE


def _normalize(value) -> str:
    return value.strip().lower() if isinstance(value, str) else ""


@dataclass(frozen=True)
class BounceVerifyConfig:
    actor_id: str
    max_total_charge_usd: float


class BounceVerifyProvider:
    """VerificationProvider (leadgen/verification/email_verify.py) backed
    by the real bounceverify/bounceverify-email-verifier Apify Actor,
    invoked through the existing ApifyRunner abstraction — never a second
    Apify HTTP client. One bounded Actor run per verify() call, for
    exactly one email.

    Independently gated by cost_policy under its own real provider_name
    ("bounceverify_email_verification") wherever it is wired in — same
    mechanism, same enforcement, as every other provider in this chain."""

    NAME = "bounceverify_email_verification"

    def __init__(self, runner: ApifyRunner, config: BounceVerifyConfig):
        self.runner = runner
        self.config = config

    def verify(self, email: str) -> VerificationCallResult:
        try:
            run_result: ApifyRunResult = self.runner.run(
                self.config.actor_id,
                {"emails": [email], "skipInvalidSyntax": True},
                max_items=1,
                max_total_charge_usd=self.config.max_total_charge_usd,
            )
        except OSError as exc:
            # A raw transport failure (DNS/connection/timeout) — same
            # transient-failure handling convention as every other real
            # provider call in this project (CLAUDE.md §8): never crash,
            # record as unavailable, let the chain move on.
            return VerificationCallResult(
                provider_status=ProviderStatus.UNAVAILABLE.value,
                reason=f"transport_error:{type(exc).__name__}",
            )

        http_status = _classify_http(run_result.status_code)
        if http_status != ProviderStatus.AVAILABLE:
            return VerificationCallResult(
                provider_status=http_status.value, reason=f"bounceverify_http_{run_result.status_code}",
            )

        items = run_result.items or []
        target = _normalize(email)
        matching = next(
            (item for item in items if isinstance(item, dict) and _normalize(item.get("email")) == target),
            None,
        )
        if matching is None and len(items) == 1 and isinstance(items[0], dict):
            # Single-email run — tolerate a missing/differently-cased echo
            # of the email field rather than discarding an otherwise-usable
            # single result.
            matching = items[0]
        if matching is None:
            # skipInvalidSyntax filtered it out, the Actor returned nothing
            # for this address, or the dataset was genuinely empty — no
            # usable result for THIS email (CLAUDE.md §7: distinguish an
            # actor failure from a missing per-email result; this is the
            # latter). Falls through to local verification.
            return VerificationCallResult(
                provider_status=ProviderStatus.INVALID_REQUEST.value,
                reason="bounceverify_no_result_for_email",
            )

        derived_raw_status, reason = _classify_result(matching)
        if derived_raw_status is None:
            return VerificationCallResult(provider_status=ProviderStatus.INVALID_REQUEST.value, reason=reason)

        return VerificationCallResult(
            provider_status=ProviderStatus.AVAILABLE.value, raw_status=derived_raw_status, reason=reason,
        )
