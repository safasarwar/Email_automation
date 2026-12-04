"""Real, offline tests for leadgen/sourcing/leadsfinder_keyword_source.py
- the KEYWORD leads-finder source (the client's manual soap/e-liquid
method) wired into the daily deficit cycle for camp-05/06/07/08.

Every runner here is fake; no real Apify call is made. The item shapes
mirror REAL pipelinelabs/leads-finder-with-emails-apollo-lusha-zoominfo
responses captured 2026-09-10/11.
"""

from __future__ import annotations

from leadgen.common.provider_status import ProviderStatus
from leadgen.sourcing.apify_company_discovery import ApifyRunResult
from leadgen.sourcing.leadsfinder_keyword_source import KeywordLeadsFinderSource

_FIELD_MAP = {
    "first_name": "firstName", "last_name": "lastName", "job_title": "title", "email": "email",
    "company_name": "companyName", "company_domain": "companyDomain", "source_record_id": "linkedinUrl",
}

# Real-shaped items (from the 2026-09-10 candle keyword pull).
_ITEMS = [
    {"firstName": "Cindy", "lastName": "R", "title": "Owner, Candle Studio 1422, LLC",
     "email": "cindy@candlestudio1422.com", "emailStatus": "verified",
     "companyName": "Candle Studio 1422 LLC", "companyDomain": "candlestudio1422.com",
     "companyIndustry": ["consumer goods"], "linkedinUrl": "linkedin.com/in/cindy-r"},
    {"firstName": "Diane", "lastName": "Layer", "title": "Manager Human Resources\xa0",
     "email": "diane.layer@yankeecandle.com", "emailStatus": "deliverable",
     "companyName": "yankee candle", "companyDomain": "yankeecandle.com"},
    {"firstName": "No", "lastName": "Email", "title": "CEO", "email": "",  # dropped: no email
     "companyName": "no email co", "companyDomain": "noemail.com"},
    {"error": "plan limit reached"},  # dropped: not a lead
]


class _FakeRunner:
    def __init__(self, result: ApifyRunResult):
        self.result = result
        self.calls: list[dict] = []

    def run(self, actor_id, actor_input, *, max_items, max_total_charge_usd):
        self.calls.append({"actor_id": actor_id, "actor_input": actor_input,
                           "max_items": max_items, "max_total_charge_usd": max_total_charge_usd})
        return self.result


class _RaisesRunner:
    def run(self, *a, **k):
        raise OSError("connection reset")


class _SequencedRunner:
    """Returns queued ApifyRunResults in order, one per call."""

    def __init__(self, results: list[ApifyRunResult]):
        self._results = list(results)
        self.calls: list[dict] = []

    def run(self, actor_id, actor_input, *, max_items, max_total_charge_usd):
        self.calls.append({"actor_id": actor_id, "actor_input": actor_input,
                           "max_items": max_items, "max_total_charge_usd": max_total_charge_usd})
        if not self._results:
            raise AssertionError("unexpected extra call")
        return self._results.pop(0)


# Real-captured 2026-09-17 diagnostic row - the Actor's own saved-search
# cursor (per account, per exact filter set) is at the end. Never has an
# "email" field.
_END_OF_SAVED_SEARCH_ITEM = {
    "recordType": "diagnostic", "rowType": "diagnostic", "status": "end_of_saved_search",
    "summary": "NOT CHARGED: No new leads returned because saved-search cursor is already at the end.",
    "totalMatchesInSearch": 984,
}


def _source(runner, **kw):
    kw.setdefault("actor_id", "pipelinelabs~leads-finder-with-emails-apollo-lusha-zoominfo")
    kw.setdefault("field_map", _FIELD_MAP)
    kw.setdefault("company_keyword_includes", ["candle", "soy candle"])
    kw.setdefault("company_name_includes", ["candle", "wax"])
    kw.setdefault("canonical_industry", "Candles & Home Fragrance")
    kw.setdefault("campaign_id", "camp-07")
    kw.setdefault("max_items", 10)
    return KeywordLeadsFinderSource(runner, **kw)


# --- actor input --------------------------------------------------------

def test_actor_input_applies_verified_status_usa_and_keyword_filters():
    runner = _FakeRunner(ApifyRunResult(201, []))
    _source(runner, max_items=8).fetch()
    inp = runner.calls[0]["actor_input"]
    assert inp["emailStatusIncludes"] == ["verified"]
    assert inp["personLocationCountryIncludes"] == ["United States"]
    assert inp["companyMatchMode"] == "any"
    assert inp["companyKeywordIncludes"] == ["candle", "soy candle"]
    assert inp["companyNameIncludes"] == ["candle", "wax"]
    assert inp["totalResults"] == 8
    assert "customOffset" not in inp


def test_actor_input_never_sends_customOffset():
    """2026-09-18: the Actor does not paginate off customOffset (live
    probes) - this adapter must not send it at all."""
    runner = _FakeRunner(ApifyRunResult(201, []))
    _source(runner).fetch()
    assert "customOffset" not in runner.calls[0]["actor_input"]


def test_actor_input_applies_state_slice_and_buyer_titles():
    runner = _FakeRunner(ApifyRunResult(201, []))
    _source(runner, state="California", title_includes=["Owner", "Founder"]).fetch()
    inp = runner.calls[0]["actor_input"]
    assert inp["personLocationStateIncludes"] == ["California"]
    assert inp["personTitleIncludes"] == ["Owner", "Founder"]


def test_actor_input_omits_state_and_titles_when_not_given():
    runner = _FakeRunner(ApifyRunResult(201, []))
    _source(runner).fetch()
    inp = runner.calls[0]["actor_input"]
    assert "personLocationStateIncludes" not in inp and "personTitleIncludes" not in inp
    assert "resetProgress" not in inp


def test_reset_progress_flag_is_sent_only_when_requested():
    runner = _FakeRunner(ApifyRunResult(201, []))
    _source(runner, reset_progress=True).fetch()
    assert runner.calls[0]["actor_input"]["resetProgress"] is True


# --- parsing -----------------------------------------------------------

def test_parses_real_items_stamps_industry_and_country_drops_junk():
    runner = _FakeRunner(ApifyRunResult(201, _ITEMS))
    result = _source(runner).fetch()

    assert result.status == ProviderStatus.AVAILABLE
    emails = [l.email for l in result.leads]
    assert emails == ["cindy@candlestudio1422.com", "diane.layer@yankeecandle.com"]  # no-email + error row dropped
    for lead in result.leads:
        assert lead.industry == "Candles & Home Fragrance"  # stamped, not from companyIndustry
        assert lead.country == "United States"
        assert lead.source == "apify_keyword_leads_finder"
    # whitespace / nbsp cleaned from the title
    assert result.leads[1].job_title == "Manager Human Resources"


def test_never_passes_actor_email_status_as_verification():
    """CLAUDE.md §12A - the Actor's "verified"/"deliverable" is Apollo/
    Lusha/ZoomInfo's, NEVER this project's VERIFIED state."""
    runner = _FakeRunner(ApifyRunResult(201, _ITEMS))
    for lead in _source(runner).fetch().leads:
        assert lead.email_verification_status is None
        assert lead.email_verification_provider is None
        assert lead.email_verified_at is None
    # the raw actor status is still kept for provenance, just not as a verdict
    assert _source(runner).fetch().leads[0].raw_payload["actor_email_status"] == "verified"


def test_items_returned_counts_real_actor_rows_not_only_usable_leads():
    """items_returned is what the Actor really returned (leads with or
    without a usable email; the error row is not a lead) - the slice
    bookkeeping records it; only 2 of the 3 real rows are usable leads."""
    runner = _FakeRunner(ApifyRunResult(201, _ITEMS))
    src = _source(runner)
    result = src.fetch()
    assert src.items_returned == 3
    assert len(result.leads) == 2


# --- failure handling (partial-run safe, CLAUDE.md §7/§9) --------------

def test_non_201_status_is_surfaced_no_leads():
    for code, expected in [(401, ProviderStatus.UNAUTHORIZED),
                           (402, ProviderStatus.QUOTA_EXHAUSTED),
                           (429, ProviderStatus.QUOTA_EXHAUSTED),
                           (400, ProviderStatus.INVALID_REQUEST),
                           (500, ProviderStatus.UNAVAILABLE)]:
        runner = _FakeRunner(ApifyRunResult(code, None))
        result = _source(runner).fetch()
        assert result.status == expected
        assert result.leads == []


def test_transport_exception_is_unavailable_never_crashes():
    result = _source(_RaisesRunner()).fetch()
    assert result.status == ProviderStatus.UNAVAILABLE
    assert result.leads == []


def test_empty_result_is_available_with_no_leads():
    result = _source(_FakeRunner(ApifyRunResult(201, []))).fetch()
    assert result.status == ProviderStatus.AVAILABLE
    assert result.leads == []
    assert _source(_FakeRunner(ApifyRunResult(201, []))).fetch() is not None


# --- 2026-09-18 slice exhaustion detection -------------------------------


def test_end_of_saved_search_diagnostic_marks_the_slice_exhausted_with_no_leads():
    runner = _FakeRunner(ApifyRunResult(201, [_END_OF_SAVED_SEARCH_ITEM]))
    src = _source(runner)

    result = src.fetch()

    assert len(runner.calls) == 1  # the adapter itself never retries/resets
    assert result.status == ProviderStatus.AVAILABLE
    assert result.leads == []
    assert src.slice_exhausted is True
    assert src.items_returned == 0  # a diagnostic row is not a lead


def test_a_normal_batch_is_not_exhausted():
    src = _source(_FakeRunner(ApifyRunResult(201, _ITEMS)))
    src.fetch()
    assert src.slice_exhausted is False


def test_exhausted_flag_resets_on_the_next_fetch():
    runner = _SequencedRunner([
        ApifyRunResult(201, [_END_OF_SAVED_SEARCH_ITEM]),
        ApifyRunResult(201, _ITEMS),
    ])
    src = _source(runner)
    src.fetch()
    assert src.slice_exhausted is True
    src.fetch()
    assert src.slice_exhausted is False


def test_a_diagnostic_mixed_with_real_leads_is_not_exhausted_and_never_a_lead():
    runner = _FakeRunner(ApifyRunResult(201, [_ITEMS[0], _END_OF_SAVED_SEARCH_ITEM]))
    src = _source(runner)
    result = src.fetch()
    assert src.slice_exhausted is False
    assert [l.email for l in result.leads] == ["cindy@candlestudio1422.com"]
    assert src.items_returned == 1


def test_provenance_records_the_state_slice():
    runner = _FakeRunner(ApifyRunResult(201, _ITEMS))
    lead = _source(runner, state="Texas").fetch().leads[0]
    assert lead.raw_payload["keyword_leads_finder_state"] == "Texas"
