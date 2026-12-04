# 2026-11-07 client decision ("go ahead with option 3"): for camp-05..08, a
# company's own published business inbox (orders@, wholesale@, info@ ...) may
# be the contact, because three separate tests (paid contact database,
# Google Maps research, a free probe of 120 vetted sites) showed these small
# retail shops almost never publish a named person.
#
# What this module does: for a domain ALREADY vetted elsewhere (free Overture
# discovery + a relevant homepage), read that company's own public pages,
# respecting robots.txt (fail closed when it cannot be read), about one
# request per second, and pick ONE inbox at the company's own domain
# (minimum necessary data, CLAUDE.md §11A).
#
# What it does NOT do: verify anything. The address enters the pipeline as an
# ordinary RawLead and must pass the unchanged §12A gate (an external verifier
# saying the mailbox is deliverable), suppression, dedup, business evidence
# and routing before it can ever be exported.
#
# Gated by config/cost_policy.yaml `website_inbox_scraper` (free, no API) for
# audit consistency, like every other provider.

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from typing import Callable, Protocol
from urllib.robotparser import RobotFileParser

from bs4 import BeautifulSoup

from leadgen.common.provider_status import ProviderStatus
from leadgen.sourcing.base import RawLead, SourcingResult

PROVIDER_NAME = "website_inbox_scraper"
SOURCE = "website_inbox"

# The homepage first, then the usual contact/about/wholesale paths (incl.
# Shopify's /pages/...). Fetching stops at the first page with a usable inbox.
PATHS = ("/", "/contact", "/contact-us", "/pages/contact", "/pages/contact-us", "/wholesale",
         "/pages/wholesale", "/about", "/about-us", "/pages/about", "/pages/about-us")

# Inboxes never used: nobody reads them for a supplier enquiry, or writing to
# them would be inappropriate (legal/privacy/jobs/abuse) or pointless.
UNUSABLE_LOCAL_PARTS = frozenset({
    "noreply", "no-reply", "donotreply", "do-not-reply", "privacy", "legal", "dmca", "copyright", "abuse",
    "postmaster", "hostmaster", "security", "webmaster", "careers", "jobs", "job", "hr", "recruiting",
    "hiring", "press", "media", "pr", "returns", "return", "refunds", "unsubscribe", "billing", "accounting",
    "accounts", "invoices", "ap", "payables", "test", "example", "email", "name", "user", "you", "your",
    "yourname", "username", "firstname", "first.last",
})

# Preference: the inbox most likely to reach whoever buys supplies.
PREFERRED_ORDER = ("purchasing", "buyer", "buying", "procurement", "wholesale", "orders", "order", "owner",
                   "sales", "info", "hello", "hi", "contact", "office", "team", "shop", "store", "support",
                   "help", "service", "customerservice", "care")

_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_ASSET_SUFFIX_RE = re.compile(r"\.(png|jpe?g|gif|webp|svg|avif|bmp|ico|css|js)$", re.I)


def decode_cfemail(encoded: str) -> str | None:
    """Cloudflare's email obfuscation (data-cfemail): hex bytes, the first is
    an XOR key for the rest. Common on small sites."""
    try:
        data = bytes.fromhex(encoded)
    except ValueError:
        return None
    if len(data) < 2:
        return None
    key = data[0]
    try:
        return bytes(b ^ key for b in data[1:]).decode("utf-8")
    except UnicodeDecodeError:
        return None


def _own_domain(email_domain: str, domain: str) -> bool:
    email_domain = email_domain.lower().removeprefix("www.")
    return email_domain == domain or email_domain.endswith("." + domain)


def extract_inboxes(html: str, domain: str) -> list[str]:
    """Every usable address at the company's OWN domain on this page
    (mailto links, Cloudflare-obfuscated addresses and plain text), lower-
    cased, de-duplicated, in first-seen order."""
    domain = domain.lower().removeprefix("www.")
    soup = BeautifulSoup(html, "html.parser")
    raw: list[str] = []
    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        if href.lower().startswith("mailto:"):
            raw.append(href[7:].split("?")[0])
    for tag in soup.find_all(attrs={"data-cfemail": True}):
        decoded = decode_cfemail(tag["data-cfemail"])
        if decoded:
            raw.append(decoded)
    for script in soup(["script", "style", "noscript"]):
        script.decompose()
    raw.extend(_EMAIL_RE.findall(soup.get_text(" ")))

    out: list[str] = []
    for value in raw:
        email = value.strip().strip(".,;:<>()[]\"'").lower()
        if email.count("@") != 1 or _ASSET_SUFFIX_RE.search(email):
            continue
        local, _, email_domain = email.partition("@")
        if not local or not _EMAIL_RE.fullmatch(email) or not _own_domain(email_domain, domain):
            continue
        if local in UNUSABLE_LOCAL_PARTS:
            continue
        if email not in out:
            out.append(email)
    return out


def choose_inbox(emails: list[str]) -> str | None:
    """One address per company: the most purchasing-relevant inbox by
    PREFERRED_ORDER; an address not in that list (e.g. a person's name) comes
    after the preferred ones, first-seen order breaking ties."""
    if not emails:
        return None
    rank = {name: i for i, name in enumerate(PREFERRED_ORDER)}
    return min(emails, key=lambda e: (rank.get(e.split("@")[0], len(rank)), emails.index(e)))


@dataclass(frozen=True)
class Page:
    status_code: int
    ok: bool
    text: str | None = None
    content_type: str = "text/html"


class PageFetcher(Protocol):
    def fetch(self, url: str) -> Page: ...


class RequestsPageFetcher:
    """The one real fetcher (never used by tests). Network errors are
    returned as a failed Page, never raised past the caller."""

    def __init__(self, timeout_seconds: float = 10.0,
                 user_agent: str = "Mozilla/5.0 (compatible; LeadResearchBot/1.0)"):
        self.timeout_seconds = timeout_seconds
        self.user_agent = user_agent

    def fetch(self, url: str) -> Page:
        import requests

        try:
            resp = requests.get(url, timeout=self.timeout_seconds, headers={"User-Agent": self.user_agent},
                                allow_redirects=True)
        except requests.RequestException as exc:
            return Page(status_code=0, ok=False, text=f"{type(exc).__name__}")
        return Page(status_code=resp.status_code, ok=resp.ok, text=resp.text if resp.ok else None,
                    content_type=resp.headers.get("content-type", ""))


@dataclass
class InboxLookup:
    domain: str
    # found | none_published | robots_unreadable | robots_disallowed_all |
    # transport_failed (no HTTP response at all - DNS/connection/timeout: says
    # nothing about the site, so the caller retries it another day)
    outcome: str
    email: str | None = None
    page_url: str | None = None
    pages_fetched: int = 0
    all_emails: list[str] = field(default_factory=list)


def find_inbox(domain: str, fetcher: PageFetcher, *, sleep: Callable[[float], None] = time.sleep,
               delay_seconds: float = 1.0) -> InboxLookup:
    domain = domain.lower().removeprefix("www.")
    base = f"https://{domain}"
    robots_page = fetcher.fetch(base + "/robots.txt")
    parser = RobotFileParser()
    if robots_page.status_code == 0:
        return InboxLookup(domain, "transport_failed")  # no response: not evidence about the site
    if robots_page.status_code in (404, 410):
        parser.parse([])  # nothing published -> nothing disallowed, by convention
    elif robots_page.ok and robots_page.text is not None:
        parser.parse(robots_page.text.splitlines())
    else:
        return InboxLookup(domain, "robots_unreadable")  # fail closed (CLAUDE.md §10)

    fetched, responded, allowed_any, seen = 0, 0, False, []
    for path in PATHS:
        url = base + path
        if not parser.can_fetch("*", url):
            continue
        allowed_any = True
        sleep(delay_seconds)
        page = fetcher.fetch(url)
        fetched += 1
        responded += page.status_code != 0
        if not page.ok or not page.text or "html" not in (page.content_type or "html").lower():
            continue
        for email in extract_inboxes(page.text, domain):
            if email not in seen:
                seen.append(email)
        chosen = choose_inbox(seen)
        if chosen:
            return InboxLookup(domain, "found", chosen, url, fetched, list(seen))
    if not allowed_any:
        return InboxLookup(domain, "robots_disallowed_all", pages_fetched=fetched)
    if responded == 0:
        return InboxLookup(domain, "transport_failed", pages_fetched=fetched)
    return InboxLookup(domain, "none_published", pages_fetched=fetched)


@dataclass(frozen=True)
class VettedCompany:
    domain: str
    company_name: str | None
    industry: str  # the campaign's canonical industry the homepage was vetted for


def to_raw_lead(company: VettedCompany, email: str, *, country: str = "United States") -> RawLead:
    return RawLead(source=SOURCE, source_record_id=f"{SOURCE}:{company.domain}", email=email,
                   company_name=company.company_name, company_domain=company.domain,
                   industry=company.industry, country=country)


class StaticLeadsAdapter:
    """Hands already-built RawLeads to run_pipeline()."""

    def __init__(self, leads: list[RawLead]):
        self.leads = leads

    def fetch(self) -> SourcingResult:
        return SourcingResult(status=ProviderStatus.AVAILABLE, leads=list(self.leads))
