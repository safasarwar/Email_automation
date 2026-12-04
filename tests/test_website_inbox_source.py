"""2026-11-07 option 3: one business inbox per already-vetted company
(camp-05..08), sent through the unchanged production pipeline. Offline only:
fake pages, temporary databases, canned verifier, in-memory sheet."""

from __future__ import annotations

import sqlite3

import pytest

import scripts.run_website_inbox_supply as S
from leadgen.campaigns.loader import load_cost_policy
from leadgen.common.cost_policy import evaluate_provider
from leadgen.sourcing import website_inbox_source as W
from leadgen.storage import repository
from leadgen.verification.email_verify import VerificationCallResult
from tests.test_phrase_mode_comparison import (  # noqa: F401 - shared fixtures
    COST, DATA, PIPELINE, REAL_CAMPAIGNS, _prod, _Verified,
)

CONFIG = S.REPO_ROOT / "config"


# --- extraction -------------------------------------------------------------------------------

def _cf(email: str, key: int = 0x2A) -> str:
    return f"{key:02x}" + "".join(f"{ord(ch) ^ key:02x}" for ch in email)


def test_own_domain_inboxes_from_mailto_cloudflare_and_text_only():
    html = f"""<html><body>
      <a href="mailto:Orders@GlowCandle.com?subject=hi">Email us</a>
      <span class="__cf_email__" data-cfemail="{_cf('wholesale@glowcandle.com')}">[email protected]</span>
      <p>Questions? info@glowcandle.com or partner@othershop.com</p>
      <p>careers@glowcandle.com privacy@glowcandle.com logo@2x.png sales@shop.glowcandle.com</p>
      <script>var x = "hidden@glowcandle.com";</script>
    </body></html>"""
    assert W.extract_inboxes(html, "www.glowcandle.com") == [
        "orders@glowcandle.com", "wholesale@glowcandle.com", "info@glowcandle.com", "sales@shop.glowcandle.com"]


def test_cloudflare_decoding_and_bad_input():
    assert W.decode_cfemail(_cf("a@b.com", 0x5F)) == "a@b.com"
    assert W.decode_cfemail("zz") is None and W.decode_cfemail("") is None


@pytest.mark.parametrize("emails,chosen", [
    (["info@x.com", "wholesale@x.com"], "wholesale@x.com"),
    (["support@x.com", "hello@x.com"], "hello@x.com"),
    (["jane@x.com", "info@x.com"], "info@x.com"),
    (["jane@x.com", "zed@x.com"], "jane@x.com"),
    ([], None),
])
def test_one_inbox_per_company_most_purchasing_relevant_first(emails, chosen):
    assert W.choose_inbox(emails) == chosen


# --- polite fetching --------------------------------------------------------------------------

class _Site:
    def __init__(self, pages: dict[str, W.Page]):
        self.pages, self.calls = pages, []

    def fetch(self, url):
        self.calls.append(url)
        return self.pages.get(url, W.Page(404, False))


def _html(body):
    return W.Page(200, True, f"<html><body>{body}</body></html>")


def test_unreadable_robots_fails_closed_without_reading_any_page():
    site = _Site({"https://shop.com/robots.txt": W.Page(503, False)})
    out = W.find_inbox("shop.com", site, sleep=lambda s: None)
    assert out.outcome == "robots_unreadable" and site.calls == ["https://shop.com/robots.txt"]


def test_robots_disallowed_paths_are_skipped_and_fetching_stops_at_the_first_inbox():
    site = _Site({
        "https://shop.com/robots.txt": W.Page(200, True, "User-agent: *\nDisallow: /contact\n"),
        "https://shop.com/": _html("<p>Welcome</p>"),
        "https://shop.com/contact": _html("<a href='mailto:orders@shop.com'>x</a>"),
        "https://shop.com/contact-us": _html("<a href='mailto:wholesale@shop.com'>x</a>"),  # prefix-disallowed too
        "https://shop.com/pages/contact": _html("<a href='mailto:info@shop.com'>x</a>"),
        "https://shop.com/about": _html("<a href='mailto:sales@shop.com'>x</a>"),
    })
    out = W.find_inbox("shop.com", site, sleep=lambda s: None)
    assert out.outcome == "found" and out.email == "info@shop.com"
    assert "https://shop.com/contact" not in site.calls and "https://shop.com/contact-us" not in site.calls
    assert "https://shop.com/about" not in site.calls


def test_missing_robots_allows_and_no_inbox_is_reported_as_none_published():
    site = _Site({"https://shop.com/": _html("<p>no email here, other@else.com</p>")})
    out = W.find_inbox("shop.com", site, sleep=lambda s: None)
    assert out.outcome == "none_published" and out.email is None and out.pages_fetched == len(W.PATHS)


def test_a_site_whose_robots_disallows_everything_is_never_read():
    site = _Site({"https://shop.com/robots.txt": W.Page(200, True, "User-agent: *\nDisallow: /\n")})
    assert W.find_inbox("shop.com", site, sleep=lambda s: None).outcome == "robots_disallowed_all"
    assert site.calls == ["https://shop.com/robots.txt"]


# --- configuration ----------------------------------------------------------------------------

def test_the_provider_is_free_approved_and_never_paid():
    policy = load_cost_policy(CONFIG / "cost_policy.yaml")
    assert evaluate_provider(W.PROVIDER_NAME, policy).allowed
    entry = policy.providers[W.PROVIDER_NAME]
    assert entry.cost_tier == "free" and entry.paid_usage_authorized is False


def test_the_paid_apify_daily_cap_is_the_approved_one_fifty():
    policy = load_cost_policy(CONFIG / "cost_policy.yaml")
    assert policy.apify_paid_budgets["token_3"].daily_spend_limit_usd == 1.5


# --- the script -------------------------------------------------------------------------------

def _vetted(tmp_path, rows):
    conn = sqlite3.connect(str(tmp_path / "vetted.db"))
    conn.execute("CREATE TABLE overture_domains (campaign_id TEXT, domain TEXT, name TEXT, outcome TEXT, "
                 "checked_at TEXT)")
    conn.executemany("INSERT INTO overture_domains VALUES (?,?,?,?,?)", rows)
    conn.commit()
    return conn


def test_only_approved_campaigns_relevant_domains_once_each(tmp_path):
    vetted = _vetted(tmp_path, [
        ("camp-07", "glow.com", "Glow", "relevant", "1"), ("camp-05", "glow.com", "Glow", "relevant", "2"),
        ("camp-07", "meh.com", "Meh", "uncertain", "3"), ("camp-01", "box.com", "Box", "relevant", "4"),
        ("camp-06", "cigar.com", "Cigar", "relevant", "5")])
    assert S.vetted_companies(vetted) == [("camp-07", "glow.com", "Glow"), ("camp-06", "cigar.com", "Cigar")]


def test_lookup_skips_companies_already_held_and_is_resumable(tmp_path):
    prod = _prod(tmp_path)
    from tests.test_daily_lead_supply import _full_lead
    held = _full_lead("held")
    held.company_domain, held.email = "held.com", "buyer@held.com"
    repository.insert_lead(prod, held)
    prod.commit()
    vetted = _vetted(tmp_path, [("camp-07", "held.com", "Held", "relevant", "1"),
                                ("camp-07", "glow.com", "Glow", "relevant", "2")])
    track = S.open_track(tmp_path / "track.db")
    site = _Site({"https://glow.com/": _html("<a href='mailto:orders@glow.com'>x</a>")})
    out = S.lookup(prod, vetted, track, site, sleep=lambda s: None, log=lambda *_: None)
    assert out == {"camp-07": {"already_in_production": 1, "found": 1}}
    assert not any("held.com" in u for u in site.calls)
    again = _Site({})
    S.lookup(prod, vetted, track, again, sleep=lambda s: None, log=lambda *_: None)
    assert again.calls == []


class _Down:
    """Every request gets no HTTP response (DNS/connection failure)."""

    def __init__(self):
        self.calls = []

    def fetch(self, url):
        self.calls.append(url)
        return W.Page(0, False, "ConnectionError")


def test_no_response_at_all_is_transport_failed_not_evidence_about_the_site():
    assert W.find_inbox("shop.com", _Down(), sleep=lambda s: None).outcome == "transport_failed"

    class _RobotsOnly(_Down):  # robots answered 404, then the connection dropped
        def fetch(self, url):
            self.calls.append(url)
            return W.Page(404, False) if url.endswith("/robots.txt") else W.Page(0, False, "ConnectionError")

    assert W.find_inbox("shop.com", _RobotsOnly(), sleep=lambda s: None).outcome == "transport_failed"
    mixed = _Site({"https://shop.com/robots.txt": W.Page(404, False)})  # pages answer 404: a real answer
    assert W.find_inbox("shop.com", mixed, sleep=lambda s: None).outcome == "none_published"


def test_a_transport_failure_is_retried_on_a_later_day_at_most_three_attempts(tmp_path):
    prod = _prod(tmp_path)
    vetted = _vetted(tmp_path, [("camp-07", "glow.com", "Glow", "relevant", "1")])
    track = S.open_track(tmp_path / "track.db")
    quiet = {"sleep": lambda s: None, "log": lambda *_: None}
    assert S.lookup(prod, vetted, track, _Down(), **quiet) == {"camp-07": {"transport_failed": 1}}
    same_day = _Down()
    S.lookup(prod, vetted, track, same_day, **quiet)
    assert same_day.calls == []  # not retried within the same day

    def age():
        track.execute("UPDATE inbox_lookups SET looked_up_at = '2000-01-01T00:00:00+00:00'")
        track.commit()

    age()
    S.lookup(prod, vetted, track, _Down(), **quiet)  # attempt 2
    age()
    up = _Site({"https://glow.com/": _html("<a href='mailto:orders@glow.com'>x</a>")})
    assert S.lookup(prod, vetted, track, up, **quiet) == {"camp-07": {"found": 1}}  # attempt 3 succeeds
    assert track.execute("SELECT outcome, email, attempts FROM inbox_lookups").fetchone() == \
        ("found", "orders@glow.com", 3)
    age()
    final = _Site({})
    S.lookup(prod, vetted, track, final, **quiet)
    assert final.calls == []  # a final outcome is never looked up again


def test_transport_retries_stop_after_three_attempts(tmp_path):
    prod = _prod(tmp_path)
    vetted = _vetted(tmp_path, [("camp-07", "gone.com", "Gone", "relevant", "1")])
    track = S.open_track(tmp_path / "track.db")
    quiet = {"sleep": lambda s: None, "log": lambda *_: None}
    for _ in range(S.MAX_TRANSPORT_ATTEMPTS):
        S.lookup(prod, vetted, track, _Down(), **quiet)
        track.execute("UPDATE inbox_lookups SET looked_up_at = '2000-01-01T00:00:00+00:00'")
        track.commit()
    fourth = _Down()
    S.lookup(prod, vetted, track, fourth, **quiet)
    assert fourth.calls == [] and track.execute("SELECT attempts FROM inbox_lookups").fetchone()[0] == 3


# --- through the real pipeline ----------------------------------------------------------------

class _Unknown:
    def verify(self, email):
        return VerificationCallResult(provider_status="available", raw_status="MAYBE")


def _run_one(tmp_path, monkeypatch, verifier, campaigns=None):
    from leadgen.export.google_sheets import InMemorySheetWriter
    from leadgen.verification.homepage_evidence import HomepageEvidence
    import leadgen.verification.homepage_evidence as he

    class _Fetcher:
        def __init__(self, conn=None, *a, **k):
            self.conn = conn

        def fetch(self, domain):
            # 2026-11-19: a v2 read of the site, cached as the real fetcher
            # does (the export gate re-derives qualification from the cache)
            from tests.qualification_helpers import seed_site
            from leadgen.verification.homepage_evidence import extract_evidence
            seed_site(self.conn, domain, "candle", name="Glow Candle Co")
            return extract_evidence(domain, "<title>Glow Candle Co - Hand-poured soy candles</title><body><p>Our "
                                    "hand-poured soy candles and wax melts. Shop all candles. Add to cart.</p></body>")

    monkeypatch.setattr(he, "HomepageFetcher", _Fetcher)
    prod = _prod(tmp_path)
    track = S.open_track(tmp_path / "track.db")
    track.execute("INSERT INTO inbox_lookups (domain, campaign_id, company_name, outcome, email, looked_up_at) "
                  "VALUES ('glowcandle.co', 'camp-07', 'Glow Candle Co', 'found', 'orders@glowcandle.co', 'x')")
    track.commit()
    writer = InMemorySheetWriter()
    S.process(prod, track, campaigns=campaigns or REAL_CAMPAIGNS, pipeline_config=PIPELINE, cost_policy=COST,
              data_policy=DATA, verification=("verification_fallback_chain", verifier,
                                              {"OK": "verified", "MAYBE": "unknown"}),
              sheet_writer=writer, dry_run=False, log=lambda *_: None)
    lead = repository.find_lead_by_source_record(prod, W.SOURCE, "website_inbox:glowcandle.co")
    return prod, track, writer, lead


def test_a_verified_business_inbox_exports_to_its_campaign_once(tmp_path, monkeypatch):
    prod, track, writer, lead = _run_one(tmp_path, monkeypatch, _Verified())
    assert lead is not None and lead.first_name is None and lead.email == "orders@glowcandle.co"
    assert repository.get_current_assignment(prod, lead.lead_id, "camp-07").assignment_status == "exported"
    assert sum(len(v) for v in writer.rows.values()) == 1
    assert track.execute("SELECT lead_id FROM inbox_lookups").fetchone()[0] == lead.lead_id
    assert S.build_report(track, prod)["camp-07"]["exported"] == 1


def test_an_inbox_without_a_deliverable_verdict_is_never_exported(tmp_path, monkeypatch):
    prod, _, writer, lead = _run_one(tmp_path, monkeypatch, _Unknown())
    assert lead is not None and lead.email_verification_status != "verified"
    assert not writer.rows


# --- 2026-11-07 restriction: website inboxes may only go to camp-05..08 ------------------------

def test_real_config_restricts_website_inboxes_to_the_approved_campaigns():
    from leadgen.campaigns.loader import load_campaigns

    _, campaigns = load_campaigns(CONFIG / "campaigns.yaml")
    accepting = sorted(c.campaign_id for c in campaigns if W.SOURCE not in c.excluded_lead_sources)
    assert accepting == ["camp-05", "camp-06", "camp-07", "camp-08"]


def test_an_unknown_campaign_in_a_source_restriction_fails_loudly():
    from leadgen.campaigns.loader import with_source_restrictions

    with pytest.raises(ValueError):
        with_source_restrictions(list(REAL_CAMPAIGNS), {"website_inbox": ["camp-99"]})
    with pytest.raises(ValueError):
        with_source_restrictions(list(REAL_CAMPAIGNS), {"website_inbox": []})


def test_only_a_lead_whose_every_source_is_restricted_is_refused():
    from leadgen.campaigns.loader import with_source_restrictions
    from leadgen.campaigns.router import lead_source_not_accepted
    from leadgen.storage.models import LeadSource

    by_id = {c.campaign_id: c for c in with_source_restrictions(list(REAL_CAMPAIGNS),
                                                                 {"website_inbox": ["camp-07"]})}
    inbox = [LeadSource(lead_id="L", source="website_inbox", ingested_at="x")]
    both = inbox + [LeadSource(lead_id="L", source="hunter_domain_search", ingested_at="x")]
    assert lead_source_not_accepted(by_id["camp-01"], inbox) is True
    assert lead_source_not_accepted(by_id["camp-07"], inbox) is False
    assert lead_source_not_accepted(by_id["camp-01"], both) is False
    assert lead_source_not_accepted(by_id["camp-01"], []) is False


def test_a_candle_inbox_is_exported_to_camp07_and_refused_by_the_broad_campaigns(tmp_path, monkeypatch):
    from leadgen.campaigns.loader import with_source_restrictions

    restricted = with_source_restrictions(list(REAL_CAMPAIGNS), {"website_inbox": list(S.ALLOWED_CAMPAIGNS)})
    prod, track, writer, lead = _run_one(tmp_path, monkeypatch, _Verified(), campaigns=restricted)
    assert repository.get_current_assignment(prod, lead.lead_id, "camp-07").assignment_status == "exported"
    refused = [cid for cid in ("camp-01", "camp-02", "camp-04")
               if (a := repository.get_current_assignment(prod, lead.lead_id, cid)) is not None]
    for cid in refused:
        a = repository.get_current_assignment(prod, lead.lead_id, cid)
        assert a.assignment_status == "rejected"
        assert a.score_breakdown["rejected_reason"] == "lead_source_not_accepted"
    assert refused  # the broad campaigns WERE candidates - and refused it
    assert sum(len(v) for v in writer.rows.values()) == 1


# --- 2026-11-07 daily vetting -----------------------------------------------------------------

def _track_with_metros(tmp_path):
    return S.open_track(tmp_path / "daily_track.db")


def _ov_row(name, site, category="candle_store"):
    from leadgen.sourcing.overture_places_company_discovery import OverturePlaceRow

    return OverturePlaceRow(gers_id=f"g-{name}", name=name, category=category, confidence=0.9,
                            websites=[site], operating_status="open")


class _Overture:
    def __init__(self, rows_by_bbox):
        self.rows_by_bbox, self.reads = rows_by_bbox, []

    def fetch_rows(self, *, bbox, categories, limit):
        self.reads.append(bbox)
        return [r for r in self.rows_by_bbox.get(bbox, []) if r.category in categories]


class _Homepages:
    def __init__(self):
        self.calls = []

    def fetch(self, domain):
        from leadgen.verification.homepage_evidence import HomepageEvidence

        self.calls.append(domain)
        return HomepageEvidence(domain, "ok", title=domain)


def _verdict(ev, industry):
    from types import SimpleNamespace

    return SimpleNamespace(outcome="relevant" if ev.domain.startswith("good") else "uncertain", reason="t")


_MAP = {"Candles & Home Fragrance": ["candle_store"]}


def _vet(prod, track, overture, homepages, *, caps, metros, reads=10):
    by_id = {c.campaign_id: c for c in REAL_CAMPAIGNS}
    return S.vet_new_shops(prod, track, by_id, transport=overture, fetcher=homepages, classify=_verdict,
                           metros=metros, mapping=_MAP, require_name_evidence=set(), checks_per_campaign=caps,
                           max_metro_reads=reads, sleep=lambda s: None, log=lambda *_: None)


def test_daily_vetting_respects_the_per_campaign_cap_and_resumes_a_cut_short_metro(tmp_path):
    prod = _prod(tmp_path)
    from tests.test_daily_lead_supply import _full_lead
    held = _full_lead("held")
    held.company_domain, held.email = "goodheld.com", "buyer@goodheld.com"
    repository.insert_lead(prod, held)
    prod.commit()
    track = _track_with_metros(tmp_path)
    a, b = (0, 0, 1, 1), (2, 2, 3, 3)
    overture = _Overture({a: [_ov_row("Good One", "goodone.com"), _ov_row("Held", "goodheld.com"),
                              _ov_row("Meh", "meh.com"), _ov_row("Good Two", "goodtwo.com")],
                          b: [_ov_row("Good Three", "goodthree.com")]})
    homepages = _Homepages()
    out = _vet(prod, track, overture, homepages, caps={"camp-07": 2}, metros={"A": list(a), "B": list(b)})
    assert homepages.calls == ["goodone.com", "meh.com"]  # held company skipped; cap 2 reached
    assert out["checked"]["camp-07"] == 2 and out["relevant"]["camp-07"] == 1
    assert not track.execute("SELECT 1 FROM overture_metros WHERE campaign_id='camp-07' AND metro='A'").fetchone()
    tomorrow = _Homepages()
    _vet(prod, track, overture, tomorrow, caps={"camp-07": 5}, metros={"A": list(a), "B": list(b)})
    assert tomorrow.calls == ["goodtwo.com", "goodthree.com"]  # resumed, nothing checked twice
    assert {r[0] for r in track.execute("SELECT metro FROM overture_metros WHERE campaign_id='camp-07'")} == {"A", "B"}


def test_daily_vetting_reads_at_most_the_allowed_number_of_metros(tmp_path):
    prod = _prod(tmp_path)
    track = _track_with_metros(tmp_path)
    overture = _Overture({})
    out = _vet(prod, track, overture, _Homepages(), caps={"camp-07": 50},
               metros={f"M{i}": [i, i, i + 1, i + 1] for i in range(5)}, reads=3)
    assert out["metro_reads"] == 3 and len(overture.reads) == 3


class _OvertureDown:
    """What overturemaps does on a DNS failure: a plain Exception wrapping the
    urlopen OSError (observed 2026-11-08)."""

    def __init__(self):
        self.reads = []

    def fetch_rows(self, *, bbox, categories, limit):
        self.reads.append(bbox)
        try:
            raise OSError(11001, "getaddrinfo failed")
        except OSError as e:
            raise Exception(f"Could not fetch STAC catalog: {e}") from e


def test_a_network_failure_during_vetting_stops_reads_without_marking_anything(tmp_path):
    prod = _prod(tmp_path)
    track = _track_with_metros(tmp_path)
    overture = _OvertureDown()
    out = _vet(prod, track, overture, _Homepages(), caps={"camp-07": 50},
               metros={f"M{i}": [i, i, i + 1, i + 1] for i in range(5)})
    assert len(overture.reads) == 1 and out["checked"]["camp-07"] == 0
    assert track.execute("SELECT COUNT(*) FROM overture_metros").fetchone()[0] == 0  # all re-read another day


def test_a_non_network_error_during_vetting_still_raises(tmp_path):
    class _Broken:
        def fetch_rows(self, **kw):
            raise ValueError("schema changed")

    with pytest.raises(ValueError):
        _vet(_prod(tmp_path), _track_with_metros(tmp_path), _Broken(), _Homepages(), caps={"camp-07": 5},
             metros={"A": [0, 0, 1, 1]})


def test_seeding_copies_the_test_vetting_once(tmp_path):
    src = tmp_path / "src.db"
    conn = S.open_track(src)
    conn.execute("INSERT INTO overture_domains (campaign_id, domain, outcome, checked_at) "
                 "VALUES ('camp-07','glow.com','relevant','x')")
    conn.execute("INSERT INTO overture_metros (campaign_id, metro, rows, done_at) VALUES ('camp-07','A',1,'x')")
    conn.commit()
    track = S.open_track(tmp_path / "dst.db")
    assert S.seed_vetted(track, src) == 1 and S.seed_vetted(track, src) == 0
    assert track.execute("SELECT COUNT(*) FROM overture_metros").fetchone()[0] == 1


def test_the_daily_step_refuses_without_the_daily_jobs_lock(tmp_path, monkeypatch):
    monkeypatch.setattr(S.batch, "LOCK_PATHS", (tmp_path / "daily.lock", tmp_path / "loc.lock"))
    assert S.main(["--daily", "--from-daily-job"]) == 2


def test_the_extra_metros_are_real_lookups_appended_after_the_walks_metros():
    metros = S.load_metros(CONFIG)
    names = list(metros)
    assert names[0] == "Los Angeles" and "Jacksonville, Florida" in names
    assert names.index("Jacksonville, Florida") > names.index("Salt Lake City")
    for bbox in metros.values():
        xmin, ymin, xmax, ymax = bbox
        assert xmin < xmax and ymin < ymax and -180 <= xmin <= 180 and -90 <= ymin <= 90


def test_check_overrides_keep_soap_proportionally_low():
    assert S.checks_override(None) == S.DAILY_CHECKS_PER_CAMPAIGN
    assert S.checks_override(500) == {"camp-05": 500, "camp-06": 500, "camp-07": 500, "camp-08": 100}
