# Geographic SOURCING coverage tracking (2026-09-02). Answers "where has
# sourcing already looked", nothing about "which entities we already
# know" — that remains entirely leadgen/dedup/*.py and leadgen/storage's
# canonical `leads` table's job, reused completely unchanged. Coverage and
# deduplication are related but DISTINCT concepts (per the client's
# explicit instruction) and are never collapsed into one field:
#
#   - COVERAGE (this module) = have we already run sourcing for this
#     city/area? A company discovered there is processed through the
#     existing pipeline exactly like any other lead — pre-enrichment
#     dedup, eligibility, enrichment, post-enrichment dedup, verification,
#     routing all apply completely unchanged. If the same company is
#     somehow encountered again from a LATER city/area's sourcing pass
#     (e.g. a business with multiple locations), the existing dedup rules
#     (CLAUDE.md §12) and the existing provider_cache (permanent, keyed by
#     domain) already prevent a duplicate canonical lead AND a duplicate
#     Hunter credit spend — nothing new is needed here for that.
#   - DEDUPLICATION (leadgen/dedup/*.py, unchanged) = is this the same
#     person/company we already have a canonical record for?
#
# Client-confirmed strategy: USA -> one active state at a time -> its
# cities/areas processed sequentially -> state marked completed once
# exhausted -> next configured state becomes eligible. This module is
# deliberately the ONLY place that business logic lives — config parsing
# stays in leadgen/campaigns/loader.py, plain CRUD stays in
# leadgen/storage/repository.py, same layering as every other concern in
# this project.
#
# CRITICAL: this module never invents a location. config/location_coverage.yaml
# is the sole source of which states/cities exist to be processed; an
# unconfigured starting_state or empty states list is a configuration
# error (LocationCoverageConfigError), never guessed. "Completed" means
# only "sourcing has run once for this location" — never a claim that
# every business there has been found (CLAUDE.md: no invented exhaustive
# city/business list).

from __future__ import annotations

import sqlite3

from leadgen.campaigns.schema import LocationCoverageConfig
from leadgen.common.ids import now_iso
from leadgen.storage import repository
from leadgen.storage.models import LocationCoverage

# Terminal statuses: a location/state in one of these is not reconsidered
# by select_next_sourcing_location() on its own — only an explicit call
# (e.g. a human resetting a 'blocked' entry) changes that.
_TERMINAL_STATUSES = frozenset({"completed", "blocked"})
# Not-yet-started statuses: eligible to be picked up as the "next" one.
_PENDING_STATUSES = frozenset({"queued", "not_started"})


class LocationCoverageConfigError(Exception):
    """Raised when config/location_coverage.yaml cannot answer "where
    should sourcing start/continue" — e.g. no starting_state configured,
    or it doesn't match any configured state. Never guessed/defaulted;
    CLAUDE.md: "when a requirement is unclear, STOP and ask rather than
    inventing business logic." """


def _validate_config(config: LocationCoverageConfig) -> None:
    if not config.country:
        raise LocationCoverageConfigError(
            "config/location_coverage.yaml has no country configured"
        )
    if not config.states:
        raise LocationCoverageConfigError(
            "config/location_coverage.yaml has no states configured — add at least one "
            "state (and its city/area queue) before sourcing can select a location"
        )
    if not config.starting_state:
        raise LocationCoverageConfigError(
            "config/location_coverage.yaml has no starting_state configured — set one "
            "explicitly; it is never guessed"
        )
    known_states = {s.state for s in config.states}
    if config.starting_state not in known_states:
        raise LocationCoverageConfigError(
            f"configured starting_state {config.starting_state!r} does not match any "
            f"state in config/location_coverage.yaml's states list ({sorted(known_states)})"
        )


def _ensure_a_state_is_active(conn: sqlite3.Connection, config: LocationCoverageConfig) -> None:
    """Activates the configured starting_state ONLY on a genuinely fresh
    start (nothing currently active, and the starting state itself has
    never been touched) — never overrides an already-active or
    already-completed/blocked state."""
    if repository.get_active_state(conn, config.country) is not None:
        return

    starting = repository.get_state_coverage(conn, config.country, config.starting_state)
    if starting is None or starting.coverage_status in _TERMINAL_STATUSES:
        return  # already resolved (or a defensive no-op if sync somehow hasn't run)

    starting.coverage_status = "in_progress"
    starting.first_processed_at = starting.first_processed_at or now_iso()
    starting.last_processed_at = now_iso()
    repository.update_location_coverage(conn, starting)


def _activate_next_state(conn: sqlite3.Connection, config: LocationCoverageConfig, *, after_state: str) -> None:
    """Advances to the next configured state (in config.states' own
    order) after `after_state`, skipping over any already terminal
    (completed/blocked) one. Activates the first eligible state found; if
    none remain, leaves nothing active — the sequence is exhausted."""
    state_names = [s.state for s in config.states]
    try:
        start_index = state_names.index(after_state)
    except ValueError:
        return

    for candidate_name in state_names[start_index + 1:]:
        candidate = repository.get_state_coverage(conn, config.country, candidate_name)
        if candidate is None or candidate.coverage_status in _TERMINAL_STATUSES:
            continue
        candidate.coverage_status = "in_progress"
        candidate.first_processed_at = candidate.first_processed_at or now_iso()
        candidate.last_processed_at = now_iso()
        repository.update_location_coverage(conn, candidate)
        return


def select_next_sourcing_location(
    conn: sqlite3.Connection, config: LocationCoverageConfig
) -> LocationCoverage | None:
    """The core sourcing-selection decision: which ONE city/area should be
    sourced next, right now. Only the currently-active state's cities are
    ever considered — a different state never becomes eligible mid-cycle
    just because it happens to have pending cities too.

    Idempotent/resumable: prefers re-selecting an already-'in_progress'
    city (e.g. a prior run was interrupted before marking it complete)
    over starting a fresh 'queued' one, so nothing is silently skipped.

    Returns None when every configured state is completed/blocked — a
    legitimate "there is currently nothing left to source" outcome, not
    an error (CLAUDE.md: never invent more work than what's configured).

    Raises LocationCoverageConfigError if the config itself cannot answer
    "where to start" (see _validate_config) — this check runs BEFORE any
    database write, so a bad config never partially seeds coverage state."""
    _validate_config(config)
    repository.sync_location_coverage(conn, config)
    _ensure_a_state_is_active(conn, config)

    while True:
        active_state = repository.get_active_state(conn, config.country)
        if active_state is None:
            return None  # every configured state is completed/blocked

        cities = repository.list_location_coverage_for_state(conn, config.country, active_state.state)

        resumable = [c for c in cities if c.coverage_status == "in_progress"]
        if resumable:
            return resumable[0]

        pending = [c for c in cities if c.coverage_status in _PENDING_STATUSES]
        if pending:
            chosen = min(pending, key=lambda c: c.sequence_index)
            chosen.coverage_status = "in_progress"
            chosen.first_processed_at = chosen.first_processed_at or now_iso()
            chosen.last_processed_at = now_iso()
            repository.update_location_coverage(conn, chosen)
            return chosen

        # Every city in the active state is terminal -> the state itself
        # is done being worked (not necessarily every city "completed" —
        # some may be "blocked"; that's fine, see module docstring).
        active_state.coverage_status = "completed"
        active_state.last_processed_at = now_iso()
        repository.update_location_coverage(conn, active_state)
        _activate_next_state(conn, config, after_state=active_state.state)
        # Loop again: either a new state is now active, or none is (the
        # next get_active_state() call above returns None and this exits).


def record_location_coverage_stats(
    conn: sqlite3.Connection,
    location: LocationCoverage,
    *,
    businesses_discovered: int = 0,
    canonical_leads_created: int = 0,
    duplicates: int = 0,
    suppressed: int = 0,
    unmatched: int = 0,
    exportable: int = 0,
    run_id: str | None = None,
) -> LocationCoverage:
    """Accumulates (never overwrites) — a location may legitimately be
    processed across more than one run (e.g. resumed after an
    interruption, or genuinely re-run), so each call ADDS to the running
    totals rather than replacing them. These counts describe SOURCING
    OUTCOMES observed for leads discovered at this location (typically
    read straight off a completed leadgen.observability.run_log.RunCounters
    / Run.counts for the pipeline run that processed them) — this module
    never recomputes them independently, and never creates or touches a
    canonical lead record itself."""
    location.businesses_discovered += businesses_discovered
    location.canonical_leads_created += canonical_leads_created
    location.duplicates += duplicates
    location.suppressed += suppressed
    location.unmatched += unmatched
    location.exportable += exportable
    location.last_processed_at = now_iso()
    if run_id:
        location.last_run_id = run_id
    repository.update_location_coverage(conn, location)
    return location


def mark_location_completed(conn: sqlite3.Connection, location: LocationCoverage) -> LocationCoverage:
    """Marks one city/area's sourcing pass done — meaning only "sourcing
    has run for this location", never "every business here has been
    found" (CLAUDE.md: no invented exhaustive-coverage claim)."""
    location.coverage_status = "completed"
    location.last_processed_at = now_iso()
    repository.update_location_coverage(conn, location)
    return location


def list_all_configured_locations_in_order(
    conn: sqlite3.Connection, config: LocationCoverageConfig
) -> list[LocationCoverage]:
    """2026-09-08 'USA-wide campaign-demand-driven sourcing' task — EVERY
    configured city/area across EVERY configured state, in confirmed
    config order (state order, then city order within state), REGARDLESS
    of the single global 'active state' pointer select_next_sourcing_
    location() maintains for the broad, comprehensive scheduled sourcing
    cycle.

    This is a deliberately SEPARATE read path from select_next_sourcing_
    location() — it never activates a state, never marks a city
    'in_progress', never advances or mutates that global pointer at all.
    It exists so campaign-DEMAND-driven sourcing (leadgen.pipeline.
    run_campaign_deficit_driven_sourcing_cycle()) can look ahead into a
    not-yet-'active' city (e.g. San Diego, while Los Angeles is still the
    globally active one) for ONE specific campaign's still-unmet deficit,
    without disturbing or racing with the broad cycle's own sequential
    progression through Los Angeles's full, unrelated industry set. Real,
    current geography (leadgen.pipeline's own module docstring: "Geographic
    coverage state should track geography. Campaign demand should
    determine where additional sourcing is needed. These are related but
    separate concerns.") — this function is the geography side of that
    split; the demand side lives entirely in leadgen/pipeline.py.

    Ensures every configured location has a real, persisted location_
    coverage row (sync_location_coverage(), additive/INSERT-only — never
    resets an existing row's real progress) so a not-yet-'active' city is
    still genuinely visible/queryable, not merely implied by config."""
    _validate_config(config)
    repository.sync_location_coverage(conn, config)
    locations: list[LocationCoverage] = []
    for state_cfg in config.states:
        locations.extend(repository.list_location_coverage_for_state(conn, config.country, state_cfg.state))
    return locations


def mark_location_blocked(conn: sqlite3.Connection, location: LocationCoverage, *, reason: str) -> LocationCoverage:
    """A deliberate, explicit signal only — nothing in this module sets
    'blocked' automatically. Intended for a human/ops decision (e.g. a
    location that repeatedly cannot be sourced for a real, understood
    reason) so it stops being retried without silently dropping the
    record of why."""
    location.coverage_status = "blocked"
    location.notes = reason
    location.last_processed_at = now_iso()
    repository.update_location_coverage(conn, location)
    return location


def location_coverage_to_hunter_discover_filter(location: LocationCoverage, *, country_code: str = "US") -> dict:
    """Builds the `headquarters_location` filter fragment for Hunter's
    REAL Discover endpoint (POST /discover) — confirmed via Hunter's own
    public API documentation (not invented/assumed): `headquarters_location.
    include` entries accept `country` + `state` + `city`, where `state`
    must already be Hunter's own 2-letter US state code (config/
    location_coverage.yaml's own comment documents this expectation — no
    state-name-to-code mapping table is invented here) and `city` is only
    honored together with `country`.

    Only ever meaningful against a CITY-level LocationCoverage
    (city_or_area set) — select_next_sourcing_location() never returns a
    state-level row, so a state-only filter is never needed here."""
    if location.city_or_area is None:
        raise ValueError(
            "location_coverage_to_hunter_discover_filter requires a city/area-level "
            "LocationCoverage (city_or_area is None — this looks like a state-level row)"
        )
    return {
        "headquarters_location": {
            "include": [
                {"country": country_code, "state": location.state, "city": location.city_or_area}
            ]
        }
    }
