# Homepage evidence (2026-10-27) - OFFLINE EVALUATION ONLY, never wired into
# qualification (config/cost_policy.yaml homepage_evidence_live_qualification
# is disabled; nothing in the router or exporter imports this module).
#
# Why it exists: a provider's industry label proved far broader than this
# project's industries (2026-10-25: gyms and urgent care stamped "CBD &
# Wellness", HVAC stamped "Toys & Games"). A company's own homepage is the
# cheapest independent evidence of what it actually is.
#
# Fetching (HomepageFetcher):
#   * ONE GET of the domain's homepage, plus its robots.txt - nothing else:
#     no links followed, no forms, no JavaScript executed, no cookies sent,
#     no credentials, never a login page;
#   * robots.txt respected for our user-agent; unreadable robots.txt (error,
#     timeout, non-404 failure) = the site is NOT verified (uncertain);
#   * 10 s timeout, 200 KB read cap, text/html only;
#   * results cached per domain for 90 days in provider_cache - a domain is
#     never requested twice within the TTL. The cache stores ONLY the four
#     extracted text fields and the fetch status - never the page, headers,
#     cookies or any personal data.
# Extraction keeps only: <title>, meta description, og:description and
# schema.org @type values (JSON-LD and microdata itemtype).
# Classification (classify) -> relevant / irrelevant / uncertain, rules in
# config/homepage_classifier.yaml. `uncertain` never qualifies anything.

from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from pathlib import Path
from urllib.robotparser import RobotFileParser

import yaml

from leadgen.common.text_matching import any_keyword_matches

CACHE_PROVIDER = "homepage_evidence"
# 2026-10-30 conservative retry policy. TEMPORARY failures - HTTP 429
# ("rate_limited"), 5xx / timeouts / connection errors ("fetch_failed") - are
# re-requested only after an exponential backoff (fetch.retry_backoff_hours,
# doubling per attempt) and at most fetch.retry_max_attempts times in all;
# until then the cached failure is returned and no request is made. PERMANENT
# denial - HTTP 401/403 ("access_denied"), robots.txt disallow - is cached
# for cache_days like any other result and never retried early. Neither kind
# is ever evidence: classify() treats every non-"ok" status as uncertain.
TRANSIENT_FETCH_STATUSES = frozenset({"rate_limited", "fetch_failed"})
_DENIED_CODES = frozenset({401, 403})


@dataclass(frozen=True)
class ClassifierConfig:
    timeout_seconds: float = 10.0
    max_bytes: int = 204_800
    cache_days: int = 90
    retry_backoff_hours: float = 6.0
    retry_max_attempts: int = 3
    user_agent: str = "Mozilla/5.0 (compatible; LeadResearchBot/1.0; homepage-evidence)"
    service_terms: list[str] = field(default_factory=list)
    service_schema_types: list[str] = field(default_factory=list)
    product_signal_terms: list[str] = field(default_factory=list)
    product_schema_types: list[str] = field(default_factory=list)
    industry_terms: dict[str, list[str]] = field(default_factory=dict)
    # 2026-11-16 business type (client-authorized Part 4) - see
    # config/homepage_classifier.yaml business_type.
    reseller_terms: list[str] = field(default_factory=list)
    own_brand_terms: list[str] = field(default_factory=list)
    nonprofit_terms: list[str] = field(default_factory=list)
    nonprofit_schema_types: list[str] = field(default_factory=list)


def load_classifier_config(path: Path) -> ClassifierConfig:
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    fetch = data.get("fetch") or {}
    return ClassifierConfig(
        timeout_seconds=float(fetch.get("timeout_seconds", 10)),
        max_bytes=int(fetch.get("max_bytes", 204_800)),
        cache_days=int(fetch.get("cache_days", 90)),
        retry_backoff_hours=max(float(fetch.get("retry_backoff_hours", 6.0)), 1.0),
        retry_max_attempts=max(int(fetch.get("retry_max_attempts", 3)), 1),
        user_agent=str(fetch.get("user_agent", ClassifierConfig.user_agent)),
        service_terms=[str(t) for t in data.get("service_terms") or []],
        service_schema_types=[str(t) for t in data.get("service_schema_types") or []],
        product_signal_terms=[str(t) for t in data.get("product_signal_terms") or []],
        product_schema_types=[str(t) for t in data.get("product_schema_types") or []],
        industry_terms={str(k): [str(t) for t in v or []] for k, v in (data.get("industry_terms") or {}).items()},
        reseller_terms=[str(t) for t in (data.get("business_type") or {}).get("reseller_terms") or []],
        own_brand_terms=[str(t) for t in (data.get("business_type") or {}).get("own_brand_terms") or []],
        nonprofit_terms=[str(t) for t in (data.get("business_type") or {}).get("nonprofit_terms") or []],
        nonprofit_schema_types=[str(t) for t in (data.get("business_type") or {}).get("nonprofit_schema_types") or []],
    )


@dataclass
class HomepageEvidence:
    domain: str
    # ok | robots_disallowed | robots_unreadable | access_denied | rate_limited | fetch_failed | not_html | no_domain
    status: str
    detail: str = ""
    title: str = ""
    meta_description: str = ""
    og_description: str = ""
    schema_types: list[str] = field(default_factory=list)
    fetched_at: str = ""
    attempts: int = 0  # requests made so far for a TEMPORARY failure (0 for any other status)
    retry_after: str = ""  # temporary failure: no new request before this time
    # 2026-11-19 extraction v2 (client-authorized qualification overhaul):
    # the company's own public page text, clipped - headings, visible body
    # text, product-listing links, and ONE same-site product listing page.
    # A row cached before v2 has extract_version 1 and is re-read once.
    headings: list[str] = field(default_factory=list)
    body_text: str = ""
    product_links: list[str] = field(default_factory=list)
    product_page_url: str = ""
    product_page_text: str = ""
    extract_version: int = 1

    def text(self) -> str:
        return " | ".join(t for t in (self.title, self.meta_description, self.og_description) if t)

    def head_text(self) -> str:
        """Title, descriptions and headings - what the site says it IS."""
        return " | ".join(t for t in (self.text(), " | ".join(self.headings)) if t)

    def full_text(self) -> str:
        return " | ".join(t for t in (self.head_text(), self.body_text, self.product_page_text) if t)


EXTRACT_VERSION = 2
_SKIP_TAGS = frozenset({"script", "style", "noscript", "svg", "template", "head", "iframe"})
_HEADING_TAGS = frozenset({"h1", "h2", "h3"})
_BODY_CHAR_CAP = 6000  # raw visible text collected; clipped again before storing
# a link whose path looks like the site's own product listing
_PRODUCT_LINK_RE = re.compile(r"/(shop|products?|collections?|store|catalog(ue)?|our-products|all-products)(/|$|\?)",
                              re.IGNORECASE)


class _HeadExtractor(HTMLParser):
    """Collects the head fields (title, descriptions, schema @type), the
    h1-h3 headings, the visible body text and product-listing links. Scripts,
    styles and forms are never executed or kept (JSON-LD is parsed for @type
    only)."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.title, self.meta_description, self.og_description = "", "", ""
        self.schema_types: list[str] = []
        self._in_title = False
        self._in_jsonld = False
        self._jsonld_buf: list[str] = []
        self.headings: list[str] = []
        self.product_links: list[str] = []
        self._body: list[str] = []
        self._body_len = 0
        self._skip_depth = 0
        self._heading_buf: list[str] | None = None

    def handle_starttag(self, tag, attrs):
        a = {k.lower(): (v or "") for k, v in attrs}
        if tag in _SKIP_TAGS and tag != "head":
            self._skip_depth += 1
        if tag in _HEADING_TAGS:
            self._heading_buf = []
        if tag == "a":
            href = a.get("href", "").strip()
            if href and _PRODUCT_LINK_RE.search(href) and href not in self.product_links and len(self.product_links) < 10:
                self.product_links.append(href)
        if tag == "title" and not self.title:
            self._in_title = True
        elif tag == "meta":
            name, prop = a.get("name", "").lower(), a.get("property", "").lower()
            if name == "description" and not self.meta_description:
                self.meta_description = a.get("content", "").strip()
            elif prop == "og:description" and not self.og_description:
                self.og_description = a.get("content", "").strip()
        elif tag == "script" and a.get("type", "").lower() == "application/ld+json":
            self._in_jsonld, self._jsonld_buf = True, []
        if "itemtype" in a:
            for itemtype in a["itemtype"].split():
                self._add_type(itemtype.rstrip("/").rsplit("/", 1)[-1])

    def handle_endtag(self, tag):
        if tag in _SKIP_TAGS and tag != "head" and self._skip_depth:
            self._skip_depth -= 1
        if tag in _HEADING_TAGS and self._heading_buf is not None:
            text = re.sub(r"\s+", " ", " ".join(self._heading_buf)).strip()
            if text and text not in self.headings and len(self.headings) < 20:
                self.headings.append(text[:150])
            self._heading_buf = None
        if tag == "title":
            self._in_title = False
        elif tag == "script" and self._in_jsonld:
            self._in_jsonld = False
            try:
                self._collect_types(json.loads("".join(self._jsonld_buf)))
            except ValueError:
                pass

    def handle_data(self, data):
        if self._in_title:
            self.title = (self.title + data).strip()
        elif self._in_jsonld:
            self._jsonld_buf.append(data)
        elif not self._skip_depth:
            chunk = data.strip()
            if not chunk:
                return
            if self._heading_buf is not None:
                self._heading_buf.append(chunk)
            if self._body_len < _BODY_CHAR_CAP:
                self._body.append(chunk)
                self._body_len += len(chunk) + 1

    def body_text(self) -> str:
        return re.sub(r"\s+", " ", " ".join(self._body)).strip()

    def _add_type(self, value):
        value = str(value).strip()
        if value and value not in self.schema_types and len(self.schema_types) < 20:
            self.schema_types.append(value)

    def _collect_types(self, node, depth=0):
        if depth > 6:
            return
        if isinstance(node, list):
            for item in node:
                self._collect_types(item, depth + 1)
        elif isinstance(node, dict):
            t = node.get("@type")
            for v in (t if isinstance(t, list) else [t]):
                if isinstance(v, str):
                    self._add_type(v.rsplit("/", 1)[-1])
            for key in ("@graph", "mainEntity", "itemListElement"):
                if key in node:
                    self._collect_types(node[key], depth + 1)


# Contact details are never stored: emails and phone numbers are removed
# from every kept text field (2026-11-19, body text is now kept).
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+'-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_PHONE_RE = re.compile(r"(?:\+?\d[\s().-]*){7,}")


def scrub_contact_details(text: str) -> str:
    return _PHONE_RE.sub(" ", _EMAIL_RE.sub(" ", text or ""))


def extract_evidence(domain: str, html_text: str) -> HomepageEvidence:
    parser = _HeadExtractor()
    try:
        parser.feed(html_text)
    except Exception:  # noqa: BLE001 - malformed HTML: keep whatever was collected
        pass
    clip = lambda s: re.sub(r"\s+", " ", scrub_contact_details(s))[:300]  # noqa: E731
    return HomepageEvidence(domain=domain, status="ok", title=clip(parser.title),
                            meta_description=clip(parser.meta_description),
                            og_description=clip(parser.og_description), schema_types=parser.schema_types,
                            headings=[clip(h)[:150] for h in parser.headings],
                            body_text=re.sub(r"\s+", " ", scrub_contact_details(parser.body_text())).strip()[:3000],
                            product_links=parser.product_links, extract_version=EXTRACT_VERSION)


def _product_page_url(domain: str, links: list[str]) -> str:
    """The first product-listing link that stays on the company's own site."""
    from urllib.parse import urljoin, urlparse

    base = f"https://{domain}/"
    for href in links:
        url = urljoin(base, href)
        host = (urlparse(url).hostname or "").lower().removeprefix("www.")
        if urlparse(url).scheme in ("http", "https") and host == domain and urlparse(url).path not in ("", "/"):
            return url.split("#", 1)[0]
    return ""


class RequestsHomepageTransport:
    """The one real transport: bounded GETs via `requests` (streamed, so the
    200 KB cap is enforced while reading). Tests inject a fake."""

    def __init__(self, config: ClassifierConfig):
        self.config = config

    def get(self, url: str) -> tuple[int, str, str]:
        """-> (status_code, content_type, text). Raises OSError on transport failure."""
        import requests

        try:
            with requests.get(url, timeout=self.config.timeout_seconds, stream=True, allow_redirects=True,
                              headers={"User-Agent": self.config.user_agent, "Accept": "text/html,text/plain"}) as r:
                chunks, total = [], 0
                for chunk in r.iter_content(8192):
                    chunks.append(chunk)
                    total += len(chunk)
                    if total >= self.config.max_bytes:
                        break
                body = b"".join(chunks)[: self.config.max_bytes]
                text = body.decode(r.encoding or "utf-8", errors="replace")
                return r.status_code, r.headers.get("Content-Type", ""), text
        except requests.exceptions.RequestException as exc:
            raise OSError(f"{type(exc).__name__}") from exc


class HomepageFetcher:
    def __init__(self, conn: sqlite3.Connection, config: ClassifierConfig, transport=None, now=None):
        self.conn, self.config = conn, config
        self.transport = transport or RequestsHomepageTransport(config)
        self._now = now or (lambda: datetime.now(timezone.utc))
        self.network_requests = 0

    def _cached(self, domain: str) -> HomepageEvidence | None:
        row = self.conn.execute(
            "SELECT result_json, fetched_at FROM provider_cache WHERE provider = ? AND cache_key = ? "
            "ORDER BY id DESC LIMIT 1", (CACHE_PROVIDER, domain),
        ).fetchone()
        if not row:
            return None
        fetched = datetime.fromisoformat(row[1])
        if self._now() - fetched > timedelta(days=self.config.cache_days):
            return None
        return HomepageEvidence(**json.loads(row[0]))

    def _store(self, ev: HomepageEvidence) -> None:
        with self.conn:
            self.conn.execute(
                "INSERT INTO provider_cache (provider, cache_key, status, result_json, fetched_at) VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(provider, cache_key) DO UPDATE SET status = excluded.status, "
                "result_json = excluded.result_json, fetched_at = excluded.fetched_at",
                (CACHE_PROVIDER, ev.domain, ev.status, json.dumps(asdict(ev)), ev.fetched_at),
            )

    def fetch(self, domain: str | None) -> HomepageEvidence:
        domain = (domain or "").strip().lower().removeprefix("www.")
        if not domain or "/" in domain or " " in domain:
            return HomepageEvidence(domain=domain, status="no_domain", detail="no usable company domain")
        cached = self._cached(domain)
        if cached is not None and cached.status == "ok" and cached.extract_version < EXTRACT_VERSION:
            cached = None  # 2026-11-19: head-only evidence from before v2 is re-read once (free, robots-checked)
        previous_attempts = 0
        if cached is not None:
            if cached.status not in TRANSIENT_FETCH_STATUSES:
                return cached
            previous_attempts = max(cached.attempts, 1)
            if previous_attempts >= self.config.retry_max_attempts:
                return cached  # retry limit reached - stays unconfirmed until the cache expires
            # a row cached before 2026-10-30 has no retry_after: its backoff runs from its fetch time
            retry_after = cached.retry_after or (
                (datetime.fromisoformat(cached.fetched_at) + timedelta(hours=self.config.retry_backoff_hours))
                .isoformat() if cached.fetched_at else "")
            if retry_after and self._now() < datetime.fromisoformat(retry_after):
                return cached  # still backing off - no request
        ev = self._fetch_uncached(domain)
        now = self._now()
        ev.fetched_at = now.isoformat()
        if ev.status in TRANSIENT_FETCH_STATUSES:
            ev.attempts = previous_attempts + 1
            backoff = timedelta(hours=self.config.retry_backoff_hours * 2 ** (ev.attempts - 1))
            ev.retry_after = (now + backoff).isoformat()
        self._store(ev)
        return ev

    def _fetch_uncached(self, domain: str) -> HomepageEvidence:
        base = f"https://{domain}"
        try:
            self.network_requests += 1
            code, _, robots_text = self.transport.get(base + "/robots.txt")
        except OSError as exc:
            # temporary (timeout / connection / TLS) - the homepage is never fetched without robots.txt
            return HomepageEvidence(domain, "fetch_failed", f"robots.txt request failed ({exc})")
        parser = RobotFileParser()
        if code == 404 or code == 410:
            parser.parse([])
        elif 200 <= code < 300:
            parser.parse(robots_text.splitlines())
        elif code == 429:
            return HomepageEvidence(domain, "rate_limited", "robots.txt HTTP 429")
        elif code in _DENIED_CODES:
            return HomepageEvidence(domain, "access_denied", f"robots.txt HTTP {code}")
        elif code >= 500:
            return HomepageEvidence(domain, "fetch_failed", f"robots.txt HTTP {code}")
        else:
            return HomepageEvidence(domain, "robots_unreadable", f"robots.txt HTTP {code}")
        if not parser.can_fetch(self.config.user_agent, base + "/"):
            return HomepageEvidence(domain, "robots_disallowed", "robots.txt disallows the homepage for our agent")
        try:
            self.network_requests += 1
            code, ctype, html_text = self.transport.get(base + "/")
        except OSError as exc:
            return HomepageEvidence(domain, "fetch_failed", f"homepage request failed ({exc})")
        if code == 429:
            return HomepageEvidence(domain, "rate_limited", "homepage HTTP 429")
        if code in _DENIED_CODES:
            return HomepageEvidence(domain, "access_denied", f"homepage HTTP {code}")
        if not 200 <= code < 300:
            return HomepageEvidence(domain, "fetch_failed", f"homepage HTTP {code}")
        if ctype and "html" not in ctype.lower():
            return HomepageEvidence(domain, "not_html", f"content-type {ctype}")
        ev = extract_evidence(domain, html_text)
        # 2026-11-19: ONE same-site product listing page, if the homepage links
        # to one and robots.txt allows it. Any failure simply leaves it empty -
        # it is extra evidence, never required for the homepage result.
        url = _product_page_url(domain, ev.product_links)
        if url and parser.can_fetch(self.config.user_agent, url):
            try:
                self.network_requests += 1
                code, ctype, page = self.transport.get(url)
            except OSError:
                return ev
            if 200 <= code < 300 and (not ctype or "html" in ctype.lower()):
                pev = extract_evidence(domain, page)
                ev.product_page_url = url
                ev.product_page_text = " | ".join(
                    t for t in (pev.title, " | ".join(pev.headings), pev.body_text) if t)[:2000]
                ev.schema_types = (ev.schema_types + [t for t in pev.schema_types if t not in ev.schema_types])[:20]
        return ev


@dataclass
class Classification:
    outcome: str  # relevant | irrelevant | uncertain
    reason: str
    service_hits: list[str] = field(default_factory=list)
    industry_hits: list[str] = field(default_factory=list)
    product_hits: list[str] = field(default_factory=list)
    # 2026-11-16: manufacturer_brand | private_label_retailer | reseller_retailer
    # | service | nonprofit | unknown (see business_type())
    business_type: str = "unknown"


def _hits(terms: list[str], text: str) -> list[str]:
    return [t for t in terms if t and any_keyword_matches([t], text)]


def business_type(text: str, schema_types: set[str], service_hits: list[str], config: ClassifierConfig) -> str:
    """Conservative business type from the homepage's own text. Own-brand
    evidence wins over reseller evidence (a shop selling its own private
    label is a packaging buyer); reseller evidence alone means the company
    sells other brands' products and has no shown packaging need."""
    if _hits(config.nonprofit_terms, text) or (schema_types & set(config.nonprofit_schema_types)):
        return "nonprofit"
    own = _hits(config.own_brand_terms, text)
    reseller = _hits(config.reseller_terms, text)
    if own and reseller:
        return "private_label_retailer"
    if own:
        return "manufacturer_brand"
    if reseller:
        return "reseller_retailer"
    if service_hits:
        return "service"
    return "unknown"


def classify(ev: HomepageEvidence, *, industry: str | None, campaign_vocabulary: list[str] | None,
             config: ClassifierConfig) -> Classification:
    """2026-11-16 wrapper: the original product/service decision, then the
    business-type rules - a nonprofit is irrelevant; a reseller with no
    own-brand evidence can never be `relevant` (uncertain - it never
    qualifies); every other type keeps the original outcome."""
    c = _classify_product_evidence(ev, industry=industry, campaign_vocabulary=campaign_vocabulary, config=config)
    if ev.status != "ok":
        return c
    c.business_type = business_type(ev.text(), set(ev.schema_types), c.service_hits, config)
    if c.business_type == "nonprofit":
        c.outcome, c.reason = "irrelevant", "nonprofit / unrelated organisation - no product packaging need"
    elif c.business_type == "reseller_retailer" and c.outcome == "relevant":
        c.outcome = "uncertain"
        c.reason = "retailer of other brands' products with no own-brand/private-label evidence"
    return c


def _classify_product_evidence(ev: HomepageEvidence, *, industry: str | None, campaign_vocabulary: list[str] | None,
                               config: ClassifierConfig) -> Classification:
    """Conservative: `relevant` needs industry/product evidence AND a product
    signal AND no service evidence; service evidence without product
    evidence is `irrelevant`; anything else is `uncertain`."""
    if ev.status != "ok":
        return Classification("uncertain", f"not verified: {ev.status} ({ev.detail})")
    text = ev.text()
    types = set(ev.schema_types)
    if not text and not types:
        return Classification("uncertain", "homepage has no title/description/schema text (e.g. JavaScript-only)")
    service = _hits(config.service_terms, text) + sorted(types & set(config.service_schema_types))
    vocab = campaign_vocabulary if campaign_vocabulary else config.industry_terms.get(industry or "", [])
    industry_hits = _hits(vocab, text)
    product = _hits(config.product_signal_terms, text) + sorted(types & set(config.product_schema_types))
    if service and not industry_hits:
        return Classification("irrelevant", "service/venue business with no product evidence for its industry",
                              service, industry_hits, product)
    if service:
        return Classification("uncertain", "mixed evidence: service terms AND industry product terms",
                              service, industry_hits, product)
    if not vocab:
        return Classification("uncertain", f"no product vocabulary configured for industry {industry!r}",
                              service, industry_hits, product)
    if industry_hits and product:
        return Classification("relevant", "industry product terms plus a product/shop signal, no service evidence",
                              service, industry_hits, product)
    if industry_hits:
        return Classification("uncertain", "industry terms but no product/shop signal", service, industry_hits, product)
    return Classification("uncertain", "no evidence for the lead's industry on the homepage", service, industry_hits,
                          product)
