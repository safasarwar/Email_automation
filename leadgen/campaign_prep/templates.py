# Message templates, selected via the assigned campaign's template_ids
# (config/campaigns.yaml), not hardcoded per campaign in Python.
#
# No campaign copy is invented here — Docs/campaigns hasn't arrived yet.
# This module only defines the lookup contract (ContentStore) and a
# resolver that pulls whatever content a store actually has for the
# assigned campaign's template_ids. An empty/unconfigured template_id, or a
# store with nothing for it, resolves to None — never fabricated text.

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from leadgen.campaigns.schema import Campaign


class ContentStore(Protocol):
    """Where real template/sequence content will live once Docs/campaigns
    is analyzed — a database table, a CMS, a file store, etc. Kept as a
    protocol so campaign_prep never depends on how content is actually
    authored/stored."""

    def get_template(self, template_id: str) -> str | None: ...

    def get_sequence(self, sequence_id: str) -> list[dict] | None: ...


@dataclass(frozen=True)
class ResolvedTemplates:
    subject_template: str | None
    body_template: str | None
    sequence_steps: list[dict]


def resolve_templates(campaign: Campaign, content_store: ContentStore) -> ResolvedTemplates:
    subject = (
        content_store.get_template(campaign.template_ids.subject_template_id)
        if campaign.template_ids.subject_template_id
        else None
    )
    body = (
        content_store.get_template(campaign.template_ids.body_template_id)
        if campaign.template_ids.body_template_id
        else None
    )
    sequence_steps = (
        content_store.get_sequence(campaign.template_ids.sequence_id)
        if campaign.template_ids.sequence_id
        else None
    )
    return ResolvedTemplates(
        subject_template=subject,
        body_template=body,
        sequence_steps=sequence_steps or [],
    )
