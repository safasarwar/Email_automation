# CLAUDE.md §13. Standing do-not-contact list (unsubscribe, prior bounce,
# explicit do-not-contact, existing-customer exclusions, manually blocked
# domains/emails). Exposed as a gate function called at every stage where a
# lead could move downstream — not a single fixed pipeline position — and
# again in export/final_validation.py as the last checkpoint. A
# campaign-specific rule can never override a global suppression match;
# global suppression always wins. A suppressed lead never reaches any of the
# 8 campaign sheets.
#
# Both the stored entry AND the incoming value are normalized the same way
# leads themselves are (leadgen/normalization/normalize.py) before matching
# — a real live test found a suppression entry entered with different email
# casing than the lead's own (normalized, lowercased) email silently failed
# to match, letting a suppressed lead through undetected. Normalizing on
# BOTH write (add_email/add_domain) and read (check_suppression) closes
# that gap regardless of which side the casing/whitespace difference
# originates from — a human pasting an email from an inbox, or a lead
# arriving pre-normalized from a source adapter.

from __future__ import annotations

import sqlite3

from leadgen.normalization.normalize import normalize_domain, normalize_email
from leadgen.storage import repository
from leadgen.storage.models import Lead


def add_email(conn: sqlite3.Connection, email: str, *, reason: str | None = None, source: str | None = None) -> None:
    normalized = normalize_email(email)
    if not normalized:
        return
    if repository.is_email_suppressed(conn, normalized):
        return  # idempotent: the first entry (and its audit reason) is kept
    repository.insert_suppression_entry(conn, type="email", value=normalized, reason=reason, source=source)


def add_domain(conn: sqlite3.Connection, domain: str, *, reason: str | None = None, source: str | None = None) -> None:
    normalized = normalize_domain(domain)
    if not normalized:
        return
    if repository.is_domain_suppressed(conn, normalized):
        return  # idempotent: the first entry (and its audit reason) is kept
    repository.insert_suppression_entry(conn, type="domain", value=normalized, reason=reason, source=source)


def check_suppression(conn: sqlite3.Connection, *, email: str | None, company_domain: str | None) -> tuple[bool, str | None]:
    """Checks both email- and domain-level suppression. Does not mutate
    anything — callers decide what to do with the result (this keeps the
    check usable as a pure read at any stage, per CLAUDE.md's "checked at
    every stage" requirement, without every caller needing a Lead object).
    Normalizes its own inputs before matching — see module docstring."""
    normalized_email = normalize_email(email)
    normalized_domain = normalize_domain(company_domain)
    if normalized_email and repository.is_email_suppressed(conn, normalized_email):
        return True, f"suppressed_email:{normalized_email}"
    if normalized_domain and repository.is_domain_suppressed(conn, normalized_domain):
        return True, f"suppressed_domain:{normalized_domain}"
    # 2026-11-16: a domain-wide opt-out ("remove our domain") must also catch
    # a lead whose stored company_domain differs from its email's domain.
    email_domain = normalized_email.split("@", 1)[1] if normalized_email and "@" in normalized_email else None
    if email_domain and email_domain != normalized_domain and repository.is_domain_suppressed(conn, email_domain):
        return True, f"suppressed_domain:{email_domain}"
    return False, None


def enforce_suppression(conn: sqlite3.Connection, lead: Lead) -> Lead:
    """Applies check_suppression to a Lead and, if suppressed, sets
    suppressed/suppression_reason/status — but does not persist; the caller
    (whichever stage invoked this) is responsible for repository.update_lead
    so the write happens alongside whatever else that stage is doing."""
    suppressed, reason = check_suppression(conn, email=lead.email, company_domain=lead.company_domain)
    if suppressed:
        lead.suppressed = True
        lead.suppression_reason = reason
        lead.status = "suppressed"
    return lead
