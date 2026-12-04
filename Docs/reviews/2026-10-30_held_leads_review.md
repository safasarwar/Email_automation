# Held leads - business-relevance review, 2026-10-30

Evidence: each company's own homepage (title / description), read once by the
project's free, robots.txt-respecting classifier (`config/homepage_classifier.yaml`).
Every email below was verified by the free chain (EmailAwesome VALID); all are
still inside the 30-day freshness window. **No hold has been released.**

## Seven imported 2026-10-30 (open `ambiguous_assignment` reviews)

| Company | Contact | Campaign | Homepage evidence | Verified | Recommendation |
|---|---|---|---|---|---|
| Oregon Soap Company | Robert Hales, President | camp-08 | "Manufacturers of organic soap ... handmade soaps, bar soap" | 2026-10-28 | **Ready** - soap manufacturer |
| Barn Candle Company | Rod Pontine, Owner | camp-07 | "Hand-poured candles in square mason jars since 1998" | 2026-10-28 | **Ready** - candle maker |
| Kalamazoo Candle Company | Adam Mcfarlin, CEO/Founder | camp-07 | "Natural Soy Candles Made in Michigan" | 2026-10-28 | **Ready** - candle maker |
| Candle Warmers Etc. | Spencer Beesley, Owner & COO | camp-07 | "Candle Warmers - The Finest Home Fragrance Experience" (wax melts, warmers) | 2026-10-28 | **Ready** - home-fragrance product brand |
| Harlem Candle Co. | Teri Johnson, Founder/CEO | camp-07 | not readable (HTTP 429, twice) | 2026-10-28 | **Hold** - evidence not confirmed yet; re-check later |
| Naples Soap Company | Billy Zebe, CEO | camp-08 | not readable (HTTP 429, twice) | 2026-10-28 | **Hold** - evidence not confirmed yet; re-check later |
| Soap on a Rope | Brady King, Owner | camp-08 | "Window and Pressure Washing Company" | 2026-10-28 | **Do not release** - a cleaning service, not a soap brand (matched on its name only) |

## Five older held assignments (open `ambiguous_assignment` reviews)

| Company | Campaign | Homepage evidence | Verified | Recommendation |
|---|---|---|---|---|
| Renegade Candles | camp-07 | "Candle private label manufacturing ... decorated containers and gift boxes" | 2026-10-20 (fresh to 2026-11-19) | **Ready** - strong fit |
| CandleScience | camp-07 | "Candle making supplies ... soy wax, fragrance oils, wicks, jars, kits" | 2026-10-19 (fresh to 2026-11-18) | **Your call** - a real candle business, but a SUPPLIER of candle-making materials (it may sell packaging rather than buy it) |
| Diamond Candles (2 contacts) | camp-07 | not readable - robots.txt disallows our agent (respected) | 2026-10-19 | **Hold** - cannot confirm from its site; if released, one contact only |
| Blend Bar with Davidoff Cigars | camp-06 | "an upscale cigar and bourbon bar" | 2026-10-19 | **Do not release** - a bar/lounge venue rather than a tobacco-product brand |

## National Psoriasis Foundation

Open `suspicious_data` review, untouched. Homepage: a patient-advocacy nonprofit
("help you get the treatment you need ... research to find a cure") - no product
business. Stays blocked.

Releasing any hold needs explicit approval (`review_queue.resolve`).
