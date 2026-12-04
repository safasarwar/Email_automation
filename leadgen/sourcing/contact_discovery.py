# Provider-independent "contact discovery" stage. Sits upstream of the main
# pipeline, alongside sourcing (CLAUDE.md §9): given a COMPANY only —
# domain + optional name, e.g. from a free company-discovery source like
# Hunter Discover, which returns no contact at all — attempts to identify
# ONE likely relevant person using free/local methods, via a
# ContactDiscoveryProvider. Never makes a paid/credit-based call merely to
# find out whether a person exists; that's the entire reason this stage is
# separate from (and runs before) any paid Email Finder-style provider.
#
# Output feeds leadgen/sourcing/base.py's RawLead shape directly (email left
# None) — the rest of the pipeline is completely unchanged: normalization,
# pre-enrichment dedup, pre-routing eligibility, targeted enrichment (where
# a real Email Finder adapter would eventually plug in as an
# EnrichmentProvider requested only because "email" is a missing required
# field — leadgen/enrichment/field_requirements.py already models this,
# no pipeline change needed), post-enrichment dedup, email selection,
# verification, multi-campaign routing, campaign prep, export. Nothing
# downstream of RawLead needs to know a contact came from company-discovery
# + contact-discovery instead of a single all-in-one source.
#
# Every named provider is still gated by leadgen/common/cost_policy.py
# (CLAUDE.md §12B) before being called — including a genuinely free/local
# one — for the same audit-trail consistency every other external call in
# this project already has: nothing is called merely because it exists,
# and what's permitted is always an explicit, human-edited config entry.

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from typing import Protocol

from leadgen.campaigns.schema import Campaign, CostPolicyConfig
from leadgen.common import errors as errors_module
from leadgen.common.cost_policy import evaluate_provider
from leadgen.common.provider_status import RETRYABLE_STATUSES, ProviderStatus
from leadgen.common.quota_policy import DEFAULT_MIN_REMAINING, evaluate_provider_quota
from leadgen.common.retry import is_transient_network_error
from leadgen.common.text_matching import any_keyword_matches
from leadgen.sourcing.base import RawLead


@dataclass(frozen=True)
class ContactCandidate:
    """Exactly the fields the confirmed design calls for. No email — that
    is deliberately out of scope for this stage; email discovery is a
    separate, later, paid-provider concern (Hunter Email Finder or
    equivalent), not implemented yet."""

    company_domain: str
    company_name: str | None = None
    first_name: str | None = None
    last_name: str | None = None
    job_title: str | None = None
    source: str = ""
    source_url: str | None = None

    # Optional: some providers (Hunter Domain Search, Email Finder) return
    # an email — and its verification — bundled with the contact in the
    # SAME call, unlike a name-only provider (e.g. the free website
    # scraper). When set, these carry the provider's ALREADY-NORMALIZED
    # (leadgen/verification/status.py VerificationStatus) result through
    # to the eventual Lead, so the pipeline's email_verify.py hard gate
    # sees a fresh, already-verified result and correctly skips a
    # redundant verification call (leadgen/verification/email_verify.py's
    # existing needs_verification() TTL check already does this — no
    # pipeline change needed for that reuse to work). A stale/missing
    # value still forces a real re-verification, same as any other lead.
    email: str | None = None
    email_verification_status: str | None = None  # normalized VerificationStatus value, not the provider's raw string
    email_verification_provider: str | None = None
    email_verified_at: str | None = None
    email_verification_reason: str | None = None
    email_verification_request_id: str | None = None

    # Optional, provider-supplied signals used ONLY for ranking/selection
    # among multiple candidates at THIS sourcing stage (see rank_candidates
    # below) and for audit/provenance. Deliberately NOT propagated into
    # RawLead/Lead/the Google Sheet export (contact_candidate_to_raw_lead
    # does not pass them through) - CLAUDE.md §11A: no confirmed campaign
    # ICP/personalization/export rule uses seniority, decision_maker, or a
    # provider's internal confidence score, so they are not stored beyond
    # this stage.
    seniority: str | None = None
    decision_maker: bool | None = None
    confidence: float | None = None


@dataclass(frozen=True)
class ContactDiscoveryResult:
    status: ProviderStatus
    candidates: list[ContactCandidate] = field(default_factory=list)


class ContactDiscoveryProvider(Protocol):
    def discover(self, company_name: str | None, company_domain: str) -> ContactDiscoveryResult: ...


@dataclass(frozen=True)
class TitleTierLists:
    """Deliberately decoupled from leadgen/campaigns/schema.py's ICPRules —
    contact discovery runs before any campaign is known (it's a sourcing-
    level concern), so it takes the confirmed title hierarchy as a plain
    parameter rather than importing a specific campaign's rules. This
    dataclass itself stays a plain data holder (still trivially constructed
    by hand for tests); for a REAL run, build it via
    title_tiers_from_campaigns() below instead of a hand-copied list, so
    Hunter contact ranking/selection reads the same authoritative
    config/campaigns.yaml hierarchy leadgen/scoring/icp.py's campaign
    scoring already uses — never a second, hand-maintained copy."""

    primary: list[str] = field(default_factory=list)
    secondary: list[str] = field(default_factory=list)
    executive: list[str] = field(default_factory=list)


def title_tiers_from_campaigns(campaigns: list[Campaign]) -> TitleTierLists:
    """The single, authoritative way to build a TitleTierLists for a real
    run — derives it from config/campaigns.yaml's own ICPRules
    (leadgen/campaigns/loader.py's load_campaigns()), the SAME source
    leadgen/scoring/icp.py's campaign scoring reads, instead of a
    hand-copied duplicate hard-coded in whichever script wires up Hunter.

    Contact discovery/ranking runs before a lead's candidate campaigns are
    known (CLAUDE.md §3 Phase 1 hasn't run yet at this point in the
    pipeline — see this module's header comment), so this takes the UNION
    of every ACTIVE campaign's title keyword lists, deduplicated,
    order-preserving — a contact relevant to any active campaign should be
    recognized as relevant here, not just one. All 8 confirmed campaigns
    currently share identical lists, so today this is equivalent to using
    any single one; the union keeps this correct if that ever changes,
    without this function having to know or assume they're identical."""

    def _merged(get_list) -> list[str]:
        merged: list[str] = []
        seen: set[str] = set()
        for campaign in campaigns:
            if not campaign.active:
                continue
            for keyword in get_list(campaign):
                if keyword not in seen:
                    merged.append(keyword)
                    seen.add(keyword)
        return merged

    return TitleTierLists(
        primary=_merged(lambda c: c.icp_rules.title_keywords_primary),
        secondary=_merged(lambda c: c.icp_rules.title_keywords_secondary),
        executive=_merged(lambda c: c.icp_rules.title_keywords_executive),
    )


def tier_rank(job_title: str | None, tiers: TitleTierLists) -> int:
    """Lower is better/more relevant. Mirrors leadgen/scoring/icp.py's tier
    priority (primary > secondary > executive) for the same confirmed
    reason: titles are not equally strong signals. A found title that
    matches none of the confirmed tiers is deprioritized below all three
    matched tiers but still ranked above "no title at all" — a named,
    titled contact is still more useful to a human reviewer than a name
    with no context, even if the title isn't a confirmed buying role."""
    if job_title:
        if tiers.primary and any_keyword_matches(tiers.primary, job_title):
            return 0
        if tiers.secondary and any_keyword_matches(tiers.secondary, job_title):
            return 1
        if tiers.executive and any_keyword_matches(tiers.executive, job_title):
            return 2
        return 3
    return 4


def _has_full_name(candidate: ContactCandidate) -> bool:
    return bool(candidate.first_name and candidate.last_name)


def rank_candidates(
    candidates: list[ContactCandidate], tiers: TitleTierLists
) -> list[ContactCandidate]:
    """Best-to-worst identity-quality ordering, shared by every
    ContactDiscoveryProvider — this is "the pipeline's existing
    contact-ranking logic" a provider adapter (e.g. HunterDomainSearchProvider)
    defers to instead of pre-selecting/discarding candidates itself.

    Ranked by, in order:
      1. a full name (first + last) beats a partial/anonymous entry,
         regardless of title - "require full name where possible".
      2. the confirmed title-tier hierarchy (primary > secondary >
         executive > unmatched > no title at all).
      3. a provider-flagged decision-maker beats a non-decision-maker.
      4. higher provider confidence score.

    Does not consider email presence - that is a cost-efficiency concern,
    not an identity-quality one (see select_candidate_for_pipeline)."""
    return sorted(
        candidates,
        key=lambda c: (
            0 if _has_full_name(c) else 1,
            tier_rank(c.job_title, tiers),
            0 if c.decision_maker else 1,
            -(c.confidence or 0),
        ),
    )


def select_best_candidate(
    candidates: list[ContactCandidate], tiers: TitleTierLists
) -> ContactCandidate | None:
    """Pure identity-quality pick (see rank_candidates) - does not consider
    email presence. Kept as its own tested entry point; discover_contact()
    below uses select_candidate_for_pipeline() instead, which additionally
    prefers an already-revealed email at zero extra cost."""
    ranked = rank_candidates(candidates, tiers)
    return ranked[0] if ranked else None


def select_candidate_for_pipeline(
    candidates: list[ContactCandidate], tiers: TitleTierLists
) -> ContactCandidate | None:
    """The actual selection discover_contact() uses. Among ALL candidates a
    single provider call already returned (e.g. Hunter Domain Search
    returns its whole contact list in one already-paid-for call - trying a
    different entry from that same response costs nothing further), prefer
    the highest identity-ranked candidate that already HAS an email over a
    higher-ranked one that doesn't - "do not spend Hunter credits on
    secondary contacts unless the primary candidate cannot produce a usable
    email". If none of the returned candidates has an email at all, return
    the single top identity-ranked one (email=None) so the caller (e.g.
    email_discovery.find_email_for_contact) can pursue a SEPARATE,
    credit-costing Email Finder call for that ONE primary candidate only -
    never automatically iterated across secondary candidates."""
    ranked = rank_candidates(candidates, tiers)
    for candidate in ranked:
        if candidate.email:
            return candidate
    return ranked[0] if ranked else None


def discover_contact(
    conn: sqlite3.Connection,
    company_name: str | None,
    company_domain: str,
    providers: list[tuple[str, ContactDiscoveryProvider]],
    tiers: TitleTierLists,
    cost_policy: CostPolicyConfig,
    *,
    run_id: str | None = None,
) -> ContactCandidate | None:
    """Tries each (provider_name, provider) pair in order — multi-source
    fallback (CLAUDE.md §9): a provider being blocked, erroring, or simply
    finding nothing does not stop the pipeline, it just moves to the next
    configured source. A provider (e.g. HunterDomainSearchProvider) is
    expected to return its FULL relevant-candidate list, undiscarded — the
    ranking/selection happens centrally here via
    select_candidate_for_pipeline(), so every ContactDiscoveryProvider
    benefits from the same title-hierarchy ranking and email-presence
    preference, not just Hunter's. Returns one candidate from the FIRST
    provider that returns any candidates at all; does not merge results
    across multiple providers (kept simple/predictable — a future
    refinement, not needed for this design)."""
    for provider_name, provider in providers:
        decision = evaluate_provider(provider_name, cost_policy)
        if not decision.allowed:
            errors_module.record_error(
                conn, stage="contact_discovery", error_type="blocked_by_cost_policy",
                provider=provider_name, message=decision.reason, retryable=False, run_id=run_id,
            )
            continue

        # See leadgen/sourcing/company_discovery_fallback.py's identical
        # 2026-09-20 comment: a provider may declare required_quota_units
        # for its own bounded-cost-per-call quota model (e.g. Apify).
        required_units = getattr(provider, "required_quota_units", DEFAULT_MIN_REMAINING)
        quota_decision = evaluate_provider_quota(conn, provider_name, cost_policy, min_remaining=required_units)
        if not quota_decision.allowed:
            errors_module.record_error(
                conn, stage="contact_discovery", error_type=quota_decision.reason,
                provider=provider_name, message=str(quota_decision.details), retryable=False, run_id=run_id,
            )
            continue

        # 2026-09-21 real-production-failure fix: a real Hunter Domain
        # Search call raised requests.exceptions.ConnectionError (a genuine
        # network reset), which escaped uncaught all the way past this
        # loop and aborted the whole pipeline run instead of falling
        # through to the next configured provider (e.g. Apify). Every
        # provider call in this fallback loop must be able to fail without
        # ever taking the rest of the run down with it - CLAUDE.md §7/§9 -
        # so ANY exception here (not just a classified ProviderStatus) is
        # caught, converted into the same structured error-recording this
        # loop already does for a bad status, and treated as "try the next
        # provider", exactly like leadgen/common/retry.py's
        # is_transient_network_error() module comment documents.
        try:
            result = provider.discover(company_name, company_domain)
        except Exception as exc:
            retryable = is_transient_network_error(exc)
            errors_module.record_error(
                conn, stage="contact_discovery",
                error_type=ProviderStatus.UNAVAILABLE.value if retryable else "provider_exception",
                provider=provider_name, message=str(exc), retryable=retryable, run_id=run_id,
            )
            continue

        if result.status != ProviderStatus.AVAILABLE:
            errors_module.record_error(
                conn, stage="contact_discovery", error_type=result.status.value,
                provider=provider_name, retryable=result.status in RETRYABLE_STATUSES, run_id=run_id,
            )
            continue

        if not result.candidates:
            continue  # provider succeeded but found no one - try the next source

        best = select_candidate_for_pipeline(result.candidates, tiers)
        if best is not None:
            return best

    return None


def contact_candidate_to_raw_lead(
    candidate: ContactCandidate, *, source_record_id: str | None = None
) -> RawLead:
    """Composes a contact-discovery result into the same RawLead shape
    every other source adapter already produces — the rest of the
    pipeline needs no awareness this lead came from a two-step company+
    contact discovery instead of a single source. email/verification are
    passed through only when the provider actually supplied them (name-
    only providers leave RawLead.email None, same as before)."""
    return RawLead(
        source=candidate.source,
        source_record_id=source_record_id,
        first_name=candidate.first_name,
        last_name=candidate.last_name,
        job_title=candidate.job_title,
        company_name=candidate.company_name,
        company_domain=candidate.company_domain,
        email=candidate.email,
        email_verification_status=candidate.email_verification_status,
        email_verification_provider=candidate.email_verification_provider,
        email_verified_at=candidate.email_verified_at,
        email_verification_reason=candidate.email_verification_reason,
        email_verification_request_id=candidate.email_verification_request_id,
        raw_payload={"source_url": candidate.source_url} if candidate.source_url else {},
    )
