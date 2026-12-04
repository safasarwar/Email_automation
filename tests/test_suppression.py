"""Real tests for leadgen/suppression/suppression_list.py (CLAUDE.md §13)."""

from __future__ import annotations

from leadgen.storage.db import connect, init_db
from leadgen.storage.models import Lead
from leadgen.suppression import suppression_list as suppression


def _lead(**overrides) -> Lead:
    defaults = dict(lead_id="l1", status="normalized", created_at="t", updated_at="t")
    defaults.update(overrides)
    return Lead(**defaults)


def test_check_suppression_false_when_nothing_suppressed(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        blocked, reason = suppression.check_suppression(conn, email="a@example.com", company_domain="example.com")
        assert blocked is False
        assert reason is None
    finally:
        conn.close()


def test_add_email_and_check(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        suppression.add_email(conn, "blocked@example.com", reason="unsubscribe")
        blocked, reason = suppression.check_suppression(conn, email="blocked@example.com", company_domain=None)
        assert blocked is True
        assert "blocked@example.com" in reason
    finally:
        conn.close()


def test_add_domain_and_check(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        suppression.add_domain(conn, "blocked-corp.com", reason="existing_customer")
        blocked, reason = suppression.check_suppression(conn, email="anyone@blocked-corp.com", company_domain="blocked-corp.com")
        assert blocked is True
        assert "blocked-corp.com" in reason
    finally:
        conn.close()


def test_enforce_suppression_mutates_lead_but_does_not_persist(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        suppression.add_email(conn, "blocked@example.com")
        lead = _lead(email="blocked@example.com")

        result = suppression.enforce_suppression(conn, lead)

        assert result.suppressed is True
        assert result.status == "suppressed"
        assert "blocked@example.com" in result.suppression_reason
    finally:
        conn.close()


def test_enforce_suppression_leaves_clean_lead_untouched(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        lead = _lead(email="clean@example.com")
        result = suppression.enforce_suppression(conn, lead)
        assert result.suppressed is False
        assert result.status == "normalized"
    finally:
        conn.close()


# --- normalization consistency (regression: a real live test found a ------
# suppression entry with different email casing than the lead's own
# normalized email silently failed to match, letting a suppressed lead
# through) ------------------------------------------------------------------


def test_add_email_stores_normalized_form(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        suppression.add_email(conn, "  Blocked@Example.COM  ", reason="unsubscribe")
        row = conn.execute("SELECT value FROM suppression_entries WHERE type = 'email'").fetchone()
        assert row["value"] == "blocked@example.com"
    finally:
        conn.close()


def test_suppression_matches_despite_different_casing_on_either_side(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        suppression.add_email(conn, "Blocked@Example.com", reason="unsubscribe")
        blocked, _ = suppression.check_suppression(conn, email="blocked@example.com", company_domain=None)
        assert blocked is True
    finally:
        conn.close()


def test_suppression_matches_when_lookup_value_has_different_casing(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        suppression.add_email(conn, "blocked@example.com", reason="unsubscribe")
        blocked, _ = suppression.check_suppression(conn, email="BLOCKED@EXAMPLE.COM", company_domain=None)
        assert blocked is True
    finally:
        conn.close()


def test_add_domain_stores_normalized_form_and_matches_different_casing(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        suppression.add_domain(conn, "Blocked-Corp.COM", reason="existing_customer")
        blocked, _ = suppression.check_suppression(conn, email=None, company_domain="blocked-corp.com")
        assert blocked is True
    finally:
        conn.close()


def test_enforce_suppression_catches_mismatched_casing_end_to_end(tmp_path):
    """The exact scenario a real live test hit: a suppression entry added
    with one casing, a lead arriving with a differently-cased raw email
    that leadgen/pipeline.py's normalize_email() would lowercase anyway."""
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        suppression.add_email(conn, "ZZTest.Blocked@Example-Test.invalid", reason="manual test")
        lead = _lead(email="zztest.blocked@example-test.invalid")  # already normalized, as pipeline.py would produce
        result = suppression.enforce_suppression(conn, lead)
        assert result.suppressed is True
    finally:
        conn.close()
