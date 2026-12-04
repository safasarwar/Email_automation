# Phrase-mode comparison, 2026-10-27 (camp-07 / camp-08)

Isolated experiment: dry-run pipeline against a copy of the database; no production lead, export or sheet changed. Qualified = assigned to the term's campaign by full routing (never the keyword match alone). Duplicate rate = share of results already in production before the experiment.

## Totals by mode

| measure | broad | phrase |
|---|---|---|
| paid_calls | 2 | 2 |
| cost_usd | 0.06002 | 0.05802 |
| items_returned | 30 | 29 |
| with_email | 30 | 29 |
| previously_discovered | 23 | 24 |
| duplicate_rate | 0.767 | 0.828 |
| new | 6 | 4 |
| seen_in_experiment | 1 | 1 |
| verified_usable | 0 | 1 |
| qualified | 0 | 0 |
| qualified_and_verified | 0 | 0 |
| would_export | 0 | 0 |
| qualified_per_paid_call | 0.0 | 0.0 |
| qualified_verified_per_paid_call | 0.0 | 0.0 |

## Calls

| term | mode | order | status | cost | returned | prev. | new | seen | verified | qualified | rejection reasons |
|---|---|---|---|---|---|---|---|---|---|---|---|
| home fragrance | phrase | 1 | completed | 0.03001 | 15 | 14 | 1 | 0 | 0 | 0 | {"lead normalized; email invalid": 1} |
| home fragrance | broad | 2 | completed | 0.03001 | 15 | 13 | 1 | 1 | 0 | 0 | {"lead normalized; email invalid": 2} |
| body wash | broad | 1 | completed | 0.03001 | 15 | 10 | 5 | 0 | 0 | 0 | {"lead normalized; email unknown": 3, "lead normalized; email invalid": 2} |
| body wash | phrase | 2 | completed | 0.02801 | 14 | 10 | 3 | 1 | 1 | 0 | {"lead normalized; email invalid": 1, "insufficient_evidence": 1, "lead unmatched; email None": 2} |

## Pairs

| term | conclusive | broad-only | phrase-only | both | problems |
|---|---|---|---|---|---|
| home fragrance | True | 2 | 2 | 13 | - |
| body wash | True | 7 | 6 | 7 | - |

## Qualified leads

