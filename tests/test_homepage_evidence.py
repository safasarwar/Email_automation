"""2026-10-27 homepage evidence (offline evaluation only): robots.txt
respected (unreadable = not verified), only four text fields kept, one
request per domain within the 90-day cache, conservative three-way
classification where `uncertain` never qualifies. Fake transport only."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

from leadgen.storage.db import connect, init_db
from leadgen.verification.homepage_evidence import (
    HomepageEvidence,
    HomepageFetcher,
    classify,
    extract_evidence,
    load_classifier_config,
)

CONFIG = load_classifier_config(Path(__file__).resolve().parents[1] / "config" / "homepage_classifier.yaml")

GYM_HTML = """<html><head><title>Iron Tribe Fitness | Group Fitness Gym</title>
<meta name="description" content="Our gym offers group fitness classes and personal training.">
<script type="application/ld+json">{"@context":"https://schema.org","@type":"ExerciseGym","name":"Iron Tribe"}</script>
<script>document.write('<meta name=description content=ignored>')</script></head>
<body><p>Call us at 555-0100, email owner@irontribe.example</p></body></html>"""

CANDLE_HTML = """<html><head><title>Amarillo Candle Company - Hand Poured Soy Candles</title>
<meta property="og:description" content="Shop our small batch candles and wax melts. Free shipping over $50.">
<script type="application/ld+json">{"@graph":[{"@type":"Organization"},{"@type":"OnlineStore"}]}</script>
</head></html>"""


class _Transport:
    def __init__(self, pages):
        self.pages, self.calls = pages, []

    def get(self, url):
        self.calls.append(url)
        result = self.pages.get(url)
        if isinstance(result, Exception):
            raise result
        return result or (404, "text/html", "")


def _db(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    return conn


def test_only_the_four_permitted_fields_are_extracted():
    ev = extract_evidence("irontribe.example", GYM_HTML)
    assert ev.title == "Iron Tribe Fitness | Group Fitness Gym"
    assert ev.meta_description.startswith("Our gym offers")
    assert ev.schema_types == ["ExerciseGym"]
    stored = json.dumps(ev.__dict__)
    # 2026-11-19: visible text is now kept as evidence, but contact details never are
    assert "555-0100" not in stored and "owner@" not in stored


def test_robots_404_allows_and_the_homepage_is_read_once_then_cached(tmp_path):
    conn = _db(tmp_path)
    try:
        t = _Transport({"https://acme.example/": (200, "text/html; charset=utf-8", CANDLE_HTML)})
        f = HomepageFetcher(conn, CONFIG, transport=t)
        assert f.fetch("acme.example").status == "ok"
        assert f.fetch("www.acme.example").status == "ok"  # same domain (www stripped) -> cache, no request
        assert t.calls == ["https://acme.example/robots.txt", "https://acme.example/"]
        row = conn.execute("SELECT result_json FROM provider_cache WHERE provider='homepage_evidence'").fetchone()
        assert set(json.loads(row[0])) == {"domain", "status", "detail", "title", "meta_description",
                                           "og_description", "schema_types", "fetched_at",
                                           "attempts", "retry_after",  # retry bookkeeping
                                           # 2026-11-19 v2 evidence (contact details scrubbed)
                                           "headings", "body_text", "product_links", "product_page_url",
                                           "product_page_text", "extract_version"}
    finally:
        conn.close()


def test_the_cache_expires_after_90_days(tmp_path):
    conn = _db(tmp_path)
    try:
        t = _Transport({"https://acme.example/": (200, "text/html", CANDLE_HTML)})
        now = [datetime(2026, 10, 27, tzinfo=timezone.utc)]
        f = HomepageFetcher(conn, CONFIG, transport=t, now=lambda: now[0])
        f.fetch("acme.example")
        now[0] += timedelta(days=89)
        f.fetch("acme.example")
        assert len(t.calls) == 2
        now[0] += timedelta(days=2)
        f.fetch("acme.example")
        assert len(t.calls) == 4  # refreshed after the TTL
    finally:
        conn.close()


def test_robots_disallow_and_unreadable_robots_mean_not_verified(tmp_path):
    conn = _db(tmp_path)
    try:
        t = _Transport({
            "https://closed.example/robots.txt": (200, "text/plain", "User-agent: *\nDisallow: /"),
            "https://flaky.example/robots.txt": (503, "text/plain", ""),
            "https://down.example/robots.txt": OSError("ConnectTimeout"),
        })
        f = HomepageFetcher(conn, CONFIG, transport=t)
        assert f.fetch("closed.example").status == "robots_disallowed"
        # 2026-10-30: a 5xx / timeout on robots.txt is TEMPORARY (retried after backoff) -
        # still never verified, and the homepage is still never requested without robots.txt
        assert f.fetch("flaky.example").status == "fetch_failed"
        assert f.fetch("down.example").status == "fetch_failed"
        assert not any(u.endswith(".example/") for u in t.calls)  # homepage never requested
    finally:
        conn.close()


def test_failed_or_non_html_homepages_are_not_verified(tmp_path):
    conn = _db(tmp_path)
    try:
        t = _Transport({"https://a.example/": (500, "text/html", ""), "https://b.example/": (200, "application/pdf", "x"),
                        "https://c.example/": OSError("ReadTimeout")})
        f = HomepageFetcher(conn, CONFIG, transport=t)
        assert [f.fetch(d).status for d in ("a.example", "b.example", "c.example")] == \
            ["fetch_failed", "not_html", "fetch_failed"]
        assert f.fetch(None).status == "no_domain"
    finally:
        conn.close()


def test_a_gym_is_irrelevant_for_a_cbd_stamped_lead():
    cls = classify(extract_evidence("irontribe.example", GYM_HTML), industry="CBD & Wellness",
                   campaign_vocabulary=None, config=CONFIG)
    assert cls.outcome == "irrelevant" and "gym" in cls.service_hits


def test_a_candle_maker_is_relevant_with_its_campaign_vocabulary():
    cls = classify(extract_evidence("amarillo.example", CANDLE_HTML), industry="Candles & Home Fragrance",
                   campaign_vocabulary=["candle", "candles", "wax melt"], config=CONFIG)
    assert cls.outcome == "relevant" and cls.product_hits


def test_uncertain_cases_never_become_relevant():
    blank = HomepageEvidence(domain="x.example", status="ok")
    assert classify(blank, industry="Toys & Games", campaign_vocabulary=None, config=CONFIG).outcome == "uncertain"
    blocked = HomepageEvidence(domain="x.example", status="robots_unreadable", detail="HTTP 503")
    assert classify(blocked, industry="Toys & Games", campaign_vocabulary=None, config=CONFIG).outcome == "uncertain"
    mixed = HomepageEvidence(domain="x.example", status="ok", title="Toy Store and Yoga Studio",
                             meta_description="Shop toys, then join a hot yoga class")
    assert classify(mixed, industry="Toys & Games", campaign_vocabulary=None, config=CONFIG).outcome == "uncertain"
    no_vocab = HomepageEvidence(domain="x.example", status="ok", title="Shop our brand", meta_description="buy now")
    assert classify(no_vocab, industry="Seasonal Products", campaign_vocabulary=None,
                    config=CONFIG).outcome == "uncertain"
    no_shop = HomepageEvidence(domain="x.example", status="ok", title="We love toys")
    assert classify(no_shop, industry="Toys & Games", campaign_vocabulary=None, config=CONFIG).outcome == "uncertain"


def test_the_live_gate_is_enabled_free_and_reached_only_through_business_evidence():
    # 2026-10-30 client direction: keyword-sourced leads qualify on evidence
    # from the company's own website. The pipeline reaches the classifier only
    # through leadgen/verification/business_evidence.py; export never touches it.
    from leadgen.campaigns.loader import load_cost_policy

    root = Path(__file__).resolve().parents[1]
    policy = load_cost_policy(root / "config" / "cost_policy.yaml")
    live = policy.providers["homepage_evidence_live_qualification"]
    assert live.enabled and live.approved and live.cost_tier == "free" and not live.paid_usage_authorized
    for path in [root / "leadgen" / "campaigns" / "router.py", root / "leadgen" / "pipeline.py",
                 root / "leadgen" / "export" / "google_sheets.py", root / "leadgen" / "export" / "final_validation.py"]:
        assert "homepage_evidence" not in path.read_text(encoding="utf-8"), path
    assert "homepage_evidence" in (root / "leadgen" / "verification" / "business_evidence.py").read_text(encoding="utf-8")


def test_the_data_policy_documents_the_website_text_collected():
    import yaml

    data = yaml.safe_load((Path(__file__).resolve().parents[1] / "config" / "data_policy.yaml").read_text(encoding="utf-8"))
    assert set(data["website_evidence"]) == {"homepage_title", "homepage_meta_description",
                                             "homepage_og_description", "homepage_schema_types"}
    assert "homepage_title" not in data["fields"]  # never an enrichment / export field


# --- 2026-10-30 conservative retry policy ---------------------------------------------------

def _clock():
    now = [datetime(2026, 10, 30, 12, tzinfo=timezone.utc)]
    return now, (lambda: now[0])


def test_a_rate_limited_site_is_not_requested_again_until_its_backoff_has_passed(tmp_path):
    conn = _db(tmp_path)
    try:
        t = _Transport({"https://busy.example/": (429, "text/html", "")})
        now, clock = _clock()
        f = HomepageFetcher(conn, CONFIG, transport=t, now=clock)
        ev = f.fetch("busy.example")
        assert ev.status == "rate_limited" and ev.attempts == 1
        assert classify(ev, industry="Candles & Home Fragrance", campaign_vocabulary=None,
                        config=CONFIG).outcome == "uncertain"  # never evidence
        requests_after_first = len(t.calls)
        now[0] += timedelta(hours=CONFIG.retry_backoff_hours - 1)
        assert f.fetch("busy.example").status == "rate_limited"
        assert len(t.calls) == requests_after_first  # inside the backoff: no request at all
        now[0] += timedelta(hours=2)
        second = f.fetch("busy.example")
        assert second.attempts == 2 and len(t.calls) > requests_after_first  # one retry after the backoff
        # the next backoff doubles
        assert datetime.fromisoformat(second.retry_after) - now[0] == timedelta(hours=2 * CONFIG.retry_backoff_hours)
    finally:
        conn.close()


def test_retries_stop_at_the_attempt_limit(tmp_path):
    conn = _db(tmp_path)
    try:
        t = _Transport({"https://busy.example/": (429, "text/html", "")})
        now, clock = _clock()
        f = HomepageFetcher(conn, CONFIG, transport=t, now=clock)
        for _ in range(CONFIG.retry_max_attempts):
            f.fetch("busy.example")
            now[0] += timedelta(days=30)  # far past any backoff
        made = len(t.calls)
        assert f.fetch("busy.example").attempts == CONFIG.retry_max_attempts
        assert len(t.calls) == made  # limit reached - no further request
    finally:
        conn.close()


def test_a_site_that_recovers_is_read_and_cached_normally(tmp_path):
    conn = _db(tmp_path)
    try:
        pages = {"https://acme.example/": (429, "text/html", "")}
        t = _Transport(pages)
        now, clock = _clock()
        f = HomepageFetcher(conn, CONFIG, transport=t, now=clock)
        f.fetch("acme.example")
        pages["https://acme.example/"] = (200, "text/html", CANDLE_HTML)
        now[0] += timedelta(hours=CONFIG.retry_backoff_hours + 1)
        ok = f.fetch("acme.example")
        assert ok.status == "ok" and ok.attempts == 0 and ok.retry_after == ""
        made = len(t.calls)
        f.fetch("acme.example")
        assert len(t.calls) == made  # cached like any other result
    finally:
        conn.close()


def test_access_denied_is_permanent_and_never_retried_early(tmp_path):
    conn = _db(tmp_path)
    try:
        t = _Transport({"https://walled.example/": (403, "text/html", ""),
                        "https://locked.example/robots.txt": (401, "text/plain", "")})
        now, clock = _clock()
        f = HomepageFetcher(conn, CONFIG, transport=t, now=clock)
        assert f.fetch("walled.example").status == "access_denied"
        assert f.fetch("locked.example").status == "access_denied"
        assert "https://locked.example/" not in t.calls  # homepage never requested
        made = len(t.calls)
        now[0] += timedelta(days=30)
        assert f.fetch("walled.example").status == "access_denied"
        assert f.fetch("locked.example").status == "access_denied"
        assert len(t.calls) == made
        assert classify(f.fetch("walled.example"), industry="Candles & Home Fragrance", campaign_vocabulary=None,
                        config=CONFIG).outcome == "uncertain"
    finally:
        conn.close()


def test_robots_rate_limit_is_temporary_and_the_homepage_is_not_fetched(tmp_path):
    conn = _db(tmp_path)
    try:
        t = _Transport({"https://busy.example/robots.txt": (429, "text/plain", "")})
        f = HomepageFetcher(conn, CONFIG, transport=t)
        ev = f.fetch("busy.example")
        assert ev.status == "rate_limited" and ev.attempts == 1
        assert t.calls == ["https://busy.example/robots.txt"]
    finally:
        conn.close()


def test_an_old_cached_failure_without_bookkeeping_counts_as_one_attempt(tmp_path):
    """Rows cached before 2026-10-30 carry no attempts/retry_after: they count
    as one attempt whose backoff runs from their fetch time."""
    conn = _db(tmp_path)
    try:
        old = {"domain": "busy.example", "status": "fetch_failed", "detail": "homepage HTTP 429", "title": "",
               "meta_description": "", "og_description": "", "schema_types": [],
               "fetched_at": "2026-10-30T10:00:00+00:00"}
        conn.execute("INSERT INTO provider_cache (provider, cache_key, status, result_json, fetched_at) "
                     "VALUES ('homepage_evidence', 'busy.example', 'fetch_failed', ?, ?)",
                     (json.dumps(old), old["fetched_at"]))
        conn.commit()
        t = _Transport({"https://busy.example/": (429, "text/html", "")})
        now, clock = _clock()  # 12:00 - only 2h after the 10:00 failure
        f = HomepageFetcher(conn, CONFIG, transport=t, now=clock)
        assert f.fetch("busy.example").attempts == 0 and t.calls == []  # still inside its backoff
        now[0] += timedelta(hours=CONFIG.retry_backoff_hours)
        assert f.fetch("busy.example").attempts == 2 and t.calls
    finally:
        conn.close()
