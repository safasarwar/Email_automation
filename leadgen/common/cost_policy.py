# CLAUDE.md §12B — HARD PROJECT CONSTRAINT, enforced here in code, not just
# documented. Every sourcing/enrichment/verification adapter must call this
# gate before making an external request; it is the single place the
# 7-question pre-call checklist is answered:
#
#   1. is this provider enabled?              (config/cost_policy.yaml)
#   2. is this provider explicitly approved?   (config/cost_policy.yaml)
#   3. is this provider allowed under zero-cost policy? (cost_tier == free)
#   4. is the required information already available locally? (Lead fields)
#   5. is the lead already processed?           (Lead.status)
#   6. is the required data already cached/still fresh? (verification TTL,
#      LeadSource/enrichment provenance)
#   7. can this be done by a free/local method instead?
#
# Returns a decision, never raises to bypass a "no". If any check fails,
# the caller must not make the call, must record error_type=
# "blocked_by_cost_policy" via leadgen/common/errors.py, must leave the
# lead's existing state untouched, and must continue with other permitted
# sources. Never falls back to a paid provider automatically — that
# requires a human editing config/cost_policy.yaml, not runtime logic.
#
# Enforcement here is unconditional (CLAUDE.md §12B "absolute"): there is
# no flag anywhere, in this module or in config/cost_policy.yaml, that
# turns this gate off. The only thing config/cost_policy.yaml controls is
# which individual providers are permitted. A provider whose cost_tier is
# missing, unrecognized, or "unknown" is treated as paid — fail closed —
# until a human sets it to "free" after actually confirming that. This
# module must never itself set enabled/approved/paid_usage_authorized to
# true for any provider, under any circumstance, including retries or
# quota exhaustion on another provider.
#
# cost_tier == "free_budget" (2026-09-20 addition — "Apify free usage must
# work automatically in production"): a THIRD tier, distinct from both
# "free" (no metering needed at all) and "paid" (requires a standing,
# human-granted paid_usage_authorized: true). This tier is for a provider
# that is fundamentally a PAID service but currently has a real, finite,
# TRACKED free allowance (e.g. Apify's own monthly free-usage grant,
# tracked via leadgen/common/quota_policy.py against the real balance —
# see leadgen/sourcing/apify_client.py's refresh_apify_budget_pool()).
# "Approved" for this tier means "may automatically consume THAT tracked
# allowance" — it never means "may incur paid/overage usage". Whether a
# SPECIFIC call's bounded cost actually fits in what remains of that
# allowance is answered by quota_policy.py, one layer up, exactly the same
# way any other quota-metered provider (e.g. Hunter) already works — this
# function only answers enabled/approved/tier, per its own docstring.
# paid_usage_authorized must NEVER be true for a free_budget-tier
# provider — that combination is a contradiction (an allowance-only tier
# also claiming standing paid authorization) and is refused here as a
# runtime fail-closed backstop, in addition to leadgen/campaigns/
# validate.py's louder startup-time check for the same invariant.

from __future__ import annotations

from dataclasses import dataclass

from leadgen.campaigns.schema import CostPolicyConfig


@dataclass(frozen=True)
class CostPolicyDecision:
    allowed: bool
    reason: str


def evaluate_provider(provider_name: str, cost_policy: CostPolicyConfig) -> CostPolicyDecision:
    """Answers checklist items 1-3 (enabled / approved / allowed under
    zero-cost policy) for a single named provider. Items 4-7 (data already
    local/cached/processed, or a free/local method available instead) are
    the caller's responsibility — they depend on the specific lead and
    field, not on provider configuration alone."""
    provider = cost_policy.providers.get(provider_name)
    if provider is None:
        return CostPolicyDecision(False, "provider_not_configured")
    if not provider.enabled:
        return CostPolicyDecision(False, "disabled")
    if not provider.approved:
        return CostPolicyDecision(False, "not_approved")
    if provider.cost_tier == "free":
        return CostPolicyDecision(True, "ok_free")
    if provider.cost_tier == "free_budget":
        if provider.paid_usage_authorized:
            # Contradiction: this tier exists specifically so paid usage
            # stays permanently unauthorized. Never let a config mistake
            # accidentally combine "automatic free-allowance usage" with
            # "standing paid authorization" — fail closed.
            return CostPolicyDecision(False, "free_budget_tier_cannot_also_authorize_paid_usage")
        return CostPolicyDecision(True, "ok_free_budget")
    if provider.cost_tier == "paid":
        if provider.paid_usage_authorized:
            return CostPolicyDecision(True, "ok_paid_authorized")
        return CostPolicyDecision(False, "paid_not_authorized")
    # Missing, unrecognized, or "unknown" cost_tier: fail closed, treated as
    # paid-without-authorization.
    return CostPolicyDecision(False, "unknown_cost_tier_treated_as_paid")
