# Verification architecture review — 2026-09-05

Triggered by the 2026-09-04 Los Angeles real Hunter smoke test: 4 of 6 real
leads were withheld from export, all for the same reason — no fallback
verification provider is configured, so a lead whose Hunter inline result
wasn't `valid` had nowhere to go.

## A. Current verification path, exactly

```
Hunter Domain Search / Email Finder (inline verification bundled in the same call)
  -> leadgen/sourcing/providers.py _map_hunter_verification()
       raw Hunter `verification.status` -> HUNTER_VERIFICATION_STATUS_MAPPING
         valid       -> verified   (APPROVED for export)
         accept_all  -> risky      (not approved)
         unknown     -> unknown    (not approved)
         invalid     -> invalid    (not approved)
         (missing)   -> not_verified (not approved)
       stamped onto ContactCandidate -> RawLead.email_verification_status
  -> leadgen/pipeline.py _build_normalized_lead()
       copies the pass-through fields onto the new Lead as its INITIAL
       email_verification_status/_provider/_reason/_verified_at (+, as of
       this fix, a SEPARATE, immutable copy into email_verification_source_*)
  -> leadgen/verification/email_verify.py verify_email() — CLAUDE.md §12A hard gate
       needs_verification(lead, ttl_days):
         status != "verified"  -> True (needs a real check)
         status == "verified" but verified_email != email, or stale past TTL -> True
         status == "verified", fresh, matching email -> False (SKIP - reuse it)
       if needs_verification:
         evaluate_provider(provider_name, cost_policy)  (CLAUDE.md §12B)
           not allowed -> status = verification_failed,
                          reason = "blocked_by_cost_policy:<reason>"
                          (THIS is where the original inline status/reason
                          were being lost before this fix)
           allowed -> provider.verify(email) is called for real
             provider_status != "available" -> status = verification_failed,
                                                reason = "provider_status:<x>"
             provider_status == "available" -> status = map_provider_status(
                                                  raw_status, status_mapping)
  -> leadgen/pipeline.py: `if lead.email_verification_status != "verified": return`
       (export/routing never reached for anything else)
  -> leadgen/export/final_validation.py + leadgen/export/google_sheets.py
       export_lead() — defense-in-depth re-check, CLAUDE.md §12A "Defense-
       in-depth export protection": rejects any lead whose FINAL status is
       not `verified`, regardless of caller-supplied campaign/sheet ID.
```

### Which Hunter statuses are accepted as internally `verified`?

Only `valid` (Hunter's own term) — mapped to our `verified` via
`HUNTER_VERIFICATION_STATUS_MAPPING` in `leadgen/sourcing/providers.py`.

### Which are blocked?

`accept_all` -> `risky`, `unknown` -> `unknown`, `invalid` -> `invalid`,
missing/null -> `not_verified`. None of these is in
`leadgen/verification/status.py`'s `APPROVED_FOR_EXPORT` (`{VERIFIED}`
only), so all four are correctly blocked from export today, and were
correctly blocked in the live test — the defect was never that they were
wrongly allowed through, it's that the ORIGINAL evidence for *why* was lost
once a fallback attempt was made and blocked.

### When is fallback verification attempted?

Whenever `needs_verification()` is `True` — i.e. whenever the current
status isn't `verified`, or a `verified` result is stale/for a different
email. In the live test this fired for all 4 non-`valid` leads.

### Which provider would be called if configured?

Whatever `verification_provider_name`/`verification_provider` the caller
passes into `run_pipeline()` (or `run_location_sourcing_cycle()`). In the LA
smoke test this was intentionally a "must not be called" guard mapped to a
`provider_name` (`"must_not_be_called"`) that has no entry at all in
`config/cost_policy.yaml`.

### Where is the fallback currently blocked?

`leadgen/common/cost_policy.py evaluate_provider(provider_name, cost_policy)`
— a `provider_name` with no config entry (or `enabled: false` /
`approved: false` / `cost_tier` not `free` without
`paid_usage_authorized: true`) is refused before any call is attempted. This
is correct, intentional, fail-closed behavior (CLAUDE.md §12B) — the fix in
this task is NOT to weaken this gate, only to stop it from destroying the
original evidence when it fires.

## B. The bottleneck, quantified

From the 2026-09-04 real batch (`data/leadgen.db`, run `fe8c6d10029e4293a010b000dc3943f5`):

| Lead | Title | Hunter inline result | Outcome |
|---|---|---|---|
| Summer Fridays (Lauren Ireland) | Co-Founder | not `valid` | Blocked — fallback needed, none configured |
| Aspire Bakeries (Denny Nhan) | Director of Supply Chain | not `valid` | Blocked — same |
| The Wonderful Company (Rogelio Pelayo) | Director of Operations | not `valid` | Blocked — same |
| Wolfgang Puck (Douglas Vesper) | Chief Executive Officer | not `valid` | Blocked — same |
| Aii Beauty (Zvi Ryzman) | Business Owner | `valid` | Exported |
| Puff Bar (Patrick Beltran) | Chief Executive Officer | `valid` | Exported |

**4 of 6 (67%)** of real, otherwise-qualified leads were withheld purely for
lack of a configured fallback — all four had approved industries, approved
titles, and US geography; none was rejected by the mandatory-title or
industry gates. The exact original Hunter status for these 4
(`accept_all`/`unknown`/`invalid`) is not recoverable from the database
today, because the fallback-blocked branch overwrote it — this is exactly
the observability defect fixed in this task (§E below).

## C. Free-provider audit

Researched via each provider's own current official documentation
(2026-09-05). No live verification call was made against any of them.

| Provider | Free allowance | API on free tier? | Card required? | Auto-converts to paid? | Statuses | Maps cleanly to our `verified`? | Fits permanent $0 policy? |
|---|---|---|---|---|---|---|---|
| **Abstract API — Email Validation** | 100 requests/month | Yes | **No** (confirmed: "100, no card") | Not stated either way; explicitly described as a "permanently free tier", not a trial | `deliverable` / `undeliverable` / `unknown` | Yes — `deliverable` only | **Yes — confirmed viable** |
| **Hunter's own standalone Email Verifier** (`/v2/email-verifier`) | Same account already in use | Documented as one of the 3 core endpoints `test-api-key` covers | N/A — same account already approved | N/A | `valid`/`invalid`/`accept_all`/`webmail`/`disposable`/`unknown` | Yes — `valid` only, same mapping already in place | **Likely viable, not fully confirmed** — needs one real (already zero-cost, already-approved) `/account`-adjacent check before enabling; not done this task |
| ZeroBounce | "100 validation credits/month", stated not to expire, refills monthly | Ambiguous from docs fetched this session | **Not confirmed** — official docs did not state this | Presented as an ongoing "freemium" plan, not explicitly a trial | Not confirmed from the pages fetched this session | Unknown — vocabulary not confirmed | **Not confirmed as safe — insufficient documentation this session, do not adopt without further research** |
| NeverBounce | — | — | — | — | — | — | **Not evaluated** — pricing page returned HTTP 403 to this tool; recalled industry knowledge (not verified this session) is that its free allowance is a one-time signup credit, which would fail the "not merely a promotional credit" test even if confirmed |
| apilayer / mailboxlayer | — | — | — | — | — | — | **Not evaluated** — this tool could not fetch apilayer.com (blocked) |

**Two genuinely promising options, in order of preference:**

1. **Hunter's own Email Verifier** — zero new integration surface, zero new
   trust relationship, same account/quota family already approved in
   `config/cost_policy.yaml`. Not implemented as the primary path this task
   only because one fact (does it draw from a pool separate enough from
   Domain Search's own bundled check to be worth calling, and is it truly
   available on this account's plan) needs a real confirmation call, and
   this task explicitly forbids making one.
2. **Abstract API Email Validation** — fully confirmed from official docs,
   genuinely independent of Hunter (no shared quota risk), simple 3-value
   status vocabulary. **Implemented behind the existing `VerificationProvider`
   protocol this task** (`leadgen/verification/abstract_api_verify.py`),
   shipped **disabled** (`config/cost_policy.yaml`
   `abstract_api_email_verification: enabled: false`).

## Addendum — 2026-09-06 real Hunter Email Verifier confirmation

The gap above (fact #1 needing a real call) was closed with ONE controlled
real call: `GET /email-verifier` for `lauren.ireland@summerfridays.com` (a
real lead from the 2026-09-04 LA batch, previously blocked with no
fallback configured). Full detail in the conversation's task report;
summary:

- **The endpoint works on this account.** HTTP 200, a real, detailed
  response (`score`, `mx_records`, `smtp_check`, real `sources` — a
  materially richer response than Domain Search's bundled inline check).
- **The returned status was `accept_all`** — the exact same verdict Hunter's
  own Domain Search inline check had already given this address. For this
  ONE real data point, re-asking Hunter's own verifier did NOT produce a
  different, exportable result. This is a real, structural consideration
  (same underlying catch-all detection, same vendor), not a hypothesis —
  though it is one data point, not proof about the other 3 blocked leads
  from that batch.
- `leadgen/sourcing/hunter_client.py` gained one new method
  (`email_verifier()`) and `leadgen/verification/hunter_email_verifier.py`
  (new) implements `HunterEmailVerifierProvider` behind the same
  `VerificationProvider` protocol — confirmed to fit the existing
  architecture with zero redesign (see the task report's §5 for the
  point-by-point compatibility check). **Not enabled** — no
  `config/cost_policy.yaml` entry was added; this remains a deliberate,
  separate human decision.

ZeroBounce, NeverBounce, and apilayer are explicitly **not** recommended at
this time — not because they're necessarily unsafe, but because this
session could not confirm the required facts (card requirement, genuine
permanence, exact status vocabulary) against their own official
documentation, and CLAUDE.md forbids choosing a provider on anything less.

## Addendum — 2026-09-09 real MailVeri confirmation (result: endpoint broken)

A fourth candidate fallback provider (MailVeri, `MAILVERI_API_KEY`) was
implemented against public documentation (`leadgen/verification/
mailveri_verify.py`) and given ONE controlled real call: `GET https://
api.mailveri.com/v1/verify` for the SAME `lauren.ireland@summerfridays.com`
lead used for the Hunter/Abstract confirmations above.

- **The documented endpoint does not exist on this account.** The real
  response was **HTTP 404, empty body** — not the documented 200 with a
  `status` field. Multiple independent public-doc summaries (mailveri.com
  itself, its GitHub org page, and web search) consistently described this
  exact endpoint/auth shape beforehand, but the real call disproves it.
- **Handled safely regardless**: the failure classifies as
  `ProviderStatus.UNAVAILABLE` (never a guessed positive, never a crash) —
  the hard export gate held.
- **Not enabled, and must not be enabled** until a human obtains the
  correct endpoint directly from the MailVeri account dashboard (per its
  own FAQ, real API details live there, not in the public docs checked
  here) and a fresh, separate real confirmation call succeeds.
  `config/cost_policy.yaml`'s `mailveri_email_verification` entry stays
  `enabled: false`. Full detail in `scripts/
  run_real_mailveri_verify_test_20260909.py` and the conversation's task
  report.

## Addendum — 2026-09-10 real MailVeri retest with a newly issued API key

The user issued a NEW `MAILVERI_API_KEY` and added it to `.env`. Per this
task's explicit instruction, the endpoint was deliberately NOT changed —
only the key — so the retest could isolate whether the prior 404 was an
authentication/account problem or an endpoint problem. ONE more controlled
real call was made: `GET https://api.mailveri.com/v1/verify` for the SAME
`lauren.ireland@summerfridays.com` lead, new key, same endpoint (see
`scripts/run_real_mailveri_verify_test_20260910.py`).

- **Result: identical HTTP 404, empty body.** Byte-for-byte the same
  outcome as the 2026-09-09 call with the old key.
- **This rules out an authentication/account-specific cause.** A 404 (not
  401 "unauthorized" or 403 "forbidden") on two independently issued keys
  against the same path is strong evidence the ROUTE itself is wrong or
  does not exist — not that this particular account/key lacks access.
- Still handled safely (`ProviderStatus.UNAVAILABLE`, never a guessed
  positive). `config/cost_policy.yaml`'s entry remains `enabled: false`.
  The real 404 response is preserved as a regression fixture
  (`tests/test_mailveri_verify.py`'s `_REAL_404_RESPONSE`).

**Updated recommendation**: of the four candidate fallback providers now
implemented (Hunter standalone, Abstract, MailVeri, local conservative
checks), only Hunter standalone and Abstract have been confirmed to
actually work against a real account. MailVeri remains a genuine, unresolved
integration gap — confirmed twice, on two different keys, to be a wrong
endpoint path rather than a credentials or business decision. Resolving it
requires a human to retrieve the real endpoint from MailVeri's account
dashboard directly; guessing further endpoint variations was deliberately
not attempted in either task.

## Addendum — 2026-09-11 real MailVeri retest with the corrected env var name

The user corrected the `.env` variable holding the MailVeri key from
`Mailveri_API_KEY` to exactly `MAILVERI_API_KEY`, believing the earlier
spelling might explain the repeated HTTP 404. ONE more controlled real
call was made — same email, same endpoint (see `scripts/
run_real_mailveri_verify_test_20260911.py`).

- **Result: identical HTTP 404, empty body** — a third time.
- **Pre-call inspection found the key's VALUE had not actually changed**
  between the 2026-09-10 and 2026-09-11 tests — only its `.env` line's
  spelling/case did. This project's `os.environ.get(...)` lookups already
  ran on Windows, where the OS environment mapping is itself
  case-insensitive, so `os.environ.get("MAILVERI_API_KEY")` had already
  matched the old `Mailveri_API_KEY` entry by value on the 2026-09-10 run
  (visible in that script's own printed `used_name`). The identical result
  this time was therefore expected on pure mechanics, not a coincidence —
  and confirms conclusively that the variable name/casing was never the
  actual cause.
- Still handled safely; `config/cost_policy.yaml`'s entry remains
  `enabled: false`.

**Final status after three independent real attempts** (two key values,
one env-var-name correction, all against the one documented endpoint): the
MailVeri integration, as currently implemented, cannot be made to work.
This is now a well-evidenced technical conclusion, not a hypothesis — the
next step, if this provider is still wanted, is for a human to sign into
the actual MailVeri account dashboard and retrieve the real endpoint URL
directly, since public documentation about it has now been shown to be
unreliable.

## D. Recommendation

**Configure Abstract API as the fallback verifier, but do not enable it in
this task.** It is implemented, disabled, and ready for a human to flip on
once someone signs up for a free key (no card) and sets
`ABSTRACT_API_EMAIL_VALIDATION_KEY`. In parallel, worth a quick real (free)
check of Hunter's own `/v2/email-verifier` endpoint before the next batch —
if it's confirmed available and cheap on this account, it may be the better
long-term default (one vendor relationship instead of two) and the
project should switch to it as the primary fallback once confirmed.

**Do not** rely on Hunter-inline-`valid`-only as a permanent strategy — the
real batch showed a 67% loss rate purely from missing fallback, which is a
real, quantified cost to lead volume, not a hypothetical one.

## E. Observability fix

Added `email_verification_source_status` / `_source_provider` / `_source_reason`
to the `Lead` model (schema migration 2, `leadgen/storage/schema.py`),
captured **once**, immutably, at lead normalization
(`leadgen/pipeline.py _build_normalized_lead()`) from whatever a source
adapter (e.g. Hunter) originally supplied inline. `leadgen/verification/
email_verify.py` never reads or writes these fields — it only ever writes
the pre-existing `email_verification_status/_provider/_reason/...` fields,
which continue to represent the FINAL, authoritative gate decision exactly
as before. The two records can no longer overwrite each other:

- `email_verification_source_status` — what Hunter (or any future source)
  originally reported (e.g. `risky`, from `accept_all`).
- `email_verification_status` — the FINAL decision (e.g.
  `verification_failed`, because no fallback was configured/allowed).
- `email_verification_reason` — the FINAL block reason (e.g.
  `blocked_by_cost_policy:provider_not_configured`).
- `email_verification_source_reason` — the ORIGINAL reason (e.g.
  `hunter_status=accept_all`), preserved regardless of what happens next.

No sensitive provider detail is newly exposed: these are the same category
of information (a provider's own status string) already stored in the
existing `email_verification_reason` field; nothing new is written to the
Google Sheets export schema (`leadgen/export/sheet_schema.py`, unchanged) —
this is an internal SQLite provenance fix only.
