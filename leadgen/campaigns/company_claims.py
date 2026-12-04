"""Global cross-campaign outreach restriction (2026-11-16, client-authorized
"urgent production corrections", Part 2).

A ReachInbox audit found 534 of 697 exported companies (77%) had been put
into 3-6 of the 8 campaigns, so one company received near-identical "custom
packaging" pitches from several different client brands. The rule from now
on: once a company (or a person) has been exported to ONE campaign, it must
not be exported to any OTHER campaign unless an explicitly reviewed
exception exists (cross_campaign_exceptions).

Identity used for matching, most specific first:
  * same lead_id;
  * same normalized email (one person stored under several lead_ids);
  * same company key - the normalized company domain, or failing that the
    email's own domain. Free-mail domains (gmail.com, ...) never act as a
    company key: unrelated people sharing gmail.com are not one company.

"Already contacted" = any export record for that campaign in a state where
the row may be in that campaign's sheet: exported, export_pending (write
started), export_failed (a timed-out write may still have landed).
Historical export records are only READ here - never changed.

The check is deliberately strict: a company historically put into several
campaigns blocks EVERY campaign other than the one being checked, including
the ones it already sits in - each new export only ever reduces exposure.
This module decides nothing about which campaign SHOULD get a lead; it only
says whether a given (lead, campaign) pair is blocked and why.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass

from leadgen.normalization.normalize import normalize_domain, normalize_email

CLAIMING_EXPORT_STATUSES = ("exported", "export_pending", "export_failed")

# Consumer mailbox providers - a shared email domain here says nothing about
# two people working for the same company.
FREE_EMAIL_DOMAINS = frozenset({
    "gmail.com", "googlemail.com", "yahoo.com", "ymail.com", "rocketmail.com", "hotmail.com", "outlook.com",
    "live.com", "msn.com", "aol.com", "icloud.com", "me.com", "mac.com", "protonmail.com", "proton.me",
    "gmx.com", "gmx.us", "mail.com", "zoho.com", "yandex.com", "comcast.net", "att.net", "sbcglobal.net",
    "verizon.net", "bellsouth.net", "cox.net", "charter.net", "earthlink.net", "optonline.net", "frontier.com",
    "windstream.net", "q.com", "juno.com", "netzero.net", "hey.com", "fastmail.com",
})


# RFC 2606 / RFC 6761 reserved names: can never be a real company.
_RESERVED_DOMAINS = frozenset({"example.com", "example.org", "example.net"})
_RESERVED_SUFFIXES = (".example", ".test", ".invalid", ".localhost")


def _usable_company_domain(domain: str | None) -> bool:
    if not domain or domain in FREE_EMAIL_DOMAINS or domain.endswith(_RESERVED_SUFFIXES):
        return False
    # the reserved names AND every subdomain of them (x.example.com)
    return not any(domain == r or domain.endswith("." + r) for r in _RESERVED_DOMAINS)


def company_key(company_domain: str | None, email: str | None) -> str | None:
    domain = normalize_domain(company_domain)
    if _usable_company_domain(domain):
        return domain
    normalized = normalize_email(email)
    if normalized and "@" in normalized:
        email_domain = normalized.split("@", 1)[1]
        if _usable_company_domain(email_domain):
            return email_domain
    return None


@dataclass(frozen=True)
class ExistingContact:
    campaign_id: str
    lead_id: str
    match: str  # same_lead | same_email | same_company
    company_key: str | None


def contacts_by_other_campaigns(conn: sqlite3.Connection, *, lead_id: str, email: str | None,
                                company_domain: str | None, campaign_id: str) -> list[ExistingContact]:
    """Every export record of a DIFFERENT campaign that reached this person
    or this company (see module docstring), most specific match first."""
    key = company_key(company_domain, email)
    normalized_email = normalize_email(email)
    placeholders = ",".join("?" for _ in CLAIMING_EXPORT_STATUSES)
    rows = conn.execute(
        f"""
        SELECT e.campaign_id, e.lead_id, lower(l.email) AS email, lower(l.company_domain) AS company_domain
        FROM export_records e JOIN leads l ON l.lead_id = e.lead_id
        WHERE e.status IN ({placeholders}) AND e.campaign_id != ?
          AND (e.lead_id = ?
               OR (? IS NOT NULL AND lower(l.email) = ?)
               OR (? IS NOT NULL AND (lower(l.company_domain) IN (?, 'www.' || ?)
                                      OR lower(l.email) LIKE '%@' || ?)))
        """,
        (*CLAIMING_EXPORT_STATUSES, campaign_id, lead_id, normalized_email, normalized_email, key, key, key, key),
    ).fetchall()
    found: list[ExistingContact] = []
    for row in rows:
        other_lead, other_email = row[1], row[2]
        if other_lead == lead_id:
            match = "same_lead"
        elif normalized_email and other_email == normalized_email:
            match = "same_email"
        else:
            # the SQL domain clause matched: confirm with the same
            # normalization (company domain OR the email's own domain)
            other_email_domain = other_email.split("@", 1)[1] if other_email and "@" in other_email else None
            if key is None or key not in (normalize_domain(row[3]), other_email_domain):
                continue
            match = "same_company"
        found.append(ExistingContact(campaign_id=row[0], lead_id=other_lead, match=match, company_key=key))
    order = {"same_lead": 0, "same_email": 1, "same_company": 2}
    return sorted(found, key=lambda c: (order[c.match], c.campaign_id, c.lead_id))


def has_reviewed_exception(conn: sqlite3.Connection, key: str | None, campaign_id: str) -> bool:
    if key is None:
        return False
    return conn.execute("SELECT 1 FROM cross_campaign_exceptions WHERE company_key = ? AND campaign_id = ?",
                        (key, campaign_id)).fetchone() is not None


def blocking_contact(conn: sqlite3.Connection, *, lead_id: str, email: str | None, company_domain: str | None,
                     campaign_id: str) -> ExistingContact | None:
    """The contact that blocks exporting this lead to `campaign_id`, or None
    when the pair is allowed. A reviewed exception lifts a COMPANY-level
    block only - never a block for the same person (same lead / email)."""
    contacts = contacts_by_other_campaigns(conn, lead_id=lead_id, email=email, company_domain=company_domain,
                                           campaign_id=campaign_id)
    if not contacts:
        return None
    person_level = [c for c in contacts if c.match in ("same_lead", "same_email")]
    if person_level:
        return person_level[0]
    if has_reviewed_exception(conn, contacts[0].company_key, campaign_id):
        return None
    return contacts[0]


def add_reviewed_exception(conn: sqlite3.Connection, *, company_domain: str, campaign_id: str, reason: str,
                           reviewed_by: str) -> str:
    """Records a human-reviewed exception. Requires a real reason and
    reviewer; returns the normalized company key it was stored under."""
    from leadgen.common.ids import now_iso

    key = company_key(company_domain, None)
    if key is None:
        raise ValueError(f"not a usable company domain: {company_domain!r}")
    if not (reason or "").strip() or not (reviewed_by or "").strip():
        raise ValueError("a reviewed exception needs a reason and a reviewer")
    with conn:
        conn.execute("INSERT OR IGNORE INTO cross_campaign_exceptions (company_key, campaign_id, reason, reviewed_by, "
                     "created_at) VALUES (?,?,?,?,?)", (key, campaign_id, reason.strip(), reviewed_by.strip(), now_iso()))
    return key
