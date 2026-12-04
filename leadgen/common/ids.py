"""Stable unique ID generation shared by every stage that creates a new row
(leads, runs, exports, quarantine entries). One place so the format can
change without touching every call site.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone


def new_id() -> str:
    return uuid.uuid4().hex


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()
