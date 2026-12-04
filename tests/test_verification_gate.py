"""CLAUDE.md §12A / §23 — email verification hard export gate.

leadgen/verification/email_verify.py and status.py are now real; the tests
below replace the earlier skip stubs for the parts they cover. The tests
that depend on leadgen/export/final_validation.py and
leadgen/export/google_sheets.py stay skipped until those modules exist.
"""

from __future__ import annotations

from leadgen.campaigns.schema import CostPolicyConfig, CostPolicyProvider
from leadgen.common.ids import now_iso
from leadgen.storage.db import connect, init_db
from leadgen.storage.models import Lead
from leadgen.verification.email_verify import VerificationCallResult, needs_verification, verify_email
from leadgen.verification.status import VerificationStatus, is_approved_for_export, map_provider_status

STATUS_MAPPING = {
    "VERIFIED_DELIVERABLE": "verified",
    "RISKY_CATCH_ALL": "risky",
    "UNKNOWN_RESULT": "unknown",
    "INVALID_MAILBOX": "invalid",
}


def _lead(**overrides) -> Lead:
    defaults = dict(lead_id="l1", status="enriched", email="a@example.com", created_at="t", updated_at="t")
    defaults.update(overrides)
    return Lead(**defaults)


def _cost_policy(enabled=True) -> CostPolicyConfig:
    return CostPolicyConfig(
        providers={
            "test_verifier": CostPolicyProvider(
                enabled=enabled, approved=True, cost_tier="free", paid_usage_authorized=False
            )
        }
    )


class _FixedProvider:
    def __init__(self, result: VerificationCallResult):
        self.result = result
        self.calls = 0

    def verify(self, email):
        self.calls += 1
        return self.result


def test_status_mapping_is_explicit_and_unmapped_fails_closed_to_unknown():
    assert map_provider_status("VERIFIED_DELIVERABLE", STATUS_MAPPING) == VerificationStatus.VERIFIED
    assert map_provider_status("SOMETHING_NEW_THE_PROVIDER_ADDED", STATUS_MAPPING) == VerificationStatus.UNKNOWN


def test_only_verified_is_approved_for_export_by_default():
    assert is_approved_for_export(VerificationStatus.VERIFIED) is True
    for status in (VerificationStatus.VALID, VerificationStatus.RISKY, VerificationStatus.UNKNOWN, VerificationStatus.INVALID):
        assert is_approved_for_export(status) is False


def test_verify_email_persists_verified_status(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        from leadgen.storage import repository

        lead = _lead()
        repository.insert_lead(conn, lead)
        provider = _FixedProvider(VerificationCallResult(provider_status="available", raw_status="VERIFIED_DELIVERABLE", request_id="req-1"))

        result = verify_email(
            conn, lead, provider_name="test_verifier", provider=provider,
            cost_policy=_cost_policy(), status_mapping=STATUS_MAPPING, ttl_days=30, config_version=1,
        )

        assert result.email_verification_status == "verified"
        assert result.verified_email == "a@example.com"
        assert result.email_verification_request_id == "req-1"
        assert provider.calls == 1
    finally:
        conn.close()


def test_verification_provider_failure_blocks_export(tmp_path):
    """Provider unavailable/rate_limited/quota_exhausted/
    blocked_by_cost_policy all result in the lead staying unexported, never
    in a fallback to 'verified'."""
    from leadgen.storage import repository

    for i, provider_status in enumerate(("unavailable", "rate_limited", "quota_exhausted")):
        conn = connect(tmp_path / f"t{i}.db")
        init_db(conn)
        try:
            lead = _lead()
            repository.insert_lead(conn, lead)
            provider = _FixedProvider(VerificationCallResult(provider_status=provider_status))

            result = verify_email(
                conn, lead, provider_name="test_verifier", provider=provider,
                cost_policy=_cost_policy(), status_mapping=STATUS_MAPPING, ttl_days=30,
            )

            assert result.email_verification_status != VerificationStatus.VERIFIED.value
            assert is_approved_for_export(result.email_verification_status) is False
        finally:
            conn.close()


def test_verification_blocked_by_cost_policy_never_becomes_verified(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        from leadgen.storage import repository

        lead = _lead()
        repository.insert_lead(conn, lead)
        provider = _FixedProvider(VerificationCallResult(provider_status="available", raw_status="VERIFIED_DELIVERABLE"))

        result = verify_email(
            conn, lead, provider_name="test_verifier", provider=provider,
            cost_policy=_cost_policy(enabled=False), status_mapping=STATUS_MAPPING, ttl_days=30,
        )

        assert provider.calls == 0
        assert result.email_verification_status != VerificationStatus.VERIFIED.value
    finally:
        conn.close()


def test_stale_verification_requires_reverification():
    """A verification result older than email_verification_ttl_days is not
    reused; verify_email calls the provider again rather than trusting it."""
    old_timestamp = "2020-01-01T00:00:00+00:00"
    lead = _lead(
        email_verification_status="verified",
        verified_email="a@example.com",
        email_verified_at=old_timestamp,
    )
    assert needs_verification(lead, ttl_days=30, now="2026-01-01T00:00:00+00:00") is True


def test_fresh_verification_does_not_need_reverification():
    now = now_iso()
    lead = _lead(email_verification_status="verified", verified_email="a@example.com", email_verified_at=now)
    assert needs_verification(lead, ttl_days=30, now=now) is False


def test_email_change_after_verification_invalidates_prior_result():
    """If enrichment changes the selected email after verification, the
    previous verification result no longer counts."""
    lead = _lead(
        email="new@example.com",
        email_verification_status="verified",
        verified_email="old@example.com",
        email_verified_at=now_iso(),
    )
    assert needs_verification(lead, ttl_days=30) is True


def test_no_email_marks_not_verified_without_calling_provider(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        from leadgen.storage import repository

        lead = _lead(email=None)
        repository.insert_lead(conn, lead)
        provider = _FixedProvider(VerificationCallResult(provider_status="available", raw_status="VERIFIED_DELIVERABLE"))

        result = verify_email(
            conn, lead, provider_name="test_verifier", provider=provider,
            cost_policy=_cost_policy(), status_mapping=STATUS_MAPPING, ttl_days=30,
        )

        assert provider.calls == 0
        assert result.email_verification_status == VerificationStatus.NOT_VERIFIED.value
    finally:
        conn.close()


# --- export-side enforcement -------------------------------------------
#
# Now real, in tests/test_export.py: test_verified_assigned_lead_passes_
# validation, test_risky_status_is_blocked, test_unknown_status_is_blocked,
# test_invalid_status_is_blocked, test_valid_status_without_explicit_
# approval_is_blocked, test_direct_exporter_call_with_unverified_lead_is_
# blocked, test_all_eight_campaign_exports_enforce_same_verification_gate.
