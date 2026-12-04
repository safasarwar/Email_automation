"""Minimal smoke tests for leadgen/storage/models.py dataclasses — confirms
required fields, defaults, and mutable-default handling are correct.
"""

from __future__ import annotations

import pytest

from leadgen.storage.models import Lead


def test_lead_requires_core_fields():
    with pytest.raises(TypeError):
        Lead()  # type: ignore[call-arg]


def test_lead_defaults_are_safe():
    lead = Lead(lead_id="lead-01", status="discovered", created_at="t", updated_at="t")

    assert lead.candidate_campaign_ids == []
    assert lead.suppressed is False
    assert lead.duplicate_of_lead_id is None


def test_lead_candidate_campaign_ids_default_is_not_shared_between_instances():
    a = Lead(lead_id="a", status="discovered", created_at="t", updated_at="t")
    b = Lead(lead_id="b", status="discovered", created_at="t", updated_at="t")

    a.candidate_campaign_ids.append("camp-01")

    assert a.candidate_campaign_ids == ["camp-01"]
    assert b.candidate_campaign_ids == []
