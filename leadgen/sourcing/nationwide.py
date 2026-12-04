# Nationwide discovery scope (2026-10-25) - see config/nationwide_discovery.yaml
# for the confirmed Actor capabilities this relies on.
#
# Two pieces:
#   * load_nationwide_config(): every US state + DC (the slice list for both
#     the keyword pass and the industry pass) and the industry-pass limits;
#   * IndustryLeadsFinderSource: ONE bounded state-level search of the
#     pipelinelabs leads-finder Actor by CONFIRMED Actor industry
#     (companyIndustryIncludes, config/apify_industry_mapping.yaml - the same
#     taxonomy the existing Apify company discovery already stamps industry
#     from) + the broad campaigns' approved buyer titles - for campaigns that
#     have no keyword list (camp-01..04). Its leads carry their own source
#     name, so the router treats the industry stamp exactly as it treats the
#     existing taxonomy-based Apify company discovery (not as weak keyword
#     evidence); every other gate is unchanged.

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import yaml

from leadgen.sourcing.leadsfinder_keyword_source import KeywordLeadsFinderSource


@dataclass(frozen=True)
class NationwideConfig:
    states: list[str] = field(default_factory=list)
    industry_pass_enabled: bool = False
    industry_pass_max_calls_per_pass: int = 0


def load_nationwide_config(path: Path) -> NationwideConfig:
    """Missing file -> no nationwide slices (callers fall back to their
    previous behaviour) and the industry pass disabled."""
    if not path.exists():
        return NationwideConfig()
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    states = [str(s).strip() for s in (data.get("states") or []) if str(s).strip()]
    if len(states) != len(set(states)):
        raise ValueError(f"{path}: duplicate state names in states:")
    industry = data.get("industry_pass") or {}
    return NationwideConfig(
        states=states,
        industry_pass_enabled=bool(industry.get("enabled", False)),
        industry_pass_max_calls_per_pass=max(int(industry.get("max_calls_per_pass", 0)), 0),
    )


def industry_slice_key(canonical_industry: str) -> str:
    """Progress key in leadsfinder_keyword_slices / search_yield_log for one
    canonical industry's state slices (kept apart from any campaign_id)."""
    return f"industry:{canonical_industry}"


class IndustryLeadsFinderSource(KeywordLeadsFinderSource):
    """Same Actor, budget guard, saved-search and exhaustion semantics as
    KeywordLeadsFinderSource - only the company filter differs: the
    Actor's own industry taxonomy instead of keyword/name text."""

    NAME = "apify_industry_leads_finder"

    def __init__(self, runner, *, actor_industries: list[str], **kwargs):
        kwargs.setdefault("company_keyword_includes", [])
        kwargs.setdefault("company_name_includes", [])
        super().__init__(runner, **kwargs)
        self.actor_industries = list(actor_industries)

    def _actor_input(self) -> dict:
        actor_input = super()._actor_input()
        actor_input["companyIndustryIncludes"] = list(self.actor_industries)
        return actor_input
