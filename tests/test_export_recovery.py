"""2026-10-20 "restore lead exports" regression tests:
  * dry-run-stranded pairs become selectable again (and only those);
  * the outreach cycle refuses stale verifications (CLAUDE.md §12A TTL);
  * recover_existing_eligible_leads() re-verifies stale leads for free,
    routes never-routed verified leads, and exports via the normal gate;
  * Sheets failures never mark a pair exported and stay retryable;
  * routing decision (B) stays unchanged; (A) was resolved 2026-10-28.
Fakes / local SQLite only - no network, no paid call, no email."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from leadgen.common.ids import now_iso
from leadgen.export.google_sheets import InMemorySheetWriter
from leadgen.observability.run_log import start_run
from leadgen.pipeline import recover_existing_eligible_leads, run_outreach_cycle
from leadgen.storage import repository
from leadgen.storage.models import CampaignAssignment
from leadgen.verification.email_verify import VerificationCallResult
from tests.test_deficit_aware_campaign_selection import _campaign, _db, _lead, _pipeline_config


class _Store:
    def get_template(self, template_id):
        return None

    def get_sequence(self, sequence_id):
        return None


class _FailingWriter(InMemorySheetWriter):
    def append_row(self, **kwargs):
        raise ConnectionError("simulated Google Sheets outage")


class _Verifier:
    def __init__(self, raw_status="OK", provider_status="available"):
        self.raw_status, self.provider_status, self.calls = raw_status, provider_status, 0

    def verify(self, email):
        self.calls += 1
        return VerificationCallResult(provider_status=self.provider_status, raw_status=self.raw_status, reason="t")


def _cost_policy():
    from leadgen.campaigns.schema import CostPolicyConfig, CostPolicyProvider

    return CostPolicyConfig(providers={"fake_verifier": CostPolicyProvider(
        enabled=True, approved=True, cost_tier="free", paid_usage_authorized=False)})


def _two_campaigns():
    return [_campaign("camp-02"), _campaign("camp-03")]


def _pc():
    from leadgen.campaigns.schema import MailboxDistributionEntry

    return _pipeline_config(expected_campaign_count=2, expected_total_mailboxes=2,
                            expected_mailbox_distribution=[MailboxDistributionEntry(domains=2, mailboxes_per_domain=1)])


def _add(conn, lead_id, campaign_id, status, *, run_id=None):
    repository.insert_campaign_assignment(conn, CampaignAssignment(
        lead_id=lead_id, campaign_id=campaign_id, assignment_status=status,
        score_breakdown={"score": 100}, run_id=run_id, created_at=now_iso()))


def _dry_run_id(conn):
    return start_run(conn, pipeline_version=1, config_version=1, dry_run=True).run_id


def _cycle(conn, campaigns, writer):
    return run_outreach_cycle(conn, {c.campaign_id: c for c in campaigns}, _Store(), writer,
                              _pc().retry, pipeline_version=1, dry_run=False, pipeline_config=_pc())


def _stale():
    return (datetime.now(timezone.utc) - timedelta(days=45)).isoformat()


# A lead that passes the CURRENT routing rules for the fixture campaigns
# (industry "A", US, approved title) - dry-run leftovers are re-routed.
_ROUTABLE = dict(industry="A", country="United States", job_title="Owner",
                 company_name="Acme Co", company_domain="acme.com")


def _sheet_rows(writer, campaign_id):
    return len(writer.rows.get((f"SHEET_{campaign_id}", "Leads"), []))


# --- eligible vs ineligible -----------------------------------------------------


def test_an_eligible_retained_verified_lead_is_exported(tmp_path):
    campaigns = _two_campaigns()
    conn = _db(tmp_path, campaigns)
    try:
        repository.insert_lead(conn, _lead("l1"))
        _add(conn, "l1", "camp-02", "retained_for_future")
        writer = InMemorySheetWriter()
        result = _cycle(conn, campaigns, writer)
        assert result.exported == 1 and _sheet_rows(writer, "camp-02") == 1
    finally:
        conn.close()


def test_retained_matches_export_one_campaign_per_cycle(tmp_path):
    campaigns = _two_campaigns()
    conn = _db(tmp_path, campaigns)
    try:
        repository.insert_lead(conn, _lead("l1"))
        _add(conn, "l1", "camp-02", "retained_for_future")
        _add(conn, "l1", "camp-03", "retained_for_future")
        writer = InMemorySheetWriter()
        first = _cycle(conn, campaigns, writer)
        assert first.exported == 1  # one campaign this cycle, the other retained
        # 2026-11-16 client rule: the retained match is rejected next cycle -
        # a lead is never exported to a second campaign.
        second = _cycle(conn, campaigns, writer)
        assert second.exported == 0
        assert _sheet_rows(writer, "camp-02") + _sheet_rows(writer, "camp-03") == 1
        assert _cycle(conn, campaigns, writer).exported == 0  # nothing left, never a duplicate
    finally:
        conn.close()


def test_a_suppressed_lead_is_never_exported_even_as_a_dry_run_leftover(tmp_path):
    campaigns = _two_campaigns()
    conn = _db(tmp_path, campaigns)
    try:
        repository.insert_lead(conn, _lead("l1", suppressed=True))
        _add(conn, "l1", "camp-02", "campaign_prepared", run_id=_dry_run_id(conn))
        writer = InMemorySheetWriter()
        assert _cycle(conn, campaigns, writer).exported == 0 and not writer.rows
    finally:
        conn.close()


def test_an_unverified_lead_is_never_exported(tmp_path):
    campaigns = _two_campaigns()
    conn = _db(tmp_path, campaigns)
    try:
        repository.insert_lead(conn, _lead("l1", email_verification_status="unknown"))
        _add(conn, "l1", "camp-02", "retained_for_future")
        writer = InMemorySheetWriter()
        assert _cycle(conn, campaigns, writer).exported == 0 and not writer.rows
    finally:
        conn.close()


# --- dry-run stranding fix ----------------------------------------------------


def test_a_pair_stranded_by_a_dry_run_is_exported_by_the_next_live_cycle(tmp_path):
    campaigns = _two_campaigns()
    conn = _db(tmp_path, campaigns)
    try:
        repository.insert_lead(conn, _lead("l1", **_ROUTABLE))
        dry = _dry_run_id(conn)
        _add(conn, "l1", "camp-02", "outreach_selected", run_id=dry)
        _add(conn, "l1", "camp-02", "campaign_prepared", run_id=dry)
        assert repository.list_lead_ids_with_dry_run_leftover_pairs(conn) == ["l1"]
        writer = InMemorySheetWriter()
        assert _cycle(conn, campaigns, writer).exported == 1 and _sheet_rows(writer, "camp-02") == 1
        assert repository.list_lead_ids_with_dry_run_leftover_pairs(conn) == []
    finally:
        conn.close()


def test_a_dry_run_leftover_that_fails_todays_rules_is_rerouted_and_never_exported(tmp_path):
    """Real incident 2026-10-20: September-routed dry-run leftovers were
    released on their OLD decision. A leftover must be re-routed under the
    CURRENT rules; a failing one gets a fresh rejected row, no export."""
    campaigns = _two_campaigns()
    conn = _db(tmp_path, campaigns)
    try:
        repository.insert_lead(conn, _lead("l1", **{**_ROUTABLE, "industry": "Brewing"}))
        _add(conn, "l1", "camp-02", "campaign_prepared", run_id=_dry_run_id(conn))
        writer = InMemorySheetWriter()
        assert _cycle(conn, campaigns, writer).exported == 0 and not writer.rows
        assert repository.get_current_assignment(conn, "l1", "camp-02").assignment_status == "rejected"
        assert repository.get_export_record_by_key(conn, "camp-02:l1") is None
    finally:
        conn.close()


def test_a_live_runs_in_flight_pair_is_never_treated_as_a_dry_run_leftover(tmp_path):
    campaigns = _two_campaigns()
    conn = _db(tmp_path, campaigns)
    try:
        repository.insert_lead(conn, _lead("l1"))
        live = start_run(conn, pipeline_version=1, config_version=1, dry_run=False).run_id
        _add(conn, "l1", "camp-02", "campaign_prepared", run_id=live)
        assert repository.list_lead_ids_with_dry_run_leftover_pairs(conn) == []
        writer = InMemorySheetWriter()
        assert _cycle(conn, campaigns, writer).exported == 0 and not writer.rows
    finally:
        conn.close()


def test_a_stale_verification_is_not_exported_and_state_is_left_untouched(tmp_path):
    campaigns = _two_campaigns()
    conn = _db(tmp_path, campaigns)
    try:
        repository.insert_lead(conn, _lead("l1", email_verified_at=_stale()))
        _add(conn, "l1", "camp-02", "retained_for_future")
        writer = InMemorySheetWriter()
        assert _cycle(conn, campaigns, writer).exported == 0 and not writer.rows
        assert repository.get_current_assignment(conn, "l1", "camp-02").assignment_status == "retained_for_future"
    finally:
        conn.close()


# --- Sheets failures --------------------------------------------------------------


def test_a_sheets_outage_never_marks_exported_and_the_pair_is_retried_later_without_duplicates(tmp_path):
    campaigns = _two_campaigns()
    conn = _db(tmp_path, campaigns)
    try:
        repository.insert_lead(conn, _lead("l1"))
        _add(conn, "l1", "camp-02", "retained_for_future")
        result = _cycle(conn, campaigns, _FailingWriter())
        assert result.exported == 0 and result.export_failed == 1
        record = repository.get_export_record_by_key(conn, "camp-02:l1")
        assert record.status == "export_failed" and record.sheet_row_ref is None
        assert repository.get_lead(conn, "l1").email_verification_status == "verified"  # DB state intact

        writer = InMemorySheetWriter()
        retry = _cycle(conn, campaigns, writer)  # stranded-export retry runs first in every live cycle
        assert retry.stranded_exported == 1 and _sheet_rows(writer, "camp-02") == 1
        assert _cycle(conn, campaigns, writer).exported == 0 and _sheet_rows(writer, "camp-02") == 1
    finally:
        conn.close()


# --- recover_existing_eligible_leads ---------------------------------------------


def _recover(conn, campaigns, writer, verifier):
    return recover_existing_eligible_leads(
        conn, campaigns=campaigns, pipeline_config=_pc(), cost_policy=_cost_policy(),
        verification_provider_name="fake_verifier", verification_provider=verifier,
        verification_status_mapping={"OK": "verified", "BAD": "invalid"}, content_store=_Store(),
        sheet_writer=writer, dry_run=False, max_leads=50,
    )


def test_recovery_reverifies_a_stale_stranded_lead_then_exports_it(tmp_path):
    campaigns = _two_campaigns()
    conn = _db(tmp_path, campaigns)
    try:
        repository.insert_lead(conn, _lead("l1", email_verified_at=_stale(), **_ROUTABLE))
        _add(conn, "l1", "camp-02", "campaign_prepared", run_id=_dry_run_id(conn))
        writer, verifier = InMemorySheetWriter(), _Verifier("OK")
        report = _recover(conn, campaigns, writer, verifier)
        assert verifier.calls == 1 and report["reverified"] == {"verified": 1}
        assert _sheet_rows(writer, "camp-02") == 1
    finally:
        conn.close()


def test_recovery_never_exports_a_stale_lead_whose_reverification_fails(tmp_path):
    campaigns = _two_campaigns()
    conn = _db(tmp_path, campaigns)
    try:
        repository.insert_lead(conn, _lead("l1", email_verified_at=_stale()))
        _add(conn, "l1", "camp-02", "campaign_prepared", run_id=_dry_run_id(conn))
        writer = InMemorySheetWriter()
        _recover(conn, campaigns, writer, _Verifier("BAD"))
        assert not writer.rows
    finally:
        conn.close()


def test_verification_provider_errors_do_not_block_unrelated_eligible_leads(tmp_path):
    """EmailAwesome-style outage while re-verifying a stale lead: that lead
    stays unexported, but an unrelated, freshly-verified retained lead is
    still exported in the same recovery run."""
    campaigns = _two_campaigns()
    conn = _db(tmp_path, campaigns)
    try:
        repository.insert_lead(conn, _lead("stale", email_verified_at=_stale()))
        _add(conn, "stale", "camp-02", "campaign_prepared", run_id=_dry_run_id(conn))
        repository.insert_lead(conn, _lead("fresh"))
        _add(conn, "fresh", "camp-03", "retained_for_future")
        writer = InMemorySheetWriter()
        _recover(conn, campaigns, writer, _Verifier(provider_status="unavailable", raw_status=None))
        assert _sheet_rows(writer, "camp-03") == 1 and _sheet_rows(writer, "camp-02") == 0
    finally:
        conn.close()


def test_recovery_routes_and_exports_a_verified_lead_that_was_never_routed(tmp_path):
    campaigns = [_campaign("camp-02", industries=["Gifts"])]
    conn = _db(tmp_path, campaigns)
    try:
        repository.insert_lead(conn, _lead(
            "l1", status="normalized", industry="Gifts", country="United States", job_title="Owner",
            company_name="Gift Co", company_domain="giftco.com", candidate_campaign_ids=["camp-02"]))
        writer = InMemorySheetWriter()
        report = recover_existing_eligible_leads(
            conn, campaigns=campaigns, pipeline_config=_pipeline_config(), cost_policy=_cost_policy(),
            verification_provider_name="fake_verifier", verification_provider=_Verifier("OK"),
            verification_status_mapping={"OK": "verified"}, content_store=_Store(), sheet_writer=writer,
            dry_run=False, max_leads=50,
        )
        assert report["never_routed_processed"] == 1
        assert _sheet_rows(writer, "camp-02") == 1
    finally:
        conn.close()


# --- the two unresolved routing decisions are unchanged ----------------------------


def test_unresolved_routing_decisions_are_unchanged():
    from pathlib import Path

    from leadgen.campaigns.loader import load_campaigns
    from leadgen.campaigns.router import _has_insufficient_industry_evidence
    from leadgen.common.text_matching import any_keyword_matches
    from leadgen.storage.models import Lead, LeadSource

    _, real = load_campaigns(Path(__file__).resolve().parents[1] / "config" / "campaigns.yaml")
    by_id = {c.campaign_id: c for c in real}
    weak = [LeadSource(lead_id="l", source="apify_keyword_leads_finder", ingested_at=now_iso())]
    candles = Lead(lead_id="l", status="normalized", created_at=now_iso(), updated_at=now_iso(),
                   company_name="diamond candles", company_domain="diamondcandles.com", industry="Candles & Home Fragrance")
    # (A) RESOLVED 2026-10-28 by the client: plural / run-together terms are
    # accepted by the evidence gate (config/campaigns.yaml evidence_matching);
    # the shared title/exclusion matcher stays whole-word.
    assert any_keyword_matches(["candle"], "diamond candles") is False
    assert _has_insufficient_industry_evidence(candles, by_id["camp-07"], weak) is False
    # (B) still unresolved: broad campaigns still reject keyword-sourced leads
    for cid in ("camp-01", "camp-02", "camp-03", "camp-04"):
        assert _has_insufficient_industry_evidence(candles, by_id[cid], weak) is True


# --- 2026-10-23: aged-out verified leads (step 1b) -----------------------------

# Not under a reserved test domain (those are deliberately skipped).
_AGED = {**_ROUTABLE, "email": "buyer@acme-co.com", "verified_email": "buyer@acme-co.com"}


def test_an_aged_out_verified_lead_is_reverified_for_free_then_rerouted_and_exported(tmp_path):
    campaigns = _two_campaigns()
    conn = _db(tmp_path, campaigns)
    try:
        repository.insert_lead(conn, _lead("l1", status="unmatched", email_verified_at=_stale(), **_AGED))
        writer, verifier = InMemorySheetWriter(), _Verifier("OK")
        report = _recover(conn, campaigns, writer, verifier)
        assert verifier.calls == 1 and report["aged_out_reverified"] == {"verified": 1}
        assert _sheet_rows(writer, "camp-02") + _sheet_rows(writer, "camp-03") == 1  # one campaign per cycle
    finally:
        conn.close()


def test_an_aged_out_lead_that_fails_todays_rules_costs_no_verification_call(tmp_path):
    campaigns = _two_campaigns()
    conn = _db(tmp_path, campaigns)
    try:
        repository.insert_lead(conn, _lead("l1", status="unmatched", email_verified_at=_stale(),
                                           **{**_AGED, "industry": "Brewing"}))
        writer, verifier = InMemorySheetWriter(), _Verifier("OK")
        _recover(conn, campaigns, writer, verifier)
        assert verifier.calls == 0 and not writer.rows
    finally:
        conn.close()


def test_a_reserved_test_domain_lead_is_never_reverified_or_exported(tmp_path):
    campaigns = _two_campaigns()
    conn = _db(tmp_path, campaigns)
    try:
        email = "zztest.verified@example-test-domain.invalid"
        repository.insert_lead(conn, _lead("l1", email=email, verified_email=email, email_verified_at=_stale(),
                                           **_ROUTABLE))
        writer, verifier = InMemorySheetWriter(), _Verifier("OK")
        _recover(conn, campaigns, writer, verifier)
        assert verifier.calls == 0 and not writer.rows
    finally:
        conn.close()


def test_an_aged_out_lead_whose_reverification_fails_is_not_exported(tmp_path):
    campaigns = _two_campaigns()
    conn = _db(tmp_path, campaigns)
    try:
        repository.insert_lead(conn, _lead("l1", status="unmatched", email_verified_at=_stale(), **_AGED))
        writer = InMemorySheetWriter()
        report = _recover(conn, campaigns, writer, _Verifier("BAD"))
        assert report["aged_out_reverified"] == {"invalid": 1} and not writer.rows
    finally:
        conn.close()


def test_rerouting_never_reopens_a_pair_that_was_already_exported(tmp_path):
    """Lead exported to camp-02 earlier, later ages out: recovery may add
    camp-03, but camp-02 must stay exported - no second row, no re-pick."""
    campaigns = _two_campaigns()
    conn = _db(tmp_path, campaigns)
    try:
        repository.insert_lead(conn, _lead("l1", **_AGED))
        _add(conn, "l1", "camp-02", "retained_for_future")
        writer = InMemorySheetWriter()
        assert _cycle(conn, campaigns, writer).exported == 1 and _sheet_rows(writer, "camp-02") == 1
        lead = repository.get_lead(conn, "l1")
        lead.email_verified_at = _stale()
        repository.update_lead(conn, lead)

        verifier = _Verifier("OK")
        _recover(conn, campaigns, writer, verifier)
        assert verifier.calls == 1
        # 2026-11-16 client rule: the newly added camp-03 match is rejected -
        # the lead was already exported to camp-02.
        assert _sheet_rows(writer, "camp-02") == 1 and _sheet_rows(writer, "camp-03") == 0
        assert repository.get_current_assignment(conn, "l1", "camp-02").assignment_status == "exported"
        assert repository.get_current_assignment(conn, "l1", "camp-03").assignment_status == "rejected"
        _recover(conn, campaigns, writer, verifier)  # re-run: nothing left, no call, no new row
        assert verifier.calls == 1 and _sheet_rows(writer, "camp-02") == 1 and _sheet_rows(writer, "camp-03") == 0
    finally:
        conn.close()


def test_passes_current_routing_rules_agrees_with_route_lead(tmp_path):
    from leadgen.campaigns.eligibility import compute_and_store_candidates
    from leadgen.campaigns.router import passes_current_routing_rules, route_lead

    campaigns = _two_campaigns()
    conn = _db(tmp_path, campaigns)
    try:
        for lead_id, industry in (("ok", "A"), ("no", "Brewing")):
            repository.insert_lead(conn, _lead(lead_id, status="normalized", **{**_ROUTABLE, "industry": industry}))
            lead = repository.get_lead(conn, lead_id)
            predicted = {c.campaign_id for c in campaigns if passes_current_routing_rules(lead, c, [])}
            lead = compute_and_store_candidates(conn, lead, campaigns)
            if lead.status != "unmatched":
                route_lead(conn, lead, {c.campaign_id: c for c in campaigns})
            actual = {a.campaign_id for a in repository.list_current_assignments(conn, lead_id)
                      if a.assignment_status == "assigned"}
            assert predicted == actual
        assert repository.list_current_assignments(conn, "ok")  # the positive case really was assigned
    finally:
        conn.close()
