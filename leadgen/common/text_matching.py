# Shared word-boundary, case-insensitive keyword matching — extracted here
# because it's needed identically by leadgen/scoring/icp.py (title-tier
# scoring, exclusion contains_any) and leadgen/sourcing/contact_discovery.py
# (ranking scraped contacts against the same confirmed title hierarchy).
#
# Word-boundary, not naive substring: a naive `"it" in text.lower()` check
# would false-match "IT" inside "Digital", a real risk given short
# acronyms like "IT"/"HR" appear in the confirmed title/exclusion lists.
#
# "President" needs one further guard beyond word-boundary matching: a real
# production run surfaced "Senior Vice President of Public Relations"
# scoring as an approved executive purely because "President" appears as
# its own whole word inside "Vice President" — word-boundary matching alone
# doesn't catch this, since "President" genuinely IS a standalone word
# there. But "Vice President" (at any seniority - Senior/Executive/
# Assistant/Group Vice President) is a functionally different, subordinate
# title from the approved C-suite "President" role (CLAUDE.md's confirmed
# rule: "Relevance determines eligibility. Seniority determines priority
# only after the role is relevant" — a Vice President has no confirmed
# relevant function attached merely by carrying that title). So the bare
# "President" keyword specifically excludes any match immediately preceded
# by the word "Vice" — every other keyword is unaffected by this guard.
#
# 2026-09-02 addition — wording/synonym coverage: a genuinely relevant lead
# must not be rejected solely because Hunter/LinkedIn/company data spells
# an already-approved role differently than config/campaigns.yaml does
# (e.g. Hunter returning "Chief Executive Officer" when the config only
# lists the abbreviation "CEO" — the real Hail & Cotton case). This is a
# normalization/synonym task, not a targeting change: config/campaigns.yaml
# stays the sole authoritative list of APPROVED roles; this module only
# widens how a single approved keyword is recognized in free-text wording.
# Two narrow additions, both applied uniformly to every keyword (not just
# the two called out below), so nothing here special-cases one campaign or
# duplicates a second hierarchy:
#
#   1. Punctuation/whitespace normalization — hyphens, commas, and periods
#      are collapsed to plain spaces (then whitespace is collapsed) before
#      matching, so "Co-Founder" (config) and "Co Founder" (a provider's
#      formatting) are recognized as the same phrase. Word-boundary
#      matching already tolerates most punctuation on its own (it isn't a
#      word character), but a literal hyphen INSIDE a multi-word keyword
#      pattern only matches a literal hyphen in the text — normalizing
#      both sides to spaces is what actually makes hyphen/space variants
#      equivalent.
#   2. A small, explicit abbreviation<->full-form equivalence list for the
#      two approved executive titles most commonly spelled out in full by
#      real data sources: CEO <-> Chief Executive Officer, COO <-> Chief
#      Operating Officer. This is NOT generic seniority/fuzzy matching —
#      it only recognizes alternate wordings of roles already on the
#      confirmed list, exactly like the guard above only ever narrows.

from __future__ import annotations

import re


def _normalize(text: str) -> str:
    """Collapses hyphens/commas/periods to spaces and squashes whitespace,
    so formatting differences (hyphen vs space, trailing punctuation, extra
    whitespace) never block an otherwise-equal match. Applied identically
    to both the keyword and the candidate text before comparison."""
    text = text.replace("-", " ")
    text = re.sub(r"[,.]", " ", text)
    return re.sub(r"\s+", " ", text).strip()


# Confirmed abbreviation<->full-form equivalents for already-approved
# executive titles. Narrow and explicit by design — adding an entry here
# recognizes a different SPELLING of a role already in
# config/campaigns.yaml, it never adds a new role to the confirmed ICP.
_TITLE_EQUIVALENTS: tuple[frozenset[str], ...] = (
    frozenset({"ceo", "chief executive officer"}),
    frozenset({"coo", "chief operating officer"}),
)


def _variants(keyword: str) -> list[str]:
    """The normalized form(s) of `keyword` to search for: just itself,
    unless it belongs to a confirmed equivalence class, in which case every
    member of that class is tried."""
    normalized = _normalize(keyword).lower()
    for group in _TITLE_EQUIVALENTS:
        if normalized in group:
            return list(group)
    return [normalized]


def keyword_matches(keyword: str, text: str) -> bool:
    normalized_text = _normalize(text)
    for variant in _variants(keyword):
        pattern = r"\b" + re.escape(variant) + r"\b"
        for match in re.finditer(pattern, normalized_text, flags=re.IGNORECASE):
            if variant == "president":
                preceding = normalized_text[: match.start()].rstrip().lower()
                if preceding.endswith("vice"):
                    continue  # "Vice President" (at any seniority) - not the approved C-suite role
            return True
    return False


def any_keyword_matches(keywords: list[str], text: str) -> bool:
    return any(keyword_matches(k, text) for k in keywords)


# 2026-10-28 business-evidence matching - used ONLY by the router's
# company name/domain corroboration gate (leadgen/campaigns/router.py
# _has_insufficient_industry_evidence), never for titles or exclusions.
# Real false rejections it fixes: "renegade candles" / "diamondcandles.com" /
# "candlescience" were rejected for the candle campaign because whole-word
# "candle" does not match "candles", nor a word run together in a domain.
# Deliberately narrow:
#   * a term (or its last word) may take a plural "s"/"es";
#   * a run-together word matches when it ENDS with the term (or its plural)
#     - "diamondcandles", "lehsoap", "rvavapes" - or STARTS with the PLURAL
#     - "candlescience"; never merely starts with the singular, so
#     "candlewood" (a hotel chain) or "candlelight" never match "candle";
#   * run-together matching needs a term of at least 5 letters, and at
#     least 2 letters left over - "evapor" (evaporative coolers) is not
#     "vapor", while "rvavapes" / "jrcigars" still match.
_EVIDENCE_COMPOUND_MIN_LETTERS = 5
_EVIDENCE_COMPOUND_MIN_REMAINDER = 2


def evidence_term_matches(term: str, text: str) -> bool:
    words = re.findall(r"[a-z0-9]+", _normalize(term).lower())
    if not words:
        return False
    tokens = re.findall(r"[a-z0-9]+", _normalize(text).lower())
    phrase = r"\b" + r"\s+".join(re.escape(w) for w in words) + r"(?:s|es)?\b"
    if re.search(phrase, " ".join(tokens)):
        return True
    joined = "".join(words)
    if len(joined) < _EVIDENCE_COMPOUND_MIN_LETTERS:
        return False
    plurals = (joined + "s", joined + "es")
    for token in tokens:
        for form in (joined, *plurals):
            if len(token) - len(form) < _EVIDENCE_COMPOUND_MIN_REMAINDER:
                continue
            if token.endswith(form) or (form != joined and token.startswith(form)):
                return True
    return False


def any_evidence_term_matches(terms: list[str], text: str) -> bool:
    return any(evidence_term_matches(t, text) for t in terms)
