"""SQLite connection and schema management (CLAUDE.md §17). Owns opening a
connection with sane pragmas and creating/tracking the schema. No business
logic — CRUD for a given table belongs with whichever pipeline stage owns
it (not implemented yet).
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from leadgen.storage.schema import MIGRATIONS, SCHEMA_STATEMENTS, SCHEMA_VERSION


def connect(db_path: str | Path) -> sqlite3.Connection:
    """Opens a SQLite connection with foreign keys enforced and rows
    addressable by column name. Creates the parent directory if needed but
    does not create/upgrade the schema itself — call init_db() for that."""
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    conn.execute("PRAGMA foreign_keys = ON")
    conn.row_factory = sqlite3.Row
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    """Creates every table if it does not already exist (the version-1
    shape), records version 1, then applies any leadgen/storage/schema.py
    MIGRATIONS not yet recorded in schema_version, in order, recording each
    as it's applied. Idempotent — safe to call on every startup (CLAUDE.md
    §6: running the pipeline again must not create conflicting records) —
    and safe against a database that already holds real rows, since every
    migration is additive-only and applied at most once, ever, per version.
    A brand-new database receives every migration too, in the same order,
    so it converges on the identical final shape as a long-lived one."""
    with conn:
        for statement in SCHEMA_STATEMENTS:
            conn.execute(statement)
        conn.execute(
            "INSERT INTO schema_version (version, applied_at) "
            "SELECT ?, datetime('now') "
            "WHERE NOT EXISTS (SELECT 1 FROM schema_version WHERE version = ?)",
            (1, 1),
        )
        applied = {row[0] for row in conn.execute("SELECT version FROM schema_version").fetchall()}
        for version in sorted(MIGRATIONS):
            if version in applied:
                continue
            for statement in MIGRATIONS[version]:
                conn.execute(statement)
            conn.execute(
                "INSERT INTO schema_version (version, applied_at) VALUES (?, datetime('now'))",
                (version,),
            )


def current_schema_version(conn: sqlite3.Connection) -> int | None:
    """Highest schema version this database has ever had init_db() applied
    for, or None if init_db() hasn't run yet (schema_version table doesn't
    exist) or has no rows."""
    try:
        cur = conn.execute("SELECT MAX(version) FROM schema_version")
    except sqlite3.OperationalError:
        return None
    row = cur.fetchone()
    return row[0] if row and row[0] is not None else None
