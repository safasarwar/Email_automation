# Provider-independent company-discovery FALLBACK orchestrator (2026-09-11,
# "the pipeline must NOT depend on Hunter for company discovery"). Mirrors
# leadgen/verification/chained_verification.py's ChainedVerificationProvider
# pattern exactly, for company discovery instead of email verification:
#
#   Hunter Discover (leadgen/sourcing/providers.py HunterDiscoverProvider)
#     -> if it returns usable (non-empty) companies -> STOP, use them
#   OSM Overpass fallback (leadgen/sourcing/osm_company_discovery.py
#   OsmOverpassCompanyDiscoveryProvider), ONLY if configured for this
#   canonical industry (a source with no mapping for this industry is
#   passed in as None and silently skipped — never invented)
#     -> if it returns usable (non-empty) companies -> STOP, use them
#   otherwise -> a legitimate "nothing found this run" empty result,
#     status AVAILABLE (CLAUDE.md: empty is not a failure) — every real
#     sub-attempt's specific reason (quota_exhausted / unavailable /
#     blocked_by_cost_policy / zero_results) is still recorded via
#     errors_module.record_error, so a human/diagnostic can always see WHY,
#     never a silent "nothing happened".
#
# CLAUDE.md §12B / this task's "no hidden quota pooling" requirement: each
# real sub-call is independently gated by the SAME leadgen/common/
# cost_policy.py evaluate_provider() + leadgen/common/quota_policy.py
# evaluate_provider_quota() every other real call in this project already
# goes through, under its own real provider_name — never a shared/pooled
# check. This class itself is gated too, under its OWN synthetic
# provider_name ("company_discovery_fallback_chain", config/
# cost_policy.yaml) as a single top-level on/off switch — it makes no real
# call of its own, only the composed sources do.
#
# STATE DISTINCTIONS (this task's §1 explicit requirement) — exactly what
# each outcome means and what happens next:
#   - decision.allowed is False (blocked_by_cost_policy)      -> try next source
#   - quota.allowed is False (quota_exhausted/quota_unknown)   -> try next source
#   - result.status != AVAILABLE (provider unavailable/error) -> try next source
#   - result.status == AVAILABLE, companies == []              -> try next source
#     ("Hunter returns zero usable companies -> fallback may be attempted",
#     per this task's §9 example)
#   - result.status == AVAILABLE, companies non-empty          -> STOP here,
#     use these companies, no further source is ever tried (this task's §9:
#     "Hunter returns a valid result -> do NOT run fallback sources
#     unnecessarily" — the same rule applies to any earlier source winning
#     over a later one).
#
# A source being None (no confirmed mapping for this specific canonical
# industry — see leadgen/sourcing/hunter_location_source.py's
# plan_fallback_aware_sourcing_for_location()) is NOT the same as
# "unsupported industry, try anyway" — it is never even attempted, silently
# skipped, exactly like leadgen/verification/chained_verification.py's
# hunter_provider=None / abstract_provider=None convention.

from __future__ import annotations

import sqlite3

from leadgen.campaigns.schema import CostPolicyConfig
from leadgen.common import errors as errors_module
from leadgen.common.cost_policy import evaluate_provider
from leadgen.common.provider_status import ProviderStatus
from leadgen.common.quota_policy import DEFAULT_MIN_REMAINING, evaluate_provider_quota
from leadgen.common.retry import is_transient_network_error
from leadgen.sourcing.company_discovery import CompanyCandidate, CompanyDiscoveryProvider, CompanyDiscoveryResult


class FallbackCompanyDiscoveryProvider:
    """CompanyDiscoveryProvider that tries each `(source_name, provider)`
    pair in `sources`, in order, stopping at the first one that returns
    usable (non-empty) companies. `provider` may be None (that step is
    simply skipped — this canonical industry has no confirmed mapping for
    that source). Each real step is independently gated by cost_policy/
    quota under its OWN real provider_name — never pooled, never a
    shared/hidden budget."""

    NAME = "company_discovery_fallback_chain"

    def __init__(
        self,
        conn: sqlite3.Connection,
        cost_policy: CostPolicyConfig,
        sources: list[tuple[str, CompanyDiscoveryProvider | None]],
        *,
        run_id: str | None = None,
    ):
        self.conn = conn
        self.cost_policy = cost_policy
        self.sources = sources
        self.run_id = run_id

    def _try_source(self, source_name: str, provider: CompanyDiscoveryProvider | None) -> list[CompanyCandidate] | None:
        """Returns a non-empty company list ONLY if this source produced
        one (the caller stops there); otherwise returns None (try the next
        source), having already recorded the reason via
        errors_module.record_error for any genuine block/failure — the same
        accountability every other real provider call in this project
        already has (CLAUDE.md §7). A genuinely empty (but AVAILABLE)
        result is not an error, so nothing is recorded for that case beyond
        this method returning None."""
        if provider is None:
            return None

        decision = evaluate_provider(source_name, self.cost_policy)
        if not decision.allowed:
            errors_module.record_error(
                self.conn, stage="company_discovery", error_type="blocked_by_cost_policy",
                provider=source_name, message=decision.reason, retryable=False, run_id=self.run_id,
            )
            return None

        # 2026-09-20 addition: a provider may declare exactly how many
        # quota-pool units ITS specific call requires (e.g. Apify's
        # dollar-denominated free-budget pool, where a $0.05-capped call
        # needs 5 remaining cents, not just DEFAULT_MIN_REMAINING's generic
        # "more than a token amount") — see leadgen/sourcing/
        # apify_company_discovery.py's required_quota_units. A provider
        # with no such attribute (e.g. Hunter, a simple call-counter) is
        # unaffected — the existing generic default still applies.
        required_units = getattr(provider, "required_quota_units", DEFAULT_MIN_REMAINING)
        quota = evaluate_provider_quota(self.conn, source_name, self.cost_policy, min_remaining=required_units)
        if not quota.allowed:
            errors_module.record_error(
                self.conn, stage="company_discovery", error_type=quota.reason or "quota_unavailable",
                provider=source_name, message=str(quota.details), retryable=False, run_id=self.run_id,
            )
            return None

        # 2026-09-21 real-production-failure fix - see leadgen/sourcing/
        # contact_discovery.py's discover_contact() identical comment and
        # leadgen/common/retry.py's is_transient_network_error() module
        # comment: an uncaught provider exception must never abort the
        # whole fallback chain (or the run) - it is caught, converted into
        # the same structured error-recording this method already does for
        # a bad status, and treated as "try the next source".
        try:
            result = provider.discover()
        except Exception as exc:
            retryable = is_transient_network_error(exc)
            errors_module.record_error(
                self.conn, stage="company_discovery",
                error_type=ProviderStatus.UNAVAILABLE.value if retryable else "provider_exception",
                provider=source_name, message=str(exc), retryable=retryable, run_id=self.run_id,
            )
            return None

        if result.status != ProviderStatus.AVAILABLE:
            errors_module.record_error(
                self.conn, stage="company_discovery", error_type=result.status.value,
                provider=source_name, retryable=result.status.value in ("rate_limited", "unavailable"),
                run_id=self.run_id,
            )
            return None

        if not result.companies:
            # Succeeded, but genuinely found nothing - a legitimate outcome
            # to fall through on (this task's §9), not an error to record.
            return None

        return result.companies

    def discover(self) -> CompanyDiscoveryResult:
        for source_name, provider in self.sources:
            companies = self._try_source(source_name, provider)
            if companies is not None:
                return CompanyDiscoveryResult(status=ProviderStatus.AVAILABLE, companies=companies)

        # Every configured source was blocked/unavailable/quota-exhausted/
        # empty - a legitimate "nothing found this run" outcome (CLAUDE.md:
        # empty is not a failure). Each real attempt's specific reason is
        # already in processing_errors via _try_source above.
        return CompanyDiscoveryResult(status=ProviderStatus.AVAILABLE, companies=[])
