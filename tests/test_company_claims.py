"""2026-11-16 (client-authorized) global cross-campaign restriction and the
suppression hardening that came with it. Local SQLite only."""

from __future__ import annotations

import pytest

from leadgen.campaigns.company_claims import add_reviewed_exception, blocking_contact, company_key
from leadgen.export.google_sheets import InMemorySheetWriter, export_lead
from leadgen.storage import repository
from leadgen.storage.models import ExportRecord
from leadgen.suppression.suppression_list import add_domain, add_email, check_suppression
from tests.test_deficit_aware_campaign_selection import _db, _lead
from tests.test_export_recovery import _add, _pc, _two_campaigns


def _exported(conn, lead_id, campaign_id, status="exported"):
    repository.insert_export_record(conn, ExportRecord(
        export_id=f"x-{campaign_id}-{lead_id}", lead_id=lead_id, campaign_id=campaign_id,
        export_key=f"{campaign_id}:{lead_id}", status=status, attempt_count=1))


def _person(conn, lead_id, email, domain):
    lead = _lead(lead_id, email=email, verified_email=email, company_domain=domain)
    repository.insert_lead(conn, lead)
    return lead


@pytest.mark.parametrize("domain,email,expected", [
    ("Acme.com", "a@acme.com", "acme.com"),
    ("www.acme.com", None, "acme.com"),
    (None, "jo@acme.com", "acme.com"),
    ("gmail.com", "jo@gmail.com", None),       # free mail is never a company
    (None, "jo@yahoo.com", None),
    ("example.com", "a@example.com", None),    # reserved names
    ("shop.test", None, None),
    ("retained.example.com", "a@retained.example.com", None),  # subdomain of a reserved name
])
def test_company_key(domain, email, expected):
    assert company_key(domain, email) == expected


def test_a_company_contacted_by_one_campaign_is_blocked_for_every_other(tmp_path):
    campaigns = _two_campaigns()
    conn = _db(tmp_path, campaigns)
    try:
        _person(conn, "a", "buyer@acme.com", "acme.com")
        _exported(conn, "a", "camp-02")
        b = _person(conn, "b", "owner@acme.com", "acme.com")
        block = blocking_contact(conn, lead_id="b", email=b.email, company_domain=b.company_domain,
                                 campaign_id="camp-03")
        assert block is not None and block.campaign_id == "camp-02" and block.match == "same_company"
        # the SAME campaign may still reach another person at the company
        assert blocking_contact(conn, lead_id="b", email=b.email, company_domain=b.company_domain,
                                campaign_id="camp-02") is None
    finally:
        conn.close()


@pytest.mark.parametrize("status", ["exported", "export_pending", "export_failed"])
def test_any_export_record_that_may_have_reached_the_sheet_claims_the_company(tmp_path, status):
    conn = _db(tmp_path, _two_campaigns())
    try:
        _person(conn, "a", "buyer@acme.com", "acme.com")
        _exported(conn, "a", "camp-02", status=status)
        assert blocking_contact(conn, lead_id="a", email="buyer@acme.com", company_domain="acme.com",
                                campaign_id="camp-03").match == "same_lead"
    finally:
        conn.close()


def test_the_same_person_under_another_lead_id_is_blocked(tmp_path):
    conn = _db(tmp_path, _two_campaigns())
    try:
        _person(conn, "a", "jo@gmail.com", None)
        _exported(conn, "a", "camp-02")
        dup = _person(conn, "a2", "jo@gmail.com", None)
        assert blocking_contact(conn, lead_id="a2", email=dup.email, company_domain=None,
                                campaign_id="camp-03").match == "same_email"
        # a different gmail user is NOT the same company
        other = _person(conn, "z", "sam@gmail.com", None)
        assert blocking_contact(conn, lead_id="z", email=other.email, company_domain=None,
                                campaign_id="camp-03") is None
    finally:
        conn.close()


def test_unrelated_similar_domains_stay_distinct(tmp_path):
    conn = _db(tmp_path, _two_campaigns())
    try:
        _person(conn, "a", "buyer@acme.com", "acme.com")
        _exported(conn, "a", "camp-02")
        for lead_id, email, domain in (("b", "x@acme.co", "acme.co"), ("c", "x@notacme.com", "notacme.com"),
                                       ("d", "x@shop.acme.com", "shop.acme.com")):
            _person(conn, lead_id, email, domain)
            assert blocking_contact(conn, lead_id=lead_id, email=email, company_domain=domain,
                                    campaign_id="camp-03") is None, domain
    finally:
        conn.close()


def test_a_reviewed_exception_lifts_a_company_block_but_never_a_person_block(tmp_path):
    conn = _db(tmp_path, _two_campaigns())
    try:
        _person(conn, "a", "buyer@acme.com", "acme.com")
        _exported(conn, "a", "camp-02")
        _person(conn, "b", "owner@acme.com", "acme.com")
        with pytest.raises(ValueError):
            add_reviewed_exception(conn, company_domain="acme.com", campaign_id="camp-03", reason="", reviewed_by="x")
        add_reviewed_exception(conn, company_domain="www.ACME.com", campaign_id="camp-03",
                               reason="separate division, reviewed", reviewed_by="client")
        assert blocking_contact(conn, lead_id="b", email="owner@acme.com", company_domain="acme.com",
                                campaign_id="camp-03") is None
        assert blocking_contact(conn, lead_id="a", email="buyer@acme.com", company_domain="acme.com",
                                campaign_id="camp-03").match == "same_lead"
    finally:
        conn.close()


def test_the_exporter_blocks_a_company_already_contacted_elsewhere_and_keeps_history(tmp_path):
    campaigns = _two_campaigns()
    conn = _db(tmp_path, campaigns)
    try:
        _person(conn, "a", "buyer@acme.com", "acme.com")
        _exported(conn, "a", "camp-02")
        b = _person(conn, "b", "owner@acme.com", "acme.com")
        _add(conn, "b", "camp-03", "campaign_prepared")
        before = conn.execute("SELECT * FROM export_records ORDER BY export_id").fetchall()
        writer = InMemorySheetWriter()
        out = export_lead(conn, b, {c.campaign_id: c for c in campaigns}["camp-03"],
                          repository.get_current_assignment(conn, "b", "camp-03"), writer, _pc().retry)
        assert out.assignment_status == "export_blocked" and not writer.rows
        assert [tuple(r) for r in conn.execute("SELECT * FROM export_records ORDER BY export_id")] == \
            [tuple(r) for r in before]  # history untouched, nothing added
    finally:
        conn.close()


# --- suppression hardening ------------------------------------------------------------


def test_a_domain_opt_out_also_matches_the_email_domain(tmp_path):
    conn = _db(tmp_path, _two_campaigns())
    try:
        add_domain(conn, "BathingCulture.com", reason="reply: remove our domain", source="test")
        assert check_suppression(conn, email="tim@bathingculture.com", company_domain="other-label.com")[0]
        assert check_suppression(conn, email="x@bathingculture.com", company_domain=None)[0]
        assert not check_suppression(conn, email="x@bathingculture.co", company_domain=None)[0]
    finally:
        conn.close()


def test_adding_the_same_suppression_twice_keeps_one_entry_and_the_first_reason(tmp_path):
    conn = _db(tmp_path, _two_campaigns())
    try:
        add_email(conn, "A@Passionplanner.com", reason="first", source="s1")
        add_email(conn, "a@passionplanner.com", reason="second", source="s2")
        rows = conn.execute("SELECT value, reason FROM suppression_entries WHERE type='email'").fetchall()
        assert [tuple(r) for r in rows] == [("a@passionplanner.com", "first")]
    finally:
        conn.close()


def test_the_exporter_rechecks_the_suppression_list_even_if_the_lead_flag_is_stale(tmp_path):
    campaigns = _two_campaigns()
    conn = _db(tmp_path, campaigns)
    try:
        lead = _person(conn, "a", "kt@dosomething.org", "dosomething.org")
        _add(conn, "a", "camp-02", "campaign_prepared")
        add_domain(conn, "dosomething.org", reason="org-wide opt-out", source="test")
        assert lead.suppressed is not True  # the in-memory object knows nothing
        writer = InMemorySheetWriter()
        out = export_lead(conn, lead, {c.campaign_id: c for c in campaigns}["camp-02"],
                          repository.get_current_assignment(conn, "a", "camp-02"), writer, _pc().retry)
        assert out.assignment_status == "export_blocked" and not writer.rows
    finally:
        conn.close()
