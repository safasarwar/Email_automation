# CLAUDE.md — Client Lead Automation Project SOP

## 1. Mission

Build and maintain a reliable, configuration-driven B2B lead-generation and campaign-preparation pipeline.

The pipeline is responsible for:

1. Sourcing leads from approved data-provider APIs and permitted web/directories.
2. Normalizing and validating lead/company data.
3. Deduplicating leads.
4. Enriching missing information.
5. Checking suppression/do-not-contact rules.
6. Scoring leads against campaign-specific ICP rules.
7. Assigning each eligible lead to every campaign it validly matches (zero, one, or several — see §3).
8. Preparing campaign-ready lead data, personalization fields, and sequences, independently per assignment.
9. Exporting each approved assignment to its campaign's Google Sheet.
10. Recording what happened so failures can be diagnosed without manually inspecting code.

The pipeline DOES NOT send emails and DOES NOT integrate directly with ReachInbox.

ReachInbox independently pulls/syncs leads from the appropriate Google Sheets.

**Narrow exception (client-authorized 2026-11-16): read-only suppression
feedback.** `scripts/run_reachinbox_feedback_sync.py` /
`leadgen/suppression/reachinbox_feedback.py` may READ ReachInbox's blocklist
(its CSV export, or the API's read-only endpoints once the API is unlocked —
it is locked on the current plan) and may only ADD internal suppression
entries. It never sends email, never changes a campaign, lead or setting in
ReachInbox, and never removes an internal suppression. Everything else in
this section still applies.

---

# 2. CRITICAL CAMPAIGN ARCHITECTURE

There are exactly 8 campaigns in the current setup.

There are 8 sending domains with the following mailbox distribution:

- 5 domains have 4 mailboxes each = 20 mailboxes
- 2 domains have 2 mailboxes each = 4 mailboxes
- 1 domain has 1 mailbox = 1 mailbox
- Total = 25 mailboxes

Each campaign corresponds to one sending domain and has its own Google Sheet.

Therefore:

- 8 campaigns
- 8 domains
- 25 mailboxes
- 8 Google Sheets

The actual domains, mailbox addresses, and Google Sheet IDs MUST NOT be hardcoded into application logic or this file.

They belong in configuration/database/secret configuration.

The relationship is:

Campaign
→ Domain
→ Mailboxes
→ ICP/routing rules
→ Google Sheet destination

The pipeline must remain configuration-driven.

Adding or changing a campaign must NOT require rewriting pipeline logic.

---

# 3. CAMPAIGN ROUTING IS A CORE SAFETY REQUIREMENT

## CONFIRMED: multi-campaign eligibility

A canonical lead may legitimately match, and be assigned to, **zero, one,
or multiple** campaigns simultaneously. This is not an error state. For
example, a candle company placing a bulk order can be genuinely relevant
to a specialist candle campaign, a wholesale/bulk campaign, and a broad
packaging campaign all at once — the pipeline must retain every valid
match, never force a single winner merely to satisfy a "one campaign per
lead" assumption. `priority` is NOT a mandatory tie-breaker for ordinary
multi-campaign eligibility — it does not exist to discard a valid
secondary opportunity, only for optional reporting/human-review use.
There is accordingly no automatic "matched more than one campaign →
ambiguous → quarantine" outcome; that used to be forced ambiguity under an
earlier single-assignment design and is now the normal, expected case.

Three distinct concepts, not to be conflated:

1. **Campaign eligibility** — the lead matches a campaign's ICP/routing
   criteria (§3 Phase 1 candidate, Phase 3 scoring).
2. **Campaign assignment** — the lead is approved for that campaign
   (Phase 3/4 outcome, one record per (lead, campaign) pair).
3. **Export** — an approved assignment is placed into that campaign's
   Google Sheet (§5). Eligibility/assignment never implies export on its
   own — export still requires passing §12A's verification gate and
   §12/§13's suppression checks, independently per assignment.

The routing process must be deterministic and traceable, and happens in two
distinct phases. A lead must never be treated as having a final campaign
assignment before enrichment/verification have actually run, and enrichment
must never be scoped against a campaign assignment that does not exist yet.

A lead must contain/persist:

- source
- source_record_id when available
- company information
- contact information
- processing status

Each (lead, campaign) **assignment** must separately contain/persist:

- campaign_id
- campaign_name or slug
- routing/scoring result (score + matched/excluded rules, explainable per §14)
- assignment status (assigned/rejected/campaign_prepared/exported/export_blocked/export_failed)
- export status

Never route based on hardcoded conditions scattered throughout Python files.

## Phase 1 — pre-routing eligibility (candidate campaigns)

Runs before enrichment, using only whatever fields are already available
from sourcing, normalization, and pre-enrichment dedup. No external
enrichment call may be made to compute this.

For each active campaign, using only currently-known fields, determine
whether the campaign can already be ruled OUT (e.g. a known country
excluded by that campaign's `geography_in`). A campaign that cannot yet be
ruled out remains a **candidate**. This phase is deliberately permissive —
it never asserts a match, it only removes campaigns that are already
impossible given what is known so far.

If the candidate set becomes empty, the lead is immediately marked
`unmatched` and skips enrichment, deduplication pass 2, email verification,
and scoring entirely — there is no campaign it could ever be routed to, so
spending provider quota on it would violate both the zero-cost policy
(§12B) and the minimum-necessary-data policy (§11A).

## Phase 2 — targeted enrichment

See §11B. Enrichment is scoped to the lead's *candidate* campaigns from
Phase 1, plus any field required unconditionally for email
selection/verification/suppression/export — never to an "assigned"
campaign, because none exists yet at this point in the pipeline.

## Phase 3 — authoritative campaign scoring/routing

Runs after enrichment, post-enrichment dedup, and email verification,
against the canonical lead's current candidate set — recomputed against
the merged record if post-enrichment dedup (§12) merged it with another
lead (see §12 "Post-merge consistency"). This is the only phase allowed to
declare a campaign match:

1. Apply campaign-specific ICP/routing rules (§14) to EACH remaining
   candidate campaign, independently.
2. Each candidate that clears `minimum_score` and hits no `exclusions`
   rule → assigned. Every candidate gets an outcome (assigned or
   rejected) — none are silently skipped.
3. If zero candidates are assigned → lead-level `unmatched`, with a reason.
4. If one or more candidates are assigned → all of them are retained as
   valid assignments (§3 "CONFIRMED: multi-campaign eligibility"). Do NOT
   collapse to one via `priority` or any other tie-break; do NOT mark
   multiple valid matches as `ambiguous`.

Quarantine (§28) remains available for genuinely uncertain/suspicious
cases (bad data, conflicting enrichment, provider anomalies) — never for
the mere fact that a lead matched more than one campaign.

Never silently choose a random campaign, and never silently drop a valid
assignment.

The final Google Sheet destination for a given assignment must always be
derived from:

`assignment.campaign_id → campaign configuration → google_sheet_id`

Never accept an arbitrary sheet ID from a caller as the export destination.

---

# 4. CAMPAIGN CONFIGURATION

Campaign configuration must be centralized.

A campaign configuration should support at minimum:

- campaign_id
- campaign_name
- active/inactive status
- domain
- mailbox list
- target countries/regions
- target industries
- target company-size ranges
- target job titles/roles
- ICP scoring rules
- minimum score
- exclusions
- Google Sheet ID
- Google Sheet worksheet/tab name
- campaign-specific personalization/template identifiers
- optional priority
- configuration version

Mailbox addresses are configuration data, not code.

The pipeline does not send through these mailboxes. The mailbox information exists so campaign ownership and configuration remain explicit and auditable.

Never store API keys, passwords, OAuth secrets, mailbox passwords, or private credentials in CLAUDE.md or source code.

Use environment variables and/or credential files excluded by `.gitignore`.

## CONFIRMED targeting defaults

These are confirmed business decisions, applied as configuration values
(`config/campaigns.yaml` / `config/pipeline.yaml`), never hardcoded in
pipeline code:

**Geography.** All 8 campaigns target the USA only for now
(`geography_in: ["United States"]`). Other countries may be added later —
this must stay a configuration value, never a hardcoded check.

**Company size.** No numeric employee/revenue threshold is confirmed yet.
`company_size_min`/`company_size_max` stay `null` — do not invent a
cutoff. The stated direction (prioritize established small-to-mid-market,
not obvious micro/solo operators) is documented here as intent, not
enforced by any numeric filter until a real threshold is confirmed. The
fields remain configurable so one can be added later without a schema
change.

**Job titles — tiered hierarchy.** `icp_rules` uses three separate title
lists, not one flat list, because titles are not equally strong signals:

- `title_keywords_primary` — highest relevance (procurement/purchasing/
  packaging roles: Procurement Manager, Purchasing Manager, Buyer, Senior
  Buyer, Category Manager, Packaging Manager, Packaging Engineer, etc.)
- `title_keywords_secondary` — supply-chain/operations roles (Supply
  Chain Manager, Director of Operations, VP Operations, etc.)
- `title_keywords_executive` — Founder/Owner/CEO/President/COO. Executive
  roles are particularly relevant at smaller companies where purchasing
  may be handled directly by leadership — but that size-conditioned boost
  is not implemented yet (no confirmed size threshold to condition on,
  see above); executive is just its own tier for now.

Scoring (§14, `leadgen/scoring/icp.py`) weights each tier via
`PipelineConfig.title_tier_weights` (`config/pipeline.yaml`) — primary
must always score `>=` secondary and `>=` executive
(`leadgen/campaigns/validate.py` enforces this ordering at startup). The
specific numeric weights are provisional pending client confirmation of
real point values; only the ORDER is confirmed.

**Irrelevant roles.** Unless source data explicitly indicates otherwise,
exclude obviously unrelated roles: HR, Recruiter, IT, Accountant, Sales
Representative, Customer Service, Administrative. Implemented via the
generic `exclusions` mechanism with a `contains_any` operator, matched
word-boundary and case-insensitive against `job_title` — never naive
substring matching, since short tokens like "IT"/"HR" would otherwise
false-match inside unrelated words (e.g. "Digital").

---

# 5. GOOGLE SHEETS EXPORT

There are 8 separate Google Sheets, one per campaign.

The exporter operates on one (lead, campaign) **assignment** at a time — a
lead approved for multiple campaigns is exported once per assignment,
independently. The exporter must:

1. Accept a prepared assignment with a validated campaign_id, scoped to a
   specific approved (lead, campaign) pair — never a bare lead alone.
2. Resolve the destination Sheet ID from campaign configuration.
3. Validate that the campaign configuration is active and complete.
4. Write only to that campaign's sheet.
5. Record the export result against that specific assignment.
6. Avoid duplicate exports when the same lead/assignment is processed again.
7. Retry transient Google API failures with bounded exponential backoff.
8. Never create duplicate rows because of a retry.
9. Log enough information to diagnose an export failure.
10. Fail safely rather than silently dropping a lead or an assignment.

The exporter must be idempotent, per (lead, campaign) pair.

A network timeout after a successful Google Sheets write must not cause the same lead/campaign pair to be inserted twice on the next retry.

Use a stable export key/idempotency key such as:

`campaign_id + lead_id`

or another deterministic unique identifier. This key is naturally scoped
per assignment already — a lead exported to campaigns A and C produces two
independent keys, never conflated.

Do not use row numbers as permanent identifiers.

If a campaign has no configured Google Sheet, that assignment must enter an explicit `export_blocked`/error state and must not be sent to another campaign's sheet — other approved assignments for the same lead are unaffected.

---

# 6. PIPELINE MUST BE SAFE TO RE-RUN

The entire pipeline should be designed to be idempotent and re-runnable.

Running the same command twice should not:

- duplicate leads
- duplicate campaign assignments
- duplicate Google Sheet rows
- repeatedly consume expensive provider credits unnecessarily
- overwrite valid data with empty values
- create conflicting campaign records

Each stage should have clear input/output states.

Prefer processing records by stable IDs and statuses rather than blindly processing everything every run.

Examples of useful states:

- discovered
- normalized
- validated
- suppressed
- duplicate
- enriched
- scored
- assigned
- campaign_prepared
- export_pending
- exported
- export_failed
- unmatched
- ambiguous
- blocked

`ambiguous` is not an automatic outcome of a lead matching multiple
campaigns — that is expected, valid, and retained as separate assignments
(§3). It remains available for a genuinely uncertain/contradictory case
that a human should review (§28).

Use timestamps and error reasons.

---

# 7. NO SILENT FAILURES

This is a critical project rule.

Never catch an exception and continue as though everything worked.

Bad:

```python
try:
    do_something()
except Exception:
    pass
```

Also bad:

```python
except Exception:
    print("error")
```

without recording the failed record/state.

Every failure must have:

- stage
- operation
- lead_id if available
- campaign_id if available
- provider if applicable
- error type
- useful error message
- timestamp
- retryability
- attempt count

Transient failures should be retried automatically where safe.

Permanent failures should be recorded and surfaced.

---

# 8. RETRIES, RATE LIMITS, AND EXTERNAL APIS

External APIs are unreliable and rate-limited.

Every provider integration must handle:

- HTTP timeouts
- connection errors
- HTTP 429 rate limits
- 5xx server errors
- malformed responses
- expired/invalid credentials
- quota exhaustion
- pagination
- partial results

Retries must be bounded.

Do not retry permanent errors indefinitely.

Use exponential backoff with jitter for transient failures.

Respect provider rate limits.

Provider-specific code must be isolated behind adapters so that replacing Apollo/Hunter/etc. does not require rewriting the pipeline.

Never assume an API's free quota will always exist.

If a provider reaches its quota:

- mark the provider as temporarily unavailable/quota_exhausted
- log the event
- continue using another configured source when possible
- otherwise finish safely with a clear partial-run status

A provider running out of credits must NOT corrupt the pipeline.

---

# 9. MULTI-SOURCE FALLBACK

The initial lead sources are:

- data-provider APIs
- web/directory scraping

The architecture must support multiple providers.

Do not make Apollo a required dependency for the whole pipeline.

The pipeline should be able to run with:

- provider A only
- provider B only
- scraping only
- multiple providers together

Source adapters should normalize all results into the same internal Lead schema.

If one source fails, the rest of the pipeline should not crash unnecessarily.

A run should report partial success when appropriate.

---

# 10. SCRAPING RULES

Scraping must only target sources where automated access is permitted.

Respect:

- robots.txt where applicable
- website terms
- rate limits
- access restrictions
- reasonable request frequency

Do not build brittle scraping logic around one website's HTML layout.

Use isolated scraper adapters.

If a target website changes its structure, one scraper should fail without corrupting other source adapters.

Never treat a scraping failure as proof that a lead does not exist.

---

# 11. LEAD DATA QUALITY

Normalize data before downstream processing.

At minimum:

- normalize email casing
- trim whitespace
- normalize domains
- normalize URLs
- normalize phone formats where possible
- normalize country names
- normalize job titles
- preserve original source values where useful for auditing

Do not overwrite useful existing values with null/empty values from a later source.

Prefer:

`new value if valid and non-empty, otherwise existing value`

Keep provenance where practical.

---

# 11A. MINIMUM NECESSARY DATA / ENRICHMENT POLICY

This pipeline exists specifically to prepare leads for email campaigns.

Therefore, the system must follow a **minimum necessary data** principle.

Do NOT retrieve or enrich data merely because a provider makes the field available.

Every external data field must have a documented downstream purpose.

A field may only be requested if it is required for at least one of:

1. campaign ICP scoring/routing
2. email discovery/selection
3. email verification
4. suppression/compliance
5. campaign personalization
6. required Google Sheets export

## Do NOT request by default

Unless explicitly required by a campaign configuration, do not retrieve:

- phone numbers
- direct dials
- personal phone numbers
- postal addresses
- LinkedIn URLs
- revenue
- employee count
- technology stacks
- social profiles
- unrelated firmographic information
- unrelated contact details

If a campaign does not use a field, the pipeline should not spend provider resources obtaining it.

If a provider returns extra data as part of a bundled response, store only the fields required by the current pipeline configuration where practical.

Do not build logic around unused fields.

The canonical allowed-field list and each field's approved purpose(s) are configuration, not code (see `config/data_policy.yaml`).

---

# 11B. CAMPAIGN-SPECIFIC ENRICHMENT REQUIREMENTS

Enrichment requirements must be configuration-driven.

Different campaigns may require different information.

Before an enrichment call, determine exactly which fields are still missing and required for the lead's **candidate** campaigns (§3 Phase 1 — pre-routing eligibility). A lead has no assigned or authoritatively-eligible campaign yet at this point in the pipeline; enrichment is scoped by candidacy, never by a final assignment that doesn't exist until §3 Phase 3/4.

Example:

If campaign routing only needs:

- company
- domain
- country
- job title
- contact name
- email

then the system must not request phone, revenue, employee count, LinkedIn, or unrelated fields.

Do not perform an enrichment call when no required external field is missing.

---

# 12. DEDUPLICATION

Deduplication must happen before campaign export, in two required passes. Neither pass alone is sufficient.

## Pass 1 — pre-enrichment deduplication (cheap/local only)

Runs immediately after normalization, before any external enrichment call.

Use only inexpensive/local information already present in the source data:

- exact normalized email
- exact source/provider record ID
- exact company domain + exact contact identity
- conservative exact contact-name/domain match when sufficiently reliable

Do NOT make external enrichment calls merely to determine whether an obvious duplicate exists.

This pass exists to eliminate clear duplicates before any expensive or limited external enrichment operation — a duplicate lead must never trigger a duplicate provider call.

## Pass 2 — post-enrichment authoritative deduplication

Runs after enrichment, using the richer information enrichment produced.

This second pass exists because enrichment may reveal that two records are actually the same person/company even when the initial source data did not make that obvious.

## Matching rules (both passes)

Use deterministic matching only:

1. exact normalized email
2. exact company/domain + contact identity
3. other conservative matching rules

Do not use aggressive fuzzy matching that could merge two legitimate people.

A lead can exist in the system only once as the canonical lead record, while campaign assignment/export history remains separately traceable.

If a lead already exists and is already exported to a campaign, reprocessing it must not create another row.

## Post-merge consistency

When Pass 2 merges two records into one canonical lead, every downstream stage — candidate/eligibility state, targeted-enrichment field requirements, scoring, authoritative routing, campaign preparation, and export — must operate on the canonical record's complete merged data, never on a pre-merge copy of either record that fed into it.

Pre-routing eligibility (§3 Phase 1) is cheap and local, so it is always safe — and required — to recompute it against the canonical record immediately after a Pass 2 merge, before authoritative routing (§3 Phase 3) runs. Do not try to detect whether the merge "actually changed anything relevant" first; always recompute.

A record that loses a merge is terminal: its status becomes `duplicate`, it points at the canonical lead via `duplicate_of_lead_id`, and no further pipeline stage processes it independently. Every stage from this point on references leads only by their current canonical `lead_id`.

---

# 12A. EMAIL VERIFICATION — HARD EXPORT GATE

**This is a non-negotiable deliverability requirement.**

The pipeline MUST export **only leads whose final email address has passed the configured email-verification policy**.

An email being syntactically valid, having an MX record, or merely being returned by a data provider is NOT sufficient to mark it as verified.

## Required verification hierarchy

Use the strongest reliable verification method available within the configured providers and budget. Where available, verification may use a reputable email-verification API/provider, provider-supported verification status, DNS/MX checks as supporting evidence, SMTP-level checks only when technically appropriate and permitted, and conservative local syntax/domain validation.

Do NOT claim an email is verified solely because syntax is valid, the domain exists, the domain has MX records, a provider returned the address, the address looks realistic, or an SMTP connection succeeded without sufficient evidence of mailbox validity.

## Normalized verification status

Every lead must have an explicit verification status. Recommended statuses include:

- `verified`
- `valid`
- `risky`
- `unknown`
- `invalid`
- `disposable`
- `role_based`
- `blocked`
- `verification_failed`
- `not_verified`

Provider-specific statuses may be mapped into this normalized model, but the mapping must be explicit and tested.

### FINAL EXPORT RULE

**ONLY `verified` leads may be exported to Google Sheets by default.**

Do NOT export risky, unknown, invalid, not_verified, verification_failed, disposable, blocked, or otherwise unverifiable addresses. If a provider uses a different positive status such as `valid`, that status must be explicitly mapped and approved in configuration before it can pass the export gate.

**When uncertain, do not export.**

## Verification must happen after enrichment

The pipeline must verify the **final email address that will actually be exported**. If enrichment changes the email address after verification, the previous verification result is invalidated and the new address MUST be verified again.

Recommended order:

Sourcing → normalization → pre-enrichment deduplication → pre-routing campaign eligibility (§3 Phase 1) → targeted enrichment (§3 Phase 2) → post-enrichment deduplication → final email selection → email verification → authoritative campaign scoring/routing (§3 Phase 3) → final campaign assignment (§3 Phase 4) → campaign preparation → final export validation → Google Sheets

This order was updated to add the two deduplication passes described in §12, and to split campaign routing into a pre-enrichment candidate phase and a post-verification authoritative phase (§3) — enrichment can never be scoped against a campaign assignment that doesn't exist yet. Verification's position and precedence as a hard gate is unchanged.

## Verification failures must never bypass the gate

If the verification provider is unavailable, rate-limited, out of credits, or returns an uncertain/error result, the affected lead MUST NOT be exported. Do NOT convert `verification_failed` or `unknown` into `verified`. The pipeline may continue processing other leads, but the affected lead must remain in an explicit pending/failed state.

This gate takes precedence over the zero-cost policy (§12B) and the minimum-necessary-data policy (§11A). A lead with no reliable, explicitly-approved verification result — including one blocked by cost policy — must remain pending/quarantined and must NOT be exported. Neither policy may be used to weaken or bypass this gate.

## Verification evidence must be stored

Persist at least the normalized email, verification status, verification provider, verification timestamp, verification result/reason, provider request ID when available, and verification configuration/version. Use a configurable freshness/TTL policy and do not reuse stale verification results indefinitely.

## Defense-in-depth export protection

The Google Sheets exporter itself MUST enforce the verification gate. It must reject any lead whose final verification status is not explicitly approved for export. This rule applies to **all 8 campaign Google Sheets**. A caller must not bypass the rule by manually supplying a campaign ID, Sheet ID, or arbitrary status.

## Sending-domain reputation protection

The purpose of this hard gate is to protect the reputation of all 8 sending domains. **A smaller list of genuinely verified emails is preferable to a larger list containing risky or unknown emails.** Do not sacrifice verification quality for lead volume.

## Google Sheet audit fields

Where appropriate, export `email`, `email_status`, `verification_provider`, `verified_at`, and `verification_reason`. Never export API keys, passwords, OAuth tokens, or other credentials.

## Automated tests are mandatory

Tests MUST prove that:

1. verified email → export allowed
2. valid-but-not-approved status → export blocked
3. risky email → export blocked
4. unknown email → export blocked
5. invalid email → export blocked
6. verification provider failure → export blocked
7. stale verification → re-verification required
8. email changed after verification → re-verification required
9. direct exporter call with an unverified lead → blocked
10. all 8 campaign exports enforce the same verification gate

**No campaign-specific configuration may weaken this global verification rule.** Global verification and suppression rules always override campaign rules.

---

# 12B. ZERO-COST POLICY — HARD PROJECT CONSTRAINT

This project must operate under a strict **zero-cost policy**.

The pipeline must NOT spend money or trigger paid usage automatically, now or in the future.

Never:

- purchase API credits
- upgrade a provider/account
- trigger paid API usage
- automatically fall back to a paid provider
- automatically activate paid features
- incur charges without explicit human configuration and approval

Every external provider/API call must be checked against the configured cost policy before execution.

## Pre-call checklist

Before making a provider call, determine:

1. Is this provider enabled?
2. Is this provider explicitly approved for this project?
3. Is this provider allowed under the zero-cost policy?
4. Is the required information already available locally?
5. Is the lead already processed?
6. Is the required data already cached?
7. Can the operation be completed using a free/local method instead?

If the provider is not permitted under the configured zero-cost policy:

- DO NOT call it.
- Record `blocked_by_cost_policy`.
- Preserve the lead state.
- Continue with other permitted sources/providers where possible.

If all permitted providers are unavailable or exhausted, the pipeline must finish safely with a clear partial-run status.

Never silently substitute a paid provider.

Never silently upgrade an account.

Never assume a provider's free tier is permanent or unlimited for the project.

**The zero-cost policy must be enforced in code** (`leadgen/common/cost_policy.py`, `config/cost_policy.yaml`), not merely documented here.

This policy cannot be weakened or bypassed by campaign-specific configuration. It never overrides the email-verification hard gate (§12A) — a call blocked by cost policy still results in the affected lead not being exported, never in the gate being skipped.

## Enforcement is unconditional — this policy is absolute

There is no configuration flag that disables the zero-cost gate itself. `config/cost_policy.yaml` only ever grants permission narrowly, per provider — it has no global switch that turns enforcement off.

Authorization to use a paid provider is scoped to that one provider (its own `paid_usage_authorized` entry) — never a blanket switch that also authorizes other providers. An unrecognized, missing, or `unknown` `cost_tier` is treated as **paid** — fail closed — until a human confirms otherwise.

No pipeline code path may ever set `enabled`, `approved`, or `paid_usage_authorized` to `true` for any provider, under any condition — not on retry, not on quota exhaustion, not as a fallback, not because a run would otherwise fail. These values are human-edited configuration only, read-only at runtime. If a run cannot proceed without a provider that isn't permitted, the run finishes with a clear partial/blocked status instead — it never asks the pipeline itself to grant the missing permission.

---

# 13. SUPPRESSION / DO-NOT-CONTACT

Maintain a central suppression list.

Check suppression before allowing a lead downstream.

Suppression examples may include:

- unsubscribe
- prior bounce
- explicit do-not-contact
- existing customer exclusions
- manually blocked domains/emails

Suppression must be checked at every stage where a lead could move downstream.

A suppressed lead must never be exported to any of the 8 campaign sheets.

Do not allow a campaign-specific rule to override a global suppression rule.

Global suppression always wins.

---

# 14. ICP SCORING

ICP scoring must be configuration-driven.

Do not bury campaign targeting rules throughout application code.

A score should be explainable.

Store:

- total score
- individual scoring factors
- matched rules
- excluded rules
- final segment
- campaign decision

Example:

```text
score = 82
industry_match = +20
country_match = +15
company_size_match = +15
job_title_match = +20
technology_match = +12
```

Do not use an opaque score that cannot be explained later.

---

# 15. CAMPAIGN PREPARATION

Campaign preparation may create:

- personalization fields
- subject lines
- opening lines
- message variables
- follow-up sequence data
- campaign segment
- campaign metadata

This stage prepares data only.

It MUST NOT:

- send email
- call ReachInbox
- manipulate mailbox sending
- mark a lead as sent when it has only been prepared

Sending status belongs to the external sending platform.

The pipeline's final state is exported/prepared, not sent.

---

# 16. GOOGLE SHEET SCHEMA

All 8 sheets should use a consistent core schema unless a documented campaign-specific field is required.

Every field in the default schema must have a documented downstream purpose — routing, personalization, email selection, verification, suppression, or a genuine ReachInbox/Sheet requirement (audit/idempotency). A field with no real downstream purpose is not part of the default schema; it is not enriched or exported merely because a provider could supply it (§11A).

## Default required fields

| field | purpose |
|---|---|
| `lead_id` | export/audit — stable idempotency reference |
| `campaign_id` | export/audit — defense-in-depth identification of which campaign this row belongs to |
| `campaign_name` | export/audit — human-readable |
| `company_name` | personalization, export |
| `company_domain` | routing (ICP), email selection, email verification, export |
| `industry` | routing (ICP), export |
| `company_size` | routing (ICP), export |
| `country` | routing (ICP), suppression, export |
| `first_name` | personalization, export |
| `last_name` | personalization, export |
| `job_title` | routing (ICP), personalization, export |
| `email` | email selection, email verification, suppression, export |
| `email_status` | verification, export — required per §12A |
| `verification_provider` | verification, export — required per §12A |
| `verified_at` | verification, export — required per §12A |
| `verification_reason` | verification, export — required per §12A |
| `source` | export/audit — provenance (§29) |
| `source_record_id` | export/audit — provenance (§29) |
| `ICP_score` | routing, export — explainability (§14) |
| `segment` | routing, export — explainability (§14) |
| `personalization fields` | personalization — only fields actually used by the assigned campaign's templates |
| `sequence/template ID` | export — ReachInbox/Sheet requirement, identifies which sequence to use |
| `prepared_at` | export/audit |
| `exported_at` | export/audit |
| `export_id` | export/audit — idempotency reference |
| `pipeline_version` | export/audit — traceability (§30) |

## Removed from the default schema

`company_website` and `city` were in an earlier draft of this schema but have no documented downstream purpose in the current campaign rules (no `icp_rules` dimension uses either, and no campaign template currently requires them). They are not part of the default required/exported fields.

Either may be added for a *specific* campaign if that campaign's `template_ids` genuinely uses it for personalization (e.g. a "saw your site" opener) — but that is an explicit per-campaign opt-in (see `config/data_policy.yaml`'s `optional_fields`), never a default, and never a reason to make an enrichment call. If the field is already present for free from sourcing, it may be stored for that campaign; it is not fetched.

Never rely on column position alone when possible.

Map fields by explicit header names.

If a required header is missing, fail clearly rather than silently writing data into the wrong columns.

---

# 17. DATABASE / SQLITE

SQLite is the current source of truth.

Google Sheets is an export destination only.

Do not treat Google Sheets as the primary database.

Store enough information in SQLite to reconstruct what happened during a run.

At minimum maintain records for:

- leads
- companies
- campaigns
- campaign assignments — many-to-many: one canonical lead may have zero,
  one, or several current assignments, each independently traceable (§3)
- suppression entries
- export records — one per (lead, campaign) assignment, not one per lead
- run logs
- errors/retry attempts

Use migrations/schema versioning rather than randomly modifying database tables.

Do not delete historical processing information simply because a lead was reprocessed.

---

# 18. RUNS AND OBSERVABILITY

Every pipeline execution should have a unique run ID.

Record:

- start time
- end time
- pipeline version
- configuration version
- source counts
- validation counts
- duplicate counts
- suppression counts
- enrichment counts
- campaign assignment counts (per campaign — a lead with multiple
  approved assignments contributes to each campaign's count)
- unmatched count
- ambiguous count (genuinely uncertain cases only — not incremented
  merely because a lead matched multiple campaigns, see §3/§6)
- prepared count
- exported count
- failed count
- provider quota/errors

At the end of a run, produce a concise summary.

Example:

```text
Run: 2026-08-24T...
Discovered: 1,000
Valid: 812
Duplicates: 91
Suppressed: 24
Enriched: 697
Assigned:
  Campaign A: 180
  Campaign B: 142
  Campaign C: 95
  ...
Unmatched: 51
Ambiguous: 12
Prepared: 530
Exported: 525
Export failures: 5
```

A failed run should tell the user what failed and what can safely be retried.

---

# 19. DRY RUN MODE

The pipeline must support a dry-run mode before real exports.

Dry run should:

- source/prepare according to configuration
- show campaign assignments
- validate Sheet configuration
- validate required fields
- show what would be exported
- NOT write to Google Sheets
- NOT send email
- NOT consume sending-platform actions

Use dry run when implementing or changing routing/export logic.

---

# 20. CONFIGURATION VALIDATION

Before a real pipeline run, perform a startup configuration check.

Validate:

- all 8 campaigns exist
- campaign IDs are unique
- all active campaigns have a domain
- mailbox counts match configured campaign data
- total configured mailboxes are 25
- every active campaign has exactly one Google Sheet destination
- Google Sheet IDs are non-empty
- required credentials exist
- campaign routing rules are valid
- no two campaigns accidentally share a destination sheet unless explicitly allowed
- no campaign references a missing provider/configuration
- configuration version is valid

If configuration is invalid, STOP BEFORE PROCESSING LEADS.

Do not discover configuration errors halfway through a large run.

---

# 21. MAILBOX STRUCTURE VALIDATION

The expected current structure is:

- 5 campaigns/domains with 4 mailboxes each
- 2 campaigns/domains with 2 mailboxes each
- 1 campaign/domain with 1 mailbox

Total: 25 mailboxes.

The pipeline does not send mail, but it should validate the campaign/mailbox configuration because campaign ownership depends on it.

Do not assume the mailbox count forever if configuration changes later. Make the expected structure configurable while validating the current configuration against the expected setup.

---

# 22. SECURITY

Never commit:

- API keys
- passwords
- OAuth tokens
- service-account private keys
- mailbox credentials
- `.env`
- local databases containing sensitive lead data

Use `.env` and protected credential files.

Keep credentials out of logs.

Never print full API keys.

Never log mailbox passwords or OAuth tokens.

Sanitize exception messages when they may contain secrets.

---

# 23. TESTING REQUIREMENTS

Do not consider a stage complete merely because it runs once.

Each important stage must have automated tests.

At minimum test:

### Campaign routing

- lead matches Campaign A → A
- lead matches only Campaign B → B
- lead matches no campaign → unmatched
- lead matches multiple campaigns → ALL valid matches retained as separate
  assignments, none discarded, none forced to a single winner via priority
- a rejected candidate is still recorded (audit: why NOT assigned)
- suppressed lead → blocked regardless of candidate campaigns
- inactive campaign → cannot receive leads
- missing Sheet ID → export blocked for that assignment only, other
  assignments for the same lead unaffected

### Export

- correct campaign → correct Sheet ID
- Campaign A cannot write to Campaign B's sheet
- retry after timeout does not duplicate
- repeated export is idempotent
- missing required columns causes clear failure

### Provider failures

- 429 response
- 5xx response
- timeout
- invalid credentials
- quota exhaustion
- malformed API response

### Data quality

- email normalization
- domain normalization
- duplicate detection
- missing values
- preservation of existing good values

### Deduplication (two-pass, §12)

- obvious duplicates are removed before enrichment (pre-enrichment pass)
- duplicate leads do not trigger duplicate provider calls
- post-enrichment dedup catches duplicates missed by the first pass
- rerunning the same input does not create duplicates

### Cost policy (§12B)

- a blocked provider is never called
- a paid provider is never selected automatically
- quota exhaustion does not trigger paid fallback
- provider calls are skipped when required data already exists
- cached results prevent unnecessary API calls

### Minimum enrichment (§11A/§11B)

- unnecessary fields are not requested
- enrichment is limited to candidate-campaign-required fields
- no enrichment call occurs when all required data is already present

## Skipped test stubs are a contract, not proof

A test file may exist before its module does, as a `pytest.mark.skip`-marked placeholder naming and describing the scenario it will eventually prove. This is acceptable as a running record of what §23 requires — it is not acceptable to describe a skipped test as passing, or as evidence a rule is enforced.

When the module a skipped test targets is implemented, the skip marker must be removed and the test must actually pass before that stage is considered complete. A stage is not "done" while its required tests are still skipped.

A test suite that has not been executed — for example because the project's virtual environment and dependencies are not yet installed — must not be described as passing, and the project must not be described as "tested" on that basis. Say plainly when tests exist only as stubs, or when they have not been run.

Tests must run locally before declaring implementation complete.

---

# 24. CHANGE SAFETY

Before modifying an existing stage:

1. Read the relevant code and tests.
2. Read this CLAUDE.md.
3. Identify dependencies and downstream effects.
4. Make the smallest safe change.
5. Add/update tests.
6. Run relevant tests.
7. Run the full test suite when practical.
8. Review the diff.
9. Explain what changed and any remaining risk.

Do not rewrite working modules unnecessarily.

Do not change architecture casually.

---

# 25. IMPLEMENTATION DISCIPLINE

Do NOT implement the entire system in one giant step.

Build incrementally.

Recommended order:

1. configuration schema + validation
2. database schema/models
3. canonical Lead schema
4. campaign model + routing
5. suppression system
6. sourcing adapters
7. validation/deduplication
8. enrichment
9. ICP scoring
10. campaign preparation
11. Google Sheets export
12. orchestration
13. dry-run mode
14. end-to-end tests

After each major stage:

- run tests
- verify outputs
- inspect logs
- only then move to the next stage

Do not move forward while a previous stage has known failing tests unless the failure is explicitly documented.

---

# 26. CLAUDE BEHAVIOR / SOP

When working on this project, Claude must follow these rules:

### Before coding

- Read CLAUDE.md.
- Inspect the current project structure.
- Inspect relevant existing code.
- Inspect tests.
- Understand the existing data flow.
- State the intended change briefly.
- Identify risks and dependencies.

Do not blindly generate files that already exist.

### Before making architectural changes

Explain:

- why the change is needed
- what files/modules are affected
- how backwards compatibility is preserved
- how it will be tested

Then implement.

### After coding

Claude must:

- run relevant tests
- run lint/type checks if configured
- run configuration validation where relevant
- inspect the resulting diff
- report failures honestly
- never claim a feature works if it has not been tested

### Never

- invent API behavior
- invent provider limits
- invent Google Sheets IDs
- invent domains or mailbox addresses
- invent credentials
- silently skip errors
- silently reroute leads
- send emails
- integrate with ReachInbox
- put secrets in source code
- remove tests to make a build pass
- disable validation to hide errors
- make destructive changes without confirmation
- replace working architecture without a clear reason

---

# 27. PROVIDER QUOTA / FREE-TIER SAFETY

Free provider accounts are optional dependencies.

Apollo, Hunter, Clearbit, or another provider may run out of credits.

A quota exhaustion event must never break the database or corrupt campaign state.

The provider layer must expose a clear status such as:

- available
- rate_limited
- quota_exhausted
- unauthorized
- unavailable
- blocked_by_cost_policy (see §12B — the provider is technically reachable but not permitted under the zero-cost policy)

The pipeline should continue with other configured sources when possible.

Do not automatically switch to a paid provider or incur costs without explicit configuration/approval.

---

# 28. HUMAN REVIEW / QUARANTINE

Some leads should not be silently processed.

Create a review/quarantine mechanism for:

- ambiguous campaign assignment (a genuinely uncertain/contradictory case
  — never triggered merely because a lead validly matches multiple
  campaigns, see §3 "CONFIRMED: multi-campaign eligibility")
- suspicious data
- conflicting enrichment
- invalid critical fields
- configuration mismatches
- uncertain deduplication
- provider anomalies

A quarantined lead is visible and recoverable.

Never silently discard uncertain records.

---

# 29. DATA PROVENANCE

For important fields, preserve where the information came from.

Example:

```text
email_source = apollo
company_domain_source = website
job_title_source = provider_x
```

When multiple providers disagree, do not silently overwrite valuable information.

Use deterministic source priority rules or mark the record for review.

---

# 30. VERSIONING

Record:

- pipeline version
- configuration version
- campaign configuration version

on relevant records and exports.

This makes it possible to determine which rules produced a particular campaign assignment.

---

# 31. COST CONTROL

The pipeline should minimize unnecessary paid API usage. This section works together with the zero-cost policy (§12B) and the minimum-necessary-data policy (§11A/§11B) — all three must hold simultaneously.

Before calling any external provider — paid or free-tier — check:

- whether the requested field/enrichment is already present on the lead
- whether the lead was already processed
- whether an equivalent result is cached and still valid
- whether a previous successful enrichment/verification can still be reused
- whether the request would duplicate a call already made for this lead

Do not re-enrich a lead merely because the pipeline was run again.

Do not re-verify an email unless the verification result is stale per the configured TTL policy, the email changed since it was last verified, or re-verification was explicitly requested.

Batch requests when the provider supports it. Do not burn provider credits, free-tier quota, or rate-limit budget on duplicate records or already-complete data.

---

# 32. FINAL ARCHITECTURE PRINCIPLE

The system must be reliable enough that normal operation does not require frequent manual debugging.

"Works on my machine" is not sufficient.

Prefer:

- deterministic behavior
- explicit state
- idempotent operations
- configuration-driven rules
- retries with limits
- validation before execution
- tests
- logging
- dry runs
- quarantine for uncertain cases
- safe failure
- recoverability

When a requirement is unclear, STOP and ask rather than inventing business logic.

When a third-party API behaves differently from documentation, isolate the behavior in its adapter and document the observed behavior.

When a change could affect campaign routing or export destinations, treat it as a high-risk change and add a regression test before considering it complete.

The pipeline optimizes for **relevant lead quality + verified deliverability + low provider cost + repeatable execution** — not maximum raw lead volume. A smaller number of high-quality, verified, campaign-relevant leads is preferable to a larger list containing unnecessary enrichment, duplicates, risky emails, or unnecessary API usage. The system must be safe to run repeatedly without increasing cost unnecessarily.

The most important invariant is:

**A lead must never be silently lost, duplicated, suppressed incorrectly, assigned to the wrong campaign, or exported to the wrong Google Sheet.**
