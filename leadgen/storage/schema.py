"""SQLite DDL for every table CLAUDE.md §17 requires. Executed by
leadgen/storage/db.py's init_db(). Bump SCHEMA_VERSION and add a new
statement/ALTER here — and only here — when the schema changes; do not
hand-edit an existing table's shape once it holds real data (CLAUDE.md §17:
"use migrations/schema versioning rather than randomly modifying database
tables").

JSON-shaped values (icp_rules, score breakdowns, raw provider payloads,
etc.) are stored as TEXT columns holding serialized JSON — SQLite has no
native structured type. leadgen/storage/models.py's dataclasses hold the
parsed Python values; conversion at the boundary is the job of whatever
repository/DAO layer reads and writes these tables (not yet implemented).
"""

SCHEMA_VERSION = 17

SCHEMA_STATEMENTS = [
    """
    CREATE TABLE IF NOT EXISTS schema_version (
        version INTEGER PRIMARY KEY,
        applied_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS campaigns (
        campaign_id TEXT PRIMARY KEY,
        campaign_name TEXT NOT NULL,
        active INTEGER NOT NULL DEFAULT 0,
        domain TEXT NOT NULL,
        google_sheet_id TEXT NOT NULL DEFAULT '',
        sheet_tab TEXT NOT NULL DEFAULT '',
        priority INTEGER NOT NULL DEFAULT 0,
        minimum_score INTEGER NOT NULL DEFAULT 0,
        icp_rules_json TEXT NOT NULL DEFAULT '{}',
        exclusions_json TEXT NOT NULL DEFAULT '[]',
        template_ids_json TEXT NOT NULL DEFAULT '{}',
        config_version INTEGER NOT NULL,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS campaign_mailboxes (
        mailbox_id INTEGER PRIMARY KEY AUTOINCREMENT,
        campaign_id TEXT NOT NULL REFERENCES campaigns(campaign_id),
        email_address TEXT NOT NULL,
        active INTEGER NOT NULL DEFAULT 1
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_campaign_mailboxes_campaign_id
        ON campaign_mailboxes(campaign_id)
    """,
    # candidate_campaign_ids_json / candidate_computed_at hold the Phase 1
    # (leadgen/campaigns/eligibility.py) result — recomputed after a
    # post-enrichment-dedup merge, never trusted stale (CLAUDE.md §12
    # "Post-merge consistency").
    #
    # A lead does NOT carry a single campaign_id/assignment_status/icp_score
    # here (multi-campaign eligibility: a canonical lead may have zero, one,
    # or several valid campaign assignments simultaneously — confirmed
    # requirement, not a design choice). That per-(lead,campaign) state
    # lives entirely on campaign_assignments below; status here only ever
    # reaches "assigned" (>=1 approved campaign) or "unmatched" (zero) as
    # its routing-related terminal states.
    #
    # verified_email records which exact address email_verification_status
    # applies to — if `email` is later changed by enrichment/email_selection
    # and no longer equals verified_email, the prior verification result is
    # stale and must not gate export (CLAUDE.md §12A "email changed after
    # verification invalidates the previous result").
    """
    CREATE TABLE IF NOT EXISTS leads (
        lead_id TEXT PRIMARY KEY,
        status TEXT NOT NULL,
        first_name TEXT,
        last_name TEXT,
        email TEXT,
        company_name TEXT,
        company_domain TEXT,
        industry TEXT,
        company_size INTEGER,
        country TEXT,
        job_title TEXT,
        duplicate_of_lead_id TEXT REFERENCES leads(lead_id),
        suppressed INTEGER NOT NULL DEFAULT 0,
        suppression_reason TEXT,
        email_verification_status TEXT,
        email_verification_provider TEXT,
        email_verified_at TEXT,
        email_verification_reason TEXT,
        email_verification_request_id TEXT,
        email_verification_config_version INTEGER,
        verified_email TEXT,
        candidate_campaign_ids_json TEXT NOT NULL DEFAULT '[]',
        candidate_computed_at TEXT,
        pipeline_version INTEGER,
        config_version INTEGER,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_leads_status ON leads(status)",
    "CREATE INDEX IF NOT EXISTS idx_leads_email ON leads(email)",
    "CREATE INDEX IF NOT EXISTS idx_leads_duplicate_of ON leads(duplicate_of_lead_id)",
    """
    CREATE TABLE IF NOT EXISTS lead_sources (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        lead_id TEXT NOT NULL REFERENCES leads(lead_id),
        source TEXT NOT NULL,
        source_record_id TEXT,
        raw_payload_json TEXT,
        ingested_at TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_lead_sources_lead_id ON lead_sources(lead_id)",
    # Append-only history — this is the MANY side of "one canonical lead ->
    # zero, one, or multiple valid campaign assignments" (confirmed
    # requirement). campaign_id=NULL rows are the lead-level "unmatched"
    # sentinel (Phase 1 zero-candidates, or Phase 3 zero-approved); every
    # other row is scoped to one (lead_id, campaign_id) pair.
    #
    # There is no UNIQUE(lead_id, campaign_id) constraint — history for a
    # given pair is deliberately allowed to accumulate (a rescoring run, a
    # prep step, an export attempt each add a new row) so "why was this
    # lead assigned/rejected/exported for this campaign" is always
    # reconstructable. The CURRENT state of a (lead_id, campaign_id) pair
    # is the latest row by id — leadgen/storage/repository.py's
    # list_current_assignments()/get_current_assignment() are the only
    # sanctioned way to read "current" state; querying this table directly
    # without taking the latest row risks reading stale history as current.
    #
    # assignment_status progresses per (lead_id, campaign_id) independently:
    # assigned | rejected -> campaign_prepared -> exported | export_blocked
    # | export_failed. personalization_json/template_id/prepared_at are
    # filled in once campaign_prep runs for that pair; score_breakdown_json
    # holds that campaign's score/matched/excluded rules from
    # leadgen/scoring/icp.py (CLAUDE.md §14 explainability).
    """
    CREATE TABLE IF NOT EXISTS campaign_assignments (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        lead_id TEXT NOT NULL REFERENCES leads(lead_id),
        campaign_id TEXT REFERENCES campaigns(campaign_id),
        assignment_status TEXT NOT NULL,
        score_breakdown_json TEXT,
        personalization_json TEXT,
        template_id TEXT,
        prepared_at TEXT,
        run_id TEXT,
        created_at TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_campaign_assignments_lead_id ON campaign_assignments(lead_id)",
    "CREATE INDEX IF NOT EXISTS idx_campaign_assignments_lead_campaign ON campaign_assignments(lead_id, campaign_id)",
    # export_key = campaign_id + lead_id is the idempotency key (CLAUDE.md
    # §5) — UNIQUE enforces it can never be double-inserted by a retry.
    """
    CREATE TABLE IF NOT EXISTS export_records (
        export_id TEXT PRIMARY KEY,
        lead_id TEXT NOT NULL REFERENCES leads(lead_id),
        campaign_id TEXT NOT NULL REFERENCES campaigns(campaign_id),
        export_key TEXT NOT NULL UNIQUE,
        status TEXT NOT NULL,
        attempt_count INTEGER NOT NULL DEFAULT 0,
        last_error TEXT,
        sheet_row_ref TEXT,
        exported_at TEXT,
        run_id TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS suppression_entries (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        type TEXT NOT NULL,
        value TEXT NOT NULL,
        reason TEXT,
        source TEXT,
        created_at TEXT NOT NULL,
        UNIQUE(type, value)
    )
    """,
    # error_type='blocked_by_cost_policy' (CLAUDE.md §12B) is logged here
    # too — a skipped call is recorded the same way a failed one is, never
    # silently dropped. stage distinguishes e.g. "dedup_pre_enrichment" from
    # "dedup_post_enrichment" so the audit trail shows which pass acted.
    """
    CREATE TABLE IF NOT EXISTS processing_errors (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        run_id TEXT,
        stage TEXT NOT NULL,
        operation TEXT,
        lead_id TEXT,
        campaign_id TEXT,
        provider TEXT,
        error_type TEXT NOT NULL,
        message TEXT,
        timestamp TEXT NOT NULL,
        retryable INTEGER,
        attempt_count INTEGER
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_processing_errors_run_id ON processing_errors(run_id)",
    "CREATE INDEX IF NOT EXISTS idx_processing_errors_lead_id ON processing_errors(lead_id)",
    """
    CREATE TABLE IF NOT EXISTS runs (
        run_id TEXT PRIMARY KEY,
        started_at TEXT NOT NULL,
        ended_at TEXT,
        pipeline_version INTEGER,
        config_version INTEGER,
        dry_run INTEGER NOT NULL DEFAULT 1,
        status TEXT,
        counts_json TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS quarantine_entries (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        lead_id TEXT NOT NULL REFERENCES leads(lead_id),
        reason_category TEXT NOT NULL,
        details TEXT,
        created_at TEXT NOT NULL,
        resolved INTEGER NOT NULL DEFAULT 0,
        resolved_at TEXT,
        resolution_note TEXT
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_quarantine_entries_lead_id ON quarantine_entries(lead_id)",
    # Generic external-call cache, provider-agnostic: (provider, cache_key)
    # -> last result. Exists specifically to satisfy "avoid duplicate
    # reveals"/"check whether already processed" for credit-consuming
    # lookups (e.g. Hunter Domain Search keyed by domain, Email Finder
    # keyed by domain+name) — a rerun must not spend a second credit
    # re-discovering the same company/contact. No expiry here: this cache
    # is intentionally permanent (a company's contact roster doesn't
    # change fast enough to warrant a TTL, and none has been confirmed) —
    # distinct from the ALREADY-CONFIRMED email_verification_ttl_days
    # policy on leads.email_verified_at, which is untouched by this table.
    """
    CREATE TABLE IF NOT EXISTS provider_cache (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        provider TEXT NOT NULL,
        cache_key TEXT NOT NULL,
        status TEXT NOT NULL,
        result_json TEXT,
        fetched_at TEXT NOT NULL,
        UNIQUE(provider, cache_key)
    )
    """,
    """
    -- Observed remaining quota per (account-level) resource pool, e.g.
    -- Hunter's separate "searches" and "verifications" pools -
    -- leadgen/common/quota_policy.py's pre-call gate reads this; it is
    -- populated ONLY by a deliberate refresh against the provider's real
    -- account/quota endpoint (e.g. leadgen/sourcing/providers.py's
    -- refresh_hunter_quota_pools), never invented or assumed. No row for a
    -- pool means its quota is UNKNOWN, not unlimited - the gate fails
    -- closed in that case (CLAUDE.md §12B).
    CREATE TABLE IF NOT EXISTS provider_quota_pools (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        provider_key TEXT NOT NULL,
        pool TEXT NOT NULL,
        used INTEGER NOT NULL,
        limit_value INTEGER NOT NULL,
        observed_at TEXT NOT NULL,
        source TEXT NOT NULL,
        UNIQUE(provider_key, pool)
    )
    """,
    # Geographic SOURCING COVERAGE tracking (2026-09-02) - completely
    # separate from campaign_assignments (which tracks WHICH campaigns a
    # lead qualifies for): this table only ever answers "where has
    # sourcing already looked". leadgen/sourcing/location_coverage.py is
    # the only module with business logic over this table; repository.py
    # functions here are plain CRUD, same convention as every other table.
    #
    # One row per (country, state) with city_or_area IS NULL is that
    # STATE's own aggregate tracking row (coverage_status reflects the
    # state as a whole: queued -> in_progress -> completed, or blocked).
    # One row per (country, state, city_or_area) with city_or_area set is
    # one city/area's own row within that state. sequence_index preserves
    # config/location_coverage.yaml's configured processing ORDER at the
    # time the row was first created — a later reordering of the config
    # file does not retroactively renumber existing rows (matches every
    # other append-only/first-write-wins convention in this project).
    #
    # The two partial unique indexes below (rather than a single
    # UNIQUE(country, state, city_or_area), which SQLite would treat as
    # allowing unlimited NULLs) are what actually enforce "at most one
    # state-level row per state" and "at most one row per real city/area".
    """
    CREATE TABLE IF NOT EXISTS location_coverage (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        country TEXT NOT NULL,
        state TEXT NOT NULL,
        city_or_area TEXT,
        coverage_status TEXT NOT NULL DEFAULT 'queued',
        sequence_index INTEGER NOT NULL DEFAULT 0,
        first_processed_at TEXT,
        last_processed_at TEXT,
        businesses_discovered INTEGER NOT NULL DEFAULT 0,
        canonical_leads_created INTEGER NOT NULL DEFAULT 0,
        duplicates INTEGER NOT NULL DEFAULT 0,
        suppressed INTEGER NOT NULL DEFAULT 0,
        unmatched INTEGER NOT NULL DEFAULT 0,
        exportable INTEGER NOT NULL DEFAULT 0,
        last_run_id TEXT,
        notes TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS idx_location_coverage_state_unique
        ON location_coverage(country, state) WHERE city_or_area IS NULL
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS idx_location_coverage_city_unique
        ON location_coverage(country, state, city_or_area) WHERE city_or_area IS NOT NULL
    """,
    "CREATE INDEX IF NOT EXISTS idx_location_coverage_status ON location_coverage(country, coverage_status)",
]

# Numbered migrations, applied in order by leadgen/storage/db.py's init_db()
# on top of the (unchanged, version-1-shaped) SCHEMA_STATEMENTS above — never
# by hand-editing an existing CREATE TABLE once real data exists (CLAUDE.md
# §17). Each migration's statements must be safe to run exactly once against
# a database that already holds real rows: additive only (e.g. ALTER TABLE
# ... ADD COLUMN), never a rewrite/drop of existing columns or data. A
# migration is recorded in schema_version the first time it runs and is
# never re-applied — including against a brand-new database, which gets
# every migration exactly once too, in the same order, so a fresh DB and a
# long-lived one always converge on the identical final shape.
#
# Migration 2 (2026-09-05, "verification observability fix"): leadgen/
# verification/email_verify.py's hard export gate (CLAUDE.md §12A) previously
# had only ONE pair of fields for a lead's verification result
# (email_verification_status/_reason/_provider), representing whichever
# happened LAST — the original source-supplied result (e.g. Hunter Domain
# Search's inline verdict), or a later fallback verification ATTEMPT. A real
# 2026-09-04 production smoke test found this loses evidence: when Hunter's
# inline result was something other than its "valid" (-> our "verified")
# case and a fallback re-verification attempt was then blocked by cost
# policy (no fallback provider configured), the ORIGINAL Hunter status/
# reason/provider were silently overwritten by the generic
# "blocked_by_cost_policy" outcome — real, useful provider evidence lost.
# These 3 new columns capture the ORIGINAL source-supplied result once, at
# lead normalization time (leadgen/pipeline.py _build_normalized_lead()),
# and are NEVER touched again afterward by email_verify.py — so the FINAL
# decision fields keep meaning exactly what they always meant (the gate's
# actual, authoritative verdict), while the source_* fields independently
# preserve what the source originally reported, regardless of what happens
# to it downstream.
MIGRATIONS: dict[int, list[str]] = {
    2: [
        "ALTER TABLE leads ADD COLUMN email_verification_source_status TEXT",
        "ALTER TABLE leads ADD COLUMN email_verification_source_provider TEXT",
        "ALTER TABLE leads ADD COLUMN email_verification_source_reason TEXT",
    ],
    # Migration 3 (2026-09-08, "verification fallback chain" - Hunter inline
    # -> Hunter standalone verifier -> Abstract Email Reputation): migration
    # 2's source_* fields cover the ORIGINAL inline result; this adds ONE
    # more field to independently preserve every SUBSEQUENT real fallback
    # ATTEMPT this task's leadgen/verification/chained_verification.py
    # ChainedVerificationProvider makes (Hunter standalone, then Abstract),
    # in order, each with its own provider name/raw_status/reason/timestamp
    # — so that if, say, Hunter standalone is blocked by cost policy and
    # Abstract then genuinely fails, BOTH outcomes remain inspectable, not
    # just whichever happened last. A JSON array (not more flat columns),
    # matching this project's existing convention for structured multi-
    # value data (e.g. campaign_assignments.score_breakdown_json) — kept
    # extensible to a future 4th/5th fallback provider without a further
    # migration. leadgen/verification/email_verify.py only ever APPENDS to
    # (via VerificationCallResult.chain_detail) — never rewrites — this
    # field; email_verification_status/_reason/_provider above remain the
    # single, final, authoritative decision, unchanged in meaning.
    3: [
        "ALTER TABLE leads ADD COLUMN email_verification_chain_json TEXT",
    ],
    # Migration 4 (2026-09-21, "bounded/resumable geographic sourcing"): the
    # existing location_coverage table only ever tracked ONE unit of work
    # per city/area — "sourced or not" for the WHOLE location at once,
    # across every mapped canonical industry in a single pipeline run, with
    # location_coverage.coverage_status flipping straight to 'completed'
    # once that one run finished. A real production-readiness review found
    # this unsafe for a first live activation: one execution could source
    # ~20 industries at once with no checkpoint and no small-batch control,
    # and a crash partway through left no record of which industries had
    # already been (expensively) sourced before the failure.
    #
    # This table adds the missing finer-grained unit: ONE row per
    # (location_coverage_id, canonical_industry) — the actual thing a
    # single bounded batch processes (leadgen.pipeline.
    # run_bounded_location_sourcing_cycle()). location_coverage itself
    # remains the authoritative "is this location done" state (unchanged
    # meaning) — this table is the checkpoint underneath it: a location is
    # only ever marked 'completed' once EVERY row here for it is
    # 'completed' too. Seeded once, additively (INSERT OR IGNORE — new
    # rows for a newly-mapped industry can appear later; existing rows are
    # never removed or renumbered), from whichever canonical industries a
    # LocationSourcingPlan reports as sourceable for that location
    # (leadgen/sourcing/base.py's sourced_scopes) — never invented here.
    4: [
        """
        CREATE TABLE IF NOT EXISTS location_industry_units (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            location_coverage_id INTEGER NOT NULL REFERENCES location_coverage(id),
            canonical_industry TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            run_id TEXT,
            processed_at TEXT,
            created_at TEXT NOT NULL,
            UNIQUE(location_coverage_id, canonical_industry)
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_location_industry_units_status "
        "ON location_industry_units(location_coverage_id, status)",
    ],
    # Migration 5 (2026-09-11, "keyword leads-finder source in the daily
    # cycle"): resumability checkpoint for leadgen/sourcing/
    # leadsfinder_keyword_source.py. The keyword source is NOT location-
    # based (it searches by product keyword across the whole USA in one
    # Actor call), so location_industry_units does not fit. This one row
    # per specialist campaign tracks how far into that campaign's keyword
    # result set the daily cycle has already paged - passed to the Actor as
    # `customOffset` so each day pulls the NEXT batch, never re-pulls (and
    # never re-spends Apify budget on) the same leads. `next_offset` is
    # advanced by the number of items the previous pull actually returned.
    5: [
        """
        CREATE TABLE IF NOT EXISTS leadsfinder_keyword_progress (
            campaign_id TEXT PRIMARY KEY,
            next_offset INTEGER NOT NULL DEFAULT 0,
            last_run_id TEXT,
            updated_at TEXT NOT NULL
        )
        """,
    ],
    # Migration 6 (2026-09-14, "EmailAwesome bounce investigation — visibility
    # flag"): a real bounce investigation this session traced EmailAwesome-
    # verified bounces to Google Workspace/Microsoft 365's anti-enumeration
    # SMTP behavior (accepts RCPT TO for any local-part), making a single
    # real-time verifier's VALID verdict on those hosts functionally
    # indistinguishable from a catch-all false positive. User's explicit
    # decision: "Keep exporting, but flag it for visibility" — no export-gate
    # change. These two columns are purely additive trace metadata, populated
    # by leadgen/verification/chained_verification.py only when a lead
    # verifies (leadgen/verification/mx_provider.py classifies the mail
    # host); NEVER consulted by the export gate itself. See
    # leadgen/storage/models.py Lead's matching field comment.
    6: [
        "ALTER TABLE leads ADD COLUMN email_verification_mx_provider TEXT",
        "ALTER TABLE leads ADD COLUMN email_verification_low_confidence_reason TEXT",
    ],
    # Migration 7 (2026-09-18, "keyword leads-finder slice tracking"): the
    # pipelinelabs Actor does not paginate off customOffset (it keeps its own
    # per-account saved-search cursor per exact filter set, and its result
    # order is not deterministic across resets), so migration 5's per-
    # campaign offset cannot drive resumability. The daily keyword pass now
    # splits each specialist campaign's search into per-US-state SLICES
    # (disjoint sub-pools, each its own Actor saved search) and records here
    # which slices are exhausted, so coverage is controlled and observable on
    # OUR side. status: 'active' | 'exhausted'. reset_on_next=1 marks a slice
    # re-opened after every slice was exhausted (the wrap-around), so its
    # next call sends resetProgress=true exactly once.
    7: [
        """
        CREATE TABLE IF NOT EXISTS leadsfinder_keyword_slices (
            campaign_id TEXT NOT NULL,
            state TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'active',
            reset_on_next INTEGER NOT NULL DEFAULT 0,
            items_pulled INTEGER NOT NULL DEFAULT 0,
            last_run_id TEXT,
            updated_at TEXT NOT NULL,
            PRIMARY KEY (campaign_id, state)
        )
        """,
    ],
    # Migration 8 (2026-09-21): a campaign's slice progress is only meaningful
    # for the exact keyword/title set it was pulled with (the Actor's saved
    # search is keyed by the whole filter fingerprint). `signature` records
    # that set's hash so leadgen/storage/repository.py next_keyword_slice()
    # can restart a campaign's slices automatically when its keywords are
    # edited - otherwise slices marked exhausted under the OLD keywords would
    # keep a freshly-expanded keyword list from ever being searched.
    8: [
        "ALTER TABLE leadsfinder_keyword_slices ADD COLUMN signature TEXT",
    ],
    # Migration 9 (2026-10-09, "opt-in local-evidence export policy" - CLAUDE.md
    # §12A remains the hard default; this is a SEPARATE, explicitly-opt-in
    # policy, disabled by default via config/pipeline.yaml's
    # allow_local_evidence_export). A structured, dedicated column so the
    # export validator can reliably identify a lead's locally-plausible
    # result after it has been saved and reloaded - never inferred from the
    # free-text email_verification_reason or re-derived from a raw DNS
    # result at export time (leadgen/export/final_validation.py reads this
    # column directly, nothing else). Set ONLY by leadgen/verification/
    # email_verify.py from the STRUCTURED email_verification_chain log's own
    # local_conservative_check entry (leadgen/verification/
    # local_fallback_verify.py local_evidence_level_from_chain_detail()) -
    # the ONLY value it is ever set to is the literal string
    # "locally_plausible" (syntax valid + not disposable + not role-based +
    # MX record CONFIRMED present); every other outcome (invalid, disposable,
    # role_based, any inconclusive_* variant, or no local check having run at
    # all) leaves this column NULL. Re-set on every real verify_email() call
    # (never left stale from an earlier, now-superseded result).
    9: [
        "ALTER TABLE leads ADD COLUMN email_local_evidence_level TEXT",
    ],
    # Migration 10 (2026-10-17, "cost-conscious $19/month paid Apify account
    # (APIFY_API_TOKEN_3)" — leadgen/common/apify_paid_budget.py): a per-call
    # ledger for the THIRD Apify account, distinct from provider_quota_pools
    # (which only ever holds the LATEST real observation per (provider_key,
    # pool), never a history, and is documented as "never invented/estimated
    # by pipeline code" — repository.set_quota_pool()'s own docstring).
    # This account's richer policy (reserve, daily pace, per-run/per-workflow
    # caps, actual-vs-estimated reconciliation) needs a real per-call history,
    # not a single rolling number — one row per real-or-blocked attempt,
    # append-only, matching every other audit-trail table in this project
    # (campaign_assignments, export_records, processing_errors). `status`:
    # 'reserved' (authorized, real call about to happen) -> 'completed' /
    # 'failed' (the real call's own outcome) or 'blocked' (circuit breaker
    # refused before any real call was attempted - no money at risk).
    # `account_label` is the non-secret identifier (e.g. "apify_token_3")
    # from config/cost_policy.yaml's apify_paid_budgets entry - NEVER the
    # token itself (CLAUDE.md §22). `estimated_cost_usd` is always recorded
    # (even once `actual_cost_usd` is later known) so "outstanding estimated
    # commitments" vs "reconciled actual spend" stays independently
    # inspectable, per this task's own conservative-accounting requirement.
    10: [
        """
        CREATE TABLE IF NOT EXISTS apify_paid_budget_calls (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            account_label TEXT NOT NULL,
            run_id TEXT,
            workflow_name TEXT NOT NULL,
            campaign_id TEXT,
            actor_id TEXT NOT NULL,
            task TEXT,
            status TEXT NOT NULL,
            block_reason TEXT,
            estimated_cost_usd REAL NOT NULL,
            actual_cost_usd REAL,
            items_returned INTEGER,
            unique_new_candidates INTEGER,
            qualified_leads_produced INTEGER,
            created_at TEXT NOT NULL,
            resolved_at TEXT
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_apify_paid_budget_calls_account_created "
        "ON apify_paid_budget_calls(account_label, created_at)",
        "CREATE INDEX IF NOT EXISTS idx_apify_paid_budget_calls_run "
        "ON apify_paid_budget_calls(run_id)",
    ],
    # Migration 11 (2026-10-19, "fair, least-recently-pulled-first keyword
    # pass"): how many genuinely NEW (non-duplicate) candidates a slice's
    # most recent real pull produced. repository.next_keyword_slice(order=
    # "least_recently_pulled") keeps a state whose last pull was productive
    # at the FRONT (the Actor pages forward, so it may have more), while a
    # state whose last pull was duplicate-only/empty moves to the back. NULL
    # = never pulled since this column existed (or since a keyword-signature
    # reset).
    11: [
        "ALTER TABLE leadsfinder_keyword_slices ADD COLUMN last_useful_new INTEGER",
    ],
    # Migration 12 (2026-10-23, "adaptive keyword discovery"): one row per
    # (campaign, normalized query term) generated from the campaign's OWN
    # configured keywords (leadgen/sourcing/keyword_variations.py). Each
    # term is its own Actor saved search (USA-wide), so its progress and
    # measured yield are tracked separately from the per-state slices of
    # the campaign's full keyword set. `source_keyword` keeps every term
    # traceable to the configured keyword it came from. Additive only.
    12: [
        """
        CREATE TABLE IF NOT EXISTS leadsfinder_query_terms (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            campaign_id TEXT NOT NULL,
            term TEXT NOT NULL,
            source_keyword TEXT NOT NULL,
            origin TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'active',
            times_searched INTEGER NOT NULL DEFAULT 0,
            items_pulled INTEGER NOT NULL DEFAULT 0,
            total_useful_new INTEGER NOT NULL DEFAULT 0,
            last_useful_new INTEGER,
            last_run_id TEXT,
            last_searched_at TEXT,
            created_at TEXT NOT NULL,
            UNIQUE (campaign_id, term)
        )
        """,
    ],
    # Migration 13 (2026-10-24, "discovery yield"): (a) a location/industry
    # unit now records every ATTEMPT and its outcome, and stays 'pending'
    # when the search never really happened (provider outage, contact
    # discovery blocked, paid budget refused) instead of being closed as if
    # searched; (b) query terms record qualified leads and duplicates, so
    # ranking can prefer expected QUALIFIED yield over raw volume; (c)
    # search_yield_log: one row per real search (location unit or keyword
    # slice/term) with its discovered / duplicate / new / qualified /
    # exported counts - the history the adaptive ordering reads. Additive.
    13: [
        "ALTER TABLE location_industry_units ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE location_industry_units ADD COLUMN last_outcome TEXT",
        "ALTER TABLE location_industry_units ADD COLUMN last_attempt_at TEXT",
        "ALTER TABLE leadsfinder_query_terms ADD COLUMN total_qualified INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE leadsfinder_query_terms ADD COLUMN total_duplicates INTEGER NOT NULL DEFAULT 0",
        """
        CREATE TABLE IF NOT EXISTS search_yield_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            search_kind TEXT NOT NULL,
            campaign_id TEXT,
            location_coverage_id INTEGER,
            location_label TEXT,
            canonical_industry TEXT,
            query_term TEXT,
            state TEXT,
            run_id TEXT,
            outcome TEXT NOT NULL,
            discovered INTEGER NOT NULL DEFAULT 0,
            duplicates INTEGER NOT NULL DEFAULT 0,
            new_leads INTEGER NOT NULL DEFAULT 0,
            qualified_leads INTEGER NOT NULL DEFAULT 0,
            exported INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_search_yield_log_location ON search_yield_log(location_coverage_id)",
        "CREATE INDEX IF NOT EXISTS idx_search_yield_log_campaign ON search_yield_log(campaign_id, search_kind)",
    ],
    # Migration 14 (2026-10-26, "actual Apify cost accounting"): which real
    # Apify run a ledger row was matched to, and where its actual_cost_usd
    # came from ("apify_run_record" = that run's own usageTotalUsd, read
    # from GET /v2/actor-runs). NULL source = the row still carries only its
    # conservative estimate. Additive only.
    14: [
        "ALTER TABLE apify_paid_budget_calls ADD COLUMN apify_run_id TEXT",
        "ALTER TABLE apify_paid_budget_calls ADD COLUMN actual_cost_source TEXT",
    ],
    # Migration 15 (2026-10-30, "business relevance over job titles"): the
    # company's own homepage evidence for a lead (leadgen/verification/
    # business_evidence.py) - the classifier outcome, the reason and the
    # matched terms, for the industry it was judged against. Read by the
    # router's business-evidence gate. NULL = not gathered. Additive only.
    15: [
        "ALTER TABLE leads ADD COLUMN business_evidence_json TEXT",
    ],
    # Migration 16 (2026-11-16, client-authorized "urgent production
    # corrections"): (a) cross_campaign_exceptions - the ONLY way a company
    # already contacted by one campaign may be exported to another
    # (leadgen/campaigns/company_claims.py): an explicitly reviewed
    # (company_key, campaign_id) pair with a reason and a reviewer; (b)
    # reachinbox_sync_events - idempotent ledger of every ReachInbox
    # feedback event (unsubscribe / bounce) seen and what was done with it
    # (scripts/run_reachinbox_feedback_sync.py); (c) lookup indexes for the
    # company/email matching. Additive only - no existing row is touched.
    16: [
        """
        CREATE TABLE IF NOT EXISTS cross_campaign_exceptions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            company_key TEXT NOT NULL,
            campaign_id TEXT NOT NULL,
            reason TEXT NOT NULL,
            reviewed_by TEXT NOT NULL,
            created_at TEXT NOT NULL,
            UNIQUE (company_key, campaign_id)
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS reachinbox_sync_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            event_key TEXT NOT NULL UNIQUE,
            event_type TEXT NOT NULL,
            email TEXT,
            reachinbox_campaign_id TEXT,
            raw_status TEXT,
            action TEXT NOT NULL,
            details_json TEXT,
            observed_at TEXT NOT NULL
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_leads_company_domain ON leads (company_domain)",
        "CREATE INDEX IF NOT EXISTS idx_leads_email ON leads (email)",
        "CREATE INDEX IF NOT EXISTS idx_export_records_lead_id ON export_records (lead_id)",
    ],
    # Migration 17 (2026-11-19, client-authorized qualification overhaul):
    # qualification_reviews - the ONLY way a NEEDS_REVIEW (lead, campaign)
    # pair becomes QUALIFIED (or is rejected) by hand: an append-only record
    # with the decision, reason, evidence and reviewer
    # (leadgen/verification/qualification.py record_review / apply_review).
    17: [
        """
        CREATE TABLE IF NOT EXISTS qualification_reviews (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            lead_id TEXT NOT NULL,
            campaign_id TEXT NOT NULL,
            decision TEXT NOT NULL CHECK (decision IN ('QUALIFIED', 'REJECTED')),
            reason TEXT NOT NULL,
            evidence TEXT NOT NULL,
            reviewed_by TEXT NOT NULL,
            created_at TEXT NOT NULL
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_qualification_reviews_pair ON qualification_reviews (lead_id, campaign_id)",
    ],
}
