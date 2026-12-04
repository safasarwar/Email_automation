# Pre-call QUOTA gate, layered on top of (never a replacement for)
# leadgen/common/cost_policy.py's enabled/approved/cost_tier gate. Some
# providers (Hunter) meter usage as several separate, independently-limited
# monthly resource pools rather than one generic "call count" — e.g. a real
# account check showed Hunter's Domain Search draws down BOTH a "searches"
# pool AND a "verifications" pool, even though the pipeline never calls a
# standalone verifier endpoint (the inline verification Domain Search
# bundles apparently still meters against that second pool). Treating
# quota as a single generic counter would hide that a call could be
# blocked on one pool while looking fine on another.
#
# This module deliberately does NOT invent a per-call consumption formula
# (e.g. "domain_search costs 1 search + 1.3 verifications on average") —
# Hunter has not documented one, and the real observation above does not
# establish an exact rate either. Instead, each Hunter operation declares
# only WHICH pools it may draw from (leadgen/campaigns/schema.py
# CostPolicyProvider.quota_pools, config/cost_policy.yaml), and this gate
# asks a much more conservative question: "is there ANY known remaining
# quota in every pool this operation touches?" A pool with no observation
# at all is UNKNOWN, never assumed unlimited or assumed empty — the gate
# fails closed exactly the same way an unrecognized cost_tier does in
# cost_policy.py.
#
# Quota state itself is never fetched here — this module only reads
# whatever leadgen/storage/repository.py's provider_quota_pools table
# already holds (leadgen/sourcing/providers.py's refresh_hunter_quota_pools
# is the only writer, invoked only as a deliberate, explicit action against
# Hunter's real GET /account endpoint — never automatically, never polled
# on a schedule, and never as a side effect of a normal pipeline run).

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field

from leadgen.campaigns.schema import CostPolicyConfig
from leadgen.storage import repository

# 2026-09-20 addition ("Apify free usage must work automatically in
# production"): a provider whose quota pool is dollar-denominated (e.g.
# Apify's monthly_usage_usd_x100, stored in whole US-cents) rather than a
# simple call-counter (e.g. Hunter's "searches"/"verifications") should have
# its OWN call-site pass a larger, call-specific min_remaining — the actual
# bounded cost of that one call, in the pool's units — instead of this
# generic default. See leadgen/sourcing/company_discovery_fallback.py,
# contact_discovery.py, and email_discovery.py's `required_quota_units`
# duck-typed provider attribute.

# Conservative default: block once fewer than this many units remain in a
# pool. 1 (not 0) so a single already-observed remaining unit is not spent
# right up to the wire by a run that can't know the real per-call cost.
DEFAULT_MIN_REMAINING = 1


@dataclass(frozen=True)
class QuotaDecision:
    allowed: bool
    reason: str | None = None  # "quota_unknown" | "quota_insufficient" | None
    details: dict = field(default_factory=dict)  # pool -> {used, limit, remaining, observed_at, source}


def evaluate_quota(
    conn: sqlite3.Connection,
    provider_key: str,
    pools: list[str] | tuple[str, ...] | frozenset[str],
    *,
    min_remaining: int = DEFAULT_MIN_REMAINING,
) -> QuotaDecision:
    """Answers "does every quota pool this operation may touch have known,
    sufficient remaining quota?" for one named account (provider_key, e.g.
    "hunter" — shared across every Hunter provider_name). An operation that
    declares no pools (quota_pools == []) always passes here — the whole
    check is a no-op for it (e.g. Discover, or any non-quota-metered
    provider); the caller's cost_policy.evaluate_provider() check still
    applies independently and is not affected by this function."""
    if not pools:
        return QuotaDecision(allowed=True)

    details: dict = {}
    for pool in pools:
        observation = repository.get_quota_pool(conn, provider_key, pool)
        if observation is None:
            # Never observed - never assume unlimited (CLAUDE.md §12B).
            return QuotaDecision(allowed=False, reason="quota_unknown", details={"pool": pool})

        remaining = observation.limit_value - observation.used
        details[pool] = {
            "used": observation.used,
            "limit": observation.limit_value,
            "remaining": remaining,
            "observed_at": observation.observed_at,
            "source": observation.source,
        }
        if remaining < min_remaining:
            return QuotaDecision(allowed=False, reason="quota_insufficient", details=details)

    return QuotaDecision(allowed=True, details=details)


def pools_for_provider(provider_name: str, cost_policy: CostPolicyConfig) -> tuple[str, list[str]]:
    """(quota_account, quota_pools) for one provider_name, per
    config/cost_policy.yaml. A provider not configured at all, or one with
    no quota_pools declared, resolves to (provider_name, []) — evaluate_quota
    treats an empty pool list as a no-op, matching cost_policy.py's own
    "not configured" handling elsewhere (that still fails via
    evaluate_provider(), independently of this check)."""
    provider = cost_policy.providers.get(provider_name)
    if provider is None:
        return provider_name, []
    return provider.quota_account or provider_name, provider.quota_pools


def evaluate_provider_quota(
    conn: sqlite3.Connection, provider_name: str, cost_policy: CostPolicyConfig,
    *, min_remaining: int = DEFAULT_MIN_REMAINING,
) -> QuotaDecision:
    """Convenience wrapper combining pools_for_provider() + evaluate_quota()
    - the one call sourcing/enrichment/verification callers actually make,
    right after their existing cost_policy.evaluate_provider() check."""
    account, pools = pools_for_provider(provider_name, cost_policy)
    return evaluate_quota(conn, account, pools, min_remaining=min_remaining)
