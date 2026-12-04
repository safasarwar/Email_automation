# Company-discovery FALLBACK adapter (2026-09-11 "company discovery must
# become provider-independent" requirement) backed by OpenStreetMap's public
# Overpass API — a genuinely free, no-API-key, no-credit-card, read-only
# public service (confirmed via OSM's own API usage policy,
# operations.osmfoundation.org/policies/api/), used ONLY when Hunter
# (leadgen/sourcing/providers.py HunterDiscoverProvider) has no confirmed
# taxonomy mapping for a canonical industry, or is itself unavailable/
# exhausted/returns zero usable results for one it does map — never a
# replacement for Hunter, never tried first (see
# leadgen/sourcing/company_discovery_fallback.py FallbackCompanyDiscoveryProvider,
# which composes this behind Hunter in that exact priority order).
#
# WHY OVERPASS, SPECIFICALLY: researched 2026-09-11 against the two obvious
# commercial alternatives, both rejected on this project's permanent $0/
# no-card policy (CLAUDE.md §12B) exactly as Abstract/MailVeri's OWN
# candidacy was screened earlier in this project:
#   - Yelp Fusion API: free tier discontinued, converted to paid-only
#     pricing (confirmed via Yelp's own current terms/pricing pages).
#   - Google Places API: requires billing to be ENABLED on the account even
#     to use its free monthly allowance (confirmed via Google's own current
#     pricing documentation) - "billing enabled" is exactly the
#     "requires a credit card" disqualifier this project has applied to
#     every other candidate provider.
# The public Overpass API requires neither. Its data (OpenStreetMap,
# ODbL-licensed) is used here only to identify candidate companies
# (name + location + a public website, if tagged) for OUR OWN internal lead
# records — not republished as a map/dataset to any third party.
#
# IMPORTANT BUSINESS-FIT CAVEAT (see config/osm_industry_mapping.yaml's
# header comment for the full discussion): OSM `shop=*` data represents
# local RETAIL STOREFRONTS, not necessarily the brand/manufacturer/
# wholesaler that actually buys custom packaging (which is what Hunter's own
# manufacturing-oriented taxonomy targets). This is a genuine, non-obvious
# data-quality tradeoff — NOT a technical defect — and is exactly why
# config/cost_policy.yaml's osm_overpass_company_discovery entry ships
# DISABLED: enabling it is a deliberate, separate human decision that
# accepts this tradeoff for the specific industries where no better source
# exists, never something this code decides on its own.
#
# GEOGRAPHY IS NEVER HARD-CODED: the Overpass QL query is built entirely
# from the caller-supplied city/country (config/location_coverage.yaml,
# via the same LocationCoverage row every other real sourcing adapter in
# this project already receives) — nothing about Los Angeles or California
# is written into this module's own code.
#
# REAL CONFIRMATION CALL #1 RESULT (2026-09-12): CONFIRMED NON-FUNCTIONAL AS
# THEN IMPLEMENTED. One real, controlled call was made (see
# scripts/run_real_osm_company_discovery_test_20260912.py) — canonical
# industry "Vape & E-Cigarette" (shop=e-cigarette), Los Angeles, limit 10 —
# against the query/request shape as it existed at the time. The real
# response was **HTTP 406 ("Not Acceptable")**, not the expected HTTP 200
# with a JSON `elements` array. No companies were returned; the adapter's
# own _classify_status() has no explicit branch for 406, so it fell through
# to the conservative default (UNAVAILABLE) — handled safely, never guessed
# as success.
#
# DIAGNOSIS (2026-09-13, via research — not guessed): overpass-api.de's
# PRIMARY server has added anti-scraper request-shape filtering that
# specifically rejects requests carrying `requests`' own generic default
# User-Agent ("python-requests/2.x") or no User-Agent at all — confirmed via
# multiple independent real-world reports of this EXACT HTTP 406 against
# this EXACT host (an OSM community forum thread describing the same
# symptom and documented remedy, and a GitHub Overpass-API issue reporting
# the identical failure). The documented fix is a descriptive, static
# (never rotated, never impersonating a browser) `User-Agent` header — see
# `RequestsOverpassTransport` below, now sending exactly that. The request
# BODY/encoding (`data={"data": query}`, Overpass's own documented `data=`
# URL-encoded-form convention) was already correct and remains unchanged —
# only the missing header was the identified defect. Switching to a
# different Overpass mirror/host was considered and deliberately NOT done —
# that would be a bigger, separate decision (a new third-party endpoint
# trust call), out of scope for "fix only the identified defect, keep the
# current adapter architecture."
#
# REAL CONFIRMATION CALL #2 RESULT (2026-09-13, after the User-Agent fix):
# TECHNICALLY FIXED — HTTP 200, the documented success response (see
# scripts/run_real_osm_company_discovery_test_20260913.py). Same scope as
# call #1 (Vape & E-Cigarette, Los Angeles, limit 10): 10 raw OSM elements,
# 5 with a usable (tag-supplied) website, parsed correctly into
# CompanyCandidate objects with no crash and no fabricated data.
#
# B2B SUITABILITY FINDING FROM THE REAL DATA: **UNSUITABLE** for this
# project's actual ICP (companies that BUY custom packaging — brands/
# manufacturers/wholesalers — per CLAUDE.md/config/campaigns.yaml). The 5
# real, named businesses returned were: "Vaper Venue", "Skye's The Limit
# Vapor Shop", "Chill N Vape Lounge", "Dab Nation", "1321 Venice - Elevated
# Smoking Essentials" — every one reads as a local, consumer-facing RETAIL
# vape/smoke shop, not a vape/e-liquid product manufacturer or brand that
# would need custom packaging for its own product line. This is exactly the
# retail-vs-manufacturer tradeoff config/osm_industry_mapping.yaml's header
# comment warned about, now confirmed with real data rather than
# speculation. The industry TAG mapping itself is technically correct
# (these genuinely are "Vape & E-Cigarette" businesses) — the problem is
# business-model fit, not a data error.
#
# This finding is confirmed for `shop=e-cigarette` specifically (the one
# industry this task's real test scope permitted). It was NOT re-tested for
# the other 6 OSM-mapped industries (candles, pet, toys, gifts, stationery,
# cannabis) — but since all 7 use OSM's SAME `shop=*` retail-storefront
# tagging convention, the same concern very plausibly generalizes; this is
# a reasoned inference, not a second confirmed test, and is reported as
# such (see Docs/sourcing/hunter_industry_mapping_audit.md's 2026-09-13
# addendum).
#
# DECISION: config/cost_policy.yaml's osm_overpass_company_discovery entry
# STAYS enabled: false — not because the adapter is broken (it now isn't),
# but because the real data does not support using it as a production
# company-discovery source for this project's B2B packaging-manufacturer
# ICP. Activating it for a specific industry despite this finding (e.g. if
# the client decides retail vape/smoke shops with private-label lines are
# acceptable prospects) remains a deliberate, separate human decision this
# code does not make for itself.
#
# Every company this provider returns REQUIRES a real, tag-supplied website
# (normalized to a bare domain via leadgen.normalization.normalize.
# normalize_domain) — an OSM element with no website tag is silently
# excluded, never fabricated a domain, because leadgen.sourcing.
# company_discovery.CompanyCandidate.domain is required and downstream
# contact discovery (Hunter Domain Search / the scraper fallback) has
# nothing to search against without one.

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from leadgen.common.provider_status import ProviderStatus
from leadgen.normalization.normalize import normalize_domain
from leadgen.sourcing.company_discovery import CompanyCandidate, CompanyDiscoveryResult

BASE_URL = "https://overpass-api.de/api/interpreter"

# Overpass's own public instance is a shared, best-effort service intended
# for "moderate" query volumes (OSM's own usage-policy wording) - this
# default keeps every real query this project could ever issue small and
# infrequent (one query per canonical industry per location, capped result
# count via Overpass's own `out center N;` clause, same "cap the results,
# not just hope the source returns few" discipline as the real Hunter smoke
# tests' script-local _CappedDiscoveryProvider).
DEFAULT_RESULT_LIMIT = 25


@dataclass(frozen=True)
class HttpResponse:
    status_code: int
    json_body: dict | None


class OverpassTransport(Protocol):
    def request(self, query: str) -> HttpResponse: ...


# 2026-09-13 real-406 diagnosis (see this module's header comment for the
# full evidence): overpass-api.de's PRIMARY server added anti-scraper
# request-shape filtering that specifically rejects requests carrying no
# User-Agent header or `requests`' own generic default
# ("python-requests/2.x") - confirmed via multiple independent real-world
# reports of the exact same HTTP 406 against this exact host (OSM community
# forum threads and a GitHub Overpass-API issue - see the module docstring's
# citation). The documented remedy is a descriptive, static (never rotated,
# never impersonating a browser) User-Agent - NOT a different endpoint/
# mirror (switching hosts would be a bigger, separate decision - out of
# scope for "fix only that defect, keep the current adapter architecture").
# The request BODY/encoding (`data={"data": query}`, i.e. Overpass's own
# documented `data=` URL-encoded-form convention) was already correct and is
# UNCHANGED here - only the missing header was the defect.
_USER_AGENT = "CustomPackagingLeadSourcing/1.0 (+internal B2B lead-sourcing tool, not a browser)"


class RequestsOverpassTransport:
    """The one real implementation — POSTs the Overpass QL query body via
    `requests`. Used only by real integration/wiring code, never imported
    by tests (same convention as every other real *HttpTransport in this
    project)."""

    def __init__(self, timeout_seconds: float = 25.0):
        self.timeout_seconds = timeout_seconds

    def request(self, query: str) -> HttpResponse:
        import requests  # local import: keeps this the ONLY place in the
        # module that actually needs the real HTTP library.

        resp = requests.post(
            BASE_URL, data={"data": query}, timeout=self.timeout_seconds,
            headers={"User-Agent": _USER_AGENT, "Accept": "*/*"},
        )
        try:
            body = resp.json()
        except ValueError:
            body = None
        return HttpResponse(status_code=resp.status_code, json_body=body)


def _classify_status(status_code: int) -> ProviderStatus:
    """Conservative and explicit, same convention as every other real
    HTTP-backed provider in this project."""
    if status_code == 200:
        return ProviderStatus.AVAILABLE
    if status_code == 429:
        return ProviderStatus.QUOTA_EXHAUSTED  # Overpass's own rate-limit signal
    if status_code in (400, 422):
        return ProviderStatus.INVALID_REQUEST
    if 500 <= status_code < 600:
        return ProviderStatus.UNAVAILABLE
    return ProviderStatus.UNAVAILABLE  # unrecognized -> conservative, retryable default


def build_overpass_query(*, city: str, shop_tags: list[str], limit: int = DEFAULT_RESULT_LIMIT) -> str:
    """Builds the Overpass QL query for this exact search — one canonical
    industry's confirmed OSM shop tag value(s), scoped to one city, nothing
    hard-coded. `admin_level` 7|8 covers US city-level administrative
    boundaries (confirmed via OSM's own admin_level documentation for the
    United States) - a real confirmation call may reveal a different level
    is needed for a specific city; this is exactly the kind of detail the
    still-pending real confirmation test (see module docstring) exists to
    verify, not something invented as certain here."""
    shop_filter = "".join(f'["shop"="{tag}"]' for tag in shop_tags[:1])  # one tag per query - see docstring below
    # NOTE: only the FIRST tag value is queried per call, deliberately -
    # Overpass QL's OR-across-values syntax is more complex (regex tag
    # matching) and not worth the added complexity for a still-unconfirmed,
    # disabled-by-default fallback; config/osm_industry_mapping.yaml's
    # entries with multiple values (none currently shipped) would need a
    # human to decide how to combine them for a real query before this is
    # ever enabled.
    return (
        "[out:json][timeout:25];\n"
        f'area["name"="{city}"]["admin_level"~"7|8"]->.searchArea;\n'
        "(\n"
        f"  node{shop_filter}(area.searchArea);\n"
        f"  way{shop_filter}(area.searchArea);\n"
        ");\n"
        f"out center {limit};"
    )


def _extract_domain(tags: dict) -> str | None:
    raw = tags.get("website") or tags.get("contact:website")
    return normalize_domain(raw) if raw else None


class OsmOverpassCompanyDiscoveryProvider:
    """CompanyDiscoveryProvider (leadgen/sourcing/company_discovery.py
    protocol) backed by OpenStreetMap's Overpass API. See module docstring
    — NOT wired into any real pipeline run by default, and UNCONFIRMED
    against a real response."""

    NAME = "osm_overpass_company_discovery"

    def __init__(
        self, transport: OverpassTransport, *, city: str, country: str, shop_tags: list[str],
        known_industry: str | None = None, limit: int = DEFAULT_RESULT_LIMIT,
    ):
        self.transport = transport
        self.city = city
        self.country = country
        self.shop_tags = shop_tags
        self.known_industry = known_industry
        self.limit = limit

    def discover(self) -> CompanyDiscoveryResult:
        query = build_overpass_query(city=self.city, shop_tags=self.shop_tags, limit=self.limit)
        response = self.transport.request(query)
        status = _classify_status(response.status_code)
        if status != ProviderStatus.AVAILABLE:
            return CompanyDiscoveryResult(status=status, companies=[])

        body = response.json_body or {}
        elements = body.get("elements") or []

        companies: list[CompanyCandidate] = []
        for element in elements:
            tags = element.get("tags") or {}
            domain = _extract_domain(tags)
            name = tags.get("name")
            if not domain or not name:
                # No usable website tag, or no name - not a usable company
                # candidate; never fabricated. Downstream contact discovery
                # has nothing to search against without a real domain.
                continue
            companies.append(CompanyCandidate(
                domain=domain, name=name, source=self.NAME,
                country=self.country, industry=self.known_industry,
            ))

        return CompanyDiscoveryResult(status=ProviderStatus.AVAILABLE, companies=companies)
