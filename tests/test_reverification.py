"""Free re-verification of leads stuck only because a verification provider
was temporarily unavailable (2026-10-19) - leadgen/pipeline.py
is_temporarily_unverified() / retry_temporarily_unverified_leads(). Fakes and
a local SQLite DB only: no network, no paid call."""

from __future__ import annotations

from leadgen.campaigns.schema import CostPolicyConfig, CostPolicyProvider
from leadgen.common.ids import now_iso
from leadgen.export.google_sheets import InMemorySheetWriter
from leadgen.pipeline import is_temporarily_unverified, retry_temporarily_unverified_leads
from leadgen.storage import repository
from leadgen.storage.db import connect, init_db
from leadgen.storage.models import Lead
from leadgen.verification.chained_verification import CHAINED_VERIFICATION_STATUS_MAPPING, ChainedVerificationProvider
from leadgen.verification.email_verify import VerificationCallResult
from tests.test_keyword_leads_finder_pass import (
    _DATA_POLICY,
    _ITEMS,
    _FakeRunner,
    _campaign,
    _load_script,
    _pipeline_config,
    _seed_apify_budget,
)


class _EA:
    def __init__(self, result):
        self.result = result
        self.calls = 0

    def verify(self, email):
        self.calls += 1
        return self.result


class _EmptyStore:
    def get_template(self, template_id):
        return None

    def get_sequence(self, sequence_id):
        return None


def _policy():
    free = dict(enabled=True, approved=True, cost_tier="free", paid_usage_authorized=False)
    return CostPolicyConfig(providers={
        "verification_fallback_chain": CostPolicyProvider(**free),
        "emailawesome_email_verification": CostPolicyProvider(**free),
        "apify_keyword_leads_finder": CostPolicyProvider(
            enabled=True, approved=True, cost_tier="free_budget", paid_usage_authorized=False,
            quota_pools=["monthly_usage_usd_x100"], quota_account="apify"),
    })


def _chain(conn, ea):
    return ChainedVerificationProvider(conn, _policy(), emailawesome_provider=ea)


def _lead(**over) -> Lead:
    d = dict(lead_id="l1", status="normalized", created_at=now_iso(), updated_at=now_iso(), email="a@x.com",
             email_verification_status="unknown")
    d.update(over)
    return Lead(**d)


def _entry(provider, status, raw=None, reason="r"):
    return {"provider": provider, "provider_status": status, "raw_status": raw, "reason": reason, "attempted_at": now_iso()}


# --- the selection rule ------------------------------------------------------


def test_stuck_on_a_temporary_outage_is_selected():
    chain = [
        _entry("emailawesome_email_verification", "unavailable", reason="transport_error:ConnectionError"),
        _entry("hunter_email_verifier", "quota_exhausted"),
        _entry("abstract_api_email_verification", "invalid_request", reason="http_422"),  # blanket rejection, not an answer
        _entry("bounceverify_email_verification", "not_eligible"),
        _entry("local_conservative_check", "available", raw="locally_plausible"),
    ]
    assert is_temporarily_unverified(_lead(email_verification_chain=chain)) is True


def test_a_real_inconclusive_answer_is_never_retried():
    chain = [_entry("emailawesome_email_verification", "available", raw="UNKNOWN")]
    assert is_temporarily_unverified(_lead(email_verification_chain=chain)) is False


def test_a_real_definitive_answer_is_never_retried():
    chain = [
        _entry("emailawesome_email_verification", "unavailable"),
        _entry("hunter_email_verifier", "available", raw="invalid"),
    ]
    assert is_temporarily_unverified(_lead(email_verification_chain=chain, email_verification_status="invalid")) is False
    assert is_temporarily_unverified(_lead(email_verification_chain=chain)) is False


def test_quota_or_cost_blocks_alone_are_not_a_temporary_outage():
    chain = [_entry("emailawesome_email_verification", "quota_exhausted"), _entry("hunter_email_verifier", "blocked_by_cost_policy")]
    assert is_temporarily_unverified(_lead(email_verification_chain=chain)) is False


def test_verified_duplicate_unmatched_suppressed_or_assigned_leads_are_never_selected():
    chain = [_entry("emailawesome_email_verification", "unavailable")]
    assert not is_temporarily_unverified(_lead(email_verification_chain=chain, email_verification_status="verified"))
    for status in ("duplicate", "unmatched", "assigned", "blocked"):
        assert not is_temporarily_unverified(_lead(email_verification_chain=chain, status=status))
    assert not is_temporarily_unverified(_lead(email_verification_chain=chain, suppressed=True))


# --- end to end ----------------------------------------------------------------


def _source_two_leads_while_emailawesome_is_down(tmp_path):
    module = _load_script()
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    _seed_apify_budget(conn)
    # company names "Suds Works"/"Lather Craft" must corroborate the keyword
    # stamp (router's real insufficient-evidence rule) - so the campaign's
    # vocabulary includes "suds"/"lather".
    campaigns = [_campaign("camp-08", "Soap & Bath", ["suds", "lather"])]
    repository.sync_campaigns(conn, campaigns)
    down = _EA(VerificationCallResult(provider_status="unavailable", reason="transport_error:ConnectionError"))
    module._run_keyword_leads_finder_pass(
        conn, campaigns, campaigns, _pipeline_config(), _policy(), _DATA_POLICY,
        "verification_fallback_chain", _chain(conn, down), CHAINED_VERIFICATION_STATUS_MAPPING,
        InMemorySheetWriter(), dry_run=False, runner=_FakeRunner(_ITEMS), slice_states=["Ohio"],
    )
    stuck = [l for l in repository.list_leads(conn) if is_temporarily_unverified(l)]
    return conn, campaigns, stuck


def _retry(conn, campaigns, lead_ids, ea, sheet, *, dry_run=False):
    return retry_temporarily_unverified_leads(
        conn, lead_ids=lead_ids, campaigns=campaigns, pipeline_config=_pipeline_config(), cost_policy=_policy(),
        verification_provider_name="verification_fallback_chain", verification_provider=_chain(conn, ea),
        verification_status_mapping=CHAINED_VERIFICATION_STATUS_MAPPING, content_store=_EmptyStore(),
        sheet_writer=sheet, dry_run=dry_run,
    )


def test_stuck_leads_are_reverified_routed_and_exported_once_the_provider_recovers(tmp_path):
    conn, campaigns, stuck = _source_two_leads_while_emailawesome_is_down(tmp_path)
    try:
        assert len(stuck) == 2 and all(l.email_verification_status == "unknown" for l in stuck)

        sheet = InMemorySheetWriter()
        run = _retry(conn, campaigns, [l.lead_id for l in stuck], _EA(VerificationCallResult(
            provider_status="available", raw_status="VALID", reason="emailawesome_status=VALID")), sheet)

        assert run.counts["cycle_type"] == "reverification"
        assert run.counts["reconsidered"] == 2 and run.counts["exported"] == 2
        assert len(sheet.rows[("SHEET_camp-08", "Leads")]) == 2
        assert all(repository.get_lead(conn, l.lead_id).email_verification_status == "verified" for l in stuck)
    finally:
        conn.close()


def test_a_retry_that_gets_a_real_negative_answer_exports_nothing_and_is_not_retried_again(tmp_path):
    conn, campaigns, stuck = _source_two_leads_while_emailawesome_is_down(tmp_path)
    try:
        sheet = InMemorySheetWriter()
        _retry(conn, campaigns, [l.lead_id for l in stuck], _EA(VerificationCallResult(
            provider_status="available", raw_status="INVALID", reason="emailawesome_status=INVALID")), sheet)
        assert not sheet.rows
        again = _EA(VerificationCallResult(provider_status="available", raw_status="VALID"))
        run = _retry(conn, campaigns, [l.lead_id for l in stuck], again, sheet)
        assert again.calls == 0 and run.counts["skipped"] == 2  # a real answer is final - no repeat calls
    finally:
        conn.close()


def test_still_down_leaves_leads_stuck_and_retryable_never_exported(tmp_path):
    conn, campaigns, stuck = _source_two_leads_while_emailawesome_is_down(tmp_path)
    try:
        sheet = InMemorySheetWriter()
        _retry(conn, campaigns, [l.lead_id for l in stuck], _EA(VerificationCallResult(
            provider_status="unavailable", reason="poll_timeout")), sheet)
        assert not sheet.rows
        assert all(is_temporarily_unverified(repository.get_lead(conn, l.lead_id)) for l in stuck)
    finally:
        conn.close()


def test_already_exported_leads_are_skipped_never_exported_twice(tmp_path):
    conn, campaigns, stuck = _source_two_leads_while_emailawesome_is_down(tmp_path)
    try:
        sheet = InMemorySheetWriter()
        valid = VerificationCallResult(provider_status="available", raw_status="VALID")
        _retry(conn, campaigns, [l.lead_id for l in stuck], _EA(valid), sheet)
        second = _EA(valid)
        run = _retry(conn, campaigns, [l.lead_id for l in stuck], second, sheet)
        assert second.calls == 0 and run.counts["skipped"] == 2
        assert len(sheet.rows[("SHEET_camp-08", "Leads")]) == 2
    finally:
        conn.close()


def test_dry_run_reverifies_but_never_writes_to_sheets(tmp_path):
    conn, campaigns, stuck = _source_two_leads_while_emailawesome_is_down(tmp_path)
    try:
        sheet = InMemorySheetWriter()
        run = _retry(conn, campaigns, [l.lead_id for l in stuck], _EA(VerificationCallResult(
            provider_status="available", raw_status="VALID")), sheet, dry_run=True)
        assert not sheet.rows and run.counts["exported"] == 2  # "would export"
    finally:
        conn.close()


def test_routable_only_selection_never_spends_a_credit_on_an_unexportable_lead(tmp_path):
    """2026-10-23 --routable-only: of two stuck leads, the one that today's
    routing rules would reject (no keyword evidence in its name/domain) is
    not selected for re-verification at all."""
    import importlib.util
    from pathlib import Path

    spec = importlib.util.spec_from_file_location(
        "_reverify", Path(__file__).resolve().parents[1] / "scripts" / "run_reverify_stuck_leads.py")
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)

    conn, campaigns, stuck = _source_two_leads_while_emailawesome_is_down(tmp_path)
    try:
        assert len(stuck) == 2
        unroutable = stuck[1]
        unroutable.company_name, unroutable.company_domain = "Generic Holdings", "genericholdings.com"
        repository.update_lead(conn, unroutable)

        all_ids = script.select_lead_ids(conn, "2000-01-01T00:00:00+00:00", 50)
        routable = script.select_lead_ids(conn, "2000-01-01T00:00:00+00:00", 50,
                                          routable_for=(campaigns, _pipeline_config()))
        assert set(all_ids) == {l.lead_id for l in stuck}
        assert routable == [stuck[0].lead_id]
    finally:
        conn.close()
