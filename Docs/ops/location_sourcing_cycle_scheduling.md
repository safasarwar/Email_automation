# Scheduling the automatic location-sourcing cycle (Windows Task Scheduler)

This document covers how to run `scripts/run_location_sourcing_cycle.py` on
a recurring basis — the same **Windows Task Scheduler** mechanism as
`Docs/ops/outreach_cycle_scheduling.md`, no cron, no daemon, no additional
server, no paid infrastructure.

## Status (2026-09-21): ACTIVATED, BOUNDED AND RESUMABLE

`_build_location_source_adapter_factory()` builds a real, wired factory
whenever `HUNTER_API_KEY` is set. **As of 2026-09-21 this script REFUSES to
perform any real sourcing — in either `--dry-run` or `--live` — unless you
explicitly pass a bounded scope.** The earlier (2026-09-20) version of this
document described an unsafe, unbounded first run; that has been fixed.

## What this cycle does — and does not — do

This cycle **sources new companies for real** — it is the credit-costing
operation, not merely a re-export of already-known leads. Each run: picks
the next active `country/state/city` row from
`config/location_coverage.yaml`, and processes **at most `--max-industries`
canonical-industry units** of its configured fallback chain (**Hunter →
Apify → Overture Places → LA Open Data**; OSM excluded). Each unit's
completion is persisted immediately
(`leadgen/storage/repository.py`'s `location_industry_units` table) before
the next unit is attempted — a crash mid-run loses at most the one unit in
flight, and the next invocation resumes with only the genuinely remaining
units, never re-processing (and never re-spending provider credits on)
ones already done. **The location itself is marked `completed` only once
every one of its units has actually been processed** — never after just
one bounded batch.

**There is no `--dry-run` that skips sourcing** — `--dry-run` only skips
the final Google Sheets write; the real, bounded sourcing/enrichment/
verification work still happens (existing convention). Unlike location
completion, though, `--dry-run` never persists a unit or the location as
completed — you can validate repeatedly via `--dry-run` without ever
locking a location out of being completed for real later.

## Required flags — the controlled-live safeguard (2026-09-21)

```
--confirm-location "STATE/CITY"     e.g. "CA/Los Angeles" - must exactly
                                     match the location this run would
                                     actually source next, or the run
                                     refuses to proceed (exit 2)
--max-industries N                  N >= 1 - the maximum number of
                                     canonical-industry units this ONE
                                     execution may process. No unbounded
                                     default exists.
```

Optional:

```
--max-companies-per-industry N      further caps how many companies each
                                     unit's own company-discovery step may
                                     return this run (never raises any
                                     provider's own configured limit)
```

Omitting either required flag refuses immediately with a clear `FATAL:`
message and exit code 2 — nothing is sourced, no location state changes.

## Cost/quality guardrails already built in

- **Apify** stays `cost_tier: free_budget` — automatic consumption of the
  real, tracked, free monthly allowance only; `paid_usage_authorized`
  stays permanently `false`. Apify's `max_items` is additionally capped
  each run to the smallest useful batch given every active campaign's
  current unmet daily deficit
  (`leadgen.campaigns.target_tracking.compute_recommended_apify_max_items()`).
- **Hunter, Overture, LA Open Data** are free/unmetered; OSM stays excluded.
- **Locking**: only one location-sourcing run at a time
  (`leadgen/common/run_lock.py`). A crashed run's lock is safely reclaimed
  by the next trigger — never a permanent block.
- **Every existing quality gate is untouched**: title hierarchy,
  suppression, the hard verification gate, Sheet-identity mapping.

## Manual test first (always do this before scheduling)

```
cd C:\Users\taj\Documents\Client-lead-automation
.venv\Scripts\python.exe scripts\run_location_sourcing_cycle.py --dry-run --confirm-location "CA/Los Angeles" --max-industries 1
```

Confirm the printed summary (`units processed this run`, `units pending
remaining`, the "Apify max_items capped to N" line) looks sane, and check
`data/leadgen.db`'s `processing_errors` table for anything unexpected. This
one run really sources (real Hunter/Apify credit usage for that one
industry) but skips the Sheets write and does not persist the unit as
completed.

## Windows Task Scheduler setup

A task named `Client Lead Automation - Location Sourcing Cycle` exists
(created 2026-09-20), running `scripts\run_location_sourcing_cycle.cmd`,
daily Monday–Friday at 08:00 (after the outreach-reuse task's 07:00
trigger, so sourcing's per-campaign deficit calculation reflects that
day's already-fulfilled reuse). **As of 2026-09-21, after the first real
controlled validation succeeded (`run_id=7d5b2c8b0d3f45af82997292d942d309`,
"Apparel & Fashion" unit completed for real), the wrapper carries the
validated bound:**

```bat
.venv\Scripts\python.exe scripts\run_location_sourcing_cycle.py --confirm-location "CA/Los Angeles" --max-industries 1 --live >> logs\location_sourcing_cycle.log 2>&1
```

One canonical-industry unit per scheduled run — the same scope already
proven end-to-end for real. At this pace the remaining 21 pending units for
Los Angeles complete over ~21 scheduled weekdays; `--confirm-location`
means that once Los Angeles is fully `completed`, the task will correctly
REFUSE (exit 2, nothing processed) rather than silently sourcing whatever
location the state machine picks next — expanding geography always
requires a human to deliberately update this one line, never automatic.

## What happens if the task fails

Same exit-code contract as the outreach cycle (0 = clean — including a
clean "another instance is already running, skipped" outcome from the
lock, `no_location_selected`, or `no_pending_units`; 2 = refused to start,
nothing processed — including the safeguard's own refusals). Additionally:
`status: no_mapped_industries` means the currently-active location has no
industry with a confirmed source mapping; it stays `in_progress`.

## Before turning this on for real — a short checklist

- [x] Hunter + Apify + Overture + LA Open Data wiring activated. OSM
      deliberately left out.
- [x] Campaign lead-quantity targets computed from mailbox configuration.
- [x] Single-instance locking in place.
- [x] Bounded, resumable, checkpointed per-industry batching
      (2026-09-21) — a single execution can no longer process every
      mapped industry and permanently complete a location in one shot.
- [x] Controlled-live safeguard: an unbounded first run is refused.
- [x] Real production bound chosen and wired into
      `scripts\run_location_sourcing_cycle.cmd`
      (`--confirm-location "CA/Los Angeles" --max-industries 1`) —
      validated by the first real controlled run (2026-09-21).
- [ ] `config/location_coverage.yaml` reflects the geography you actually
      want covered beyond Los Angeles, once ready to expand (and
      `--confirm-location` updated to match at that time).
- [ ] Someone has looked at the real suppression list and confirmed it
      reflects real do-not-contact obligations.
- [ ] Someone will periodically check Hunter's account quota and Apify's
      remaining free-budget balance.

## Summary of the exact command (as currently scheduled)

```
Program:    C:\Users\taj\Documents\Client-lead-automation\.venv\Scripts\python.exe
Arguments:  scripts\run_location_sourcing_cycle.py --confirm-location "CA/Los Angeles" --max-industries 1 --live
Start in:   C:\Users\taj\Documents\Client-lead-automation
Trigger:    Daily, Monday-Friday 08:00 (after the outreach-reuse task's 07:00 trigger)
Run level:  Standard user (no elevation)
```
