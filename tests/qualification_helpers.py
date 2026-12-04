"""Test helpers for the 2026-11-19 per-campaign qualification format
(leadgen/verification/qualification.py). Tests that are about something
else (titles, exclusions, routing plumbing) use these to say "this company
was judged QUALIFIED / REJECTED / NEEDS_REVIEW for these campaigns"."""

from __future__ import annotations

import json
from dataclasses import asdict

from leadgen.verification.homepage_evidence import CACHE_PROVIDER, extract_evidence
from leadgen.verification.qualification import NEEDS_REVIEW, QUALIFIED, REJECTED, default_config

ALL_CAMPAIGNS = tuple(f"camp-0{i}" for i in range(1, 9))
_LEGACY = {"relevant": QUALIFIED, "irrelevant": REJECTED, "uncertain": NEEDS_REVIEW}


def evidence(outcome: str = QUALIFIED, domain: str = "glowcandle.com", campaigns=ALL_CAMPAIGNS, *,
             industry: str | None = None, status: str = "ok", others: str = REJECTED) -> dict:
    """Lead.business_evidence with `outcome` for `campaigns` and `others` for
    the remaining campaigns. Accepts the old relevant/irrelevant/uncertain
    words for readability in older tests."""
    outcome = _LEGACY.get(outcome, outcome)
    q = {cid: {"campaign_id": cid, "outcome": outcome if cid in campaigns else others, "reason": "test"}
         for cid in ALL_CAMPAIGNS}
    return {"outcome": {QUALIFIED: "relevant", REJECTED: "irrelevant"}.get(outcome, "uncertain"), "reason": "test",
            "industry": industry, "domain": domain, "status": status, "extract_version": 2,
            "qualification_version": default_config().version, "qualification": q}


# A real-looking product brand page per campaign category, for tests that run
# the export gate (which re-derives qualification from the cached website).
SITES = {
    "candle": ("Hand Poured Soy Candles | {name}", "Our hand-poured soy candles are made in small batches. "
               "Shop all candles. Add to cart."),
    "soap": ("Handmade Bar Soap | {name}", "We make every bar soap and bath bomb by hand. Shop now. Add to cart."),
    "eliquid": ("Premium E-Liquid Manufacturer | {name}", "We manufacture our e-liquids and nicotine salts. Shop all."),
    "cigar": ("Premium Handmade Cigars | {name}", "Our cigars are hand rolled in our own factory. Add to cart."),
    "jewelry": ("Handcrafted Jewelry | {name}", "Our handcrafted jewelry and earrings. Shop now. Add to cart."),
    "industrial": ("{name} | Food Preparation Equipment Manufacturer",
                   "We manufacture snacks packaging lines and sauce dispensers. Our products. Add to cart."),
}


def seed_site(conn, domain: str, kind: str = "candle", name: str = "Test Co") -> None:
    """Caches a v2 website read for `domain` (as the free fetcher would)."""
    title, body = SITES[kind]
    ev = extract_evidence(domain, f"<html><head><title>{title.format(name=name)}</title></head>"
                                  f"<body><h1>{title.format(name=name)}</h1><p>{body}</p></body></html>")
    ev.fetched_at = "2026-11-19T00:00:00+00:00"
    with conn:
        conn.execute("INSERT INTO provider_cache (provider, cache_key, status, result_json, fetched_at) "
                     "VALUES (?,?,?,?,?) ON CONFLICT(provider, cache_key) DO UPDATE SET "
                     "result_json = excluded.result_json, status = excluded.status",
                     (CACHE_PROVIDER, domain, ev.status, json.dumps(asdict(ev)), ev.fetched_at))
