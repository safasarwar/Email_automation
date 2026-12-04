# Orchestrator. CLAUDE.md §20 requires leadgen/campaigns/validate.py to pass
# BEFORE any lead is processed — invalid config stops the run immediately,
# never discovered mid-run.
#
# Stage order (CLAUDE.md §12A — do not reorder without updating that
# section and adding a regression test, per §32):
#
#   sourcing -> normalization -> pre-enrichment dedup ->
#   pre-routing campaign eligibility (candidate campaigns) ->
#   targeted enrichment -> post-enrichment dedup -> email_selection ->
#   email_verify (hard gate) -> authoritative campaign scoring/routing ->
#   final campaign assignment -> campaign_prep -> final_validation -> export
#
# The two dedup passes (CLAUDE.md §12) are deliberately on opposite sides of
# enrichment: pass 1 uses only cheap/local signals to stop obvious
# duplicates from reaching (and paying for) enrichment at all; pass 2
# re-checks with the richer post-enrichment data. When pass 2 merges two
# records, every stage from that point on (candidate/eligibility state,
# scoring, routing, campaign_prep, export) reads the surviving canonical
# lead_id's current data — never a pre-merge copy held by an earlier stage
# — and candidate_campaign_ids is recomputed against the merged record
# before authoritative routing runs (CLAUDE.md §12 "Post-merge
# consistency"). The losing record's status becomes `duplicate` and it is
# never processed independently past that point.
#
# Campaign routing is likewise split across enrichment (CLAUDE.md §3):
# leadgen/campaigns/eligibility.py computes a *candidate* campaign set
# before enrichment using only already-known fields (never asserts a
# match, only rules campaigns out); leadgen/campaigns/router.py makes the
# *authoritative* match after enrichment/verification, scoped to that
# candidate set. A lead whose candidate set is empty skips straight to
# `unmatched` — enrichment, dedup pass 2, and verification are never run
# for it. Every external call in enrichment/verification/sourcing is gated
# by leadgen/common/cost_policy.py (CLAUDE.md §12B) before it happens, and
# that gate cannot be disabled by configuration — only individual providers
# can be permitted, never enforcement itself.
#
# CONFIRMED: routing retains every campaign a lead validly matches (zero,
# one, or several) — router.py never collapses multiple valid matches to
# one; this is QUALIFICATION and stays completely unchanged.
#
# Multi-campaign OUTREACH SAFEGUARD (2026-09-02, refined 2026-09-02
# follow-up): qualification is not the same question as "which campaign
# gets outreach this cycle". After routing, this module calls
# leadgen/campaigns/outreach_selection.py's select_outreach_campaign(),
# which picks exactly ONE of the lead's currently-valid matches to prepare
# -> final_validation -> export against that one campaign's own sheet;
# every OTHER valid match is explicitly retained ("retained_for_future" —
# never deleted, never rejected, never requiring manual review). Retained
# matches are picked up AUTOMATICALLY, for every eligible lead in one call,
# by run_outreach_cycle() (below) — not by a human deciding lead by lead.
# run_outreach_cycle() decides nothing about *when* to run; that scheduling
# is entirely external/configurable (CLAUDE.md: no invented rotation
# timing, no fake ReachInbox completion signal — "exported" only ever
# means "written to that campaign's sheet", never "confirmed sent").
# Export idempotency (export_key = campaign_id + lead_id) and the
# suppression/verification gates already operate per (lead, campaign) or
# per lead as appropriate — see leadgen/export/*.py.
#
# Suppression (leadgen/suppression/suppression_list.py) is not one stage in
# this list — it's checked at every point a lead could move downstream.
#
# Every run gets a run_id (leadgen/observability/run_log.py) and produces a
# summary. Supports --dry-run (CLAUDE.md §19): runs every stage except the
# actual Google Sheets write, and reports what would have been exported.
# Each stage processes leads by stable ID + status, not "everything every
# run", so a repeat run never duplicates leads, assignments, or Sheet rows
# (CLAUDE.md §6).

from __future__ import annotations

import sqlite3
import dataclasses
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

import leadgen.campaigns.target_tracking as target_tracking
from leadgen.campaign_prep.sequence import prepare_campaign_content
from leadgen.campaign_prep.templates import ContentStore
from leadgen.campaigns.eligibility import compute_and_store_candidates
from leadgen.campaigns.outreach_selection import select_outreach_campaign
from leadgen.campaigns.router import route_lead
from leadgen.verification.business_evidence import gather_business_evidence
from leadgen.campaigns.schema import (
    Campaign,
    CostPolicyConfig,
    DataPolicyConfig,
    LocationCoverageConfig,
    PipelineConfig,
    RetryConfig,
)
from leadgen.campaigns.validate import run_startup_validation
from leadgen.common.ids import new_id, now_iso
from leadgen.common.provider_status import ProviderStatus
from leadgen.dedup import post_enrichment, pre_enrichment
from leadgen.enrichment.enrich import EnrichmentProvider, enrich_lead
from leadgen.export.google_sheets import SheetWriter, export_lead
from leadgen.export.final_validation import validate_for_export
from leadgen.normalization.normalize import (
    normalize_country,
    normalize_domain,
    normalize_email,
    normalize_job_title,
    normalize_name,
)
from leadgen.observability.run_log import RunCounters, finish_run, start_run
from leadgen.sourcing.base import SourceAdapter
from leadgen.sourcing.location_coverage import (
    list_all_configured_locations_in_order,
    mark_location_completed,
    record_location_coverage_stats,
    select_next_sourcing_location,
)
from leadgen.storage import repository
from leadgen.storage.models import CampaignAssignment, Lead, LeadSource, LocationCoverage, ProcessingError, Run
from leadgen.suppression.suppression_list import enforce_suppression
from leadgen.verification.email_selection import select_and_store_final_email
from leadgen.verification.email_verify import VerificationProvider, verify_email

# A lead already in one of these states from a previous run is done, or
# needs human attention — a repeat run must not reprocess it (CLAUDE.md §6,
# §31 "do not burn provider credits because the pipeline was run again").
# "exported"/"export_blocked" are no longer lead-level values (multi-
# campaign: export outcomes are per-assignment, see
# leadgen/campaigns/router.py) so they're not listed here; a lead already
# at status="assigned" still has its per-assignment prep/export state
# checked independently below via list_current_assignments(), so it is not
# blindly reprocessed either — enrichment/verification calls upstream of
# that are already field-presence/TTL-gated (cost-safe on rerun) rather
# than gated by lead.status.
_SKIP_REPROCESSING_STATUSES = frozenset({"unmatched", "blocked", "duplicate"})


def _build_normalized_lead(raw, *, pipeline_version: int | None, config_version: int | None) -> Lead:
    now = now_iso()
    normalized_email = normalize_email(raw.email)

    lead = Lead(
        lead_id=new_id(),
        status="normalized",
        created_at=now,
        updated_at=now,
        first_name=normalize_name(raw.first_name),
        last_name=normalize_name(raw.last_name),
        email=normalized_email,
        company_name=normalize_name(raw.company_name),
        company_domain=normalize_domain(raw.company_domain),
        industry=normalize_name(raw.industry),
        company_size=raw.company_size,
        country=normalize_country(raw.country),
        job_title=normalize_job_title(raw.job_title),
        pipeline_version=pipeline_version,
        config_version=config_version,
    )

    # Pass through a source-supplied verification result (CLAUDE.md §12A —
    # Hunter Domain Search/Email Finder verify inline; see
    # leadgen/sourcing/base.py RawLead docstring). verified_email is set to
    # the SAME normalized email so email_verify.py's needs_verification()
    # sees a matching, current result rather than treating it as stale/
    # mismatched — that check still applies unchanged: a result that's
    # already past the configured TTL still forces real re-verification.
    if raw.email_verification_status and normalized_email:
        lead.email_verification_status = raw.email_verification_status
        lead.email_verification_provider = raw.email_verification_provider
        lead.email_verified_at = raw.email_verified_at
        lead.email_verification_reason = raw.email_verification_reason
        lead.email_verification_request_id = raw.email_verification_request_id
        lead.verified_email = normalized_email

        # 2026-09-05 verification observability fix: captured ONCE, here,
        # and never touched again by anything downstream (leadgen/
        # verification/email_verify.py only ever writes the fields above,
        # never these) — so a later fallback verification attempt that gets
        # blocked/fails can safely overwrite email_verification_status/
        # _reason/_provider with the FINAL decision without losing what the
        # source (e.g. Hunter Domain Search) originally reported. See
        # leadgen/storage/schema.py's migration 2 comment for the real
        # defect this fixes.
        lead.email_verification_source_status = raw.email_verification_status
        lead.email_verification_source_provider = raw.email_verification_provider
        lead.email_verification_source_reason = raw.email_verification_reason

    return lead


def run_pipeline(
    conn: sqlite3.Connection,
    *,
    source_adapters: list[SourceAdapter],
    campaigns: list[Campaign],
    pipeline_config: PipelineConfig,
    cost_policy: CostPolicyConfig,
    data_policy: DataPolicyConfig,
    enrichment_provider_name: str,
    enrichment_provider: EnrichmentProvider,
    verification_provider_name: str,
    verification_provider: VerificationProvider,
    verification_status_mapping: dict[str, str],
    content_store: ContentStore,
    sheet_writer: SheetWriter,
    required_env_vars: list[str] | None = None,
    dry_run: bool | None = None,
) -> Run:
    """The one function that wires every generic stage together in the
    required order. All provider-shaped dependencies (enrichment_provider,
    verification_provider, content_store, sheet_writer, source_adapters)
    are injected — this module contains no Apollo/scraping/verification-
    vendor/gspread-specific code itself."""
    run_startup_validation(campaigns, pipeline_config, required_env_vars)

    repository.sync_campaigns(conn, campaigns)
    campaigns_by_id = {c.campaign_id: c for c in campaigns}

    effective_dry_run = pipeline_config.dry_run_default if dry_run is None else dry_run
    run = start_run(
        conn,
        pipeline_version=pipeline_config.pipeline_version,
        config_version=pipeline_config.pipeline_version,
        dry_run=effective_dry_run,
    )
    counters = RunCounters()

    # 2026-09-21 "interrupted production run" fix (see leadgen/observability/
    # run_log.py's finalize_interrupted_runs() module comment for the full
    # rationale): a genuine, uncaught exception anywhere in this loop
    # (a source adapter, or an unexpected bug in _process_one) previously
    # left this run's row stuck at status="running" forever - indistinguishable
    # from a run still genuinely in progress. Every configured provider call
    # inside adapter.fetch() is now itself exception-safe (leadgen/common/
    # retry.py is_transient_network_error(), leadgen/sourcing/
    # contact_discovery.py discover_contact(), company_discovery_fallback.py,
    # chained_email_finder.py) and falls through to the next configured
    # source instead of raising - so this except block is now a genuine
    # LAST-RESORT safety net (an adapter-level bug, a database error, etc.),
    # not the primary defense. Finalizing here, immediately, with whatever
    # counters accumulated before the failure, then RE-RAISING preserves
    # the exact existing contract for every caller (e.g.
    # run_bounded_location_sourcing_cycle() still sees the exception and
    # correctly leaves the affected location-industry unit pending) while
    # ensuring the run record itself is never left stuck.
    try:
        for adapter in source_adapters:
            result = adapter.fetch()
            if result.status != ProviderStatus.AVAILABLE:
                repository.insert_processing_error(
                    conn,
                    ProcessingError(
                        stage="sourcing",
                        error_type=result.status.value,
                        timestamp=now_iso(),
                        run_id=run.run_id,
                        retryable=result.status.value in ("rate_limited", "unavailable"),
                    ),
                )
                continue

            for raw in result.leads:
                _process_one(
                    conn,
                    raw,
                    campaigns_by_id=campaigns_by_id,
                    pipeline_config=pipeline_config,
                    cost_policy=cost_policy,
                    data_policy=data_policy,
                    enrichment_provider_name=enrichment_provider_name,
                    enrichment_provider=enrichment_provider,
                    verification_provider_name=verification_provider_name,
                    verification_provider=verification_provider,
                    verification_status_mapping=verification_status_mapping,
                    content_store=content_store,
                    sheet_writer=sheet_writer,
                    dry_run=effective_dry_run,
                    run_id=run.run_id,
                    counters=counters,
                )
    except Exception:
        finish_run(conn, run, status="interrupted", counters=counters)
        raise

    return finish_run(conn, run, status="completed", counters=counters)


def _process_one(
    conn: sqlite3.Connection,
    raw,
    *,
    campaigns_by_id: dict[str, Campaign],
    pipeline_config: PipelineConfig,
    cost_policy: CostPolicyConfig,
    data_policy: DataPolicyConfig,
    enrichment_provider_name: str,
    enrichment_provider: EnrichmentProvider,
    verification_provider_name: str,
    verification_provider: VerificationProvider,
    verification_status_mapping: dict[str, str],
    content_store: ContentStore,
    sheet_writer: SheetWriter,
    dry_run: bool,
    run_id: str,
    counters: RunCounters,
) -> None:
    counters.discovered += 1
    campaigns = list(campaigns_by_id.values())

    lead = _build_normalized_lead(
        raw, pipeline_version=pipeline_config.pipeline_version, config_version=pipeline_config.pipeline_version
    )
    repository.insert_lead(conn, lead)
    repository.insert_lead_source(
        conn,
        LeadSource(
            lead_id=lead.lead_id,
            source=raw.source,
            source_record_id=raw.source_record_id,
            raw_payload=raw.raw_payload,
            ingested_at=now_iso(),
        ),
    )

    lead = enforce_suppression(conn, lead)
    if lead.suppressed:
        repository.update_lead(conn, lead)
        counters.suppressed += 1
        return

    lead, was_duplicate = pre_enrichment.process(conn, lead, source=raw.source, source_record_id=raw.source_record_id)
    if was_duplicate:
        # pre_enrichment.process() returns the pre-existing CANONICAL lead
        # here, not the incoming one — that canonical was already fully
        # processed (this run or a previous one) via its own originating
        # raw lead. Re-running eligibility/enrichment/verification/routing
        # on it again now would be pure waste (CLAUDE.md §31: don't
        # reprocess merely because the pipeline ran again) and, worse, can
        # feed it through verify_email() using a since-merged field set —
        # a real live test found this reprocessing path is exactly what
        # let a later duplicate's merge silently invalidate an
        # already-exported lead's verification state. Pass 1's whole
        # purpose is stopping BEFORE any further work happens, per its own
        # docstring ("never processed independently again") and
        # _SKIP_REPROCESSING_STATUSES already listing "duplicate" as
        # terminal — checking `was_duplicate` directly (rather than
        # inspecting the reassigned canonical's own status, which is never
        # "duplicate") is what actually enforces that.
        counters.duplicates += 1
        return
    if lead.status in _SKIP_REPROCESSING_STATUSES:
        return

    lead = compute_and_store_candidates(conn, lead, campaigns, run_id=run_id)
    if lead.status == "unmatched":
        counters.unmatched += 1
        return

    candidate_campaigns = [campaigns_by_id[cid] for cid in lead.candidate_campaign_ids if cid in campaigns_by_id]
    lead = enrich_lead(
        conn, lead, candidate_campaigns, data_policy,
        provider_name=enrichment_provider_name, provider=enrichment_provider,
        cost_policy=cost_policy, retry_config=pipeline_config.retry, run_id=run_id,
    )
    counters.enriched += 1

    lead, was_duplicate = post_enrichment.process(
        conn, lead, campaigns, source=raw.source, source_record_id=raw.source_record_id, run_id=run_id
    )
    if was_duplicate:
        counters.duplicates += 1
    if lead.status in _SKIP_REPROCESSING_STATUSES:
        if lead.status == "unmatched":
            counters.unmatched += 1
        return

    lead = select_and_store_final_email(conn, lead)

    _verify_route_and_export(
        conn, lead, campaigns_by_id=campaigns_by_id, pipeline_config=pipeline_config, cost_policy=cost_policy,
        verification_provider_name=verification_provider_name, verification_provider=verification_provider,
        verification_status_mapping=verification_status_mapping, content_store=content_store,
        sheet_writer=sheet_writer, dry_run=dry_run, run_id=run_id, counters=counters,
    )


def _verify_route_and_export(
    conn: sqlite3.Connection,
    lead: Lead,
    *,
    campaigns_by_id: dict[str, Campaign],
    pipeline_config: PipelineConfig,
    cost_policy: CostPolicyConfig,
    verification_provider_name: str,
    verification_provider: VerificationProvider,
    verification_status_mapping: dict[str, str],
    content_store: ContentStore,
    sheet_writer: SheetWriter,
    dry_run: bool,
    run_id: str,
    counters: RunCounters,
) -> None:
    """The final-email -> suppression -> verification -> authoritative
    routing -> outreach selection -> preparation -> export tail of
    _process_one(), factored out UNCHANGED (2026-10-19) so the free
    re-verification of temporarily-unverified leads
    (retry_temporarily_unverified_leads()) runs exactly the same gates in
    exactly the same order - never a second, divergent export path."""
    lead = enforce_suppression(conn, lead)
    if lead.suppressed:
        repository.update_lead(conn, lead)
        counters.suppressed += 1
        return

    lead = verify_email(
        conn, lead,
        provider_name=verification_provider_name, provider=verification_provider,
        cost_policy=cost_policy, status_mapping=verification_status_mapping,
        ttl_days=pipeline_config.email_verification_ttl_days,
        config_version=pipeline_config.pipeline_version, run_id=run_id,
    )
    if lead.email_verification_status != "verified":
        return

    # 2026-10-30: a keyword/industry-sourced lead qualifies on its company's
    # own homepage evidence (router.business_evidence_problem) - gathered once,
    # here, so routing itself stays local and write-free.
    lead = gather_business_evidence(conn, lead, list(campaigns_by_id.values()), cost_policy, run_id=run_id)
    lead = route_lead(conn, lead, campaigns_by_id, pipeline_config.title_tier_weights, run_id=run_id)
    if lead.status == "unmatched":
        counters.unmatched += 1
        return

    # Multi-campaign QUALIFICATION (confirmed, unchanged): every currently-
    # approved campaign still counts toward CLAUDE.md §18's per-campaign
    # totals — that reflects which campaigns this lead legitimately
    # matches, not which one gets outreach this cycle (see below).
    approved_assignments = repository.list_current_assignments(conn, lead.lead_id, status="assigned")
    for assignment in approved_assignments:
        counters.record_assignment(assignment.campaign_id)

    # Current-cycle OUTREACH SELECTION (multi-campaign overlap safeguard,
    # 2026-09-02, made DEFICIT-AWARE 2026-09-22 - see leadgen/campaigns/
    # outreach_selection.py's module docstring for the real production
    # defect this fixes): exactly ONE of the lead's valid matches is
    # prepared and exported now, PREFERRING whichever match still has a
    # genuine remaining daily target - every other valid match is
    # explicitly retained — never deleted, never requiring manual review —
    # for a later, EXPLICIT outreach cycle (run_outreach_cycle_for_lead()
    # below). Recomputed fresh for EVERY lead (cheap - 8 campaigns, plain
    # SQLite COUNT queries) so deficits already closed earlier in THIS SAME
    # run are correctly reflected for the next lead, never overshooting one
    # campaign while starving another within one run.
    campaign_deficits = target_tracking.compute_daily_deficits(conn, list(campaigns_by_id.values()), pipeline_config)
    selected = select_outreach_campaign(
        conn, lead, campaigns_by_id, run_id=run_id, campaign_deficits=campaign_deficits,
        allow_local_evidence_export=pipeline_config.allow_local_evidence_export,
    )
    if selected is None:
        # Suppressed/unverified (already handled above and would have
        # returned already) or — defensively — nothing eligible; either
        # way there is nothing to prepare/export this cycle.
        return

    campaign = campaigns_by_id.get(selected.campaign_id)
    if campaign is None:
        return
    sources = repository.list_lead_sources(conn, lead.lead_id)

    assignment = prepare_campaign_content(conn, lead, campaign, selected, content_store, run_id=run_id)
    counters.prepared += 1

    if dry_run:
        ok, _reason = validate_for_export(
            lead, campaign, assignment, allow_local_evidence_export=pipeline_config.allow_local_evidence_export,
            under_manual_review=repository.has_open_quarantine_entry(conn, lead.lead_id),
        )
        if ok:
            counters.exported += 1  # "would export" — dry run never writes
        else:
            counters.export_blocked += 1
        return

    assignment = export_lead(
        conn, lead, campaign, assignment, sheet_writer, pipeline_config.retry,
        sources=sources, run_id=run_id, allow_local_evidence_export=pipeline_config.allow_local_evidence_export,
    )
    if assignment.assignment_status == "exported":
        counters.exported += 1
    elif assignment.assignment_status == "export_blocked":
        counters.export_blocked += 1
    elif assignment.assignment_status == "export_failed":
        counters.export_failed += 1


def run_outreach_cycle_for_lead(
    conn: sqlite3.Connection,
    lead_id: str,
    campaigns_by_id: dict[str, Campaign],
    content_store: ContentStore,
    sheet_writer: SheetWriter,
    retry_config: RetryConfig,
    *,
    run_id: str | None = None,
    dry_run: bool = False,
    campaign_deficits: dict[str, int] | None = None,
    allow_local_evidence_export: bool = False,
    ttl_days: int | None = None,
) -> CampaignAssignment | None:
    """Per-lead "future reuse" mechanism (CLAUDE.md multi-campaign overlap
    safeguard): given a lead that ALREADY exists in SQLite with one or more
    currently-valid campaign matches ("assigned" from a fresh routing pass,
    or "retained_for_future" from an earlier cycle), selects ONE and
    prepares/exports it — without re-sourcing, re-enriching, or re-scoring
    anything. Reuses the canonical lead's existing data as-is.

    2026-09-02 follow-up: this is now an INTERNAL building block, called
    automatically FOR EVERY ELIGIBLE LEAD by run_outreach_cycle() below —
    normal operation never requires a human to invoke this per lead. It
    remains a public, independently-usable function (e.g. to retry/inspect
    one specific lead), but routine outreach reuse should go through
    run_outreach_cycle() instead.

    `campaign_deficits` (2026-09-22, optional - see leadgen/campaigns/
    outreach_selection.py's select_outreach_campaign()) is passed straight
    through unchanged - this function computes nothing itself, so calling
    it directly for one specific lead (its own documented use case) still
    works with no deficit awareness unless the caller supplies one.

    Deliberately does NOT re-run leadgen/campaigns/eligibility.py or
    router.py: campaign qualification does not change merely because a new
    outreach cycle starts, and recomputing it here would risk an
    unnecessary provider call for no reason (CLAUDE.md §12B/§31).

    Returns None if the lead does not exist, is suppressed, is not
    currently verified, or has nothing eligible left to select (e.g. every
    valid match has already been exported) — the same defense-in-depth
    gates select_outreach_campaign() itself already enforces."""
    lead = repository.get_lead(conn, lead_id)
    if lead is None:
        return None

    lead = enforce_suppression(conn, lead)
    if lead.suppressed:
        repository.update_lead(conn, lead)
        return None

    selected = select_outreach_campaign(
        conn, lead, campaigns_by_id, run_id=run_id, campaign_deficits=campaign_deficits,
        allow_local_evidence_export=allow_local_evidence_export, ttl_days=ttl_days,
    )
    if selected is None:
        return None

    campaign = campaigns_by_id.get(selected.campaign_id)
    if campaign is None:
        return None
    sources = repository.list_lead_sources(conn, lead.lead_id)

    assignment = prepare_campaign_content(conn, lead, campaign, selected, content_store, run_id=run_id)

    if dry_run:
        return assignment

    return export_lead(
        conn, lead, campaign, assignment, sheet_writer, retry_config,
        sources=sources, run_id=run_id, allow_local_evidence_export=allow_local_evidence_export,
    )


@dataclass
class OutreachCycleResult:
    """One outreach cycle's outcome, mirroring RunCounters' shape for the
    same reason (CLAUDE.md §18: a run must produce a concise, inspectable
    summary). `run_id` is this cycle's ID — the SAME run_id stamped onto
    every campaign_assignments row it touches (via run_outreach_cycle_for_
    lead()'s existing run_id parameter), so "everything that happened in
    outreach cycle X" is a plain query on existing data, no new table
    needed."""

    run_id: str
    leads_considered: int = 0
    selected: int = 0
    exported: int = 0
    export_blocked: int = 0
    export_failed: int = 0
    no_eligible_match: int = 0
    # 2026-09-21 stranded-export retry (see retry_stranded_exports below).
    stranded_retried: int = 0
    stranded_exported: int = 0
    stranded_still_failed: int = 0


# Total attempts (first try included) a stranded export is given before it is
# left alone for a human - stops a permanently-broken row (e.g. a missing
# sheet header) from being re-attempted every single cycle forever.
STRANDED_EXPORT_MAX_ATTEMPTS = 5


def retry_stranded_exports(
    conn: sqlite3.Connection,
    campaigns_by_id: dict[str, Campaign],
    sheet_writer: SheetWriter,
    retry_config: RetryConfig,
    *,
    run_id: str,
    max_attempts: int = STRANDED_EXPORT_MAX_ATTEMPTS,
    allow_local_evidence_export: bool = False,
    exported_lead_ids: set[str] | None = None,
) -> tuple[int, int, int]:
    """Re-attempts every export that was left stranded (latest assignment
    'export_failed', or 'campaign_prepared' with an unfinished export
    record) - returns (retried, exported, still_failed).

    2026-09-21 real production gap: outreach selection never re-selects a
    pair once it is export_failed, so a verified lead whose sheet write gave
    up on a Google Sheets rate limit was never retried by any cycle - 11
    such leads sat stranded up to 10 days. Each retry goes through the SAME
    export_lead() as a first attempt: it re-runs the full final validation
    (verification gate, suppression, campaign/sheet completeness), reuses
    the same export_key/export record (idempotent), and the real Sheets
    adapter additionally scans the tab's export_id column so a write that
    actually landed before an earlier timeout is never duplicated
    (CLAUDE.md §5). A retry that fails again is recorded exactly like a first
    failure and counted against max_attempts.

    `exported_lead_ids` (optional): every lead a retry exported is added to
    it, so run_outreach_cycle() can keep its one-campaign-per-lead daily
    exclusion current."""
    retried = exported = still_failed = 0
    for lead_id, campaign_id in repository.list_stranded_export_pairs(conn, max_attempts=max_attempts):
        lead = repository.get_lead(conn, lead_id)
        campaign = campaigns_by_id.get(campaign_id)
        assignment = repository.get_current_assignment(conn, lead_id, campaign_id)
        if lead is None or campaign is None or assignment is None:
            continue
        # 2026-10-27: an unresolved manual-review entry holds the retry -
        # the pair stays export_failed (not export_blocked), so it resumes
        # once a human resolves the entry.
        if repository.has_open_quarantine_entry(conn, lead_id):
            continue
        retried += 1
        outcome = export_lead(
            conn, lead, campaign, assignment, sheet_writer, retry_config,
            sources=repository.list_lead_sources(conn, lead_id), run_id=run_id,
            allow_local_evidence_export=allow_local_evidence_export,
        )
        if outcome.assignment_status == "exported":
            exported += 1
            if exported_lead_ids is not None:
                exported_lead_ids.add(lead_id)
        else:
            still_failed += 1
    return retried, exported, still_failed


def _reject_waiting_pairs_failing_current_rules(
    conn: sqlite3.Connection,
    lead_id: str,
    campaigns_by_id: dict[str, Campaign],
    pipeline_config: PipelineConfig | None,
    run_id: str,
) -> int:
    """2026-10-24: a waiting (assigned / retained_for_future) pair carries
    the routing decision made when it was created - so a rule tightened
    since (e.g. the client-approved camp-07 vocabulary change) would not
    apply to it. Before the outreach cycle may export a waiting pair, the
    pair is re-checked against TODAY's rules (router.
    passes_current_routing_rules - local, no provider call); a pair that now
    fails gets an explicit rejected row with the reason and is never
    exported. Only ever removes candidates, never adds one. Returns the
    number rejected."""
    from leadgen.campaigns.router import passes_current_routing_rules

    lead = repository.get_lead(conn, lead_id)
    if lead is None:
        return 0
    if repository.has_open_quarantine_entry(conn, lead_id):
        # 2026-10-30: a lead under manual review is never changed here - its
        # waiting pairs stay exactly as they are until the review is resolved
        # (selection and export refuse it meanwhile).
        return 0
    weights = pipeline_config.title_tier_weights if pipeline_config is not None else None
    sources = None
    rejected = 0
    for a in repository.list_current_assignments(conn, lead_id):
        if a.assignment_status not in ("assigned", "retained_for_future"):
            continue
        campaign = campaigns_by_id.get(a.campaign_id)
        if campaign is None or not campaign.active:
            continue  # selection already ignores inactive/unknown campaigns
        if sources is None:
            sources = repository.list_lead_sources(conn, lead_id)
        if passes_current_routing_rules(lead, campaign, sources, weights):
            continue
        repository.insert_campaign_assignment(conn, CampaignAssignment(
            lead_id=lead_id, campaign_id=a.campaign_id, assignment_status="rejected",
            score_breakdown={"phase": "outreach_requalification",
                             "rejected_reason": "fails_current_rules_at_outreach"},
            run_id=run_id, created_at=now_iso()))
        rejected += 1
    return rejected


def run_outreach_cycle(
    conn: sqlite3.Connection,
    campaigns_by_id: dict[str, Campaign],
    content_store: ContentStore,
    sheet_writer: SheetWriter,
    retry_config: RetryConfig,
    *,
    pipeline_version: int | None = None,
    dry_run: bool = False,
    pipeline_config: PipelineConfig | None = None,
    exclude_lead_ids: set[str] | None = None,
) -> OutreachCycleResult:
    """The AUTOMATIC, batch-level "future reuse" entry point (2026-09-02
    follow-up — replaces per-lead manual invocation as the normal way this
    is used): in ONE call, processes EVERY lead that currently has at
    least one eligible ("assigned" or "retained_for_future") campaign
    match, selecting and preparing/exporting ONE campaign per lead. No
    human decides, lead by lead, when to reuse a retained match — this
    function discovers every eligible lead itself
    (leadgen/storage/repository.py list_lead_ids_with_current_assignment_
    status()) and processes all of them.

    This call itself IS "an outreach cycle": it gets its own run_id (the
    existing `runs` table — CLAUDE.md §18 — tagged via counts_json's
    "cycle_type": "outreach_reuse" so it reads distinctly from a sourcing
    run without any schema change), and that same run_id is stamped on
    every campaign_assignments row it produces. Calling this function
    again later is simply "the next cycle" — nothing here decides *when*
    that should happen. That is deliberate: the exact scheduling (how
    often to call this) is an entirely EXTERNAL, configurable decision —
    a cron entry, a scheduled script, a future real ReachInbox-status-
    driven trigger — never a hardcoded interval or cooldown inside the
    pipeline (CLAUDE.md: no invented rotation timing).

    IMPORTANT LIMITATION: an "exported" campaign_assignments row means
    only that THIS pipeline successfully wrote that lead's row to that
    campaign's Google Sheet — nothing more. ReachInbox pulls from Sheets
    independently and this pipeline has no integration with it and
    receives no completion/delivery status back (CLAUDE.md: the pipeline
    does not send email and does not integrate with ReachInbox). This
    function — like select_outreach_campaign() — treats "exported" purely
    as "already used, do not re-select", never as "ReachInbox confirmed
    this sequence finished". Do not read "exported" as delivery/completion
    confirmation when reasoning about this cycle's results.

    Calls run_outreach_cycle_for_lead() per discovered lead — no sourcing,
    enrichment, or re-scoring occurs for any of them, so this is always
    zero-cost against Hunter/other paid providers to (re)run.

    `pipeline_config` (2026-09-22, optional): when given, every lead's
    campaign pick is made DEFICIT-AWARE (leadgen/campaigns/outreach_
    selection.py) — the real production fix for a confirmed defect where
    the SAME 1-2 campaigns won every cycle regardless of which campaigns
    genuinely still needed today's leads. Recomputed fresh before EVERY
    lead (cheap - 8 campaigns, plain COUNT queries) so a deficit closed
    earlier in THIS SAME cycle is correctly reflected for the next lead.
    Omitted (the default), this function's per-lead selection is
    byte-for-byte identical to before this fix."""
    run = start_run(conn, pipeline_version=pipeline_version, config_version=None, dry_run=dry_run)

    lead_ids = repository.list_lead_ids_with_current_assignment_status(
        conn, ["assigned", "retained_for_future"]
    )
    ttl_days = pipeline_config.email_verification_ttl_days if pipeline_config is not None else None
    # 2026-10-20 "dry-run stranding" fix: a pair a DRY RUN left at
    # outreach_selected/campaign_prepared (no export record) was never
    # really used - but its routing decision may predate today's rules (real
    # incident 2026-10-20: two September-routed leads were released to the
    # vape campaign that today's keyword-evidence rule rejects). So such a
    # lead is never released on its OLD decision: if it is verified and
    # fresh, candidates and routing are RECOMPUTED under the CURRENT rules
    # (local, no provider call), writing fresh assigned/rejected rows that
    # supersede the leftovers; only then can normal selection pick it up.
    # A stale/unverified one is left untouched until re-verified.
    if not dry_run:
        from leadgen.verification.email_verify import needs_verification

        for leftover_id in repository.list_lead_ids_with_dry_run_leftover_pairs(conn):
            lead = repository.get_lead(conn, leftover_id)
            if lead is None or lead.suppressed or lead.email_verification_status != "verified":
                continue
            if ttl_days is not None and needs_verification(lead, ttl_days):
                continue
            _reroute_under_current_rules(conn, lead, campaigns_by_id, pipeline_config, run_id=run.run_id)
            # A leftover pair today's rules did not re-decide (no longer a
            # candidate) gets an explicit rejected row - the stale decision
            # is superseded with an audit reason, never silently kept.
            for stale_campaign_id in sorted(repository.dry_run_leftover_campaign_ids(conn, leftover_id)):
                repository.insert_campaign_assignment(conn, CampaignAssignment(
                    lead_id=leftover_id, campaign_id=stale_campaign_id, assignment_status="rejected",
                    score_breakdown={"phase": "dry_run_leftover_reroute",
                                     "reason": "not_a_candidate_under_current_rules"},
                    run_id=run.run_id, created_at=now_iso()))
            if leftover_id not in lead_ids:
                lead_ids.append(leftover_id)

    # 2026-10-23 daily-run guard: `exclude_lead_ids` - leads already
    # exported EARLIER IN THE SAME daily run (recovery / re-verification
    # export one campaign per lead immediately) are not offered a second
    # campaign by this cycle, preserving "one campaign per lead per daily
    # cycle". Their retained matches stay untouched for the next day.
    if exclude_lead_ids:
        lead_ids = [i for i in lead_ids if i not in exclude_lead_ids]
    result = OutreachCycleResult(run_id=run.run_id, leads_considered=len(lead_ids))

    # Stranded exports (export_failed / interrupted mid-export) are retried
    # FIRST, every live cycle - see retry_stranded_exports().
    allow_local_evidence_export = pipeline_config.allow_local_evidence_export if pipeline_config is not None else False
    if not dry_run:
        # 2026-10-27 real production finding: the exclusion above is built
        # BEFORE these retries, so a lead a retry exported (camp-02) was then
        # selected for a second campaign (camp-03) in the same daily run.
        # With the daily exclusion on (even an empty set), leads exported
        # here are dropped from this cycle's selection too.
        retried_exported = set() if exclude_lead_ids is not None else None
        (result.stranded_retried, result.stranded_exported,
         result.stranded_still_failed) = retry_stranded_exports(
            conn, campaigns_by_id, sheet_writer, retry_config, run_id=run.run_id,
            allow_local_evidence_export=allow_local_evidence_export,
            exported_lead_ids=retried_exported,
        )
        if retried_exported:
            lead_ids = [i for i in lead_ids if i not in retried_exported]
            result.leads_considered = len(lead_ids)

    # 2026-11-13 client decision: with one_campaign_per_lead_per_day False,
    # a lead's matches are exported one after another in THIS cycle until
    # none is left - each pick goes through the same selection/prepare/
    # export gates as before. Stops for a lead at the first pick that is not
    # "exported" (blocked/failed) so nothing loops; that pair's state is
    # recorded as always and the lead's other matches wait for a later cycle.
    # Dry runs keep one pick per lead (a dry pick is not exported, so a
    # second pick would only re-select the same pair).
    all_matches = (pipeline_config is not None and not pipeline_config.one_campaign_per_lead_per_day
                   and not dry_run)
    max_picks = len(campaigns_by_id) if all_matches else 1
    for lead_id in lead_ids:
        if not dry_run and pipeline_config is not None and pipeline_config.requalify_waiting_pairs_at_outreach:
            _reject_waiting_pairs_failing_current_rules(conn, lead_id, campaigns_by_id, pipeline_config, run.run_id)
        for pick in range(max_picks):
            campaign_deficits = (
                target_tracking.compute_daily_deficits(conn, list(campaigns_by_id.values()), pipeline_config)
                if pipeline_config is not None else None
            )
            assignment = run_outreach_cycle_for_lead(
                conn, lead_id, campaigns_by_id, content_store, sheet_writer, retry_config,
                run_id=run.run_id, dry_run=dry_run, campaign_deficits=campaign_deficits,
                allow_local_evidence_export=allow_local_evidence_export, ttl_days=ttl_days,
            )
            if assignment is None:
                if pick == 0:
                    result.no_eligible_match += 1
                break
            result.selected += 1
            if assignment.assignment_status == "exported":
                result.exported += 1
                continue
            if assignment.assignment_status == "export_blocked":
                result.export_blocked += 1
            elif assignment.assignment_status == "export_failed":
                result.export_failed += 1
            break

    run.ended_at = now_iso()
    run.status = "completed"
    run.counts = {
        "cycle_type": "outreach_reuse",
        "leads_considered": result.leads_considered,
        "selected": result.selected,
        "exported": result.exported,
        "export_blocked": result.export_blocked,
        "export_failed": result.export_failed,
        "no_eligible_match": result.no_eligible_match,
        "stranded_retried": result.stranded_retried,
        "stranded_exported": result.stranded_exported,
        "stranded_still_failed": result.stranded_still_failed,
    }
    repository.update_run(conn, run)

    return result


@dataclass
class LocationSourcingCycleResult:
    """One geographic sourcing cycle's outcome. Deliberately a SEPARATE
    concept from OutreachCycleResult (above) — CLAUDE.md 2026-09-02: a
    sourcing cycle (process the next geographic location) and an outreach
    reuse cycle (process retained campaign matches for already-known
    leads) must never be mixed. Neither this dataclass nor
    run_location_sourcing_cycle() below touches campaign_assignments or
    calls select_outreach_campaign()/run_outreach_cycle() in any way.

    sourced_scopes/skipped_scopes (2026-09-03) carry which canonical
    campaign industries were actually searched at this location and which
    could not be, so a partially-coverable location reports both halves
    explicitly instead of silently sourcing less than it appears to."""

    location: LocationCoverage | None
    run: Run | None = None
    # "no_location_selected" | "no_mapped_industries" | "sourced"
    status: str = "no_location_selected"
    sourced_scopes: list[str] = field(default_factory=list)
    skipped_scopes: list[str] = field(default_factory=list)


def run_location_sourcing_cycle(
    conn: sqlite3.Connection,
    location_config: LocationCoverageConfig,
    source_adapter_factory,
    *,
    campaigns: list[Campaign],
    pipeline_config: PipelineConfig,
    cost_policy: CostPolicyConfig,
    data_policy: DataPolicyConfig,
    enrichment_provider_name: str,
    enrichment_provider: EnrichmentProvider,
    verification_provider_name: str,
    verification_provider: VerificationProvider,
    verification_status_mapping: dict[str, str],
    content_store: ContentStore,
    sheet_writer: SheetWriter,
    dry_run: bool | None = None,
) -> LocationSourcingCycleResult:
    """The geographic SOURCING cycle orchestrator (2026-09-02 client
    requirement — USA -> one active state at a time -> sequential
    city/area coverage). Composes:

      leadgen.sourcing.location_coverage.select_next_sourcing_location()
        -> `source_adapter_factory(location)` (CALLER-supplied — this
           function never constructs a real Hunter adapter itself; which
           provider is approved/how its filters are built is entirely the
           caller's decision, exactly like scripts/run_pipeline.py's own
           _build_source_adapters(), keeping Hunter approval strictly a
           human/config decision per CLAUDE.md §12B)
        -> run_pipeline() (COMPLETELY UNMODIFIED — existing sourcing/
           dedup/eligibility/enrichment/verification/routing/export logic
           applies to every discovered lead exactly as it always has; a
           lead found here can still validly match multiple campaigns,
           CLAUDE.md §3, and the existing one-campaign-per-outreach-cycle
           safeguard, leadgen/campaigns/outreach_selection.py, still
           applies unchanged downstream)
        -> record_location_coverage_stats() (reads the completed Run's own
           counts — never recomputes them independently)
        -> mark_location_completed()

    `source_adapter_factory(location)` returns a
    leadgen.sourcing.base.LocationSourcingPlan (2026-09-03) — the adapters
    to run PLUS the scopes that deliberately will not run. For real
    campaign sourcing that is one adapter per unique confirmed-mapped
    canonical industry (never per campaign — industries overlap heavily
    across the 8 campaigns), see leadgen.sourcing.hunter_location_source.
    plan_hunter_sourcing_for_location(). plan.adapters is passed straight
    to run_pipeline()'s own `source_adapters` parameter UNCHANGED — each
    adapter's `.fetch()` is still its own, independently
    cost_policy/quota-gated call; run_pipeline() itself needed no changes
    at all to support this.

    An EMPTY plan.adapters means nothing can be sourced safely here right
    now (e.g. no canonical industry has a confirmed provider mapping yet).
    That is recorded as an explicit error row and returned as
    status="no_mapped_industries", and the location is deliberately left
    `in_progress` — NOT marked completed — so it is picked up again once
    mappings exist. It is never replaced with a broader location-only
    search: a company discovered without an attributable industry cannot
    be honestly routed to industry-defined campaigns (see that module's
    header comment for the verified scoring behavior behind this).

    plan.skipped_scopes is recorded whether or not any scope was sourced,
    so a partially-coverable location reports what it could not reach
    instead of silently under-sourcing (CLAUDE.md §7).

    If select_next_sourcing_location() returns None (every configured
    state completed/blocked, or nothing configured yet to source), this
    returns immediately with status="no_location_selected" — the factory
    is never called, so no adapter is constructed and no provider call of
    any kind happens.

    A genuine exception from run_pipeline() propagates uncaught, exactly
    like run_pipeline() itself already lets an adapter.fetch() failure
    propagate — the location is deliberately left "in_progress" in that
    case (record_location_coverage_stats()/mark_location_completed() are
    never reached), so a later cycle resumes it rather than this function
    silently treating a crash as a completed pass."""
    location = select_next_sourcing_location(conn, location_config)
    if location is None:
        return LocationSourcingCycleResult(location=None, status="no_location_selected")

    plan = source_adapter_factory(location)

    for skipped in plan.skipped_scopes:
        repository.insert_processing_error(
            conn,
            ProcessingError(
                stage="sourcing",
                error_type="industry_scope_not_sourceable",
                timestamp=now_iso(),
                message=(
                    f"relevant_but_currently_unsourceable: canonical campaign industry {skipped!r} "
                    f"remains a valid, approved ICP industry but has no confirmed provider taxonomy "
                    f"mapping and no confirmed permitted public source, so it was NOT sourced at "
                    f"{location.city_or_area}, {location.state} - deliberately skipped rather than "
                    "searched without an industry filter (which would produce companies that cannot "
                    "be attributed to any campaign industry) or via an unconfirmed/invented source"
                ),
                retryable=False,
            ),
        )

    if not plan.adapters:
        repository.insert_processing_error(
            conn,
            ProcessingError(
                stage="sourcing",
                error_type="no_mapped_sourcing_industries",
                timestamp=now_iso(),
                message=(
                    f"no canonical campaign industry has a confirmed provider taxonomy mapping, so "
                    f"nothing could be sourced at {location.city_or_area}, {location.state}; the "
                    "location stays in_progress for a later cycle rather than being marked completed"
                ),
                retryable=False,
            ),
        )
        return LocationSourcingCycleResult(
            location=location, status="no_mapped_industries",
            sourced_scopes=[], skipped_scopes=list(plan.skipped_scopes),
        )

    run = run_pipeline(
        conn,
        source_adapters=plan.adapters,
        campaigns=campaigns,
        pipeline_config=pipeline_config,
        cost_policy=cost_policy,
        data_policy=data_policy,
        enrichment_provider_name=enrichment_provider_name,
        enrichment_provider=enrichment_provider,
        verification_provider_name=verification_provider_name,
        verification_provider=verification_provider,
        verification_status_mapping=verification_status_mapping,
        content_store=content_store,
        sheet_writer=sheet_writer,
        dry_run=dry_run,
    )

    counts = run.counts or {}
    discovered = counts.get("discovered", 0)
    duplicates = counts.get("duplicates", 0)
    exportable = sum((counts.get("assigned") or {}).values())
    record_location_coverage_stats(
        conn, location,
        businesses_discovered=discovered,
        canonical_leads_created=max(discovered - duplicates, 0),
        duplicates=duplicates,
        suppressed=counts.get("suppressed", 0),
        unmatched=counts.get("unmatched", 0),
        exportable=exportable,
        run_id=run.run_id,
    )
    mark_location_completed(conn, location)

    return LocationSourcingCycleResult(
        location=location, run=run, status="sourced",
        sourced_scopes=list(plan.sourced_scopes), skipped_scopes=list(plan.skipped_scopes),
    )


# =============================================================================
# 2026-09-21 "bounded/resumable geographic sourcing" addition. ADDITIVE:
# run_location_sourcing_cycle() above is UNCHANGED and remains fully valid —
# some future caller with a genuinely small industry count may still prefer
# its simpler all-at-once shape. This is the SAFE entrypoint real production
# scheduling should use instead: it processes at most `max_units_per_run`
# canonical-industry units per call, persists each unit's completion
# immediately (leadgen/storage/repository.py location_industry_units table)
# BEFORE attempting the next one, and only marks the whole location
# `completed` once every one of its units is done — never after just one
# bounded batch. A crash mid-batch loses at most the ONE unit that was
# in flight; every unit completed before it stays completed, so the next
# invocation (dry-run or live) resumes with only the genuinely remaining
# units, never re-processing (and never re-spending provider credits on)
# ones already done.
# =============================================================================


@dataclass
class BoundedLocationSourcingCycleResult:
    """One bounded batch's outcome. `status`:
      "no_location_selected"  - every configured state/location is
                                 completed/blocked (or none configured)
      "no_mapped_industries"  - the selected location has no source-
                                 mappable industry at all right now
      "no_pending_units"      - every unit for this location was ALREADY
                                 completed by a prior run; the location is
                                 marked completed now if it wasn't already
                                 (self-healing a run that crashed after its
                                 last unit but before this final check)
      "sourced"                - this batch processed 1+ pending units;
                                 units_pending_remaining says whether more
                                 batches are still needed
      "completed"              - this batch processed the LAST remaining
                                 unit(s) and the location is now marked
                                 completed (only ever set when dry_run is
                                 False - see module docstring above)"""

    location: LocationCoverage | None
    status: str = "no_location_selected"
    run_ids: list[str] = field(default_factory=list)
    units_processed_this_run: list[str] = field(default_factory=list)
    units_pending_remaining: int = 0
    sourced_scopes: list[str] = field(default_factory=list)
    skipped_scopes: list[str] = field(default_factory=list)


def run_bounded_location_sourcing_cycle(
    conn: sqlite3.Connection,
    location_config: LocationCoverageConfig,
    source_adapter_factory,
    *,
    campaigns: list[Campaign],
    pipeline_config: PipelineConfig,
    cost_policy: CostPolicyConfig,
    data_policy: DataPolicyConfig,
    enrichment_provider_name: str,
    enrichment_provider: EnrichmentProvider,
    verification_provider_name: str,
    verification_provider: VerificationProvider,
    verification_status_mapping: dict[str, str],
    content_store: ContentStore,
    sheet_writer: SheetWriter,
    max_units_per_run: int,
    dry_run: bool | None = None,
) -> BoundedLocationSourcingCycleResult:
    """The bounded, resumable, checkpoint-per-industry geographic sourcing
    cycle (this task's items 1-4). `max_units_per_run` is REQUIRED and must
    be a positive integer — there is deliberately no "unbounded" default
    here; the caller (scripts/run_location_sourcing_cycle.py) is what
    enforces "reject an unbounded first live run" by requiring an operator
    to pass an explicit, small value.

    Checkpoint persistence (leadgen/storage/repository.py's
    location_industry_units table, and the final mark_location_completed()
    call) only happens when dry_run is False — a dry run still performs
    the SAME real, bounded sourcing/enrichment/verification work (existing
    convention: there is no "--dry-run that skips sourcing"), but never
    advances the persisted per-unit/location checkpoint, so repeatedly
    validating via --dry-run can never accidentally lock a location out of
    being genuinely completed later."""
    if max_units_per_run < 1:
        raise ValueError(f"max_units_per_run must be >= 1, got {max_units_per_run!r}")

    effective_dry_run = pipeline_config.dry_run_default if dry_run is None else dry_run

    location = select_next_sourcing_location(conn, location_config)
    if location is None:
        return BoundedLocationSourcingCycleResult(location=None, status="no_location_selected")

    plan = source_adapter_factory(location)

    for skipped in plan.skipped_scopes:
        repository.insert_processing_error(
            conn,
            ProcessingError(
                stage="sourcing",
                error_type="industry_scope_not_sourceable",
                timestamp=now_iso(),
                message=(
                    f"relevant_but_currently_unsourceable: canonical campaign industry {skipped!r} "
                    f"remains a valid, approved ICP industry but has no confirmed provider taxonomy "
                    f"mapping and no confirmed permitted public source, so it was NOT sourced at "
                    f"{location.city_or_area}, {location.state} - deliberately skipped rather than "
                    "searched without an industry filter or via an unconfirmed/invented source"
                ),
                retryable=False,
            ),
        )

    if not plan.adapters:
        repository.insert_processing_error(
            conn,
            ProcessingError(
                stage="sourcing",
                error_type="no_mapped_sourcing_industries",
                timestamp=now_iso(),
                message=(
                    f"no canonical campaign industry has a confirmed provider taxonomy mapping, so "
                    f"nothing could be sourced at {location.city_or_area}, {location.state}; the "
                    "location stays in_progress for a later cycle rather than being marked completed"
                ),
                retryable=False,
            ),
        )
        return BoundedLocationSourcingCycleResult(
            location=location, status="no_mapped_industries", skipped_scopes=list(plan.skipped_scopes),
        )

    # plan.sourced_scopes and plan.adapters are guaranteed the same length,
    # same order - both built from the same `for canonical, _ in combined.
    # mapped` iteration (leadgen/sourcing/company_discovery.py's
    # IndustrySourcingPlan.sourced_scopes property, leadgen/sourcing/
    # hunter_location_source.py's plan_fallback_aware_sourcing_for_location()).
    industry_by_adapter = list(zip(plan.sourced_scopes, plan.adapters))

    assert location.id is not None  # select_next_sourcing_location() always returns a persisted row
    repository.ensure_location_industry_units(conn, location.id, plan.sourced_scopes)
    pending_names = {
        u.canonical_industry for u in repository.list_location_industry_units(conn, location.id, status="pending")
    }

    if not pending_names:
        # Every unit already completed by a prior run - self-heal the
        # location's own completion flag if it somehow wasn't set yet
        # (e.g. the run that finished the last unit crashed right after,
        # before reaching this check).
        if effective_dry_run:
            return BoundedLocationSourcingCycleResult(
                location=location, status="no_pending_units",
                sourced_scopes=list(plan.sourced_scopes), skipped_scopes=list(plan.skipped_scopes),
            )
        if location.coverage_status != "completed":
            location = mark_location_completed(conn, location)
        return BoundedLocationSourcingCycleResult(
            location=location, status="no_pending_units",
            sourced_scopes=list(plan.sourced_scopes), skipped_scopes=list(plan.skipped_scopes),
        )

    # 2026-09-22 "campaign fulfillment must be deficit-driven" fix: WHICH
    # pending units get today's max_units_per_run budget must be informed
    # by which campaigns actually still need leads, not a fixed alphabetical
    # order (leadgen/sourcing/company_discovery.py's IndustrySourcingPlan.
    # sourced_scopes is always alphabetically sorted) — a real scheduled
    # production run confirmed the alphabetically-first industry got
    # processed every day regardless of whether it served the campaigns
    # that actually had a deficit, while campaigns whose ICP industries
    # happen to sort later never got touched. Ranks the pending industries
    # by the sum of TODAY's remaining daily deficit across every active
    # campaign whose icp_rules.industry_in includes that industry (ties
    # broken by the existing alphabetical order, via a stable sort) —
    # this NEVER changes which industries are sourceable (still exactly
    # config/*_industry_mapping.yaml's confirmed mappings) or which
    # campaigns a lead qualifies for (router.py, unchanged) - it only
    # changes the ORDER a bounded run spends its allowed capacity in, so
    # a genuinely deficient campaign's industries are reached first.
    # 2026-09-08 "continuous campaign-coverage/replenishment" fix: which
    # pending unit gets today's bounded budget is now RESERVE-AWARE
    # (target_tracking.compute_sourcing_deficits(), item 11 "a campaign
    # below its reserve must remain an active replenishment priority") -
    # previously this ranked purely by today's exact daily_remaining, so a
    # campaign that had already met today's export target (but still had
    # zero buffer for tomorrow) was never prioritized here even though it
    # genuinely still needed more sourcing. Only THIS ranking changes -
    # which industries are sourceable and which campaigns a lead qualifies
    # for are completely unaffected.
    campaign_deficits = target_tracking.compute_sourcing_deficits(conn, campaigns, pipeline_config)
    industries_by_campaign_industry: dict[str, list[str]] = {}
    for c in campaigns:
        if not c.active:
            continue
        for industry in c.icp_rules.industry_in or []:
            industries_by_campaign_industry.setdefault(industry, []).append(c.campaign_id)

    def _deficit_score(industry: str) -> int:
        return sum(max(campaign_deficits.get(cid, 0), 0) for cid in industries_by_campaign_industry.get(industry, []))

    ordered_pending = sorted(
        (pair for pair in industry_by_adapter if pair[0] in pending_names),
        key=lambda pair: -_deficit_score(pair[0]),
    )
    batch = ordered_pending[:max_units_per_run]

    result = BoundedLocationSourcingCycleResult(
        location=location, status="sourced",
        sourced_scopes=list(plan.sourced_scopes), skipped_scopes=list(plan.skipped_scopes),
    )

    for industry, adapter in batch:
        run = run_pipeline(
            conn,
            source_adapters=[adapter],
            campaigns=campaigns,
            pipeline_config=pipeline_config,
            cost_policy=cost_policy,
            data_policy=data_policy,
            enrichment_provider_name=enrichment_provider_name,
            enrichment_provider=enrichment_provider,
            verification_provider_name=verification_provider_name,
            verification_provider=verification_provider,
            verification_status_mapping=verification_status_mapping,
            content_store=content_store,
            sheet_writer=sheet_writer,
            dry_run=effective_dry_run,
        )
        result.run_ids.append(run.run_id)
        result.units_processed_this_run.append(industry)

        counts = run.counts or {}
        discovered = counts.get("discovered", 0)
        duplicates = counts.get("duplicates", 0)
        location = record_location_coverage_stats(
            conn, location,
            businesses_discovered=discovered,
            canonical_leads_created=max(discovered - duplicates, 0),
            duplicates=duplicates,
            suppressed=counts.get("suppressed", 0),
            unmatched=counts.get("unmatched", 0),
            exportable=sum((counts.get("assigned") or {}).values()),
            run_id=run.run_id,
        )

        if not effective_dry_run:
            # Persist THIS unit's completion immediately, before the next
            # unit in the batch is even attempted - the actual resumability
            # guarantee (this task's item 2: "persists progress after each
            # successfully processed unit").
            repository.mark_location_industry_unit_completed(conn, location.id, industry, run_id=run.run_id)

    if effective_dry_run:
        return result

    remaining = repository.count_pending_location_industry_units(conn, location.id)
    result.units_pending_remaining = remaining
    if remaining == 0:
        location = mark_location_completed(conn, location)
        result.location = location
        result.status = "completed"
    return result


# =============================================================================
# 2026-09-08 "USA-wide campaign-demand-driven sourcing" task — the SECOND,
# SEPARATE sourcing entry point this project now has, alongside run_
# bounded_location_sourcing_cycle() above.
#
# ROOT CAUSE this fixes: run_bounded_location_sourcing_cycle() (and the
# select_next_sourcing_location() state machine it uses) advances to the
# NEXT configured city only once EVERY confirmed-mapped industry at the
# CURRENT city is "completed" — a real, deliberate design for BROAD,
# comprehensive coverage-building (the scheduled 08:00 cycle's job). But a
# real production run showed the cost of that when a SPECIFIC campaign's
# own industry (e.g. "Candles & Home Fragrance") turns out to have zero
# real inventory at the one city tried so far: that campaign stays stuck
# with a real, unmet daily deficit for as long as it takes the broad cycle
# to work through every OTHER unrelated industry at that same city first
# (potentially many scheduled runs) — even though a DIFFERENT city might
# have real, legitimate candidates for exactly that campaign's industry
# right now. Confirmed real, live evidence (2026-09-07/08 manual runs):
# Los Angeles alone left camp-06/camp-07/camp-08 at zero net new leads
# across repeated, real, honest attempts.
#
# THE FIX: geographic coverage state (location_coverage/location_industry_
# units — WHERE has sourcing looked) and campaign demand (target_tracking's
# daily deficits — WHICH campaigns still need leads) are related but
# SEPARATE concerns, and must be composable rather than one blocking the
# other. This function walks the FULL configured location sequence
# (leadgen.sourcing.location_coverage.list_all_configured_locations_in_
# order() — config-driven, never a hard-coded city list) for ONLY the
# target campaigns' own industries, completely independent of the single
# global "active location" pointer run_bounded_location_sourcing_cycle()
# uses — it NEVER activates a state, NEVER marks a whole location
# 'completed' (that remains exclusively run_bounded_location_sourcing_
# cycle()'s job, since THIS function only ever touches a SUBSET of a
# location's real industries), and NEVER discards or resets Los Angeles's
# own real progress (repository.sync_location_coverage() is INSERT-only).
# It reuses the EXACT SAME real pipeline (run_pipeline()), the EXACT SAME
# checkpoint table (location_industry_units, via the EXACT SAME mark_
# location_industry_unit_completed()) — so a unit this function completes
# is never re-sourced later by the broad cycle either, and vice versa —
# and the EXACT SAME cost_policy/quota gates every other real call in this
# project already goes through. No new state system, no new safety gate,
# no relaxed qualification/verification/suppression rule.
# =============================================================================


@dataclass
class CampaignDeficitUnitOutcome:
    """One (location, industry) unit's real, classified outcome — this
    task's item 2 requirement: 'the pipeline must distinguish' these
    conditions, never collapse them into one generic failure. Built
    entirely from already-recorded real data (RunCounters + processing_
    errors), never invented."""

    location_label: str
    industry: str
    run_id: str
    outcome: str
    discovered: int
    exported: int


@dataclass
class CampaignDeficitSourcingCycleResult:
    """One campaign-demand-driven sourcing cycle's outcome. `status`:
      "no_deficit"           - none of the target campaigns had a real,
                                unmet deficit at call time; nothing was
                                sourced (a legitimate, zero-cost no-op)
      "satisfied"            - every target campaign's deficit reached
                                zero during this cycle
      "bounded_stop"         - max_units_total or max_locations was
                                reached with a genuine deficit still
                                remaining for at least one target campaign
      "provider_stop"        - (2026-10-24) a unit could not search because
                               the paid budget / every contact-discovery
                               provider refused; the walk stopped instead of
                               spending further units on the same refusal
      "coverage_exhausted"   - every configured location's units for the
                                target industries were attempted (none
                                pending anywhere) and a deficit still
                                remains — a real, honest shortfall, not a
                                bug; config/location_coverage.yaml needs a
                                human to add more real locations"""

    target_campaign_ids: list[str]
    status: str
    run_ids: list[str] = field(default_factory=list)
    locations_visited: list[str] = field(default_factory=list)
    units: list[CampaignDeficitUnitOutcome] = field(default_factory=list)
    starting_deficits: dict[str, int] = field(default_factory=dict)
    final_deficits: dict[str, int] = field(default_factory=dict)


def _classify_campaign_deficit_unit_outcome(
    run_counts: dict, errors: list[ProcessingError], unit_leads: list[Lead]
) -> str:
    """Best-effort real classification (mirrors leadgen/campaigns/
    target_tracking.py's own documented best-effort shortfall-reason
    discipline) — reads only what actually happened (RunCounters,
    processing_errors, and the real leads this one unit created), never
    invents a reason beyond the real recorded evidence.

    `unit_leads` matters specifically for verification: a merely "risky"/
    "unknown" real verification result is a SUCCESSFUL provider call that
    simply didn't produce a "verified" verdict — leadgen/verification/
    email_verify.py only records a processing_errors row for a genuine
    provider-call FAILURE (blocked/unavailable/quota), never for a
    completed-but-non-verified verdict — so the real lead's own
    email_verification_status is the only honest signal for that case."""
    if (run_counts.get("exported") or 0) > 0:
        return "exported"

    errors_by_stage: dict[str, set[str]] = {}
    for e in errors:
        errors_by_stage.setdefault(e.stage, set()).add(e.error_type)

    company_discovery_errors = errors_by_stage.get("company_discovery", set())
    discovered = run_counts.get("discovered") or 0

    if discovered == 0:
        if "blocked_by_cost_policy" in company_discovery_errors:
            return "provider_blocked_by_cost_policy"
        if "quota_exhausted" in company_discovery_errors:
            return "provider_quota_exhausted"
        if company_discovery_errors & {"unavailable", "provider_exception"}:
            return "provider_unavailable"
        if "no_domain_available" in company_discovery_errors:
            return "domain_unavailable"
        # 2026-10-24 real misclassification: companies WERE found but every
        # contact-discovery provider was out (Hunter quota, Apify run cap /
        # paid budget) - that is not "no qualifying businesses", the search
        # simply could not finish. Both are retryable (unit stays pending).
        if errors_by_stage.get("apify_paid_budget"):
            return "paid_budget_exhausted"
        contact_down = {
            e.provider for e in errors
            if e.stage == "contact_discovery"
            and e.error_type in {"quota_exhausted", "quota_insufficient", "unavailable", "rate_limited", "unauthorized"}
        }
        if {"hunter_domain_search", "apify_contact_discovery"} <= contact_down:
            return "contact_discovery_unavailable"
        return "no_qualifying_businesses_found"

    # Real companies were found but nothing was exported — narrow down why.
    if "no_domain_available" in company_discovery_errors:
        return "domain_unavailable"
    if errors_by_stage.get("suppression") or any(l.suppressed for l in unit_leads):
        return "suppressed"
    attempted_verification = [l for l in unit_leads if l.email_verification_status not in (None, "")]
    if attempted_verification and not any(l.email_verification_status == "verified" for l in attempted_verification):
        return "verification_failure"
    if errors_by_stage.get("email_verification"):
        return "verification_failure"
    # Companies existed (discovered > 0) but none produced a usable,
    # verified, exported lead, and none of the more specific categories
    # above apply — the honest, most likely remaining explanation given
    # this project's real chain is that no source could produce a usable
    # contact (this covers both an empty contact-discovery result and a
    # "found a contact, no confirmed email" case equally, since neither
    # is a distinct provider error by itself — CLAUDE.md: empty is not a
    # failure).
    return "no_usable_contact"


def run_campaign_deficit_driven_sourcing_cycle(
    conn: sqlite3.Connection,
    location_config: LocationCoverageConfig,
    source_adapter_factory,
    *,
    campaigns: list[Campaign],
    target_campaign_ids: list[str] | None,
    pipeline_config: PipelineConfig,
    cost_policy: CostPolicyConfig,
    data_policy: DataPolicyConfig,
    enrichment_provider_name: str,
    enrichment_provider: EnrichmentProvider,
    verification_provider_name: str,
    verification_provider: VerificationProvider,
    verification_status_mapping: dict[str, str],
    content_store: ContentStore,
    sheet_writer: SheetWriter,
    max_units_total: int,
    max_locations: int,
    dry_run: bool | None = None,
) -> CampaignDeficitSourcingCycleResult:
    """See module comment above this function for the full rationale.

    `source_adapter_factory` has the EXACT SAME shape as run_bounded_
    location_sourcing_cycle()'s own (location -> LocationSourcingPlan) —
    the CALLER is responsible for building it scoped to the SAME target
    campaigns (e.g. via scripts/run_location_sourcing_cycle.py's own
    _build_location_source_adapter_factory(cost_policy, target_campaigns,
    ...)), exactly like the existing manual replenishment script already
    does — this function does not re-derive that scoping itself, it only
    orchestrates WHERE (which configured locations) that already-scoped
    factory gets called against, and WHEN to stop.

    `campaigns` (the FULL, real, active campaign list — never just the
    target subset) is used for run_pipeline()'s own routing/multi-campaign
    eligibility (CLAUDE.md §3) — a company legitimately matching an
    UNTARGETED campaign too still gets that real assignment, exactly as
    every other sourcing path in this project already guarantees.

    2026-09-08 "continuous campaign-coverage/replenishment" fix (item 4/11,
    inventory/reserve buffer): "deficit" throughout this function now means
    target_tracking.compute_sourcing_deficits()'s RESERVE-AWARE figure, not
    plain daily_remaining — a campaign that already met today's exact
    export target but still has a thin future-cycle buffer
    (usable_inventory < reserve_target, config/pipeline.yaml's
    inventory_reserve_multiplier) still counts as having a real deficit
    here and remains an active sourcing priority, per CLAUDE.md item 11
    ("a campaign below its reserve must remain an active replenishment
    priority... one campaign with abundant inventory must never consume
    the sourcing budget while another live campaign with zero inventory is
    ignored" — the per-campaign, per-unit ordering below already
    guarantees the second half of that). `target_campaign_ids=None`
    resolves to every ACTIVE campaign with sourcing_deficit > 0 right now —
    "and other camps" (not just camp-05..08) are included automatically,
    never hardcoded here.

    `max_units_total` / `max_locations` are both REQUIRED, bounded stops —
    there is deliberately no unbounded default (same "controlled-live
    safeguard" discipline as run_bounded_location_sourcing_cycle()'s own
    max_units_per_run)."""
    if max_units_total < 1:
        raise ValueError(f"max_units_total must be >= 1, got {max_units_total!r}")
    if max_locations < 1:
        raise ValueError(f"max_locations must be >= 1, got {max_locations!r}")

    effective_dry_run = pipeline_config.dry_run_default if dry_run is None else dry_run

    all_campaigns_by_id = {c.campaign_id: c for c in campaigns}
    # 2026-09-08 "continuous campaign-coverage/replenishment" fix: RESERVE-
    # AWARE (target_tracking.compute_sourcing_deficits(), item 4/11) - a
    # campaign that already met today's exact export target but still has
    # a thin future-cycle buffer (usable_inventory < reserve_target) is
    # still treated as having a real, active deficit here. compute_daily_
    # deficits() itself is untouched and still what OUTREACH selection
    # uses (see that function's own docstring) - the reserve only ever
    # widens WHERE SOURCING looks, never which lead gets picked for
    # today's outreach.
    starting_deficits = target_tracking.compute_sourcing_deficits(conn, campaigns, pipeline_config)

    if target_campaign_ids is not None:
        targets = [all_campaigns_by_id[cid] for cid in target_campaign_ids if cid in all_campaigns_by_id]
    else:
        targets = [c for c in campaigns if c.active and starting_deficits.get(c.campaign_id, 0) > 0]

    resolved_target_ids = [c.campaign_id for c in targets]
    result = CampaignDeficitSourcingCycleResult(
        target_campaign_ids=resolved_target_ids, status="no_deficit",
        starting_deficits={cid: starting_deficits.get(cid, 0) for cid in resolved_target_ids},
        final_deficits={cid: starting_deficits.get(cid, 0) for cid in resolved_target_ids},
    )
    if not targets or all(starting_deficits.get(c.campaign_id, 0) <= 0 for c in targets):
        return result

    target_industries = set()
    for c in targets:
        target_industries.update(c.icp_rules.industry_in or [])

    locations = list_all_configured_locations_in_order(conn, location_config)
    # 2026-10-24 yield-aware order: a location whose real searches have
    # already produced QUALIFIED leads (search_yield_log) is visited first;
    # every other location keeps its configured order. Stable - nothing is
    # skipped, only the order changes.
    qualified_by_location = repository.location_qualified_yield(conn)
    locations = sorted(
        locations, key=lambda loc: 0 if qualified_by_location.get(loc.id or -1, 0) > 0 else 1,
    )

    units_processed_total = 0
    locations_visited_count = 0

    # 2026-09-10 "fair campaign sourcing allocation" fix (real production
    # incident 2026-09-09: camp-01-04's pending backlog at Los Angeles
    # consumed the ENTIRE max_units_total budget before camp-05-08 - whose
    # own LA-side industries were already complete - ever got a chance to
    # advance to their own next configured city). Every campaign in
    # `resolved_target_ids` is tracked here; once a campaign has received
    # `pipeline_config.min_sourcing_units_per_deficient_campaign` real
    # units OR its own deficit reaches zero, it stops counting toward "a
    # campaign still needs its floor met" - until then, NO other campaign
    # may consume "bonus" capacity beyond ITS OWN floor at a location that
    # has nothing to offer the still-unserved campaign(s) (see the
    # per-location split into `serves_below_floor` / `serves_above_floor_
    # only` below). A campaign whose OWN configured industries genuinely
    # have no pending work anywhere is not "starved" by this - it simply
    # has no work to receive (an honest, distinct outcome from being
    # crowded out by another campaign's backlog).
    floor = max(pipeline_config.min_sourcing_units_per_deficient_campaign, 0)
    units_consumed_by_campaign: dict[str, int] = {cid: 0 for cid in resolved_target_ids}
    target_industries_by_campaign: dict[str, list[str]] = {}
    campaign_industries: dict[str, list[str]] = {}
    for c in targets:
        campaign_industries[c.campaign_id] = list(c.icp_rules.industry_in or [])
        for industry in c.icp_rules.industry_in or []:
            target_industries_by_campaign.setdefault(industry, []).append(c.campaign_id)

    def _has_any_pending_work_anywhere(cid: str) -> bool:
        # 2026-09-10 second-order fix to the fair-allocation mechanism
        # itself, found during real production validation: a campaign
        # that can NEVER reach its own floor (its industries are
        # genuinely, fully coverage_exhausted everywhere - a real, honest
        # outcome, e.g. camp-07's Candles & Home Fragrance after an
        # exhaustive prior sweep) must not be allowed to indefinitely
        # count as "below floor" - doing so would block EVERY other
        # location's real, legitimate work for OTHER still-deficient
        # campaigns forever, waiting for a floor that can never be met.
        #
        # A real pending unit anywhere is the strongest signal ("yes,
        # reachable"). Zero pending is ambiguous on its own though: it
        # could mean genuinely exhausted (every configured location has
        # been checked, none pending) OR simply "nothing has looked here
        # yet" (a location this walk - or any prior one - has never even
        # been seeded for this industry, e.g. a brand-new campaign/
        # industry pairing). Comparing the seeded-location count against
        # the FULL configured location count distinguishes the two: only
        # when literally every configured location has already been
        # checked at least once do we treat zero pending as real
        # exhaustion, never as an assumption from partial information.
        industries = campaign_industries.get(cid, [])
        if repository.count_pending_location_industry_units_for_industries(conn, industries) > 0:
            return True
        seeded = repository.count_seeded_locations_for_industries(conn, industries)
        return seeded < len(locations)

    def _campaigns_below_floor(campaign_deficits: dict[str, int]) -> set[str]:
        return {
            cid for cid in resolved_target_ids
            if units_consumed_by_campaign[cid] < floor
            and campaign_deficits.get(cid, 0) > 0
            and _has_any_pending_work_anywhere(cid)
        }

    def _current_deficits_satisfied() -> bool:
        fresh = target_tracking.compute_sourcing_deficits(conn, campaigns, pipeline_config)
        result.final_deficits = {cid: fresh.get(cid, 0) for cid in resolved_target_ids}
        return all(v <= 0 for v in result.final_deficits.values())

    last_unit_outcome = {"value": None}

    def _run_one_unit(location, location_label: str, industry: str, adapter):
        nonlocal units_processed_total
        unit_started_at = now_iso()
        run = run_pipeline(
            conn,
            source_adapters=[adapter],
            campaigns=campaigns,
            pipeline_config=pipeline_config,
            cost_policy=cost_policy,
            data_policy=data_policy,
            enrichment_provider_name=enrichment_provider_name,
            enrichment_provider=enrichment_provider,
            verification_provider_name=verification_provider_name,
            verification_provider=verification_provider,
            verification_status_mapping=verification_status_mapping,
            content_store=content_store,
            sheet_writer=sheet_writer,
            dry_run=effective_dry_run,
        )
        units_processed_total += 1
        result.run_ids.append(run.run_id)

        counts = run.counts or {}
        discovered = counts.get("discovered", 0)
        duplicates = counts.get("duplicates", 0)
        location = record_location_coverage_stats(
            conn, location,
            businesses_discovered=discovered,
            canonical_leads_created=max(discovered - duplicates, 0),
            duplicates=duplicates,
            suppressed=counts.get("suppressed", 0),
            unmatched=counts.get("unmatched", 0),
            exportable=sum((counts.get("assigned") or {}).values()),
            run_id=run.run_id,
        )

        # Company/contact-discovery-stage errors are recorded with
        # run_id=None (the source adapter was built by the CALLER,
        # before this run's own run_id existed — the exact same
        # architecture run_bounded_location_sourcing_cycle()'s own
        # adapters already have) — a plain run_id filter would miss
        # them entirely. Lead-level errors (email_verification,
        # suppression) DO carry the real run_id (recorded inside
        # _process_one(), which has it). Combining both by run_id OR
        # (run_id is None AND recorded during this unit's own window)
        # captures every real error this specific unit produced,
        # without misattributing an EARLIER unit's run_id=None errors.
        unit_errors = [
            e for e in repository.list_processing_errors(conn)
            if e.run_id == run.run_id or (e.run_id is None and e.timestamp and e.timestamp >= unit_started_at)
        ]
        unit_leads = [l for l in repository.list_leads(conn) if l.created_at and l.created_at >= unit_started_at]
        outcome = _classify_campaign_deficit_unit_outcome(counts, unit_errors, unit_leads)
        result.units.append(CampaignDeficitUnitOutcome(
            location_label=location_label, industry=industry, run_id=run.run_id, outcome=outcome,
            discovered=discovered, exported=counts.get("exported", 0),
        ))

        for cid in target_industries_by_campaign.get(industry, []):
            if cid in units_consumed_by_campaign:
                units_consumed_by_campaign[cid] += 1

        last_unit_outcome["value"] = outcome
        if not effective_dry_run:
            # 2026-10-24: every attempt and its real yield is recorded; a
            # unit whose search never really happened (provider outage,
            # contact discovery blocked, paid budget refused -
            # repository.RETRYABLE_UNIT_OUTCOMES) stays PENDING and is
            # retried, instead of being closed as if it had been searched.
            repository.record_location_unit_attempt(conn, location.id, industry, outcome=outcome, run_id=run.run_id)
            repository.record_search_yield(
                conn, search_kind="location_unit", outcome=outcome, run_id=run.run_id,
                location_coverage_id=location.id, location_label=location_label, canonical_industry=industry,
                discovered=discovered, duplicates=duplicates,
                qualified_leads=repository.qualified_leads_for_run(conn, run.run_id),
                exported=counts.get("exported", 0) if isinstance(counts.get("exported", 0), int) else 0,
            )
        if not effective_dry_run and outcome not in repository.RETRYABLE_UNIT_OUTCOMES:
            # Same real checkpoint table/function run_bounded_location_
            # sourcing_cycle() uses - a unit either function completes
            # is never re-sourced by the other one either.
            repository.mark_location_industry_unit_completed(conn, location.id, industry, run_id=run.run_id)
            # Deliberately NEVER calls mark_location_completed() here -
            # this function only ever processes a SUBSET (the target
            # campaigns' own industries) of a location's real mapped
            # set; only run_bounded_location_sourcing_cycle()'s
            # comprehensive pass is ever allowed to decide a location
            # is fully done.
        return location

    for location in locations:
        if location.coverage_status == "blocked":
            continue  # a human explicitly blocked this location - never overridden here
        if units_processed_total >= max_units_total or locations_visited_count >= max_locations:
            result.status = "bounded_stop"
            return result

        plan = source_adapter_factory(location)
        if not plan.adapters:
            continue  # nothing sourceable for the target industries at this location - move on

        location_label = f"{location.state}/{location.city_or_area}"

        assert location.id is not None
        repository.ensure_location_industry_units(conn, location.id, plan.sourced_scopes)
        pending_units = repository.list_location_industry_units(conn, location.id, status="pending")
        industry_by_adapter = dict(zip(plan.sourced_scopes, plan.adapters))
        # 2026-10-28: units that keep failing on a retryable outcome are
        # skipped during their cooldown (still pending, retried afterwards)
        # so one stuck unit no longer stops the walk on every pass.
        deferred = repository.deferred_location_unit_industries(
            conn, location.id, retry_limit=pipeline_config.location_unit_retry_limit,
            since_iso=(datetime.now(timezone.utc)
                       - timedelta(days=pipeline_config.location_unit_retry_cooldown_days)).isoformat(),
        )
        pending_target_units = [
            (u.canonical_industry, industry_by_adapter[u.canonical_industry])
            for u in pending_units
            if u.canonical_industry in target_industries and u.canonical_industry in industry_by_adapter
            and u.canonical_industry not in deferred
        ]
        # 2026-10-23 real production fix: a location with NO pending unit
        # for the target campaigns' industries (e.g. Los Angeles / San
        # Diego, fully swept for camp-01-04) used to count toward
        # max_locations anyway - so the scheduled --max-locations 4 was
        # spent every day re-visiting the first four, already-done cities
        # and the walk never reached the 340 pending units further down
        # the configured order (0-2 units/day since 2026-10-14). Such a
        # location is skipped without counting; max_units_total, and every
        # provider/cost cap, still bound the real work exactly as before.
        if not pending_target_units:
            continue
        locations_visited_count += 1
        result.locations_visited.append(location_label)

        industries_by_campaign_industry: dict[str, list[str]] = {}
        for c in campaigns:
            if not c.active:
                continue
            for industry in c.icp_rules.industry_in or []:
                industries_by_campaign_industry.setdefault(industry, []).append(c.campaign_id)

        # Live-reevaluated fair-allocation loop: below_floor is re-derived
        # BEFORE every single unit pick (not just once per location) - a
        # campaign can cross its own floor mid-location (e.g. after its
        # first unit here), and the moment that happens its OTHER pending
        # units at this SAME location must stop looking "urgent" relative
        # to a different campaign that still has nothing pending here at
        # all. `remaining` is this location's own working list; once no
        # remaining unit here serves a still-under-floor campaign, this
        # location is deliberately left alone (`break`) so the outer loop
        # advances to the next configured location instead of spending
        # bonus capacity here first - exactly the real 2026-09-09
        # production fix (camp-01-04's LA backlog no longer crowds out
        # camp-05-08's own next-city work before they get their floor).
        remaining = list(pending_target_units)
        while remaining:
            if units_processed_total >= max_units_total:
                result.status = "bounded_stop"
                return result

            campaign_deficits = target_tracking.compute_sourcing_deficits(conn, campaigns, pipeline_config)

            def _deficit_score(industry: str, _cd=campaign_deficits, _map=industries_by_campaign_industry) -> int:
                return sum(max(_cd.get(cid, 0), 0) for cid in _map.get(industry, []))

            below_floor = _campaigns_below_floor(campaign_deficits)
            if below_floor:
                eligible = [
                    pair for pair in remaining
                    if below_floor.intersection(target_industries_by_campaign.get(pair[0], []))
                ]
                if not eligible:
                    # Nothing left at THIS location can help a still-
                    # under-floor campaign - defer the rest of this
                    # location's backlog and move on to the next one.
                    break
            else:
                # Every target campaign has either met its own floor or
                # already has zero deficit - open season, same as the
                # original unrestricted deficit-score behavior.
                eligible = remaining

            eligible.sort(key=lambda pair: -_deficit_score(pair[0]))
            industry, adapter = eligible[0]
            remaining.remove((industry, adapter))

            location = _run_one_unit(location, location_label, industry, adapter)

            if _current_deficits_satisfied():
                result.status = "satisfied"
                return result
            if last_unit_outcome["value"] in ("paid_budget_exhausted", "contact_discovery_unavailable"):
                # 2026-10-24: every further unit would hit the same refusal -
                # stop now (bounded, no wasted unit attempts); the unit stays
                # pending and is retried on the next pass/day.
                result.status = "provider_stop"
                return result

        # This location's eligible pending target-industry units are
        # exhausted (or deliberately deferred to protect fairness) -
        # continue to the next configured location automatically (this
        # task's core requirement), never trapped waiting for THIS
        # location's unrelated OTHER industries to also complete.

    # Every configured location's units for the target industries have now
    # been attempted (or bounds were never hit) and at least one target
    # campaign still has a real deficit - genuine, honest coverage
    # exhaustion, not silently reported as success.
    _current_deficits_satisfied()
    result.status = "coverage_exhausted"
    return result


def is_temporarily_unverified(lead: Lead) -> bool:
    """2026-10-19 "free re-verification of stuck leads": True only for a
    lead whose LAST verification attempt failed purely because a provider
    was temporarily unavailable (network error, 5xx, rate limit, poll
    timeout) - i.e. no external provider ever gave a real verdict for it.

    Never True for a lead an external provider actually answered (a
    definitive verdict, or an inconclusive one like EmailAwesome UNKNOWN /
    CATCH_ALL - that is a real result, not something to keep retrying),
    nor for an already-verified, suppressed, duplicate or unmatched lead.
    Uses the stored verification chain (leads.email_verification_chain_json)
    - classify_chain_entry() works for entries written before outcome_class
    existed too."""
    from leadgen.verification.chained_verification import OUTCOME_TEMPORARILY_UNAVAILABLE, classify_chain_entry

    if lead.status in _SKIP_REPROCESSING_STATUSES or lead.status == "assigned" or lead.suppressed:
        return False
    if lead.email_verification_status not in ("unknown", "verification_failed"):
        return False
    external = [e for e in (lead.email_verification_chain or []) if e.get("provider") != "local_conservative_check"]
    # A real answer about THIS email = a provider actually responded with a
    # result (provider_status "available": definitive OR inconclusive, e.g.
    # EmailAwesome UNKNOWN/CATCH_ALL). A request the provider REJECTED
    # outright (invalid_request - e.g. Abstract's blanket HTTP 422 on every
    # call), a quota block, or a cost-policy block is NOT an answer about
    # this email and does not disqualify a retry.
    if any(e.get("provider_status") == "available" for e in external):
        return False
    return any((e.get("outcome_class") or classify_chain_entry(e)) == OUTCOME_TEMPORARILY_UNAVAILABLE for e in external)


def retry_temporarily_unverified_leads(
    conn: sqlite3.Connection,
    *,
    lead_ids: list[str],
    campaigns: list[Campaign],
    pipeline_config: PipelineConfig,
    cost_policy: CostPolicyConfig,
    verification_provider_name: str,
    verification_provider: VerificationProvider,
    verification_status_mapping: dict[str, str],
    content_store: ContentStore,
    sheet_writer: SheetWriter,
    dry_run: bool,
) -> Run:
    """Re-runs verification -> routing -> selection -> preparation -> export
    (the SAME _verify_route_and_export() tail every newly-sourced lead goes
    through) for already-sourced leads that is_temporarily_unverified().
    No sourcing, no enrichment, no new provider call except the
    verification chain itself. Leads failing is_temporarily_unverified()
    are skipped untouched. Recorded as its own run (counts_json cycle_type
    "reverification")."""
    repository.sync_campaigns(conn, campaigns)
    campaigns_by_id = {c.campaign_id: c for c in campaigns}
    run = start_run(conn, pipeline_version=pipeline_config.pipeline_version,
                    config_version=pipeline_config.pipeline_version, dry_run=dry_run)
    counters = RunCounters()
    skipped = 0
    try:
        for lead_id in lead_ids:
            lead = repository.get_lead(conn, lead_id)
            if lead is None or not is_temporarily_unverified(lead):
                skipped += 1
                continue
            counters.discovered += 1  # "reconsidered" - no new sourcing happened
            _verify_route_and_export(
                conn, lead, campaigns_by_id=campaigns_by_id, pipeline_config=pipeline_config,
                cost_policy=cost_policy, verification_provider_name=verification_provider_name,
                verification_provider=verification_provider, verification_status_mapping=verification_status_mapping,
                content_store=content_store, sheet_writer=sheet_writer, dry_run=dry_run, run_id=run.run_id,
                counters=counters,
            )
    except Exception:
        finish_run(conn, run, status="interrupted", counters=counters)
        raise
    run = finish_run(conn, run, status="completed", counters=counters)
    run.counts = {**run.counts, "cycle_type": "reverification", "reconsidered": counters.discovered, "skipped": skipped}
    repository.update_run(conn, run)
    return run


def list_verified_never_routed_lead_ids(conn: sqlite3.Connection) -> list[str]:
    """2026-10-20 recovery: verified, unsuppressed leads with candidate
    campaigns that were NEVER routed (no campaign_assignments row at all) -
    real case: a lead verified by the 2026-10-12 BounceVerify pilot script,
    which verified existing leads without routing them."""
    rows = conn.execute(
        "SELECT lead_id FROM leads l WHERE email_verification_status = 'verified' AND suppressed = 0 "
        "AND status = 'normalized' AND candidate_campaign_ids_json IS NOT NULL "
        "AND candidate_campaign_ids_json != '[]' "
        "AND NOT EXISTS (SELECT 1 FROM campaign_assignments a WHERE a.lead_id = l.lead_id) ORDER BY created_at"
    ).fetchall()
    return [row["lead_id"] for row in rows]


def _reroute_under_current_rules(
    conn: sqlite3.Connection,
    lead: Lead,
    campaigns_by_id: dict[str, Campaign],
    pipeline_config: PipelineConfig | None,
    *,
    run_id: str,
    cost_policy: CostPolicyConfig | None = None,
) -> Lead:
    """Recomputes Phase 1 candidates (all campaigns) and re-routes under the
    CURRENT rules - but only against campaigns this lead has NOT already
    been exported to, so a fresh "assigned" row can never sit on top of an
    "exported" pair and make it selectable again (export_lead() would block
    the duplicate row, but the pick would still waste the lead's one
    campaign for the cycle). Local only - no provider call."""
    exported_ids = {
        row["campaign_id"]
        for row in conn.execute(
            "SELECT campaign_id FROM export_records WHERE lead_id = ? AND status = 'exported'", (lead.lead_id,)
        )
    }
    lead = compute_and_store_candidates(conn, lead, list(campaigns_by_id.values()), run_id=run_id)
    # Empty candidates, not lead.status: compute_and_store_candidates() only
    # ever SETS "unmatched", so a lead unmatched by an older rule would
    # otherwise never be re-routed.
    if not lead.candidate_campaign_ids:
        return lead
    routable = {cid: c for cid, c in campaigns_by_id.items() if cid not in exported_ids}
    weights = pipeline_config.title_tier_weights if pipeline_config is not None else None
    if cost_policy is not None:
        lead = gather_business_evidence(conn, lead, list(campaigns_by_id.values()), cost_policy, run_id=run_id)
    return route_lead(conn, lead, routable, weights, run_id=run_id)


# RFC 2606 / RFC 6761 reserved names - pipeline self-test fixtures (e.g. the
# 2026-08-30 "ZZTEST ... @example-test-domain.invalid" smoke-test leads) live
# under these and are never worth a verification call.
_RESERVED_TEST_EMAIL_SUFFIXES = (".invalid", ".test", ".example", ".localhost", "@example.com", "@example.net", "@example.org")


def list_aged_out_reroutable_lead_ids(
    conn: sqlite3.Connection,
    campaigns: list[Campaign],
    pipeline_config: PipelineConfig,
) -> list[str]:
    """2026-10-23 recovery gap: a VERIFIED lead whose verification aged past
    the TTL is refused by outreach (CLAUDE.md §12A) - but nothing ever
    re-verified it, so it silently dropped out of supply for good. Returns
    such leads that would pass the CURRENT routing rules
    (router.passes_current_routing_rules - local, write-free) for at least
    one active campaign they are not already exported to (by lead_id OR by
    the same email), so a re-verification call is only spent where it can
    actually lead to a correct export."""
    from leadgen.campaigns.router import passes_current_routing_rules
    from leadgen.verification.email_verify import needs_verification

    ttl = pipeline_config.email_verification_ttl_days
    exported_pairs = {
        (row["lead_id"], row["campaign_id"])
        for row in conn.execute("SELECT lead_id, campaign_id FROM export_records WHERE status = 'exported'")
    }
    exported_emails = {
        (row["campaign_id"], row["email"])
        for row in conn.execute(
            "SELECT er.campaign_id, lower(l.verified_email) AS email FROM export_records er "
            "JOIN leads l ON l.lead_id = er.lead_id WHERE er.status = 'exported' AND l.verified_email IS NOT NULL"
        )
    }
    rows = conn.execute(
        "SELECT lead_id FROM leads WHERE email_verification_status = 'verified' AND suppressed = 0 "
        "AND status NOT IN ('duplicate', 'suppressed') ORDER BY created_at"
    ).fetchall()
    result = []
    for row in rows:
        lead = repository.get_lead(conn, row["lead_id"])
        email = (lead.verified_email or "").lower()
        if not email or email.endswith(_RESERVED_TEST_EMAIL_SUFFIXES) or not needs_verification(lead, ttl):
            continue
        sources = repository.list_lead_sources(conn, lead.lead_id)
        if any(
            (lead.lead_id, c.campaign_id) not in exported_pairs
            and (c.campaign_id, email) not in exported_emails
            and passes_current_routing_rules(lead, c, sources, pipeline_config.title_tier_weights)
            for c in campaigns
        ):
            result.append(lead.lead_id)
    return result


def recover_existing_eligible_leads(
    conn: sqlite3.Connection,
    *,
    campaigns: list[Campaign],
    pipeline_config: PipelineConfig,
    cost_policy: CostPolicyConfig,
    verification_provider_name: str,
    verification_provider: VerificationProvider,
    verification_status_mapping: dict[str, str],
    content_store: ContentStore,
    sheet_writer: SheetWriter,
    dry_run: bool,
    max_leads: int,
    run_outreach: bool = True,
) -> dict:
    """Bounded recovery of EXISTING records only - no sourcing, no
    enrichment (2026-10-20):
      1. re-verify (stale -> fresh) leads whose pairs a dry run stranded,
         so the outreach cycle's freshness guard can release them;
      2. route + export verified leads that were never routed, through the
         SAME _verify_route_and_export() tail as every new lead;
      3. run the normal outreach cycle (deficit-aware, one campaign per
         lead per cycle), which exports retained / released pairs.
    Every export still goes through export_lead()'s gate."""
    from leadgen.verification.email_verify import needs_verification

    ttl = pipeline_config.email_verification_ttl_days
    campaigns_by_id = {c.campaign_id: c for c in campaigns}
    repository.sync_campaigns(conn, campaigns)
    report = {"reverified": {}, "never_routed_processed": 0}

    stale_ids = []
    for lead_id in repository.list_lead_ids_with_dry_run_leftover_pairs(conn):
        lead = repository.get_lead(conn, lead_id)
        if lead and not lead.suppressed and lead.email_verification_status == "verified" and needs_verification(lead, ttl):
            stale_ids.append(lead_id)
    stale_ids = stale_ids[:max_leads]
    for lead_id in stale_ids:
        lead = verify_email(
            conn, repository.get_lead(conn, lead_id), provider_name=verification_provider_name,
            provider=verification_provider, cost_policy=cost_policy, status_mapping=verification_status_mapping,
            ttl_days=ttl, config_version=pipeline_config.pipeline_version,
        )
        report["reverified"][lead.email_verification_status] = report["reverified"].get(lead.email_verification_status, 0) + 1

    # 1b (2026-10-23): aged-out verified leads that would pass today's rules
    # for a campaign they are not yet in - free re-verification, then (only
    # if freshly verified) re-route under the current rules; the outreach
    # cycle below exports them through the normal gate. Bounded, and never
    # double-processes a lead step 1 already re-verified.
    aged_out = [i for i in list_aged_out_reroutable_lead_ids(conn, campaigns, pipeline_config) if i not in stale_ids]
    aged_out = aged_out[:max_leads]
    report["aged_out_reverified"] = {}
    if aged_out:
        reroute_run = start_run(conn, pipeline_version=pipeline_config.pipeline_version,
                                config_version=pipeline_config.pipeline_version, dry_run=dry_run)
        for lead_id in aged_out:
            lead = verify_email(
                conn, repository.get_lead(conn, lead_id), provider_name=verification_provider_name,
                provider=verification_provider, cost_policy=cost_policy, status_mapping=verification_status_mapping,
                ttl_days=ttl, config_version=pipeline_config.pipeline_version,
            )
            status = lead.email_verification_status
            report["aged_out_reverified"][status] = report["aged_out_reverified"].get(status, 0) + 1
            if not dry_run and status == "verified" and not lead.suppressed and not needs_verification(lead, ttl):
                _reroute_under_current_rules(conn, lead, campaigns_by_id, pipeline_config, run_id=reroute_run.run_id,
                                             cost_policy=cost_policy)
        reroute_run = finish_run(conn, reroute_run, status="completed", counters=RunCounters())
        reroute_run.counts = {**reroute_run.counts, "cycle_type": "recover_aged_out",
                              "reverified": report["aged_out_reverified"]}
        repository.update_run(conn, reroute_run)

    never_routed = list_verified_never_routed_lead_ids(conn)[:max_leads]
    if never_routed:
        run = start_run(conn, pipeline_version=pipeline_config.pipeline_version,
                        config_version=pipeline_config.pipeline_version, dry_run=dry_run)
        counters = RunCounters()
        for lead_id in never_routed:
            counters.discovered += 1
            _verify_route_and_export(
                conn, repository.get_lead(conn, lead_id), campaigns_by_id=campaigns_by_id,
                pipeline_config=pipeline_config, cost_policy=cost_policy,
                verification_provider_name=verification_provider_name, verification_provider=verification_provider,
                verification_status_mapping=verification_status_mapping, content_store=content_store,
                sheet_writer=sheet_writer, dry_run=dry_run, run_id=run.run_id, counters=counters,
            )
        run = finish_run(conn, run, status="completed", counters=counters)
        run.counts = {**run.counts, "cycle_type": "recover_never_routed"}
        repository.update_run(conn, run)
        report["never_routed_processed"] = len(never_routed)
        report["never_routed_exported"] = counters.exported

    if not run_outreach:
        # 2026-10-23: the daily lead-supply run (scripts/run_daily_lead_supply.py)
        # runs exactly ONE outreach cycle itself, after recovery and
        # re-verification - never a second one here.
        report["outreach"] = None
        return report
    outreach = run_outreach_cycle(
        conn, campaigns_by_id, content_store, sheet_writer, pipeline_config.retry,
        pipeline_version=pipeline_config.pipeline_version, dry_run=dry_run, pipeline_config=pipeline_config,
    )
    report["outreach"] = dataclasses.asdict(outreach)
    return report
