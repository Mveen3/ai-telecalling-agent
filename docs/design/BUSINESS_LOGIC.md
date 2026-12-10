# Business logic: when to call, what to recommend, how much, when to cross-sell, when to escalate

All numbers below are computed from `data/Marico_Synthetic_Data.xlsx` with an as-of date of **2026-11-20**. They come from the reference implementation `scripts/business_logic_reference.py`, which writes them to `tests/fixtures/golden_business_logic.json`. That fixture is the acceptance test for the domain engine (`src/telecaller/domain/`): the engine reproduces every value (`tests/unit/test_business_logic_golden.py`), so this document and the code cannot drift apart. The 2026-12-08 data audit (`scripts/audit_data.py`, 83/83 checks, `outputs/audit/data_audit.json`) and an independent recomputation of the fixture by a second analyst script agree on every number.

**Principle: the LLM talks, the code decides.** Every rule here is deterministic Python with configurable thresholds. The language model only phrases the one move the code has chosen, using numbers returned by tools.

## 0. Summary

| Question | Rule (one line) | Config keys | Worked example |
|---|---|---|---|
| When to call | Eligible = not do-not-call, inside 09:00-21:00 and the retailer's window (or at a requested callback), at least one due SKU in stock at its own distributor. Rank by a 0-100 priority score. | `weights.*`, `stock_block_penalty`, `recency_norm_days`, `calling_hours` | 17:00-19:00 window: R074 first (71.56); R082 suppressed (do-not-call) |
| What to recommend | Two separate lists. Repeat: bought SKUs with due_ratio ≥ 0.8 and stock, ranked by due_ratio x line value. Explore: one cross-sell, ranked by reason tier, then value. | `replenish_candidate_threshold` | R059: repeat list led by Livon Serum 50 ml x 11; its overdue Parachute 500 ml is out of stock, so it is not pitched |
| How much | ceil(target − estimated shelf stock), clamped to [1, min(ceil(1.5 x max(last, previous)), stock)]. The retailer's stated number always wins, subject to stock and the sanity check. | `safety_days`, `clamp_multiplier` | R064 Saffola Gold 1 L: 13 |
| When to cross-sell | Once per call, on the reply that acknowledges the first captured line; never after a refusal or a complaint; only for in-stock SKUs not already offered. A "no" (or "bas") goes straight to the read-back, and a declined SKU never re-enters the order. | - | R064 ordering Parachute: Saffola Gold 1 L x 13, "pichhli baar 9 liye the" |
| When to escalate | Explicit request, complaint, repeated commercial request, understanding ladder exhausted, unresolved contradiction, abuse, other shop, legal/quality/safety, tool failure, unanswerable question; big orders go to review after confirmation. | `escalation.sla_hours` | R059 complaint on T00582 → `ComplaintTicket` + `Escalation` |

## 1. Data facts that shape the logic

| Fact (audit check) | Consequence |
|---|---|
| As-of date 2026-11-20; `Days_Since_Last_Order` is relative to it (A02) | All recency uses `AS_OF_DATE`, never today's date. A separate demo clock drives call-time rules. |
| History is per SKU: each retailer has 10 SKUs, each with its own last order and date (A01); 91 of 100 retailers have a single SKU on their latest date (2026-12-08 data sweep) | History is spoken per SKU with its own date. "Last order" always means the last order *of a named SKU*. |
| SKU-pair co-purchase lift is 0.60-1.29, i.e. noise (A12) | No association rules or collaborative filtering: explainable rules with reason codes instead. |
| `Purchase_Frequency_Days` is assigned by segment and does not track history | Urgency uses each SKU's own cover days, never this column. |
| `Cross_Sell_Opportunity` labels often contradict history (A10); only 7 of the 22 "Saffola Gold replenishment" retailers have a Gold SKU due and in stock on the as-of date (data sweep) | Labels are weak priors, used last and only when their premise holds. |
| Billing price = 0.8 x MRP for every SKU (A08) | Order value uses `Distributor_Billing_Price_INR`; the margin quoted to a retailer is MRP − billing price. |
| No box, case or carton conversion exists anywhere (A06) | A multi-unit word always triggers a clarification in the SKU's selling unit. |
| Do-not-call: R001, R025, R082 | Suppressed in every plan, with the reason shown. |

## 2. Base quantities

For each retailer x SKU (`Last` = last order quantity, `Prev` = previous, `Avg` = average monthly, `Days` = days since the last order):

```
daily_rate  = Avg / 30
cover_days  = Last / daily_rate               # how long the last order lasts at the usual rate
due_ratio   = Days / cover_days               # 1.0 = the last order should just have run out
is_due      = Days x Avg >= 30 x Last         # integer test, equivalent to due_ratio >= 1
candidate   = 10 x Days x Avg >= 24 x Last    # integer test, equivalent to due_ratio >= 0.8
est_on_hand = stated units (if the retailer said), else max(0, Last − daily_rate x Days)
```

**Why integer tests and exact fractions.** The median due_ratio in this data is 1.0045, so many SKUs sit on the boundary. In floating point, R013's Nihar 200 ml (P017: Days 30, Avg 11, Last 11) gives 0.9999999999999999 and would wrongly be "not due". All quantity maths therefore uses integers or exact fractions (`fractions.Fraction`).

**Worked example: R059 (Sharma Agency, Patna), Saffola Active 1 litre (P008).** Last 1, Prev 1, Avg 2, Days 42 (transaction T00586).
daily_rate = 2/30 per day; cover_days = 15; due_ratio = 42/15 = **2.8** (integer test 84 ≥ 30: due); est_on_hand = max(0, 1 − 2.8) = 0.

## 3. When to call: the daily planner

**Hard filters.** A retailer is eligible only when it is not on the do-not-call list (sheet or runtime); the demo clock is inside 09:00-21:00 and inside its `Preferred_Calling_Window`, or at or after a callback time it asked for; it has had no completed call in the last 2 days (unless a callback is due); and it has at least one due SKU **in stock at its own distributor**, or a pending callback or complaint follow-up.

**Priority score (0-100)** = 35·urgency + 25·value + 15·opportunity + 15·relationship + 10·recency − 20·(share of due SKUs that are out of stock).

| Component | Definition |
|---|---|
| urgency | 0.5 x min(mean due_ratio of the top 3 due SKUs, 2) / 2 + 0.5 x (due SKUs / 10) |
| value | 0.5 x percentile of `Typical_Order_Value_INR` among callable retailers + 0.5 x percentile within its segment |
| opportunity | min(value of the best in-stock cross-sell / `Typical_Order_Value_INR`, 1) |
| relationship | 1 when a callback is due or a complaint needs follow-up, else 0 |
| recency | min(days since the last completed call / 14, 1); never called = 1 |
| stock-block penalty | 20 x share of due SKUs out of stock at the mapped distributor ("stock-aware calling") |

**Opportunity: initial default changed after measurement.** The initial default counted the valid cross-sell candidates (capped at 3). On this data most retailers have 5-8 candidates, so the count saturated at the cap for about 95% of retailers and ranked nothing. Only one offer is made per call, so the measure is now the value of the single best offer relative to the retailer's usual order.

**Day-one constants.** With no call history yet, recency is 1.0 and relationship 0.0 for everyone, so 25 of the 100 points do not differentiate on day one. They start to matter once calls, callbacks and complaints exist.

**Worked example: the plan for 2026-11-20.**

| Window | Eligible | Suppressed (do-not-call) | #1 | Score | urgency | value | opportunity | Why now |
|---|---|---|---|---|---|---|---|---|
| 10:00-12:00 | 12 | - | R021 | 62.65 | 0.602 | 0.777 | 0.809 | 5 of 10 SKUs due; Nihar 500 ml 1.47 |
| 12:00-14:00 | 28 | R025 | R039 | 68.17 | 0.800 | 0.855 | 0.586 | 6 of 10 due; Parachute 200 ml 2.33 |
| 15:00-17:00 | 18 | R001 | R079 | 66.93 | 0.781 | 0.583 | 1.000 | 6 of 10 due; Saffola Gold 5 L 2.46 |
| 17:00-19:00 | 39 | R082 | R074 | 71.56 | 0.850 | 0.672 | 1.000 | 7 of 10 due; Peanut Butter 2.15 |

R074 (Ganesh Provision Store, Vijayawada, Telugu): 35 x 0.85 + 25 x 0.672 + 15 x 1.0 + 15 x 0 + 10 x 1.0 − 0 = 71.56. Its urgency is 0.5 x min(mean(2.15, 2.13, 1.86), 2)/2 + 0.5 x 7/10 = 0.5 + 0.35 = 0.85.

**Retries.** A call that gets no answer (silence after two re-prompts) or drops after identity books an automatic retry 30 minutes later, inside the retailer's window and 09:00-21:00 (`retry_gap_min: 30`). The retry points at the unconfirmed draft, and its call offers the draft back; nothing is confirmed without a fresh read-back. After 2 automatic retries in a day (`max_auto_retries: 2`) the task goes to a person. A drop during the opening, or a hang-up by the operator, books no retry. The weekly cap of 6 attempts (`weekly_attempt_cap`) is a setting for production dialling; the prototype does not dial retries by itself (they are listed as callback tasks).

**Calls started by hand.** The console (a ring, or a text message sent by hand) and the command-line text simulator run the same rules before dialling (`precall_check`). Do-not-call and calls outside 09:00-21:00 are refused. Outside the retailer's window, or within 2 days of a completed call (`min_days_between_calls: 2`; dropped and unanswered calls do not count), the operator sees a warning and can choose "Call anyway" (`--override` in the simulator); the call log then carries `precall_override:outside_window` or `precall_override:recent_call`. A due callback waives both warnings. `scripts/reset_demo_state.py` (or the console's reset, `POST /api/reset`) re-seeds the store before each rehearsal, because confirmed orders reduce available stock (see section 5).

## 4. What to recommend

**Repeat list (replenishment).** SKUs the retailer has bought, with due_ratio ≥ 0.8 and stock > 0 at its distributor, ranked by due_ratio x line value (line value = suggested quantity x billing price). The agent starts from what the retailer says, then mentions the top 2-3 from the brands and categories in today's order. It always says the full name (product, variant, pack size), because sibling packs are common. Once the retailer says they are done, a repeat item is offered only as the single last suggestion of section 7, and only when no cross-sell candidate exists; the SKU named in the opening purpose line is not pitched again.

R059's repeat list:

| Rank | SKU | due_ratio | Last | Days | Stock (D006) | Suggested | Line value (Rs) |
|---|---|---|---|---|---|---|---|
| 1 | P013 Livon Serum 50 ml | 1.425 | 8 | 38 | 116 | 11 | 924 |
| 2 | P016 Parachute Hair Cream 100 g | 1.500 | 6 | 45 | 30 | 8 | 608 |
| 3 | P008 Saffola Active 1 litre | 2.800 | 1 | 42 | 154 | 2 | 312 |
| 4 | P014 Set Wet Hair Gel 250 g | 1.033 | 5 | 31 | 33 | 7 | 700 |
| 5 | P009 Saffola Oats 500 g | 0.800 | 3 | 24 | 63 | 4 | 608 |

R059's most overdue SKU, Parachute Coconut Oil 500 ml (P001, due 1.911), is out of stock at D006, so it is **not pitched** (invariant I8).

**Known bias.** Ranking by value favours expensive packs: Saffola Gold 5 L is the first pick for 23 of 97 callable retailers. This is commercially sensible but can sound pushy; the planned pilot A/B-tests a damped value term against acceptance rates in `RecommendationEvent`.

**Out-of-stock requests: alternatives.** If the retailer asks for an out-of-stock SKU, the agent says so, offers **one** close alternative, logs a `DemandGap` and offers a back-in-stock callback. Alternatives must be in stock at the retailer's own distributor and in the same **substitute group**:

| Group | SKUs (sub-line) |
|---|---|
| Coconut oil | plain: P001, P002, P003 (Parachute), P017, P018 (Nihar); Advansed: P004, P005 |
| Edible oil | Gold: P006, P007; Active: P008 |
| Oats | plain: P009, P010; masala: P011 |
| Livon serum | P012, P013 |
| No close alternative | P014 Hair Gel, P015 Deodorant, P016 Hair Cream, P019 Honey, P020 Peanut Butter |

Tiers: (1) same product, other pack; (2) same brand, other product in the group; (3) other Marico brand in the group (Parachute ↔ Nihar). Within a tier: same sub-line, then same pack size, then bought before, then stock.

*Initial default changed after measurement:* tiers by the sheet's `Category`, ordered by stock. Category is too coarse for Foods and Personal care (it offered Oats for Honey and Hair Gel for a Deodorant), and stock-first ordering offered Parachute 1 L before Advansed Jasmine 200 ml to an Aloe Vera 200 ml buyer.

| Request | Alternatives in order (stock; B = bought before) |
|---|---|
| R059, P001 Parachute 500 ml (OOS at D006) | P002 200 ml (14, B) → P003 1 L (52) → P005 Advansed Aloe Vera (59, B) → P004 Advansed Jasmine (145) → P018 Nihar 500 ml (7) → P017 Nihar 200 ml (50) |
| R016, P005 Advansed Aloe Vera 200 ml (OOS) | P004 Advansed Jasmine 200 ml (100, B) first |
| R019, P009 Saffola Oats 500 g (OOS) | P010 Oats 1 kg (52, B) → P011 Masala Oats (37) |
| R043, P006 Saffola Gold 1 L (OOS; the 5 L is OOS too) | P008 Saffola Active 1 L (132) |
| R041, P015 Deodorant (OOS) | none: "no close alternative", back-in-stock callback |

When offering a different pack, the agent **never carries the quantity over** ("500 ml ke 15" is not "1 litre ke 15"); it asks for the quantity.

## 5. How much

```
target    = daily_rate x (cover_days + safety_days)    = Last + 7 x Avg / 30   (safety_days = 7)
raw       = ceil(target − est_on_hand)                  (exact fractions)
suggested = clamp(raw, 1, min(ceil(1.5 x max(Last, Prev)), available_now))
```

If `available_now` is 0, the suggestion is 0 and the SKU is not pitched. `available_now` is the distributor snapshot minus quantities in orders confirmed since the snapshot (invariant I2b), so one retailer's order reduces what the next can be offered: D007's Saffola Gold 1 L (19 units) is due for R063, R064, R066, R067 and R068. When the stock clamp binds, the agent says "only N left".

| Case | target | est_on_hand | raw | cap | suggested | Value (Rs) |
|---|---|---|---|---|---|---|
| R059 P008 Saffola Active 1 L | 1.47 | 0 | 2 | 2 | **2** | 312 |
| R059 P002 Parachute 200 ml | 6.40 | 2.60 | 4 | 8 | **4** | 336 |
| R059 P002, retailer says "4 on the shelf" | 6.40 | 4 | 3 | 8 | **3** | 252 |
| R064 P006 Saffola Gold 1 L | 12.73 | 0 | 13 | 19 | **13** | 2,184 |
| R081 P002 Parachute 200 ml (stock clamp, CS13) | 19.50 | 0 | 20 | 8 | **8** | 672 |
| R024 P014 Set Wet Hair Gel (exactness) | 13.80 | 7.80 | 6 | 17 | **6** | 600 |

The last row is why exact arithmetic matters: in floating point, 13.8 − 7.8 is 6.000000000000001, which ceils to 7.

**Proactive offer (since 2026-12-10).** The purpose line names the most-due SKU and its last order ("Livon Serum 50 ml shayad khatam hone wala hoga, pichhli baar 8 liye the, 38 din ho gaye"). When the retailer agrees to talk, the agent proposes that SKU with its section 5 quantity, capped by stock ("Livon Serum 50 ml ke 11 bhej doon?"), instead of an open "what should I send?". A retailer who wants something else just names it; a brand remark ("Parachute ka stock thoda kam hai") gets the last quantities of that brand's packs bought on the same date ("1 litre pichhli baar 9, 500 ml pichhli baar 9. Is baar kitne bhejoon?"). A volume for a 1-litre or larger pack converts to packs ("10 litre" of a 1 L pack = 10 packs, the workbook rule; of a 5 L pack = 2); no litre arithmetic is spoken for ml or g packs ("Livon 2 litre" asks for the number of bottles).

**Phrasing, anchored to history:** "Pichhli baar 9 liye the, 32 din ho gaye. Is baar 13 bhej doon?" The retailer's stated quantity always wins, subject to stock (I2) and the sanity check (I5). "Pichhli baar jitna" uses the last-order quantity and confirms the number; "thoda zyada" gets a request for an exact number, never a guess (CS11).

**"Why this quantity?" (since 2026-12-10).** A question about the suggestion never changes the order. The agent answers from `recommender.explain_quantity`, which returns the same numbers the suggestion used, then asks again. Worked example: R004 (Anand Traders, Indore), Livon Serum 50 ml (P013), as of 2026-11-20:

| Step | Value |
|---|---|
| Last 18, Prev 22, Avg 18 per month, 38 days since the last order | from the workbook |
| daily_rate = 18 / 30 | 0.6 a day |
| cover_days = Last / daily_rate = 18 / 0.6 | 30 days |
| target = Last + 7 x Avg / 30 = 18 + 4.2 | 22.2 (horizon 30 + 7 = 37 days) |
| est_on_hand = max(0, 18 − 0.6 x 38) | 0 |
| raw = ceil(22.2 − 0) | 23 |
| cap = min(ceil(1.5 x max(18, 22)) = 33, available_now 49) | 33 |
| suggested = clamp(23, 1, 33) | **23** |

The agent says: "पिछली बार 18 लिए थे, 38 दिन पहले; आप महीने में करीब 18 बेचते हैं। इसलिए अगले 37 दिन के लिए 23 ठीक रहेंगे।" The suggestion that follows the line, Nihar Naturals Coconut Oil 500 ml (P018: Last 4, Prev 8, Avg 7, 25 days), is 6 pieces, with a margin of Rs 37 (MRP 185, billing price 148). "Why this product?" (`explain_product`) gives the reason tier (section 7) in one sentence.

## 6. Sanity check (invariant I5)

A quantity **the retailer states** is re-confirmed ("pachaas bola ya pandrah?") when it exceeds:

```
line limit  = max(6, 3 x max(Last, Prev, Avg))           SKU with history at this retailer
            = max(6, 3 x segment median of Last)         SKU never bought (white space; exact median)
order limit = 3 x max(Typical_Order_Value_INR, B)        B = sum over bought SKUs of Last x billing price
```

The agent's own suggestions are already capped at 1.5 x history, so they are not re-confirmed. **Order of checks (since 2026-12-10):** for a retailer-stated number the sanity check runs before the stock cap. "15000" first gets "15000? You usually take 18; did you mean 15?". Only when the retailer insists does the agent say how many are in stock and ask how many to send. It never silently puts the whole remaining stock in the order. A guess drops trailing zeros (15000 → 15). A replacement phrase at an open offer ("6 mat bhejo, 3 bhejo", "6 ke jagah 3", "3 instead of 6") sets the offered line to the new number (`quantity.replacement_pair`). A confirmed order above the order limit also gets a low-urgency review flag (section 8).

| Case | Limit |
|---|---|
| R059 P001 (Last 3, Prev 4, Avg 4) | 12 |
| R059 P002 (Last 5, Prev 4, Avg 6) | 18 |
| R059 P006, never bought (Low-segment median 6) | 18 |
| R023 P001 (Last 1, Prev 2, Avg 2) | 6 |
| R022 P017 (one-unit history: 3, raised to the floor) | 6 |
| R081 P002 | 54 |

*Initial default changed after measurement:* order limit = 3 x Typical_Order_Value_INR, with no line floor. Because history is per-SKU visits, the typical order value is only about 0.42 of a full basket B. The old limit fired on the agent's own top-3 suggestions for 8 retailers and on "same as last time" for 30. One-unit histories gave a line limit of 3, which would re-confirm almost any normal order.

| Retailer | TOV (Rs) | B (Rs) | Old limit 3 x TOV | New limit | Agent's top-3 suggestions |
|---|---|---|---|---|---|
| R059 | 4,438 | 4,356 | 13,314 | 13,314 | 1,844 |
| R022 | 1,219 | 6,724 | 3,657 (fired) | 20,172 | 8,000 |
| R064 | 6,267 | 16,712 | 18,801 | 50,136 | 8,772 |

## 7. When to cross-sell

**Conditions (all must hold):** at least one line has been captured, or the retailer asks "aur kya hai?"; the retailer is not busy, annoyed, complaining or refusing; no more than one offer per call (a second only if the first was accepted); the SKU is in stock; it is not in today's cart and has not already been offered in this call (an out-of-stock alternative, a repeat suggestion, a declined offer); the call is not a service call (complaint follow-up).

**One suggestion, right after the first line (since 2026-12-10; before that, after "bas").** The reply that acknowledges the retailer's first captured line carries the call's single suggestion: the cross-sell (the reason tiers below) when a candidate exists, otherwise the top due replenishment item (section 4) that was not already offered in the purpose offer. A "no" or "bas" goes straight to the read-back; a yes adds the line and goes to the read-back. While it is open, a number with change words ("15 kar do", "make it twenty", "5 aur") changes the retailer's own line, a plain counter ("5 bhej do") answers the suggestion, and a new value with no change words is asked first ("total 15 ya 15 aur?", E56). A later "bas" earns no further suggestion, and none follows a complaint or a refusal. *Why:* the offline Gemini judge (`eval/judge.py`) flagged "pushed upsell after the retailer said bas" in 3 of the 10 sample calls (naturalness mean 4.4 of 5); making the one suggestion on the first line keeps it relevant and costs no extra turn. A scripted call therefore reads: a line, then "nahi" (the suggestion declined), then "haan" (confirming the read-back). Tests: `test_CS14_at_most_one_offer_after_bas`, `test_CS14_purpose_sku_not_repitched`, `test_CS14_second_done_signal_goes_straight_to_read_back` (`tests/scenarios/test_call_scenarios.py`) and `test_S4_change_words_at_the_suggestion_change_the_retailers_line` (`tests/scenarios/test_phrasing_regressions.py`).

**Candidates, by reason tier, then value within the tier:**

| Tier | Reason code | Definition | Quantity |
|---|---|---|---|
| 1 | `HISTORY_DUE_OTHER_CATEGORY` | Bought before, due now, brand and category not in today's order (brief Part D, CS14) | Section 5 suggestion |
| 2 | `PACK_TRADE_UP` | Bigger pack of a product the retailer buys, only when the smaller pack is coming due (due_ratio ≥ 0.8) and is not itself a tier-1 offer. Pairs: P002→P001, P001→P003, P017→P018, P013→P012, P009→P010, P006→P007 | Volume-equivalent: round(Last_small x volume_small / volume_big), at least 1 |
| 3 | `PREFERRED_BRAND_NEVER_BOUGHT` | A brand in `Preferred_Brands` never ordered | Segment median |
| 4 | `PEER_WHITE_SPACE` | Adopted by ≥ 60% of the 10 nearest similar outlets and ≥ 10 points above its base rate | Segment median |
| 5 | `LABEL_PREMISE_HOLDS` | The sheet's label, only if its premise holds | Segment median |

*Initial default changed after measurement:* rank by value x relevance weight. The weighted product let R064's pack trade-up (9 x Saffola Gold 5 L = Rs 7,380, sized by a segment median) outrank its history-backed, due Saffola Gold 1 L, the very recommendation CS14 describes. Ranking by tier first keeps the retailer's own history as the strongest reason, and volume-based sizing replaced 45 litres with the retailer's usual volume.

| Retailer (today's order) | Top cross-sell candidates |
|---|---|
| R064 (Parachute) | P006 Saffola Gold 1 L x 13, Rs 2,184, tier 1: "last 9, due 1.60" |
| R059 (Parachute) | P013 Livon Serum 50 ml x 11 (Rs 924) → P014 Hair Gel x 7 → P008 Saffola Active x 2 → P011 Masala Oats x 4 (all tier 1) |
| R043 (nothing yet) | P019 Saffola Honey x 14 → P016 Hair Cream x 16 (tier 1) → P012 Livon 100 ml x 17 (tier 2, from Last 34 x 50 ml) → P018 Nihar 500 ml x 12 (tier 2, from Last 30 x 200 ml) |

**Upsell (FR-08)** is either a pack trade-up or one data-backed quantity suggestion when the retailer's number is below the section 5 suggestion and stock allows. It counts against the one-offer cap.

**Phrasing:** one sentence with a reason and a retailer benefit that is a data fact, e.g. the margin: "Saffola Gold 1 litre aapke yahan har 2-3 hafte mein jaata hai; MRP 210, aapka rate 168, 42 rupaye margin. 13 bhej doon?" On a refusal: "Koi baat nahi", and move on, never re-pitch (CS14).

## 8. When to escalate, and objection handling

Escalating creates an `Escalation` packet built by code (call state, last 6 turns, audio reference, open questions) and offers a human callback. One request for a person is enough; the agent never obstructs.

| Trigger | Reason code | Urgency |
|---|---|---|
| Retailer asks for a person (CS10) | `human_requested` | normal |
| Complaint about a previous order (CS06, S3): ground it with `get_last_order(sku)`, e.g. "Hamare record mein 8 November ko Parachute 200 ml ke 5 pieces gaye the" (R059, T00582), record expected vs reported quantity | `complaint` | high if a delivery is missing, else normal |
| Discount, credit or scheme request repeated after one polite refusal | `repeated_commercial_request` | normal |
| 2 failed clarifications on one slot, or 3 unclear turns in a row (CS18) | `low_understanding` | normal |
| A contradiction still unresolved after 2 questions | `unresolved_contradiction` | normal |
| Abuse or a very angry retailer | `abuse` | high |
| The order is for another shop or branch | `other_shop` | normal |
| Legal, quality or safety claim | `legal_quality_safety` | high |
| A domain tool fails, or every provider in a fallback chain fails | `system_failure` | normal |
| A question the data cannot answer (ingredients, account balance, delivery status) | `unanswerable_query` | normal |
| After confirmation: order above the order limit, a late-resolved line, a blocked reply, an unsupported language, repeated identity attempts | `review_flag` | low |

SLAs (`escalation.sla_hours`, assumptions to validate in a pilot): high, 2 working hours; normal, the next calling window; low, 2 days. A complaint about a "200 ml" product is ambiguous for R059 (Parachute 200 ml on 8 Nov, 5 pieces, T00582; Advansed Aloe Vera 200 ml on 5 Nov, 4 pieces, T00589), so the agent resolves the SKU before quoting the record.

**Objections: one rational, data-backed answer, then back off.** Price or margin: quote billing price, MRP and margin. Already stocked: record it (`note_retailer_stock`) and offer a callback near the projected due date (CS19; R059's P002 is projected due on 2026-12-03). Slow-moving stock: offer a smaller pack or skip. Competitor scheme: log a `MarketInsight`, make no counter-offer. Credit, payment or delivery: promise nothing; escalate only if pressed.

## 9. Configuration keys

File: `config/settings.yaml` (section `business`, plus `calling_hours` and `escalation`). Defaults mirror the reference `Config`.

| Key | Default | Meaning |
|---|---|---|
| `due_threshold` | 1.0 | due_ratio for "due" (integer test) |
| `requested_callback_grace_min` | 60 | Minutes after a retailer-requested callback falls due during which it may run outside the calling hours (ADR 0024) |
| `llm.adjudicate`, `llm.adjudication_min_confidence` | true, 0.7 | Structured LLM check for ambiguous opt-outs, and the confidence below which its answer is ignored (ADR 0023) |
| `replenish_candidate_threshold` | 0.8 | due_ratio for the repeat list and for trade-up eligibility |
| `safety_days` | 7 | extra days of cover in the target |
| `clamp_multiplier` | 1.5 | suggestion cap: x max(Last, Prev) |
| `sanity_multiplier` | 3 | I5 line and order limits |
| `sanity_min_units` | 6 | I5 line-limit floor |
| `weights` | urgency 35, value 25, opportunity 15, relationship 15, recency 10 | priority score |
| `stock_block_penalty` | 20 | points x share of due SKUs out of stock |
| `recency_norm_days` | 14 | days that saturate recency |
| `knn_k`, `peer_min_adoption`, `peer_min_lift_over_base` | 10, 0.6, 0.10 | peer white-space |
| `retry_gap_min`, `weekly_attempt_cap` | 30, 6 | retry policy |
| `calling_hours` | 09:00-21:00 | permitted hours |
| `escalation.sla_hours` | high 2, normal 24, low 48 | hours from creation to the escalation's due time; working-hours and next-window rules are a production refinement |

## 10. Production upgrade path

- **Demand models.** The snapshot has one last, previous and average quantity per SKU, too little for Croston-type fitting. With order-level history, classify each outlet x SKU by ADI and CV² and use SES, Croston-SBA or TSB, treating stock-out zeros as censored demand.
- **Learning from outcomes.** `RecommendationEvent` (offered, accepted, declined) feeds an A/B test of the weights and of a damped value term; reviewer resolutions feed new aliases, edge-case tests and threshold changes.
- **Scarce stock.** Allocate scarce distributor stock across the day's plan by priority, instead of first come, first served.

## 11. Verification

- `scripts/business_logic_reference.py --write` regenerates the fixture from the workbook; it is plain Python with exact arithmetic and comments recording each decision.
- An independent script, written without importing the reference, recomputed due flags, suggestions, sanity limits, out-of-stock alternatives, planner suppression and every planned row's urgency, and found no mismatches (2026-12-08). The refinements in sections 3-7 were then added and checked against that analysis's expected values (R024/P014 = 6; R013 due set P007, P013, P016, P017; R064's cross-sell = P006).
- Tests (`tests/unit/test_business_logic_golden.py`, passing): `test_DLC_planner_matches_golden_fixture`, `test_DLC_replenishment_matches_golden_fixture`, `test_DLC_cross_sell_tier_order_matches_golden_fixture`, `test_CS14_cross_sell_tier_order_R064_P006`, `test_FR08_cross_sell_never_repitches_an_offered_sku`, `test_CS03_oos_alternatives_substitute_groups`, `test_I5_limits_match_golden_fixture`, `test_D20_suggested_qty_exact_arithmetic` (includes R024/P014) and `test_D20_due_ratio_exactly_one_is_due_R013_P017`.
