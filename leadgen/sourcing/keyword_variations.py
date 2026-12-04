# Query-variation generation for the keyword leads-finder pass (2026-10-23
# "adaptive keyword discovery"). Pure functions - no I/O, no provider call.
#
# Real production finding behind this module: for 5+ days every keyword
# pull for camp-05..08 returned 100% duplicates - the per-state slices of
# each campaign's ONE fixed keyword set had been paged through. Each Actor
# saved search is keyed by its exact filter combination, so a DIFFERENT
# term is a different saved search. Whether a variation actually surfaces
# new companies is not documented by the Actor, so nothing here assumes it
# does: every term's real yield is measured and recorded
# (repository.record_query_term_pull), and the pass only ever spends a
# bounded number of probe calls on terms (config/keyword_discovery.yaml).
#
# Every term is derived ONLY from the campaign's own configured
# company_keyword_includes, so a variation can never drift outside the
# campaign's specialist domain; and every result is still subject to the
# router's keyword-evidence rule (leadgen/campaigns/router.py), so a lead
# whose own company name/domain does not name the campaign's vocabulary is
# rejected however it was found.

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

import yaml


# The Actor's published input-schema enum for functionIncludes/functionExcludes
# (read 2026-10-30 from its default build).
ACTOR_FUNCTIONS = frozenset({
    "engineering", "sales", "marketing", "finance", "operations", "human_resources", "information_technology",
    "business_development", "support", "education", "consulting",
})


@dataclass(frozen=True)
class QueryVariation:
    term: str
    source_keyword: str  # the configured keyword this term was generated from
    origin: str  # "base_term" | "business_suffix:<suffix>"


@dataclass(frozen=True)
class KeywordDiscoveryConfig:
    lookback_pulls: int = 6
    probe_calls_when_unproductive: int = 1
    max_calls_per_pass: int | None = None  # None = no keyword-pass-wide cap (previous behaviour)
    # 2026-10-27: Actor companyKeywordMode to send; None (the default, and
    # whenever phrase_mode.enabled is false) = not sent = Actor default "broad".
    company_keyword_mode: str | None = None
    # 2026-10-29 (config/keyword_discovery.yaml domain_exclusion): send every
    # known company domain as companyDomainExcludes on each keyword search
    # (leadgen/sourcing/domain_exclusion.py). max_excluded_domains is a guard
    # on the list we build - never a reason to drop domains: a longer list
    # stops the keyword pass instead of being truncated. Default off.
    exclude_known_domains: bool = False
    max_excluded_domains: int | None = None
    # 2026-10-30 (config/keyword_discovery.yaml role_filter): search WITHOUT
    # the campaign's buyer-title list (personTitleIncludes) and without any
    # seniority filter - only the Actor's functionExcludes. Default off =
    # buyer titles sent exactly as before.
    title_independent: bool = False
    function_excludes: list[str] = field(default_factory=list)
    include_base_terms: bool = True
    business_suffixes: list[str] = field(default_factory=list)
    exclude_words: list[str] = field(default_factory=list)
    max_terms_per_campaign: int = 60


def load_keyword_discovery_config(path: Path) -> KeywordDiscoveryConfig:
    """Missing file -> conservative defaults (no suffix variations)."""
    if not path.exists():
        return KeywordDiscoveryConfig()
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    adaptive = data.get("adaptive") or {}
    variations = data.get("variations") or {}
    role_filter = data.get("role_filter") or {}
    function_excludes = [str(f) for f in (role_filter.get("function_excludes") or [])]
    unknown = sorted(set(function_excludes) - ACTOR_FUNCTIONS)
    if unknown:
        raise ValueError(f"role_filter.function_excludes has values the Actor does not accept: {unknown}")
    title_independent = bool(role_filter.get("enabled", False))
    if title_independent and not function_excludes:
        raise ValueError("role_filter.enabled needs function_excludes (an unfiltered role search is never sent)")
    return KeywordDiscoveryConfig(
        lookback_pulls=max(int(adaptive.get("lookback_pulls", 6)), 1),
        probe_calls_when_unproductive=max(int(adaptive.get("probe_calls_when_unproductive", 1)), 0),
        max_calls_per_pass=(None if adaptive.get("max_calls_per_pass") is None
                            else max(int(adaptive["max_calls_per_pass"]), 0)),
        company_keyword_mode=(str((data.get("phrase_mode") or {}).get("company_keyword_mode"))
                              if (data.get("phrase_mode") or {}).get("enabled") else None),
        exclude_known_domains=bool((data.get("domain_exclusion") or {}).get("enabled", False)),
        max_excluded_domains=(None if (data.get("domain_exclusion") or {}).get("max_excluded_domains") is None
                              else max(int(data["domain_exclusion"]["max_excluded_domains"]), 0)),
        include_base_terms=bool(variations.get("include_base_terms", True)),
        business_suffixes=[str(s) for s in (variations.get("business_suffixes") or [])],
        exclude_words=[str(w) for w in (variations.get("exclude_words") or [])],
        max_terms_per_campaign=max(int(variations.get("max_terms_per_campaign", 60)), 0),
        title_independent=title_independent,
        function_excludes=function_excludes,
    )


def normalize_term(term: str) -> str:
    return " ".join(str(term).lower().split())


def generate_query_variations(keywords: list[str], config: KeywordDiscoveryConfig) -> list[QueryVariation]:
    """Deterministic, ordered, deduplicated (by normalized term) variations
    of `keywords` (a campaign's company_keyword_includes). The first
    occurrence of a term wins, so its source_keyword is stable."""
    excluded = {normalize_term(w) for w in config.exclude_words}
    seen: set[str] = set()
    result: list[QueryVariation] = []

    def _add(term: str, source: str, origin: str) -> None:
        normalized = normalize_term(term)
        if not normalized or normalized in seen:
            return
        if excluded and set(re.findall(r"[a-z0-9]+", normalized)) & excluded:
            return
        seen.add(normalized)
        result.append(QueryVariation(term=normalized, source_keyword=source, origin=origin))

    bases = [b for b in (normalize_term(k) for k in keywords) if b]
    # Every configured keyword on its own first, then each business suffix
    # across all keywords - so the per-campaign cap never silently drops
    # the later keywords' own base terms.
    if config.include_base_terms:
        for base in bases:
            _add(base, base, "base_term")
    for suffix in config.business_suffixes:
        s = normalize_term(suffix)
        if not s:
            continue
        for base in bases:
            if s not in base.split():
                _add(f"{base} {s}", base, f"business_suffix:{s}")
    return result[: config.max_terms_per_campaign]
