# Contact/email-discovery FALLBACK adapter (2026-09-18, generalized
# 2026-09-19 for the "finish production integration around
# pipelinelabs/leads-finder-with-emails-apollo-lusha-zoominfo" task) — a
# generic, Actor-agnostic wrapper around Apify's real REST API
# (leadgen/sourcing/apify_client.py), behind the EXISTING
# ContactDiscoveryProvider protocol (leadgen/sourcing/contact_discovery.py)
# — company discovery and contact discovery remain completely separate
# concerns, this module only ever runs against an ALREADY-discovered
# company (name + domain already known).
#
# 2026-09-19 CHANGE: `actor_input` is now a caller-supplied TEMPLATE
# (campaign-derived filters — title/seniority/location/industry/etc.,
# translated by the caller from config/campaigns.yaml, NEVER hard-coded
# here) rather than a fixed `{"startUrls": [...]}` shape — the real
# pipelinelabs/leads-finder-with-emails-apollo-lusha-zoominfo Actor (see
# config/apify_actors.yaml) searches by structured filters
# (personTitleIncludes, companyIndustryIncludes, companyNameIncludes, ...),
# not by visiting a URL. `discover()` merges in ONLY the one company-
# scoping filter (`company_name_filter_key`, e.g. "companyNameIncludes")
# for the specific company being searched — every other filter comes from
# the template, unchanged.
#
# REAL CAPABILITY, CONFIRMED (2026-09-19, one real controlled call — see
# scripts/run_real_apify_pipelinelabs_leads_finder_test_20260919.py and
# tests/test_apify_contact_discovery.py's real fixture): this Actor
# genuinely returns firstName/lastName/title/email/phone/linkedinUrl
# together in one record — unlike the website-email-scraper Actors
# researched 2026-09-18 (which had no title field at all), a candidate
# from THIS Actor CAN carry a real, attributable job title, so it is NOT
# structurally blocked from the mandatory title gate the way the earlier,
# generic caveat described. The existing title/industry/geography/
# suppression/verification gates remain completely unmodified and
# authoritative regardless (this task's §4) — this module never marks its
# own result as verified (email_status fields like "deliverable"/
# "pattern_match" are NOT this project's VERIFIED state — see this task's
# §6 and leadgen/verification/*).

from __future__ import annotations

from typing import Protocol

from leadgen.common.provider_status import ProviderStatus
from leadgen.sourcing.contact_discovery import ContactCandidate, ContactDiscoveryResult


class ApifyRunner(Protocol):
    def run(self, actor_id: str, actor_input: dict, *, max_items: int, max_total_charge_usd: float): ...


def _resolve_path(item: dict, dotted_path: str):
    value = item
    for key in dotted_path.split("."):
        if not isinstance(value, dict):
            return None
        value = value.get(key)
    return value


def _classify_status(status_code: int) -> ProviderStatus:
    """Same convention as apify_company_discovery.py's identical helper -
    201 (not 200) is run-sync-get-dataset-items' documented success code."""
    if status_code == 201:
        return ProviderStatus.AVAILABLE
    if status_code == 401:
        return ProviderStatus.UNAUTHORIZED
    if status_code == 402:
        return ProviderStatus.QUOTA_EXHAUSTED
    if status_code == 429:
        return ProviderStatus.QUOTA_EXHAUSTED
    if status_code in (400, 404, 422):
        return ProviderStatus.INVALID_REQUEST
    if status_code == 408 or 500 <= status_code < 600:
        return ProviderStatus.UNAVAILABLE
    return ProviderStatus.UNAVAILABLE


class ApifyContactDiscoveryProvider:
    """ContactDiscoveryProvider (leadgen/sourcing/contact_discovery.py
    protocol) — a generic wrapper around ANY configured Apify Actor that
    searches for a contact at an already-known company. WIRED INTO the real
    production path (leadgen/sourcing/hunter_location_source.py's
    build_fallback_aware_industry_scoped_adapter(), 2026-09-19; see
    config/cost_policy.yaml — apify_contact_discovery is enabled, approved,
    cost_tier: free_budget, since 2026-09-20; paid_usage_authorized stays
    permanently false). This docstring previously said it was not wired in
    by default and stayed on cost_tier: paid — corrected 2026-09-07 once
    that was no longer accurate."""

    NAME = "apify_contact_discovery"

    def __init__(
        self, runner: ApifyRunner, *, actor_id: str, actor_input_template: dict, field_map: dict[str, str],
        company_name_filter_key: str | None = None,
        max_items: int = 5, max_total_charge_usd: float = 1.0,
    ):
        self.runner = runner
        self.actor_id = actor_id
        self.actor_input_template = actor_input_template
        self.field_map = field_map
        self.company_name_filter_key = company_name_filter_key
        self.max_items = max_items
        self.max_total_charge_usd = max_total_charge_usd
        # 2026-09-20 addition - see apify_company_discovery.py's identical
        # comment: lets the generic quota gate (leadgen/sourcing/
        # contact_discovery.py) check sufficiency for THIS call's actual
        # bounded cost against the tracked free-budget pool.
        self.required_quota_units = round(max_total_charge_usd * 100)

    def discover(self, company_name: str | None, company_domain: str) -> ContactDiscoveryResult:
        actor_input = dict(self.actor_input_template)
        if self.company_name_filter_key and company_name:
            actor_input[self.company_name_filter_key] = [company_name]

        try:
            result = self.runner.run(
                self.actor_id, actor_input, max_items=self.max_items,
                max_total_charge_usd=self.max_total_charge_usd,
            )
        except OSError:
            return ContactDiscoveryResult(status=ProviderStatus.UNAVAILABLE, candidates=[])

        status = _classify_status(result.status_code)
        if status != ProviderStatus.AVAILABLE:
            return ContactDiscoveryResult(status=status, candidates=[])

        items = result.items or []
        candidates: list[ContactCandidate] = []
        for item in items:
            if not isinstance(item, dict) or item.get("error"):
                continue  # a real, non-lead payload (e.g. a plan/access error row) - never fabricated

            email_key = self.field_map.get("email")
            email = _resolve_path(item, email_key) if email_key else None
            if not email:
                continue  # nothing usable - never fabricated

            first_name_key = self.field_map.get("first_name")
            last_name_key = self.field_map.get("last_name")
            title_key = self.field_map.get("job_title")

            candidates.append(ContactCandidate(
                company_domain=company_domain,
                company_name=company_name,
                first_name=(_resolve_path(item, first_name_key) if first_name_key else None) or None,
                last_name=(_resolve_path(item, last_name_key) if last_name_key else None) or None,
                # job_title comes straight from the Actor's own field when
                # present - never invented; a missing/empty title simply
                # cannot pass the existing mandatory title gate, exactly
                # as intended.
                job_title=(_resolve_path(item, title_key) if title_key else None) or None,
                source=self.NAME,
                source_url=None,
                email=email,
                # No verification fields - this email must flow through the
                # existing, unmodified verification chain (this task's §6).
                # In particular, an Actor-reported emailStatus of
                # "deliverable"/"pattern_match" is NEVER mapped to this
                # project's VERIFIED state here.
            ))

        return ContactDiscoveryResult(status=ProviderStatus.AVAILABLE, candidates=candidates)
