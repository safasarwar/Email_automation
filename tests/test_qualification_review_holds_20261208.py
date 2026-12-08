"""2026-12-08 (client-approved) review holds: the first run of the re-verify
evidence fix auto-exported poor fits that the automatic website check had
marked QUALIFIED. Each case below would have qualified; it is now held as
NEEDS_REVIEW (never REJECTED, so a reviewer can still release a real buyer).
Texts are taken from the real sites. Offline - pages are fixtures."""

from __future__ import annotations

import pytest

from leadgen.verification.qualification import NEEDS_REVIEW, QUALIFIED, REJECTED, qualify
from tests.test_campaign_qualification_20261119 import (
    CANDLE_BRAND, CIGAR_MAKER, CONF, PRIVATE_LABEL, SOAP_BRAND, outcome, page)

# --- non-US country domain ----------------------------------------------------------------

VERVE = page("vervecandles.com.au", "VERVE Candles - Natural Soy Candles & Body Care - Australia",
             desc="Natural soy candles, hand and body wash and lotion made with essential oils. Hand poured",
             headings=["Shop All Candles"], body="Our hand-poured soy candles. Add to cart.")


def test_a_genuine_candle_maker_on_a_foreign_country_domain_is_held():
    d = qualify(VERVE, "camp-07", CONF)
    assert d.outcome == NEEDS_REVIEW and "non-US country domain (.au)" in d.reason


@pytest.mark.parametrize("domain", ["pennandbeech.com", "brand.us", "brand.co", "brand.io", "shop.store"])
def test_us_and_generic_domains_are_not_treated_as_foreign(domain):
    ev = page(domain, "Soy-Blend Candles | Brand Candle Co.", desc="Hand poured soy candles made in Pennsylvania.",
              headings=["Shop All Candles"], body="Our hand-poured soy candles are made in small batches. Add to cart.")
    assert outcome(ev, "camp-07") == QUALIFIED


# --- equipment / machinery / fixture makers ---------------------------------------------------

GD = page("gdtobacco.com", "GD Italy: Tobacco Machinery | G.D S.p.A.",
          desc="G.D is the world's leading supplier machinery for tobacco, cigarette and filter making and packaging.",
          headings=["Technology"], body="Our manufacturing of cigarette and cigar make-pack lines.",
          product_page="Assembly Machine. Cartridge Assembly.")
PAN_OSTON = page("panoston.com", "Pan-Oston | Custom Retail Fixtures & Checkout Systems",
                 desc="Pan-Oston designs and manufactures custom checkout lanes, modular counters, and self-service "
                      "fixtures made in the USA for grocery, convenience, and retail environments.",
                 body="Our products. Fixtures for food and beverage retailers.", product_page="Checkout Lanes")
US_CAGE = page("cages4.com", "U.S. CAGE - Securing Your Assets & Valuables With Ingenuity",
               headings=["Loss Prevention", "Manufacturing", "Large Format Caging"],
               body="Industrial inventory cages. Manufacturing in the USA. Shop now.")


@pytest.mark.parametrize("ev,camp", [(GD, "camp-06"), (GD, "camp-01"), (PAN_OSTON, "camp-02"), (US_CAGE, "camp-04")])
def test_equipment_makers_naming_their_customers_products_are_held(ev, camp):
    d = qualify(ev, camp, CONF)
    assert d.outcome == NEEDS_REVIEW, (camp, d.reason)
    assert "equipment / machinery / fixture maker" in d.reason


def test_equipment_words_in_body_text_only_do_not_hold_a_real_brand():
    """Only what the site says it IS (title, descriptions, headings) counts -
    a candle maker mentioning its 'pouring equipment' in body copy is fine."""
    ev = page("pennandbeech.com", "Soy-Blend Candles | Penn & Beech Candle Co.",
              desc="Hand poured soy candles made in Pennsylvania.", headings=["Shop All Candles"],
              body="Our hand-poured soy candles are made in small batches on our own pouring equipment. Add to cart.")
    assert outcome(ev, "camp-07") == QUALIFIED


# --- retailers whose only own-brand signal is "our <products>" -------------------------------

STOGIEBOYS = page("stogieboys.com", "StogieBoys.com - Americas Greatest Cigar Sampler Site",
                  desc="Americas Best Cigar Sampler Site, our cigars are top shelf, high quality smokes",
                  headings=["Cigar Shop"], body="Buy now. Our products.")


def test_a_cigar_retailer_saying_our_cigars_is_held_not_qualified():
    d = qualify(STOGIEBOYS, "camp-06", CONF)
    assert d.outcome == NEEDS_REVIEW and "retailer terms" in d.reason


def test_a_retailer_with_a_real_private_label_line_still_qualifies():
    assert outcome(PRIVATE_LABEL, "camp-07") == QUALIFIED


# --- placeholder sites and cookie banners -------------------------------------------------------

DEFENZIA = page("defenziausa.com", "defenziausa.com", headings=["Launching Soon", "Contact Us"],
                body="This website uses cookies. We use cookies to analyze website traffic. Our cookies. Shop now.")


def test_a_launching_soon_page_never_qualifies():
    assert outcome(DEFENZIA, "camp-01") != QUALIFIED


def test_a_cookie_banner_is_not_cookies_the_product():
    d = qualify(page("example-brand.com", "Example Brand", headings=["Welcome"],
                     body="This website uses cookies. We use cookies to analyze website traffic. Shop now. Handmade."),
                "camp-01", CONF)
    assert "cookies" not in d.category_hits and d.outcome != QUALIFIED


def test_a_real_bakery_selling_cookies_still_qualifies():
    ev = page("sweetbakery.com", "Sweet Bakery | Handmade Cookies",
              desc="Our handmade cookies and baked goods, made fresh daily", headings=["Shop All Cookies"],
              body="We bake our cookies by hand. Add to cart. This website uses cookies.")
    assert outcome(ev, "camp-01") == QUALIFIED


# --- holds never touch rejections or the existing real brands ----------------------------------


def test_existing_real_brands_still_qualify():
    assert outcome(CANDLE_BRAND, "camp-07") == QUALIFIED
    assert outcome(SOAP_BRAND, "camp-08") == QUALIFIED
    assert outcome(CIGAR_MAKER, "camp-06") == QUALIFIED


def test_a_hold_never_turns_a_rejection_into_needs_review():
    vape_shop = page("cloudvapes.co.uk", "Cloud Vapes | Vape Shop", desc="Your local vape shop",
                     headings=["Brands we carry"], body="We carry all major brands. Add to cart.")
    assert outcome(vape_shop, "camp-05") == REJECTED
