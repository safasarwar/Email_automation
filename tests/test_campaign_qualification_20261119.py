"""2026-11-19 (client-authorized) campaign-specific qualification:
QUALIFIED / REJECTED / NEEDS_REVIEW per (lead, campaign), from the company's
own website only. Offline - pages are fixtures, no network."""

from __future__ import annotations

import dataclasses
import json

import pytest

from leadgen.verification.homepage_evidence import CACHE_PROVIDER, HomepageEvidence, extract_evidence
from leadgen.verification.qualification import (
    NEEDS_REVIEW, QUALIFIED, REJECTED, apply_review, config_for_campaigns, qualify, record_review, review_override)
from tests.test_business_relevance_20261030 import CAMPAIGNS

BY_ID = {c.campaign_id: c for c in CAMPAIGNS}
CONF = config_for_campaigns([c for c in CAMPAIGNS if c.require_business_evidence])


def page(domain, title, *, desc="", headings=(), body="", schema=None, product_page=""):
    ld = f'<script type="application/ld+json">{json.dumps({"@type": schema})}</script>' if schema else ""
    hs = "".join(f"<h2>{h}</h2>" for h in headings)
    html = (f"<html><head><title>{title}</title><meta name='description' content='{desc}'>{ld}</head>"
            f"<body><h1>{title}</h1>{hs}<p>{body}</p></body></html>")
    ev = extract_evidence(domain, html)
    if product_page:
        ev.product_page_url, ev.product_page_text = f"https://{domain}/collections/all", product_page
    return ev


def outcome(ev, camp):
    return qualify(ev, camp, CONF).outcome


# --- legitimate buyers stay qualified -----------------------------------------------------

CANDLE_BRAND = page("pennandbeech.com", "Soy-Blend Candles and Custom Fragrances | Penn & Beech Candle Co.",
                    desc="Hand poured soy candles made in Pennsylvania.", headings=["Shop All Candles", "Best Sellers"],
                    body="Our hand-poured soy candles are made in small batches. Add to cart. Free shipping over $50.")
SOAP_BRAND = page("oregonsoapcompany.com", "Oregon Soap Company | Certified Organic Artisan Crafted",
                  desc="Handmade organic bar soap and body wash", headings=["Shop Now", "Our Soaps"],
                  body="We make every bar soap by hand in our Portland facility. Add to cart.")
ELIQUID_MAKER = page("vapeonliquids.com", "Vape On Wholesale: E-Liquid Manufacturer",
                     desc="Premium e-liquid and nicotine salts manufactured in the USA",
                     headings=["Our E-Liquids", "Wholesale"], body="We manufacture our e-liquids in-house. Shop all flavors.")
CIGAR_MAKER = page("cavaliercigar.com", "Cavalier Cigar - Premium Handmade Cigars",
                   desc="Handcrafted premium cigars rolled in our own factory", headings=["Shop All Cigars"],
                   body="Our cigars are hand rolled. Add to cart.")
PRIVATE_LABEL = page("goodhomeco.com", "Good Home Co. | Candles, Room Sprays & Home Care",
                     desc="Our own line of candles plus brands we carry", headings=["Shop Now"],
                     body="Our signature candles are poured in our studio, and we carry gifts from top brands. Add to cart.")


def test_real_brands_qualify_for_their_own_category():
    assert outcome(CANDLE_BRAND, "camp-07") == QUALIFIED
    assert outcome(SOAP_BRAND, "camp-08") == QUALIFIED
    assert outcome(ELIQUID_MAKER, "camp-05") == QUALIFIED
    assert outcome(CIGAR_MAKER, "camp-06") == QUALIFIED


def test_a_retailer_with_its_own_private_label_is_not_rejected_for_being_a_retailer():
    d = qualify(PRIVATE_LABEL, "camp-07", CONF)
    assert d.outcome == QUALIFIED and d.business_type == "private_label_retailer"


def test_broad_campaigns_accept_a_relevant_product_brand():
    for camp in ("camp-01", "camp-02", "camp-03", "camp-04"):
        assert outcome(CANDLE_BRAND, camp) == QUALIFIED, camp


def test_each_campaign_is_assessed_on_its_own():
    """A soap brand is a soap-packaging buyer - not a candle, cigarette or
    e-liquid packaging buyer."""
    assert outcome(SOAP_BRAND, "camp-08") == QUALIFIED
    for camp in ("camp-05", "camp-06", "camp-07"):
        assert outcome(SOAP_BRAND, camp) == REJECTED, camp


def test_decision_stores_evidence_urls_snippets_type_category_and_reason():
    d = qualify(CANDLE_BRAND, "camp-07", CONF)
    assert d.evidence_urls == ["https://pennandbeech.com/"]
    assert d.product_category == "candle packaging" and d.business_type == "manufacturer_brand"
    assert any(k.startswith("category:") for k in d.snippets) and d.reason
    assert d.config_version == CONF.version


# --- false positives that previously got through ------------------------------------------

@pytest.mark.parametrize("ev,camp,why", [
    (page("redstarvapor.com", "Red Star Vapor & Smoke | Local Vape Shop - Vapes & Pouches",
          body="Top brands of vapes, e-liquid and pouches. Shop now."), "camp-05", "vape shop reselling brands"),
    (page("vapesocietysupplies.com", "Online Vape Shop for Vape Juice & Vapes | Vape Society Supply",
          body="Shop by brand. All major brands of vape juice. Add to cart."), "camp-05", "online vape shop"),
    (page("augustacigars.com", "Top Shelf Cigar & Tobacco Shoppe - Augusta's Best Cigar Shop",
          body="Largest selection of premium cigars from leading brands."), "camp-06", "cigar shop reseller"),
    (page("eastsidetobacco.com", "East Side Tobacco - Tobacco Shop - Saint Paul",
          body="Cigarettes, cigars and smoking accessories. We carry all the popular brands."), "camp-06", "tobacco shop"),
])
def test_retailers_selling_only_other_brands_are_rejected(ev, camp, why):
    d = qualify(ev, camp, CONF)
    assert d.outcome == REJECTED and d.business_type == "reseller_retailer", why


@pytest.mark.parametrize("ev,camp", [
    (page("brightmarketing.com", "Bright Marketing Agency | Branding for Candle Brands",
          desc="Digital marketing agency helping candle and soap brands grow", headings=["Our Services"]), "camp-07"),
    (page("acmeconsulting.com", "Acme Consulting - Supply Chain Consultancy",
          desc="Consulting for consumer product brands", body="Our services include packaging strategy."), "camp-02"),
    (page("24ehealthclubs.com", "24e Health Clubs | Gym & Fitness Center",
          desc="Membership gym with classes", schema="HealthClub"), "camp-04"),
    (page("allsouthurgentcare.com", "All South Urgent Care - Walk-in Clinic",
          desc="Urgent care for patients of all ages", schema="MedicalClinic"), "camp-04"),
    (page("soaponarope.com", "Soap on a Rope - Pressure Washing & Window Cleaning",
          desc="Window cleaning and pressure washing services"), "camp-08"),
    (page("elementsmassage.com", "Elements Therapeutic Massage", desc="Book an appointment for massage therapy"),
     "camp-02"),
])
def test_service_businesses_agencies_consultancies_and_healthcare_are_rejected(ev, camp):
    d = qualify(ev, camp, CONF)
    assert d.outcome == REJECTED and d.business_type == "service", d.reason


@pytest.mark.parametrize("ev", [
    page("providenceacademy.org", "Providence Academy | Plymouth MN", desc="A Catholic K-12 school",
         schema="School"),
    page("first5kids.org", "First 5 Kids Foundation", desc="We are a nonprofit 501(c)(3) helping children",
         body="Donate now"),
    page("psoriasis.org", "National Psoriasis Foundation", desc="Non-profit advocacy organization", schema="NGO"),
    page("lung.org", "American Lung Association", desc="Charitable organization fighting lung disease"),
])
def test_schools_nonprofits_and_charities_are_rejected(ev):
    d = qualify(ev, "camp-02", CONF)
    assert d.outcome == REJECTED and d.business_type in ("institution", "nonprofit"), d.reason


def test_a_brand_that_donates_to_nonprofits_is_not_itself_a_nonprofit():
    # real case 2026-12-03: thelegionofbloom.com (cannabis vape carts)
    brand = page("thelegionofbloom.com", "The Legion of Bloom",
                 desc="Award-winning cannabis products: LEGION carts, Pax pods and CBD oil.",
                 headings=["Products", "Shop Legion Products"],
                 body="We are a cannabis company that leverages our success to donate proceeds to "
                      "environmental non-profits and support local charitable organizations. Buy now.")
    d = qualify(brand, "camp-05", CONF)
    assert d.business_type != "nonprofit" and d.outcome != REJECTED, d.reason


@pytest.mark.parametrize("desc", [
    "We are a non-profit supporting other nonprofits",
    "A 501(c)(3) charity that partners with nonprofits",
])
def test_a_self_described_nonprofit_is_still_rejected_even_if_it_also_names_others(desc):
    d = qualify(page("helpers.org", "Helpers", desc=desc), "camp-02", CONF)
    assert d.outcome == REJECTED and d.business_type == "nonprofit", d.reason


def test_an_unrelated_manufacturer_is_rejected_for_a_specialist_campaign():
    hvac = page("taramfg.com", "Tara Manufacturing - Industrial HVAC Components Manufacturer",
                desc="We manufacture air handling equipment", body="Product catalog. Request a quote.")
    assert outcome(hvac, "camp-07") == REJECTED
    assert outcome(hvac, "camp-08") == REJECTED


def test_misleading_company_names_and_keywords_are_never_evidence():
    """The decision never sees the company name or search keyword - only the
    site. 'Candle Light Dental' qualifies for nothing."""
    dental = page("candlelightdental.com", "Candle Light Dental | Family Dentist",
                  desc="General dentistry and orthodontics", schema="Dentist")
    assert outcome(dental, "camp-07") == REJECTED
    bourbon = page("soapstonebar.com", "Soapstone Bourbon Bar & Lounge", desc="Craft cocktails and events")
    assert outcome(bourbon, "camp-08") == REJECTED


def test_misleading_industry_keyword_on_an_unrelated_product_site_is_not_enough():
    """'candle' mentioned once, no product evidence for candles."""
    ev = page("homedecorblog.com", "Home Decor Ideas", body="Light a candle and relax. Read our latest articles.")
    assert outcome(ev, "camp-07") == NEEDS_REVIEW


# --- unclear cases go to review, never to export ------------------------------------------

def test_relevant_products_without_ownership_evidence_need_review():
    ev = page("candleoutlet.com", "Candle Outlet", desc="Scented candles", body="Shop all candles. Add to cart.")
    d = qualify(ev, "camp-07", CONF)
    assert d.outcome == NEEDS_REVIEW and "own-brand" in d.reason


def test_vape_hardware_only_is_unclear_for_eliquid_packaging():
    ev = page("pod-co.com", "PodCo Disposable Vapes", desc="We make disposable vapes and pod kits",
              body="Our disposable vapes are designed by us. Add to cart.")
    assert outcome(ev, "camp-05") == NEEDS_REVIEW


@pytest.mark.parametrize("status", ["robots_disallowed", "fetch_failed", "access_denied", "no_domain"])
def test_an_unverifiable_site_needs_review(status):
    assert outcome(HomepageEvidence("x.com", status), "camp-07") == NEEDS_REVIEW


def test_old_head_only_evidence_is_not_trusted():
    old = HomepageEvidence("barncandles.com", "ok", title="Barn Candle Company | hand poured candles")
    assert old.extract_version == 1 and outcome(old, "camp-07") == NEEDS_REVIEW


def test_a_product_page_supplies_evidence_the_homepage_lacks():
    ev = page("wickandglow.com", "Wick & Glow", desc="Luxury home fragrance",
              product_page="All Candles | Our hand poured candles | Lavender Soy Candle $28 Add to cart")
    d = qualify(ev, "camp-07", CONF)
    assert d.outcome == QUALIFIED and d.evidence_urls[-1].endswith("/collections/all")


# --- explicit review ----------------------------------------------------------------------

def _db(tmp_path):
    from tests.test_deficit_aware_campaign_selection import _db as make
    return make(tmp_path, CAMPAIGNS)


def test_needs_review_becomes_qualified_only_through_a_recorded_review(tmp_path):
    conn = _db(tmp_path)
    try:
        ev = page("candleoutlet.com", "Candle Outlet", desc="Scented candles", body="Shop all candles. Add to cart.")
        d = qualify(ev, "camp-07", CONF)
        assert apply_review(d, review_override(conn, "l1", "camp-07")).outcome == NEEDS_REVIEW
        with pytest.raises(ValueError):
            record_review(conn, lead_id="l1", campaign_id="camp-07", decision=QUALIFIED, reason="ok", evidence="",
                          reviewed_by="client")
        with pytest.raises(ValueError):
            record_review(conn, lead_id="l1", campaign_id="camp-07", decision="MAYBE", reason="r", evidence="e",
                          reviewed_by="client")
        record_review(conn, lead_id="l1", campaign_id="camp-07", decision=QUALIFIED,
                      reason="their own label per About page", evidence="https://candleoutlet.com/about",
                      reviewed_by="client")
        d2 = apply_review(qualify(ev, "camp-07", CONF), review_override(conn, "l1", "camp-07"))
        assert d2.outcome == QUALIFIED and d2.reviewed
        # a review for one campaign never qualifies another
        assert apply_review(qualify(ev, "camp-01", CONF), review_override(conn, "l1", "camp-01")).outcome != QUALIFIED
    finally:
        conn.close()


def test_a_review_cannot_overturn_an_automatic_rejection(tmp_path):
    conn = _db(tmp_path)
    try:
        record_review(conn, lead_id="l2", campaign_id="camp-07", decision=QUALIFIED, reason="x", evidence="y",
                      reviewed_by="z")
        d = apply_review(qualify(SOAP_BRAND, "camp-07", CONF), review_override(conn, "l2", "camp-07"))
        assert d.outcome == REJECTED
    finally:
        conn.close()


# --- enforcement: router and export gate --------------------------------------------------

def _lead(company_domain, industry, business_evidence):
    from tests.test_business_relevance_20261030 import _lead as make
    return make(domain=company_domain, industry=industry, evidence=business_evidence)


def _evidence_for(ev, lead_id="l", conn=None):
    """What gather_business_evidence stores for this page."""
    q = {c.campaign_id: qualify(ev, c.campaign_id, CONF).to_dict() for c in CAMPAIGNS if c.require_business_evidence}
    return {"domain": ev.domain, "industry": None, "status": ev.status, "outcome": "relevant",
            "qualification_version": CONF.version, "qualification": q, "extract_version": ev.extract_version}


def test_router_gate_uses_the_per_campaign_decision():
    from leadgen.campaigns.router import business_evidence_problem

    lead = _lead(company_domain="oregonsoapcompany.com", industry="Soap & Bath",
                 business_evidence=_evidence_for(SOAP_BRAND))
    assert business_evidence_problem(lead, BY_ID["camp-08"], []) is None
    assert business_evidence_problem(lead, BY_ID["camp-07"], []) == "not_qualified_for_campaign"
    unclear = dataclasses.replace(lead, business_evidence=_evidence_for(
        page("oregonsoapcompany.com", "Soap Outlet", body="Bar soap. Add to cart.")))
    assert business_evidence_problem(unclear, BY_ID["camp-08"], []) == "qualification_needs_review"


def test_router_ignores_old_industry_wide_relevant_evidence():
    from leadgen.campaigns.router import business_evidence_problem

    old = {"outcome": "relevant", "industry": "Vape & E-Cigarette", "domain": "redstarvapor.com", "status": "ok"}
    lead = _lead(company_domain="redstarvapor.com", industry="Vape & E-Cigarette", business_evidence=old)
    assert business_evidence_problem(lead, BY_ID["camp-05"], []) == "business_evidence_unconfirmed"


def _cache(conn, ev):
    from dataclasses import asdict
    with conn:
        conn.execute("INSERT INTO provider_cache (provider, cache_key, status, result_json, fetched_at) "
                     "VALUES (?,?,?,?,?)", (CACHE_PROVIDER, ev.domain, ev.status, json.dumps(asdict(ev)),
                                            "2026-11-19T00:00:00+00:00"))


@pytest.mark.parametrize("ev,camp,exported", [
    (SOAP_BRAND, "camp-08", True),
    (SOAP_BRAND, "camp-07", False),  # wrong category
    (page("redstarvapor.com", "Local Vape Shop", body="Top brands of e-liquid. Shop now."), "camp-05", False),
    (page("candleoutlet.com", "Candle Outlet", desc="Scented candles", body="Shop all candles. Add to cart."),
     "camp-07", False),  # NEEDS_REVIEW never exported
])
def test_export_gate_rechecks_qualification_from_the_latest_evidence(tmp_path, ev, camp, exported):
    from leadgen.export.google_sheets import InMemorySheetWriter, export_lead
    from leadgen.storage import repository
    from tests.test_deficit_aware_campaign_selection import _lead as base_lead
    from tests.test_export_recovery import _add, _pc

    conn = _db(tmp_path)
    try:
        lead = base_lead("q", email=f"owner@{ev.domain}", verified_email=f"owner@{ev.domain}",
                         company_domain=ev.domain)
        # the stored decision on the lead says QUALIFIED for every campaign:
        # the export gate must not trust it - it re-derives from the cache
        lead = dataclasses.replace(lead, business_evidence={"qualification": {camp: {"outcome": QUALIFIED}}})
        repository.insert_lead(conn, lead)
        _cache(conn, ev)
        _add(conn, "q", camp, "campaign_prepared")
        campaign = dataclasses.replace(BY_ID[camp], google_sheet_id=f"S_{camp}")
        writer = InMemorySheetWriter()
        out = export_lead(conn, lead, campaign, repository.get_current_assignment(conn, "q", camp), writer, _pc().retry)
        assert (out.assignment_status == "exported") is exported, out.assignment_status
        assert bool(writer.rows) is exported
    finally:
        conn.close()


def test_export_gate_blocks_a_company_with_no_website_evidence_at_all(tmp_path):
    from leadgen.export.google_sheets import InMemorySheetWriter, export_lead
    from leadgen.storage import repository
    from tests.test_deficit_aware_campaign_selection import _lead as base_lead
    from tests.test_export_recovery import _add, _pc

    conn = _db(tmp_path)
    try:
        lead = base_lead("n", email="a@nosite.com", verified_email="a@nosite.com", company_domain="nosite.com")
        repository.insert_lead(conn, lead)
        _add(conn, "n", "camp-07", "campaign_prepared")
        writer = InMemorySheetWriter()
        out = export_lead(conn, lead, dataclasses.replace(BY_ID["camp-07"], google_sheet_id="S"),
                          repository.get_current_assignment(conn, "n", "camp-07"), writer, _pc().retry)
        assert out.assignment_status == "export_blocked" and not writer.rows
    finally:
        conn.close()


# --- calibration against real sites (2026-11-19 trial audit) -------------------------------

def test_plural_service_words_still_count():
    ev = page("24ehealthclubs.com", "24e Health Clubs", desc="Open 24 hours")
    assert qualify(ev, "camp-04", CONF).outcome == REJECTED


def test_a_manufacturer_offering_services_too_is_not_held_back_by_a_generic_heading():
    """7 Daze: an e-liquid manufacturer whose page has an 'Our Services'
    (co-packing) heading."""
    ev = page("7dazemfg.com", "7 DAZE | Leading USA E-liquid Manufacturer And Copacker",
              headings=["Our Services", "Shop All"], body="We manufacture our e-liquids in our facility. Add to cart.")
    assert qualify(ev, "camp-05", CONF).outcome == QUALIFIED


def test_customers_named_in_a_heading_do_not_make_a_business_a_school():
    ev = page("3dprinteros.com", "3D Printer Operating System for Every Fleet", headings=["For Schools", "For Business"])
    d = qualify(ev, "camp-04", CONF)
    assert d.business_type != "institution" and d.outcome != QUALIFIED


def test_a_manufacturer_without_an_online_shop_qualifies_on_its_making_claim():
    """Paramold / Buff City Soap: no 'add to cart', but they plainly make the products."""
    paramold = page("paramold.com", "Paramold | USA Candle & Private Label Manufacturer",
                    desc="Family owned candle manufacturer offering private label candles")
    assert outcome(paramold, "camp-07") == QUALIFIED
    buff = page("buffcitysoap.com", "Make life smell wonderful, one handmade soap at a time - Buff City Soap",
                body="Our handmade soaps and bath bombs are made fresh in every store.")
    assert outcome(buff, "camp-08") == QUALIFIED


def test_a_mobile_coffee_service_is_not_a_product_buyer():
    ev = page("therollingbean.com", "The Rolling Bean - Mobile Barista Magic",
              desc="Mobile barista and espresso bar for events", body="Our specialty coffee at your event.")
    assert outcome(ev, "camp-02") != QUALIFIED  # service terms + "our coffee" = mixed -> review at most
    assert outcome(page("therollingbean.com", "The Rolling Bean - Mobile Barista", desc="Espresso bar for events"),
                   "camp-02") == REJECTED


def test_a_making_claim_never_rescues_a_reseller_or_wrong_category():
    shop = page("smokeshopco.com", "Smoke Shop Co - Top Brands", body="Handcrafted glass. We carry all major brands of cigars.")
    assert outcome(shop, "camp-06") == REJECTED
    assert outcome(page("paramold.com", "Paramold | USA Candle Manufacturer"), "camp-08") == REJECTED


def test_words_from_separate_menu_items_never_form_a_phrase():
    """MALIN+GOETZ: '... leather. tobacco. shop by category ...' is a skincare
    brand's scent menu, not a tobacco shop."""
    ev = page("malinandgoetz.com", "Skincare you trust + Scents you love - MALIN+GOETZ",
              body="shop by vices. cannabis. dark rum. leather. tobacco. shop by category. best sellers. "
                   "Our formulated skincare. Add to cart.")
    d = qualify(ev, "camp-02", CONF)
    assert d.business_type != "reseller_retailer" and "tobacco shop" not in d.reseller_hits


def test_a_manufacturer_producing_other_brands_is_a_maker_not_a_reseller():
    """7 Daze: 'We produce top brands including ...' - a co-packer/manufacturer."""
    ev = page("7dazemfg.com", "7 DAZE | Leading USA E-liquid Manufacturer And Copacker",
              body="We produce top brands including Reds Apple E-Liquid. Manufacturing in our facility. Shop all.")
    assert qualify(ev, "camp-05", CONF).outcome == QUALIFIED
    assert qualify(ev, "camp-06", CONF).business_type != "reseller_retailer"


# --- 2026-11-20 cross-category protection -------------------------------------------------

def test_an_eliquid_brand_with_tobacco_flavours_does_not_qualify_for_cigarette_packaging():
    """7 Daze / Lost Art Liquids: 'Tobacco' is an e-liquid flavour, not a tobacco product."""
    for ev in (
        page("7dazemfg.com", "7 DAZE | Leading USA E-liquid Manufacturer And Copacker",
             body="Our flavors: Reds Apple, Classic Tobacco, Menthol. We manufacture our e-liquids. Shop all."),
        page("lostartliquids.com", "Lost Art Liquids", body="Our tobacco e-liquids and fruit blends. "
             "Handcrafted e-juice. Our products. All products."),
    ):
        d = qualify(ev, "camp-06", CONF)
        assert d.outcome != QUALIFIED and "tobacco" not in d.category_hits, ev.domain
        assert qualify(ev, "camp-05", CONF).outcome == QUALIFIED, ev.domain


def test_e_cigarette_is_not_a_cigarette():
    ev = page("ecigco.com", "EcigCo - Electronic Cigarette Manufacturer", body="We manufacture e-cigarettes. Shop all.")
    assert "cigarette" not in qualify(ev, "camp-06", CONF).category_hits


def test_a_real_tobacco_company_still_qualifies_even_if_it_mentions_vapes():
    ev = page("oldvirginiatobacco.com", "Old Virginia Tobacco Company - Premium Cigars & Pipe Tobacco",
              body="Our cigars are hand rolled in our own factory. We also stock vapes. Add to cart.")
    d = qualify(ev, "camp-06", CONF)
    assert d.outcome == QUALIFIED and {"cigars", "pipe tobacco"} & set(d.category_hits)


# --- 2026-11-21 multi-brand manufacturers ----------------------------------------------------

def test_a_brand_menu_alone_does_not_make_a_manufacturer_a_reseller():
    """Luster Products: a hair-care maker whose only 'reseller' signal was its
    'Shop BY BRANDS' menu listing its own Pink / S-Curl lines."""
    ev = page("lusterproducts.com", "lusterproducts.com",
              body="Free shipping on orders over $100 HOME Shop BY BRANDS Pink SCurl Shortlooks ReNutrients Sale")
    d = qualify(ev, "camp-04", CONF)
    assert d.outcome == NEEDS_REVIEW and d.business_type == "multi_brand_unclear"


def test_a_brand_menu_plus_a_clear_reseller_term_is_still_rejected():
    ev = page("vapedepot.com", "Vape Depot - Online Vape Shop", body="Shop by brand: Geek Bar, Lost Mary. Shop now.")
    assert qualify(ev, "camp-05", CONF).outcome == REJECTED


def test_a_maker_with_a_brand_menu_and_category_products_qualifies():
    ev = page("glowco.com", "Glow Co - Hand Poured Candles", body="Shop by brand: Glow, Ember. Our hand poured candles. "
              "Add to cart.")
    assert qualify(ev, "camp-07", CONF).outcome == QUALIFIED
