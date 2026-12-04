"""Real tests for leadgen/common/text_matching.py — word-boundary keyword
matching shared by ICP scoring (leadgen/scoring/icp.py) and contact ranking
(leadgen/sourcing/contact_discovery.py).
"""

from __future__ import annotations

from leadgen.common.text_matching import any_keyword_matches, keyword_matches


def test_word_boundary_avoids_substring_false_positive():
    assert keyword_matches("IT", "Digital Marketing Director") is False
    assert keyword_matches("IT", "IT Manager") is True


# --- "President" vs "Vice President" (real production bug regression) -----


def test_bare_president_matches():
    assert keyword_matches("President", "President") is True
    assert keyword_matches("President", "Co-President") is True
    assert keyword_matches("President", "President & CEO") is True


def test_vice_president_does_not_match_bare_president_keyword():
    """A real production run scored 'Senior Vice President of Public
    Relations' as an approved executive purely because 'President' is a
    standalone word inside 'Vice President' - word-boundary matching alone
    does not catch this, since it IS a real whole-word occurrence. Vice
    President (at any seniority) is a functionally different, subordinate
    title from the approved C-suite President role."""
    assert keyword_matches("President", "Vice President") is False
    assert keyword_matches("President", "Vice President of Public Relations") is False
    assert keyword_matches("President", "Senior Vice President of Public Relations") is False
    assert keyword_matches("President", "Executive Vice President, Finance") is False
    assert keyword_matches("President", "Assistant Vice President") is False


def test_vice_president_guard_is_case_insensitive():
    assert keyword_matches("President", "senior vice president of sales") is False
    assert keyword_matches("President", "VICE PRESIDENT") is False


def test_other_keywords_unaffected_by_the_vice_president_guard():
    """The guard is scoped to the literal 'President' keyword only - every
    other keyword keeps matching exactly as before."""
    assert keyword_matches("CEO", "Vice CEO") is True  # not a real title, but proves no cross-keyword effect
    assert keyword_matches("Owner", "Vice Owner") is True
    assert keyword_matches("Director", "Vice Director") is True


def test_any_keyword_matches_with_president_and_vice_president_in_same_list():
    keywords = ["Founder", "CEO", "President"]
    assert any_keyword_matches(keywords, "President") is True
    assert any_keyword_matches(keywords, "Senior Vice President of Public Relations") is False


# --- wording/synonym coverage (2026-09-02) ----------------------------------
# A genuinely relevant lead must not be rejected solely because a data
# source spells an already-approved role differently than
# config/campaigns.yaml does. Narrow, explicit coverage only - not generic
# seniority matching, and no new roles are recognized, only alternate
# spellings of roles already confirmed.


def test_ceo_keyword_matches_spelled_out_chief_executive_officer():
    """The real Hail & Cotton case: a genuinely verified CEO-equivalent
    contact was previously dropped at Phase 1 because the config only
    lists the abbreviation 'CEO', not the spelled-out synonym."""
    assert keyword_matches("CEO", "Chief Executive Officer") is True
    assert keyword_matches("CEO", "chief executive officer") is True  # case-insensitive
    assert keyword_matches("CEO", "CEO") is True  # abbreviation itself still matches


def test_coo_keyword_matches_spelled_out_chief_operating_officer():
    assert keyword_matches("COO", "Chief Operating Officer") is True
    assert keyword_matches("COO", "chief operating officer") is True
    assert keyword_matches("COO", "COO") is True


def test_spelled_out_ceo_synonym_does_not_bypass_the_vice_president_guard():
    """Synonym expansion must not create a new way around the Vice
    President guard - unrelated keyword, unrelated text, no interaction."""
    assert keyword_matches("CEO", "Vice President of Public Relations") is False


def test_founder_keyword_matches_co_founder_with_and_without_hyphen():
    assert keyword_matches("Co-Founder", "Co-Founder") is True
    assert keyword_matches("Co-Founder", "Co Founder") is True  # hyphen vs space wording variant
    assert keyword_matches("Co-Founder", "co-founder") is True  # case-insensitive


def test_compound_real_world_title_still_matches_ceo_keyword():
    """A real-world-style compound title ('X & Y') must still match on
    the CEO portion via the existing word-boundary matcher, unaffected by
    synonym expansion or normalization."""
    assert keyword_matches("CEO", "Chief Executive Officer & Founder") is True
    assert keyword_matches("Founder", "Chief Executive Officer & Founder") is True


def test_trailing_punctuation_does_not_block_a_match():
    assert keyword_matches("CEO", "Chief Executive Officer, Acme Inc.") is True
    assert keyword_matches("Supply Chain Director", "Supply Chain Director.") is True


def test_multi_word_keyword_with_extra_whitespace_still_matches():
    assert keyword_matches("Supply Chain Director", "Supply   Chain   Director") is True


def test_unrelated_senior_titles_remain_unmatched_by_any_approved_keyword():
    """Boundary case: synonym/normalization coverage must not turn into
    generic seniority matching - these stay ineligible unless independently
    covered by an approved relevant role."""
    keywords = ["Founder", "Co-Founder", "Owner", "CEO", "President", "COO",
                "Procurement Manager", "Supply Chain Manager", "Operations Manager"]
    for title in (
        "Senior Vice President of Public Relations",
        "VP Finance",
        "Director HR",
        "Chief Information Officer",
        "Chief Financial Officer",
    ):
        assert any_keyword_matches(keywords, title) is False, title
