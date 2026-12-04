# Client Lead Automation

Automated B2B lead-generation and email-campaign preparation pipeline.

Sources, normalizes, deduplicates, and enriches B2B leads; verifies each
lead's final email address against a hard deliverability gate; scores it
against each campaign's ICP rules; assigns it to **every** campaign it
validly matches (zero, one, or several — see below); prepares
personalization independently per assignment; and exports each approved
assignment to that campaign's Google Sheet. ReachInbox pulls from each
Sheet to send — this pipeline never sends email or talks to ReachInbox
directly.

This project follows [`CLAUDE.md`](CLAUDE.md) as its SOP — read it before
making architectural changes.

## Campaigns

There are 8 campaigns, one per real packaging domain
(`Docs/campaigns/custom_packaging_domain_details_only.pdf`), each with its
own Google Sheet: 5 domains with 4 mailboxes each, 2 domains with 2
mailboxes each, 1 domain with 1 mailbox (25 mailboxes total). All campaign
definitions — `campaign_id`, `campaign_name`, `domain`, `mailboxes`,
`icp_rules`, `minimum_score`, `exclusions`, `template_ids`,
`google_sheet_id` — live in [`config/campaigns.yaml`](config/campaigns.yaml).
Global pipeline settings, including the expected campaign/mailbox shape
used for startup validation and the title-tier scoring weights, live in
[`config/pipeline.yaml`](config/pipeline.yaml). Adding, removing, or
changing a campaign means editing `campaigns.yaml`, never pipeline code.

Confirmed ICP defaults applied to all 8 campaigns (CLAUDE.md §4): USA-only
geography, no numeric company-size cutoff (intent noted, not enforced), a
three-tier job-title hierarchy (primary/secondary/executive — see
`config/campaigns.yaml`), and one exclusion rule (irrelevant roles: HR,
Recruiter, IT, Accountant, Sales Representative, Customer Service,
Administrative). No industry exclusions and no minimum order-volume
requirement are configured — none have been confirmed. `google_sheet_id`
is intentionally still empty for every campaign — no real Sheet has been
provided yet, so `leadgen/campaigns/validate.py`'s startup gate correctly
blocks a real run until it is.

### Multi-campaign assignment

A canonical lead may be assigned to multiple campaigns at once — e.g. a
candle company is genuinely relevant to both the candle specialist domain
and the broad/wholesale domains. `priority` is never used to force a
single winner or discard a valid secondary match. See
`leadgen/campaigns/router.py` and CLAUDE.md §3.

## Zero-cost policy and minimum necessary data

The pipeline must never spend money or trigger paid usage automatically —
this is absolute (CLAUDE.md §12B). [`config/cost_policy.yaml`](config/cost_policy.yaml)
is the allow-list every external provider call is checked against, one
provider at a time; there is no global flag anywhere that disables the gate
itself, only narrow per-provider permission. `leadgen/common/cost_policy.py`
enforces it in code before any sourcing/enrichment/verification call. An
unrecognized or `unknown` `cost_tier` is treated as paid — fail closed —
until a human confirms otherwise. Nothing is enabled by default; turning a
provider on, or authorizing paid usage for one specifically, is a
deliberate human edit to that file that no pipeline code path may ever make
on its own.

Separately, [`config/data_policy.yaml`](config/data_policy.yaml) is the
allow-list of fields the pipeline may ever retrieve, each with a documented
downstream purpose (CLAUDE.md §11A/§11B) — phone numbers, LinkedIn URLs,
revenue, employee count, etc. are not retrieved unless a specific campaign
declares it actually needs one. No enrichment is ever performed solely to
generate "interesting" personalization facts — only fields already
available or required by ICP scoring/verification/export are requested.

## Pipeline stages

Order matters and is enforced by `leadgen/pipeline.py` (CLAUDE.md §12A).
Campaign routing is split across enrichment (CLAUDE.md §3): a cheap
pre-enrichment *candidate* phase that only ever rules campaigns out, and an
*authoritative* phase after enrichment/verification that independently
scores every remaining candidate and keeps every one that passes.

0. **Config validation** (`leadgen/campaigns/validate.py`) — hard-stops before any lead is processed.
1. **Sourcing** (`leadgen/sourcing/`) — pluggable `SourceAdapter`s, gated by cost policy.
2. **Normalization** (`leadgen/normalization/`).
3. **Pre-enrichment dedup** (`leadgen/dedup/pre_enrichment.py`) — cheap/local matching only.
4. **Pre-routing eligibility** (`leadgen/campaigns/eligibility.py`, CLAUDE.md §3 Phase 1) — rules OUT impossible campaigns; empty result → `unmatched` immediately, skipping everything downstream.
5. **Targeted enrichment** (`leadgen/enrichment/`) — only fields required by the lead's *candidate* campaigns; gated by cost policy.
6. **Post-enrichment dedup** (`leadgen/dedup/post_enrichment.py`) — recomputes candidates on any merge.
7. **Email selection** (`leadgen/verification/email_selection.py`).
8. **Email verification** (`leadgen/verification/email_verify.py`) — hard export gate; provider-agnostic, TTL-cached.
9. **Authoritative campaign routing** (`leadgen/campaigns/router.py` + `leadgen/scoring/icp.py`, CLAUDE.md §3 Phases 3-4) — scores every candidate independently; every campaign that clears `minimum_score` and hits no `exclusions` becomes an approved `(lead, campaign)` assignment, all retained.
10. **Campaign prep** (`leadgen/campaign_prep/`) — runs once per approved assignment.
11. **Final export validation** (`leadgen/export/final_validation.py`) — per assignment.
12. **Export** (`leadgen/export/google_sheets.py`) — writes each approved assignment to its own campaign's Sheet; idempotent on `campaign_id + lead_id`.

Cross-cutting: **suppression** (`leadgen/suppression/`) checked at every
downstream-facing stage, always overrides campaign rules. **Storage**
(`leadgen/storage/`) is SQLite; `campaign_assignments` is the append-only
many-side table (one canonical lead → zero/one/many current assignments —
see `repository.list_current_assignments()`). **Errors**
(`leadgen/common/errors.py`) always recorded. **Runs**
(`leadgen/observability/`) get a `run_id` and an end-of-run summary.
**Quarantine** (`leadgen/quarantine/`) is for genuinely uncertain/
suspicious cases — never triggered merely because a lead matches multiple
campaigns.

## Status

Fully implemented and tested against mocked providers — no real Apollo,
enrichment, verification, or Google Sheets API integration exists yet (none
has been selected/configured), and no paid provider is enabled anywhere.

```
.venv\Scripts\python.exe -m pytest -q
```

201 tests pass (0 skipped) as of the last run in this environment,
including a full mocked end-to-end suite (`tests/test_pipeline_e2e.py`)
covering source → export.

## Try it

`scripts/run_pipeline_demo.py` runs the real workflow end to end against
the real `config/campaigns.yaml`, using local mock providers (never a real
API call) and a handful of synthetic example leads chosen to demonstrate
multi-campaign assignment, a title-based exclusion, geography-based
rule-out before any provider call, and suppression:

```
.venv\Scripts\python.exe scripts\run_pipeline_demo.py
```

It first runs startup validation against the *real* config (expected to
report the 8 missing `google_sheet_id` values — that's the gate working
correctly), then substitutes clearly-fake demo Sheet IDs on an in-memory
copy only, so the rest of the workflow can run against a mocked
`InMemorySheetWriter`. Nothing is written back to `config/campaigns.yaml`.

## Setup

```
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
copy .env.example .env   # then fill in API keys, once real providers are selected
```
