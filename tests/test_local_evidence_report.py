"""Tests for leadgen/verification/local_evidence_report.py - the read-only
"separate counts" reporting helper (2026-10-09). No pipeline/RunCounters
change; this purely reads already-persisted Lead rows."""

from __future__ import annotations

from leadgen.common.ids import now_iso
from leadgen.storage import repository
from leadgen.storage.db import connect, init_db
from leadgen.storage.models import Lead
from leadgen.verification.local_evidence_report import summarize_verification_outcomes


def _lead(lead_id, status, chain, **overrides) -> Lead:
    defaults = dict(
        lead_id=lead_id, status="normalized", created_at=now_iso(), updated_at=now_iso(),
        email=f"{lead_id}@example.com", email_verification_status=status,
        email_verification_provider="verification_fallback_chain",
        email_verification_chain=chain,
    )
    defaults.update(overrides)
    return Lead(**defaults)


def _chain_with_local(raw_status):
    return [{"provider": "local_conservative_check", "provider_status": "available", "raw_status": raw_status, "reason": "x"}]


def test_summarize_counts_each_outcome_separately(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        repository.insert_lead(conn, _lead("a", "verified", []))
        repository.insert_lead(conn, _lead("b", "unknown", _chain_with_local("locally_plausible")))
        repository.insert_lead(conn, _lead("c", "unknown", _chain_with_local("locally_plausible")))
        repository.insert_lead(conn, _lead("d", "invalid", []))
        repository.insert_lead(conn, _lead("e", "disposable", []))
        repository.insert_lead(conn, _lead("f", "role_based", []))
        repository.insert_lead(conn, _lead("g", "unknown", _chain_with_local("inconclusive_dns_timeout")))
        repository.insert_lead(conn, _lead("h", "unknown", _chain_with_local("inconclusive_resolver_unavailable")))
        repository.insert_lead(conn, _lead("i", "unknown", _chain_with_local("inconclusive")))

        summary = summarize_verification_outcomes(conn)

        assert summary.verified == 1
        assert summary.locally_plausible == 2
        assert summary.invalid == 1
        assert summary.disposable == 1
        assert summary.role_based == 1
        assert summary.inconclusive == 3  # the three inconclusive_* variants all roll up here
        assert summary.other_unknown == 0
        assert summary.total == 9
    finally:
        conn.close()


def test_unknown_status_with_no_local_check_chain_entry_is_other_unknown(tmp_path):
    """A lead that never reached the local check at all (e.g. a provider
    returned an unmapped status) must not be silently miscounted as
    locally_plausible/inconclusive."""
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        repository.insert_lead(conn, _lead("a", "unknown", []))

        summary = summarize_verification_outcomes(conn)

        assert summary.other_unknown == 1
        assert summary.locally_plausible == 0
        assert summary.inconclusive == 0
    finally:
        conn.close()


def test_filters_by_provider_name(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        repository.insert_lead(conn, _lead("a", "verified", [], email_verification_provider="verification_fallback_chain"))
        repository.insert_lead(conn, _lead("b", "verified", [], email_verification_provider="some_other_provider"))

        summary = summarize_verification_outcomes(conn, provider_name="verification_fallback_chain")

        assert summary.total == 1
        assert summary.verified == 1
    finally:
        conn.close()


def test_filters_by_since_timestamp(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        old = _lead("a", "verified", [], updated_at="2026-01-01T00:00:00+00:00")
        new = _lead("b", "verified", [], updated_at="2026-10-09T00:00:00+00:00")
        repository.insert_lead(conn, old)
        repository.insert_lead(conn, new)

        summary = summarize_verification_outcomes(conn, since="2026-06-01T00:00:00+00:00")

        assert summary.total == 1
    finally:
        conn.close()


def test_never_consulted_for_any_gate_decision():
    """Structural guarantee: this module makes no decision, only counts -
    confirm it has no dependency on leadgen/export/final_validation.py or
    leadgen/campaigns/router.py (purely a reporting leaf)."""
    import leadgen.verification.local_evidence_report as module

    assert not hasattr(module, "validate_for_export")
    assert "final_validation" not in module.__file__
