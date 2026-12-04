"""Real, offline tests for leadgen/verification/mx_provider.py's
classify_mx_provider() — the pure classification function behind the
2026-09-14 bounce-investigation "flag it for visibility" feature. No real
DNS call anywhere in this file; DnsPythonMxHostLookup (the one real
implementation) is never imported by tests, same convention as every other
real transport in this project (e.g. leadgen/sourcing/hunter_client.py's
RequestsHttpTransport)."""

from __future__ import annotations

from leadgen.verification.mx_provider import classify_mx_provider


def test_google_workspace_mx_host_is_classified():
    assert classify_mx_provider(["aspmx.l.google.com"]) == "google_workspace"


def test_google_workspace_alt_mx_host_is_classified():
    assert classify_mx_provider(["alt1.aspmx.l.google.com", "alt2.aspmx.l.google.com"]) == "google_workspace"


def test_googlemail_suffix_is_also_google_workspace():
    assert classify_mx_provider(["gmr-smtp-in.l.googlemail.com"]) == "google_workspace"


def test_microsoft_365_mx_host_is_classified():
    assert classify_mx_provider(["contoso-com.mail.protection.outlook.com"]) == "microsoft_365"


def test_unrecognized_mx_host_is_other():
    assert classify_mx_provider(["mail.example-hosting.net"]) == "other"


def test_empty_mx_list_is_other_not_none():
    """An empty list means the lookup succeeded and found no MX records -
    a definite fact, distinct from a failed lookup (None)."""
    assert classify_mx_provider([]) == "other"


def test_none_mx_hosts_means_lookup_failed_and_is_never_classified():
    """None must never be silently treated as 'other' - it means the
    lookup itself could not be completed, a materially different fact from
    'we looked and found nothing worth flagging'."""
    assert classify_mx_provider(None) is None


def test_matching_is_case_insensitive():
    assert classify_mx_provider(["ASPMX.L.GOOGLE.COM"]) == "google_workspace"


def test_a_domain_that_merely_contains_google_as_a_substring_is_not_matched():
    """Suffix matching, not substring matching - avoids a false positive
    like 'notgoogle.com' or 'google.com.evil.net'."""
    assert classify_mx_provider(["mail.notgoogle.com"]) == "other"
    assert classify_mx_provider(["mail.google.com.evil.net"]) == "other"


def test_google_wins_when_checked_before_a_non_matching_second_host():
    assert classify_mx_provider(["aspmx.l.google.com", "backup.example.net"]) == "google_workspace"


def test_microsoft_365_wins_when_it_is_the_second_host():
    assert classify_mx_provider(["backup.example.net", "contoso-com.mail.protection.outlook.com"]) == "microsoft_365"
