"""CRUD/persistence functions for every table in leadgen/storage/schema.py
(CLAUDE.md §17). Raw SQL, no ORM — matches schema.py's raw DDL. JSON-shaped
fields are serialized/deserialized here, at the boundary; every dataclass
in leadgen/storage/models.py holds already-parsed Python values.

No business logic lives here — this module only reads/writes rows.
"""

from __future__ import annotations

import json
import sqlite3

from leadgen.campaigns.schema import Campaign as ConfigCampaign
from leadgen.campaigns.schema import LocationCoverageConfig
from leadgen.common.ids import now_iso
from leadgen.storage.models import (
    ApifyPaidBudgetCall,
    CampaignAssignment,
    CampaignMailbox,
    ExportRecord,
    Lead,
    LeadSource,
    LocationCoverage,
    LocationIndustryUnit,
    ProcessingError,
    ProviderCacheEntry,
    QuarantineEntry,
    QuotaPoolObservation,
    Run,
)
from leadgen.storage.models import Campaign as CampaignRow

# --- campaigns (config sync) --------------------------------------------


def sync_campaigns(conn: sqlite3.Connection, campaigns: list[ConfigCampaign]) -> None:
    """Upserts config/campaigns.yaml's parsed campaigns into the campaigns
    and campaign_mailboxes tables. Source of truth is the YAML file; this
    just mirrors it into SQLite so leads can FK against campaign_id."""
    now = now_iso()
    with conn:
        for c in campaigns:
            conn.execute(
                """
                INSERT INTO campaigns (
                    campaign_id, campaign_name, active, domain, google_sheet_id,
                    sheet_tab, priority, minimum_score, icp_rules_json,
                    exclusions_json, template_ids_json, config_version,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(campaign_id) DO UPDATE SET
                    campaign_name=excluded.campaign_name,
                    active=excluded.active,
                    domain=excluded.domain,
                    google_sheet_id=excluded.google_sheet_id,
                    sheet_tab=excluded.sheet_tab,
                    priority=excluded.priority,
                    minimum_score=excluded.minimum_score,
                    icp_rules_json=excluded.icp_rules_json,
                    exclusions_json=excluded.exclusions_json,
                    template_ids_json=excluded.template_ids_json,
                    config_version=excluded.config_version,
                    updated_at=excluded.updated_at
                """,
                (
                    c.campaign_id,
                    c.campaign_name,
                    int(c.active),
                    c.domain,
                    c.google_sheet_id,
                    c.sheet_tab,
                    c.priority,
                    c.minimum_score,
                    json.dumps(
                        {
                            "industry_in": c.icp_rules.industry_in,
                            "company_size_min": c.icp_rules.company_size_min,
                            "company_size_max": c.icp_rules.company_size_max,
                            "title_keywords_primary": c.icp_rules.title_keywords_primary,
                            "title_keywords_secondary": c.icp_rules.title_keywords_secondary,
                            "title_keywords_executive": c.icp_rules.title_keywords_executive,
                            "geography_in": c.icp_rules.geography_in,
                        }
                    ),
                    json.dumps(c.exclusions),
                    json.dumps(
                        {
                            "subject_template_id": c.template_ids.subject_template_id,
                            "body_template_id": c.template_ids.body_template_id,
                            "sequence_id": c.template_ids.sequence_id,
                        }
                    ),
                    c.config_version,
                    now,
                    now,
                ),
            )
            conn.execute(
                "DELETE FROM campaign_mailboxes WHERE campaign_id = ?", (c.campaign_id,)
            )
            conn.executemany(
                "INSERT INTO campaign_mailboxes (campaign_id, email_address, active) "
                "VALUES (?, ?, 1)",
                [(c.campaign_id, mailbox) for mailbox in c.mailboxes],
            )


def _campaign_row_from_row(row: sqlite3.Row) -> CampaignRow:
    return CampaignRow(
        campaign_id=row["campaign_id"],
        campaign_name=row["campaign_name"],
        active=bool(row["active"]),
        domain=row["domain"],
        google_sheet_id=row["google_sheet_id"],
        sheet_tab=row["sheet_tab"],
        priority=row["priority"],
        minimum_score=row["minimum_score"],
        icp_rules=json.loads(row["icp_rules_json"]),
        exclusions=json.loads(row["exclusions_json"]),
        template_ids=json.loads(row["template_ids_json"]),
        config_version=row["config_version"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def get_campaign(conn: sqlite3.Connection, campaign_id: str) -> CampaignRow | None:
    row = conn.execute(
        "SELECT * FROM campaigns WHERE campaign_id = ?", (campaign_id,)
    ).fetchone()
    return _campaign_row_from_row(row) if row else None


def list_campaigns(conn: sqlite3.Connection, *, active_only: bool = False) -> list[CampaignRow]:
    query = "SELECT * FROM campaigns"
    if active_only:
        query += " WHERE active = 1"
    rows = conn.execute(query).fetchall()
    return [_campaign_row_from_row(row) for row in rows]


def list_campaign_mailboxes(conn: sqlite3.Connection, campaign_id: str) -> list[CampaignMailbox]:
    rows = conn.execute(
        "SELECT * FROM campaign_mailboxes WHERE campaign_id = ?", (campaign_id,)
    ).fetchall()
    return [
        CampaignMailbox(
            mailbox_id=row["mailbox_id"],
            campaign_id=row["campaign_id"],
            email_address=row["email_address"],
            active=bool(row["active"]),
        )
        for row in rows
    ]


# --- leads ---------------------------------------------------------------


def _lead_from_row(row: sqlite3.Row) -> Lead:
    return Lead(
        lead_id=row["lead_id"],
        status=row["status"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        first_name=row["first_name"],
        last_name=row["last_name"],
        email=row["email"],
        company_name=row["company_name"],
        company_domain=row["company_domain"],
        industry=row["industry"],
        company_size=row["company_size"],
        country=row["country"],
        job_title=row["job_title"],
        duplicate_of_lead_id=row["duplicate_of_lead_id"],
        suppressed=bool(row["suppressed"]),
        suppression_reason=row["suppression_reason"],
        email_verification_status=row["email_verification_status"],
        email_verification_provider=row["email_verification_provider"],
        email_verified_at=row["email_verified_at"],
        email_verification_reason=row["email_verification_reason"],
        email_verification_request_id=row["email_verification_request_id"],
        email_verification_config_version=row["email_verification_config_version"],
        verified_email=row["verified_email"],
        email_verification_source_status=row["email_verification_source_status"],
        email_verification_source_provider=row["email_verification_source_provider"],
        email_verification_source_reason=row["email_verification_source_reason"],
        email_verification_chain=json.loads(row["email_verification_chain_json"] or "[]"),
        email_verification_mx_provider=row["email_verification_mx_provider"],
        email_verification_low_confidence_reason=row["email_verification_low_confidence_reason"],
        email_local_evidence_level=row["email_local_evidence_level"],
        business_evidence=json.loads(row["business_evidence_json"]) if row["business_evidence_json"] else None,
        candidate_campaign_ids=json.loads(row["candidate_campaign_ids_json"] or "[]"),
        candidate_computed_at=row["candidate_computed_at"],
        pipeline_version=row["pipeline_version"],
        config_version=row["config_version"],
    )


_LEAD_COLUMNS = [
    "lead_id",
    "status",
    "first_name",
    "last_name",
    "email",
    "company_name",
    "company_domain",
    "industry",
    "company_size",
    "country",
    "job_title",
    "duplicate_of_lead_id",
    "suppressed",
    "suppression_reason",
    "email_verification_status",
    "email_verification_provider",
    "email_verified_at",
    "email_verification_reason",
    "email_verification_request_id",
    "email_verification_config_version",
    "verified_email",
    "email_verification_source_status",
    "email_verification_source_provider",
    "email_verification_source_reason",
    "email_verification_chain_json",
    "email_verification_mx_provider",
    "email_verification_low_confidence_reason",
    "email_local_evidence_level",
    "business_evidence_json",
    "candidate_campaign_ids_json",
    "candidate_computed_at",
    "pipeline_version",
    "config_version",
    "created_at",
    "updated_at",
]


def _lead_to_params(lead: Lead) -> tuple:
    return (
        lead.lead_id,
        lead.status,
        lead.first_name,
        lead.last_name,
        lead.email,
        lead.company_name,
        lead.company_domain,
        lead.industry,
        lead.company_size,
        lead.country,
        lead.job_title,
        lead.duplicate_of_lead_id,
        int(lead.suppressed),
        lead.suppression_reason,
        lead.email_verification_status,
        lead.email_verification_provider,
        lead.email_verified_at,
        lead.email_verification_reason,
        lead.email_verification_request_id,
        lead.email_verification_config_version,
        lead.verified_email,
        lead.email_verification_source_status,
        lead.email_verification_source_provider,
        lead.email_verification_source_reason,
        json.dumps(lead.email_verification_chain),
        lead.email_verification_mx_provider,
        lead.email_verification_low_confidence_reason,
        lead.email_local_evidence_level,
        json.dumps(lead.business_evidence) if lead.business_evidence is not None else None,
        json.dumps(lead.candidate_campaign_ids),
        lead.candidate_computed_at,
        lead.pipeline_version,
        lead.config_version,
        lead.created_at,
        lead.updated_at,
    )


def insert_lead(conn: sqlite3.Connection, lead: Lead) -> None:
    placeholders = ", ".join("?" for _ in _LEAD_COLUMNS)
    with conn:
        conn.execute(
            f"INSERT INTO leads ({', '.join(_LEAD_COLUMNS)}) VALUES ({placeholders})",
            _lead_to_params(lead),
        )


def update_lead(conn: sqlite3.Connection, lead: Lead) -> None:
    assignments = ", ".join(f"{col} = ?" for col in _LEAD_COLUMNS if col != "lead_id")
    params = _lead_to_params(lead)
    # drop the lead_id value (first column) from the SET clause params, then
    # append it back for the WHERE clause
    set_params = params[1:]
    with conn:
        conn.execute(
            f"UPDATE leads SET {assignments} WHERE lead_id = ?",
            (*set_params, lead.lead_id),
        )


def get_lead(conn: sqlite3.Connection, lead_id: str) -> Lead | None:
    row = conn.execute("SELECT * FROM leads WHERE lead_id = ?", (lead_id,)).fetchone()
    return _lead_from_row(row) if row else None


def find_lead_by_email(conn: sqlite3.Connection, email: str) -> Lead | None:
    row = conn.execute(
        "SELECT * FROM leads WHERE email = ? AND status != 'duplicate' LIMIT 1", (email,)
    ).fetchone()
    return _lead_from_row(row) if row else None


def find_lead_by_source_record(
    conn: sqlite3.Connection, source: str, source_record_id: str
) -> Lead | None:
    row = conn.execute(
        """
        SELECT leads.* FROM leads
        JOIN lead_sources ON lead_sources.lead_id = leads.lead_id
        WHERE lead_sources.source = ? AND lead_sources.source_record_id = ?
          AND leads.status != 'duplicate'
        LIMIT 1
        """,
        (source, source_record_id),
    ).fetchone()
    return _lead_from_row(row) if row else None


def find_lead_by_domain_and_name(
    conn: sqlite3.Connection, company_domain: str, first_name: str, last_name: str
) -> Lead | None:
    row = conn.execute(
        """
        SELECT * FROM leads
        WHERE company_domain = ? AND first_name = ? AND last_name = ?
          AND status != 'duplicate'
        LIMIT 1
        """,
        (company_domain, first_name, last_name),
    ).fetchone()
    return _lead_from_row(row) if row else None


def list_leads(conn: sqlite3.Connection, *, status: str | None = None) -> list[Lead]:
    if status is not None:
        rows = conn.execute("SELECT * FROM leads WHERE status = ?", (status,)).fetchall()
    else:
        rows = conn.execute("SELECT * FROM leads").fetchall()
    return [_lead_from_row(row) for row in rows]


# --- lead_sources ----------------------------------------------------------


def insert_lead_source(conn: sqlite3.Connection, source: LeadSource) -> int:
    with conn:
        cur = conn.execute(
            """
            INSERT INTO lead_sources (lead_id, source, source_record_id, raw_payload_json, ingested_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                source.lead_id,
                source.source,
                source.source_record_id,
                json.dumps(source.raw_payload) if source.raw_payload is not None else None,
                source.ingested_at,
            ),
        )
        return cur.lastrowid


def list_lead_sources(conn: sqlite3.Connection, lead_id: str) -> list[LeadSource]:
    rows = conn.execute(
        "SELECT * FROM lead_sources WHERE lead_id = ? ORDER BY ingested_at", (lead_id,)
    ).fetchall()
    return [
        LeadSource(
            id=row["id"],
            lead_id=row["lead_id"],
            source=row["source"],
            source_record_id=row["source_record_id"],
            raw_payload=json.loads(row["raw_payload_json"]) if row["raw_payload_json"] else None,
            ingested_at=row["ingested_at"],
        )
        for row in rows
    ]


# --- campaign_assignments ---------------------------------------------------


def _assignment_from_row(row: sqlite3.Row) -> CampaignAssignment:
    return CampaignAssignment(
        id=row["id"],
        lead_id=row["lead_id"],
        campaign_id=row["campaign_id"],
        assignment_status=row["assignment_status"],
        score_breakdown=json.loads(row["score_breakdown_json"]) if row["score_breakdown_json"] else None,
        personalization=json.loads(row["personalization_json"]) if row["personalization_json"] else None,
        template_id=row["template_id"],
        prepared_at=row["prepared_at"],
        run_id=row["run_id"],
        created_at=row["created_at"],
    )


def insert_campaign_assignment(conn: sqlite3.Connection, assignment: CampaignAssignment) -> int:
    with conn:
        cur = conn.execute(
            """
            INSERT INTO campaign_assignments
                (lead_id, campaign_id, assignment_status, score_breakdown_json,
                 personalization_json, template_id, prepared_at, run_id, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                assignment.lead_id,
                assignment.campaign_id,
                assignment.assignment_status,
                json.dumps(assignment.score_breakdown)
                if assignment.score_breakdown is not None
                else None,
                json.dumps(assignment.personalization)
                if assignment.personalization is not None
                else None,
                assignment.template_id,
                assignment.prepared_at,
                assignment.run_id,
                assignment.created_at,
            ),
        )
        return cur.lastrowid


def list_campaign_assignments(conn: sqlite3.Connection, lead_id: str) -> list[CampaignAssignment]:
    """Full append-only history for a lead, every row, oldest first —
    including superseded ones. For "what is this lead's current state per
    campaign right now", use list_current_assignments() instead."""
    rows = conn.execute(
        "SELECT * FROM campaign_assignments WHERE lead_id = ? ORDER BY id", (lead_id,)
    ).fetchall()
    return [_assignment_from_row(row) for row in rows]


def list_campaign_assignments_for_run(conn: sqlite3.Connection, run_id: str) -> list[CampaignAssignment]:
    """Every campaign_assignments row written DURING one specific run_id —
    the scoping tool a diagnostic/smoke-test script needs (2026-09-11) to
    report "what did THIS run do" without accidentally including unrelated
    historical rows from every other run ever executed against the same
    database. Never used by the pipeline itself (which is correctly
    run-scoped already via its own in-memory RunCounters) - this exists for
    external diagnostics/reporting only."""
    rows = conn.execute(
        "SELECT * FROM campaign_assignments WHERE run_id = ? ORDER BY id", (run_id,)
    ).fetchall()
    return [_assignment_from_row(row) for row in rows]


def get_current_assignment(
    conn: sqlite3.Connection, lead_id: str, campaign_id: str
) -> CampaignAssignment | None:
    """The latest row for one (lead_id, campaign_id) pair — i.e. that
    pair's current state, idempotently derived from history rather than a
    separately-maintained pointer."""
    row = conn.execute(
        """
        SELECT * FROM campaign_assignments
        WHERE lead_id = ? AND campaign_id = ?
        ORDER BY id DESC LIMIT 1
        """,
        (lead_id, campaign_id),
    ).fetchone()
    return _assignment_from_row(row) if row else None


def list_current_assignments(
    conn: sqlite3.Connection, lead_id: str, *, status: str | None = None
) -> list[CampaignAssignment]:
    """The latest row per campaign_id for this lead (campaign_id=NULL
    sentinel rows excluded) — i.e. every campaign this lead currently has
    *some* state for, one row each, optionally filtered to a specific
    current assignment_status (e.g. status="assigned" for "which campaigns
    is this lead currently approved for, right now")."""
    query = """
        SELECT ca.* FROM campaign_assignments ca
        INNER JOIN (
            SELECT campaign_id, MAX(id) AS max_id
            FROM campaign_assignments
            WHERE lead_id = ? AND campaign_id IS NOT NULL
            GROUP BY campaign_id
        ) latest ON ca.id = latest.max_id
    """
    params: list = [lead_id]
    if status is not None:
        query += " WHERE ca.assignment_status = ?"
        params.append(status)
    rows = conn.execute(query, params).fetchall()
    return [_assignment_from_row(row) for row in rows]


def list_lead_ids_with_current_assignment_status(
    conn: sqlite3.Connection, statuses: list[str]
) -> list[str]:
    """Every lead_id that RIGHT NOW has at least one (lead, campaign) pair
    whose latest row's assignment_status is in `statuses` — i.e. "which
    leads have some campaign match currently in one of these states",
    across the WHOLE leads table, not scoped to one already-known lead_id.

    Used by leadgen/campaigns/outreach_selection.py's automatic batch
    outreach-cycle orchestrator (leadgen/pipeline.py run_outreach_cycle())
    to discover every lead with an eligible assigned/retained_for_future
    match without the caller needing to already know which lead_ids to
    check — the whole point of an automatic, non-manual cycle."""
    placeholders = ", ".join("?" for _ in statuses)
    rows = conn.execute(
        f"""
        SELECT DISTINCT ca.lead_id FROM campaign_assignments ca
        INNER JOIN (
            SELECT lead_id, campaign_id, MAX(id) AS max_id
            FROM campaign_assignments
            WHERE campaign_id IS NOT NULL
            GROUP BY lead_id, campaign_id
        ) latest ON ca.id = latest.max_id
        WHERE ca.assignment_status IN ({placeholders})
        """,
        statuses,
    ).fetchall()
    return [row["lead_id"] for row in rows]


def list_stranded_export_pairs(conn: sqlite3.Connection, *, max_attempts: int) -> list[tuple[str, str]]:
    """(lead_id, campaign_id) pairs whose LATEST assignment row is
    'export_failed' (a write that gave up, e.g. on a Google Sheets rate
    limit) or 'campaign_prepared' with an unfinished export record (a crash
    mid-export), and whose export record has been tried fewer than
    `max_attempts` times. 2026-09-21: outreach selection deliberately never
    re-selects export_failed pairs (outreach_selection.py
    _ELIGIBLE_FOR_SELECTION), so before this query nothing ever retried
    them - 11 verified leads sat stranded for up to 10 days. Requiring an
    export record keeps a dry-run's leftover 'campaign_prepared' rows (which
    never create one) out of it."""
    rows = conn.execute(
        """
        SELECT ca.lead_id, ca.campaign_id FROM campaign_assignments ca
        INNER JOIN (
            SELECT lead_id, campaign_id, MAX(id) AS max_id
            FROM campaign_assignments
            WHERE campaign_id IS NOT NULL
            GROUP BY lead_id, campaign_id
        ) latest ON ca.id = latest.max_id
        INNER JOIN export_records er ON er.export_key = ca.campaign_id || ':' || ca.lead_id
        WHERE ca.assignment_status IN ('export_failed', 'campaign_prepared')
          AND er.status IN ('export_failed', 'export_pending')
          AND er.attempt_count < ?
        ORDER BY ca.id
        """,
        (max_attempts,),
    ).fetchall()
    return [(row["lead_id"], row["campaign_id"]) for row in rows]


def count_current_exported_assignments_for_campaign(
    conn: sqlite3.Connection, campaign_id: str, *, since_iso: str | None = None
) -> int:
    """How many DISTINCT (lead, campaign_id) pairs are CURRENTLY (latest
    row) status="exported" for this one campaign, optionally restricted to
    rows created at or after `since_iso` (2026-09-20, campaign lead-
    quantity target tracking — leadgen/campaigns/target_tracking.py). Mirrors
    list_lead_ids_with_current_assignment_status()'s exact latest-row-per-
    pair join, scoped to one campaign_id instead of "any campaign" — never
    counts an assignment twice, and never counts a pair whose LATEST state
    moved away from "exported" (e.g. a later reprocessing that changed it)."""
    query = """
        SELECT COUNT(*) AS n FROM campaign_assignments ca
        INNER JOIN (
            SELECT lead_id, campaign_id, MAX(id) AS max_id
            FROM campaign_assignments
            WHERE campaign_id = ?
            GROUP BY lead_id, campaign_id
        ) latest ON ca.id = latest.max_id
        WHERE ca.assignment_status = 'exported'
    """
    params: list = [campaign_id]
    if since_iso is not None:
        query += " AND ca.created_at >= ?"
        params.append(since_iso)
    row = conn.execute(query, params).fetchone()
    return row["n"] if row else 0


def count_current_assignments_for_campaign_by_statuses(
    conn: sqlite3.Connection, campaign_id: str, statuses: list[str]
) -> int:
    """How many DISTINCT (lead, campaign_id) pairs are CURRENTLY (latest
    row) in one of `statuses` for this one campaign — same latest-row-per-
    pair join as count_current_exported_assignments_for_campaign(), just
    generalized to any status set. 2026-09-08 "continuous campaign-
    coverage/replenishment" requirement (item 4, inventory/reserve buffer):
    used with statuses=["assigned", "retained_for_future"] to count a
    campaign's currently USABLE inventory — assignments that already
    passed the full CLAUDE.md §12A verification gate and routing (they
    only ever reach "assigned"/"retained_for_future" after that) and are
    ready for a future outreach cycle to export, without sourcing anything
    new. Never counts a raw/unverified discovery — see leadgen/campaigns/
    target_tracking.py's compute_campaign_replenishment_status()."""
    if not statuses:
        return 0
    placeholders = ", ".join("?" for _ in statuses)
    query = f"""
        SELECT COUNT(*) AS n FROM campaign_assignments ca
        INNER JOIN (
            SELECT lead_id, campaign_id, MAX(id) AS max_id
            FROM campaign_assignments
            WHERE campaign_id = ?
            GROUP BY lead_id, campaign_id
        ) latest ON ca.id = latest.max_id
        WHERE ca.assignment_status IN ({placeholders})
    """
    row = conn.execute(query, [campaign_id, *statuses]).fetchone()
    return row["n"] if row else 0


def count_exportable_current_assignments_for_campaign(
    conn: sqlite3.Connection, campaign_id: str, statuses: list[str], ttl_days: int,
) -> int:
    """2026-10-23: like count_current_assignments_for_campaign_by_statuses(),
    but counts ONLY pairs whose lead could actually be exported right now -
    verified, not suppressed, and not needing re-verification
    (email_verify.needs_verification: TTL / changed email). Real defect it
    fixes: retained pairs on aged-out or since-failed leads were counted as
    "usable inventory", so a campaign could look stocked ("target+reserve
    met") and get no sourcing while none of that inventory was exportable."""
    from leadgen.verification.email_verify import needs_verification

    if not statuses:
        return 0
    placeholders = ", ".join("?" for _ in statuses)
    rows = conn.execute(
        f"""
        SELECT ca.lead_id FROM campaign_assignments ca
        INNER JOIN (
            SELECT lead_id, campaign_id, MAX(id) AS max_id
            FROM campaign_assignments WHERE campaign_id = ? GROUP BY lead_id, campaign_id
        ) latest ON ca.id = latest.max_id
        WHERE ca.assignment_status IN ({placeholders})
        """,
        [campaign_id, *statuses],
    ).fetchall()
    count = 0
    for row in rows:
        lead = get_lead(conn, row["lead_id"])
        if (
            lead is not None and not lead.suppressed and lead.email_verification_status == "verified"
            and not needs_verification(lead, ttl_days)
            and not has_open_quarantine_entry(conn, lead.lead_id)  # 2026-11-02: held = not exportable
            and not _contacted_by_other_campaign(conn, lead, campaign_id)  # 2026-11-16: global restriction
        ):
            count += 1
    return count


def _contacted_by_other_campaign(conn: sqlite3.Connection, lead, campaign_id: str) -> bool:
    """2026-11-16: the pair would be rejected by the global cross-campaign
    restriction (leadgen/campaigns/company_claims.py), so it is not usable
    inventory for this campaign."""
    from leadgen.campaigns.company_claims import blocking_contact

    return blocking_contact(conn, lead_id=lead.lead_id, email=lead.email, company_domain=lead.company_domain,
                            campaign_id=campaign_id) is not None


# --- export_records ----------------------------------------------------------


def get_export_record_by_key(conn: sqlite3.Connection, export_key: str) -> ExportRecord | None:
    row = conn.execute(
        "SELECT * FROM export_records WHERE export_key = ?", (export_key,)
    ).fetchone()
    return _export_record_from_row(row) if row else None


def _export_record_from_row(row: sqlite3.Row) -> ExportRecord:
    return ExportRecord(
        export_id=row["export_id"],
        lead_id=row["lead_id"],
        campaign_id=row["campaign_id"],
        export_key=row["export_key"],
        status=row["status"],
        attempt_count=row["attempt_count"],
        last_error=row["last_error"],
        sheet_row_ref=row["sheet_row_ref"],
        exported_at=row["exported_at"],
        run_id=row["run_id"],
    )


def insert_export_record(conn: sqlite3.Connection, record: ExportRecord) -> None:
    with conn:
        conn.execute(
            """
            INSERT INTO export_records
                (export_id, lead_id, campaign_id, export_key, status, attempt_count,
                 last_error, sheet_row_ref, exported_at, run_id)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                record.export_id,
                record.lead_id,
                record.campaign_id,
                record.export_key,
                record.status,
                record.attempt_count,
                record.last_error,
                record.sheet_row_ref,
                record.exported_at,
                record.run_id,
            ),
        )


def update_export_record(conn: sqlite3.Connection, record: ExportRecord) -> None:
    with conn:
        conn.execute(
            """
            UPDATE export_records
            SET status = ?, attempt_count = ?, last_error = ?, sheet_row_ref = ?,
                exported_at = ?, run_id = ?
            WHERE export_id = ?
            """,
            (
                record.status,
                record.attempt_count,
                record.last_error,
                record.sheet_row_ref,
                record.exported_at,
                record.run_id,
                record.export_id,
            ),
        )


def finalize_export_success(
    conn: sqlite3.Connection, record: ExportRecord, assignment: CampaignAssignment
) -> int:
    """2026-10-13 real production bug fix: export_lead() used to call
    update_export_record() (its own commit) and then insert_campaign_
    assignment() (a SEPARATE commit) as two independent transactions after
    a successful Google Sheets write. A crash between the two (confirmed in
    data/leadgen.db: run 5a44490427d64656a644a6cc05a36244, status=
    'interrupted' — the export_records row for lead 074579fda0c54b6d9d
    6d0bd7f7a95fca/camp-03 reached status='exported' with a real
    exported_at/export_id, but its campaign_assignments latest row was
    never updated past 'campaign_prepared') left the lead's own assignment
    bookkeeping silently wrong even though the real export had already
    succeeded — a CLAUDE.md "never silently wrong" violation, though
    harmless by luck here since neither list_stranded_export_pairs() (which
    requires export_records.status IN ('export_failed','export_pending'))
    nor outreach_selection.py's _ELIGIBLE_FOR_SELECTION (which excludes
    'campaign_prepared') would ever re-select or re-export it.

    This performs both writes as ONE atomic transaction (a single `with
    conn:` block, not two) — a crash between them is no longer possible;
    either both land or neither does. Duplicates insert_campaign_
    assignment()'s/update_export_record()'s own SQL rather than calling
    them, specifically to avoid their individual self-committing `with
    conn:` blocks, which is the one property that must not be reused here."""
    with conn:
        conn.execute(
            """
            UPDATE export_records
            SET status = ?, attempt_count = ?, last_error = ?, sheet_row_ref = ?,
                exported_at = ?, run_id = ?
            WHERE export_id = ?
            """,
            (
                record.status,
                record.attempt_count,
                record.last_error,
                record.sheet_row_ref,
                record.exported_at,
                record.run_id,
                record.export_id,
            ),
        )
        cur = conn.execute(
            """
            INSERT INTO campaign_assignments
                (lead_id, campaign_id, assignment_status, score_breakdown_json,
                 personalization_json, template_id, prepared_at, run_id, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                assignment.lead_id,
                assignment.campaign_id,
                assignment.assignment_status,
                json.dumps(assignment.score_breakdown)
                if assignment.score_breakdown is not None
                else None,
                json.dumps(assignment.personalization)
                if assignment.personalization is not None
                else None,
                assignment.template_id,
                assignment.prepared_at,
                assignment.run_id,
                assignment.created_at,
            ),
        )
        return cur.lastrowid


# --- suppression_entries -----------------------------------------------------


def insert_suppression_entry(
    conn: sqlite3.Connection,
    *,
    type: str,
    value: str,
    reason: str | None = None,
    source: str | None = None,
) -> None:
    with conn:
        conn.execute(
            """
            INSERT INTO suppression_entries (type, value, reason, source, created_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(type, value) DO NOTHING
            """,
            (type, value, reason, source, now_iso()),
        )


def is_email_suppressed(conn: sqlite3.Connection, email: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM suppression_entries WHERE type = 'email' AND value = ?", (email,)
    ).fetchone()
    return row is not None


def is_domain_suppressed(conn: sqlite3.Connection, domain: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM suppression_entries WHERE type = 'domain' AND value = ?", (domain,)
    ).fetchone()
    return row is not None


# --- processing_errors ------------------------------------------------------


def insert_processing_error(conn: sqlite3.Connection, error: ProcessingError) -> int:
    with conn:
        cur = conn.execute(
            """
            INSERT INTO processing_errors
                (run_id, stage, operation, lead_id, campaign_id, provider,
                 error_type, message, timestamp, retryable, attempt_count)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                error.run_id,
                error.stage,
                error.operation,
                error.lead_id,
                error.campaign_id,
                error.provider,
                error.error_type,
                error.message,
                error.timestamp,
                None if error.retryable is None else int(error.retryable),
                error.attempt_count,
            ),
        )
        return cur.lastrowid


def list_processing_errors(
    conn: sqlite3.Connection, *, run_id: str | None = None, lead_id: str | None = None
) -> list[ProcessingError]:
    query = "SELECT * FROM processing_errors WHERE 1=1"
    params: list = []
    if run_id is not None:
        query += " AND run_id = ?"
        params.append(run_id)
    if lead_id is not None:
        query += " AND lead_id = ?"
        params.append(lead_id)
    rows = conn.execute(query, params).fetchall()
    return [
        ProcessingError(
            id=row["id"],
            run_id=row["run_id"],
            stage=row["stage"],
            operation=row["operation"],
            lead_id=row["lead_id"],
            campaign_id=row["campaign_id"],
            provider=row["provider"],
            error_type=row["error_type"],
            message=row["message"],
            timestamp=row["timestamp"],
            retryable=None if row["retryable"] is None else bool(row["retryable"]),
            attempt_count=row["attempt_count"],
        )
        for row in rows
    ]


# --- runs --------------------------------------------------------------------


def insert_run(conn: sqlite3.Connection, run: Run) -> None:
    with conn:
        conn.execute(
            """
            INSERT INTO runs (run_id, started_at, ended_at, pipeline_version,
                               config_version, dry_run, status, counts_json)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                run.run_id,
                run.started_at,
                run.ended_at,
                run.pipeline_version,
                run.config_version,
                int(run.dry_run),
                run.status,
                json.dumps(run.counts) if run.counts is not None else None,
            ),
        )


def update_run(conn: sqlite3.Connection, run: Run) -> None:
    with conn:
        conn.execute(
            """
            UPDATE runs SET ended_at = ?, status = ?, counts_json = ?
            WHERE run_id = ?
            """,
            (
                run.ended_at,
                run.status,
                json.dumps(run.counts) if run.counts is not None else None,
                run.run_id,
            ),
        )


def get_run(conn: sqlite3.Connection, run_id: str) -> Run | None:
    row = conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
    if not row:
        return None
    return Run(
        run_id=row["run_id"],
        started_at=row["started_at"],
        dry_run=bool(row["dry_run"]),
        ended_at=row["ended_at"],
        pipeline_version=row["pipeline_version"],
        config_version=row["config_version"],
        status=row["status"],
        counts=json.loads(row["counts_json"]) if row["counts_json"] else None,
    )


# --- quarantine_entries -------------------------------------------------------


def insert_quarantine_entry(conn: sqlite3.Connection, entry: QuarantineEntry) -> int:
    with conn:
        cur = conn.execute(
            """
            INSERT INTO quarantine_entries
                (lead_id, reason_category, details, created_at, resolved, resolved_at, resolution_note)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                entry.lead_id,
                entry.reason_category,
                entry.details,
                entry.created_at,
                int(entry.resolved),
                entry.resolved_at,
                entry.resolution_note,
            ),
        )
        return cur.lastrowid


def list_quarantine_entries(
    conn: sqlite3.Connection, *, resolved: bool | None = None
) -> list[QuarantineEntry]:
    if resolved is None:
        rows = conn.execute("SELECT * FROM quarantine_entries").fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM quarantine_entries WHERE resolved = ?", (int(resolved),)
        ).fetchall()
    return [
        QuarantineEntry(
            id=row["id"],
            lead_id=row["lead_id"],
            reason_category=row["reason_category"],
            details=row["details"],
            created_at=row["created_at"],
            resolved=bool(row["resolved"]),
            resolved_at=row["resolved_at"],
            resolution_note=row["resolution_note"],
        )
        for row in rows
    ]


def has_open_quarantine_entry(conn: sqlite3.Connection, lead_id: str) -> bool:
    """True while the lead has any UNRESOLVED review entry (CLAUDE.md §28).
    Such a lead is ineligible for outreach selection and export until a
    human resolves the entry (leadgen/quarantine/review_queue.resolve())."""
    row = conn.execute(
        "SELECT 1 FROM quarantine_entries WHERE lead_id = ? AND resolved = 0 LIMIT 1", (lead_id,)
    ).fetchone()
    return row is not None


def resolve_quarantine_entry(conn: sqlite3.Connection, entry_id: int, note: str | None = None) -> None:
    with conn:
        conn.execute(
            "UPDATE quarantine_entries SET resolved = 1, resolved_at = ?, resolution_note = ? WHERE id = ?",
            (now_iso(), note, entry_id),
        )


# --- provider_cache ----------------------------------------------------------


def get_cached(conn: sqlite3.Connection, provider: str, cache_key: str) -> ProviderCacheEntry | None:
    row = conn.execute(
        "SELECT * FROM provider_cache WHERE provider = ? AND cache_key = ?", (provider, cache_key)
    ).fetchone()
    if not row:
        return None
    return ProviderCacheEntry(
        id=row["id"],
        provider=row["provider"],
        cache_key=row["cache_key"],
        status=row["status"],
        result=json.loads(row["result_json"]) if row["result_json"] else None,
        fetched_at=row["fetched_at"],
    )


def set_cached(
    conn: sqlite3.Connection, provider: str, cache_key: str, *, status: str, result: dict | list | None
) -> None:
    with conn:
        conn.execute(
            """
            INSERT INTO provider_cache (provider, cache_key, status, result_json, fetched_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(provider, cache_key) DO UPDATE SET
                status = excluded.status,
                result_json = excluded.result_json,
                fetched_at = excluded.fetched_at
            """,
            (provider, cache_key, status, json.dumps(result) if result is not None else None, now_iso()),
        )


# --- provider quota pools (leadgen/common/quota_policy.py) ----------------


def get_quota_pool(conn: sqlite3.Connection, provider_key: str, pool: str) -> QuotaPoolObservation | None:
    row = conn.execute(
        "SELECT * FROM provider_quota_pools WHERE provider_key = ? AND pool = ?", (provider_key, pool)
    ).fetchone()
    if not row:
        return None
    return QuotaPoolObservation(
        id=row["id"],
        provider_key=row["provider_key"],
        pool=row["pool"],
        used=row["used"],
        limit_value=row["limit_value"],
        observed_at=row["observed_at"],
        source=row["source"],
    )


def list_quota_pools(conn: sqlite3.Connection, provider_key: str) -> list[QuotaPoolObservation]:
    rows = conn.execute(
        "SELECT * FROM provider_quota_pools WHERE provider_key = ? ORDER BY pool", (provider_key,)
    ).fetchall()
    return [
        QuotaPoolObservation(
            id=row["id"], provider_key=row["provider_key"], pool=row["pool"],
            used=row["used"], limit_value=row["limit_value"],
            observed_at=row["observed_at"], source=row["source"],
        )
        for row in rows
    ]


def set_quota_pool(
    conn: sqlite3.Connection, provider_key: str, pool: str, *, used: int, limit_value: int, source: str
) -> None:
    """Upsert - always reflects the LATEST observation for this
    (provider_key, pool). Only ever called from a deliberate quota refresh
    (e.g. leadgen/sourcing/providers.py's refresh_hunter_quota_pools),
    never invented/estimated by pipeline code."""
    with conn:
        conn.execute(
            """
            INSERT INTO provider_quota_pools (provider_key, pool, used, limit_value, observed_at, source)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(provider_key, pool) DO UPDATE SET
                used = excluded.used,
                limit_value = excluded.limit_value,
                observed_at = excluded.observed_at,
                source = excluded.source
            """,
            (provider_key, pool, used, limit_value, now_iso(), source),
        )


def _apify_paid_budget_call_from_row(row: sqlite3.Row) -> ApifyPaidBudgetCall:
    return ApifyPaidBudgetCall(
        id=row["id"], account_label=row["account_label"], run_id=row["run_id"],
        workflow_name=row["workflow_name"], campaign_id=row["campaign_id"], actor_id=row["actor_id"],
        task=row["task"], status=row["status"], block_reason=row["block_reason"],
        estimated_cost_usd=row["estimated_cost_usd"], actual_cost_usd=row["actual_cost_usd"],
        items_returned=row["items_returned"], unique_new_candidates=row["unique_new_candidates"],
        qualified_leads_produced=row["qualified_leads_produced"],
        created_at=row["created_at"], resolved_at=row["resolved_at"],
        apify_run_id=row["apify_run_id"] if "apify_run_id" in row.keys() else None,
        actual_cost_source=row["actual_cost_source"] if "actual_cost_source" in row.keys() else None,
    )


def insert_apify_paid_budget_call(conn: sqlite3.Connection, call: ApifyPaidBudgetCall) -> int:
    """Always inserted first as the attempt is authorized/blocked (CLAUDE.md
    §7 - a blocked operation is recorded too, never silently skipped) -
    leadgen/common/apify_paid_budget.py is the only writer. Returns the new
    row's id, used later by resolve_apify_paid_budget_call() to record the
    real outcome once known."""
    with conn:
        cur = conn.execute(
            """
            INSERT INTO apify_paid_budget_calls
                (account_label, run_id, workflow_name, campaign_id, actor_id, task, status,
                 block_reason, estimated_cost_usd, actual_cost_usd, items_returned,
                 unique_new_candidates, qualified_leads_produced, created_at, resolved_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                call.account_label, call.run_id, call.workflow_name, call.campaign_id, call.actor_id,
                call.task, call.status, call.block_reason, call.estimated_cost_usd, call.actual_cost_usd,
                call.items_returned, call.unique_new_candidates, call.qualified_leads_produced,
                call.created_at, call.resolved_at,
            ),
        )
        return cur.lastrowid


def resolve_apify_paid_budget_call(
    conn: sqlite3.Connection, call_id: int, *, status: str, resolved_at: str,
    actual_cost_usd: float | None = None, items_returned: int | None = None,
    unique_new_candidates: int | None = None, qualified_leads_produced: int | None = None,
    block_reason: str | None = None,
) -> None:
    """Updates a 'reserved' row with its real outcome - the ONLY update this
    table's rows ever receive, exactly once, after the real call (or the
    circuit breaker's own refusal) is known. `actual_cost_usd` stays NULL
    when real per-call billing data is not available (CLAUDE.md §27/this
    task §7 - never invent an actual cost; the already-stored
    estimated_cost_usd remains the conservative provisional figure)."""
    with conn:
        conn.execute(
            """
            UPDATE apify_paid_budget_calls
            SET status = ?, resolved_at = ?, actual_cost_usd = ?, items_returned = ?,
                unique_new_candidates = ?, qualified_leads_produced = ?, block_reason = ?
            WHERE id = ?
            """,
            (
                status, resolved_at, actual_cost_usd, items_returned,
                unique_new_candidates, qualified_leads_produced, block_reason, call_id,
            ),
        )


def list_apify_paid_budget_calls_since(
    conn: sqlite3.Connection, account_label: str, since_iso: str
) -> list[ApifyPaidBudgetCall]:
    """Every call row (any status) for this account created at or after
    `since_iso` - the raw material leadgen/common/apify_paid_budget.py's
    spend-so-far / daily-spend / per-workflow computations aggregate over.
    Ordered oldest-first so a caller can reconstruct running totals if
    needed."""
    rows = conn.execute(
        """
        SELECT * FROM apify_paid_budget_calls
        WHERE account_label = ? AND created_at >= ?
        ORDER BY id
        """,
        (account_label, since_iso),
    ).fetchall()
    return [_apify_paid_budget_call_from_row(row) for row in rows]


def record_apify_call_actual_cost(
    conn: sqlite3.Connection, ledger_id: int, *, actual_cost_usd: float, apify_run_id: str, source: str,
) -> bool:
    """Writes a ledger row's REAL cost exactly once (2026-10-26). Refuses -
    returns False - when the row already has an actual cost or the same
    Apify run is already attached to another row, so a reconciliation can
    never double-count or overwrite."""
    with conn:
        taken = conn.execute(
            "SELECT 1 FROM apify_paid_budget_calls WHERE apify_run_id = ? AND id != ?", (apify_run_id, ledger_id)
        ).fetchone()
        if taken:
            return False
        cur = conn.execute(
            "UPDATE apify_paid_budget_calls SET actual_cost_usd = ?, apify_run_id = ?, actual_cost_source = ? "
            "WHERE id = ? AND actual_cost_usd IS NULL",
            (float(actual_cost_usd), apify_run_id, source, ledger_id),
        )
        return cur.rowcount == 1


def list_apify_paid_budget_calls_for_run(conn: sqlite3.Connection, run_id: str) -> list[ApifyPaidBudgetCall]:
    """Every call row for ONE workflow run - leadgen/common/
    apify_paid_budget.py's per-workflow $ cap and max-runs-per-workflow cap
    both aggregate over exactly this."""
    rows = conn.execute(
        "SELECT * FROM apify_paid_budget_calls WHERE run_id = ? ORDER BY id", (run_id,)
    ).fetchall()
    return [_apify_paid_budget_call_from_row(row) for row in rows]


# --- location_coverage (geographic sourcing coverage, 2026-09-02) ----------
# Plain CRUD only, same convention as every table above — the actual
# "which location is next"/"mark completed" business logic lives in
# leadgen/sourcing/location_coverage.py, never here.


def _location_coverage_from_row(row: sqlite3.Row) -> LocationCoverage:
    return LocationCoverage(
        id=row["id"],
        country=row["country"],
        state=row["state"],
        city_or_area=row["city_or_area"],
        coverage_status=row["coverage_status"],
        sequence_index=row["sequence_index"],
        first_processed_at=row["first_processed_at"],
        last_processed_at=row["last_processed_at"],
        businesses_discovered=row["businesses_discovered"],
        canonical_leads_created=row["canonical_leads_created"],
        duplicates=row["duplicates"],
        suppressed=row["suppressed"],
        unmatched=row["unmatched"],
        exportable=row["exportable"],
        last_run_id=row["last_run_id"],
        notes=row["notes"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def sync_location_coverage(conn: sqlite3.Connection, config: LocationCoverageConfig) -> None:
    """Seeds location_coverage from config/location_coverage.yaml —
    INSERT-only (ON CONFLICT DO NOTHING): an already-existing row's
    progress (coverage_status, stats, timestamps) is NEVER reset by a
    re-sync, unlike sync_campaigns()'s full overwrite. A new city/state
    added to the config later is picked up on the next call; a location
    already tracked keeps its real history regardless of how many times
    this runs (CLAUDE.md §6: safe to re-run)."""
    now = now_iso()
    with conn:
        for state_index, state_cfg in enumerate(config.states):
            conn.execute(
                """
                INSERT INTO location_coverage
                    (country, state, city_or_area, coverage_status, sequence_index, created_at, updated_at)
                VALUES (?, ?, NULL, 'queued', ?, ?, ?)
                ON CONFLICT DO NOTHING
                """,
                (config.country, state_cfg.state, state_index, now, now),
            )
            for city_index, city in enumerate(state_cfg.cities):
                conn.execute(
                    """
                    INSERT INTO location_coverage
                        (country, state, city_or_area, coverage_status, sequence_index, created_at, updated_at)
                    VALUES (?, ?, ?, 'queued', ?, ?, ?)
                    ON CONFLICT DO NOTHING
                    """,
                    (config.country, state_cfg.state, city, city_index, now, now),
                )


def get_state_coverage(conn: sqlite3.Connection, country: str, state: str) -> LocationCoverage | None:
    row = conn.execute(
        "SELECT * FROM location_coverage WHERE country = ? AND state = ? AND city_or_area IS NULL",
        (country, state),
    ).fetchone()
    return _location_coverage_from_row(row) if row else None


def get_active_state(conn: sqlite3.Connection, country: str) -> LocationCoverage | None:
    """The one state (if any) currently being sourced — at most one row
    can ever have coverage_status='in_progress' at the state level, since
    only leadgen/sourcing/location_coverage.py's activation logic sets
    that status, one state at a time."""
    row = conn.execute(
        "SELECT * FROM location_coverage WHERE country = ? AND city_or_area IS NULL AND coverage_status = 'in_progress'",
        (country,),
    ).fetchone()
    return _location_coverage_from_row(row) if row else None


def list_location_coverage_for_state(conn: sqlite3.Connection, country: str, state: str) -> list[LocationCoverage]:
    """Every city/area row within one state, in configured sequence
    order."""
    rows = conn.execute(
        "SELECT * FROM location_coverage WHERE country = ? AND state = ? AND city_or_area IS NOT NULL "
        "ORDER BY sequence_index",
        (country, state),
    ).fetchall()
    return [_location_coverage_from_row(row) for row in rows]


def list_all_location_coverage(conn: sqlite3.Connection, country: str | None = None) -> list[LocationCoverage]:
    """Every row (state-level and city-level) — used by the tracking
    Sheet export (leadgen/export/location_tracking_sheet.py), never by
    pipeline/selection logic."""
    if country is not None:
        rows = conn.execute(
            "SELECT * FROM location_coverage WHERE country = ? ORDER BY state, sequence_index", (country,)
        ).fetchall()
    else:
        rows = conn.execute("SELECT * FROM location_coverage ORDER BY country, state, sequence_index").fetchall()
    return [_location_coverage_from_row(row) for row in rows]


def update_location_coverage(conn: sqlite3.Connection, location: LocationCoverage) -> None:
    if location.id is None:
        raise ValueError("update_location_coverage requires an existing row's id")
    location.updated_at = now_iso()
    with conn:
        conn.execute(
            """
            UPDATE location_coverage SET
                coverage_status = ?, first_processed_at = ?, last_processed_at = ?,
                businesses_discovered = ?, canonical_leads_created = ?, duplicates = ?,
                suppressed = ?, unmatched = ?, exportable = ?, last_run_id = ?, notes = ?,
                updated_at = ?
            WHERE id = ?
            """,
            (
                location.coverage_status,
                location.first_processed_at,
                location.last_processed_at,
                location.businesses_discovered,
                location.canonical_leads_created,
                location.duplicates,
                location.suppressed,
                location.unmatched,
                location.exportable,
                location.last_run_id,
                location.notes,
                location.updated_at,
                location.id,
            ),
        )


# --- location_industry_units (2026-09-21, bounded/resumable geographic
# sourcing) -----------------------------------------------------------------


def ensure_location_industry_units(
    conn: sqlite3.Connection, location_coverage_id: int, canonical_industries: list[str]
) -> None:
    """Seeds one 'pending' row per canonical industry for this location —
    additive/idempotent (INSERT OR IGNORE keyed on the UNIQUE(location_
    coverage_id, canonical_industry) index): calling this again with the
    SAME industries is a no-op; calling it with a NEWLY-mapped industry
    (e.g. a config change) adds just that one new pending row, never
    touching or resetting any already-completed unit."""
    now = now_iso()
    with conn:
        conn.executemany(
            """
            INSERT OR IGNORE INTO location_industry_units
                (location_coverage_id, canonical_industry, status, created_at)
            VALUES (?, ?, 'pending', ?)
            """,
            [(location_coverage_id, industry, now) for industry in canonical_industries],
        )


def _location_industry_unit_from_row(row: sqlite3.Row) -> LocationIndustryUnit:
    return LocationIndustryUnit(
        id=row["id"],
        location_coverage_id=row["location_coverage_id"],
        canonical_industry=row["canonical_industry"],
        status=row["status"],
        run_id=row["run_id"],
        processed_at=row["processed_at"],
        created_at=row["created_at"],
    )


def list_location_industry_units(
    conn: sqlite3.Connection, location_coverage_id: int, *, status: str | None = None
) -> list[LocationIndustryUnit]:
    """All units for this location, in creation order (== the order they
    were first seeded, which mirrors the LocationSourcingPlan's own
    deterministic order) — optionally filtered to one status."""
    query = "SELECT * FROM location_industry_units WHERE location_coverage_id = ?"
    params: list = [location_coverage_id]
    if status is not None:
        query += " AND status = ?"
        params.append(status)
    query += " ORDER BY id"
    rows = conn.execute(query, params).fetchall()
    return [_location_industry_unit_from_row(row) for row in rows]


def count_pending_location_industry_units(conn: sqlite3.Connection, location_coverage_id: int) -> int:
    row = conn.execute(
        "SELECT COUNT(*) AS n FROM location_industry_units WHERE location_coverage_id = ? AND status = 'pending'",
        (location_coverage_id,),
    ).fetchone()
    return row["n"] if row else 0


def count_pending_location_industry_units_for_industries(
    conn: sqlite3.Connection, canonical_industries: list[str]
) -> int:
    """2026-09-10 'fair campaign sourcing allocation' fix (leadgen.pipeline.
    run_campaign_deficit_driven_sourcing_cycle()) — system-wide (every
    configured location, not just one), used to answer "does this campaign
    have ANY real sourceable work left ANYWHERE right now, for any of its
    own industries". A campaign whose answer is 0 must not indefinitely
    hold up OTHER campaigns' real fair-share priority just because it can
    never itself reach its guaranteed floor (a real, distinct outcome from
    being crowded out by another campaign's backlog — see that function's
    own docstring)."""
    if not canonical_industries:
        return 0
    placeholders = ", ".join("?" for _ in canonical_industries)
    row = conn.execute(
        f"SELECT COUNT(*) AS n FROM location_industry_units WHERE status = 'pending' AND canonical_industry IN ({placeholders})",
        canonical_industries,
    ).fetchone()
    return row["n"] if row else 0


def count_seeded_locations_for_industries(conn: sqlite3.Connection, canonical_industries: list[str]) -> int:
    """Companion to count_pending_location_industry_units_for_industries()
    above — DISTINCT locations that have EVER been checked (any status —
    'pending' or 'completed') for at least one of these industries,
    regardless of which cycle/script run did the checking. Used together
    with the total configured-location count to distinguish "genuinely
    checked everywhere and found nothing" (a real exhausted state) from
    "simply hasn't been looked at anywhere yet" (zero pending purely
    because nothing has been seeded there yet, which must NOT be treated
    as exhaustion — see leadgen.pipeline.run_campaign_deficit_driven_
    sourcing_cycle()'s fair-allocation fix)."""
    if not canonical_industries:
        return 0
    placeholders = ", ".join("?" for _ in canonical_industries)
    row = conn.execute(
        f"SELECT COUNT(DISTINCT location_coverage_id) AS n FROM location_industry_units "
        f"WHERE canonical_industry IN ({placeholders})",
        canonical_industries,
    ).fetchone()
    return row["n"] if row else 0


# Outcomes where the search did NOT really happen - the unit must stay
# pending and be retried, never closed as "searched" (2026-10-24: 12 units
# had been closed on provider outages, and contact-discovery outages were
# reported as "no qualifying businesses found").
RETRYABLE_UNIT_OUTCOMES = frozenset({
    "provider_quota_exhausted", "provider_unavailable", "contact_discovery_unavailable", "paid_budget_exhausted",
})


def record_location_unit_attempt(
    conn: sqlite3.Connection, location_coverage_id: int, canonical_industry: str, *,
    outcome: str, run_id: str | None,
) -> None:
    """Every attempt is counted and its outcome kept, whether or not the
    unit is completed (see RETRYABLE_UNIT_OUTCOMES)."""
    with conn:
        conn.execute(
            "UPDATE location_industry_units SET attempts = attempts + 1, last_outcome = ?, last_attempt_at = ?, "
            "run_id = COALESCE(?, run_id) WHERE location_coverage_id = ? AND canonical_industry = ?",
            (outcome, now_iso(), run_id, location_coverage_id, canonical_industry),
        )


def deferred_location_unit_industries(
    conn: sqlite3.Connection, location_coverage_id: int, *, retry_limit: int, since_iso: str,
) -> set[str]:
    """Pending units at this location that already failed `retry_limit`
    times on a retryable outcome, the last time at/after `since_iso` (the
    cooldown start) - the walk skips them until the cooldown passes
    (PipelineConfig.location_unit_retry_limit). Read-only; retry_limit 0 ->
    nothing is deferred."""
    if retry_limit <= 0:
        return set()
    placeholders = ",".join("?" for _ in RETRYABLE_UNIT_OUTCOMES)
    rows = conn.execute(
        f"SELECT canonical_industry FROM location_industry_units WHERE location_coverage_id = ? "
        f"AND status = 'pending' AND attempts >= ? AND last_attempt_at >= ? AND last_outcome IN ({placeholders})",
        (location_coverage_id, retry_limit, since_iso, *sorted(RETRYABLE_UNIT_OUTCOMES)),
    ).fetchall()
    return {row["canonical_industry"] for row in rows}


def qualified_leads_for_run(conn: sqlite3.Connection, run_id: str) -> int:
    """Distinct leads that passed routing for at least one campaign in this
    run - "qualified" = verified AND approved by the router (any of the
    post-assignment statuses)."""
    row = conn.execute(
        "SELECT COUNT(DISTINCT lead_id) AS n FROM campaign_assignments WHERE run_id = ? AND campaign_id IS NOT NULL "
        "AND assignment_status IN ('assigned', 'retained_for_future', 'outreach_selected', 'campaign_prepared', "
        "'exported')",
        (run_id,),
    ).fetchone()
    return int(row["n"] or 0)


def record_search_yield(
    conn: sqlite3.Connection, *, search_kind: str, outcome: str, run_id: str | None,
    campaign_id: str | None = None, location_coverage_id: int | None = None, location_label: str | None = None,
    canonical_industry: str | None = None, query_term: str | None = None, state: str | None = None,
    discovered: int = 0, duplicates: int = 0, qualified_leads: int = 0, exported: int = 0,
) -> None:
    with conn:
        conn.execute(
            "INSERT INTO search_yield_log (search_kind, campaign_id, location_coverage_id, location_label, "
            "canonical_industry, query_term, state, run_id, outcome, discovered, duplicates, new_leads, "
            "qualified_leads, exported, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (search_kind, campaign_id, location_coverage_id, location_label, canonical_industry, query_term, state,
             run_id, outcome, max(int(discovered), 0), max(int(duplicates), 0),
             max(int(discovered) - int(duplicates), 0), max(int(qualified_leads), 0), max(int(exported), 0),
             now_iso()),
        )


def location_qualified_yield(conn: sqlite3.Connection) -> dict[int, int]:
    """{location_coverage_id: qualified leads found there} from real searches."""
    return {
        int(r["loc"]): int(r["q"] or 0)
        for r in conn.execute(
            "SELECT location_coverage_id AS loc, SUM(qualified_leads) AS q FROM search_yield_log "
            "WHERE location_coverage_id IS NOT NULL GROUP BY location_coverage_id"
        )
    }


def mark_location_industry_unit_completed(
    conn: sqlite3.Connection, location_coverage_id: int, canonical_industry: str, *, run_id: str | None
) -> None:
    """The per-unit checkpoint write — called immediately after ONE
    industry's real sourcing call + pipeline processing succeeds, BEFORE
    the next unit in the same batch is attempted, so a crash between units
    never loses this one's completion (leadgen.pipeline.
    run_bounded_location_sourcing_cycle())."""
    with conn:
        conn.execute(
            """
            UPDATE location_industry_units
            SET status = 'completed', run_id = ?, processed_at = ?
            WHERE location_coverage_id = ? AND canonical_industry = ?
            """,
            (run_id, now_iso(), location_coverage_id, canonical_industry),
        )


# --- leadsfinder_keyword_progress (2026-09-11, keyword leads-finder
# source resumability) -----------------------------------------------------

def get_leadsfinder_keyword_offset(conn: sqlite3.Connection, campaign_id: str) -> int:
    """How far into `campaign_id`'s keyword result set the daily cycle has
    already paged. 0 if this campaign has never been sourced this way."""
    row = conn.execute(
        "SELECT next_offset FROM leadsfinder_keyword_progress WHERE campaign_id = ?", (campaign_id,)
    ).fetchone()
    return int(row[0]) if row else 0


def advance_leadsfinder_keyword_offset(
    conn: sqlite3.Connection, campaign_id: str, *, items_returned: int, run_id: str | None
) -> int:
    """After a real keyword pull, advance the persisted offset by exactly
    how many items the Actor returned (never an estimate), so the NEXT
    daily run's `customOffset` starts past them. Returns the new offset."""
    current = get_leadsfinder_keyword_offset(conn, campaign_id)
    new_offset = current + max(int(items_returned), 0)
    with conn:
        conn.execute(
            """
            INSERT INTO leadsfinder_keyword_progress (campaign_id, next_offset, last_run_id, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(campaign_id) DO UPDATE SET
                next_offset = excluded.next_offset,
                last_run_id = excluded.last_run_id,
                updated_at = excluded.updated_at
            """,
            (campaign_id, new_offset, run_id, now_iso()),
        )
    return new_offset


# --- leadsfinder_keyword_slices (2026-09-18, per-US-state slice tracking) ---
# The Actor does not paginate off customOffset, so the daily keyword pass
# controls coverage itself: each specialist campaign's search is split into
# per-state slices and exhaustion is recorded here (schema migration 7).

def next_keyword_slice(
    conn: sqlite3.Connection, campaign_id: str, ordered_states: list[str], signature: str | None = None,
    skip: set[str] | None = None, order: str = "config",
) -> tuple[str, bool] | None:
    """Returns (state, reset_progress) for the first still-active slice of
    `campaign_id`, in `ordered_states` order, seeding any missing slice rows
    as active. If EVERY slice is exhausted the cycle wraps: all slices are
    re-opened with reset_on_next=1 (their next call sends resetProgress=true
    once) and the first is returned. None when ordered_states is empty, OR
    (2026-10-07) when every remaining active slice is in `skip`.

    `signature` (2026-09-21, schema migration 8) identifies the campaign's
    current keyword+title set. Any slice recorded under a DIFFERENT (or no
    recorded) signature is restarted - active, counters cleared - because
    the Actor's saved search is keyed by the whole filter fingerprint, so
    progress/exhaustion under the old keywords says nothing about the new
    ones. Omitted, no signature handling happens.

    `skip` (2026-10-07 "slice advancement" fix) excludes specific states
    from THIS selection only, without touching their persisted DB status -
    the caller uses it to track states already tried earlier in the SAME
    run (e.g. a state that came back with zero genuinely new candidates but
    wasn't the Actor's own end_of_saved_search diagnostic, so it isn't
    DB-exhausted and remains a perfectly valid candidate again tomorrow).
    A state that is 'active' but in `skip` does NOT count toward the
    "every slice is exhausted -> wrap" decision below - only a state's real
    persisted 'exhausted' status does; skip exists purely to avoid
    re-offering the same already-tried-today state within one run."""
    if not ordered_states:
        return None
    skip = skip or set()
    with conn:
        for state in ordered_states:
            conn.execute(
                "INSERT OR IGNORE INTO leadsfinder_keyword_slices (campaign_id, state, updated_at) VALUES (?, ?, ?)",
                (campaign_id, state, now_iso()),
            )
        if signature is not None:
            conn.execute(
                """
                UPDATE leadsfinder_keyword_slices
                SET status = 'active', reset_on_next = 0, items_pulled = 0, last_useful_new = NULL,
                    last_run_id = NULL, signature = ?, updated_at = ?
                WHERE campaign_id = ? AND (signature IS NULL OR signature != ?)
                """,
                (signature, now_iso(), campaign_id, signature),
            )
    rows = {
        r["state"]: r
        for r in conn.execute(
            "SELECT state, status, reset_on_next, last_run_id, updated_at, last_useful_new "
            "FROM leadsfinder_keyword_slices "
            "WHERE campaign_id = ?",
            (campaign_id,),
        ).fetchall()
    }
    candidates = list(ordered_states)
    if order == "least_recently_pulled":
        # 2026-10-19: (1) a state whose LAST pull found genuinely new
        # candidates stays first - the Actor pages forward, so keep going;
        # (2) then states never pulled (no last_run_id); (3) then the rest,
        # least recently pulled/reset first - a state that just returned
        # only duplicates moves to the back. Python's sort is stable, so
        # ties keep `ordered_states`' configured order.
        def _priority(st):
            row = rows[st]
            if (row["last_useful_new"] or 0) > 0:
                tier = 0
            elif row["last_run_id"] is None:
                tier = 1
            else:
                tier = 2
            return tier, (row["updated_at"] or "") if tier == 2 else ""
        candidates.sort(key=_priority)
    elif order != "config":
        raise ValueError(f"unknown slice order {order!r}")
    for state in candidates:
        row = rows[state]
        if row["status"] == "active" and state not in skip:
            return state, bool(row["reset_on_next"])
    if any(rows[state]["status"] == "active" for state in ordered_states):
        # Something is still genuinely active - it's just already been
        # tried this run (in `skip`). Nothing further to offer right now;
        # this is NOT the same as every slice being persisted-exhausted, so
        # it must never trigger the wrap-around reopening below.
        return None
    with conn:
        conn.execute(
            "UPDATE leadsfinder_keyword_slices SET status='active', reset_on_next=1, updated_at=? "
            "WHERE campaign_id = ? AND state IN (%s)" % ",".join("?" for _ in ordered_states),
            (now_iso(), campaign_id, *ordered_states),
        )
    return ordered_states[0], True


def record_keyword_slice_pull(
    conn: sqlite3.Connection, campaign_id: str, state: str, *,
    items_returned: int, exhausted: bool, run_id: str | None, useful_new: int | None = None,
) -> None:
    """Records one real pull against a slice: adds the items the Actor
    returned, clears its one-shot reset flag, and marks the slice exhausted
    when the Actor reported end_of_saved_search."""
    with conn:
        conn.execute(
            """
            UPDATE leadsfinder_keyword_slices
            SET items_pulled = items_pulled + ?, reset_on_next = 0,
                status = CASE WHEN ? THEN 'exhausted' ELSE status END,
                last_run_id = COALESCE(?, last_run_id), updated_at = ?,
                last_useful_new = ?
            WHERE campaign_id = ? AND state = ?
            """,
            (max(int(items_returned), 0), 1 if exhausted else 0, run_id, now_iso(),
             None if useful_new is None else max(int(useful_new), 0), campaign_id, state),
        )


def sync_query_terms(conn: sqlite3.Connection, campaign_id: str, variations) -> None:
    """Seeds leadsfinder_query_terms (migration 12) with any generated
    variation not yet tracked; never touches an existing row's history."""
    with conn:
        for v in variations:
            conn.execute(
                "INSERT OR IGNORE INTO leadsfinder_query_terms "
                "(campaign_id, term, source_keyword, origin, created_at) VALUES (?, ?, ?, ?, ?)",
                (campaign_id, v.term, v.source_keyword, v.origin, now_iso()),
            )


def next_query_term(
    conn: sqlite3.Connection, campaign_id: str, allowed_terms: list[str], skip: set[str] | None = None,
) -> dict | None:
    """The next term to search for `campaign_id`, among `allowed_terms` (the
    CURRENT generated set - a term no longer generated is never searched),
    excluding exhausted ones and `skip`: (1) last search produced genuinely
    new candidates (keep paging its saved search); (2) never searched, in
    generation order; (3) least recently searched. None when nothing is
    left."""
    skip = skip or set()
    order = {t: i for i, t in enumerate(allowed_terms)}
    rows = [
        dict(r) for r in conn.execute(
            "SELECT * FROM leadsfinder_query_terms WHERE campaign_id = ? AND status != 'exhausted'", (campaign_id,)
        ).fetchall()
        if r["term"] in order and r["term"] not in skip
    ]
    if not rows:
        return None

    # 2026-10-24: never re-search a term that has proven to be duplicates-
    # only (searched >= 2 times, never a genuinely new candidate) - it stays
    # recorded, it is just no longer offered.
    rows = [r for r in rows if not (r["times_searched"] >= 2 and (r["total_useful_new"] or 0) == 0)]
    if not rows:
        return None

    def _key(r):
        qualified = r.get("total_qualified") or 0
        if r["times_searched"] > 0 and qualified > 0:
            return (0, -qualified, r["last_searched_at"] or "")  # proven QUALIFIED yield first
        if r["times_searched"] > 0 and (r["last_useful_new"] or 0) > 0:
            return (1, 0, r["last_searched_at"] or "")
        if r["times_searched"] == 0:
            return (2, order[r["term"]], "")
        return (3, 0, r["last_searched_at"] or "")

    return min(rows, key=_key)


def record_query_term_pull(
    conn: sqlite3.Connection, campaign_id: str, term: str, *,
    items_returned: int, exhausted: bool, useful_new: int, run_id: str | None,
    qualified: int = 0, duplicates: int = 0,
) -> None:
    with conn:
        conn.execute(
            """
            UPDATE leadsfinder_query_terms
            SET times_searched = times_searched + 1, items_pulled = items_pulled + ?,
                total_useful_new = total_useful_new + ?, last_useful_new = ?,
                total_qualified = total_qualified + ?, total_duplicates = total_duplicates + ?,
                status = CASE WHEN ? THEN 'exhausted' ELSE status END,
                last_run_id = COALESCE(?, last_run_id), last_searched_at = ?
            WHERE campaign_id = ? AND term = ?
            """,
            (max(int(items_returned), 0), max(int(useful_new), 0), max(int(useful_new), 0),
             max(int(qualified), 0), max(int(duplicates), 0),
             1 if exhausted else 0, run_id, now_iso(), campaign_id, term),
        )


def recent_keyword_pull_yields(conn: sqlite3.Connection, campaign_id: str, limit: int) -> list[int]:
    """The `limit` most recent recorded keyword pulls' useful_new values for
    `campaign_id`, newest first - state slices (last pull each) and query
    terms together. Used by the adaptive keyword pass: all zeros over a full
    lookback window = the pool is currently unproductive."""
    rows = conn.execute(
        """
        SELECT last_useful_new AS useful, updated_at AS at FROM leadsfinder_keyword_slices
        WHERE campaign_id = ? AND last_useful_new IS NOT NULL
        UNION ALL
        SELECT last_useful_new AS useful, last_searched_at AS at FROM leadsfinder_query_terms
        WHERE campaign_id = ? AND last_useful_new IS NOT NULL
        ORDER BY at DESC LIMIT ?
        """,
        (campaign_id, campaign_id, int(limit)),
    ).fetchall()
    return [int(r["useful"]) for r in rows]


def keyword_states_never_pulled(conn: sqlite3.Connection, campaign_id: str, states: list[str]) -> list[str]:
    """Configured `states` this campaign has no recorded pull for under its
    current keyword signature (no slice row yet, or last_run_id NULL)."""
    pulled = {
        r["state"] for r in conn.execute(
            "SELECT state FROM leadsfinder_keyword_slices WHERE campaign_id = ? AND last_run_id IS NOT NULL",
            (campaign_id,),
        ).fetchall()
    }
    return [s for s in states if s not in pulled]


def list_keyword_slices(conn: sqlite3.Connection, campaign_id: str) -> list[dict]:
    return [dict(r) for r in conn.execute(
        "SELECT state, status, reset_on_next, items_pulled, last_run_id, updated_at "
        "FROM leadsfinder_keyword_slices WHERE campaign_id = ? ORDER BY rowid", (campaign_id,)
    ).fetchall()]


# 2026-10-20 "dry-run stranding" fix: a DRY RUN's outreach selection /
# preparation writes real campaign_assignments rows (outreach_selected,
# campaign_prepared) but never creates an export record. No live path ever
# revisited those states - outreach selection only picks assigned /
# retained_for_future, and list_stranded_export_pairs() requires an export
# record - so a dry run silently and PERMANENTLY consumed every pair it
# touched (real data: 33 pairs / 23 verified leads stranded since 2026-09).
# A pair is a dry-run leftover only when ALL hold: its latest row is
# outreach_selected/campaign_prepared, that row was written by a dry_run=1
# run, and no export record exists for the pair - a real (live) run's
# in-flight/interrupted pair is never treated as one.
_DRY_RUN_LEFTOVER_SQL = """
    SELECT ca.lead_id, ca.campaign_id FROM campaign_assignments ca
    INNER JOIN (
        SELECT lead_id, campaign_id, MAX(id) AS max_id
        FROM campaign_assignments WHERE campaign_id IS NOT NULL
        GROUP BY lead_id, campaign_id
    ) latest ON ca.id = latest.max_id
    INNER JOIN runs r ON r.run_id = ca.run_id AND r.dry_run = 1
    WHERE ca.assignment_status IN ('outreach_selected', 'campaign_prepared')
      AND NOT EXISTS (
          SELECT 1 FROM export_records er
          WHERE er.lead_id = ca.lead_id AND er.campaign_id = ca.campaign_id
      )
"""


def list_lead_ids_with_dry_run_leftover_pairs(conn: sqlite3.Connection) -> list[str]:
    rows = conn.execute(f"SELECT DISTINCT lead_id FROM ({_DRY_RUN_LEFTOVER_SQL}) ORDER BY lead_id").fetchall()
    return [row["lead_id"] for row in rows]


def dry_run_leftover_campaign_ids(conn: sqlite3.Connection, lead_id: str) -> set[str]:
    rows = conn.execute(f"SELECT campaign_id FROM ({_DRY_RUN_LEFTOVER_SQL}) WHERE lead_id = ?", (lead_id,)).fetchall()
    return {row["campaign_id"] for row in rows}
