"""Row-shape dataclasses for every table in leadgen/storage/schema.py
(CLAUDE.md §17). These mirror what's stored — JSON columns are represented
here as already-parsed Python values (dict/list), not raw TEXT; converting
between the two at read/write time is the job of a repository/DAO layer
that does not exist yet (only leadgen/storage/db.py's connection + schema
creation are implemented so far).

SQLite is the source of truth; Google Sheets is an export destination only.
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class Campaign:
    campaign_id: str
    campaign_name: str
    active: bool
    domain: str
    google_sheet_id: str
    sheet_tab: str
    priority: int
    minimum_score: int
    icp_rules: dict
    exclusions: list
    template_ids: dict
    config_version: int
    created_at: str
    updated_at: str


@dataclass
class CampaignMailbox:
    campaign_id: str
    email_address: str
    active: bool
    mailbox_id: int | None = None


@dataclass
class Lead:
    """Canonical merged record, one row per real person. A non-null
    duplicate_of_lead_id means this row is terminal (status="duplicate")
    and every downstream stage must operate on the canonical row at that ID
    instead — never on this one (CLAUDE.md §12 "Post-merge consistency").

    candidate_campaign_ids/candidate_computed_at hold the Phase 1
    (leadgen/campaigns/eligibility.py) result and are recomputed, never
    trusted stale, after a post-enrichment-dedup merge.

    Does NOT carry campaign_id/assignment_status/icp_score/personalization/
    template_id/prepared_at: a canonical lead may have zero, one, or
    several valid campaign assignments simultaneously (confirmed
    requirement), so none of those are single-valued facts about the lead
    — they're facts about one (lead, campaign) pair and live entirely on
    CampaignAssignment. status here only ever reaches "assigned" (>=1
    approved campaign exists) or "unmatched" (zero) for the routing
    outcome.
    """

    lead_id: str
    status: str
    created_at: str
    updated_at: str
    first_name: str | None = None
    last_name: str | None = None
    email: str | None = None
    company_name: str | None = None
    company_domain: str | None = None
    industry: str | None = None
    company_size: int | None = None
    country: str | None = None
    job_title: str | None = None
    duplicate_of_lead_id: str | None = None
    suppressed: bool = False
    suppression_reason: str | None = None
    email_verification_status: str | None = None
    email_verification_provider: str | None = None
    email_verified_at: str | None = None
    email_verification_reason: str | None = None
    email_verification_request_id: str | None = None
    email_verification_config_version: int | None = None
    verified_email: str | None = None
    # 2026-09-05 verification observability fix (schema migration 2): the
    # ORIGINAL source-supplied verification result (e.g. Hunter Domain
    # Search's inline verdict), captured ONCE at lead normalization
    # (leadgen/pipeline.py _build_normalized_lead()) and never touched again
    # — independent of email_verification_status/_reason/_provider above,
    # which remain the FINAL, authoritative gate decision and may later
    # reflect a blocked/failed fallback attempt instead. Both are preserved
    # side by side so neither overwrites the other (see leadgen/verification/
    # email_verify.py's module docstring and leadgen/storage/schema.py's
    # migration 2 comment for the real defect this fixes).
    email_verification_source_status: str | None = None
    email_verification_source_provider: str | None = None
    email_verification_source_reason: str | None = None
    # 2026-09-08 verification fallback chain (schema migration 3): an
    # ORDERED log of every real fallback verification ATTEMPT (Hunter
    # standalone, then Abstract — leadgen/verification/
    # chained_verification.py), each entry
    # {"provider": ..., "provider_status": ..., "raw_status": ...,
    #  "reason": ..., "attempted_at": ...}. Independent of, and never
    # overwritten by, email_verification_status/_reason/_provider (the
    # final decision) or email_verification_source_* (the original inline
    # result) above.
    email_verification_chain: list[dict] = field(default_factory=list)
    # 2026-09-14 bounce-investigation follow-up (schema migration 6, purely
    # additive visibility metadata — user's explicit choice "keep exporting,
    # but flag it for visibility", NEVER consulted by the export gate).
    # mx_provider classifies the verified email's domain mail host
    # ("google_workspace"/"microsoft_365"/"other"/None — leadgen/
    # verification/mx_provider.py). low_confidence_reason is set only when
    # that host is Google Workspace/Microsoft 365 AND no second real
    # provider corroborated the verdict (leadgen/verification/
    # chained_verification.py) — e.g.
    # "single_source_verification_on_google_workspace". Both stay None for
    # any lead verified before this feature existed, or when no MX
    # resolver is configured.
    email_verification_mx_provider: str | None = None
    email_verification_low_confidence_reason: str | None = None
    # 2026-10-09 schema migration 9, "opt-in local-evidence export policy" -
    # set ONLY by leadgen/verification/email_verify.py, ONLY ever to the
    # literal string "locally_plausible" (syntax valid + not disposable +
    # not role-based + MX record CONFIRMED present - leadgen/verification/
    # local_fallback_verify.py), from the STRUCTURED email_verification_chain
    # log, never inferred from free text. NULL for every other outcome
    # (invalid/disposable/role_based/any inconclusive_* variant/no local
    # check run). Consulted ONLY by leadgen/export/final_validation.py, and
    # ONLY when config/pipeline.yaml's allow_local_evidence_export is
    # explicitly true - this field alone never grants export eligibility;
    # email_verification_status remains the real, unchanged, authoritative
    # verification outcome (CLAUDE.md §12A) regardless of this field's value.
    email_local_evidence_level: str | None = None
    # 2026-10-30: the company's homepage evidence (leadgen/verification/
    # business_evidence.py) - {"outcome": relevant|irrelevant|uncertain,
    # "reason", "industry", "domain", "status", "industry_hits", ...}; None =
    # not gathered. Consulted only by the router's business-evidence gate.
    business_evidence: dict | None = None
    candidate_campaign_ids: list[str] = field(default_factory=list)
    candidate_computed_at: str | None = None
    pipeline_version: int | None = None
    config_version: int | None = None


@dataclass
class LeadSource:
    """Per-source-contribution provenance (CLAUDE.md §29), kept separate
    from the merged canonical Lead row — one lead can have many of these."""

    lead_id: str
    source: str
    ingested_at: str
    source_record_id: str | None = None
    raw_payload: dict | None = None
    id: int | None = None


@dataclass
class CampaignAssignment:
    """The MANY side of one canonical lead -> zero/one/many valid campaign
    assignments. Append-only: a new row is inserted for every scoring
    decision, prep step, or export attempt on a (lead_id, campaign_id)
    pair — never updated in place — so full history survives
    (CLAUDE.md §12: "keep campaign-specific assignment history"). The
    CURRENT state of a pair is its latest row by id; use
    leadgen/storage/repository.py's list_current_assignments()/
    get_current_assignment() rather than querying this table directly.

    campaign_id=None rows are the lead-level "unmatched" sentinel (no
    per-campaign meaning). assignment_status progresses per pair:
    assigned | rejected -> [outreach_selected -> campaign_prepared ->
    exported | export_blocked | export_failed] | retained_for_future.

    "assigned" means QUALIFIED (leadgen/campaigns/router.py, CLAUDE.md §3
    Phase 3/4) — a lead may have several assigned pairs at once, all
    equally valid, never collapsed to one. "outreach_selected" and
    "retained_for_future" (leadgen/campaigns/outreach_selection.py, added
    2026-09-02) are a separate, later decision: of the lead's currently
    valid matches, exactly one becomes "outreach_selected" per cycle and
    proceeds toward export; the rest become "retained_for_future" — not
    deleted, not rejected, not requiring manual review, just not this
    cycle's pick. A "retained_for_future" pair remains eligible for a
    LATER, EXPLICIT outreach cycle (never automatic, never time-based) to
    select in turn, once an already-"exported" pair is naturally excluded
    from being picked again.
    """

    lead_id: str
    assignment_status: str
    created_at: str
    campaign_id: str | None = None
    score_breakdown: dict | None = None
    personalization: dict | None = None
    template_id: str | None = None
    prepared_at: str | None = None
    run_id: str | None = None
    id: int | None = None


@dataclass
class ExportRecord:
    """export_key = campaign_id + lead_id is the idempotency key (CLAUDE.md
    §5) — a retry after a timeout must resolve to the same export_key, never
    a new row."""

    export_id: str
    lead_id: str
    campaign_id: str
    export_key: str
    status: str
    attempt_count: int = 0
    last_error: str | None = None
    sheet_row_ref: str | None = None
    exported_at: str | None = None
    run_id: str | None = None


@dataclass
class SuppressionEntry:
    type: str  # "email" | "domain"
    value: str
    created_at: str
    reason: str | None = None
    source: str | None = None
    id: int | None = None


@dataclass
class ProcessingError:
    """CLAUDE.md §7 — every caught failure gets one of these, including a
    call skipped by the cost-policy gate (error_type=
    "blocked_by_cost_policy", CLAUDE.md §12B). stage distinguishes e.g.
    "dedup_pre_enrichment" from "dedup_post_enrichment" so the audit trail
    shows which pass acted."""

    stage: str
    error_type: str
    timestamp: str
    run_id: str | None = None
    operation: str | None = None
    lead_id: str | None = None
    campaign_id: str | None = None
    provider: str | None = None
    message: str | None = None
    retryable: bool | None = None
    attempt_count: int | None = None
    id: int | None = None


@dataclass
class Run:
    """One row per pipeline execution (CLAUDE.md §18)."""

    run_id: str
    started_at: str
    dry_run: bool
    ended_at: str | None = None
    pipeline_version: int | None = None
    config_version: int | None = None
    status: str | None = None
    counts: dict | None = None


@dataclass
class QuarantineEntry:
    """CLAUDE.md §28 — visible, recoverable holding area for leads that
    must not be silently processed further."""

    lead_id: str
    reason_category: str
    created_at: str
    details: str | None = None
    resolved: bool = False
    resolved_at: str | None = None
    resolution_note: str | None = None
    id: int | None = None


@dataclass
class ProviderCacheEntry:
    """Generic (provider, cache_key) -> last result cache. See
    leadgen/storage/schema.py's provider_cache table comment for why this
    exists and why it has no expiry."""

    provider: str
    cache_key: str
    status: str
    fetched_at: str
    result: dict | list | None = None  # a list for a multi-candidate cache entry (e.g. Domain Search)
    id: int | None = None


@dataclass
class LocationCoverage:
    """One row of geographic SOURCING coverage (CLAUDE.md-adjacent
    2026-09-02 requirement) — completely separate from CampaignAssignment.
    `city_or_area is None` means this row is that STATE's own aggregate
    tracking row; otherwise it's one city/area within that state.

    Coverage tracks WHERE sourcing has looked; it says nothing about which
    entities were found there — that remains entirely leads/
    campaign_assignments' job. This dataclass intentionally carries no
    lead_id/company reference of any kind."""

    country: str
    state: str
    coverage_status: str
    sequence_index: int
    created_at: str
    updated_at: str
    city_or_area: str | None = None
    first_processed_at: str | None = None
    last_processed_at: str | None = None
    businesses_discovered: int = 0
    canonical_leads_created: int = 0
    duplicates: int = 0
    suppressed: int = 0
    unmatched: int = 0
    exportable: int = 0
    last_run_id: str | None = None
    notes: str | None = None
    id: int | None = None


@dataclass
class LocationIndustryUnit:
    """One (location, canonical_industry) unit of geographic-sourcing work
    (2026-09-21 "bounded/resumable geographic sourcing" requirement) — the
    checkpoint underneath LocationCoverage's own location-level status. A
    location is only ever marked 'completed' once every one of its units
    here is 'completed' too — see leadgen.pipeline.
    run_bounded_location_sourcing_cycle()."""

    location_coverage_id: int
    canonical_industry: str
    status: str  # "pending" | "completed"
    created_at: str
    run_id: str | None = None
    processed_at: str | None = None
    id: int | None = None


@dataclass
class QuotaPoolObservation:
    """One observed reading of an account-level quota resource pool (e.g.
    Hunter's separate "searches" and "verifications" pools) - see
    leadgen/storage/schema.py's provider_quota_pools table comment and
    leadgen/common/quota_policy.py, which is the only reader. Populated
    only by a deliberate refresh against the real provider account/quota
    endpoint (e.g. leadgen/sourcing/providers.py's
    refresh_hunter_quota_pools) - never fabricated."""

    provider_key: str
    pool: str
    used: int
    limit_value: int
    observed_at: str
    source: str
    id: int | None = None


@dataclass
class ApifyPaidBudgetCall:
    """One real-or-blocked attempt against a paid Apify account under
    leadgen/common/apify_paid_budget.py's richer per-call circuit breaker
    (reserve/daily-pace/per-run/per-workflow caps) - see leadgen/storage/
    schema.py migration 10. Append-only audit trail, one row per attempt,
    never overwritten - only `status`/`block_reason`/`actual_cost_usd`/
    `items_returned`/`unique_new_candidates`/`qualified_leads_produced`/
    `resolved_at` are ever updated after the initial insert, exactly once,
    when the real call's own outcome (or the circuit breaker's refusal) is
    known."""

    account_label: str
    run_id: str | None
    workflow_name: str
    campaign_id: str | None
    actor_id: str
    task: str | None
    status: str  # 'reserved' | 'completed' | 'failed' | 'blocked'
    estimated_cost_usd: float
    created_at: str
    block_reason: str | None = None
    actual_cost_usd: float | None = None
    items_returned: int | None = None
    unique_new_candidates: int | None = None
    qualified_leads_produced: int | None = None
    resolved_at: str | None = None
    id: int | None = None
    # 2026-10-26 (migration 14): the real Apify run this row was matched to,
    # and the origin of actual_cost_usd ("apify_run_record"); both None
    # while the row carries only its estimate.
    apify_run_id: str | None = None
    actual_cost_source: str | None = None
