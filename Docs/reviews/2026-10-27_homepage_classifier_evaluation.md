# Homepage-classifier offline evaluation (2026-10-27)

Offline only: the classifier is NOT a qualification gate (`homepage_evidence_live_qualification` disabled). One robots.txt + one homepage GET per domain, robots.txt respected, 10 s timeout, 200 KB cap, 90-day cache. Kept fields: title, meta description, og:description, schema.org @type - nothing else.

## Results by group

| group | n | relevant | irrelevant | uncertain |
|---|---|---|---|---|
| questionable - service (name-labelled poor fit) | 23 | 0 | 10 | 13 |
| questionable - product business, fit unclear | 13 | 0 | 0 | 13 |
| good-fit sample (specialist exports, product word in own name) | 40 | 3 | 0 | 37 |

## Targets (proposed in the 2026-10-26 audit - targets, not measured expectations)

* >=90% of service-labelled leads NOT classified relevant: **23/23 = 100% - MET** (10 positively identified as irrelevant, the rest uncertain).
* >=80% of good-fit sample classified relevant: **3/40 = 8% - NOT MET.**

## Why the good-fit target was missed (measured)

* 16 x not verified: fetch_failed
* 11 x industry terms but no product/shop signal
* 7 x not verified: robots_unreadable
* 2 x no evidence for the lead's industry on the homepage
* 1 x homepage has no title/description/schema text

Fetch failures (HTTP 429 / timeouts / unreadable robots.txt) are the dominant cause: many small-business sites sit behind bot protection, and an unreadable robots.txt is treated as not verified by design. The second cause is the product-signal rule: pages that name their product ("Hand-crafted e-liquid", "Cigars & Pipes") but use no listed shop word stay uncertain.

## False positives / false negatives (where labels permit)

* **False positives (a service-labelled lead classified relevant): 0.**
* Good-fit leads not classified relevant: 37; none were classified irrelevant (0), i.e. the classifier withheld judgement rather than rejecting them.
* Product-business group: all uncertain - consistent with their unclear fit; no label to score against.

## Limitations

* All labels are NAME-BASED judgements, not confirmed ground truth. Some good-fit labels are themselves doubtful (e.g. a cigar magazine; a tax-refund site whose name contains "tobacco").
* No defensible good-fit sample exists for the broad campaigns (camp-01..04) - no stored human fit judgement; the good-fit sample covers specialist campaigns only.
* The classifier was NOT tuned on this sample; changes should be measured on a held-out sample.

## Per-lead classification

| lead_id | group | campaign | company | outcome | reason | evidence (truncated) |
|---|---|---|---|---|---|---|
| `98a4f747cc84483f83fed7518190362d` | product_uncertain | camp-01 | Our Place | uncertain | not verified: fetch_failed (homepage HTTP 429) |  |
| `fcdcf7c3a2674d2cbf5e1f019abc82fb` | product_uncertain | camp-01 | absolute nutrition | uncertain | not verified: fetch_failed (homepage HTTP 429) |  |
| `6cb71acc7ef449ae9fd8a8d908c9111e` | product_uncertain | camp-01 | back forty beer company | uncertain | no evidence for the lead's industry on the homepage | Back Forty Beer Company / Discover exceptional craft beer at Back Forty Beer Company, with locations in Birmin |
| `4877d90c72cd4b80aa3710f2275d18e3` | product_uncertain | camp-01 | birthday direct | uncertain | not verified: fetch_failed (homepage HTTP 429) |  |
| `4acd4b30a96c490abd64bb822c9a2c31` | service | camp-01 | club pilates | irrelevant | service/venue business with no product evidence for its industry | Club Pilates / Reformer Pilates Studio / Club Pilates studios offer low-impact, full-body Reformer Pilates-bas |
| `4eaa2934458748b2aa6949e73785ae5f` | product_uncertain | camp-01 | exershop | uncertain | no evidence for the lead's industry on the homepage | ExerShop – Health & Fitness Products / Health & Fitness Products / schema: WebSite, WebPage, SiteNavigationEle |
| `d60b9064e93c410db10581552f5f2a19` | product_uncertain | camp-01 | kappler | uncertain | no evidence for the lead's industry on the homepage | Chemical Protective Suits & Clothing / PPE, Hazmat Apparel & More / Shop chemical protective suits and PPE clo |
| `f178c8f769a44b128aaee85e92443248` | service | camp-01 | mommy and me time fitness | uncertain | not verified: robots_unreadable (robots.txt HTTP 500) |  |
| `3aaa6531997d42be943d428f9c871ba6` | service | camp-01 | persohn hahn assoc | uncertain | no evidence for the lead's industry on the homepage | Home / schema: SiteNavigationElement, Blog, ImageGallery, ImageObject |
| `734b1cff60964d2d9c613c6c049ea759` | service | camp-01 | printswell, inc. | uncertain | no evidence for the lead's industry on the homepage | Home / schema: VideoObject |
| `40d3d02b6a344b4dbb20b4a09e166dee` | service | camp-01 | pt solutions physical therapy | irrelevant | service/venue business with no product evidence for its industry | PT Solutions Physical Therapy / Be Unstoppable / Discover expert physical therapy services with flexible sched |
| `92948d26ac9c4c2988bb648fd3bf92be` | product_uncertain | camp-01 | tara liners safety covers | uncertain | not verified: robots_unreadable (robots.txt HTTP 403) |  |
| `3afb8802a59b433a925b66075e689a58` | product_uncertain | camp-02 | Burr Industries LLC | uncertain | no evidence for the lead's industry on the homepage | Burr Industries |
| `fb0e310ecb0c49cdbcd78675312aa4e0` | service | camp-02 | abs office systems | irrelevant | service/venue business with no product evidence for its industry | Managed Print Services and Solutions in Alabama and Tennessee / Managed Print Services, Business Imaging and W |
| `23b65b06fe9c413ab39c9dd3551ad9b6` | service | camp-02 | bender center for natural healing | uncertain | not verified: robots_unreadable (robots.txt request failed (SSLError)) |  |
| `79b03727d51f43d8b4901292a4b69a56` | product_uncertain | camp-02 | birmingham synthetics | uncertain | not verified: robots_unreadable (robots.txt request failed (ConnectionError)) |  |
| `ee0d4ddf456c434baf2963532d20f713` | service | camp-02 | bunns bennett heating air conditioning co | irrelevant | service/venue business with no product evidence for its industry | Huntsville HVAC Service- Trust #1 Rated Bunns & Bennett / Bunns & Bennett offers award-winning HVAC services i |
| `7a4334ae6c754e5a90d82e63beef760a` | service | camp-02 | burdette dental lab inc cdl | irrelevant | service/venue business with no product evidence for its industry | The Dental Lab You Can Trust - Burdette Dental Laboratory / Burdette Dental Laboratories has served Alabama an |
| `a1c65adc7d7240a499193a818510c471` | service | camp-02 | calagaz photo | uncertain | no evidence for the lead's industry on the homepage | Calagaz Photo and Digital Imaging / Mobile, AL / Calagaz Photo Camera Store Mobile Alabama, Personalized Photo |
| `19d3ae9e9dc24832961baa1f383e85e8` | service | camp-02 | iron tribe fitness | uncertain | not verified: robots_unreadable (robots.txt HTTP 403) |  |
| `c4da0718e63947abb8ce73825cbb200b` | product_uncertain | camp-02 | pattycakes international inc | uncertain | not verified: fetch_failed (homepage HTTP 429) |  |
| `a67d4b943d314432b9f4f621de0e02d5` | service | camp-04 | 24e health clubs | uncertain | no evidence for the lead's industry on the homepage | 24e Health Clubs / 24e Health Clubs are locally-owned and operated health clubs with locations throughout Alab |
| `65c5cbf9bd594f40bf58da2186818224` | product_uncertain | camp-04 | Elite Nutrition | uncertain | not verified: robots_unreadable (robots.txt request failed (SSLError)) |  |
| `8f7b870cad664d13916163abe064dd7d` | product_uncertain | camp-04 | Gaines Family Farmstead | uncertain | not verified: fetch_failed (homepage HTTP 429) |  |
| `f83c970f0c574dd1b199df21a5f2b148` | service | camp-04 | all south urgent care | uncertain | not verified: robots_unreadable (robots.txt request failed (SSLError)) |  |
| `eef9b746ac764c7ab85195b2d0a121fb` | service | camp-04 | carada inc | uncertain | homepage has no title/description/schema text (e.g. JavaScript-only) |  |
| `ec23d36481ed4c3e892ae79ac4f07976` | service | camp-04 | elements therapeutic massage | irrelevant | service/venue business with no product evidence for its industry | Massage Therapy That is Personalized / Elements Massage / Elements Massage provides custom massages at an affo |
| `50c00dd168b14b94b9cdc79299cce281` | service | camp-04 | fit people llc | irrelevant | service/venue business with no product evidence for its industry | Unleash your fit with Fit People to strengthen and empower yourself! / Fit People was founded with an idea to  |
| `389b88e4780c456bb744fa91934f7364` | service | camp-04 | gulf shores power sports and marine | uncertain | not verified: fetch_failed (homepage HTTP 403) |  |
| `982860a4a40a447eb5dfaf3b609dd5f6` | service | camp-04 | hot yoga of huntsville | irrelevant | service/venue business with no product evidence for its industry | Hot Yoga of Huntsville / Group Cardio and Fitness Classes / 326 Sutton Road, Owens Cross Roads, AL, USA / Hot  |
| `526181f32ec841b095efcb799d6317b5` | service | camp-04 | loyal stricklin | uncertain | not verified: fetch_failed (homepage HTTP 429) |  |
| `83aa7e1828c04ae4bc1724518d8f4dfd` | product_uncertain | camp-04 | tara manufacturing | uncertain | not verified: robots_unreadable (robots.txt HTTP 403) |  |
| `4b3319241332417abba7fcb7132855f1` | service | camp-05 | The Studio Specialized Personal Training LLC | irrelevant | service/venue business with no product evidence for its industry | The Studio Specialized Personal Training / Welcome to The Studio! Here, we forge happier, healthier, longer li |
| `ca6832f8ded848f4a0d8a914ad0d862c` | service | camp-05 | birmingham ymca | irrelevant | service/venue business with no product evidence for its industry | YMCA of Greater Birmingham, AL / Gym & Rec Center / Empower yourself to learn and belong! Find community in Bi |
| `650d30f04fd14fd99e52eb2bafed5718` | service | camp-05 | iron tribe fitness | uncertain | not verified: robots_unreadable (robots.txt HTTP 403) |  |
| `6e22ee1aa8484e6b9d133b38a4d824a3` | service | camp-05 | montgomery school of bodywork massage | uncertain | no evidence for the lead's industry on the homepage | HOME / onesimpletouch / schema: WebSite |
| `d970c93244324911a1e2b8baebf30e23` | good_fit_by_name | camp-05 | beard vape co | uncertain | industry terms but no product/shop signal | Beard Vape Co. - Beard Vape Co® / schema: Organization, WebSite, ImageObject, WebPage, Article |
| `b5095370cd5c44809ba3fc5b6366aaff` | good_fit_by_name | camp-05 | cafe racer vape co | uncertain | industry terms but no product/shop signal | Cafe Racer Vape / Award-Winning Tobacco E-Liquid & Nic Salts / Hand-crafted e-liquid made in Southern Californ |
| `8e6a69df9c314e6699e897798db99bad` | good_fit_by_name | camp-05 | beyond vape | uncertain | industry terms but no product/shop signal | Beyond Vape / Fast Shipping / Huge Selection / Beyond Vape is your home to the widest assortment of e-liquid,  |
| `22214b7a0aa44a628fdfca09a517ab87` | good_fit_by_name | camp-05 | 180 vape | uncertain | industry terms but no product/shop signal | 180 Vape |
| `a51ba3ff0c874722b01dd97dc82169b6` | good_fit_by_name | camp-05 | head vape llc | uncertain | not verified: robots_unreadable (robots.txt request failed (ReadTimeout)) |  |
| `ce6dad2aec4a42a3bb1adc153741d6b1` | good_fit_by_name | camp-05 | aspen valley vapes | uncertain | not verified: robots_unreadable (robots.txt request failed (ConnectTimeout)) |  |
| `399471c5d8154dd389da332e883026b4` | good_fit_by_name | camp-05 | vape hatteras | uncertain | not verified: fetch_failed (homepage HTTP 429) |  |
| `9ab96766a510482d93c0c4a9cadc7656` | good_fit_by_name | camp-05 | crescent city vape | uncertain | homepage has no title/description/schema text (e.g. JavaScript-only) |  |
| `5ff905de82fe425a8387b6f7a6354728` | good_fit_by_name | camp-05 | Steamist Vape Supply | uncertain | not verified: fetch_failed (homepage request failed (ReadTimeout)) |  |
| `4d93657393a347948e19b3e682c739c1` | good_fit_by_name | camp-05 | outer banks vape shoppe | uncertain | not verified: robots_unreadable (robots.txt request failed (ConnectTimeout)) |  |
| `226d9097f406478d85039de6f82b1262` | good_fit_by_name | camp-06 | RJR Tobacco | uncertain | industry terms but no product/shop signal | Home Page - R.J. Reynolds Tobacco Company / schema: WebPage, ImageObject, BreadcrumbList, ListItem, WebSite, S |
| `c8eeecd6231548dab4d878ccd9059772` | good_fit_by_name | camp-06 | renegade cigars | uncertain | not verified: fetch_failed (homepage HTTP 429) |  |
| `39ff5c73e6294d8991c56a573fde8067` | good_fit_by_name | camp-06 | old virginia tobacco co | uncertain | industry terms but no product/shop signal | Old Virginia Tobacco Company / Old Virginia Tobacco Company cigars and cigar; accessories; |
| `2e4769ab41ba4ee4b3f18ea6aa85d6ad` | good_fit_by_name | camp-06 | cigar spirits magazine | uncertain | industry terms but no product/shop signal | CIGAR & SPIRITS MAGAZINE / schema: WebSite, LocalBusiness |
| `8487444a1ae3409fbe78987b44732ab3` | good_fit_by_name | camp-06 | cigars liberty tobacco | uncertain | industry terms but no product/shop signal | Liberty Tobacco / Cigars & Pipes - est. 1975 |
| `6b7e4ad9a9924327bd0eeb9794cdda32` | good_fit_by_name | camp-06 | hestia tobacco | uncertain | industry terms but no product/shop signal | Hestia Cigarettes - HESTIA / AMERICAN FARMER GROWNNAKED, WILD, TOBACCO SINCE 2010. / AMERICAN FARMER GROWNNAKE |
| `b128cdcf585d43edb1aac5434f13a992` | good_fit_by_name | camp-06 | twins smoke shop | uncertain | not verified: fetch_failed (homepage HTTP 429) |  |
| `9f3a9e25746043178c71660bbe74ba2c` | good_fit_by_name | camp-06 | the smoke shop | relevant | industry product terms plus a product/shop signal, no service evidence | Cigar Shop Middleton Ma / Come enjoy a Cigar at The Smoke Shop in Middleton, MA |
| `58a1e1cfdc7c48b8a2793fdf689419fc` | good_fit_by_name | camp-06 | buitrago cigars | uncertain | no evidence for the lead's industry on the homepage | Buitrago Cigars — Premium Cigars Online - Cigarillos / Shop Premium Cigars Online at Buitrago Cigars for premi |
| `b86e974edf954464b6f4c35efb6c5ac9` | good_fit_by_name | camp-06 | corona cigar company | relevant | industry product terms plus a product/shop signal, no service evidence | Buy Premium Cigars Online - Shop Today / Corona Cigar Co. / Buy cigars online at Corona Cigar Co., the leading |
| `0c6b37b41ade47ec801ea0f0f9b4122f` | good_fit_by_name | camp-07 | p.f. candle co. | uncertain | not verified: fetch_failed (homepage HTTP 429) |  |
| `0afc7e71c3884f9b9a469d9dfef3e4fc` | good_fit_by_name | camp-07 | chandler candle co | uncertain | not verified: robots_unreadable (robots.txt request failed (ConnectionError)) |  |
| `9de5dab8bc3f45d0858dd846fa0e54d9` | good_fit_by_name | camp-07 | sweet wick candle company | uncertain | not verified: robots_unreadable (robots.txt request failed (SSLError)) |  |
| `efa808396d134e3292e07ba370202ea5` | good_fit_by_name | camp-07 | Dyad Candle | uncertain | not verified: fetch_failed (homepage HTTP 429) |  |
| `9a77df756e1149afae73a28eaf563211` | good_fit_by_name | camp-07 | Scented Designs Candle Co. | uncertain | not verified: fetch_failed (homepage HTTP 429) |  |
| `50cbfd1caa474399a287acfa56079e89` | good_fit_by_name | camp-07 | candle delirium | uncertain | not verified: fetch_failed (homepage HTTP 429) |  |
| `14f6a5f01ea44f0bbccd6d95f0d0a5db` | good_fit_by_name | camp-07 | prosperity candle | uncertain | not verified: fetch_failed (homepage HTTP 429) |  |
| `91f78319df8643d98de6619601ebee98` | good_fit_by_name | camp-07 | blue moon candles | uncertain | not verified: fetch_failed (homepage HTTP 404) |  |
| `264686c5cabe471a80c1a56b30b459dc` | good_fit_by_name | camp-07 | Brooklyn Candle Studio | uncertain | not verified: fetch_failed (homepage HTTP 429) |  |
| `8f6f3c5594944d35a052d45b9f422089` | good_fit_by_name | camp-07 | cupola candle | uncertain | not verified: robots_unreadable (robots.txt request failed (SSLError)) |  |
| `15a03da7bea648d1963f4ad06071aa6b` | good_fit_by_name | camp-08 | the soap shack baby | uncertain | not verified: robots_unreadable (robots.txt request failed (SSLError)) |  |
| `f50cead53cd346698f00d56d5f7206d0` | good_fit_by_name | camp-08 | soap n suds | uncertain | industry terms but no product/shop signal | Soaps N Suds Laundromat / Convenient Full Service Laundry / Soaps N Suds Laundromat offers you 20 convenient l |
| `c74ae770e5044914a95f2c0a2f043e67` | good_fit_by_name | camp-08 | rad soap | relevant | industry product terms plus a product/shop signal, no service evidence | RAD Soap Co. / Handmade Natural Soap from New York – The RAD Soap Co. / Discover handmade soap and body care c |
| `cadf68dbc9a4436f900314d438d1e3dd` | good_fit_by_name | camp-08 | soap box soap | uncertain | not verified: fetch_failed (homepage HTTP 429) |  |
| `2bb1287e11ba40d59fa6f272a622993b` | good_fit_by_name | camp-08 | Buff City Soap | uncertain | not verified: fetch_failed (homepage HTTP 429) |  |
| `d53d3ad84c40448799b3fd0c7a8ab30e` | good_fit_by_name | camp-08 | fortune cookie soap | uncertain | not verified: fetch_failed (homepage HTTP 404) |  |
| `e6a31f38c651420aa6a9e081a6511184` | good_fit_by_name | camp-08 | mile high soap | uncertain | no evidence for the lead's industry on the homepage | milehighsoap / schema: Organization, WebSite, LocalBusiness |
| `4c1d5784b1d344a8821a6064aad5a2da` | good_fit_by_name | camp-08 | mountain madness soap co | uncertain | not verified: fetch_failed (homepage HTTP 429) |  |
| `a93b6c82b2f1499ba149f70e54cb6e2c` | good_fit_by_name | camp-08 | Hero Soap Company | uncertain | not verified: fetch_failed (homepage HTTP 429) |  |
| `d24d1f2400954f8fbf02cbf2c2210ea6` | good_fit_by_name | camp-08 | new hope soap | uncertain | industry terms but no product/shop signal | New Hope Soap / Monogrammed Soaps, Candles, and Guest Towels From New Hope Soap / We offer the highest quality |
