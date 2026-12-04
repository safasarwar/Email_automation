# Company-discovery FALLBACK adapter (2026-09-17 "make Hunter a preferred,
# not required, company-discovery source" requirement) backed by the
# Overture Maps Foundation's public Places dataset — a real, official,
# freely-hosted cloud-native GeoParquet dataset, confirmed via:
#   - Overture Maps' entry in the AWS Registry of Open Data
#     (registry.opendata.aws/overture/): public S3 bucket
#     `s3://overturemaps-us-west-2/release/<release>/theme=places/type=place/`,
#     ANONYMOUS/UNSIGNED requests (no AWS account, no API key, no client
#     credentials of any kind — confirmed via AWS's own documentation of
#     this bucket and via a real, successful anonymous read this session).
#   - The official `overturemaps` PyPI package (OvertureMaps/overturemaps-py
#     on GitHub) — used here only for its small, PUBLIC
#     `get_latest_release()` helper (resolves the current release string
#     from Overture's own public STAC catalog, also unauthenticated). The
#     actual bounded read below uses `pyarrow.dataset`/`pyarrow.fs` directly
#     (the SAME underlying mechanism the official package itself uses) so
#     this adapter owns its own query/retry logic rather than depending on
#     that package's private (leading-underscore) internals — the same
#     "adapter owns its own HTTP details" convention as every other real
#     transport in this project (RequestsHttpTransport,
#     RequestsOverpassTransport, RequestsSocrataTransport).
#
# CONFIRMED REAL SCHEMA (via an actual small bounded read this session, not
# assumed from docs): the `place` type has `id` (a GERS identifier), `names`
# (struct, `.primary`), `categories` (struct, `.primary`/`.alternate`),
# `confidence` (float 0-1), `websites` (list[str]), `emails` (list[str]),
# `phones` (list[str]), `addresses` (list[struct]), `operating_status`,
# `sources` (list[struct] — cross-provider provenance), plus a newer
# `basic_category`/`taxonomy` pair. This adapter uses `categories.primary`
# (the detailed taxonomy) since that is what real, confirmed category
# values like `toy_store`/`e_cigarette_store`/`pet_store`/`gift_shop` (see
# config/overture_industry_mapping.yaml) are expressed in.
#
# BOUNDED QUERY, NEVER A GLOBAL DOWNLOAD: every real read filters on BOTH a
# caller-supplied bbox (geography — config/overture_geography_bbox.yaml, via
# the same LocationCoverage city every other real sourcing adapter in this
# project receives) AND a caller-supplied category list, pushed down at the
# Parquet-file level via pyarrow's own predicate pushdown (`pyarrow.compute`
# filter expressions on `ds.dataset(...).to_batches(filter=...)`) — never a
# whole-theme or whole-city unfiltered read. Nothing about Los Angeles or
# any category is hard-coded in this module's own code.
#
# REAL RELIABILITY FINDING (2026-09-17, from repeated real reads this
# session): a single blocking `dataset.to_table(filter=...)` call against
# this S3-backed dataset failed with a transient `OSError:
# NETWORK_CONNECTION` FOUR times in a row in this environment (both at
# city-scale and at a smaller ~2km bbox) — but the STREAMING read path
# (`dataset.to_batches(filter=..., use_threads=True, batch_readahead=16,
# fragment_readahead=4)`, iterated rather than materialized in one call)
# succeeded reliably at the same bbox/filter. This adapter therefore always
# reads via the streaming path, in addition to (not instead of) the bounded
# retry-with-backoff every other real HTTP-backed provider in this project
# already uses (CLAUDE.md §8) for the transient failures that can still
# occur.
#
# B2B QUALITY, CONFIRMED FROM REAL DATA (not assumed): unlike OSM Overpass's
# `shop=*` result (confirmed 2026-09-13 to be 5-for-5 consumer retail vape/
# smoke shops), a real, bounded, category-filtered Overture query for
# `e_cigarette_store` in central LA returned a genuine MIX — several
# consumer smoke shops, but also "LA WHOLESALE KINGS, INC." (an explicit
# wholesaler) with a real website. Real `toy_store` results included
# genuine importers/wholesalers ("Kinnex International Inc",
# "Starworld Toys") alongside smaller operations. This is PARTIALLY
# SUITABLE, not clearly suitable or clearly unsuitable — real B2B-relevant
# records exist, but conservative confidence/operating-status filtering
# (this module's `min_confidence`) is necessary, exactly per this task's
# §6/§16. A real, exact `website` field was also observed to sometimes
# point at an unrelated demo/placeholder domain (e.g. a large chain's
# result linking to a "*.pgsdemo.com" URL) — normalization/validation of
# the extracted domain remains essential, never trusted blindly.
#
# REAL FORMAL VALIDATION CALL RESULT (2026-09-17): CONFIRMED WORKING
# end-to-end through this exact module (see scripts/
# run_real_overture_places_company_discovery_test_20260917.py) — Toys &
# Games (toy_store), a small central-LA bbox, limit 5. Result: AVAILABLE,
# 5/5 usable companies, 2/5 with a real, normalized website/domain
# ("Starworld Toys" -> starworldtoys.com, "Kinnex International Inc" ->
# kinnex.com); the other 3 had no website field at all (never fabricated).
# See tests/test_overture_places_company_discovery.py's
# test_real_20260917_confirmation_call_parses_and_filters_correctly for the
# exact captured fixture. DECISION: config/cost_policy.yaml's
# overture_places_company_discovery entry STAYS enabled: false — real,
# working, and PARTIALLY SUITABLE, but activation remains a deliberate,
# separate human decision.

from __future__ import annotations

import re

from dataclasses import dataclass
from typing import Protocol

from leadgen.common.provider_status import ProviderStatus
from leadgen.normalization.normalize import normalize_domain
from leadgen.sourcing.company_discovery import CompanyCandidate, CompanyDiscoveryResult

# A tiny, deliberately conservative default — one bounded query per unique
# canonical industry per location (same cadence as every other
# company-discovery fallback source in this project), never a bulk scan.
DEFAULT_RESULT_LIMIT = 25

# Confirmed real (2026-09-17): confidences observed in actual LA results
# ranged from ~0.35 (a small/uncertain record) to ~0.99 (a large, well-known
# chain). 0.5 is a deliberately conservative middle threshold — it is
# source-QUALITY evidence only (per this task's §7), never treated as
# "verified"; the existing pipeline gates (industry/geography/title/
# suppression/verification) remain the sole authority on exportability.
DEFAULT_MIN_CONFIDENCE = 0.5


@dataclass(frozen=True)
class OverturePlaceRow:
    """The flat shape OverturePlacesTransport implementations return —
    already extracted from Overture's real nested Arrow schema
    (names.primary, categories.primary, etc.) so the provider's own parsing
    logic can be tested with plain dicts, no pyarrow/S3 dependency in
    tests."""

    gers_id: str | None
    name: str | None
    category: str | None
    confidence: float | None
    websites: list[str]
    operating_status: str | None


class OverturePlacesTransport(Protocol):
    def fetch_rows(
        self, *, bbox: tuple[float, float, float, float], categories: list[str], limit: int,
    ) -> list[OverturePlaceRow]: ...


def _category_struct_field(schema_names) -> str:
    """`categories` (releases up to 2026-10) or its replacement `taxonomy`
    (2026-10-21.0 onward) - both expose the detailed value as `.primary`."""
    names = set(schema_names)
    if "categories" in names:
        return "categories"
    if "taxonomy" in names:
        return "taxonomy"
    raise ValueError(f"Overture place schema has neither 'categories' nor 'taxonomy': {sorted(names)}")


class PyArrowOverturePlacesTransport:
    """The one real implementation — reads Overture's public S3 GeoParquet
    dataset anonymously via pyarrow, filtered server-side on bbox AND
    category. Used only by real integration/wiring code, never imported by
    tests (same convention as every other real transport in this
    project)."""

    def __init__(self, retry_config=None):
        from leadgen.campaigns.schema import RetryConfig

        self.retry_config = retry_config or RetryConfig(max_attempts=3, base_delay_seconds=1, max_delay_seconds=8)

    def fetch_rows(
        self, *, bbox: tuple[float, float, float, float], categories: list[str], limit: int,
    ) -> list[OverturePlaceRow]:
        import pyarrow.compute as pc
        import pyarrow.dataset as ds
        import pyarrow.fs as fs
        from overturemaps.core import get_latest_release

        from leadgen.common.retry import call_with_retry

        release = get_latest_release()
        path = f"overturemaps-us-west-2/release/{release}/theme=places/type=place/"
        # 2026-09-07 fix ("resolve the two remaining provider blockers"
        # task): pyarrow.fs.S3FileSystem's own documented defaults
        # (https://arrow.apache.org/docs/python/generated/pyarrow.fs.S3FileSystem.html)
        # leave connect_timeout/request_timeout unset, which the underlying
        # AWS SDK then defaults to a socket CONNECT timeout of ~1 second -
        # aggressive enough that a real but only moderately higher-latency
        # network path to this bucket's us-west-2 endpoint can genuinely
        # fail before a connection is even established, independent of
        # whether the rest of the internet is reachable (this is exactly
        # the real "AWS Error NETWORK_CONNECTION... network error when
        # sending http request" repeatedly observed against this ONE
        # endpoint while Hunter/Apify/OSM all succeeded in the same
        # session). Explicit, generous-but-still-bounded values here (never
        # unlimited) give a real connection genuinely more time to
        # complete; this is a documented constructor parameter, not a
        # guessed workaround, and the existing retry_config below still
        # applies on top of it for whatever transient failures remain.
        s3_filesystem = fs.S3FileSystem(
            anonymous=True, region="us-west-2", connect_timeout=10.0, request_timeout=30.0,
        )
        dataset = ds.dataset(path, filesystem=s3_filesystem)

        xmin, ymin, xmax, ymax = bbox
        bbox_filter = (
            (pc.field("bbox", "xmin") < xmax) & (pc.field("bbox", "xmax") > xmin)
            & (pc.field("bbox", "ymin") < ymax) & (pc.field("bbox", "ymax") > ymin)
        )
        # 2026-10-23 real schema change: release 2026-10-21.0 DROPPED the
        # `categories` struct; `taxonomy` (struct, `.primary`) now carries the
        # SAME detailed values (confirmed by a real bounded read: pet_store,
        # gift_shop, ...). Every query since had failed with "No match for
        # FieldRef.Nested(categories, primary)", silently removing Overture -
        # the ONLY configured company source for Vape & E-Cigarette, Candles,
        # Gifts, Pets and Toys. Pick whichever field the release has.
        category_field = _category_struct_field(dataset.schema.names)
        combined_filter = bbox_filter & pc.field(category_field, "primary").isin(categories)

        def _read() -> list[OverturePlaceRow]:
            # Streaming read (readahead-tuned), not a single blocking
            # to_table() call — see this module's header comment for the
            # real reliability finding behind this choice.
            batches = dataset.to_batches(
                filter=combined_filter, use_threads=True, batch_readahead=16, fragment_readahead=4,
            )
            rows: list[OverturePlaceRow] = []
            for batch in batches:
                if batch.num_rows == 0:
                    continue
                table_slice = batch.to_pylist()
                for record in table_slice:
                    names = record.get("names") or {}
                    cats = record.get(category_field) or {}
                    rows.append(OverturePlaceRow(
                        gers_id=record.get("id"),
                        name=names.get("primary"),
                        category=cats.get("primary"),
                        confidence=record.get("confidence"),
                        websites=list(record.get("websites") or []),
                        operating_status=record.get("operating_status"),
                    ))
                    if len(rows) >= limit:
                        return rows
            return rows

        return call_with_retry(
            _read, retry_config=self.retry_config,
            is_retryable=lambda exc: isinstance(exc, OSError),
        )


def _has_name_evidence(terms: list[str], name: str | None, domain: str | None) -> bool:
    """Word-boundary, case-insensitive (the project's one shared matcher):
    the place's own name, or its website domain with separators treated as
    word breaks, names one of `terms`. An empty `terms` list never matches
    (fail closed)."""
    from leadgen.common.text_matching import any_keyword_matches

    if not terms:
        return False
    haystacks = [name] if name else []
    if domain:
        haystacks.append(re.sub(r"[.\-_]+", " ", domain))
    return any(any_keyword_matches(terms, h) for h in haystacks)


class OverturePlacesCompanyDiscoveryProvider:
    """CompanyDiscoveryProvider (leadgen/sourcing/company_discovery.py
    protocol) backed by Overture Maps' Places dataset. See module docstring
    — NOT wired into any real pipeline run by default."""

    NAME = "overture_places_company_discovery"

    def __init__(
        self, transport: OverturePlacesTransport, *, bbox: tuple[float, float, float, float],
        categories: list[str], known_industry: str | None = None, country: str | None = None,
        min_confidence: float = DEFAULT_MIN_CONFIDENCE, limit: int = DEFAULT_RESULT_LIMIT,
        name_evidence_terms: list[str] | None = None,
    ):
        self.name_evidence_terms = list(name_evidence_terms) if name_evidence_terms is not None else None
        self.transport = transport
        self.bbox = bbox
        self.categories = categories
        self.known_industry = known_industry
        self.country = country
        self.min_confidence = min_confidence
        self.limit = limit

    def discover(self) -> CompanyDiscoveryResult:
        try:
            rows = self.transport.fetch_rows(bbox=self.bbox, categories=self.categories, limit=self.limit)
        except OSError:
            # Retries (PyArrowOverturePlacesTransport) already exhausted -
            # a genuine, real transient failure, never fabricated success.
            return CompanyDiscoveryResult(status=ProviderStatus.UNAVAILABLE, companies=[])

        companies: list[CompanyCandidate] = []
        for row in rows:
            if not row.name:
                continue  # no usable identity - never fabricated
            if row.operating_status and row.operating_status != "open":
                continue  # confirmed closed/temporarily closed - not a live prospect
            if row.confidence is not None and row.confidence < self.min_confidence:
                continue  # below this project's conservative source-quality floor (§7 - not "verified")

            domain = None
            for candidate_url in row.websites:
                domain = normalize_domain(candidate_url)
                if domain:
                    break  # first usable website wins - never merges/guesses across multiple

            if self.name_evidence_terms is not None and not _has_name_evidence(
                self.name_evidence_terms, row.name, domain,
            ):
                continue  # mixed category (e.g. a cigar shop under smoke_and_vape_store) - never stamped

            companies.append(CompanyCandidate(
                domain=domain,  # None is a legitimate, expected outcome - see CompanyCandidate's own docstring
                name=row.name,
                source=self.NAME,
                source_record_id=row.gers_id,
                country=self.country,
                industry=self.known_industry,
            ))

        return CompanyDiscoveryResult(status=ProviderStatus.AVAILABLE, companies=companies)
