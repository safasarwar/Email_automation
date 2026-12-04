# Web/directory scraping adapters (ToS-permitted sources only).
#
# WebsiteTeamPageProvider (below) is the reference implementation of
# leadgen/sourcing/contact_discovery.py's ContactDiscoveryProvider protocol:
# a free/local method that looks for a company's own publicly published
# schema.org Person structured data (JSON-LD) on a small set of common
# pages (/about, /team, /leadership, ...). Deliberately NOT free-text
# HTML/layout scraping — CLAUDE.md §10 warns against brittle per-site
# layout logic; JSON-LD is a standardized, machine-readable format sites
# publish specifically to be parsed (search engines rely on the same
# data), so this doesn't break the moment a site redesigns its markup.
#
# Respects robots.txt for real (stdlib urllib.robotparser) — if robots.txt
# itself can't be determined (fetch error, not a 404), this fails closed
# and does not scrape that domain at all, rather than guessing.
#
# HTTP fetching is injected via the Fetcher protocol — no real network
# call is made by this module's own code; tests supply a fake Fetcher
# returning synthetic HTML, per CLAUDE.md's "mocks/synthetic data first."

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Protocol
from urllib.robotparser import RobotFileParser

from bs4 import BeautifulSoup

from leadgen.campaigns.schema import RetryConfig
from leadgen.common.provider_status import ProviderStatus
from leadgen.common.retry import RetryExhausted, call_with_retry, is_transient_network_error
from leadgen.normalization.normalize import normalize_url
from leadgen.sourcing.contact_discovery import ContactCandidate, ContactDiscoveryResult

# A small, generic set of paths where companies commonly publish staff
# info. Not exhaustive by design — this is a reference implementation, not
# a claim of complete coverage.
_CANDIDATE_PATHS = ["/about", "/about-us", "/team", "/our-team", "/leadership", "/company", "/contact"]


@dataclass(frozen=True)
class FetchResult:
    status_code: int
    ok: bool
    text: str | None = None


class Fetcher(Protocol):
    def fetch(self, url: str) -> FetchResult: ...


def _split_name(full_name: str) -> tuple[str | None, str | None]:
    """Best-effort only: first token = first name, remainder = last name.
    Doesn't handle honorifics/middle names/multi-word surnames perfectly —
    acceptable for a "likely relevant person" signal, not asserted as
    authoritative identity data."""
    parts = full_name.strip().split()
    if not parts:
        return None, None
    if len(parts) == 1:
        return parts[0], None
    return parts[0], " ".join(parts[1:])


def _extract_persons(node) -> list[dict]:
    """Recursively walks a JSON-LD payload (dict, list, or nested under
    @graph/employee(s)/member(s)) collecting every object whose @type is
    (or includes) "Person". Handles common shapes; not exhaustive — an
    unrecognized shape simply yields no candidates from that page, never
    an error."""
    found: list[dict] = []
    if isinstance(node, list):
        for item in node:
            found.extend(_extract_persons(item))
    elif isinstance(node, dict):
        type_value = node.get("@type")
        types = type_value if isinstance(type_value, list) else [type_value]
        if "Person" in types:
            found.append(node)
        for key in ("@graph", "employee", "employees", "member", "members"):
            if key in node:
                found.extend(_extract_persons(node[key]))
    return found


def extract_people_from_html(
    html: str, *, source_url: str, company_domain: str, company_name: str | None
) -> list[ContactCandidate]:
    soup = BeautifulSoup(html, "html.parser")
    people: list[dict] = []
    for script in soup.find_all("script", type="application/ld+json"):
        try:
            payload = json.loads(script.string or "")
        except (json.JSONDecodeError, TypeError):
            continue
        people.extend(_extract_persons(payload))

    candidates = []
    for person in people:
        name = person.get("name")
        if not name:
            continue
        first_name, last_name = _split_name(name)
        candidates.append(
            ContactCandidate(
                company_domain=company_domain,
                company_name=company_name,
                first_name=first_name,
                last_name=last_name,
                job_title=person.get("jobTitle"),
                source="website_team_page",
                source_url=source_url,
            )
        )
    return candidates


class RequestsFetcher:
    """The one real Fetcher implementation — makes an actual HTTP GET via
    `requests`. Used only by real integration/wiring code, never imported by
    tests (same convention as leadgen/sourcing/hunter_client.py's own
    RequestsHttpTransport). A non-2xx/network failure is reported as a
    FetchResult with ok=False (or raises ConnectionError/TimeoutError for
    call_with_retry to classify as transient) — never silently swallowed."""

    def __init__(self, timeout_seconds: float = 10.0, user_agent: str = "Mozilla/5.0 (compatible; LeadResearchBot/1.0)"):
        self.timeout_seconds = timeout_seconds
        self.user_agent = user_agent

    def fetch(self, url: str) -> FetchResult:
        import requests  # local import: keeps this the ONLY place in the
        # module that actually needs the real HTTP library.

        try:
            resp = requests.get(url, timeout=self.timeout_seconds, headers={"User-Agent": self.user_agent})
        except requests.exceptions.Timeout as exc:
            raise TimeoutError(str(exc)) from exc
        except requests.exceptions.ConnectionError as exc:
            raise ConnectionError(str(exc)) from exc
        return FetchResult(status_code=resp.status_code, ok=resp.ok, text=resp.text if resp.ok else None)


class WebsiteTeamPageProvider:
    """ContactDiscoveryProvider reference implementation. `fetcher` and
    `retry_config` are injected — no network call originates from this
    class's own construction, only from calls the caller makes through
    the provided Fetcher."""

    # Matches config/cost_policy.yaml's website_team_page_scraper entry —
    # the provider_name every gate (leadgen/sourcing/contact_discovery.py's
    # discover_contact()) checks before calling this class.
    NAME = "website_team_page_scraper"

    def __init__(self, fetcher: Fetcher, retry_config: RetryConfig | None = None):
        self.fetcher = fetcher
        self.retry_config = retry_config or RetryConfig(max_attempts=2, base_delay_seconds=1, max_delay_seconds=5)

    def _fetch_with_retry(self, url: str) -> FetchResult | None:
        try:
            return call_with_retry(
                lambda: self.fetcher.fetch(url),
                retry_config=self.retry_config,
                is_retryable=is_transient_network_error,
            )
        except (RetryExhausted, OSError):
            return None

    def _load_robots(self, base_url: str) -> RobotFileParser | None:
        """None means "could not determine robots.txt" — callers must
        treat that as fail-closed (do not scrape), not as "assume
        allowed"."""
        robots_url = base_url.rstrip("/") + "/robots.txt"
        result = self._fetch_with_retry(robots_url)
        if result is None:
            return None
        parser = RobotFileParser()
        if result.status_code == 404:
            parser.parse([])  # no robots.txt published -> nothing disallowed, by convention
        elif result.ok and result.text is not None:
            parser.parse(result.text.splitlines())
        else:
            return None  # ambiguous/error response -> fail closed
        return parser

    def discover(self, company_name: str | None, company_domain: str) -> ContactDiscoveryResult:
        base_url = normalize_url(company_domain)
        if base_url is None:
            return ContactDiscoveryResult(status=ProviderStatus.AVAILABLE, candidates=[])

        robots = self._load_robots(base_url)
        if robots is None:
            # Can't confirm robots.txt permits this - respect that
            # uncertainty rather than guess (CLAUDE.md §10).
            return ContactDiscoveryResult(status=ProviderStatus.UNAVAILABLE, candidates=[])

        for path in _CANDIDATE_PATHS:
            url = base_url.rstrip("/") + path
            if not robots.can_fetch("*", url):
                continue
            result = self._fetch_with_retry(url)
            if result is None or not result.ok or not result.text:
                continue
            candidates = extract_people_from_html(
                result.text, source_url=url, company_domain=company_domain, company_name=company_name
            )
            if candidates:
                # Minimum-necessary-data: stop at the first page that
                # yields anything usable rather than fetching every path.
                return ContactDiscoveryResult(status=ProviderStatus.AVAILABLE, candidates=candidates)

        return ContactDiscoveryResult(status=ProviderStatus.AVAILABLE, candidates=[])
