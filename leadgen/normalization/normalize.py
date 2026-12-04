# CLAUDE.md §11. Runs immediately after sourcing, before enrichment.
# Normalizes email casing, whitespace, domains, URLs, phone formats, country
# names, and job titles. Never overwrites a valid existing value with an
# empty/null one from a later source: `new value if valid and non-empty,
# otherwise existing value`. Preserves original per-source values in
# lead_sources (see leadgen/storage/models.py) for auditing/provenance.

from __future__ import annotations

import re

_WHITESPACE_RE = re.compile(r"\s+")

# Generic mechanical normalization only — not a business/campaign concept.
# Maps common country name variants to one canonical form so exact-match
# dedup/suppression/ICP-rule comparisons aren't defeated by spelling
# differences. Extend as needed; this is infrastructure, not a campaign rule.
_COUNTRY_ALIASES = {
    "usa": "United States",
    "us": "United States",
    "u.s.a.": "United States",
    "u.s.": "United States",
    "united states of america": "United States",
    "uk": "United Kingdom",
    "u.k.": "United Kingdom",
}


def _clean(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = _WHITESPACE_RE.sub(" ", value).strip()
    return cleaned or None


def normalize_email(email: str | None) -> str | None:
    cleaned = _clean(email)
    return cleaned.lower() if cleaned else None


def normalize_domain(domain: str | None) -> str | None:
    cleaned = _clean(domain)
    if not cleaned:
        return None
    cleaned = cleaned.lower()
    cleaned = re.sub(r"^[a-z]+://", "", cleaned)
    cleaned = cleaned.split("/", 1)[0]
    if cleaned.startswith("www."):
        cleaned = cleaned[len("www."):]
    return cleaned or None


def normalize_url(url: str | None) -> str | None:
    cleaned = _clean(url)
    if not cleaned:
        return None
    if not re.match(r"^[a-zA-Z]+://", cleaned):
        cleaned = f"https://{cleaned}"
    return cleaned


def normalize_phone(phone: str | None) -> str | None:
    """Best-effort only: strips everything but leading '+' and digits. Does
    not validate or reformat to a specific regional standard — that would
    require business/region rules this module must not invent."""
    cleaned = _clean(phone)
    if not cleaned:
        return None
    has_plus = cleaned.startswith("+")
    digits = re.sub(r"\D", "", cleaned)
    if not digits:
        return None
    return f"+{digits}" if has_plus else digits


def normalize_country(country: str | None) -> str | None:
    cleaned = _clean(country)
    if not cleaned:
        return None
    alias = _COUNTRY_ALIASES.get(cleaned.lower())
    return alias if alias else cleaned


def normalize_job_title(job_title: str | None) -> str | None:
    return _clean(job_title)


def normalize_name(name: str | None) -> str | None:
    return _clean(name)


def merge_field(new_value, existing_value):
    """CLAUDE.md §11: `new value if valid and non-empty, otherwise existing
    value`. Never lets a later source's blank/null overwrite a good value
    already on the lead."""
    if new_value is not None and new_value != "":
        return new_value
    return existing_value
