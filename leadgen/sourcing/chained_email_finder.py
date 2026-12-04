# Provider-independent email-FINDING fallback orchestrator (2026-09-18
# "final production-completion pass" requirement). Mirrors
# leadgen/sourcing/company_discovery_fallback.py's
# FallbackCompanyDiscoveryProvider pattern exactly, for email-finding
# instead of company discovery:
#
#   Hunter Email Finder (leadgen/sourcing/providers.py HunterEmailFinderProvider)
#     -> if it finds a usable email -> STOP, use it
#   Minelead Email Finder (leadgen/sourcing/minelead_email_finder.py
#   MineleadEmailFinderProvider), only if configured
#     -> if it finds a usable email -> STOP, use it
#   otherwise -> a legitimate "no email found" empty result, status
#     AVAILABLE (empty is not a failure) — every real sub-attempt's
#     specific reason is still recorded via errors_module.record_error.
#
# This class itself implements the SAME EmailFinderProvider protocol
# (leadgen/sourcing/email_discovery.py) it composes — so it slots into
# HunterSourceAdapterConfig's existing single `email_finder_provider` slot
# with ZERO changes to leadgen/sourcing/hunter_source_adapter.py or
# leadgen/sourcing/email_discovery.py's find_email_for_contact() (which
# already guarantees this is never called once a usable email exists, and
# never searches the same contact twice — this class adds no new calling
# logic, only ordering among sub-providers).
#
# Each real step is independently gated by cost_policy/quota under its OWN
# real provider_name — never pooled, never a shared/hidden budget (CLAUDE.md
# §12B). A source may be None (not configured) - silently skipped, never
# invented, same convention as FallbackCompanyDiscoveryProvider's `sources`.

from __future__ import annotations

import sqlite3

from leadgen.campaigns.schema import CostPolicyConfig
from leadgen.common import errors as errors_module
from leadgen.common.cost_policy import evaluate_provider
from leadgen.common.provider_status import ProviderStatus
from leadgen.common.quota_policy import evaluate_provider_quota
from leadgen.common.retry import is_transient_network_error
from leadgen.sourcing.email_discovery import EmailFinderProvider, EmailFinderResult


class ChainedEmailFinderProvider:
    """EmailFinderProvider that tries each `(source_name, provider)` pair
    in `sources`, in order, stopping at the first one that finds a usable
    email. `provider` may be None (that step is simply skipped)."""

    NAME = "email_finder_fallback_chain"

    def __init__(
        self,
        conn: sqlite3.Connection,
        cost_policy: CostPolicyConfig,
        sources: list[tuple[str, EmailFinderProvider | None]],
        *,
        run_id: str | None = None,
    ):
        self.conn = conn
        self.cost_policy = cost_policy
        self.sources = sources
        self.run_id = run_id

    def _try_source(self, source_name: str, provider: EmailFinderProvider | None, *, first_name, last_name, company_domain):
        if provider is None:
            return None

        decision = evaluate_provider(source_name, self.cost_policy)
        if not decision.allowed:
            errors_module.record_error(
                self.conn, stage="email_discovery", error_type="blocked_by_cost_policy",
                provider=source_name, message=decision.reason, retryable=False, run_id=self.run_id,
            )
            return None

        quota = evaluate_provider_quota(self.conn, source_name, self.cost_policy)
        if not quota.allowed:
            errors_module.record_error(
                self.conn, stage="email_discovery", error_type=quota.reason or "quota_unavailable",
                provider=source_name, message=str(quota.details), retryable=False, run_id=self.run_id,
            )
            return None

        # 2026-09-21 real-production-failure fix - see leadgen/sourcing/
        # contact_discovery.py's discover_contact() identical comment.
        try:
            result = provider.find_email(first_name=first_name, last_name=last_name, company_domain=company_domain)
        except Exception as exc:
            retryable = is_transient_network_error(exc)
            errors_module.record_error(
                self.conn, stage="email_discovery",
                error_type=ProviderStatus.UNAVAILABLE.value if retryable else "provider_exception",
                provider=source_name, message=str(exc), retryable=retryable, run_id=self.run_id,
            )
            return None

        if result.status != ProviderStatus.AVAILABLE:
            errors_module.record_error(
                self.conn, stage="email_discovery", error_type=result.status.value,
                provider=source_name, retryable=result.status.value in ("rate_limited", "unavailable"),
                run_id=self.run_id,
            )
            return None

        if result.candidate is None or not result.candidate.email:
            return None  # genuinely not found - fall through, not an error

        return result.candidate

    def find_email(self, *, first_name: str, last_name: str, company_domain: str) -> EmailFinderResult:
        for source_name, provider in self.sources:
            candidate = self._try_source(
                source_name, provider, first_name=first_name, last_name=last_name, company_domain=company_domain,
            )
            if candidate is not None:
                return EmailFinderResult(status=ProviderStatus.AVAILABLE, candidate=candidate)

        return EmailFinderResult(status=ProviderStatus.AVAILABLE, candidate=None)
