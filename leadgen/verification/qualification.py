"""Campaign-specific lead qualification (2026-11-19, client-authorized).

One decision per (lead, campaign) - QUALIFIED / REJECTED / NEEDS_REVIEW - made
ONLY from the company's own website (homepage_evidence.HomepageEvidence: head
fields, headings, visible homepage text, one same-site product page) and
schema.org types. Never from the company name, the search keyword, the
provider's industry label or a social-media category - those were the root
cause of irrelevant exports (a "Local Vape Shop" qualified because its title
said "vape" and "shop"; HVAC firms stamped "Toys & Games" by a provider).

Only QUALIFIED may be exported. NEEDS_REVIEW becomes QUALIFIED (or REJECTED)
only through an explicit recorded review (qualification_reviews: decision,
reason, evidence, reviewer) - see record_review() / review_override().

Rules live in config/qualification.yaml; bumping its `version` invalidates
every stored decision.
"""

from __future__ import annotations

import re
import sqlite3
from dataclasses import asdict, dataclass, field
from functools import lru_cache
from pathlib import Path

import yaml

from leadgen.verification.homepage_evidence import ClassifierConfig, HomepageEvidence

QUALIFIED, REJECTED, NEEDS_REVIEW = "QUALIFIED", "REJECTED", "NEEDS_REVIEW"
# own-brand evidence that is about a product LINE, accepted for a business that
# also resells other brands
_OWN_LINE_TERMS = frozenset({"private label", "white label", "own brand", "our own", "house-made", "our blends",
                             "our recipe", "our recipes", "our formula",
                             # a manufacturer making other companies' brands
                             # ("we produce top brands including ...") is a maker
                             "manufacturer", "manufacturers", "manufacturing", "manufactured", "we manufacture",
                             "we make", "our factory", "our facility"})
OUTCOMES = (QUALIFIED, REJECTED, NEEDS_REVIEW)
CONFIG_PATH = Path(__file__).resolve().parents[2] / "config" / "qualification.yaml"


@dataclass(frozen=True)
class CampaignCategory:
    campaign_id: str
    category: str
    specialist: bool
    terms: tuple[str, ...]
    related_terms: tuple[str, ...]
    # 2026-11-20 cross-category protection (config/qualification.yaml):
    strip_phrases: tuple[str, ...] = ()      # removed before matching ("e-cigarette", "tobacco flavor")
    ambiguous_terms: tuple[str, ...] = ()    # ignored when the site is about ambiguous_context ...
    ambiguous_context: tuple[str, ...] = ()  # ... e.g. "tobacco" on an e-liquid site is a flavour


@dataclass(frozen=True)
class QualificationConfig:
    version: int
    campaigns: dict[str, CampaignCategory]
    strong_product_terms: tuple[str, ...]
    strong_product_schema_types: frozenset[str]
    own_brand_terms: tuple[str, ...]
    maker_terms: tuple[str, ...]
    reseller_terms: tuple[str, ...]
    weak_reseller_terms: tuple[str, ...]
    institution_terms: tuple[str, ...]
    institution_schema_types: frozenset[str]
    nonprofit_terms: tuple[str, ...]
    service_terms: tuple[str, ...]
    service_schema_types: frozenset[str]
    # 2026-12-08 review holds (config/qualification.yaml)
    generic_use_country_tlds: frozenset[str] = frozenset()
    equipment_maker_terms: tuple[str, ...] = ()
    placeholder_terms: tuple[str, ...] = ()
    banner_strip_phrases: tuple[str, ...] = ()


def load_qualification_config(path: Path = CONFIG_PATH, classifier: ClassifierConfig | None = None,
                              industries_by_campaign: dict[str, list[str]] | None = None) -> QualificationConfig:
    """`classifier` supplies the shared service vocabulary and the per-industry
    product vocabulary used by broad campaigns (industry_vocabulary: true) for
    the industries listed in `industries_by_campaign` (campaign industry_in)."""
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    classifier = classifier or ClassifierConfig()
    industries_by_campaign = industries_by_campaign or {}
    camps = {}
    for cid, c in (data.get("campaigns") or {}).items():
        terms = [str(t) for t in c.get("terms") or []]
        if c.get("industry_vocabulary"):
            for industry in industries_by_campaign.get(cid, []):
                terms += classifier.industry_terms.get(industry, [])
        tup = lambda k: tuple(str(t) for t in c.get(k) or [])  # noqa: E731
        camps[cid] = CampaignCategory(cid, str(c.get("category", cid)), bool(c.get("specialist")),
                                      tuple(dict.fromkeys(terms)), tup("related_terms"), tup("strip_phrases"),
                                      tup("ambiguous_terms"), tup("ambiguous_context"))
    lst = lambda k: tuple(str(t) for t in data.get(k) or [])  # noqa: E731
    return QualificationConfig(
        version=int(data.get("version", 1)), campaigns=camps,
        strong_product_terms=lst("strong_product_terms"),
        strong_product_schema_types=frozenset(lst("strong_product_schema_types")),
        own_brand_terms=lst("own_brand_terms"), maker_terms=lst("maker_terms"), reseller_terms=lst("reseller_terms"),
        weak_reseller_terms=lst("weak_reseller_terms"),
        institution_terms=lst("institution_terms"),
        institution_schema_types=frozenset(lst("institution_schema_types")),
        nonprofit_terms=lst("nonprofit_terms"),
        service_terms=tuple(dict.fromkeys([*classifier.service_terms, *lst("extra_service_terms")])),
        service_schema_types=frozenset(classifier.service_schema_types),
        generic_use_country_tlds=frozenset(t.lower() for t in lst("generic_use_country_tlds")),
        equipment_maker_terms=lst("equipment_maker_terms"),
        placeholder_terms=lst("placeholder_terms"),
        banner_strip_phrases=lst("banner_strip_phrases"),
    )


@lru_cache(maxsize=64)
def default_config(industries_key: tuple[tuple[str, tuple[str, ...]], ...] = ()) -> QualificationConfig:
    from leadgen.verification.homepage_evidence import load_classifier_config

    classifier = load_classifier_config(CONFIG_PATH.parent / "homepage_classifier.yaml")
    return load_qualification_config(CONFIG_PATH, classifier, {k: list(v) for k, v in industries_key})


def config_for_campaigns(campaigns) -> QualificationConfig:
    key = tuple(sorted((c.campaign_id, tuple(c.icp_rules.industry_in or ())) for c in campaigns))
    return default_config(key)


# --- matching ------------------------------------------------------------------------------


def _norm(text: str) -> str:
    """Lower-case; hyphens/slashes/quotes become spaces; sentence and UI
    separators (. ! ? ; : | •) become a hard boundary "~" that no phrase can
    span - real case: "leather. tobacco. shop by category" on a skincare
    brand's menu must not read as "tobacco shop"."""
    t = re.sub(r"(?<!\d)[.!?;:|•·]+|[.!?;:|•·]+(?!\d)", " ~ ", (text or "").lower())
    return re.sub(r"\s+", " ", re.sub(r"[-_/,()\"'“”’]+", " ", t)).strip()


@lru_cache(maxsize=4096)
def _pattern(term: str) -> re.Pattern:
    words = _norm(term).split()
    # a plural "s"/"es" on the last word is the same term ("health clubs", "soaps")
    return re.compile(r"(?<![a-z0-9])" + r"\s+".join(re.escape(w) for w in words) + r"(?:s|es)?(?![a-z0-9])")


def find_terms(terms, text: str) -> list[str]:
    t = _norm(text)
    return [term for term in terms if term and _norm(term) and _pattern(term).search(t)]


@lru_cache(maxsize=256)
def _singular_pattern(term: str) -> re.Pattern:
    words = _norm(term).split()
    return re.compile(r"(?<![a-z0-9])" + r"\s+".join(re.escape(w) for w in words) + r"(?![a-z0-9])")


def find_self_description_terms(terms, text: str) -> list[str]:
    """Singular matches only. An organisation describes ITSELF in the singular
    ("we are a nonprofit", "a 501(c)(3)"); the plural names other
    organisations it donates to or serves. Real case 2026-12-03:
    thelegionofbloom.com, a cannabis brand, says it donates proceeds "to
    environmental non-profits" and was auto-rejected as a nonprofit."""
    t = _norm(text)
    return [term for term in terms if term and _norm(term) and _singular_pattern(term).search(t)]


def snippet(term: str, text: str, width: int = 70) -> str:
    t = re.sub(r"\s+", " ", text or "")
    m = re.search(r"(?<![A-Za-z0-9])" + r"[\s\-]+".join(re.escape(w) for w in _norm(term).split()) + r"(?![A-Za-z0-9])",
                  t, re.IGNORECASE)
    if not m:
        return ""
    a, b = max(0, m.start() - width), min(len(t), m.end() + width)
    return ("..." if a else "") + t[a:b].strip() + ("..." if b < len(t) else "")


@lru_cache(maxsize=4096)
def _own_pattern(term: str) -> re.Pattern | None:
    words = _norm(term).split()
    if not words:
        return None
    return re.compile(r"(?<![a-z0-9])our(\s+[a-z0-9]+){0,2}\s+" + r"\s+".join(re.escape(w) for w in words)
                      + r"(?:s|es)?(?![a-z0-9])")


def _own_category_phrases(category_terms, text: str) -> list[str]:
    """'our hand-poured soy candles' - the site calling the category's
    products its own."""
    t = _norm(text)
    return [f"our ... {term}" for term in category_terms if (p := _own_pattern(term)) is not None and p.search(t)]


# --- decision ------------------------------------------------------------------------------


@dataclass
class QualificationDecision:
    campaign_id: str
    outcome: str  # QUALIFIED | REJECTED | NEEDS_REVIEW
    reason: str
    business_type: str = "unknown"  # manufacturer_brand | private_label_retailer | reseller_retailer | service |
    #                                 institution | nonprofit | product_business_unconfirmed | unknown
    product_category: str = ""
    category_hits: list[str] = field(default_factory=list)
    related_hits: list[str] = field(default_factory=list)
    product_hits: list[str] = field(default_factory=list)
    own_brand_hits: list[str] = field(default_factory=list)
    reseller_hits: list[str] = field(default_factory=list)
    service_hits: list[str] = field(default_factory=list)
    institution_hits: list[str] = field(default_factory=list)
    evidence_urls: list[str] = field(default_factory=list)
    snippets: dict[str, str] = field(default_factory=dict)
    config_version: int = 0
    reviewed: bool = False

    def to_dict(self) -> dict:
        return asdict(self)


def qualify(ev: HomepageEvidence, campaign_id: str, config: QualificationConfig) -> QualificationDecision:
    cat = config.campaigns.get(campaign_id)
    d = QualificationDecision(campaign_id, NEEDS_REVIEW, "", config_version=config.version,
                              product_category=cat.category if cat else "")
    if cat is None:
        d.reason = f"no qualification category configured for {campaign_id}"
        return d
    if ev.status != "ok":
        d.reason = f"company website could not be verified ({ev.status}: {ev.detail})"
        return d
    if ev.extract_version < 2:
        d.reason = "only pre-2026-11-19 head-only evidence available - needs a fresh read of the site"
        return d
    home = f"https://{ev.domain}/"
    d.evidence_urls = [home] + ([ev.product_page_url] if ev.product_page_url else [])
    head, full = ev.head_text(), ev.full_text()
    types = set(ev.schema_types)
    if not full.strip() and not types:
        d.reason = "the website shows no readable text (e.g. JavaScript-only) - nothing to verify"
        return d

    # what the organisation calls ITSELF (title + descriptions) - headings like
    # "for schools" describe customers, not the business
    d.institution_hits = find_terms(config.institution_terms, ev.text()) + sorted(types & config.institution_schema_types)
    nonprofit = find_self_description_terms(config.nonprofit_terms, full)
    service_head = find_terms(config.service_terms, head) + sorted(types & config.service_schema_types)
    d.service_hits = service_head
    # cross-category protection: phrases that only LOOK like this category
    # ("e-cigarette", "tobacco flavor") are removed, and an ambiguous word
    # ("tobacco") does not count on a site about another category (e-liquid)
    cat_text = _norm(full)
    for phrase in (*config.banner_strip_phrases, *cat.strip_phrases):
        cat_text = _pattern(phrase).sub(" ~ ", cat_text)
    category_terms = list(cat.terms)
    if cat.ambiguous_terms and find_terms(cat.ambiguous_context, cat_text):
        category_terms = [t for t in category_terms if t not in cat.ambiguous_terms]
        d.snippets["ambiguous_ignored"] = ", ".join(find_terms(cat.ambiguous_terms, cat_text))[:200]
    d.category_hits = find_terms(category_terms, cat_text)
    d.related_hits = [t for t in find_terms(cat.related_terms, cat_text) if t not in d.category_hits]
    d.product_hits = find_terms(config.strong_product_terms, full) + sorted(types & config.strong_product_schema_types)
    if ev.product_page_url and ev.product_page_text:
        d.product_hits.append("product listing page")
    d.own_brand_hits = find_terms(config.own_brand_terms, full) + _own_category_phrases(category_terms, cat_text)
    d.reseller_hits = find_terms(config.reseller_terms, full)
    weak_reseller = [t for t in find_terms(config.weak_reseller_terms, full) if t not in d.reseller_hits]
    for label, hits in (("category", d.category_hits), ("own_brand", d.own_brand_hits), ("reseller", d.reseller_hits),
                        ("service", d.service_hits), ("institution", d.institution_hits), ("product", d.product_hits)):
        for h in hits[:2]:
            s = snippet(h.replace("our ... ", ""), full)
            if s:
                d.snippets[f"{label}:{h}"] = s[:200]
    # a stated making claim, or the site calling the category's products its
    # own, is product evidence even without an online shop
    makes = [h for h in d.own_brand_hits if h in config.maker_terms or h.startswith("our ... ")]
    product_evidence = bool(d.product_hits or makes)

    # 1. organisations that never buy product packaging
    if nonprofit or (types & {"NGO"}):
        d.business_type, d.outcome = "nonprofit", REJECTED
        d.reason = "nonprofit / charity - no product packaging need"
        return d
    if d.institution_hits and not (d.own_brand_hits and product_evidence and d.category_hits):
        d.business_type, d.outcome = "institution", REJECTED
        d.reason = f"school / institution / public body ({', '.join(d.institution_hits[:3])})"
        return d
    # 2. service businesses (what the site says it IS)
    if service_head and not product_evidence:
        d.business_type, d.outcome = "service", REJECTED
        d.reason = f"service business, no product evidence ({', '.join(service_head[:3])})"
        return d
    # 3. resellers of other brands: a business that carries other brands needs
    # ownership evidence about THIS category ("our cigars", private label) -
    # a generic craft word ("handcrafted glass") does not make it a brand owner
    own_line = [h for h in d.own_brand_hits if h.startswith("our ... ") or h in _OWN_LINE_TERMS]
    if not d.reseller_hits and weak_reseller and not own_line:
        d.business_type = "multi_brand_unclear"
        d.reseller_hits = weak_reseller
        d.reason = (f"lists several brands ({', '.join(weak_reseller[:2])}) - unclear whether they are its own "
                    f"or resold")
        return d
    if d.reseller_hits and not own_line:
        d.business_type, d.outcome = "reseller_retailer", REJECTED
        d.reason = f"retailer of other companies' brands, no own-brand/private-label evidence " \
                   f"({', '.join(d.reseller_hits[:3])})"
        return d
    d.business_type = ("private_label_retailer" if d.reseller_hits else "manufacturer_brand") if d.own_brand_hits \
        else "product_business_unconfirmed"
    # 4. campaign category relevance
    if not d.category_hits:
        if d.related_hits:
            d.reason = f"products only adjacent to {cat.category} ({', '.join(d.related_hits[:3])}) - relevance unclear"
            return d
        if cat.specialist and product_evidence:
            d.outcome = REJECTED
            d.reason = f"sells products, but none related to {cat.category}"
            return d
        d.reason = f"no evidence of products relevant to {cat.category}"
        return d
    if service_head:
        d.reason = f"mixed evidence: service business terms ({', '.join(service_head[:3])}) and products"
        return d
    if not product_evidence:
        d.reason = "category words on the site but no product catalogue / shop evidence"
        return d
    if not d.own_brand_hits:
        d.reason = "sells relevant products, but own-brand / manufacturing evidence is missing"
        return d
    hold = _review_hold(ev, d, head, own_line, config)
    if hold:
        d.reason = hold
        return d
    d.outcome = QUALIFIED
    d.reason = (f"own-brand evidence ({', '.join(d.own_brand_hits[:2])}), product evidence "
                f"({', '.join(d.product_hits[:2])}) and {cat.category} products ({', '.join(d.category_hits[:3])})")
    return d


def _review_hold(ev: HomepageEvidence, d: QualificationDecision, head: str, own_line: list[str],
                 config: QualificationConfig) -> str | None:
    """2026-12-08 (client-approved): reasons a decision that would otherwise be
    QUALIFIED is held as NEEDS_REVIEW instead - real auto-exported poor fits
    from the first re-verify run (G.D S.p.A., Pan-Oston, U.S. Cage, Verve
    Candles, StogieBoys, a "Launching Soon" page). Only ever downgrades
    QUALIFIED to NEEDS_REVIEW, so a reviewer can still release a real buyer."""
    tld = (ev.domain or "").rsplit(".", 1)[-1].lower()
    if len(tld) == 2 and tld not in config.generic_use_country_tlds:
        d.snippets["country_domain"] = ev.domain
        return f"company website is on a non-US country domain (.{tld}) - campaigns target the USA only"
    placeholder = find_terms(config.placeholder_terms, head)
    if placeholder:
        return f"placeholder website ({', '.join(placeholder[:2])}) - no operating business shown"
    equipment = find_terms(config.equipment_maker_terms, head)
    if equipment:
        d.snippets["equipment"] = ", ".join(equipment[:4])
        return (f"site describes an equipment / machinery / fixture maker ({', '.join(equipment[:3])}) - "
                f"category words may describe its customers, not its own products")
    if d.reseller_hits and own_line and all(h.startswith("our ... ") for h in own_line):
        return (f"retailer terms ({', '.join(d.reseller_hits[:2])}) and only 'our <products>' wording - "
                f"unclear whether it owns the brand or resells others")
    return None


# --- explicit reviews ----------------------------------------------------------------------


def record_review(conn: sqlite3.Connection, *, lead_id: str, campaign_id: str, decision: str, reason: str,
                  evidence: str, reviewed_by: str) -> None:
    """A human decision on a NEEDS_REVIEW pair. Requires a real reason,
    evidence (URL/snippet) and reviewer - nothing becomes QUALIFIED silently.
    History is append-only; the newest review for the pair wins."""
    from leadgen.common.ids import now_iso

    if decision not in (QUALIFIED, REJECTED):
        raise ValueError("review decision must be QUALIFIED or REJECTED")
    if not all((s or "").strip() for s in (reason, evidence, reviewed_by)):
        raise ValueError("a review needs a reason, evidence and a reviewer")
    with conn:
        conn.execute("INSERT INTO qualification_reviews (lead_id, campaign_id, decision, reason, evidence, reviewed_by, "
                     "created_at) VALUES (?,?,?,?,?,?,?)",
                     (lead_id, campaign_id, decision, reason.strip(), evidence.strip(), reviewed_by.strip(), now_iso()))


def review_override(conn: sqlite3.Connection, lead_id: str, campaign_id: str) -> dict | None:
    row = conn.execute("SELECT decision, reason, evidence, reviewed_by, created_at FROM qualification_reviews "
                       "WHERE lead_id = ? AND campaign_id = ? ORDER BY id DESC LIMIT 1", (lead_id, campaign_id)).fetchone()
    if row is None:
        return None
    return {"decision": row[0], "reason": row[1], "evidence": row[2], "reviewed_by": row[3], "created_at": row[4]}


def apply_review(d: QualificationDecision, review: dict | None) -> QualificationDecision:
    """A review only ever resolves a NEEDS_REVIEW pair, or REJECTS anything;
    it never turns an automatic REJECTED into QUALIFIED (that would need the
    rules changed, not a per-lead override)."""
    if review is None:
        return d
    if review["decision"] == REJECTED or d.outcome == NEEDS_REVIEW:
        d.outcome = review["decision"]
        d.reason = f"manual review by {review['reviewed_by']}: {review['reason']}"
        d.reviewed = True
    return d


def current_decision(conn: sqlite3.Connection, lead, campaign, *,
                     config: QualificationConfig | None = None) -> QualificationDecision:
    """The decision from the LATEST cached website evidence for the lead's
    domain (no network: cache read only) plus any recorded review. Used by the
    export gate so an export always rechecks qualification."""
    from leadgen.verification.homepage_evidence import CACHE_PROVIDER

    config = config or config_for_campaigns([campaign])
    domain = (lead.company_domain or "").strip().lower().removeprefix("www.")
    row = conn.execute("SELECT result_json FROM provider_cache WHERE provider = ? AND cache_key = ? "
                       "ORDER BY id DESC LIMIT 1", (CACHE_PROVIDER, domain)).fetchone() if domain else None
    if row is None:
        d = QualificationDecision(campaign.campaign_id, NEEDS_REVIEW, "no website evidence on record for this company",
                                  config_version=config.version)
    else:
        import json

        d = qualify(HomepageEvidence(**json.loads(row[0])), campaign.campaign_id, config)
    return apply_review(d, review_override(conn, lead.lead_id, campaign.campaign_id))
