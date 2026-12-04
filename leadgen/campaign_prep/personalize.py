# Per-lead personalization (token fill, optional LLM-assisted lines).
# Operates only on leads that already have a campaign_id assigned by
# leadgen/campaigns/router.py; campaign_id is carried onto the output record.
#
# Generic mechanism only: safe `{token}` substitution from whatever fields
# are already on the lead. The actual template text/tokens are business
# content that comes from Docs/campaigns via leadgen/campaign_prep/
# templates.py's ContentStore — nothing here invents copy or decides what
# tokens a real template will use.

from __future__ import annotations

import string

from leadgen.storage.models import Lead

# Deliberately narrow: only fields that are safe/sensible to drop into a
# cold-email template. Not every Lead attribute belongs here (e.g. internal
# ids, statuses) — this is the token vocabulary a template author can rely
# on existing, not an exhaustive dump of the record.
_TOKEN_FIELDS = (
    "first_name",
    "last_name",
    "company_name",
    "job_title",
    "industry",
    "country",
)


class _SafeDict(dict):
    """Missing token renders as an empty string rather than raising or
    leaving the literal `{token}` in the output — a template referencing a
    field this lead doesn't have degrades gracefully instead of breaking
    the whole render."""

    def __missing__(self, key):
        return ""


def render_template(template: str, lead: Lead) -> str:
    tokens = _SafeDict({field: (getattr(lead, field, None) or "") for field in _TOKEN_FIELDS})
    formatter = string.Formatter()
    return formatter.vformat(template, (), tokens)


def build_personalization(subject_template: str | None, body_template: str | None, lead: Lead) -> dict:
    """Returns only the keys that had a template to render — e.g. a
    campaign with no configured body_template_id yet simply has no "body"
    key, rather than an empty-string placeholder pretending content exists."""
    result: dict = {}
    if subject_template:
        result["subject"] = render_template(subject_template, lead)
    if body_template:
        result["body"] = render_template(body_template, lead)
    return result
