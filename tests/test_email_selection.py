"""Real tests for leadgen/verification/email_selection.py (CLAUDE.md §12A)."""

from __future__ import annotations

from leadgen.common.ids import now_iso
from leadgen.storage import repository
from leadgen.storage.db import connect, init_db
from leadgen.storage.models import Lead, LeadSource
from leadgen.verification.email_selection import select_and_store_final_email, select_final_email


def _lead(**overrides) -> Lead:
    defaults = dict(lead_id="l1", status="normalized", created_at="t", updated_at="t")
    defaults.update(overrides)
    return Lead(**defaults)


def test_existing_email_wins_outright():
    lead = _lead(email="already@example.com")
    sources = [LeadSource(lead_id="l1", source="apollo", ingested_at="t", raw_payload={"email": "other@example.com"})]
    assert select_final_email(lead, sources) == "already@example.com"


def test_no_existing_email_falls_back_to_source_payload():
    lead = _lead(email=None)
    sources = [LeadSource(lead_id="l1", source="apollo", ingested_at="t", raw_payload={"email": "found@example.com"})]
    assert select_final_email(lead, sources) == "found@example.com"


def test_no_candidates_at_all_returns_none():
    lead = _lead(email=None)
    assert select_final_email(lead, []) is None


def test_source_priority_breaks_tie_deterministically():
    lead = _lead(email=None)
    sources = [
        LeadSource(lead_id="l1", source="scrape", ingested_at="t", raw_payload={"email": "scrape@example.com"}),
        LeadSource(lead_id="l1", source="apollo", ingested_at="t", raw_payload={"email": "apollo@example.com"}),
    ]
    assert select_final_email(lead, sources, source_priority=["apollo", "scrape"]) == "apollo@example.com"
    assert select_final_email(lead, sources, source_priority=["scrape", "apollo"]) == "scrape@example.com"


def test_unlisted_source_sorts_after_listed_ones():
    lead = _lead(email=None)
    sources = [
        LeadSource(lead_id="l1", source="unknown_source", ingested_at="t", raw_payload={"email": "unknown@example.com"}),
        LeadSource(lead_id="l1", source="apollo", ingested_at="t", raw_payload={"email": "apollo@example.com"}),
    ]
    assert select_final_email(lead, sources, source_priority=["apollo"]) == "apollo@example.com"


def test_select_and_store_persists_selection(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        lead = _lead(email=None)
        repository.insert_lead(conn, lead)
        repository.insert_lead_source(
            conn, LeadSource(lead_id="l1", source="apollo", ingested_at=now_iso(), raw_payload={"email": "found@example.com"})
        )

        result = select_and_store_final_email(conn, lead)

        assert result.email == "found@example.com"
        refetched = repository.get_lead(conn, "l1")
        assert refetched.email == "found@example.com"
    finally:
        conn.close()


def test_select_and_store_no_op_when_already_set(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        lead = _lead(email="already@example.com", updated_at="original")
        repository.insert_lead(conn, lead)

        result = select_and_store_final_email(conn, lead)

        assert result.updated_at == "original"  # no write happened
    finally:
        conn.close()
