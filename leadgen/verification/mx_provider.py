# Mail-host provider classifier — 2026-09-14 bounce-investigation follow-up.
#
# BACKGROUND: a real bounce investigation this session (3 confirmed bounced
# addresses, cross-checked via live MX lookups) found EmailAwesome-verified
# exports skew heavily toward Google Workspace (68%) and Microsoft 365
# (16%) hosted domains — both accept the SMTP RCPT TO handshake for ANY
# local-part on a hosted domain as anti-enumeration behavior, making a
# single real-time verifier's "VALID" verdict on these domains functionally
# indistinguishable from a catch-all false positive. With Hunter and
# Abstract both genuinely exhausted for real traffic, EmailAwesome is
# currently the sole opinion behind most exports, so this risk pattern is
# common, not rare.
#
# USER'S EXPLICIT DECISION (2026-09-14, via AskUserQuestion): "Keep
# exporting, but flag it for visibility" — NO change to the export gate or
# verification outcome. This module exists ONLY to classify a domain's mail
# host so leadgen/verification/chained_verification.py can attach a purely
# additive, non-gating trace tag to a lead's verification evidence — so a
# later bounce report can immediately show "this was a single-source
# verification against a structurally-unconfirmable host", without
# re-auditing anything already exported.
#
# Zero-cost (CLAUDE.md §12B): DNS MX resolution is a local protocol lookup,
# not a paid external API — same category as the pre-existing (but never
# wired) MxResolver in leadgen/verification/local_fallback_verify.py. This
# is a SEPARATE, purpose-built protocol/resolver (not a reuse of MxResolver)
# because provider classification needs the actual MX exchange hostnames,
# not just a bool "does an MX record exist".

from __future__ import annotations

from typing import Protocol

# Matched as a case-insensitive suffix against each resolved MX exchange
# hostname (e.g. "aspmx.l.google.com", "alt1.aspmx.l.google.com" for Google
# Workspace; "*.mail.protection.outlook.com" for Microsoft 365/Exchange
# Online) — deliberately small and explicit (CLAUDE.md §32: never invent/
# guess business logic); an unrecognized host simply classifies as "other".
_GOOGLE_WORKSPACE_MX_SUFFIXES = ("google.com", "googlemail.com")
_MICROSOFT_365_MX_SUFFIXES = ("outlook.com", "protection.outlook.com")


class MxHostLookup(Protocol):
    def resolve_mx_hosts(self, domain: str) -> list[str] | None:
        """Returns the resolved MX exchange hostnames (lowercase, no
        trailing dot), or an empty list if the domain genuinely has no MX
        records, or None if the lookup itself could not be completed
        (network error, timeout, resolver unavailable). None must never be
        treated as "no MX records" — those are different facts."""
        ...


class DnsPythonMxHostLookup:
    """The one real implementation — makes an actual DNS query via
    dnspython (requirements.txt). Never imported by tests (same convention
    as leadgen/sourcing/hunter_client.py's RequestsHttpTransport /
    leadgen/verification/abstract_api_verify.py's RequestsHttpTransport)."""

    def __init__(self, timeout_seconds: float = 5.0):
        self.timeout_seconds = timeout_seconds

    def resolve_mx_hosts(self, domain: str) -> list[str] | None:
        import dns.exception
        import dns.resolver

        try:
            answer = dns.resolver.resolve(domain, "MX", lifetime=self.timeout_seconds)
        except dns.resolver.NoAnswer:
            return []
        except dns.resolver.NXDOMAIN:
            return []
        except dns.exception.DNSException:
            return None
        return [str(rdata.exchange).rstrip(".").lower() for rdata in answer]


def classify_mx_provider(mx_hosts: list[str] | None) -> str | None:
    """Returns "google_workspace" / "microsoft_365" / "other" / None.
    None ONLY means the lookup itself was unavailable/failed (mx_hosts is
    None) — an empty list (domain has no MX records) or a list of
    unrecognized hosts both classify as "other", a definite (if generic)
    fact, not a missing one."""
    if mx_hosts is None:
        return None
    for host in mx_hosts:
        host_lower = host.lower()
        if any(host_lower == suffix or host_lower.endswith("." + suffix) for suffix in _GOOGLE_WORKSPACE_MX_SUFFIXES):
            return "google_workspace"
    for host in mx_hosts:
        host_lower = host.lower()
        if any(host_lower == suffix or host_lower.endswith("." + suffix) for suffix in _MICROSOFT_365_MX_SUFFIXES):
            return "microsoft_365"
    return "other"
