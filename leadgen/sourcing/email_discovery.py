# Confirmed role: Email Finder is a SECONDARY/FALLBACK method, used only
# when a contact already has a name + company domain but no email — e.g.
# leadgen/sourcing/scraping.py's free WebsiteTeamPageProvider found someone
# via structured data but (structurally) never has an email. Domain
# Search remains the PRIMARY method (finds contact + email + verification
# in one call); this module is never used when Domain Search already
# supplied an email.
#
# Mirrors leadgen/sourcing/contact_discovery.py's orchestration pattern:
# cost-policy gated, errors recorded, never raises.

from __future__ import annotations

import dataclasses
import sqlite3
from dataclasses import dataclass, field
from typing import Protocol

from leadgen.campaigns.schema import CostPolicyConfig
from leadgen.common import errors as errors_module
from leadgen.common.cost_policy import evaluate_provider
from leadgen.common.provider_status import RETRYABLE_STATUSES, ProviderStatus
from leadgen.common.quota_policy import DEFAULT_MIN_REMAINING, evaluate_provider_quota
from leadgen.common.retry import is_transient_network_error
from leadgen.sourcing.contact_discovery import ContactCandidate


@dataclass(frozen=True)
class EmailFinderResult:
    status: ProviderStatus
    candidate: ContactCandidate | None = None


class EmailFinderProvider(Protocol):
    def find_email(self, *, first_name: str, last_name: str, company_domain: str) -> EmailFinderResult: ...


def find_email_for_contact(
    conn: sqlite3.Connection,
    contact: ContactCandidate,
    provider_name: str,
    provider: EmailFinderProvider,
    cost_policy: CostPolicyConfig,
    *,
    run_id: str | None = None,
) -> ContactCandidate:
    """Returns `contact` unchanged (never raises) if: it already has an
    email (nothing to do — never re-reveal/overwrite what Domain Search
    already found), it has no name to search on, the provider is blocked
    by cost policy, or the provider fails/finds nothing. Only merges in
    email + verification fields on a genuine find — name/title/source
    from the ORIGINAL discovery are preserved untouched."""
    if contact.email:
        return contact
    if not (contact.first_name and contact.last_name and contact.company_domain):
        return contact

    decision = evaluate_provider(provider_name, cost_policy)
    if not decision.allowed:
        errors_module.record_error(
            conn, stage="email_discovery", error_type="blocked_by_cost_policy",
            provider=provider_name, message=decision.reason, retryable=False, run_id=run_id,
        )
        return contact

    # See leadgen/sourcing/company_discovery_fallback.py's identical
    # 2026-09-20 comment: a provider may declare required_quota_units for
    # its own bounded-cost-per-call quota model.
    required_units = getattr(provider, "required_quota_units", DEFAULT_MIN_REMAINING)
    quota_decision = evaluate_provider_quota(conn, provider_name, cost_policy, min_remaining=required_units)
    if not quota_decision.allowed:
        errors_module.record_error(
            conn, stage="email_discovery", error_type=quota_decision.reason,
            provider=provider_name, message=str(quota_decision.details), retryable=False, run_id=run_id,
        )
        return contact

    # 2026-09-21 real-production-failure fix - see leadgen/sourcing/
    # contact_discovery.py's discover_contact() identical comment. This is
    # the single-provider entry point (no fallback chain configured) -
    # there is no "next source" to fall through to here, but an exception
    # must still never propagate raw; it is recorded and treated the same
    # as any other classified provider failure: return the contact
    # unchanged rather than crash the run.
    try:
        result = provider.find_email(
            first_name=contact.first_name, last_name=contact.last_name, company_domain=contact.company_domain
        )
    except Exception as exc:
        retryable = is_transient_network_error(exc)
        errors_module.record_error(
            conn, stage="email_discovery",
            error_type=ProviderStatus.UNAVAILABLE.value if retryable else "provider_exception",
            provider=provider_name, message=str(exc), retryable=retryable, run_id=run_id,
        )
        return contact

    if result.status != ProviderStatus.AVAILABLE:
        errors_module.record_error(
            conn, stage="email_discovery", error_type=result.status.value,
            provider=provider_name, retryable=result.status in RETRYABLE_STATUSES, run_id=run_id,
        )
        return contact

    if result.candidate is None or not result.candidate.email:
        return contact  # genuinely not found - not an error, just nothing to add

    return dataclasses.replace(
        contact,
        email=result.candidate.email,
        email_verification_status=result.candidate.email_verification_status,
        email_verification_provider=result.candidate.email_verification_provider,
        email_verified_at=result.candidate.email_verified_at,
        email_verification_reason=result.candidate.email_verification_reason,
        email_verification_request_id=result.candidate.email_verification_request_id,
    )
