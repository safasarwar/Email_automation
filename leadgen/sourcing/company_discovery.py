# Provider-independent "company discovery" — the free, upstream-most step
# (CLAUDE.md §9): finds candidate companies (domain + name only, no
# contact) from a free source like Hunter Discover. Mirrors
# leadgen/sourcing/contact_discovery.py's pattern deliberately, for the
# same reason: swapping/adding a company-discovery source later must not
# require touching anything downstream of this protocol.
#
# 2026-09-16 "genuinely solve the Hunter operational dependency" addition:
# `domain` was originally a REQUIRED field — every real source built so far
# (Hunter Discover, OSM Overpass) only ever returns a company alongside its
# own website, so this was never a limitation until now. A genuinely useful
# class of free public company-discovery sources (government open-data
# business registries, e.g. leadgen/sourcing/la_open_data_company_discovery.py)
# provides real, verifiable company identity (legal/DBA name, address,
# NAICS-code industry evidence, a stable source-record identifier) but NO
# website at all — that is a structural property of what a business-license
# registry records, not a data-quality defect. Rejecting such a source
# entirely (as an earlier pass in this project did) conflates two distinct
# concepts that should stay separate:
#   - a DISCOVERY CANDIDATE: company identity + geography + industry
#     evidence + source provenance. domain is OPTIONAL here.
#   - a CONTACT-READY company: has everything contact discovery actually
#     needs (which today means a domain — see
#     leadgen/sourcing/hunter_source_adapter.py's HunterSourceAdapter.fetch(),
#     which now explicitly checks for a missing domain and skips a company
#     rather than ever guessing one - CLAUDE.md §26 "never invent domains").
# `domain` is therefore now Optional — every EXISTING source (Hunter, OSM)
# is unaffected, since both still always supply a real one. Nothing
# downstream of CompanyCandidate was weakened: a lead can still only ever
# reach contact discovery/verification/export with a real domain, exactly
# as before.

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from typing import Protocol

from leadgen.campaigns.schema import Campaign, CostPolicyConfig
from leadgen.common import errors as errors_module
from leadgen.common.cost_policy import evaluate_provider
from leadgen.common.provider_status import RETRYABLE_STATUSES, ProviderStatus
from leadgen.common.quota_policy import evaluate_provider_quota
from leadgen.common.retry import is_transient_network_error


@dataclass(frozen=True)
class CompanyCandidate:
    domain: str | None = None
    name: str | None = None
    source: str = ""
    # A source-native identifier (e.g. a government registry's own account/
    # filing number) — preserved for provenance (CLAUDE.md §29) even when no
    # domain is available yet. Never used as a substitute for a domain.
    source_record_id: str | None = None
    # Hunter Discover's per-company response has no location field at all
    # (only domain/organization/emails_count) — it can't tell us a given
    # result's country directly. But since the search itself was filtered
    # by headquarters_location, every result necessarily matches that
    # filter; a caller who searched for one country may reasonably stamp
    # it here (see HunterDiscoverProvider's known_country param) rather
    # than leaving every downstream lead's country permanently unknown.
    # None if the search wasn't (or can't be) attributed to one country.
    country: str | None = None
    # Same reasoning as `country`, for the same structural reason: Hunter
    # Discover's own `industry` filter uses Hunter's OWN category taxonomy
    # (not our confirmed config/campaigns.yaml industry_in labels), and its
    # response doesn't echo back one of OUR canonical labels either. When a
    # caller deliberately searches Discover using one confirmed canonical
    # label (e.g. "Candles & Home Fragrance") as the search's intent, every
    # result legitimately matches that label - HunterDiscoverProvider's
    # known_industry stamps it here, free, from the search filter itself,
    # never inferred/invented from the response. None if not attributable.
    industry: str | None = None


@dataclass(frozen=True)
class CompanyDiscoveryResult:
    status: ProviderStatus
    companies: list[CompanyCandidate] = field(default_factory=list)


class CompanyDiscoveryProvider(Protocol):
    def discover(self) -> CompanyDiscoveryResult: ...


class DomainResolutionProvider(Protocol):
    """2026-09-16 addition: attempts to resolve a real, evidence-backed
    domain for a CompanyCandidate whose discovery source did not supply one
    (e.g. a government business-license registry — see
    leadgen/sourcing/la_open_data_company_discovery.py). Must return a
    domain ONLY when supported by real evidence (e.g. another configured
    source's own record for the same company, a source-provided website
    link) — NEVER a guess such as `company_name.com` (CLAUDE.md §26 "never
    invent domains"). Returns None when no safe resolution exists; that is
    a legitimate, expected outcome, not a failure.

    No real implementation of this protocol exists yet in this project —
    see leadgen/sourcing/hunter_source_adapter.py's HunterSourceAdapter.fetch()
    for how a company with no resolvable domain is safely skipped (recorded,
    never silently dropped) when domain_resolution_provider is None or
    itself returns None."""

    def resolve(self, candidate: CompanyCandidate) -> str | None: ...


def discover_companies(
    conn: sqlite3.Connection,
    provider_name: str,
    provider: CompanyDiscoveryProvider,
    cost_policy: CostPolicyConfig,
    *,
    run_id: str | None = None,
) -> list[CompanyCandidate]:
    """Single-provider gate + error recording, same shape as
    contact_discovery's orchestrator, kept separate because company
    discovery has no "best candidate" concept to select — every returned
    company is a candidate to run contact discovery against next."""
    decision = evaluate_provider(provider_name, cost_policy)
    if not decision.allowed:
        errors_module.record_error(
            conn, stage="company_discovery", error_type="blocked_by_cost_policy",
            provider=provider_name, message=decision.reason, retryable=False, run_id=run_id,
        )
        return []

    quota_decision = evaluate_provider_quota(conn, provider_name, cost_policy)
    if not quota_decision.allowed:
        errors_module.record_error(
            conn, stage="company_discovery", error_type=quota_decision.reason,
            provider=provider_name, message=str(quota_decision.details), retryable=False, run_id=run_id,
        )
        return []

    # 2026-09-21 real-production-failure fix - see leadgen/sourcing/
    # contact_discovery.py's discover_contact() identical comment. This is
    # the single-provider entry point (e.g. a bare HunterDiscoverProvider
    # not wrapped in FallbackCompanyDiscoveryProvider) - an exception here
    # must never propagate raw and crash the run.
    try:
        result = provider.discover()
    except Exception as exc:
        retryable = is_transient_network_error(exc)
        errors_module.record_error(
            conn, stage="company_discovery",
            error_type=ProviderStatus.UNAVAILABLE.value if retryable else "provider_exception",
            provider=provider_name, message=str(exc), retryable=retryable, run_id=run_id,
        )
        return []

    if result.status != ProviderStatus.AVAILABLE:
        errors_module.record_error(
            conn, stage="company_discovery", error_type=result.status.value,
            provider=provider_name, retryable=result.status in RETRYABLE_STATUSES, run_id=run_id,
        )
        return []

    return result.companies


class IndustryMappingError(Exception):
    """Raised when the canonical-industry -> provider-taxonomy mapping is
    itself unusable (e.g. one provider taxonomy value claimed by two
    different canonical industries). Fails fast rather than silently
    issuing two overlapping searches whose results could not be honestly
    attributed to either canonical industry (CLAUDE.md §20: stop before
    processing leads, never discover a config error mid-run)."""


@dataclass(frozen=True)
class IndustrySourcingPlan:
    """What industry-scoped sourcing can and cannot cover right now.

    `mapped` is the work that will actually be done: one entry per unique
    canonical industry that has confirmed provider taxonomy value(s), which
    becomes exactly ONE provider search each. `unmapped` is recorded, never
    silently dropped and never substituted with a broader search — a
    canonical industry with no confirmed provider mapping simply cannot be
    sourced safely, because any company it returned could not be honestly
    attributed to that industry (2026-09-03: this is why the previous
    location-only fallback was removed)."""

    mapped: list[tuple[str, list[str]]]
    unmapped: list[str]

    @property
    def sourced_scopes(self) -> list[str]:
        return [canonical for canonical, _ in self.mapped]


def plan_industry_scoped_sourcing(
    campaigns: list[Campaign], mapping: dict[str, list[str]]
) -> IndustrySourcingPlan:
    """Splits every ACTIVE campaign's approved industries into "can be
    sourced safely now" vs "cannot". Deterministic order (sorted by
    canonical label), one entry per UNIQUE canonical industry — never one
    per campaign, so an industry shared by four campaigns still produces
    exactly one search (CLAUDE.md §31 cost control).

    `mapping` is provider-agnostic here on purpose: this function knows
    only "canonical label -> some provider's own taxonomy value(s)", never
    which provider. config/hunter_industry_mapping.yaml supplies Hunter's.

    Raises IndustryMappingError if one provider taxonomy value is claimed
    by more than one canonical industry — that would issue two searches
    with an overlapping filter AND make the resulting companies'
    attribution ambiguous (which canonical industry produced them?)."""
    claimed_by: dict[str, str] = {}
    for canonical, provider_values in sorted(mapping.items()):
        for value in provider_values or []:
            if value in claimed_by and claimed_by[value] != canonical:
                raise IndustryMappingError(
                    f"provider industry value {value!r} is mapped to both "
                    f"{claimed_by[value]!r} and {canonical!r} — one provider value must belong "
                    "to exactly one canonical industry, or discovered companies cannot be "
                    "honestly attributed to either"
                )
            claimed_by[value] = canonical

    mapped: list[tuple[str, list[str]]] = []
    unmapped: list[str] = []
    for canonical in approved_industries_from_campaigns(campaigns):
        provider_values = [v for v in (mapping.get(canonical) or []) if v]
        if provider_values:
            mapped.append((canonical, provider_values))
        else:
            unmapped.append(canonical)
    return IndustrySourcingPlan(mapped=mapped, unmapped=unmapped)


def combine_industry_sourcing_plans(*plans: IndustrySourcingPlan) -> IndustrySourcingPlan:
    """Merges N single-source IndustrySourcingPlans (2026-09-11 company-
    discovery fallback layer) into ONE final planning result: a canonical
    industry is `mapped` (sourceable) if ANY plan mapped it — a union, not
    an intersection — and `unmapped` (relevant_but_currently_unsourceable)
    ONLY if EVERY plan left it unmapped. This is exactly this task's §16
    requirement: "Keep relevant_but_currently_unsourceable only when...
    Hunter is unavailable/unsupported, AND no configured permitted fallback
    source can safely provide company discovery" — an industry mapped by
    even one additional source (e.g. OSM) is no longer reported that way.

    This merged result is a REPORTING view only (sourced_scopes/
    skipped_scopes) — `mapped`'s values come from whichever plan first
    mapped that canonical industry (plans given in priority order), one
    entry per canonical industry, never duplicated. Building the actual
    per-industry adapter/composite source still consults each ORIGINAL
    single-source plan independently (leadgen/sourcing/
    hunter_location_source.py's plan_fallback_aware_sourcing_for_location())
    so every source's own taxonomy values are available where needed —
    this function does not merge taxonomy values across sources.

    Source-count-agnostic: works identically for 1, 2, or more plans, so
    adding a third fallback source later needs no change here."""
    if not plans:
        raise ValueError("combine_industry_sourcing_plans() requires at least one plan")

    mapped: list[tuple[str, list[str]]] = []
    seen: set[str] = set()
    for plan in plans:
        for canonical, values in plan.mapped:
            if canonical in seen:
                continue
            mapped.append((canonical, values))
            seen.add(canonical)
    mapped.sort(key=lambda entry: entry[0])

    unmapped = sorted(
        canonical for canonical in set().union(*(set(p.unmapped) for p in plans))
        if canonical not in seen
    )

    return IndustrySourcingPlan(mapped=mapped, unmapped=unmapped)


def approved_industries_from_campaigns(campaigns: list[Campaign]) -> list[str]:
    """The single, authoritative way to compute "the combined set of
    approved industries" for a Discover search (2026-09-03 "location +
    industry discovery gap") — mirrors leadgen/sourcing/contact_discovery.
    py's title_tiers_from_campaigns() exactly: derives it from config/
    campaigns.yaml's own ICPRules.industry_in, the SAME source leadgen/
    scoring/icp.py's real scoring reads, never a hand-copied duplicate.

    Takes the UNION of every ACTIVE campaign's industry_in list,
    deduplicated, sorted for a deterministic call order — a company
    relevant to ANY active campaign's industry should be searchable, not
    just one campaign's. This is deliberately campaign-count-agnostic: 8
    campaigns whose industry_in lists overlap heavily (see config/
    campaigns.yaml's taxonomy note) collapse to however many UNIQUE
    industries actually exist, so a caller sourcing by unique industry
    (see leadgen/sourcing/hunter_location_source.py
    build_hunter_source_adapters_for_location()) never re-fetches the same
    industry once for every campaign that happens to list it — the exact
    redundant-call pattern this function exists to avoid."""
    industries: set[str] = set()
    for campaign in campaigns:
        if not campaign.active:
            continue
        industries.update(campaign.icp_rules.industry_in or [])
    return sorted(industries)
