"""ReachInbox -> internal suppression feedback (2026-11-16, client-authorized
"urgent production corrections", Part 3).

The internal database stays the source of truth: ReachInbox data only ever
ADDS suppression here - nothing in ReachInbox is changed by this module and
nothing internal is ever removed by it.

Inputs (each normalized into FeedbackEvent):
  * the ReachInbox blocklist (Settings -> Blocklist), as its CSV export or a
    copied table: email rows (reason "Email Bounced" = ReachInbox's own
    permanent bounce block, "Manually Added", ...) and domain rows;
  * optionally the ReachInbox API (read-only endpoints only, see
    READ_ONLY_API_PATHS) - verified 2026-11-16 to be LOCKED on the account's
    Starter plan ("Unlock Feature"), so it is off until a human unlocks it.

Policy (POLICY below, explicit and tested):
  * blocklist email (any reason)   -> email suppression: ReachInbox already
    refuses to contact it in every campaign, so the internal list must not
    be weaker than ReachInbox;
  * blocklist domain               -> domain suppression;
  * API lead "unsubscribed"        -> email suppression;
  * API lead "bounced"             -> RECORDED ONLY (bounce_unconfirmed).
    ReachInbox exposes no hard/soft distinction; a bounce it did not also
    blocklist may be temporary, so it is never suppressed automatically -
    it is visible in reachinbox_sync_events for review.

Idempotent: every event has a deterministic event_key (UNIQUE in
reachinbox_sync_events); a re-run records and changes nothing new.
"""

from __future__ import annotations

import csv
import io
import json
import re
import sqlite3
from dataclasses import dataclass

from leadgen.common.ids import now_iso
from leadgen.normalization.normalize import normalize_domain, normalize_email
from leadgen.storage import repository
from leadgen.suppression.suppression_list import add_domain, add_email, enforce_suppression

SOURCE = "reachinbox_feedback_sync"

POLICY = {
    "blocklist_email": "suppress_email",
    "blocklist_domain": "suppress_domain",
    "lead_unsubscribed": "suppress_email",
    "lead_bounced": "record_only",
}

_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+'-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")


@dataclass(frozen=True)
class FeedbackEvent:
    event_type: str            # a POLICY key
    value: str                 # normalized email or domain
    raw_status: str | None = None
    reachinbox_campaign_id: str | None = None
    observed_at: str | None = None

    @property
    def event_key(self) -> str:
        return f"{self.event_type}:{self.value}:{(self.raw_status or '').strip().lower()}"


def parse_blocklist_export(text: str) -> list[FeedbackEvent]:
    """Accepts the Blocklist page's CSV export (a header row naming an
    email/domain column and an optional reason column) or a copied table
    ("email  reason  date" per line). Unparseable lines are skipped, never
    guessed; duplicates collapse to one event."""
    events: dict[str, FeedbackEvent] = {}
    rows = list(csv.reader(io.StringIO(text)))
    header = [c.strip().lower() for c in rows[0]] if rows else []
    if header and any(h in ("email", "emails", "domain", "domains") for h in header):
        col = next(i for i, h in enumerate(header) if h in ("email", "emails", "domain", "domains"))
        reason_col = next((i for i, h in enumerate(header) if h in ("reason", "type")), None)
        date_col = next((i for i, h in enumerate(header) if "date" in h or "created" in h), None)
        for row in rows[1:]:
            if len(row) <= col:
                continue
            _add_event(events, row[col], row[reason_col] if reason_col is not None and len(row) > reason_col else None,
                       row[date_col] if date_col is not None and len(row) > date_col else None)
        return list(events.values())
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        match = _EMAIL_RE.search(line)
        if match:
            rest = line[match.end():].strip()
            reason = re.split(r"\s+[A-Z][a-z]{2} \d{2}, \d{4}", rest)[0].strip() or None
            _add_event(events, match.group(0), reason, None)
        else:
            token = line.split()[0]
            if "." in token and "@" not in token:
                _add_event(events, token, None, None)
    return list(events.values())


def _add_event(events: dict, value: str, reason: str | None, observed: str | None) -> None:
    value = (value or "").strip()
    if "@" in value:
        email = normalize_email(value)
        if email:
            ev = FeedbackEvent("blocklist_email", email, (reason or "").strip() or None, observed_at=observed)
            events.setdefault(ev.event_key, ev)
    else:
        domain = normalize_domain(value)
        if domain and "." in domain:
            ev = FeedbackEvent("blocklist_domain", domain, (reason or "").strip() or None, observed_at=observed)
            events.setdefault(ev.event_key, ev)


@dataclass
class SyncResult:
    seen: int = 0
    new_events: int = 0
    already_recorded: int = 0
    suppressed_emails: int = 0
    suppressed_domains: int = 0
    recorded_only: int = 0
    leads_marked_suppressed: int = 0


def apply_events(conn: sqlite3.Connection, events: list[FeedbackEvent], *, apply: bool) -> SyncResult:
    """Records each new event and applies POLICY. With apply=False nothing is
    written - the result says what WOULD happen."""
    result = SyncResult(seen=len(events))
    for ev in events:
        action = POLICY.get(ev.event_type)
        if action is None:
            raise ValueError(f"no policy for event type {ev.event_type!r}")
        if conn.execute("SELECT 1 FROM reachinbox_sync_events WHERE event_key = ?", (ev.event_key,)).fetchone():
            result.already_recorded += 1
            continue
        result.new_events += 1
        if action == "suppress_email":
            result.suppressed_emails += 1
        elif action == "suppress_domain":
            result.suppressed_domains += 1
        else:
            result.recorded_only += 1
        if not apply:
            continue
        reason = f"ReachInbox {ev.event_type} ({ev.raw_status or 'no reason given'})"
        if action == "suppress_email":
            add_email(conn, ev.value, reason=reason, source=SOURCE)
        elif action == "suppress_domain":
            add_domain(conn, ev.value, reason=reason, source=SOURCE)
        if action != "record_only":
            result.leads_marked_suppressed += _mark_matching_leads(conn, ev)
        with conn:
            conn.execute(
                "INSERT INTO reachinbox_sync_events (event_key, event_type, email, reachinbox_campaign_id, raw_status, "
                "action, details_json, observed_at) VALUES (?,?,?,?,?,?,?,?)",
                (ev.event_key, ev.event_type, ev.value, ev.reachinbox_campaign_id, ev.raw_status,
                 "bounce_unconfirmed" if action == "record_only" else action,
                 json.dumps({"reachinbox_observed_at": ev.observed_at}), now_iso()))
    return result


def _mark_matching_leads(conn: sqlite3.Connection, ev: FeedbackEvent) -> int:
    if ev.event_type.endswith("domain"):
        rows = conn.execute("SELECT lead_id FROM leads WHERE lower(company_domain) IN (?, ?) OR lower(email) LIKE ?",
                            (ev.value, "www." + ev.value, "%@" + ev.value)).fetchall()
    else:
        rows = conn.execute("SELECT lead_id FROM leads WHERE lower(email) = ?", (ev.value,)).fetchall()
    changed = 0
    for (lead_id,) in rows:
        lead = repository.get_lead(conn, lead_id)
        if lead is None or lead.suppressed:
            continue
        lead = enforce_suppression(conn, lead)
        if lead.suppressed:
            repository.update_lead(conn, lead)
            changed += 1
    return changed


# --- optional API reader (LOCKED on the Starter plan as of 2026-11-16) -------------------

API_BASE = "https://api.reachinbox.ai"
# The ONLY paths this module may ever call - every one a read. Anything else
# (send, start/pause, add, update, delete ...) raises before any request.
READ_ONLY_API_PATHS = frozenset({
    ("GET", "/api/v1/blocklist/email"),
    ("GET", "/api/v1/blocklist/domain"),
    ("GET", "/api/v1/campaigns/all"),
    ("POST", "/api/v1/leads/search"),  # documented as a read (search body)
})


class ReachInboxReadOnlyClient:
    def __init__(self, api_key: str, transport=None, page_size: int = 50):
        if not api_key:
            raise ValueError("REACHINBOX_API_KEY is not set - the API is locked on the current plan")
        self._key, self._transport, self.page_size = api_key, transport, page_size

    def _call(self, method: str, path: str, *, params=None, body=None) -> dict:
        if (method, path) not in READ_ONLY_API_PATHS:
            raise PermissionError(f"refusing non-read-only ReachInbox call: {method} {path}")
        if self._transport is not None:
            return self._transport(method, path, params=params, body=body)
        import requests

        resp = requests.request(method, API_BASE + path, params=params, json=body, timeout=30,
                                headers={"Authorization": f"Bearer {self._key}"})
        resp.raise_for_status()
        return resp.json()

    def blocklist_events(self) -> list[FeedbackEvent]:
        events: list[FeedbackEvent] = []
        for table, kind in (("email", "blocklist_email"), ("domain", "blocklist_domain")):
            offset = 0
            while True:
                data = self._call("GET", f"/api/v1/blocklist/{table}",
                                  params={"limit": self.page_size, "offset": offset}).get("data") or {}
                rows = data.get("rows") or []
                for row in rows:
                    value = row.get("email") or row.get("domain") or row.get("value")
                    ev = {}
                    _add_event(ev, value or "", row.get("reason"), row.get("createdAt"))
                    events.extend(e for e in ev.values() if e.event_type == kind)
                if len(rows) < self.page_size:
                    break
                offset += self.page_size
        return events
