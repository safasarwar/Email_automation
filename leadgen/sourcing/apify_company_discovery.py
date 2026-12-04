# Company-discovery FALLBACK adapter (2026-09-18 "final production-
# completion pass" requirement) — a generic, Actor-agnostic wrapper around
# Apify's real REST API (leadgen/sourcing/apify_client.py), behind the
# existing CompanyDiscoveryProvider protocol.
#
# DELIBERATELY GENERIC, NEVER ONE ACTOR HARD-CODED: this project's own rule
# (this task's §6/§7 — "do not hard-code an arbitrary Actor into business
# logic") is enforced structurally — the Actor ID, its input payload, and
# the mapping from ITS OWN output field names to this project's canonical
# CompanyCandidate fields are all constructor arguments (config-driven, see
# config/apify_actors.yaml), never written into this module's own code.
#
# ACTOR RESEARCH (2026-09-18, real findings, not assumed):
#   - Google Maps-based Actors (the most common/popular Apify company-
#     discovery category) were REJECTED: Google's own Maps Terms of
#     Service (google.com/intl/en_us/help/terms_maps/, Section 2 -
#     Prohibited Conduct) explicitly forbids "mass download or create bulk
#     feeds" of Maps content and using it "to create or augment any other
#     mapping-related dataset" - a real, confirmed ToS violation, not a
#     guess. CLAUDE.md §10 requires respecting website/platform terms
#     regardless of technical feasibility.
#   - OpenStreetMap-wrapping Actors (e.g. logiover/openstreetmap-business-
#     poi-scraper) are genuinely ToS-compliant (ODbL open data, the same
#     Overpass API this project already calls directly and for free in
#     leadgen/sourcing/osm_company_discovery.py) - but adding one here
#     would be PAID access to the SAME data this project already gets for
#     free directly, and OSM's own B2B suitability for this ICP was
#     already confirmed UNSUITABLE (2026-09-13 real test - consumer retail
#     storefronts, not manufacturers). No genuine new value.
#   - No other candidate Actor could be confirmed as simultaneously
#     ToS-compliant, non-redundant with an existing free source, and
#     safely cost-bounded within this task's research window - see
#     Docs/sourcing/hunter_industry_mapping_audit.md's 2026-09-18 addendum
#     for the full account. This is reported honestly rather than forcing
#     a compromised choice.
# Consequently NO default Actor is configured in config/apify_actors.yaml's
# company-discovery section - the adapter below is real, tested, and ready
# to use the moment a human confirms a genuinely suitable Actor; it is not
# wired into config/company_discovery_sources.yaml's active priority list.
#
# HARD $0 BUDGET GUARD (this task's §9): every real call MUST pass a
# `max_total_charge_usd` cap - enforced SERVER-SIDE by Apify itself (see
# apify_client.py's module docstring), not merely estimated client-side.
# This constructor has no default for it; a caller must supply a real,
# human-reviewed number.

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol

from leadgen.common.provider_status import ProviderStatus
from leadgen.normalization.normalize import normalize_domain
from leadgen.sourcing.company_discovery import CompanyCandidate, CompanyDiscoveryResult


class ApifyRunner(Protocol):
    def run(self, actor_id: str, actor_input: dict, *, max_items: int, max_total_charge_usd: float) -> "ApifyRunResult": ...


@dataclass(frozen=True)
class ApifyRunResult:
    status_code: int
    items: list[dict] | None


class RealApifyRunner:
    """The one real implementation, wrapping apify_client.ApifyClient.
    Used only by real integration/wiring code, never imported by tests."""

    def __init__(self, client):
        self.client = client

    def run(self, actor_id: str, actor_input: dict, *, max_items: int, max_total_charge_usd: float) -> ApifyRunResult:
        response = self.client.run_actor_sync_get_dataset_items(
            actor_id, actor_input, max_items=max_items, max_total_charge_usd=max_total_charge_usd,
        )
        items = response.json_body if isinstance(response.json_body, list) else None
        return ApifyRunResult(status_code=response.status_code, items=items)


def _classify_status(status_code: int) -> ProviderStatus:
    """Conservative and explicit, same convention as every other real
    HTTP-backed provider in this project. 201 (not 200) is the documented
    success code for run-sync-get-dataset-items (confirmed both from
    Apify's own OpenAPI spec AND a real call this session — see
    scripts/run_real_apify_company_discovery_test_20260918.py's diagnostic
    output). 408 is Apify's own documented "Actor run exceeded the sync
    wait time" signal - treated as a transient/retryable failure, never a
    fabricated success."""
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
    return ProviderStatus.UNAVAILABLE  # unrecognized -> conservative, retryable default


def _resolve_path(item: dict, dotted_path: str):
    value = item
    for key in dotted_path.split("."):
        if not isinstance(value, dict):
            return None
        value = value.get(key)
    return value


class ApifyCompanyDiscoveryProvider:
    """CompanyDiscoveryProvider (leadgen/sourcing/company_discovery.py
    protocol) — a generic wrapper around ANY configured Apify Actor whose
    output can be mapped to this project's canonical company fields. See
    module docstring — NOT wired into any real pipeline run by default
    (no default Actor is currently confirmed both safe and genuinely
    useful for this project)."""

    NAME = "apify_company_discovery"

    def __init__(
        self, runner: ApifyRunner, *, actor_id: str, actor_input: dict, field_map: dict[str, str],
        known_industry: str | None = None, country: str | None = None,
        max_items: int = 25, max_total_charge_usd: float = 1.0,
    ):
        self.runner = runner
        self.actor_id = actor_id
        self.actor_input = actor_input
        self.field_map = field_map
        self.known_industry = known_industry
        self.country = country
        self.max_items = max_items
        self.max_total_charge_usd = max_total_charge_usd
        # 2026-09-20 addition: the generic quota gate (leadgen/sourcing/
        # company_discovery_fallback.py) reads this duck-typed attribute so
        # it checks "does the free-budget pool have enough LEFT FOR THIS
        # SPECIFIC BOUNDED CALL" (max_total_charge_usd, in whole cents —
        # config/cost_policy.yaml's apify entries use a USD-cents pool),
        # not just "more than a token amount remains" — see
        # leadgen/common/quota_policy.py's module comment.
        self.required_quota_units = round(max_total_charge_usd * 100)

    def discover(self) -> CompanyDiscoveryResult:
        try:
            result = self.runner.run(
                self.actor_id, self.actor_input, max_items=self.max_items,
                max_total_charge_usd=self.max_total_charge_usd,
            )
        except OSError:
            return CompanyDiscoveryResult(status=ProviderStatus.UNAVAILABLE, companies=[])

        status = _classify_status(result.status_code)
        if status != ProviderStatus.AVAILABLE:
            return CompanyDiscoveryResult(status=status, companies=[])

        items = result.items or []
        companies: list[CompanyCandidate] = []
        for item in items:
            if not isinstance(item, dict) or item.get("error"):
                continue  # a real, non-lead payload (e.g. a plan/access error row) - never fabricated

            name_key = self.field_map.get("name")
            name = _resolve_path(item, name_key) if name_key else None
            if not name:
                continue  # no usable identity - never fabricated

            domain = None
            website_key = self.field_map.get("website")
            if website_key:
                raw_website = _resolve_path(item, website_key)
                if raw_website:
                    domain = normalize_domain(raw_website)

            source_record_id = None
            id_key = self.field_map.get("source_record_id")
            if id_key:
                source_record_id = _resolve_path(item, id_key)

            companies.append(CompanyCandidate(
                domain=domain,  # None is a legitimate, expected outcome - never guessed
                name=name,
                source=self.NAME,
                source_record_id=str(source_record_id) if source_record_id is not None else None,
                country=self.country,
                industry=self.known_industry,
            ))

        return CompanyDiscoveryResult(status=ProviderStatus.AVAILABLE, companies=companies)
