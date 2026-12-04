# CLAUDE.md §7 — NO SILENT FAILURES. Shared structured-failure record used
# by every stage to write into storage.models.ProcessingError: stage,
# operation, lead_id, campaign_id, provider, error_type, message, timestamp,
# retryable, attempt_count. Catching an exception and continuing without
# recording one of these is a bug, not a shortcut.

from __future__ import annotations

import sqlite3

from leadgen.common.ids import now_iso
from leadgen.storage import repository
from leadgen.storage.models import ProcessingError


def record_error(
    conn: sqlite3.Connection,
    *,
    stage: str,
    error_type: str,
    run_id: str | None = None,
    operation: str | None = None,
    lead_id: str | None = None,
    campaign_id: str | None = None,
    provider: str | None = None,
    message: str | None = None,
    retryable: bool | None = None,
    attempt_count: int | None = None,
) -> ProcessingError:
    error = ProcessingError(
        stage=stage,
        error_type=error_type,
        timestamp=now_iso(),
        run_id=run_id,
        operation=operation,
        lead_id=lead_id,
        campaign_id=campaign_id,
        provider=provider,
        message=message,
        retryable=retryable,
        attempt_count=attempt_count,
    )
    repository.insert_processing_error(conn, error)
    return error
