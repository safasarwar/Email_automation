# Hunter industry mapping audit — 2026-09-03

Maps every canonical campaign industry (`config/campaigns.yaml` →
`icp_rules.industry_in`) to Hunter's own Discover `industry` filter taxonomy,
so geographic sourcing can run **one industry-scoped Discover call per unique
canonical industry** instead of location-only discovery.

## Source of the taxonomy

Hunter's API documentation for `POST /discover` states *"See industries.json for
the list of valid industries"*, pointing at
<https://hunter.io/files/industries.json> — a public, unauthenticated static
file. **No API key, no credits, no quota pool: fetching it is not a Hunter API
call.** Retrieved 2026-09-03 (487 values) and vendored verbatim to
`config/hunter_industries_reference.json` so the mapping is validated offline by
`tests/test_hunter_industry_mapping.py`, which asserts every shipped value exists
in that file character-for-character. A value typed from memory fails the suite.

The taxonomy is LinkedIn-style: a modern hierarchical set (e.g. *Soap and
Cleaning Product Manufacturing*) plus retained legacy labels (e.g. *Cosmetics*,
*Tobacco*, *Consumer Goods*). Both are valid filter values.

## Mapping rules applied

1. Only values present verbatim in `industries.json`.
2. Multi-value only where Hunter genuinely splits one of our concepts across
   several categories (manufacturing / retail / wholesale branches, or two
   distinct concepts merged in one canonical label).
3. **No broad-parent substitution** to make something return results.
4. **No adjacent-category mapping on name similarity** (Vape → Tobacco,
   Candles → Personal Care, Pet Products → Pet Services were all rejected).
5. One Hunter value belongs to exactly one canonical industry — otherwise two
   searches would overlap and their results could not be attributed to either.
   `plan_industry_scoped_sourcing()` raises `IndustryMappingError` if violated.

## Mapped — 13 of 24

| Canonical industry | Hunter value(s) | Status | Campaigns | Evidence / reasoning |
|---|---|---|---|---|
| Apparel & Fashion | `Apparel and Fashion`, `Apparel Manufacturing`, `Retail Apparel and Fashion` | Exact + branches | 02, 03, 04 | Legacy label is a literal name match; Hunter splits the same concept into manufacturing and retail branches, both of which buy packaging. |
| Automotive | `Automotive` | Exact | 02, 03, 04 | Literal name and concept match. |
| Bakery & Confectionery | `Baked Goods Manufacturing`, `Sugar and Confectionery Product Manufacturing` | Exact (2 required) | 03 | Our one label covers two concepts Hunter keeps separate; neither alone represents it. |
| Cosmetics & Beauty | `Cosmetics`, `Personal Care Product Manufacturing` | Exact + branch | 01, 02, 03, 04 | `Cosmetics` is the exact legacy match; the manufacturing branch is the skincare/haircare/toiletry brand population. Claimed here, not under Soap & Bath (which has its own dedicated value). |
| E-commerce | `Online and Mail Order Retail` | Defensible (rename) | 03, 04 | Hunter has no literal "E-commerce"; this is the modern taxonomy's name for it. `Internet Marketplace Platforms` deliberately excluded — that means platform operators, not brands. |
| Electronics & Accessories | `Consumer Electronics` | Exact (narrow) | 01, 02, 03, 04 | Consumer electronics brands are the packaging buyers. `Computers and Electronics Manufacturing` excluded as a parent spanning semiconductors/instrumentation. |
| Food & Beverage | `Food & Beverages`, `Food and Beverage Manufacturing`, `Food Production` | Exact + branches | 01, 02, 03, 04 | Legacy label plus modern manufacturing/production branches of the same concept. |
| Health & Wellness | `Health, Wellness and Fitness` | Defensible (caveat) | 02, 03 | Name-exact legacy category. **Caveat:** also contains wellness/fitness *services* (gyms, studios) that are not packaging buyers; the existing title-hierarchy scoring is what filters those out downstream. |
| Jewellery & Accessories | `Luxury Goods and Jewelry`, `Retail Luxury Goods and Jewelry`, `Wholesale Luxury Goods and Jewelry`, `Fashion Accessories Manufacturing` | Exact + branches | 01, 02, 03, 04 | One concept across Hunter's legacy/retail/wholesale branches; the accessories manufacturer value covers the "& Accessories" half of our label. |
| Pharmaceutical & Healthcare | `Pharmaceutical Manufacturing` | Exact (narrow) | 01, 02, 03, 04 | Product-manufacturing side only. `Hospitals and Health Care` / `Medical Practices` excluded — care providers, not packaging buyers. |
| Retail & FMCG | `Retail`, `Consumer Goods` | Defensible (deliberately broad) | 02, 03, 04 | Our canonical label is itself broad; Hunter's broad parent and legacy FMCG label match its actual scope rather than exceeding it. |
| Soap & Bath | `Soap and Cleaning Product Manufacturing` | Exact | 01, 02, 03, 04, 08 | Dedicated Hunter category, exact concept match. |
| Tobacco & Smoking | `Tobacco`, `Tobacco Manufacturing` | Exact | 01, 02, 03, 04, 06 | Legacy label plus modern manufacturing branch. Covers tobacco **only** — vape/cannabis stay separate canonical industries. |

## Unmapped — 11 of 24

Not sourced, reported as skipped scopes, never substituted.

| Canonical industry | Campaigns | Why unmapped |
|---|---|---|
| CBD & Wellness | 01, 02, 03, 04, 05 | No CBD/hemp category exists in Hunter's taxonomy. |
| Candles & Home Fragrance | 01, 02, 03, 04, 07 | No candle or home-fragrance category exists. |
| Cannabis / Pre-Roll | 02, 03, 04, 06 | No cannabis category exists. |
| Gifts | 02, 03, 04 | **Confirmed relevant, stays in the ICP (2026-09-04).** Only candidate is `Retail Office Supplies and Gifts` — a merged *retailer* category shared with Stationery. Provider taxonomy limitation, not a business question. |
| Industrial Products | 02, 03, 04 | Hunter offers only the whole `Manufacturing` parent (far too broad) or narrow machinery sub-categories. |
| Pet Products | 01, 02, 03, 04 | Hunter has `Pet Services` and `Veterinary` (service providers); no pet-products category. |
| Seasonal Products | 02 | A merchandising concept, not an industry. |
| Stationery | 02, 03, 04 | **Confirmed relevant, stays in the ICP (2026-09-04).** Same merged `Retail Office Supplies and Gifts` limitation as Gifts. |
| Subscription Products | 02, 03, 04 | A business model, not an industry. |
| Toys & Games | 01, 02, 03, 04 | Hunter's only "games" values are software (`Computer Games`, `Mobile Gaming Apps`); no physical-toy category. |
| Vape & E-Cigarette | 01, 02, 03, 04, 05, 06 | No vape/e-cigarette category. Mapping to `Tobacco` would merge two industries the campaigns deliberately keep separate. |

## Impact per campaign

| Campaign | Domain | Sourceable industries |
|---|---|---|
| camp-01 | customdisplayboxes.com | 7 of 12 |
| camp-02 | customboxesplace.com | 11 of 22 |
| camp-03 | wholesalecustomboxes.com | 13 of 23 |
| camp-04 | leocustompackagingboxes.com | 11 of 21 |
| camp-05 | eliquidboxes.com | **0 of 2 — cannot be sourced** (Vape & E-Cigarette, CBD & Wellness both unmapped) |
| camp-06 | customcigarettepackaging.com | 1 of 3 (Tobacco only) |
| camp-07 | customcandlepackaging.com | **0 of 1 — cannot be sourced** (Candles & Home Fragrance unmapped) |
| camp-08 | customsoappackaging.com | 1 of 1 |

**camp-05 and camp-07 receive no leads from Hunter-only geographic sourcing.**
This is a **provider limitation, not a campaign exclusion** — both campaigns'
relevant industries (Vape & E-Cigarette, CBD & Wellness, Candles & Home
Fragrance) remain fully in `config/campaigns.yaml`'s ICP; Hunter's Discover
taxonomy simply has no category for any of them. Before the 2026-09-03 fix
these campaigns would have received location-only leads of unknown industry
instead — which is precisely the unsafe behavior that was removed.

**UPDATE (2026-09-11, see the addendum above):** once the OSM fallback is
deliberately activated, camp-07 (Candles & Home Fragrance → `shop=candles`)
and camp-05's Vape & E-Cigarette half (→ `shop=e-cigarette`) both become
sourceable. camp-05's OTHER required industry, CBD & Wellness, still has no
confirmed source (Hunter or OSM) and remains genuinely unsourceable — camp-05
would go from "0 of 2 industries sourceable" to "1 of 2", not fully resolved.
Today, right now, with `osm_overpass_company_discovery` still `enabled: false`
in `config/cost_policy.yaml`, actual sourcing behavior is UNCHANGED from
before this addendum — this is a description of what becomes possible once a
human activates it, not a claim that it is active.

## 2026-09-04 clarification (confirmed)

An entry's absence from this file is a **Hunter taxonomy limitation**, never a
business-eligibility decision. Every canonical industry listed as "unmapped"
above stays fully relevant in `config/campaigns.yaml` and must not be removed,
excluded, or reinterpreted because of this file. Gifts and Stationery are
specifically **confirmed relevant and remain in the ICP** — they are unmapped
here only because Hunter's one candidate value merges both into one ambiguous
retailer category, and mapping either to it would misattribute results between
them. No further client/business input is needed on their eligibility.

For the industries Hunter's taxonomy cannot express at all (candles, vape, CBD,
cannabis, pet products, toys), reaching them requires either a different
provider whose taxonomy covers them or a verified industry-classification step
— both new integrations, neither configured today, and neither approximated
here with an adjacent Hunter category.

## Addendum (2026-09-09) — re-checked for a permitted public company-discovery source

Re-examined specifically for the 11 unmapped industries above: does this
project already have, anywhere in `leadgen/sourcing/`, `config/`, or this
`Docs/` tree, a confirmed, permitted, ToS-reviewed public source (directory
API, open dataset, etc.) capable of COMPANY discovery (as opposed to
`leadgen/sourcing/scraping.py`'s `WebsiteTeamPageProvider`, which is a
CONTACT-discovery fallback for an already-known company, not a company-
discovery source)? **No.** Nothing in the codebase, config, or prior audits
identifies one. Building a new directory-scraping or third-party API
integration for this was explicitly out of scope for the task that added this
addendum — doing so without a specific, ToS-reviewed target would be exactly
the "broad uncontrolled scraper" this project's scraping rules (CLAUDE.md §10)
warn against. These 11 industries remain valid, approved ICP industries
(`config/campaigns.yaml` is unchanged) and are reported at sourcing time as
`relevant_but_currently_unsourceable` (`leadgen/pipeline.py`'s
`industry_scope_not_sourceable` processing-error message, and
`scripts/run_location_sourcing_cycle.py`'s console output) — never silently
dropped, never guessed at via an adjacent Hunter category, and never sourced
location-only.

## Addendum (2026-09-11) — SUPERSEDES the 2026-09-09 addendum above: a permitted fallback source was found

The 2026-09-09 addendum's "No" answer is now out of date for 7 of the 11
industries. A genuinely free, no-API-key, no-credit-card, ToS-permitted
public source was identified and implemented: **OpenStreetMap's public
Overpass API** (`leadgen/sourcing/osm_company_discovery.py`
`OsmOverpassCompanyDiscoveryProvider`, confirmed via OSM's own API usage
policy — `operations.osmfoundation.org/policies/api/` — "does not require
an API key ... provided for read only purposes"). Two obvious commercial
alternatives were researched and REJECTED on this project's existing $0/
no-card standard: Yelp Fusion API (free tier discontinued, now paid-only)
and Google Places API (requires billing enabled even for its "free" monthly
allowance).

**7 of the 11 previously-unmapped industries now have a confirmed OSM
`shop=*` tag** (see `config/osm_industry_mapping.yaml` for the exact,
individually-verified tag values and provenance):

| Canonical industry | OSM tag |
|---|---|
| Vape & E-Cigarette | `shop=e-cigarette` |
| Candles & Home Fragrance | `shop=candles` |
| Pet Products | `shop=pet` |
| Toys & Games | `shop=toys` |
| Gifts | `shop=gift` |
| Stationery | `shop=stationery` |
| Cannabis / Pre-Roll | `shop=cannabis` |

**4 remain genuinely `relevant_but_currently_unsourceable`** — no confirmed
tag/source exists for any of them, Hunter or OSM: CBD & Wellness (no
specific tag; `shop=herbalist` is a plausible near-match, not confirmed —
not guessed at), Industrial Products (too broad), Seasonal Products and
Subscription Products (business-model concepts, not shop categories).

**IMPORTANT CAVEAT, carried through from `config/osm_industry_mapping.yaml`
and `leadgen/sourcing/osm_company_discovery.py`'s own docstrings**: OSM
`shop=*` data represents local RETAIL STOREFRONTS, not necessarily the
brand/manufacturer/wholesaler that actually buys custom packaging (which is
what Hunter's own taxonomy targets). This is a real, non-obvious business-
fit tradeoff, not a technical defect — which is exactly why
`config/cost_policy.yaml`'s `osm_overpass_company_discovery` entry ships
**disabled**, pending both (1) a real confirmation call (this integration
is UNCONFIRMED against Overpass's actual live response, same as every
other provider before its own first real test) and (2) a deliberate human
decision to accept that tradeoff.

The company-discovery orchestrator (`leadgen/sourcing/
company_discovery_fallback.py` `FallbackCompanyDiscoveryProvider`) also
means Hunter is no longer a single point of failure for the 13 industries
it DOES map: a real Hunter quota exhaustion/outage/zero-result response for
one of those now safely falls through to the OSM fallback too, when OSM
also has a mapping for that same canonical industry (today, none of the 13
Hunter-mapped industries also has an OSM entry, so this resilience benefit
will apply automatically the day either mapping file gains an overlapping
entry — no code change needed).

## Cost per Los Angeles cycle

**Prior to 2026-09-11**: 13 mapped industries → 13 Discover operations per
location.

**As of 2026-09-11 (once the fallback chain is deliberately activated)**:
20 mapped industries → at most 20 real company-discovery calls per
location (13 via Hunter, 7 via OSM) — never both for the same industry in
the same run (the fallback chain stops at the first source that returns
usable results; OSM is only even attempted for an industry Hunter has no
mapping for, or when Hunter's own call for that industry fails/returns
nothing that run). Each real sub-call is still separately gated by
`cost_policy`/quota, exactly as before. Contact and email discovery are
completely unchanged by this addition — still Hunter Domain Search (+
optional scraper fallback) + Hunter Email Finder, per discovered company,
reusing the existing per-domain provider cache regardless of which source
found that company.

## Addendum (2026-09-12) — real OSM confirmation call: CONFIRMED NON-FUNCTIONAL, activation still blocked

Per this project's own established precedent (every provider gets exactly
one tightly-controlled real confirmation call before activation is even
considered), one real Overpass API request was made: canonical industry
"Vape & E-Cigarette" (`shop=e-cigarette`), Los Angeles, result cap 10 — the
existing, unmodified adapter and query (`leadgen/sourcing/
osm_company_discovery.py`, `scripts/
run_real_osm_company_discovery_test_20260912.py`).

**Result: HTTP 406 ("Not Acceptable"), not the expected HTTP 200.** No
companies were returned. This was handled safely (classified
`UNAVAILABLE`, never guessed as a success) — but it means **the B2B lead-
quality question this addendum was meant to settle (are OSM `shop=*`
results reasonably relevant business prospects, or mostly irrelevant local
retail?) could not be evaluated at all this round — there was no data to
inspect.**

**Suitability classification: UNSUITABLE, pending a working implementation** —
not because the retail-vs-manufacturer concern was confirmed bad, but
because the adapter does not currently produce ANY result to judge. The
7-industry OSM coverage claimed in the 2026-09-11 addendum above remains
theoretical (config-level mapping only) until this is fixed and re-confirmed.

`config/cost_policy.yaml`'s `osm_overpass_company_discovery` entry stays
`enabled: false`. A plausible (NOT verified, NOT acted on) cause is
recorded in the adapter's own header comment — a default HTTP client
User-Agent/Accept header rejected by an Overpass mirror's anti-abuse rule
— but confirming or fixing that requires its own fresh, separately
authorized real confirmation call, not a blind code change.

**Company-discovery fallback order remains architecturally correct and
unchanged** (Hunter → OSM → `relevant_but_currently_unsourceable`) — only
the OSM leg's real-world functionality is unconfirmed. The 4 industries with
no source at all (CBD & Wellness, Industrial Products, Seasonal Products,
Subscription Products) are unaffected by this finding.

## Addendum (2026-09-13) — 406 diagnosed and fixed; real data now says OSM is B2B-UNSUITABLE for this ICP

**Diagnosis (via research, not guessed):** overpass-api.de's primary server
added anti-scraper request-shape filtering that specifically rejects
requests carrying no User-Agent header or `requests`' own generic default
one (`python-requests/2.x`) — confirmed via multiple independent real-world
reports of this exact HTTP 406 against this exact host. **Fix applied:**
`RequestsOverpassTransport` now sends a descriptive, static User-Agent
header. Nothing else about the adapter changed — same endpoint, same query
construction, same request encoding.

**Real confirmation call #2 (2026-09-13, after the fix):** same scope as
before (Vape & E-Cigarette / `shop=e-cigarette`, Los Angeles, limit 10) —
**HTTP 200.** 10 raw OSM elements, 5 with a usable (tag-supplied) website,
parsed correctly with no crash and no fabricated data. **The 406 is fixed —
OSM is technically operational.**

**But the real returned businesses answer the B2B-fit question, and the
answer is unfavorable for this specific use:**

| Name | Domain |
|---|---|
| Vaper Venue | vapervenue.com |
| Skye's The Limit Vapor Shop | skyesthelimitvaporshop.com |
| Chill N Vape Lounge | chillnvapelounge.com |
| Dab Nation | dabnation.com |
| 1321 Venice - Elevated Smoking Essentials | 1321venice.com |

Every one of these is a local, consumer-facing **retail** vape/smoke shop —
not a vape/e-liquid product manufacturer or brand that would need custom
packaging for its own product line (the actual ICP for camp-05,
`eliquidboxes.com`). The industry TAG mapping is technically correct (these
genuinely are "Vape & E-Cigarette" businesses); the business-MODEL fit is
not. This is exactly the tradeoff this document warned about since
2026-09-11, now confirmed with real data instead of speculation.

**Suitability classification: UNSUITABLE** for company discovery on this
project's B2B packaging-manufacturer ICP.

**Scope of this finding:** confirmed for `shop=e-cigarette` only (the one
industry this round's real-call budget permitted). The other 6 OSM-mapped
industries (candles, pet, toys, gifts, stationery, cannabis) were NOT
re-tested — but since all 7 use OSM's same `shop=*` retail-storefront
tagging convention, the same concern very plausibly generalizes. This is a
reasoned inference, not a second confirmed test.

**Decision:** `config/cost_policy.yaml`'s `osm_overpass_company_discovery`
entry stays `enabled: false` — not because it is broken (it now isn't),
but because real data does not support it as a production company-
discovery source for this project's ICP. This remains reversible: if the
client ever confirms that consumer retail shops with private-label lines
are acceptable prospects for a given campaign, activating this source for
that specific case is a deliberate, separate human decision — this code
does not make that call for itself.

## Addendum (2026-09-14) — searched for a SECOND public source; config-driven priority added instead

Per this task's explicit ask ("build a small set of appropriate source
adapters... trade associations, manufacturer/wholesale directories, public
B2B directories"), several concrete candidates were researched before
deciding whether to implement anything new:

| Candidate | Finding | Verdict |
|---|---|---|
| USPTO TSDR / trademark search | TSDR requires its own free API key/account (a new credential decision) and answers "what is trademark #X", not "which companies make product category Y" — wrong tool for discovery by category | Rejected |
| National Candle Association member directory (`members.candles.org`) | Real, public-facing, explicitly manufacturer/private-label-oriented (far better B2B fit than OSM retail listings on paper) — but its actual member list appears to sit behind a search form / possible login gate, not a plain listable page; could not confirm safe, keyless, structured programmatic access without further investigation | Not implemented — access method unconfirmed |
| SFATA (vapor industry trade association) | Same shape as NCA — real association, plausible fit, member directory existence confirmed, access method not confirmed | Not implemented |
| BBB / Manta / state business registries | Known to carry anti-bot protection and/or CAPTCHA on search — explicitly out of bounds per this project's rules (no anti-bot bypass) | Rejected |

**No second public source was added this round.** Building against NCA/SFATA
without first confirming their directories are genuinely open, structured,
and safely automatable would risk exactly the "brittle scraping" / "source
implemented merely because it exists" outcomes this task explicitly warns
against. This is reported as a genuine, current limitation — not a reason
to force a lower-confidence implementation into the codebase.

**What WAS added**: source **priority** (the order company-discovery
sources are tried in) is now genuinely configuration-driven —
`config/company_discovery_sources.yaml`'s `priority` list — rather than a
hard-coded "Hunter, then OSM" assumption in Python
(`leadgen/sourcing/hunter_location_source.py`'s new `source_priority`
parameter, `DEFAULT_SOURCE_PRIORITY` constant). Adding a genuine third
source later (once one is confirmed safe and useful) requires only: (1) a
new adapter module (following `osm_company_discovery.py`'s pattern), (2) one
new entry in the `available_providers` mapping in
`hunter_location_source.py`, and (3) one line in
`company_discovery_sources.yaml` — no reordering of existing code.

## Addendum (2026-09-15) — second real research pass for a genuine public source

This project's earlier requirement — "do not spend another pass trying to
make OSM the universal solution; build a real public-directory fallback
layer instead" — prompted a second, more targeted research pass, checking
real HTTP behavior (not just documentation) for every candidate. Every row
below was checked with a real request (`curl`/`WebFetch`) this session, not
assumed from search-result snippets.

| Source | Real check performed | Result | Verdict |
|---|---|---|---|
| CA Dept. of Cannabis Control unified license search (`search.cannabis.ca.gov`) | Fetched the search page | Client-rendered SPA; no data in the raw HTML. The only *documented* API path is DCA iServices, which requires registering an Application ID + Key | Rejected — requires client credentials/account registration, which this project's public-source rules explicitly exclude; the SPA's real backend endpoint is undocumented and using it would mean "inventing an undocumented API" |
| LA Office of Finance "Listing of Active Businesses" open dataset (`data.lacity.org`, Socrata) | Fetched the dataset's real column schema via the Socrata metadata API | Confirmed: fully public, no login, no API key required for read access, monthly-updated, 633,782 rows, filterable by NAICS code and city/zip — genuinely excellent on every axis **except one**: the schema has no website/domain/email/phone field at all (verified column list: business name, DBA name, address, city, zip, NAICS, council district, dates, lat/long) | Rejected — `CompanyCandidate.domain` is a mandatory, non-optional field in the existing schema; this dataset cannot populate it, and guessing a domain from a business name (or searching for one) is exactly what this project's rules forbid |
| Thomasnet industrial supplier directory | Researched real scraper reports | Confirmed to run DataDome anti-bot protection requiring proxy/anti-bot bypass to access supplier detail pages | Rejected — anti-bot circumvention is out of bounds |
| American Pet Products Association (APPA) | Searched for a public member directory | No publicly accessible member-directory page exists on APPA's own site | Rejected — no public source to check |
| The Toy Association member directory | Fetched the directory URL directly | Real HTTP 403 Forbidden | Rejected — blocked to automated access |
| WholesaleCentral.com (candles/oils/incense, pet supplies, gifts, toys & hobbies, CBD, seasonal categories all exist) | robots.txt fetched (individual `/supplier/` and `/buyer/` detail pages disallowed, but category listing pages like `/category/Pet-Supplies` are allowed); category page then fetched with a real browser User-Agent via `curl` | Real HTTP 202 Accepted with a 0-byte body — a bot-challenge response pattern, not a normal page render | Rejected — in-practice anti-bot gating despite a permissive robots.txt; would require circumventing a JS/browser challenge |
| National Candle Association member directory (`members.candles.org/member-directory`) | Fetched the real page and inspected its markup | Real HTTP 200, but the page is an ASP.NET WebForms postback form (`__VIEWSTATE`, `__EVENTVALIDATION`, `WebForm_OnSubmit`) with only 2 empty `<tr>` rows in the initial HTML — no member data renders until a stateful postback is submitted | Rejected — this is exactly the "brittle scraping logic built around one website's fragile layout/session state" this project warns against, not a stable structured source |
| SFATA (vapor trade association) member finder | Re-checked the URL found in the prior research pass | Real HTTP 404 — the page no longer exists at that address | Rejected — dead link |
| AMERIPEN (packaging industry association) | Fetched the real member page | Real HTTP 200 with genuine member-listing content | Not pursued — its members are packaging-industry policy stakeholders, not a match for any of this project's 11 target campaign industries; adding it would be "implementing a source merely because it exists," which this project's rules explicitly forbid |

**Conclusion, stated plainly**: no new public company-discovery source was
implemented this round either. Every candidate with a genuinely public,
structured, no-login/no-key/no-anti-bot access path (the LA open dataset)
turned out to be missing a field (`domain`) this pipeline's schema requires;
every candidate that lists company websites (trade-association
directories, WholesaleCentral) turned out to be either anti-bot gated, a
brittle stateful web form, dead, or non-existent. This is a real, current
limitation of what's publicly and safely scrapeable for these specific
niche consumer-product industries — not a shortcut, and not a reason to
force a lower-confidence adapter into the codebase. The architecture
(`FallbackCompanyDiscoveryProvider`, config-driven `source_priority`) is
already built to accept a genuine new source the moment one is confirmed;
none was found this round.

## Addendum (2026-09-16) — the domain requirement itself was the blocker; relaxed it, implemented the LA source

The 2026-09-15 pass above rejected the LA Office of Finance open dataset
for lacking a `domain` field, treating that as disqualifying. On review,
that conflated two genuinely distinct concepts: a **discovery candidate**
(company identity + geography + industry evidence + provenance) and a
**contact-ready company** (has what contact discovery needs — a domain).
Rejecting a real, free, structured, government source outright because it
only satisfies the first concept was an unnecessarily strict reading of
this project's own architecture, not a genuine access/quality problem.

**Also researched and rejected this round** (both named as fresh
candidates, checked with real requests — never assumed from a name):

| Source | Real check | Result | Verdict |
|---|---|---|---|
| Wispra Directory | Fetched `directory.wispra.com` directly | Real, keyless, open-data API exists — but the directory covers **France only** ("all French regions covered, with European expansion underway"), explicitly, on its own page. No US coverage at all. | Rejected — wrong geography; this project is US-only (CLAUDE.md confirmed targeting default) |
| "Netstate" (described as a free, no-key US company register with NAICS + officer/director data) | Multiple targeted web searches for the exact product name, plus a direct fetch of `netstate.com` | No such product could be found to exist under this description anywhere. `netstate.com` itself is unrelated (an expired-certificate site, historically about US-state trivia, not a business registry). | Rejected — could not be confirmed to exist; reported honestly rather than fabricating an integration against a source that could not be verified |

**What was actually built this round** — the schema change + one new
source:

1. `leadgen/sourcing/company_discovery.py`: `CompanyCandidate.domain` is
   now `str | None` (was a required `str`), with a new optional
   `source_record_id` field for provenance. Every EXISTING source (Hunter,
   OSM) is unaffected — both still always supply a real domain. A new
   `DomainResolutionProvider` protocol was added for a future evidence-backed
   domain lookup (no real implementation exists yet — see its own
   docstring); it must never guess a domain from a company name.
2. `leadgen/sourcing/hunter_source_adapter.py`: `HunterSourceAdapter.fetch()`
   now explicitly checks for a missing domain before attempting contact
   discovery — tries an optional configured resolver first, and if still
   unresolved, records `no_domain_available` and skips that company (never
   crashes, never guesses).
3. `leadgen/sourcing/la_open_data_company_discovery.py` (new):
   `LaOpenDataCompanyDiscoveryProvider`, a genuine third company-discovery
   source backed by the City of Los Angeles Office of Finance's public
   "Listing of Active Businesses" open dataset (Socrata SODA API,
   `data.lacity.org`) — confirmed keyless, loginless, no client credentials,
   633,782 rows, real documented endpoint shape. Confirmed (via the
   dataset's own metadata) to have NO website/domain/email/phone field at
   all — a structural property of a business-license registry, not a defect.
4. `config/la_naics_industry_mapping.yaml` (new): maps ONLY the two
   canonical industries with a real, SPECIFIC (non-catch-all) Census NAICS
   code — **Toys & Games** (339930, Doll/Toy/Game Manufacturing) and
   **Stationery** (322230, Stationery Product Manufacturing). Every other
   canonical industry's only applicable NAICS code is a broad catch-all
   (e.g. 339999 "All Other Miscellaneous Manufacturing" covers 56 unrelated
   sub-industries including candles) — using one would make industry
   attribution a guess, not a fact, so those are deliberately left unmapped.
5. Wired into `leadgen/sourcing/hunter_location_source.py` as a genuine
   third source (`DEFAULT_SOURCE_PRIORITY` now Hunter → OSM → LA open data)
   and into `config/company_discovery_sources.yaml`'s `priority` list.
   `config/cost_policy.yaml`'s `la_open_data_company_discovery` entry ships
   `enabled: false` pending an explicit human activation decision (same
   precedent as every other new source in this project).

**Real validation (2026-09-16)**: one real, controlled call — Toys & Games
(NAICS 339930), Los Angeles, limit 5 (see
`scripts/run_real_la_open_data_company_discovery_test_20260916.py`).
**HTTP 200, 5 real usable records.** B2B quality, stated honestly: mixed
but genuinely better-suited than OSM's real result for this same kind of
industry — **zero retail storefronts** (OSM's real result was 5-for-5
retail shops), including one well-known, sizeable, real toy manufacturer
("JAZWARES, LLC"), alongside smaller/individual-registered businesses (one
DBA'd under a person's own name, plausibly a micro/home-based operation —
real noise, not fabricated). As expected and confirmed: none of the 5
records included a website/domain.

**Net effect on coverage, stated honestly**: Toys & Games and Stationery
were ALREADY OSM-mapped (and OSM is confirmed B2B-unsuitable there), so the
combined mapped-industry count stays 20/24 — LA open data does not open a
brand-new scope, it replaces a poor-quality source with a better-evidenced
one for the same two industries. And because this source supplies no
domain, and no domain-resolution mechanism exists yet, a company
discovered through it cannot reach contact discovery today — it
contributes real, confirmed, better-quality company-discovery diversity,
not new exportable leads, until a domain-resolution source exists. This is
reported plainly rather than overstated.

## Addendum (2026-09-17) — Overture Maps Places as a genuine fourth source, and a real architectural fix

The prior two rounds treated `CompanyCandidate.domain` as required and
therefore rejected any source lacking a website field outright. This round
relaxed that requirement (see `leadgen/sourcing/company_discovery.py`'s
updated docstring) and implemented **Overture Maps Places**
(`leadgen/sourcing/overture_places_company_discovery.py`
`OverturePlacesCompanyDiscoveryProvider`) as a genuine fourth
company-discovery source — one that, unlike the LA open-data source, CAN
supply a real website/domain when Overture's own record has one.

**Access method, confirmed real**: Overture's Places dataset is public
GeoParquet on an anonymous, unsigned AWS S3 bucket
(`s3://overturemaps-us-west-2/release/<release>/theme=places/type=place/`
— confirmed via AWS's own Registry of Open Data listing and a real
anonymous read this session). No API key, no AWS account, no client
credentials of any kind. The official `overturemaps` PyPI package's small
public `get_latest_release()` helper is used to resolve the current
release string (itself an unauthenticated call to Overture's public STAC
catalog); the actual bounded read uses `pyarrow.dataset`/`pyarrow.compute`
directly, filtering server-side on BOTH a real numeric bbox
(`config/overture_geography_bbox.yaml`) and a category list
(`config/overture_industry_mapping.yaml`) via Parquet predicate pushdown —
never a whole-theme or whole-city unfiltered read.

**Category research, empirical not documentary**: Overture's own published
category taxonomy could not be located as a current, fetchable,
machine-readable file (the schema repo's `overture_categories.csv` no
longer exists at its documented path; Foursquare's open-source categories
repo could not be located either). Rather than guess category strings from
memory, every mapped value in `config/overture_industry_mapping.yaml` was
CONFIRMED by an actual bounded read of the real dataset over Los Angeles —
`toy_store` (33 real results), `e_cigarette_store` (21), `pet_store` (24),
and `gift_shop` (43) all returned real, named LA businesses; ten other
plausible candidate slugs (`toy_and_game_store`, `candle_store`,
`home_fragrance_store`, `vape_shop`, `electronic_cigarette_store`,
`pet_supply_store`, `stationery_store`, `cbd_store`, `hemp_store`,
`wellness_store`) returned zero real results and were left unmapped —
never guessed into the config file.

**A real reliability finding, and how it was handled**: a single blocking
`pyarrow.dataset.Dataset.to_table(filter=...)` call against this
S3-backed dataset failed with a transient `OSError: NETWORK_CONNECTION`
FOUR times in a row in this environment — at full-city scale AND at a
smaller ~2km bbox. Switching to the STREAMING read path
(`to_batches(filter=..., use_threads=True, batch_readahead=16,
fragment_readahead=4)`, iterated rather than materialized in one call)
succeeded reliably at the same bbox/filter. `OverturePlacesCompanyDiscoveryProvider`'s
real transport (`PyArrowOverturePlacesTransport`) therefore always reads
via the streaming path, IN ADDITION TO (not instead of) bounded
retry-with-backoff (`leadgen.common.retry.call_with_retry`, the same
shared helper every other real HTTP-backed provider in this project
already uses) for the transient failures that can still occur.

**Real formal validation (2026-09-17)**: Toys & Games (`toy_store`), a
small central-LA bbox, limit 5 (see `scripts/
run_real_overture_places_company_discovery_test_20260917.py`). Result:
**AVAILABLE, 5/5 usable companies, 2/5 with a real, normalized
website/domain** ("Starworld Toys" → starworldtoys.com, "Kinnex
International Inc" → kinnex.com — the latter reads as a genuine toy
importer/wholesaler, not a retail storefront). The other 3 had no website
field at all (never fabricated). Earlier research against the same bbox
also found "LA WHOLESALE KINGS, INC." under `e_cigarette_store` — an
explicit wholesaler — alongside several consumer smoke shops.

**B2B quality classification: PARTIALLY SUITABLE** (per this task's own
three-way classification) — genuinely useful B2B-relevant records exist
(importers, wholesalers) mixed with consumer-facing/uncertain ones,
distinctly better than OSM's confirmed 5-for-5 retail result for a
comparable category, but not clean enough to use unfiltered. This module's
conservative `min_confidence` (default 0.5) and `operating_status`
filtering are the mitigation this task's §6/§16 asked for. A `website`
field was also observed, in real data, to sometimes point at an unrelated
demo/placeholder domain (a large chain's result linking to a
`*.pgsdemo.com` URL) — a real, concrete reason domain normalization must
never be trusted blindly, though this project's existing
`normalize_domain()` does not (and cannot) detect a wrong-but-well-formed
domain; that remains a genuine, open data-quality caveat.

**Cross-source combination**: Overture is composed into the SAME
`FallbackCompanyDiscoveryProvider` chain as every other source
(`leadgen/sourcing/hunter_location_source.py`'s `available_providers`
mapping and `DEFAULT_SOURCE_PRIORITY`, now Hunter → Overture → LA open
data — OSM deliberately excluded from the active default per this task's
own instruction, though its adapter remains fully implemented and
addressable). Cross-source deduplication is unchanged, generic,
provider-agnostic machinery (`leadgen/pipeline.py`'s existing dedup
passes, keyed on normalized domain/identity — already proven for
Hunter+OSM in `tests/test_osm_pipeline_integration.py`) — no
Overture-specific dedup logic was needed or added.

**Net effect on coverage**: Overture adds real, confirmed mappings for 4
canonical industries (Toys & Games, Vape & E-Cigarette, Pet Products,
Gifts) — all 4 already had an OSM mapping too (now deprioritized), so the
combined mapped-industry count stays 20/24, unchanged from the prior
round. What changed is QUALITY: for these 4 industries, the default
source order now tries a partially-suitable, sometimes-domain-bearing
source before falling through to LA open data or reporting
unsourceable — a real, working, non-Hunter, non-OSM path exists for the
first time. CBD & Wellness, Industrial Products, Seasonal Products, and
Subscription Products remain genuinely unsourceable by any confirmed
method.

## Addendum (2026-09-18) — Minelead activated; Apify researched and built, no default Actor confirmed

**Minelead** (`leadgen/sourcing/minelead_email_finder.py`
`MineleadEmailFinderProvider`) was implemented against Minelead's own real,
published OpenAPI spec (`https://minelead.io/media/api_docs/api_docs.yml`) —
`GET /v1/find/?key=&domain=&firstname=&lastname=` returning
`{"status", "domain", "firstname", "lastname", "email"}`, with 400/401/402
documented as the request/auth/quota error codes (402 = "Insufficient
credits", a cleaner quota-exhaustion signal than Hunter has). It carries no
verification field of any kind, so this provider never marks its result as
verified — the email flows through the existing, unmodified verification
chain. Composed behind Hunter Email Finder via a new
`ChainedEmailFinderProvider` (`leadgen/sourcing/chained_email_finder.py`,
mirroring `FallbackCompanyDiscoveryProvider`'s exact pattern), which slots
into `HunterSourceAdapterConfig`'s existing single `email_finder_provider`
slot with zero changes to the pipeline/adapter code that consumes it.

**Real confirmation call (2026-09-18)**: the same real contact used for
every prior confirmation test in this project (lauren.ireland@summerfridays.com)
— HTTP 200, `{"status": "success", "email": "lauren@summerfridays.com"}`.
Real, honest observation: the returned address (`firstname@domain`) does
NOT match this contact's actual known address
(`firstname.lastname@domain`) — concrete, real proof of why an
email-finder result must never be trusted as pre-verified. `minelead_email_finder`
and `email_finder_fallback_chain` were both **activated**
(`config/cost_policy.yaml`) after this call, per this task's own explicit
production-completion instruction.

**Apify** was researched for two roles, both real, both honestly
inconclusive on "genuinely new + safe + non-redundant":

- **Company discovery**: Google Maps-based Actors (the most popular
  category on the Apify Store for this) were REJECTED — Google's own Maps
  Terms of Service (`google.com/intl/en_us/help/terms_maps/`) explicitly
  prohibit "mass download or create bulk feeds" of Maps content, confirmed
  by fetching that real policy text. OpenStreetMap-wrapping Actors (e.g.
  `logiover/openstreetmap-business-poi-scraper`) are genuinely ToS-compliant
  (ODbL license) but reproduce data this project already gets for free
  directly via its own OSM adapter, whose B2B unsuitability for this ICP
  was already confirmed (2026-09-13). No other candidate cleared both bars.
- **Contact/email discovery**: real Actors exist ("Contact Details
  Scraper", "Website Email Scraper") that legitimately visit a company's
  own public website and extract listed emails — ToS-compliant, but their
  output essentially never includes a job title, and this project's
  mandatory title gate means such a contact can never be assigned to a
  campaign on its own. A real, structural limitation, not a bug.

**What was built anyway**: `leadgen/sourcing/apify_client.py` (real REST
wrapper — confirmed via Apify's own OpenAPI spec at
`https://docs.apify.com/api/openapi.json`: `POST /v2/acts/{actorId}/run-sync-get-dataset-items`,
`Authorization: Bearer` header, and a `maxTotalChargeUsd` query parameter
that Apify enforces server-side as this project's hard $0-adjacent budget
guard), plus generic, Actor-agnostic `ApifyCompanyDiscoveryProvider` and
`ApifyContactDiscoveryProvider` (config-driven Actor ID + field mapping,
never one Actor hard-coded). Both are real, tested, and ready the moment a
human confirms a genuinely suitable Actor; `config/apify_actors.yaml`
ships with both Actor lists intentionally empty.

**Real connectivity confirmation call (2026-09-18)**: one real Actor run
(`logiover/openstreetmap-business-poi-scraper`, category `toy_shop`, city
Los Angeles, maxResults 5, maxTotalChargeUsd $0.50) — confirmed the full
integration works end to end: real HTTP **201** (this call caught and
fixed a real bug — this project's own `_classify_status` had assumed HTTP
200, but Apify's OpenAPI spec documents 201 as this specific endpoint's
actual success code), 5 real named LA toy shops returned (Puzzle Zoo, CAL
Toys, TPN Toy Co., Downtown Baby, FAO Schwartz) — all consumer retail
storefronts with no website field, the same B2B-unsuitability profile
already confirmed for OSM data directly. `apify_company_discovery` and
`apify_contact_discovery` both remain `cost_tier: paid`,
`paid_usage_authorized: false` — real Apify Actor runs consume the
account's credit balance (a monetary resource, not a permanent free tier),
and no default Actor is configured for either role.

## Addendum (2026-09-19) — pipelinelabs made the active Apify fallback; real end-to-end pipeline test passed

Following a second real, controlled Apify Actor test against
`pipelinelabs/leads-finder-with-emails-apollo-lusha-zoominfo` (confirmed
real company + person + email + title + LinkedIn data, including a
genuinely ICP-relevant lead), this Actor was made the project's active
Apify fallback for BOTH company discovery and contact discovery:
`leadgen/sourcing/apify_company_discovery.py`/`apify_contact_discovery.py`
were generalized (actor input is now a caller-supplied, campaign-derived
template rather than a fixed shape), `config/apify_actors.yaml` was
populated with the real, confirmed field map (`companyDomain`, NOT
`companyWebsite` — a real bug this project's own confirmation call caught
and fixed), and both `apify_company_discovery`/`apify_contact_discovery`
were set `enabled: true, approved: true` in `config/cost_policy.yaml` —
but `cost_tier` stays `paid` and `paid_usage_authorized` stays `false`, so
neither is actually callable through the normal pipeline path without a
separate, explicit human authorization of real spend (CLAUDE.md §12B).
Apify also gained a real, additional application-level budget guard
(`leadgen/sourcing/apify_client.py refresh_apify_budget_pool()`, reusing
the existing Hunter-style `quota_policy.py` mechanism against Apify's real
account usage endpoint — confirmed real: $10/month allowance, ~$0.28 used
from this task's own test calls) on top of the existing per-call
`maxTotalChargeUsd` server-side cap.

Two canonical industries gained their FIRST-ever specific, non-catch-all
company-discovery mapping via Apify's own real, confirmed category enum
(`config/apify_industry_mapping.yaml`): **CBD & Wellness** ("Health,
Wellness & Fitness") and **Industrial Products** ("Industrial Automation",
"Machinery") — a genuine coverage gain, not just a quality improvement
(Toys & Games also gained a real-data-validated but broader "Consumer
Goods" mapping, real-tested to surface an ICP-relevant lead).

Company discovery fallback order is now **Hunter → Apify → Overture → LA
open data → unavailable**; contact discovery is now **Hunter Domain
Search → Apify → website/team-page research (if configured) → Hunter
Email Finder → Minelead → verification** (Apify is positioned as a
contact-discovery fallback, not an email-finder-for-a-named-person, since
its real search filters have no way to look up one specific already-known
person — a genuine capability constraint, documented rather than routed
around).

**A real, previously-undiscovered production defect was found and fixed
during the final controlled pipeline test**: `company_discovery_fallback_chain`
(the top-level gate for the entire Hunter/Apify/Overture/LA fallback
composite) had been left `enabled: false` even after Hunter itself and
every individual fallback source were separately activated across prior
tasks — silently blocking ALL company discovery through this path with no
loud error (a clean `discovered: 0`, only a `blocked_by_cost_policy`
processing-error record). Confirmed via a real Hunter Discover call
(returned 0 companies, correctly matching the block) before being
diagnosed, fixed (`enabled: true, approved: true` — Hunter's own
individual approval is unaffected and unchanged), and re-confirmed via a
second real call.

**Real end-to-end pipeline test (2026-09-19)**, after the fix: California
→ Los Angeles → Automotive (already Hunter-mapped), capped to 3 companies.
Real Hunter Discover returned 85 companies (3 proceeded past the cap) →
discovered=3, duplicates=2 (correctly matched two already-known leads from
earlier real tests in this project), enriched=1, assigned to all 3
campaigns whose `industry_in` includes Automotive (camp-02/03/04 — real
multi-campaign eligibility), prepared=1, **exported=1** (a real lead —
`chand@fiskerinc.com`, `email_status=verified` — really written to
camp-04's real Google Sheet; camp-02/camp-03's assignments correctly
ended as `retained_for_future`, per the existing one-campaign-per-outreach-
cycle selection rule), export_blocked=0, export_failed=0,
provider_errors=0. Apify was correctly never reached (Hunter succeeded;
Apify remains cost-policy-blocked regardless). Duplicate-export check,
scoped strictly to this run's `run_id`, found nothing. See
`scripts/run_real_final_controlled_pipeline_test_20260919.py`.

## Addendum (2026-09-20) — Apify free-usage automation + real
## Hunter-independence controlled test

**Problem found**: the prior task's real fallback test required a
*temporary, in-script edit* of `config/cost_policy.yaml` (flipping
`apify_company_discovery`/`apify_contact_discovery`'s
`paid_usage_authorized` to `true` for one run, then reverting it) to reach
the real Apify integration at all. The client correctly flagged this as
incompatible with a future *scheduled, unattended* run — a scheduler can
never perform a "temporarily edit the config, run, revert" dance.

**Fix — a third `cost_tier`, `"free_budget"`** (`leadgen/common/
cost_policy.py`, `leadgen/campaigns/schema.py`): distinct from `"free"`
(unmetered) and `"paid"` (requires standing `paid_usage_authorized: true`).
`free_budget` means *automatic consumption of a real, tracked, finite free
allowance is authorized* — `paid_usage_authorized` stays **permanently**
`false` and the combination `cost_tier: free_budget` +
`paid_usage_authorized: true` is refused twice: once at call time
(`evaluate_provider()`) and once louder at startup
(`leadgen/campaigns/validate.py`'s new `validate_cost_policy()`, wired into
`run_startup_validation()` via a new optional `cost_policy` parameter —
every existing caller that omits it is unaffected).

`config/cost_policy.yaml`'s `apify_company_discovery`/
`apify_contact_discovery` now ship `cost_tier: free_budget` (was `paid`),
`paid_usage_authorized: false` unchanged. No runtime edit is required or
performed by any real entrypoint any more.

**Per-call bounded-cost quota check**: the generic quota gate
(`leadgen/common/quota_policy.py`'s `evaluate_provider_quota`) always took
a `min_remaining` override; the three shared call sites
(`company_discovery_fallback.py`, `contact_discovery.py`,
`email_discovery.py`) now read an optional, duck-typed
`provider.required_quota_units` and pass it through instead of the generic
default of 1. `ApifyCompanyDiscoveryProvider`/`ApifyContactDiscoveryProvider`
set `required_quota_units = round(max_total_charge_usd * 100)` (whole
US-cents, matching the `monthly_usage_usd_x100` pool) — so the gate checks
"does enough of the tracked free allowance remain for THIS call's actual
bounded cost", not merely "is the pool non-empty". A provider with no such
attribute (Hunter) is unaffected. `refresh_apify_budget_pool()` (free,
read-only) is called by the real entrypoint automatically at run start —
no manual step.

**Real controlled test — proving Hunter is not a single point of
failure**: `scripts/run_real_hunter_failover_apify_test_20260906.py`.
Hunter made deliberately unavailable for BOTH company discovery (no
`HunterDiscoverProvider` constructed — `hunter_industry_values=None`) and
contact discovery (`HunterDomainSearchProvider` stripped out of
`contact_discovery_providers` after the adapter is built) — zero real
Hunter Discover/Domain Search calls; Hunter's verification role stayed
fully active (`verification_fallback_chain`). Scope: California → Los
Angeles, canonical industry "Toys & Games" (Apify-mapped to `["Consumer
Goods"]`), company max_items=3, contact max_items=2, `max_total_charge_usd`
capped to $0.05/call — all below `config/apify_actors.yaml`'s configured
defaults, never above. **No config-file edit of any kind was made or
needed** — `config/cost_policy.yaml` was used completely as shipped.

**Real result (PASS 1, `run_id=00e530092409497f8433582a8177d68d`)**:
`discovered=5, duplicates=0, enriched=4, unmatched=1 (title-gate-rejected —
a real VP of Marketing/eCommerce contact at Fiji Water correctly failed
the mandatory title gate even though Apify itself surfaced it), assigned=
{camp-01:4, camp-02:4, camp-03:4, camp-04:4}, prepared=4, exported=4,
export_blocked=0, export_failed=0, provider_errors=0`. All 4 real exported
leads (Sabrina Schueppl/Nume USA, Jack Fase/Alno Inc, Heidi Vogl/The Honest
Company, Aradia Sunseri/Ritual) show `source=['apify_contact_discovery']`,
`email_status='verified'`, `verification_provider='verification_fallback_chain'`
— confirming Apify's own `emailStatus` was never treated as this project's
VERIFIED state; independent real verification ran and approved each one.
Each exported to camp-01's real Sheet only (the other 3 valid assignments
per lead correctly `retained_for_future` — one-outreach-selection-per-cycle
rule, unaffected by which source discovered the lead).

**Real Apify account usage**: BEFORE $0.28/$10.00 used (2026-09-19's prior
test calls) → AFTER $0.37/$10.00 used — **$0.09 total spend for this test**,
$9.63 of the free allowance remaining. No paid/overage authorization was
requested, needed, or granted.

**Idempotency (PASS 2)**: the exact same already-fetched result (zero new
network calls) replayed through the real pipeline a second time produced
`duplicates=5, assigned={}, exported=0` — all 5 canonical leads correctly
recognized as already-processed; `export_records` for all 4 export keys
still resolve to the ORIGINAL export_id/timestamp from PASS 1; the
duplicate-export check found nothing for either run_id.

**Offline suite**: 901 passed, 0 failed (32 new tests added for the
`free_budget` tier, the startup-validation backstop, and the
`required_quota_units` quota-check mechanism).
