# Review: 36 exports from the disabled state-level industry pass

Generated 2026-10-27 from `data/leadgen.db` (read-only) and the homepage evaluation CSV. **No record was changed.**

* Source of every row: `apify_industry_leads_finder` (Alabama, 2026-10-25 00:08-01:01 UTC), now weak evidence in the router and disabled in `config/nationwide_discovery.yaml`.
* Database status of every row: lead `assigned`, email `verified`, export record `exported`, assignment latest `exported`; still present in its campaign sheet when checked by `lead_id` on 2026-10-26.
* **ReachInbox: unknown - potentially contacted.** The pipeline has no ReachInbox integration and the sheets carry only pipeline-written columns, so contact status cannot be verified from any available record.
* Proposed disposition (needs your approval - nothing happens without it): **remove** = delete the sheet row located by `lead_id` (never by row number) and record the export as reverted; **manual review** = a person checks the business before deciding.

| lead_id | campaign (sender domain) | company | website | poor-fit evidence (name-based) | homepage check | proposed disposition |
|---|---|---|---|---|---|---|
| `98a4f747cc84483f83fed7518190362d` | camp-01 (customdisplayboxes.com) | Our Place | fromourplace.com | cookware brand - stamped Toys & Games | uncertain - not verified: fetch_failed (homepage HTTP 429) | manual review |
| `fcdcf7c3a2674d2cbf5e1f019abc82fb` | camp-01 (customdisplayboxes.com) | absolute nutrition | absolutenutritiononline.com | supplements - stamped CBD & Wellness | uncertain - not verified: fetch_failed (homepage HTTP 429) | manual review |
| `6cb71acc7ef449ae9fd8a8d908c9111e` | camp-01 (customdisplayboxes.com) | back forty beer company | backfortybeer.com | brewery - stamped Toys & Games | uncertain - no evidence for the lead's industry on the homepage | manual review |
| `4877d90c72cd4b80aa3710f2275d18e3` | camp-01 (customdisplayboxes.com) | birthday direct | birthdaydirect.com | party supplies - stamped Toys & Games | uncertain - not verified: fetch_failed (homepage HTTP 429) | manual review |
| `4acd4b30a96c490abd64bb822c9a2c31` | camp-01 (customdisplayboxes.com) | club pilates | clubpilates.com | Pilates studio (fitness venue) | irrelevant - service/venue business with no product evidence for its indu | remove |
| `4eaa2934458748b2aa6949e73785ae5f` | camp-01 (customdisplayboxes.com) | exershop | exershop.com | fitness-equipment retailer - stamped CBD & Wellness | uncertain - no evidence for the lead's industry on the homepage | manual review |
| `d60b9064e93c410db10581552f5f2a19` | camp-01 (customdisplayboxes.com) | kappler | kappler.com | protective-apparel manufacturer - stamped Toys & Games | uncertain - no evidence for the lead's industry on the homepage | manual review |
| `f178c8f769a44b128aaee85e92443248` | camp-01 (customdisplayboxes.com) | mommy and me time fitness | mommyandmetime.com | fitness classes | uncertain - not verified: robots_unreadable (robots.txt HTTP 500) | remove |
| `3aaa6531997d42be943d428f9c871ba6` | camp-01 (customdisplayboxes.com) | persohn hahn assoc | phahou.com | architecture firm | uncertain - no evidence for the lead's industry on the homepage | remove |
| `734b1cff60964d2d9c613c6c049ea759` | camp-01 (customdisplayboxes.com) | printswell, inc. | printswell.com | print services | uncertain - no evidence for the lead's industry on the homepage | remove |
| `40d3d02b6a344b4dbb20b4a09e166dee` | camp-01 (customdisplayboxes.com) | pt solutions physical therapy | ptsolutions.com | physical therapy clinic | irrelevant - service/venue business with no product evidence for its indu | remove |
| `92948d26ac9c4c2988bb648fd3bf92be` | camp-01 (customdisplayboxes.com) | tara liners safety covers | taramfg.com | pool safety-cover maker - stamped Toys & Games | uncertain - not verified: robots_unreadable (robots.txt HTTP 403) | manual review |
| `3afb8802a59b433a925b66075e689a58` | camp-02 (customboxesplace.com) | Burr Industries LLC | burrindustriesllc.com | unclear manufacturer - stamped Toys & Games | uncertain - no evidence for the lead's industry on the homepage | manual review |
| `fb0e310ecb0c49cdbcd78675312aa4e0` | camp-02 (customboxesplace.com) | abs office systems | absofficesystems.com | office equipment dealer | irrelevant - service/venue business with no product evidence for its indu | remove |
| `23b65b06fe9c413ab39c9dd3551ad9b6` | camp-02 (customboxesplace.com) | bender center for natural healing | bendersgym.com | gym / healing center | uncertain - not verified: robots_unreadable (robots.txt request failed ( | remove |
| `79b03727d51f43d8b4901292a4b69a56` | camp-02 (customboxesplace.com) | birmingham synthetics | birminghamsynthetics.com | unclear - stamped Toys & Games | uncertain - not verified: robots_unreadable (robots.txt request failed ( | manual review |
| `ee0d4ddf456c434baf2963532d20f713` | camp-02 (customboxesplace.com) | bunns bennett heating air conditioning co | bunnshvac.com | HVAC contractor | irrelevant - service/venue business with no product evidence for its indu | remove |
| `7a4334ae6c754e5a90d82e63beef760a` | camp-02 (customboxesplace.com) | burdette dental lab inc cdl | burdettedental.com | dental laboratory | irrelevant - service/venue business with no product evidence for its indu | remove |
| `a1c65adc7d7240a499193a818510c471` | camp-02 (customboxesplace.com) | calagaz photo | calagaz.com | photo retail / services | uncertain - no evidence for the lead's industry on the homepage | remove |
| `19d3ae9e9dc24832961baa1f383e85e8` | camp-02 (customboxesplace.com) | iron tribe fitness | irontribefitness.com | gym | uncertain - not verified: robots_unreadable (robots.txt HTTP 403) | remove |
| `c4da0718e63947abb8ce73825cbb200b` | camp-02 (customboxesplace.com) | pattycakes international inc | patty-cakes.com | unclear - stamped Toys & Games | uncertain - not verified: fetch_failed (homepage HTTP 429) | manual review |
| `a67d4b943d314432b9f4f621de0e02d5` | camp-04 (leocustompackagingboxes.com) | 24e health clubs | 24ehealthclubs.com | gym chain | uncertain - no evidence for the lead's industry on the homepage | remove |
| `65c5cbf9bd594f40bf58da2186818224` | camp-04 (leocustompackagingboxes.com) | Elite Nutrition | elitenutrition.com | supplements - stamped Toys & Games | uncertain - not verified: robots_unreadable (robots.txt request failed ( | manual review |
| `8f7b870cad664d13916163abe064dd7d` | camp-04 (leocustompackagingboxes.com) | Gaines Family Farmstead | gainesfamilyfarmstead.com | farm goods - stamped Toys & Games | uncertain - not verified: fetch_failed (homepage HTTP 429) | manual review |
| `f83c970f0c574dd1b199df21a5f2b148` | camp-04 (leocustompackagingboxes.com) | all south urgent care | allsouthurgentcare.com | urgent-care clinic | uncertain - not verified: robots_unreadable (robots.txt request failed ( | remove |
| `eef9b746ac764c7ab85195b2d0a121fb` | camp-04 (leocustompackagingboxes.com) | carada inc | carada.com | unknown business type | uncertain - homepage has no title/description/schema text (e.g. JavaScri | remove |
| `ec23d36481ed4c3e892ae79ac4f07976` | camp-04 (leocustompackagingboxes.com) | elements therapeutic massage | elementsmassage.com | massage therapy | irrelevant - service/venue business with no product evidence for its indu | remove |
| `50c00dd168b14b94b9cdc79299cce281` | camp-04 (leocustompackagingboxes.com) | fit people llc | unleashyourfit.com | fitness | irrelevant - service/venue business with no product evidence for its indu | remove |
| `389b88e4780c456bb744fa91934f7364` | camp-04 (leocustompackagingboxes.com) | gulf shores power sports and marine | gspowersports.com | powersports / marine dealer | uncertain - not verified: fetch_failed (homepage HTTP 403) | remove |
| `982860a4a40a447eb5dfaf3b609dd5f6` | camp-04 (leocustompackagingboxes.com) | hot yoga of huntsville | hotyogaofhuntsville.com | yoga studio | irrelevant - service/venue business with no product evidence for its indu | remove |
| `526181f32ec841b095efcb799d6317b5` | camp-04 (leocustompackagingboxes.com) | loyal stricklin | loyalstricklin.com | design agency | uncertain - not verified: fetch_failed (homepage HTTP 429) | remove |
| `83aa7e1828c04ae4bc1724518d8f4dfd` | camp-04 (leocustompackagingboxes.com) | tara manufacturing | taramfg.com | pool safety-cover maker - stamped Toys & Games | uncertain - not verified: robots_unreadable (robots.txt HTTP 403) | manual review |
| `4b3319241332417abba7fcb7132855f1` | camp-05 (eliquidboxes.com) | The Studio Specialized Personal Training LLC | thestudiospt.com | personal training | irrelevant - service/venue business with no product evidence for its indu | remove |
| `ca6832f8ded848f4a0d8a914ad0d862c` | camp-05 (eliquidboxes.com) | birmingham ymca | ymcabham.org | YMCA (nonprofit gym) | irrelevant - service/venue business with no product evidence for its indu | remove |
| `650d30f04fd14fd99e52eb2bafed5718` | camp-05 (eliquidboxes.com) | iron tribe fitness | irontribefitness.com | gym | uncertain - not verified: robots_unreadable (robots.txt HTTP 403) | remove |
| `6e22ee1aa8484e6b9d133b38a4d824a3` | camp-05 (eliquidboxes.com) | montgomery school of bodywork massage | onesimpletouch.com | massage school | uncertain - no evidence for the lead's industry on the homepage | remove |

Totals: 36 rows - proposed **remove: 23**, **manual review: 13**.
The homepage check is informational here: it is not a qualification gate and it decided nothing.
