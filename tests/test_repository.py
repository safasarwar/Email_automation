"""Real tests for leadgen/storage/repository.py against a throwaway SQLite
file — proves campaign sync, lead CRUD/lookups, and every auxiliary table's
insert/list functions actually round-trip correctly.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from leadgen.campaigns.loader import load_campaigns
from leadgen.common.ids import now_iso
from leadgen.storage import repository
from leadgen.storage.db import connect, init_db
from leadgen.storage.models import (
    CampaignAssignment,
    ExportRecord,
    Lead,
    LeadSource,
    ProcessingError,
    QuarantineEntry,
    Run,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture()
def conn(tmp_path):
    connection = connect(tmp_path / "test.db")
    init_db(connection)
    yield connection
    connection.close()


@pytest.fixture()
def campaign_ids(conn):
    _, campaigns = load_campaigns(REPO_ROOT / "config" / "campaigns.yaml")
    repository.sync_campaigns(conn, campaigns)
    return [c.campaign_id for c in campaigns]


def _lead(lead_id="lead-1", **overrides) -> Lead:
    defaults = dict(
        lead_id=lead_id,
        status="discovered",
        created_at=now_iso(),
        updated_at=now_iso(),
    )
    defaults.update(overrides)
    return Lead(**defaults)


def test_sync_campaigns_creates_all_eight_with_mailboxes(conn, campaign_ids):
    assert len(campaign_ids) == 8
    rows = repository.list_campaigns(conn)
    assert len(rows) == 8
    camp01 = repository.get_campaign(conn, "camp-01")
    assert camp01.campaign_name == "Custom Display Boxes — Display / Retail Packaging"
    mailboxes = repository.list_campaign_mailboxes(conn, "camp-01")
    assert len(mailboxes) == 4


def test_sync_campaigns_is_idempotent_and_preserves_created_at(conn, campaign_ids):
    before = repository.get_campaign(conn, "camp-01")
    _, campaigns = load_campaigns(REPO_ROOT / "config" / "campaigns.yaml")
    repository.sync_campaigns(conn, campaigns)
    after = repository.get_campaign(conn, "camp-01")
    assert after.created_at == before.created_at
    assert len(repository.list_campaigns(conn)) == 8


def test_insert_and_get_lead_roundtrips_all_fields(conn):
    lead = _lead(
        email="a@example.com",
        candidate_campaign_ids=["camp-01", "camp-02"],
    )
    repository.insert_lead(conn, lead)

    fetched = repository.get_lead(conn, "lead-1")
    assert fetched.email == "a@example.com"
    assert fetched.candidate_campaign_ids == ["camp-01", "camp-02"]
    assert fetched.suppressed is False


def test_update_lead_persists_changes(conn):
    repository.insert_lead(conn, _lead())
    lead = repository.get_lead(conn, "lead-1")
    lead.status = "enriched"
    lead.company_domain = "example.com"
    repository.update_lead(conn, lead)

    fetched = repository.get_lead(conn, "lead-1")
    assert fetched.status == "enriched"
    assert fetched.company_domain == "example.com"


def test_find_lead_by_email_excludes_duplicates(conn):
    repository.insert_lead(conn, _lead(lead_id="a", email="dup@example.com"))
    repository.insert_lead(
        conn, _lead(lead_id="b", email="dup@example.com", status="duplicate", duplicate_of_lead_id="a")
    )

    found = repository.find_lead_by_email(conn, "dup@example.com")
    assert found.lead_id == "a"


def test_find_lead_by_source_record(conn):
    repository.insert_lead(conn, _lead())
    repository.insert_lead_source(
        conn,
        LeadSource(lead_id="lead-1", source="apollo", source_record_id="rec-123", ingested_at=now_iso()),
    )
    found = repository.find_lead_by_source_record(conn, "apollo", "rec-123")
    assert found.lead_id == "lead-1"
    assert repository.find_lead_by_source_record(conn, "apollo", "does-not-exist") is None


def test_find_lead_by_domain_and_name(conn):
    repository.insert_lead(
        conn, _lead(company_domain="example.com", first_name="Ada", last_name="Lovelace")
    )
    found = repository.find_lead_by_domain_and_name(conn, "example.com", "Ada", "Lovelace")
    assert found.lead_id == "lead-1"


def test_list_lead_sources_ordered_by_ingested_at(conn):
    repository.insert_lead(conn, _lead())
    repository.insert_lead_source(
        conn, LeadSource(lead_id="lead-1", source="apollo", ingested_at="2026-01-01T00:00:00")
    )
    repository.insert_lead_source(
        conn, LeadSource(lead_id="lead-1", source="scrape", ingested_at="2026-01-02T00:00:00")
    )
    sources = repository.list_lead_sources(conn, "lead-1")
    assert [s.source for s in sources] == ["apollo", "scrape"]


def test_campaign_assignment_history_accumulates(conn, campaign_ids):
    repository.insert_lead(conn, _lead())
    repository.insert_campaign_assignment(
        conn,
        CampaignAssignment(
            lead_id="lead-1", campaign_id=None, assignment_status="unmatched", created_at=now_iso()
        ),
    )
    repository.insert_campaign_assignment(
        conn,
        CampaignAssignment(
            lead_id="lead-1",
            campaign_id="camp-01",
            assignment_status="assigned",
            score_breakdown={"industry_match": 25},
            created_at=now_iso(),
        ),
    )
    history = repository.list_campaign_assignments(conn, "lead-1")
    assert len(history) == 2
    assert history[-1].campaign_id == "camp-01"
    assert history[-1].score_breakdown == {"industry_match": 25}


def test_campaign_assignment_roundtrips_prep_fields(conn, campaign_ids):
    repository.insert_lead(conn, _lead())
    assignment = CampaignAssignment(
        lead_id="lead-1",
        campaign_id="camp-01",
        assignment_status="campaign_prepared",
        score_breakdown={"score": 90},
        personalization={"subject": "Hi Ada"},
        template_id="seq-1",
        prepared_at=now_iso(),
        created_at=now_iso(),
    )
    assignment_id = repository.insert_campaign_assignment(conn, assignment)

    fetched = repository.get_current_assignment(conn, "lead-1", "camp-01")
    assert fetched.id == assignment_id
    assert fetched.personalization == {"subject": "Hi Ada"}
    assert fetched.template_id == "seq-1"
    assert fetched.prepared_at is not None


def test_list_current_assignments_returns_latest_row_per_campaign(conn, campaign_ids):
    """CLAUDE.md multi-campaign requirement: current state per (lead,
    campaign) pair is idempotently derived as the latest history row, not
    a separately-maintained pointer."""
    repository.insert_lead(conn, _lead())

    # camp-01: first rejected, then (after a rescoring run) assigned
    repository.insert_campaign_assignment(
        conn, CampaignAssignment(lead_id="lead-1", campaign_id="camp-01", assignment_status="rejected", created_at=now_iso())
    )
    repository.insert_campaign_assignment(
        conn, CampaignAssignment(lead_id="lead-1", campaign_id="camp-01", assignment_status="assigned", created_at=now_iso())
    )
    # camp-02: assigned once, never superseded
    repository.insert_campaign_assignment(
        conn, CampaignAssignment(lead_id="lead-1", campaign_id="camp-02", assignment_status="assigned", created_at=now_iso())
    )
    # camp-03: rejected, stays rejected
    repository.insert_campaign_assignment(
        conn, CampaignAssignment(lead_id="lead-1", campaign_id="camp-03", assignment_status="rejected", created_at=now_iso())
    )

    all_current = repository.list_current_assignments(conn, "lead-1")
    assert {a.campaign_id: a.assignment_status for a in all_current} == {
        "camp-01": "assigned",
        "camp-02": "assigned",
        "camp-03": "rejected",
    }

    assigned_only = repository.list_current_assignments(conn, "lead-1", status="assigned")
    assert {a.campaign_id for a in assigned_only} == {"camp-01", "camp-02"}


def test_get_current_assignment_returns_none_when_no_history(conn, campaign_ids):
    repository.insert_lead(conn, _lead())
    assert repository.get_current_assignment(conn, "lead-1", "camp-01") is None


def test_export_record_insert_get_update(conn, campaign_ids):
    repository.insert_lead(conn, _lead())
    record = ExportRecord(
        export_id="exp-1",
        lead_id="lead-1",
        campaign_id="camp-01",
        export_key="camp-01:lead-1",
        status="export_pending",
    )
    repository.insert_export_record(conn, record)

    fetched = repository.get_export_record_by_key(conn, "camp-01:lead-1")
    assert fetched.status == "export_pending"

    fetched.status = "exported"
    fetched.exported_at = now_iso()
    fetched.attempt_count = 1
    repository.update_export_record(conn, fetched)

    refetched = repository.get_export_record_by_key(conn, "camp-01:lead-1")
    assert refetched.status == "exported"
    assert refetched.attempt_count == 1


def test_suppression_entries_dedup_and_lookup(conn):
    repository.insert_suppression_entry(conn, type="email", value="blocked@example.com", reason="bounce")
    repository.insert_suppression_entry(conn, type="email", value="blocked@example.com", reason="dup-insert")

    assert repository.is_email_suppressed(conn, "blocked@example.com") is True
    assert repository.is_email_suppressed(conn, "fine@example.com") is False
    assert repository.is_domain_suppressed(conn, "blocked@example.com") is False


def test_processing_error_insert_and_list(conn):
    repository.insert_processing_error(
        conn,
        ProcessingError(
            stage="enrichment",
            error_type="blocked_by_cost_policy",
            timestamp=now_iso(),
            lead_id="lead-1",
            retryable=False,
        ),
    )
    errors = repository.list_processing_errors(conn, lead_id="lead-1")
    assert len(errors) == 1
    assert errors[0].error_type == "blocked_by_cost_policy"


def test_run_insert_update_get(conn):
    run = Run(run_id="run-1", started_at=now_iso(), dry_run=True)
    repository.insert_run(conn, run)

    run.status = "completed"
    run.ended_at = now_iso()
    run.counts = {"discovered": 5}
    repository.update_run(conn, run)

    fetched = repository.get_run(conn, "run-1")
    assert fetched.status == "completed"
    assert fetched.counts == {"discovered": 5}


def test_quarantine_entry_lifecycle(conn):
    repository.insert_lead(conn, _lead())
    entry_id = repository.insert_quarantine_entry(
        conn,
        QuarantineEntry(
            lead_id="lead-1", reason_category="ambiguous_assignment", created_at=now_iso()
        ),
    )
    open_entries = repository.list_quarantine_entries(conn, resolved=False)
    assert len(open_entries) == 1

    repository.resolve_quarantine_entry(conn, entry_id, note="manually assigned")
    assert repository.list_quarantine_entries(conn, resolved=False) == []
    resolved = repository.list_quarantine_entries(conn, resolved=True)
    assert resolved[0].resolution_note == "manually assigned"


def test_provider_cache_miss_returns_none(conn):
    assert repository.get_cached(conn, "hunter_domain_search", "malinandgoetz.com") is None


def test_provider_cache_set_and_get_roundtrip(conn):
    repository.set_cached(
        conn, "hunter_domain_search", "malinandgoetz.com",
        status="available", result={"email": "s.rice@malinandgoetz.com", "status": "valid"},
    )
    cached = repository.get_cached(conn, "hunter_domain_search", "malinandgoetz.com")
    assert cached.status == "available"
    assert cached.result == {"email": "s.rice@malinandgoetz.com", "status": "valid"}


def test_provider_cache_set_upserts_not_duplicates(conn):
    repository.set_cached(conn, "hunter_domain_search", "x.com", status="available", result={"v": 1})
    repository.set_cached(conn, "hunter_domain_search", "x.com", status="available", result={"v": 2})

    cached = repository.get_cached(conn, "hunter_domain_search", "x.com")
    assert cached.result == {"v": 2}

    row_count = conn.execute(
        "SELECT COUNT(*) FROM provider_cache WHERE provider = ? AND cache_key = ?",
        ("hunter_domain_search", "x.com"),
    ).fetchone()[0]
    assert row_count == 1


def test_provider_cache_distinct_providers_do_not_collide(conn):
    repository.set_cached(conn, "hunter_domain_search", "x.com", status="available", result={"from": "domain_search"})
    repository.set_cached(conn, "hunter_email_finder", "x.com", status="available", result={"from": "email_finder"})

    assert repository.get_cached(conn, "hunter_domain_search", "x.com").result == {"from": "domain_search"}
    assert repository.get_cached(conn, "hunter_email_finder", "x.com").result == {"from": "email_finder"}


def test_quota_pool_miss_returns_none(conn):
    assert repository.get_quota_pool(conn, "hunter", "searches") is None


def test_quota_pool_set_and_get_roundtrip(conn):
    repository.set_quota_pool(conn, "hunter", "searches", used=3, limit_value=50, source="hunter_account_endpoint")
    observation = repository.get_quota_pool(conn, "hunter", "searches")
    assert observation.used == 3
    assert observation.limit_value == 50
    assert observation.source == "hunter_account_endpoint"
    assert observation.observed_at


def test_quota_pool_set_upserts_not_duplicates(conn):
    repository.set_quota_pool(conn, "hunter", "searches", used=3, limit_value=50, source="first")
    repository.set_quota_pool(conn, "hunter", "searches", used=4, limit_value=50, source="second")

    observation = repository.get_quota_pool(conn, "hunter", "searches")
    assert observation.used == 4
    assert observation.source == "second"

    row_count = conn.execute(
        "SELECT COUNT(*) FROM provider_quota_pools WHERE provider_key = ? AND pool = ?", ("hunter", "searches")
    ).fetchone()[0]
    assert row_count == 1


def test_quota_pool_distinct_pools_do_not_collide(conn):
    repository.set_quota_pool(conn, "hunter", "searches", used=3, limit_value=50, source="test")
    repository.set_quota_pool(conn, "hunter", "verifications", used=6, limit_value=100, source="test")

    assert repository.get_quota_pool(conn, "hunter", "searches").used == 3
    assert repository.get_quota_pool(conn, "hunter", "verifications").used == 6


def test_quota_pool_distinct_provider_keys_do_not_collide(conn):
    repository.set_quota_pool(conn, "hunter", "searches", used=3, limit_value=50, source="test")
    repository.set_quota_pool(conn, "some_other_provider", "searches", used=99, limit_value=100, source="test")

    assert repository.get_quota_pool(conn, "hunter", "searches").used == 3
    assert repository.get_quota_pool(conn, "some_other_provider", "searches").used == 99


def test_list_quota_pools_returns_all_pools_for_a_provider_key(conn):
    repository.set_quota_pool(conn, "hunter", "searches", used=3, limit_value=50, source="test")
    repository.set_quota_pool(conn, "hunter", "verifications", used=6, limit_value=100, source="test")
    repository.set_quota_pool(conn, "other", "searches", used=1, limit_value=10, source="test")

    pools = repository.list_quota_pools(conn, "hunter")
    assert {p.pool for p in pools} == {"searches", "verifications"}
