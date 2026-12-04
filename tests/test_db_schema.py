"""Real, executable tests for leadgen/storage/db.py + schema.py (CLAUDE.md
§17). Every test uses a throwaway on-disk SQLite file (tmp_path) — never
the project's real data/leads.db.
"""

from __future__ import annotations

import sqlite3

import pytest

from leadgen.storage.db import connect, current_schema_version, init_db
from leadgen.storage.schema import SCHEMA_VERSION

EXPECTED_TABLES = {
    "schema_version",
    "campaigns",
    "campaign_mailboxes",
    "leads",
    "lead_sources",
    "campaign_assignments",
    "export_records",
    "suppression_entries",
    "processing_errors",
    "runs",
    "quarantine_entries",
}


def _table_names(conn: sqlite3.Connection) -> set[str]:
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table'"
    ).fetchall()
    return {row["name"] for row in rows}


def test_connect_creates_parent_directory_and_enables_foreign_keys(tmp_path):
    db_path = tmp_path / "nested" / "leads.db"
    conn = connect(db_path)
    try:
        assert db_path.parent.exists()
        fk_status = conn.execute("PRAGMA foreign_keys").fetchone()[0]
        assert fk_status == 1
    finally:
        conn.close()


def test_init_db_creates_all_expected_tables(tmp_path):
    conn = connect(tmp_path / "leads.db")
    try:
        init_db(conn)
        assert EXPECTED_TABLES.issubset(_table_names(conn))
    finally:
        conn.close()


def test_init_db_is_idempotent(tmp_path):
    conn = connect(tmp_path / "leads.db")
    try:
        init_db(conn)
        init_db(conn)  # must not raise, must not duplicate schema_version rows

        rows = conn.execute(
            "SELECT COUNT(*) FROM schema_version WHERE version = ?", (SCHEMA_VERSION,)
        ).fetchone()[0]
        assert rows == 1
    finally:
        conn.close()


def test_current_schema_version_before_init_returns_none(tmp_path):
    conn = connect(tmp_path / "leads.db")
    try:
        assert current_schema_version(conn) is None
    finally:
        conn.close()


def test_current_schema_version_after_init_matches_constant(tmp_path):
    conn = connect(tmp_path / "leads.db")
    try:
        init_db(conn)
        assert current_schema_version(conn) == SCHEMA_VERSION
    finally:
        conn.close()


def test_foreign_key_violation_is_rejected(tmp_path):
    conn = connect(tmp_path / "leads.db")
    try:
        init_db(conn)
        with pytest.raises(sqlite3.IntegrityError):
            with conn:
                conn.execute(
                    "INSERT INTO campaign_mailboxes (campaign_id, email_address, active) "
                    "VALUES ('does-not-exist', 'a@example.com', 1)"
                )
    finally:
        conn.close()


def test_export_key_uniqueness_is_enforced(tmp_path):
    conn = connect(tmp_path / "leads.db")
    try:
        init_db(conn)
        with conn:
            conn.execute(
                "INSERT INTO campaigns (campaign_id, campaign_name, active, domain, "
                "config_version, created_at, updated_at) "
                "VALUES ('camp-01', 'Test', 1, 'example.com', 1, datetime('now'), datetime('now'))"
            )
            conn.execute(
                "INSERT INTO leads (lead_id, status, created_at, updated_at) "
                "VALUES ('lead-01', 'discovered', datetime('now'), datetime('now'))"
            )
            conn.execute(
                "INSERT INTO export_records (export_id, lead_id, campaign_id, export_key, status) "
                "VALUES ('exp-01', 'lead-01', 'camp-01', 'camp-01:lead-01', 'exported')"
            )

        with pytest.raises(sqlite3.IntegrityError):
            with conn:
                conn.execute(
                    "INSERT INTO export_records (export_id, lead_id, campaign_id, export_key, status) "
                    "VALUES ('exp-02', 'lead-01', 'camp-01', 'camp-01:lead-01', 'exported')"
                )
    finally:
        conn.close()


def test_migration_2_adds_the_verification_source_columns(tmp_path):
    conn = connect(tmp_path / "leads.db")
    try:
        init_db(conn)
        columns = {row[1] for row in conn.execute("PRAGMA table_info(leads)").fetchall()}
        assert {
            "email_verification_source_status",
            "email_verification_source_provider",
            "email_verification_source_reason",
        } <= columns
    finally:
        conn.close()


def test_migration_2_applies_cleanly_to_a_pre_migration_database_with_real_rows(tmp_path):
    """Simulates the actual production scenario: a database created under
    schema version 1 (no migration 2 columns), already holding real lead
    rows, then upgraded by a later init_db() call — CLAUDE.md §17: never
    hand-edit an existing table once it holds real data. The ALTER TABLE
    migration must apply without touching existing rows, and calling
    init_db() again afterward must not re-apply (and error on) migration 2."""
    import sqlite3

    from leadgen.storage.schema import SCHEMA_STATEMENTS

    db_path = tmp_path / "pre_migration.db"
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    with conn:
        for statement in SCHEMA_STATEMENTS:  # version-1 shape only, no migrations
            conn.execute(statement)
        conn.execute("INSERT INTO schema_version (version, applied_at) VALUES (1, datetime('now'))")
        conn.execute(
            "INSERT INTO leads (lead_id, status, email, email_verification_status, created_at, updated_at) "
            "VALUES ('pre-existing', 'assigned', 'a@example.com', 'verified', datetime('now'), datetime('now'))"
        )
    conn.close()

    conn = connect(db_path)
    try:
        init_db(conn)  # applies migrations 2 and 3 for the first time
        init_db(conn)  # must not raise on already-applied migrations

        row = conn.execute("SELECT * FROM leads WHERE lead_id = 'pre-existing'").fetchone()
        assert row["email"] == "a@example.com"  # existing data untouched
        assert row["email_verification_status"] == "verified"
        assert row["email_verification_source_status"] is None  # migration 2's new column, no data lost or invented
        assert row["email_verification_chain_json"] is None  # migration 3's new column, same guarantee

        versions = {r[0] for r in conn.execute("SELECT version FROM schema_version").fetchall()}
        assert versions == set(range(1, SCHEMA_VERSION + 1))
        assert conn.execute("SELECT COUNT(*) FROM schema_version WHERE version = 3").fetchone()[0] == 1
    finally:
        conn.close()


def test_migration_4_adds_location_industry_units_cleanly_to_an_existing_database(tmp_path):
    """2026-09-21 "bounded/resumable geographic sourcing" - migration 4 adds
    a brand-new table (never an ALTER of an existing one), so it must apply
    cleanly on top of a database that already has real location_coverage
    rows, without touching them."""
    db_path = tmp_path / "pre_migration_4.db"
    conn = connect(db_path)
    init_db(conn)  # fresh DB - gets every migration including 4
    try:
        conn.execute(
            "INSERT INTO location_coverage (country, state, city_or_area, coverage_status, "
            "sequence_index, created_at, updated_at) VALUES (?, ?, ?, ?, ?, datetime('now'), datetime('now'))",
            ("United States", "CA", "Los Angeles", "in_progress", 0),
        )
        conn.commit()

        init_db(conn)  # must not raise, must not touch the row just inserted

        row = conn.execute(
            "SELECT * FROM location_coverage WHERE city_or_area = 'Los Angeles'"
        ).fetchone()
        assert row["coverage_status"] == "in_progress"

        cur = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='location_industry_units'"
        )
        assert cur.fetchone() is not None
        versions = {r[0] for r in conn.execute("SELECT version FROM schema_version").fetchall()}
        assert 4 in versions
    finally:
        conn.close()


def test_migration_5_adds_leadsfinder_keyword_progress_cleanly(tmp_path):
    """2026-09-11 "keyword leads-finder source in the daily cycle" -
    migration 5 adds a brand-new table (never an ALTER), so it must apply
    cleanly on top of an existing DB and re-running init_db() must be a
    no-op."""
    conn = connect(tmp_path / "pre_migration_5.db")
    try:
        init_db(conn)
        init_db(conn)  # must not raise on already-applied migration

        assert conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='leadsfinder_keyword_progress'"
        ).fetchone() is not None
        # the repo helpers round-trip
        from leadgen.storage import repository
        assert repository.get_leadsfinder_keyword_offset(conn, "camp-08") == 0
        assert repository.advance_leadsfinder_keyword_offset(
            conn, "camp-08", items_returned=9, run_id="r1"
        ) == 9
        assert repository.get_leadsfinder_keyword_offset(conn, "camp-08") == 9
        assert 5 in {r[0] for r in conn.execute("SELECT version FROM schema_version").fetchall()}
    finally:
        conn.close()


def test_migration_9_adds_the_local_evidence_level_column(tmp_path):
    conn = connect(tmp_path / "leads.db")
    try:
        init_db(conn)
        columns = {row[1] for row in conn.execute("PRAGMA table_info(leads)").fetchall()}
        assert "email_local_evidence_level" in columns
    finally:
        conn.close()


def test_migration_9_applies_cleanly_to_a_pre_migration_database_with_real_rows(tmp_path):
    """Same real-production scenario as migration 2's own test - a database
    created before this column existed, already holding real lead rows,
    upgraded by a later init_db() call. Must apply without touching
    existing rows or losing data (CLAUDE.md §17)."""
    import sqlite3

    from leadgen.storage.schema import MIGRATIONS, SCHEMA_STATEMENTS

    db_path = tmp_path / "pre_migration_9.db"
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    with conn:
        for statement in SCHEMA_STATEMENTS:
            conn.execute(statement)
        conn.execute("INSERT INTO schema_version (version, applied_at) VALUES (1, datetime('now'))")
        for version in range(2, 9):  # every migration before 9, simulating a real pre-9.0 database
            for statement in MIGRATIONS[version]:
                conn.execute(statement)
            conn.execute("INSERT INTO schema_version (version, applied_at) VALUES (?, datetime('now'))", (version,))
        conn.execute(
            "INSERT INTO leads (lead_id, status, email, email_verification_status, created_at, updated_at) "
            "VALUES ('pre-existing', 'assigned', 'a@example.com', 'verified', datetime('now'), datetime('now'))"
        )
    conn.close()

    conn = connect(db_path)
    try:
        init_db(conn)  # applies migration 9 for the first time
        init_db(conn)  # must not raise on an already-applied migration

        row = conn.execute("SELECT * FROM leads WHERE lead_id = 'pre-existing'").fetchone()
        assert row["email"] == "a@example.com"  # existing data untouched
        assert row["email_verification_status"] == "verified"
        assert row["email_local_evidence_level"] is None  # new column, no data lost or invented

        assert conn.execute("SELECT COUNT(*) FROM schema_version WHERE version = 9").fetchone()[0] == 1
    finally:
        conn.close()


def test_suppression_entry_type_value_uniqueness_is_enforced(tmp_path):
    conn = connect(tmp_path / "leads.db")
    try:
        init_db(conn)
        with conn:
            conn.execute(
                "INSERT INTO suppression_entries (type, value, created_at) "
                "VALUES ('email', 'blocked@example.com', datetime('now'))"
            )
        with pytest.raises(sqlite3.IntegrityError):
            with conn:
                conn.execute(
                    "INSERT INTO suppression_entries (type, value, created_at) "
                    "VALUES ('email', 'blocked@example.com', datetime('now'))"
                )
    finally:
        conn.close()
