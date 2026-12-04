# Company-discovery FALLBACK adapter (2026-09-16 "genuinely solve the
# Hunter operational dependency" requirement) backed by the City of Los
# Angeles Office of Finance's "Listing of Active Businesses" open dataset —
# a real, official government business-license registry, published as open
# data on data.lacity.org (Socrata SODA API), Creative Commons CC0 (public
# domain). CONFIRMED real (2026-09-15/16 research, via the dataset's own
# metadata endpoint — https://data.lacity.org/api/views/6rrh-rzua.json):
#   - No API key, no login, no account/client-credentials of any kind
#     required for read access (Socrata's SODA API supports fully
#     anonymous GET requests; an optional `X-App-Token` header only raises
#     the rate limit ceiling — this project never signs up for one, since
#     doing so would violate the same "no client credentials" constraint
#     already applied to every other candidate public source).
#   - 633,782 rows, monthly updates, structured JSON via a documented,
#     stable, standard Socrata endpoint shape (`/resource/<4x4-id>.json`) —
#     not an invented/undocumented API.
#   - Confirmed real column schema (fetched from the dataset's own metadata,
#     not guessed): business_name, dba_name, street_address, city, zip_code,
#     naics, primary_naics_description, location_start_date,
#     location_end_date, location_account (a stable source-record
#     identifier), plus lat/long. **No website/domain/email/phone field
#     exists in this dataset at all** — see CompanyCandidate.domain's own
#     docstring (leadgen/sourcing/company_discovery.py) for how this
#     project now handles a source that supplies company IDENTITY but not
#     a domain, rather than rejecting it outright as an earlier pass here
#     did.
#
# INDUSTRY EVIDENCE — DELIBERATELY NARROW, ON PURPOSE: this dataset's NAICS
# codes are "self-reported" (the dataset's own column description) and, for
# most of this project's niche consumer-product ICP categories, the only
# applicable NAICS code is a broad catch-all — e.g. 339999 "All Other
# Miscellaneous Manufacturing" covers 56 unrelated sub-industries (Census
# Bureau NAICS index), including candles, but ALSO jewelry, brooms, buttons,
# and dozens of other unrelated goods. Stamping "Candles & Home Fragrance"
# as known_industry from that code would be a GUESS among 56 possibilities,
# not a fact — exactly what CompanyCandidate.industry's own docstring
# forbids ("never inferred/invented"). config/la_naics_industry_mapping.yaml
# therefore maps ONLY the two canonical industries this project targets
# that have a real, SPECIFIC, dedicated NAICS code (confirmed via the
# Census Bureau's own NAICS index descriptions, not guessed):
#   - "Toys & Games"  -> 339930 Doll, Toy, and Game Manufacturing
#   - "Stationery"    -> 322230 Stationery Product Manufacturing
# Every other canonical industry is deliberately left unmapped here — this
# is the SAME "no broad-parent substitution to make something return
# results" discipline already applied to Hunter's own taxonomy mapping (see
# Docs/sourcing/hunter_industry_mapping_audit.md).
#
# GEOGRAPHY IS NEVER HARD-CODED: `city` is caller-supplied (config/
# location_coverage.yaml, via the same LocationCoverage row every other
# real sourcing adapter in this project receives) — nothing about Los
# Angeles is written into this module's own code. (This specific dataset is
# itself scoped to City of Los Angeles business registrations only — a
# structural property of the source, not a hard-coded assumption here.)
#
# NO DOMAIN IS EVER FABRICATED: every CompanyCandidate this provider returns
# has domain=None. Nothing in this module ever invents a domain from a
# business name (CLAUDE.md §26) — that is left entirely to an explicit,
# evidence-backed DomainResolutionProvider (leadgen/sourcing/
# company_discovery.py), which does not yet have any real implementation
# (see that protocol's own docstring). A company from this source therefore
# cannot reach contact discovery until/unless one becomes available — see
# leadgen/sourcing/hunter_source_adapter.py HunterSourceAdapter.fetch()'s
# explicit no_domain_available handling.
#
# REAL CONFIRMATION CALL RESULT (2026-09-16): CONFIRMED WORKING. One real,
# controlled call (see scripts/
# run_real_la_open_data_company_discovery_test_20260916.py) — Toys & Games
# (NAICS 339930), Los Angeles, limit 5 — returned **HTTP 200, 5 real usable
# records** (tests/test_la_open_data_company_discovery.py's
# _REAL_ROWS_20260916 fixture is the exact captured response). B2B QUALITY,
# stated honestly: mixed but genuinely better-suited than OSM's real
# result — ZERO retail storefronts (unlike OSM's 5-for-5 retail shops),
# including one well-known, sizeable, real toy manufacturer ("JAZWARES,
# LLC"), alongside smaller/individual-registered businesses (one DBA'd
# under a person's own name — "JOUSEPH VARGAS" dba "J.Y.S.S 3D PRINTS" —
# plausibly a micro/home-based operation, real noise, not fabricated). As
# expected and confirmed: none of the 5 records included a website/domain.

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from leadgen.common.provider_status import ProviderStatus
from leadgen.sourcing.company_discovery import CompanyCandidate, CompanyDiscoveryResult

BASE_URL = "https://data.lacity.org/resource/6rrh-rzua.json"

# A tiny, deliberately conservative default — this is a fallback source
# used per unique canonical industry per location (same cadence as Hunter
# Discover/OSM Overpass), never a bulk export of the dataset's 633k+ rows.
DEFAULT_RESULT_LIMIT = 25


@dataclass(frozen=True)
class HttpResponse:
    status_code: int
    json_body: list[dict] | None


class SocrataTransport(Protocol):
    def request(self, params: dict[str, str]) -> HttpResponse: ...


class RequestsSocrataTransport:
    """The one real implementation — a plain, anonymous GET against
    Socrata's public SODA API. Used only by real integration/wiring code,
    never imported by tests (same convention as every other real
    *HttpTransport in this project)."""

    def __init__(self, timeout_seconds: float = 25.0):
        self.timeout_seconds = timeout_seconds

    def request(self, params: dict[str, str]) -> HttpResponse:
        import requests  # local import: keeps this the ONLY place in the
        # module that actually needs the real HTTP library.

        resp = requests.get(
            BASE_URL, params=params, timeout=self.timeout_seconds,
            headers={
                "User-Agent": "CustomPackagingLeadSourcing/1.0 (+internal B2B lead-sourcing tool, not a browser)",
                "Accept": "application/json",
            },
        )
        try:
            body = resp.json()
        except ValueError:
            body = None
        return HttpResponse(status_code=resp.status_code, json_body=body if isinstance(body, list) else None)


def _classify_status(status_code: int) -> ProviderStatus:
    """Conservative and explicit, same convention as every other real
    HTTP-backed provider in this project."""
    if status_code == 200:
        return ProviderStatus.AVAILABLE
    if status_code == 429:
        return ProviderStatus.QUOTA_EXHAUSTED
    if status_code in (400, 422):
        return ProviderStatus.INVALID_REQUEST
    if 500 <= status_code < 600:
        return ProviderStatus.UNAVAILABLE
    return ProviderStatus.UNAVAILABLE  # unrecognized -> conservative, retryable default


def _soql_quote(value: str) -> str:
    """Escapes a single SoQL string literal - doubling embedded single
    quotes, the documented SoQL escaping convention (never string-formatted
    into the query unescaped)."""
    return value.replace("'", "''")


def build_soql_params(*, city: str, naics_codes: list[str], limit: int = DEFAULT_RESULT_LIMIT) -> dict[str, str]:
    """Builds this exact search's SoQL `$where`/`$limit` params — one
    canonical industry's confirmed NAICS code(s), scoped to one city, only
    currently-active locations (location_end_date IS NULL - this dataset
    otherwise retains closed/historical registrations too), nothing
    hard-coded. Case-insensitive city match (`upper(city)=upper(...)`)
    since this project has not confirmed the dataset's own casing
    convention for the CITY column as a hard guarantee."""
    naics_list = ", ".join(f"'{_soql_quote(code)}'" for code in naics_codes)
    where = (
        f"upper(city) = upper('{_soql_quote(city)}') "
        f"AND naics in ({naics_list}) "
        "AND location_end_date IS NULL"
    )
    return {"$where": where, "$limit": str(limit)}


class LaOpenDataCompanyDiscoveryProvider:
    """CompanyDiscoveryProvider (leadgen/sourcing/company_discovery.py
    protocol) backed by the City of Los Angeles Office of Finance's public
    "Listing of Active Businesses" open dataset. See module docstring —
    NOT wired into any real pipeline run by default."""

    NAME = "la_open_data_company_discovery"

    def __init__(
        self, transport: SocrataTransport, *, city: str, naics_codes: list[str],
        known_industry: str | None = None, limit: int = DEFAULT_RESULT_LIMIT,
    ):
        self.transport = transport
        self.city = city
        self.naics_codes = naics_codes
        self.known_industry = known_industry
        self.limit = limit

    def discover(self) -> CompanyDiscoveryResult:
        params = build_soql_params(city=self.city, naics_codes=self.naics_codes, limit=self.limit)
        response = self.transport.request(params)
        status = _classify_status(response.status_code)
        if status != ProviderStatus.AVAILABLE:
            return CompanyDiscoveryResult(status=status, companies=[])

        rows = response.json_body or []

        companies: list[CompanyCandidate] = []
        for row in rows:
            # Prefer the DBA (public-facing) name when present - it is what
            # the business actually trades as; fall back to the legal name.
            name = (row.get("dba_name") or row.get("business_name") or "").strip()
            if not name:
                continue  # no usable identity - never fabricated
            companies.append(CompanyCandidate(
                domain=None,  # this dataset never supplies one - see module docstring
                name=name,
                source=self.NAME,
                source_record_id=row.get("location_account"),
                country="United States",
                industry=self.known_industry,
            ))

        return CompanyDiscoveryResult(status=ProviderStatus.AVAILABLE, companies=companies)
