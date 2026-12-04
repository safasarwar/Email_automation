"""Real tests for leadgen/sourcing/scraping.py's WebsiteTeamPageProvider
(the reference free/local ContactDiscoveryProvider). All HTTP is a fake
Fetcher returning synthetic content — no real network call anywhere in
this file, per "mocks/synthetic data first."
"""

from __future__ import annotations

from leadgen.campaigns.schema import RetryConfig
from leadgen.common.provider_status import ProviderStatus
from leadgen.sourcing.scraping import FetchResult, RequestsFetcher, WebsiteTeamPageProvider, extract_people_from_html

JSON_LD_SINGLE_PERSON = """
<html><head>
<script type="application/ld+json">
{"@context": "https://schema.org", "@type": "Person", "name": "Ada Lovelace", "jobTitle": "Purchasing Manager"}
</script>
</head><body>About us</body></html>
"""

JSON_LD_GRAPH_MULTIPLE = """
<html><head>
<script type="application/ld+json">
{"@context": "https://schema.org", "@graph": [
  {"@type": "Organization", "name": "Example Co"},
  {"@type": "Person", "name": "Sam Rivera", "jobTitle": "Founder"},
  {"@type": "Person", "name": "Jordan Lee", "jobTitle": "Office Manager"}
]}
</script>
</head><body>Team</body></html>
"""

NO_JSON_LD = "<html><body><h1>About Us</h1><p>We make great products.</p></body></html>"

MALFORMED_JSON_LD = '<html><head><script type="application/ld+json">{not valid json</script></head></html>'


def _retry_config() -> RetryConfig:
    return RetryConfig(max_attempts=2, base_delay_seconds=0, max_delay_seconds=0)


# --- extract_people_from_html ------------------------------------------


def test_extracts_single_person():
    candidates = extract_people_from_html(
        JSON_LD_SINGLE_PERSON, source_url="https://x.com/about", company_domain="x.com", company_name="X Co"
    )
    assert len(candidates) == 1
    c = candidates[0]
    assert c.first_name == "Ada"
    assert c.last_name == "Lovelace"
    assert c.job_title == "Purchasing Manager"
    assert c.company_domain == "x.com"
    assert c.company_name == "X Co"
    assert c.source == "website_team_page"
    assert c.source_url == "https://x.com/about"


def test_extracts_multiple_people_from_graph_ignores_non_person_types():
    candidates = extract_people_from_html(
        JSON_LD_GRAPH_MULTIPLE, source_url="https://x.com/team", company_domain="x.com", company_name=None
    )
    names = {(c.first_name, c.last_name) for c in candidates}
    assert names == {("Sam", "Rivera"), ("Jordan", "Lee")}


def test_no_json_ld_yields_no_candidates_not_an_error():
    candidates = extract_people_from_html(
        NO_JSON_LD, source_url="https://x.com/about", company_domain="x.com", company_name=None
    )
    assert candidates == []


def test_malformed_json_ld_is_skipped_gracefully():
    candidates = extract_people_from_html(
        MALFORMED_JSON_LD, source_url="https://x.com/about", company_domain="x.com", company_name=None
    )
    assert candidates == []


def test_single_word_name_has_no_last_name():
    html = '<script type="application/ld+json">{"@type": "Person", "name": "Cher", "jobTitle": "CEO"}</script>'
    candidates = extract_people_from_html(html, source_url="u", company_domain="x.com", company_name=None)
    assert candidates[0].first_name == "Cher"
    assert candidates[0].last_name is None


# --- WebsiteTeamPageProvider.discover ---------------------------------------


class _FakeFetcher:
    def __init__(self, responses: dict[str, FetchResult], raise_on: set[str] | None = None):
        self.responses = responses
        self.raise_on = raise_on or set()
        self.urls_fetched: list[str] = []

    def fetch(self, url: str) -> FetchResult:
        self.urls_fetched.append(url)
        if url in self.raise_on:
            raise ConnectionError("simulated network error")
        return self.responses.get(url, FetchResult(status_code=404, ok=False))


ROBOTS_ALLOW_ALL = "User-agent: *\nDisallow:\n"
ROBOTS_DISALLOW_ALL = "User-agent: *\nDisallow: /\n"


def test_discover_finds_person_on_first_allowed_page(monkeypatch):
    fetcher = _FakeFetcher({
        "https://x.com/robots.txt": FetchResult(200, True, ROBOTS_ALLOW_ALL),
        "https://x.com/about": FetchResult(200, True, JSON_LD_SINGLE_PERSON),
    })
    provider = WebsiteTeamPageProvider(fetcher, retry_config=_retry_config())
    result = provider.discover("X Co", "x.com")

    assert result.status == ProviderStatus.AVAILABLE
    assert len(result.candidates) == 1
    assert result.candidates[0].first_name == "Ada"


def test_discover_stops_at_first_page_with_candidates_not_all_paths():
    fetcher = _FakeFetcher({
        "https://x.com/robots.txt": FetchResult(200, True, ROBOTS_ALLOW_ALL),
        "https://x.com/about": FetchResult(200, True, JSON_LD_SINGLE_PERSON),
        "https://x.com/team": FetchResult(200, True, JSON_LD_GRAPH_MULTIPLE),
    })
    provider = WebsiteTeamPageProvider(fetcher, retry_config=_retry_config())
    provider.discover("X Co", "x.com")

    assert "https://x.com/about" in fetcher.urls_fetched
    assert "https://x.com/team" not in fetcher.urls_fetched  # never reached - stopped early


def test_discover_no_robots_txt_404_treated_as_allow_all():
    fetcher = _FakeFetcher({
        "https://x.com/robots.txt": FetchResult(404, False),
        "https://x.com/about": FetchResult(200, True, JSON_LD_SINGLE_PERSON),
    })
    provider = WebsiteTeamPageProvider(fetcher, retry_config=_retry_config())
    result = provider.discover("X Co", "x.com")
    assert len(result.candidates) == 1


def test_discover_robots_disallow_all_yields_no_candidates_no_fetch():
    fetcher = _FakeFetcher({
        "https://x.com/robots.txt": FetchResult(200, True, ROBOTS_DISALLOW_ALL),
    })
    provider = WebsiteTeamPageProvider(fetcher, retry_config=_retry_config())
    result = provider.discover("X Co", "x.com")

    assert result.status == ProviderStatus.AVAILABLE
    assert result.candidates == []
    # only robots.txt was fetched - no candidate page was ever requested
    assert fetcher.urls_fetched == ["https://x.com/robots.txt"]


def test_discover_robots_txt_network_failure_fails_closed_does_not_scrape():
    fetcher = _FakeFetcher(
        responses={},
        raise_on={"https://x.com/robots.txt"},
    )
    provider = WebsiteTeamPageProvider(fetcher, retry_config=_retry_config())
    result = provider.discover("X Co", "x.com")

    assert result.status == ProviderStatus.UNAVAILABLE
    assert result.candidates == []
    # no candidate page was ever fetched - failed closed on unknown robots.txt
    assert all("robots.txt" in u for u in fetcher.urls_fetched)


def test_discover_no_pages_have_person_data_returns_empty_available():
    fetcher = _FakeFetcher({
        "https://x.com/robots.txt": FetchResult(200, True, ROBOTS_ALLOW_ALL),
        **{f"https://x.com{path}": FetchResult(200, True, NO_JSON_LD)
           for path in ["/about", "/about-us", "/team", "/our-team", "/leadership", "/company", "/contact"]},
    })
    provider = WebsiteTeamPageProvider(fetcher, retry_config=_retry_config())
    result = provider.discover("X Co", "x.com")

    assert result.status == ProviderStatus.AVAILABLE
    assert result.candidates == []


def test_discover_transient_page_fetch_error_falls_through_to_next_path():
    fetcher = _FakeFetcher(
        {
            "https://x.com/robots.txt": FetchResult(200, True, ROBOTS_ALLOW_ALL),
            "https://x.com/about-us": FetchResult(200, True, JSON_LD_SINGLE_PERSON),
        },
        raise_on={"https://x.com/about"},  # first candidate path always fails
    )
    provider = WebsiteTeamPageProvider(fetcher, retry_config=_retry_config())
    result = provider.discover("X Co", "x.com")

    assert len(result.candidates) == 1  # recovered via the next candidate path


# =========================================================================
# 2026-09-09: RequestsFetcher (the one real Fetcher implementation) and
# WebsiteTeamPageProvider.NAME (used by cost_policy.yaml / hunter_location_
# source.py's fallback wiring)
# =========================================================================


def test_provider_name_matches_cost_policy_entry():
    assert WebsiteTeamPageProvider.NAME == "website_team_page_scraper"


def test_requests_fetcher_construction_makes_no_network_call():
    RequestsFetcher()  # must not raise / must not attempt any I/O


def test_requests_fetcher_satisfies_the_fetcher_protocol():
    fetcher = RequestsFetcher()
    assert hasattr(fetcher, "fetch")
    assert callable(fetcher.fetch)
