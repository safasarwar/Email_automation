# CLAUDE.md §27. Shared status enum every external provider adapter
# (sourcing, enrichment, verification, Google Sheets) reports through:
# available, rate_limited, quota_exhausted, unauthorized, unavailable,
# blocked_by_cost_policy (§12B — provider is reachable but not permitted
# under config/cost_policy.yaml; distinct from unavailable, which means the
# provider itself is down/unreachable), invalid_request.
#
# invalid_request added while building the real Hunter.io adapter: Hunter's
# 400/422 (malformed params) and 404/451 (permanent, request-specific
# rejection — e.g. a claimed email) responses don't fit any prior category
# — they're a caller-side/request-specific problem, not "the provider is
# unavailable" (which implies a transient, retryable condition) or any of
# the other existing states. Observed empirically against Hunter's real
# API, not invented speculatively — see leadgen/sourcing/hunter_client.py.
#
# A quota-exhaustion or cost-policy-block event must never corrupt
# database/campaign state — the pipeline continues with other configured
# sources and finishes with a clear partial-run status instead. Neither
# state may trigger an automatic switch to a paid provider.

from __future__ import annotations

from enum import Enum


class ProviderStatus(str, Enum):
    AVAILABLE = "available"
    RATE_LIMITED = "rate_limited"
    QUOTA_EXHAUSTED = "quota_exhausted"
    UNAUTHORIZED = "unauthorized"
    UNAVAILABLE = "unavailable"
    BLOCKED_BY_COST_POLICY = "blocked_by_cost_policy"
    INVALID_REQUEST = "invalid_request"


# Statuses a caller may retry the same provider for (bounded, via
# leadgen/common/retry.py) versus statuses that mean "stop, try a different
# permitted provider or give up for this field/lead".
RETRYABLE_STATUSES = frozenset({ProviderStatus.RATE_LIMITED, ProviderStatus.UNAVAILABLE})
TERMINAL_STATUSES = frozenset(
    {
        ProviderStatus.QUOTA_EXHAUSTED,
        ProviderStatus.UNAUTHORIZED,
        ProviderStatus.BLOCKED_BY_COST_POLICY,
        ProviderStatus.INVALID_REQUEST,
    }
)
