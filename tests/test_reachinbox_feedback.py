"""2026-11-16 ReachInbox -> internal suppression feedback sync. No network."""

from __future__ import annotations

import pytest

from leadgen.storage import repository
from leadgen.suppression.reachinbox_feedback import (
    POLICY, FeedbackEvent, ReachInboxReadOnlyClient, apply_events, parse_blocklist_export,
)
from leadgen.suppression.suppression_list import check_suppression
from tests.test_deficit_aware_campaign_selection import _db, _lead
from tests.test_export_recovery import _two_campaigns

COPIED_TABLE = """dmuller@jklintl.com Email Bounced Nov 09, 2026, 11:57 PM
jeffb@coronacigar.com Email Bounced Sep 29, 2026, 06:19 PM
jeffb@coronacigar.com Email Bounced Sep 29, 2026, 06:19 PM
angelia@passionplanner.com Manually Added Nov 16, 2026, 07:02 PM
bathingculture.com
not a row at all
"""


def test_parses_a_copied_blocklist_table_and_collapses_duplicates():
    events = parse_blocklist_export(COPIED_TABLE)
    assert {(e.event_type, e.value, e.raw_status) for e in events} == {
        ("blocklist_email", "dmuller@jklintl.com", "Email Bounced"),
        ("blocklist_email", "jeffb@coronacigar.com", "Email Bounced"),
        ("blocklist_email", "angelia@passionplanner.com", "Manually Added"),
        ("blocklist_domain", "bathingculture.com", None),
    }


def test_parses_the_csv_export():
    events = parse_blocklist_export("Email,Reason,Date\nA@B.com,Email Bounced,2026-11-09\n,,\n")
    assert [(e.value, e.raw_status) for e in events] == [("a@b.com", "Email Bounced")]


def test_policy_never_suppresses_an_unconfirmed_bounce():
    assert POLICY == {"blocklist_email": "suppress_email", "blocklist_domain": "suppress_domain",
                      "lead_unsubscribed": "suppress_email", "lead_bounced": "record_only"}


def test_apply_is_idempotent_suppresses_and_marks_leads(tmp_path):
    conn = _db(tmp_path, _two_campaigns())
    try:
        repository.insert_lead(conn, _lead("x", email="dmuller@jklintl.com", company_domain="jklintl.com"))
        repository.insert_lead(conn, _lead("y", email="tim@bathingculture.com", company_domain="bathingculture.com"))
        events = parse_blocklist_export(COPIED_TABLE)
        dry = apply_events(conn, events, apply=False)
        assert dry.new_events == 4 and not conn.execute("SELECT 1 FROM reachinbox_sync_events").fetchone()
        first = apply_events(conn, events, apply=True)
        assert (first.suppressed_emails, first.suppressed_domains, first.leads_marked_suppressed) == (3, 1, 2)
        assert repository.get_lead(conn, "x").suppressed and repository.get_lead(conn, "y").suppressed
        assert check_suppression(conn, email="anyone@bathingculture.com", company_domain=None)[0]
        again = apply_events(conn, events, apply=True)
        assert again.new_events == 0 and again.already_recorded == 4
        assert conn.execute("SELECT count(*) FROM suppression_entries").fetchone()[0] == 4
    finally:
        conn.close()


def test_an_unconfirmed_bounce_is_recorded_but_not_suppressed(tmp_path):
    conn = _db(tmp_path, _two_campaigns())
    try:
        res = apply_events(conn, [FeedbackEvent("lead_bounced", "soft@shop.com", "bounced", "145691")], apply=True)
        assert res.recorded_only == 1
        assert not check_suppression(conn, email="soft@shop.com", company_domain=None)[0]
        assert conn.execute("SELECT action FROM reachinbox_sync_events").fetchone()[0] == "bounce_unconfirmed"
    finally:
        conn.close()


def test_the_api_client_refuses_anything_but_read_endpoints():
    calls = []
    client = ReachInboxReadOnlyClient("k", transport=lambda m, p, **kw: calls.append((m, p)) or {"data": {"rows": []}})
    for method, path in (("POST", "/api/v1/onebox/send/json"), ("POST", "/api/v1/campaigns/pause"),
                         ("POST", "/api/v1/blocklist/add"), ("DELETE", "/api/v1/account/x")):
        with pytest.raises(PermissionError):
            client._call(method, path)
    assert calls == []
    assert client.blocklist_events() == []
    assert calls == [("GET", "/api/v1/blocklist/email"), ("GET", "/api/v1/blocklist/domain")]


def test_the_api_client_needs_a_key():
    with pytest.raises(ValueError):
        ReachInboxReadOnlyClient("")
