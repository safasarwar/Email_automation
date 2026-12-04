# Local conservative verification fallback (2026-09-09, policy re-evaluated
# 2026-09-11) — the FIFTH and final step of the confirmed verification chain
# (this task's §8/§9), used only after every configured real provider
# (Hunter inline, Hunter standalone, Abstract, MailVeri) has been tried/
# unavailable/non-verified.
#
# ============================================================================
# POLICY DETERMINATION (2026-09-11): local checks CANNOT pass the export
# gate. This is not an assumption — it is CLAUDE.md §12A's own explicit,
# textual rule:
#
#   "Do NOT claim an email is verified solely because syntax is valid, the
#   domain exists, the domain has MX records, ... or an SMTP connection
#   succeeded without sufficient evidence of mailbox validity."
#
# Every check this module can perform without a real provider — syntax,
# domain structure, MX presence, disposable-domain/role-account membership —
# is named explicitly in that sentence (or is strictly weaker than what it
# names) as INSUFFICIENT for `verified`. Wrapping the same evidence in a
# differently-named internal status (e.g. a hypothetical `LOCAL_VERIFIED`)
# that is then allowed through the SAME export gate would not change the
# underlying evidence — it would just relabel exactly the outcome CLAUDE.md
# §12A forbids, and would directly undermine the "sending-domain reputation
# protection" the hard gate exists for ("a smaller list of genuinely
# verified emails is preferable to a larger list containing risky or
# unknown emails"). Real SMTP-level mailbox verification IS listed by
# CLAUDE.md as an acceptable stronger method ("SMTP-level checks only when
# technically appropriate and permitted") — but that means actually
# connecting to the target mail server and probing RCPT TO, a materially
# different (and materially riskier: outbound connections to arbitrary
# third-party mail servers can trigger anti-abuse blocking, and "technically
# appropriate and permitted" needs its own separate review) capability that
# is NOT implemented here and is out of scope for this task's "smallest
# coherent change" / "do not introduce exploratory providers" instructions.
#
# CONCLUSION: this module remains a QUALITY/REJECT filter only. It can
# confidently say an address is definitely bad (never `verified`, per the
# LOCAL_CHECK_STATUS_MAPPING below, which has no "verified" target at all)
# but never confidently say one is good. Fail-closed is preserved: when
# nothing else could establish real mailbox-level verification, the lead
# stays non-exportable — clearly reported as such (verify_email() records
# the local check's specific reason), never silently dropped, never
# guessed into `verified`.
# ============================================================================
#
# 2026-10-09 ADDENDUM (explicit, scoped amendment to the POLICY DETERMINATION
# above - not a reversal of its reasoning): the client, after being shown
# this exact analysis, made an explicit, informed, human decision to accept
# local-evidence export as a SEPARATE, opt-in, default-DISABLED, reversible
# pilot policy (config/pipeline.yaml allow_local_evidence_export - see
# leadgen/export/final_validation.py). This module itself is UNCHANGED in
# what it claims: local_conservative_check() still never returns "verified"
# and LOCAL_CHECK_STATUS_MAPPING still has no "verified" target anywhere
# (see test_no_mapping_target_is_ever_verified_including_new_statuses). The
# decision of whether locally_plausible evidence may ALSO pass the export
# gate lives entirely in final_validation.py, gated by an explicit config
# flag the client controls — never inferred, never defaulted on, never set
# by this module or by email_verify.py.
#
# Checks implemented, all zero-cost/zero-new-dependency/deterministic:
#   1. Email syntax (regex) — deterministic, always available.
#   2. Disposable-domain membership — a small, explicit, checked-in list of
#      well-known disposable/temporary-email domains (2026-09-11 addition).
#      A genuinely useful, deterministic REJECT signal: an address at one of
#      these domains is categorically unsuitable for a B2B campaign,
#      independent of whether it's currently receiving mail.
#   3. Role-account local-part detection — a small, explicit list of common
#      role-based prefixes (2026-09-11 addition), e.g. info@/admin@/
#      support@. Also a deterministic REJECT signal, not a positive one —
#      CLAUDE.md's own "irrelevant roles" precedent (§4) already treats
#      role-shaped identifiers as lower-quality/excluded, same reasoning
#      applied here to the mailbox itself.
#   4. MX presence — OPTIONAL, injected `mx_resolver` (Protocol-style, same
#      pattern as leadgen/sourcing/scraping.py's Fetcher). This module makes
#      NO real DNS call and adds NO new dependency (dnspython is not in
#      requirements.txt) — when no resolver is supplied (the default,
#      including every current real wiring — none exists yet), the MX check
#      is simply skipped. A real MX-checking resolver may be injected later
#      as a deliberate, separate decision, exactly like every other real
#      provider in this project. Confirmed absence of an MX record IS
#      treated as a deterministic reject (no mail server -> definitely
#      cannot deliver); confirmed PRESENCE of one is still not treated as
#      positive evidence (see policy determination above).
#
# None of the above ever produces "verified" — see LOCAL_CHECK_STATUS_MAPPING.
#
# ============================================================================
# 2026-10-09 "functional local verifier" extension (real production need:
# Hunter/Abstract/EmailAwesome all exhausted/erroring at once - see
# verification_mode: local_only, config/pipeline.yaml). The MxResolver
# Protocol below was always real-MX-aware in DESIGN (see its 2026-09-09
# docstring) but had NO real implementation wired into any production run -
# every real run reached this step with mx_resolver=None, so the MX branch
# below was dead code in practice. This task adds the first real
# implementation (DnsPythonMxResolver, via dnspython - already a project
# dependency, requirements.txt, added earlier for leadgen/verification/
# mx_provider.py's separate mx_host_lookup) and DISTINGUISHES four outcomes
# that were previously all collapsed into the same "inconclusive" string:
#   - MX confirmed present      -> "locally_plausible" (NEW)
#   - MX confirmed absent       -> "no_mx_record" (unchanged - already invalid)
#   - DNS lookup timed out      -> "inconclusive_dns_timeout" (NEW)
#   - resolver/DNS unavailable  -> "inconclusive_resolver_unavailable" (NEW)
#   - no resolver configured    -> "inconclusive" (unchanged default)
#
# CRITICAL: "locally_plausible" is NOT a weaker spelling of "verified". It
# still maps to VerificationStatus.UNKNOWN in LOCAL_CHECK_STATUS_MAPPING
# below, same as plain "inconclusive" always did - CLAUDE.md §12A names "the
# domain has MX records" EXPLICITLY, BY NAME, as insufficient evidence for
# `verified`. The only thing this change adds is a MORE SPECIFIC, more
# honest DIAGNOSTIC label (persisted via the existing email_verification_
# reason / email_verification_chain fields - no new Lead/DB field needed)
# so a human/report can tell "we have real positive local signal, just not
# provider-grade confirmation" apart from "we have no idea at all" - it
# changes NOTHING about what can pass the export gate.
# ============================================================================

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Protocol

# Deliberately conservative — rejects only structurally impossible
# addresses (no @, no domain, no local part). Does not attempt to validate
# every RFC 5322 edge case; leadgen/normalization/normalize.py already
# normalizes/cleans the email long before this stage runs, so a lead
# reaching verification should already be well-formed in the common case.
_EMAIL_SYNTAX_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

# Small, explicit, checked-in list — deliberately NOT exhaustive (CLAUDE.md
# §32: "never invent business logic" — an unrecognized disposable domain
# simply isn't caught here, never guessed at). Well-known, widely
# documented temporary/disposable email services. Matched case-insensitively
# against the full domain (not a substring match, to avoid false positives
# like "notmailinator.com").
_DISPOSABLE_DOMAINS = frozenset({
    "mailinator.com", "10minutemail.com", "guerrillamail.com", "yopmail.com",
    "tempmail.com", "temp-mail.org", "throwawaymail.com", "trashmail.com",
    "getnada.com", "sharklasers.com", "dispostable.com", "maildrop.cc",
})

# Common role-based local-parts (matched exactly, case-insensitive, against
# the portion before "@") — the same category of generic address CLAUDE.md
# §4's "irrelevant roles" exclusion already treats as unlikely to reach a
# specific decision-maker. A conservative, explicit list, not a substring
# match (avoids false positives like "information@" containing "info").
_ROLE_ACCOUNT_LOCAL_PARTS = frozenset({
    "info", "admin", "support", "sales", "contact", "hello", "help",
    "webmaster", "postmaster", "noreply", "no-reply", "office", "team",
    "billing", "abuse", "security",
})


@dataclass(frozen=True)
class MxLookupResult:
    """has_mx: True (MX record(s) confirmed present) / False (confirmed
    absent - NXDOMAIN or a real NOERROR/no-MX-type answer) / None (the
    lookup itself could not be completed - timeout, resolver unavailable,
    or any other DNS-level failure). `reason` is always set and names
    exactly which case applies - never collapsed into a bare True/False/
    None the way the original, never-really-used Protocol was, so a
    TIMEOUT and a CONFIRMED-ABSENT MX can be told apart in the persisted
    diagnostic (CLAUDE.md §7: no silent failures - every outcome has an
    explicit, specific reason)."""

    has_mx: bool | None
    reason: str  # "mx_found" | "no_mx_records" | "domain_not_found" | "dns_timeout" | "resolver_unavailable"


class MxResolver(Protocol):
    def check(self, domain: str) -> MxLookupResult:
        """Returns a result distinguishing confirmed-present, confirmed-
        absent, and genuinely-undetermined (with why) - see MxLookupResult.
        A genuinely-undetermined result must never be treated as either a
        positive or negative result by the caller."""
        ...


class DnsPythonMxResolver:
    """The one real implementation — makes an actual DNS MX query via
    dnspython (requirements.txt; already a project dependency, added for
    leadgen/verification/mx_provider.py's separate mx_host_lookup). Never
    imported by tests (same convention as every other real transport in
    this project, e.g. leadgen/sourcing/hunter_client.py's
    RequestsHttpTransport). Deliberately a SEPARATE class from mx_provider.py
    's DnsPythonMxHostLookup - that one resolves actual MX exchange
    hostnames for provider classification (a different, purely-additive
    concern); this one only needs a present/absent/undetermined verdict for
    the REJECT-signal local check."""

    def __init__(self, timeout_seconds: float = 5.0):
        self.timeout_seconds = timeout_seconds

    def check(self, domain: str) -> MxLookupResult:
        import dns.exception
        import dns.resolver

        try:
            answer = dns.resolver.resolve(domain, "MX", lifetime=self.timeout_seconds)
        except dns.resolver.NXDOMAIN:
            return MxLookupResult(has_mx=False, reason="domain_not_found")
        except dns.resolver.NoAnswer:
            return MxLookupResult(has_mx=False, reason="no_mx_records")
        except dns.exception.Timeout:
            return MxLookupResult(has_mx=None, reason="dns_timeout")
        except dns.exception.DNSException:
            # Any other DNS-level failure (e.g. SERVFAIL, no resolver
            # reachable) - genuinely undetermined, never guessed either way.
            return MxLookupResult(has_mx=None, reason="resolver_unavailable")
        if not list(answer):
            return MxLookupResult(has_mx=False, reason="no_mx_records")
        return MxLookupResult(has_mx=True, reason="mx_found")


class CachingMxResolver:
    """Wraps another MxResolver with a small in-memory, per-instance cache
    keyed by domain — avoids a redundant real DNS call for the same domain
    seen more than once in the same run (e.g. several contacts discovered
    at the same company). Deliberately NOT persisted across runs/processes
    and carries no TTL of its own - this is a same-run efficiency cache
    only, completely separate from the Lead-level verification-result TTL
    policy (CLAUDE.md §31/§12A), which already governs whether a STORED
    verification result may be reused across runs."""

    def __init__(self, resolver: MxResolver):
        self._resolver = resolver
        self._cache: dict[str, MxLookupResult] = {}

    def check(self, domain: str) -> MxLookupResult:
        if domain not in self._cache:
            self._cache[domain] = self._resolver.check(domain)
        return self._cache[domain]


# Explicit, tested mapping into leadgen.verification.status.VerificationStatus
# values — CLAUDE.md §12A: never inferred implicitly. Note there is
# deliberately NO "verified" target anywhere in this mapping — see the
# policy determination in this module's header comment.
LOCAL_CHECK_STATUS_MAPPING = {
    "syntax_invalid": "invalid",
    "no_mx_record": "invalid",
    "disposable_domain": "disposable",
    "role_account": "role_based",
    # 2026-10-09: confirmed-present MX is still never "verified" (CLAUDE.md
    # §12A names MX records BY NAME as insufficient) - but it IS a more
    # specific, more honest fact than a bare "we don't know" - both targets
    # below stay "unknown" for gate purposes; only the raw_status string
    # (persisted in email_verification_reason / email_verification_chain)
    # distinguishes them.
    "locally_plausible": "unknown",  # syntax ok, not disposable/role, MX CONFIRMED present
    "inconclusive": "unknown",  # no resolver configured - unchanged default path
    "inconclusive_dns_timeout": "unknown",  # resolver configured, but this lookup timed out
    "inconclusive_resolver_unavailable": "unknown",  # resolver configured, DNS itself unreachable/failed
}


def _domain_of(email: str) -> str:
    return email.rsplit("@", 1)[-1].strip().lower()


def _local_part_of(email: str) -> str:
    return email.split("@", 1)[0].strip().lower()


def local_conservative_check(email: str, *, mx_resolver: MxResolver | None = None) -> str:
    """Returns one of LOCAL_CHECK_STATUS_MAPPING's raw keys — never
    "valid"/"verified" (see module header comment's policy determination).
    Checked in order: syntax -> disposable domain -> role account -> MX
    presence (only if mx_resolver is injected) -> inconclusive. The first
    deterministic, genuinely reject-worthy fact found wins.

    If none apply and a resolver confirms MX records are present, the
    result is "locally_plausible" (2026-10-09) - still never mailbox-level
    deliverability evidence (see LOCAL_CHECK_STATUS_MAPPING - it maps to
    `unknown`, same as every inconclusive outcome), just a more specific,
    more honest label than a bare "we don't know" when real positive local
    signal exists. A resolver that could not determine an answer reports
    WHY (dns_timeout vs resolver_unavailable) rather than being silently
    folded into one generic bucket (CLAUDE.md §7). No resolver configured
    at all keeps the original, unchanged "inconclusive" result."""
    if not email or not _EMAIL_SYNTAX_RE.match(email):
        return "syntax_invalid"

    domain = _domain_of(email)
    if domain in _DISPOSABLE_DOMAINS:
        return "disposable_domain"

    if _local_part_of(email) in _ROLE_ACCOUNT_LOCAL_PARTS:
        return "role_account"

    if mx_resolver is not None:
        mx_result = mx_resolver.check(domain)
        if mx_result.has_mx is False:
            return "no_mx_record"
        if mx_result.has_mx is True:
            # Confirmed-present MX is real, specific, positive LOCAL
            # signal - still not mailbox-level evidence (CLAUDE.md §12A
            # names MX records by name as insufficient for `verified`),
            # but materially more informative than a bare "inconclusive".
            return "locally_plausible"
        # has_mx is None - genuinely undetermined; preserve WHY rather than
        # collapsing timeout and "resolver unreachable" into one bucket.
        if mx_result.reason == "dns_timeout":
            return "inconclusive_dns_timeout"
        return "inconclusive_resolver_unavailable"

    return "inconclusive"


# 2026-10-09 "opt-in local-evidence export policy" support. Deliberately
# reads ONLY the structured email_verification_chain log (a list of dicts
# with explicit "provider"/"raw_status" keys) - never a free-text reason
# string, never re-derived from a fresh DNS lookup at export/read time. The
# ONLY value this ever returns (besides None) is the literal string
# "locally_plausible" - every other local outcome (invalid, disposable,
# role_based, any inconclusive_* variant) or the absence of a
# local_conservative_check entry at all returns None, by design: this
# function's entire job is answering one narrow question - "did the most
# recent verification chain run confirm all of syntax + non-disposable +
# non-role-based + MX-present?" - nothing broader.
def local_evidence_level_from_chain_detail(chain_detail: list[dict] | None) -> str | None:
    if not chain_detail:
        return None
    for entry in chain_detail:
        if isinstance(entry, dict) and entry.get("provider") == "local_conservative_check":
            return entry.get("raw_status") if entry.get("raw_status") == "locally_plausible" else None
    return None
