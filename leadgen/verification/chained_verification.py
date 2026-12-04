# Composite VerificationProvider (leadgen/verification/email_verify.py) —
# 2026-09-08 production-readiness requirement, extended 2026-09-09 with a
# fourth real provider (MailVeri) and a final local conservative fallback,
# and 2026-10-12 with a TEMPORARY fifth leg (BounceVerify, tried FIRST) —
# see leadgen/verification/bounceverify_verify.py's own module docstring
# for why and the real restore-later plan. After Hunter's own inline
# verification (already handled upstream — leadgen/pipeline.py
# _build_normalized_lead()/needs_verification() skip this whole module
# entirely when the pre-supplied inline result is already `valid`), the
# confirmed chain is:
#
#   Hunter inline (upstream, not this module)
#     -> if valid -> VERIFIED (verify_email() never even calls this class)
#   2026-10-17 "strict email verification provider priority" - order is:
#   EmailAwesome (EmailAwesomeVerificationProvider) — FIRST: the provider
#     with a confirmed usable balance; async submit-then-poll, confirmed
#     against real calls (see leadgen/verification/emailawesome_verify.py)
#     -> if VALID -> VERIFIED, chain stops
#   Hunter standalone verifier (HunterEmailVerifierProvider)
#     -> if valid -> VERIFIED, chain stops
#   Abstract Email Reputation (AbstractApiVerificationProvider)
#     -> if deliverable -> VERIFIED, chain stops
#   MailVeri (MailVeriVerificationProvider) — still enabled: false (404)
#     -> if VALID -> VERIFIED, chain stops
#   BounceVerify (BounceVerifyProvider, a PAID Apify actor) — LAST RESORT,
#     tried ONLY if every configured provider above ended this email's
#     attempt in evidence-backed quota exhaustion or "not authorized"
#     (ChainedVerificationProvider._apify_verification_blocker()); any
#     definitive/inconclusive result, transient error, or unknown quota
#     state blocks it. Its own cost_policy gate and, for the paid third
#     Apify account, leadgen/common/apify_paid_budget.py's circuit breaker
#     still apply on top.
#     -> if a definitive valid result -> VERIFIED, chain stops
#   Local conservative checks (leadgen.verification.local_fallback_verify)
#     -> NEVER verified (see that module's docstring) — purely a better
#        final diagnostic reason when every real provider was tried/
#        unavailable/non-verified
#   otherwise -> non-exportable, every attempt's evidence preserved
#
# CLAUDE.md §12B: no hidden quota pooling. Each of the three REAL sub-calls
# (Hunter standalone, Abstract, MailVeri) is independently gated by the SAME
# leadgen/common/cost_policy.py evaluate_provider() + leadgen/common/
# quota_policy.py evaluate_provider_quota() every other real Hunter/Abstract/
# MailVeri call in this project already goes through — under its own real
# provider name, never a shared/pooled one. The local conservative check is
# NOT gated the same way — it makes no external call/no network I/O by
# default (leadgen/verification/local_fallback_verify.py's mx_resolver is
# unset in every real wiring today), so there is nothing to meter; it always
# runs as the terminal, zero-cost step. This class itself is gated too,
# under its OWN synthetic provider_name ("verification_fallback_chain",
# config/cost_policy.yaml), as a single top-level on/off switch for "is
# fallback verification attempted at all" — it makes no real call of its
# own, only the three named sub-providers do. Mirrors
# leadgen/sourcing/hunter_source_adapter.py's HunterSourceAdapter, which
# already composes multiple independently-gated real calls the same way.
#
# There is no Hunter backup account, no Abstract backup account, and no
# MailVeri backup account anywhere in this module — HUNTER_API_KEY/
# ABSTRACT_API_KEY/MAILVERI_API_KEY (the SAME primary credentials every
# other real call in this project uses) are the only credentials this class
# or its constructor ever sees.
#
# NOT ENABLED for real use: config/cost_policy.yaml's
# verification_fallback_chain entry ships enabled: false, exactly like the
# hunter_email_verifier (disabled), abstract_api_email_verification
# (disabled), and mailveri_email_verification (no entry at all — same
# convention as hunter_email_verifier/abstract_api_email_verification before
# their own real confirmation tasks) entries it composes — activating any of
# the four is a deliberate, separate human decision, unchanged by this
# module existing.

from __future__ import annotations

import sqlite3

from leadgen.campaigns.schema import CostPolicyConfig
from leadgen.common import errors as errors_module
from leadgen.common.cost_policy import evaluate_provider
from leadgen.common.ids import now_iso
from leadgen.common.provider_status import ProviderStatus
from leadgen.common.quota_policy import evaluate_provider_quota
from leadgen.sourcing.providers import HUNTER_VERIFICATION_STATUS_MAPPING
from leadgen.verification.abstract_api_verify import ABSTRACT_API_VERIFICATION_STATUS_MAPPING
from leadgen.verification.bounceverify_verify import BOUNCEVERIFY_VERIFICATION_STATUS_MAPPING
from leadgen.verification.email_verify import VerificationCallResult, VerificationProvider
from leadgen.verification.emailawesome_verify import EMAILAWESOME_VERIFICATION_STATUS_MAPPING
from leadgen.verification.local_fallback_verify import (
    LOCAL_CHECK_STATUS_MAPPING,
    MxResolver,
    local_conservative_check,
)
from leadgen.verification.mailveri_verify import MAILVERI_VERIFICATION_STATUS_MAPPING
from leadgen.verification.mx_provider import MxHostLookup, classify_mx_provider
from leadgen.verification.status import VerificationStatus, map_provider_status

# Union of every real sub-provider's status vocabulary, plus the local
# fallback's — safe to merge (no two of these dicts map the same raw key to
# a DIFFERENT target value; every dict maps its own "unknown"/"UNKNOWN" key
# to "unknown" identically, and MailVeri's keys are upper-case so they never
# collide with Hunter's/Abstract's lower-case keys in the first place). Pass
# this as the `status_mapping` verify_email() uses to interpret whichever
# provider's raw_status this class's final VerificationCallResult carries.
CHAINED_VERIFICATION_STATUS_MAPPING: dict[str, str] = {
    **HUNTER_VERIFICATION_STATUS_MAPPING,
    **ABSTRACT_API_VERIFICATION_STATUS_MAPPING,
    **EMAILAWESOME_VERIFICATION_STATUS_MAPPING,
    **MAILVERI_VERIFICATION_STATUS_MAPPING,
    **BOUNCEVERIFY_VERIFICATION_STATUS_MAPPING,
    **LOCAL_CHECK_STATUS_MAPPING,
}

# 2026-10-17 "strict email verification provider priority" requirement -
# every chain_detail entry gets one of these labels (key "outcome_class"),
# so provider exhaustion is never inferred from a single per-email result.
OUTCOME_DEFINITIVE = "definitive"                     # usable provider, decisive verdict
OUTCOME_INCONCLUSIVE = "inconclusive"                 # usable provider, no decisive verdict for THIS email
OUTCOME_QUOTA_EXHAUSTED = "quota_exhausted"           # evidence: provider 402/429/billing-blocked, or an observed pool below threshold
OUTCOME_TEMPORARILY_UNAVAILABLE = "temporarily_unavailable"  # network/5xx/rate-limit - NOT exhaustion
OUTCOME_NOT_AUTHORIZED = "not_authorized"             # cost policy refuses it, or credentials rejected (401/403)
OUTCOME_STATUS_UNKNOWN = "status_unknown"             # e.g. quota pool never observed - no reliable evidence either way
OUTCOME_SKIPPED_PRIORITY_GATE = "skipped_priority_gate"  # Apify verification refused by the priority gate

# The ONLY outcomes that count as "this provider cannot serve further
# verification" for the purpose of allowing the Apify verification actor.
APIFY_FALLBACK_PERMITTING_OUTCOMES = frozenset({OUTCOME_QUOTA_EXHAUSTED, OUTCOME_NOT_AUTHORIZED})

_DEFINITIVE_STATUSES = frozenset({
    VerificationStatus.VERIFIED, VerificationStatus.INVALID,
    VerificationStatus.DISPOSABLE, VerificationStatus.ROLE_BASED,
})


def classify_chain_entry(entry: dict) -> str:
    """Pure function over one chain_detail entry - also used to classify
    historical entries written before the outcome_class field existed."""
    status = entry.get("provider_status")
    if status == "blocked_by_cost_policy":
        return OUTCOME_NOT_AUTHORIZED
    if status == "quota_unavailable":
        return OUTCOME_QUOTA_EXHAUSTED if entry.get("reason") == "quota_insufficient" else OUTCOME_STATUS_UNKNOWN
    if status == ProviderStatus.QUOTA_EXHAUSTED.value:
        return OUTCOME_QUOTA_EXHAUSTED
    if status == ProviderStatus.UNAUTHORIZED.value:
        return OUTCOME_NOT_AUTHORIZED
    if status in (ProviderStatus.UNAVAILABLE.value, ProviderStatus.RATE_LIMITED.value):
        return OUTCOME_TEMPORARILY_UNAVAILABLE
    if status == ProviderStatus.INVALID_REQUEST.value:
        return OUTCOME_INCONCLUSIVE
    if status == ProviderStatus.AVAILABLE.value:
        raw = entry.get("raw_status")
        mapped = map_provider_status(raw, CHAINED_VERIFICATION_STATUS_MAPPING) if raw else VerificationStatus.UNKNOWN
        return OUTCOME_DEFINITIVE if mapped in _DEFINITIVE_STATUSES else OUTCOME_INCONCLUSIVE
    if status == "not_eligible":
        return OUTCOME_SKIPPED_PRIORITY_GATE
    return OUTCOME_STATUS_UNKNOWN


class ChainedVerificationProvider:
    """VerificationProvider that tries `hunter_provider`, then
    `abstract_provider`, then `mailveri_provider` (each optional — a None
    step is simply skipped, e.g. in a test proving only one leg of the
    chain), stopping at the first one that produces an approved VERIFIED
    result. If none does, a final local conservative check
    (leadgen.verification.local_fallback_verify) always runs and supplies a
    better diagnostic reason — never a VERIFIED result.

    Each real step is independently gated by cost_policy/quota under its OWN
    real provider_name — never pooled, never a shared/hidden budget."""

    NAME = "verification_fallback_chain"

    def __init__(
        self,
        conn: sqlite3.Connection,
        cost_policy: CostPolicyConfig,
        *,
        bounceverify_provider: VerificationProvider | None = None,
        bounceverify_provider_name: str = "bounceverify_email_verification",
        hunter_provider: VerificationProvider | None = None,
        hunter_provider_name: str = "hunter_email_verifier",
        abstract_provider: VerificationProvider | None = None,
        abstract_provider_name: str = "abstract_api_email_verification",
        emailawesome_provider: VerificationProvider | None = None,
        emailawesome_provider_name: str = "emailawesome_email_verification",
        mailveri_provider: VerificationProvider | None = None,
        mailveri_provider_name: str = "mailveri_email_verification",
        mx_resolver: MxResolver | None = None,
        mx_host_lookup: MxHostLookup | None = None,
        run_id: str | None = None,
    ):
        self.conn = conn
        self.cost_policy = cost_policy
        # 2026-10-12 "temporary BounceVerify-first arrangement" - tried
        # BEFORE Hunter/Abstract/EmailAwesome (never instead of them in
        # code; just first in call order), via the SAME _try_step() every
        # other leg already uses - None (the default, every existing
        # caller) skips it exactly like any other optional leg, zero
        # behavior change for provider_chain/local_only modes.
        self.bounceverify_provider = bounceverify_provider
        self.bounceverify_provider_name = bounceverify_provider_name
        self.hunter_provider = hunter_provider
        self.hunter_provider_name = hunter_provider_name
        self.abstract_provider = abstract_provider
        self.abstract_provider_name = abstract_provider_name
        self.emailawesome_provider = emailawesome_provider
        self.emailawesome_provider_name = emailawesome_provider_name
        self.mailveri_provider = mailveri_provider
        self.mailveri_provider_name = mailveri_provider_name
        self.mx_resolver = mx_resolver
        # 2026-09-14 bounce-investigation follow-up — a SEPARATE optional
        # resolver from mx_resolver above (which only answers a boolean
        # "does an MX record exist", used by local_conservative_check).
        # This one, if supplied, returns the actual MX exchange hostnames so
        # _compute_visibility_flags() can classify the winning email's mail
        # host. None (the default, including every wiring until a human
        # deliberately supplies one) simply skips classification — same
        # "unset = skip" convention as mx_resolver itself.
        self.mx_host_lookup = mx_host_lookup
        self.run_id = run_id

    def _try_step(
        self, email: str, provider: VerificationProvider | None, provider_name: str, status_mapping: dict[str, str],
        chain_detail: list[dict],
    ) -> VerificationCallResult | None:
        """One real (if allowed) sub-attempt. Returns a VerificationCallResult
        ONLY if this step produced an approved VERIFIED result (the caller
        should stop there); otherwise returns None and this step's outcome
        has already been appended to `chain_detail` and, if it represents a
        genuine failure/block, recorded via errors_module.record_error —
        exactly the same accountability every other real provider call in
        this project already has (CLAUDE.md §7)."""
        if provider is None:
            return None

        decision = evaluate_provider(provider_name, self.cost_policy)
        if not decision.allowed:
            chain_detail.append({
                "provider": provider_name, "provider_status": "blocked_by_cost_policy",
                "raw_status": None, "reason": decision.reason, "attempted_at": now_iso(),
            })
            errors_module.record_error(
                self.conn, stage="email_verification", error_type="blocked_by_cost_policy",
                provider=provider_name, message=decision.reason, retryable=False, run_id=self.run_id,
            )
            return None

        quota = evaluate_provider_quota(self.conn, provider_name, self.cost_policy)
        if not quota.allowed:
            chain_detail.append({
                "provider": provider_name, "provider_status": "quota_unavailable",
                "raw_status": None, "reason": quota.reason, "attempted_at": now_iso(),
            })
            errors_module.record_error(
                self.conn, stage="email_verification", error_type=quota.reason or "quota_unavailable",
                provider=provider_name, message=str(quota.details), retryable=False, run_id=self.run_id,
            )
            return None

        # The one real sub-call this step makes, if it gets this far.
        try:
            result = provider.verify(email)
        except OSError as exc:
            # 2026-09-21 real production fix: a DNS/connection failure inside
            # ANY provider's HTTP call (requests' exceptions are OSError
            # subclasses) used to escape uncaught and abort the whole
            # scheduled sourcing run (observed: NameResolutionError for
            # api.emailawesome.com). It is a transient provider outage:
            # record it, fall through to the next step, and leave the lead
            # unverified (fail closed, retried on a later run). Only the
            # exception TYPE is recorded - never its message, which for
            # some providers (query-string API keys) can echo credentials
            # (CLAUDE.md §22).
            reason = f"transport_error:{type(exc).__name__}"
            chain_detail.append({
                "provider": provider_name, "provider_status": ProviderStatus.UNAVAILABLE.value,
                "raw_status": None, "reason": reason, "attempted_at": now_iso(),
            })
            errors_module.record_error(
                self.conn, stage="email_verification", error_type=ProviderStatus.UNAVAILABLE.value,
                provider=provider_name, message=reason, retryable=True, run_id=self.run_id,
            )
            return None
        chain_detail.append({
            "provider": provider_name, "provider_status": result.provider_status,
            "raw_status": result.raw_status, "reason": result.reason, "attempted_at": now_iso(),
        })

        if result.provider_status != ProviderStatus.AVAILABLE.value:
            errors_module.record_error(
                self.conn, stage="email_verification", error_type=result.provider_status,
                provider=provider_name, message=result.reason,
                retryable=result.provider_status in ("rate_limited", "unavailable"), run_id=self.run_id,
            )
            return None

        mapped = map_provider_status(result.raw_status, status_mapping)
        if mapped == VerificationStatus.VERIFIED:
            return VerificationCallResult(
                provider_status=ProviderStatus.AVAILABLE.value, raw_status=result.raw_status,
                reason=f"{provider_name}:{result.raw_status}", request_id=result.request_id,
            )
        # A real, available result that just isn't a verified verdict - not
        # an error, so no errors_module.record_error() here; already logged
        # in chain_detail for observability.
        return None

    def _compute_visibility_flags(self, email: str, chain_detail: list[dict]) -> tuple[str | None, str | None]:
        """2026-09-14 bounce-investigation follow-up — purely additive, never
        consulted for the gate decision (see VerificationCallResult's
        docstring). Returns (mx_provider, low_confidence_reason). Skipped
        entirely (both None) when no mx_host_lookup is configured."""
        if self.mx_host_lookup is None or "@" not in email:
            return None, None
        domain = email.rsplit("@", 1)[-1].strip().lower()
        if not domain:
            return None, None

        mx_hosts = self.mx_host_lookup.resolve_mx_hosts(domain)
        mx_provider = classify_mx_provider(mx_hosts)

        real_attempts = [
            e for e in chain_detail
            if e["provider"] != "local_conservative_check" and e["provider_status"] == ProviderStatus.AVAILABLE.value
        ]
        low_confidence_reason = None
        if len(real_attempts) <= 1 and mx_provider in ("google_workspace", "microsoft_365"):
            low_confidence_reason = f"single_source_verification_on_{mx_provider}"
        return mx_provider, low_confidence_reason

    def _finalize_verified(self, email: str, won: VerificationCallResult, chain_detail: list[dict]) -> VerificationCallResult:
        mx_provider, low_confidence_reason = self._compute_visibility_flags(email, chain_detail)
        return VerificationCallResult(
            provider_status=won.provider_status, raw_status=won.raw_status,
            reason=won.reason, request_id=won.request_id, chain_detail=chain_detail,
            mx_provider=mx_provider, verification_low_confidence_reason=low_confidence_reason,
        )

    def _non_apify_legs(self) -> list[tuple[VerificationProvider | None, str, dict[str, str]]]:
        """2026-10-17 strict priority: EmailAwesome FIRST (the provider with
        a confirmed usable balance), then the remaining non-Apify providers
        in their existing relative order. The Apify BounceVerify actor is
        never in this list - it is always the last resort (verify())."""
        return [
            (self.emailawesome_provider, self.emailawesome_provider_name, EMAILAWESOME_VERIFICATION_STATUS_MAPPING),
            (self.hunter_provider, self.hunter_provider_name, HUNTER_VERIFICATION_STATUS_MAPPING),
            (self.abstract_provider, self.abstract_provider_name, ABSTRACT_API_VERIFICATION_STATUS_MAPPING),
            (self.mailveri_provider, self.mailveri_provider_name, MAILVERI_VERIFICATION_STATUS_MAPPING),
        ]

    def _apify_verification_blocker(self, chain_detail: list[dict]) -> str | None:
        """None if the Apify verification actor may be tried for THIS email;
        otherwise a reason. Every configured (non-None) earlier provider
        must have ended this email's attempt in an outcome proving it cannot
        serve further verification right now (APIFY_FALLBACK_PERMITTING_
        OUTCOMES: evidence-backed quota exhaustion, or not authorized). A
        definitive or inconclusive result, a transient error, or an unknown
        quota state all block Apify - a usable or possibly-usable provider
        is never bypassed for a paid one. Unconfigured legs (None) never
        block, exactly like they are never called."""
        for provider, name, _ in self._non_apify_legs():
            if provider is None:
                continue
            entries = [e for e in chain_detail if e["provider"] == name]
            if not entries:
                return f"{name}=no_attempt_recorded"
            outcome = classify_chain_entry(entries[-1])
            if outcome not in APIFY_FALLBACK_PERMITTING_OUTCOMES:
                return f"{name}={outcome}"
        return None

    @staticmethod
    def _annotate(chain_detail: list[dict]) -> list[dict]:
        for entry in chain_detail:
            entry.setdefault("outcome_class", classify_chain_entry(entry))
        return chain_detail

    def verify(self, email: str) -> VerificationCallResult:
        chain_detail: list[dict] = []

        for provider, name, mapping in self._non_apify_legs():
            won = self._try_step(email, provider, name, mapping, chain_detail)
            if won is not None:
                return self._finalize_verified(email, won, self._annotate(chain_detail))

        # Last resort: the PAID Apify BounceVerify actor - only if every
        # other configured provider is genuinely unable to serve (see
        # _apify_verification_blocker). When it does run, its own
        # cost_policy gate and (for the paid third Apify account)
        # leadgen/common/apify_paid_budget.py's circuit breaker still apply.
        if self.bounceverify_provider is not None:
            blocker = self._apify_verification_blocker(chain_detail)
            if blocker is None:
                bounceverify_won = self._try_step(
                    email, self.bounceverify_provider, self.bounceverify_provider_name,
                    BOUNCEVERIFY_VERIFICATION_STATUS_MAPPING, chain_detail,
                )
                if bounceverify_won is not None:
                    return self._finalize_verified(email, bounceverify_won, self._annotate(chain_detail))
            else:
                chain_detail.append({
                    "provider": self.bounceverify_provider_name, "provider_status": "not_eligible",
                    "raw_status": None, "reason": f"apify_verification_not_eligible:{blocker}",
                    "attempted_at": now_iso(),
                })
        self._annotate(chain_detail)

        # Terminal step: local conservative checks. Zero-cost, always runs,
        # NEVER returns VERIFIED (see local_fallback_verify.py). Recorded
        # into chain_detail like every other step, for the same evidence
        # trail, under its own distinguishing provider name.
        local_raw = local_conservative_check(email, mx_resolver=self.mx_resolver)
        chain_detail.append({
            "provider": "local_conservative_check", "provider_status": ProviderStatus.AVAILABLE.value,
            "raw_status": local_raw, "reason": f"local_conservative_check:{local_raw}", "attempted_at": now_iso(),
        })
        self._annotate(chain_detail)

        # Prefer the last REAL (external) provider's raw verdict as the
        # final reason when at least one was actually attempted — it is
        # more specific/useful evidence than the local check alone. Only
        # fall back to the local check's own verdict when no external
        # provider ever ran at all (e.g. every one was blocked by cost
        # policy or quota-exhausted).
        real_attempts = [
            e for e in chain_detail
            if e["provider"] != "local_conservative_check" and e["provider_status"] == ProviderStatus.AVAILABLE.value
        ]
        if real_attempts:
            last_real = real_attempts[-1]
            return VerificationCallResult(
                provider_status=ProviderStatus.AVAILABLE.value, raw_status=last_real["raw_status"],
                reason=f"verification_chain_exhausted:{last_real['provider']}={last_real['raw_status']}",
                chain_detail=chain_detail,
            )

        return VerificationCallResult(
            provider_status=ProviderStatus.AVAILABLE.value, raw_status=local_raw,
            reason=f"verification_chain_exhausted:no_external_provider_available;local_conservative_check={local_raw}",
            chain_detail=chain_detail,
        )
