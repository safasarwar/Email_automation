"""Real tests for leadgen/sourcing/apify_contact_discovery.py's
ApifyContactDiscoveryProvider (2026-09-18, generalized 2026-09-19 for the
real pipelinelabs/leads-finder-with-emails-apollo-lusha-zoominfo Actor). No
real Apify/HTTP call anywhere in this file except the fixture capturing
the actual 2026-09-19 real confirmation call's response (see
scripts/run_real_apify_pipelinelabs_leads_finder_test_20260919.py).
"""

from __future__ import annotations

from leadgen.common.provider_status import ProviderStatus
from leadgen.sourcing.apify_company_discovery import ApifyRunResult
from leadgen.sourcing.apify_contact_discovery import ApifyContactDiscoveryProvider

FIELD_MAP = {"email": "email", "first_name": "firstName", "last_name": "lastName", "job_title": "title"}


class _FakeRunner:
    def __init__(self, result=None, raises=None):
        self.result = result
        self.raises = raises
        self.calls = []

    def run(self, actor_id, actor_input, *, max_items, max_total_charge_usd):
        self.calls.append({"actor_id": actor_id, "actor_input": actor_input, "max_items": max_items})
        if self.raises is not None:
            raise self.raises
        return self.result


def _provider(runner, **overrides):
    kwargs = dict(
        actor_id="some/actor", actor_input_template={"personLocationCityIncludes": ["Los Angeles"]},
        field_map=FIELD_MAP, company_name_filter_key="companyNameIncludes", max_items=5, max_total_charge_usd=1.0,
    )
    kwargs.update(overrides)
    return ApifyContactDiscoveryProvider(runner, **kwargs)


def test_required_quota_units_derived_from_max_total_charge_usd():
    """See test_apify_company_discovery.py's identical 2026-09-20 test."""
    provider = _provider(_FakeRunner(ApifyRunResult(201, [])), max_total_charge_usd=0.05)
    assert provider.required_quota_units == 5


def test_company_name_merged_into_template_without_losing_other_filters():
    runner = _FakeRunner(ApifyRunResult(201, []))
    provider = _provider(runner)

    provider.discover("Example Co", "example.com")

    assert runner.calls[0]["actor_input"] == {
        "personLocationCityIncludes": ["Los Angeles"], "companyNameIncludes": ["Example Co"],
    }


def test_template_never_mutated_across_calls():
    runner = _FakeRunner(ApifyRunResult(201, []))
    provider = _provider(runner)

    provider.discover("Example Co", "example.com")
    provider.discover("Other Co", "other.com")

    assert runner.calls[1]["actor_input"]["companyNameIncludes"] == ["Other Co"]
    assert provider.actor_input_template == {"personLocationCityIncludes": ["Los Angeles"]}


def test_email_and_title_parsed_with_no_verification_fields():
    runner = _FakeRunner(ApifyRunResult(201, [{"firstName": "Jane", "lastName": "Doe", "title": "Procurement Manager", "email": "j@example.com"}]))
    provider = _provider(runner)

    result = provider.discover("Example Co", "example.com")

    assert len(result.candidates) == 1
    c = result.candidates[0]
    assert c.first_name == "Jane"
    assert c.last_name == "Doe"
    assert c.job_title == "Procurement Manager"
    assert c.email == "j@example.com"
    assert c.email_verification_status is None
    assert c.source == "apify_contact_discovery"


def test_item_with_no_email_is_skipped():
    runner = _FakeRunner(ApifyRunResult(201, [{"firstName": "Jane", "lastName": "Doe", "title": "Manager"}]))
    provider = _provider(runner)

    result = provider.discover("Example Co", "example.com")

    assert result.candidates == []
    assert result.status == ProviderStatus.AVAILABLE


def test_empty_title_is_none_not_fabricated():
    runner = _FakeRunner(ApifyRunResult(201, [{"firstName": "Jane", "lastName": "Doe", "title": "", "email": "j@example.com"}]))
    provider = _provider(runner)

    result = provider.discover("Example Co", "example.com")

    assert result.candidates[0].job_title is None


def test_error_payload_row_is_skipped_not_treated_as_a_lead():
    """A real observed case (2026-09-19): a free-plan API restriction
    returns a dataset with one {"error": "..."} row instead of leads."""
    runner = _FakeRunner(ApifyRunResult(201, [{"error": "Users on the free Apify plan can run the actor through the UI and not via other methods."}]))
    provider = _provider(runner)

    result = provider.discover("Example Co", "example.com")

    assert result.candidates == []
    assert result.status == ProviderStatus.AVAILABLE


def test_402_maps_to_quota_exhausted():
    runner = _FakeRunner(ApifyRunResult(402, None))
    provider = _provider(runner)

    result = provider.discover("Example Co", "example.com")

    assert result.status == ProviderStatus.QUOTA_EXHAUSTED


def test_transport_os_error_handled_safely():
    runner = _FakeRunner(raises=OSError("simulated transient network error"))
    provider = _provider(runner)

    result = provider.discover("Example Co", "example.com")

    assert result.status == ProviderStatus.UNAVAILABLE
    assert result.candidates == []


def test_no_company_name_filter_key_configured_leaves_template_untouched():
    runner = _FakeRunner(ApifyRunResult(201, []))
    provider = _provider(runner, company_name_filter_key=None)

    provider.discover("Example Co", "example.com")

    assert runner.calls[0]["actor_input"] == {"personLocationCityIncludes": ["Los Angeles"]}


# =============================================================================
# 2026-09-19 REAL CONFIRMATION CALL fixture — see
# scripts/run_real_apify_pipelinelabs_leads_finder_test_20260919.py.
# EXACT real field names/shape from the real captured response, for ONE of
# the 5 real records returned (the genuinely ICP-relevant one - a toy
# design/product-development role at a real LA-area consumer-products
# company). The specific PERSON's real name/email/phone have been replaced
# with clearly fictional placeholders (this project does not permanently
# commit a real private individual's contact information into a test
# fixture) - the company name/domain/industry/description are real, public
# business information already visible in the source dataset. Every field
# NAME and the overall shape are exactly as observed.
# =============================================================================

_REAL_SHAPE_ITEM_20260919 = {
    "firstName": "Jordan", "lastName": "Rivera", "fullName": "Jordan Rivera",
    "title": "Associate Manager of Toy Design and Product Development", "position": "", "seniority": "manager",
    "functions": ["toy design product development"], "functional": "",
    "email": "jordan.rivera@example-leadfixture.com", "emailStatus": "pattern_match",
    "phone": "", "linkedinUrl": "linkedin.com/in/example-fixture-profile",
    "personCity": "Los Angeles", "personState": "California", "personCountry": "United States",
    "companyName": "beach house group", "companyDomain": "frenchtoastproducts.com",
    "companyIndustry": ["consumer goods"], "companyCity": "el segundo", "companyState": "California",
    "companyCountry": "United States", "companyLinkedinUrl": "linkedin.com/company/4858847",
    "companySize": 27, "annualRevenue": None, "rowType": "lead",
}


def test_real_20260919_confirmation_fixture_parses_correctly_with_title():
    runner = _FakeRunner(ApifyRunResult(201, [_REAL_SHAPE_ITEM_20260919]))
    provider = _provider(runner, company_name_filter_key="companyNameIncludes")

    result = provider.discover("beach house group", "frenchtoastproducts.com")

    assert result.status == ProviderStatus.AVAILABLE
    assert len(result.candidates) == 1
    c = result.candidates[0]
    assert c.first_name == "Jordan"
    assert c.last_name == "Rivera"
    assert c.job_title == "Associate Manager of Toy Design and Product Development"
    assert c.email == "jordan.rivera@example-leadfixture.com"
    assert c.email_verification_status is None  # emailStatus "pattern_match" is NEVER auto-verified
