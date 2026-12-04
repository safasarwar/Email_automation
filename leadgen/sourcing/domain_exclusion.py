# Known-company domain exclusion for paid discovery calls (2026-10-29).
#
# Why: the keyword leads-finder Actor charges per lead returned, and most of
# what it returned was already in the database. Its published input schema
# has companyDomainExcludes ("Excludes companies with these website
# domains"); the 2026-10-28 replenishment batch sent it and 38 of 41 results
# were new. The first version only sent domains on file for the SAME
# industry, so a candle company first found by a soap search (and stored as
# Soap & Bath) was returned - and paid for - again. Exclusion is now global:
# every company domain held in production, whatever its campaign/industry,
# plus every domain found earlier in the same sourcing batch.
#
# Matching is exact after normalization. Only formatting is removed (case,
# scheme, "www.", path, query, fragment, port, trailing dot) - never a
# subdomain or a suffix, so "shop.brand.com" and "brand.com", or "brand.co"
# and "brand.com", are never treated as the same company.

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass

from leadgen.normalization.normalize import normalize_domain

_VALID_DOMAIN = re.compile(r"^(?=.{4,253}$)([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$")


def normalize_exclusion_domain(value: str | None) -> str | None:
    """The project's normalize_domain() plus query/fragment/port/trailing-dot
    removal; None unless the result is a plain host name."""
    domain = normalize_domain(value)
    if not domain:
        return None
    domain = re.split(r"[?#]", domain, maxsplit=1)[0]
    domain = domain.split(":", 1)[0].rstrip(".")
    return domain if _VALID_DOMAIN.match(domain) else None


@dataclass(frozen=True)
class ExclusionList:
    domains: list[str]
    from_production: int
    from_batch: int  # added on top of production by earlier calls of the same batch
    dropped_invalid: int


def build_exclusion_list(conn: sqlite3.Connection, batch_domains=()) -> ExclusionList:
    """Every normalized company domain in `conn` (all leads, any campaign,
    industry or status) plus `batch_domains`. Read-only."""
    production, invalid = set(), 0
    for (raw,) in conn.execute(
            "SELECT DISTINCT company_domain FROM leads WHERE company_domain IS NOT NULL AND trim(company_domain) != ''"):
        domain = normalize_exclusion_domain(raw)
        if domain:
            production.add(domain)
        else:
            invalid += 1
    extra = set()
    for raw in batch_domains:
        domain = normalize_exclusion_domain(raw)
        if domain:
            extra.add(domain)
        elif raw:
            invalid += 1
    return ExclusionList(domains=sorted(production | extra), from_production=len(production),
                         from_batch=len(extra - production), dropped_invalid=invalid)
