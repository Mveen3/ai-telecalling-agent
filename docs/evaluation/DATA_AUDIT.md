# Data audit: the synthetic workbook, its traps and how the design handles them

**Scope.** `data/Marico_Synthetic_Data.xlsx` (7 sheets), audited on 2026-12-08.
**Reproduce.** `python scripts/audit_data.py` re-derives every number below from the workbook and prints a PASS/FAIL line per fact (83 checks; all pass). Each fact below cites its check ID (for example `A09.oos_own_distributor`), so a reader can trace it to code. `--json <path>` writes a machine-readable copy.
**Data note.** All retailer, product, price, purchase and inventory records are synthetic and illustrative, not Marico internal data (brief, Part C).

Requirement tags: G-3 (work with imperfect and interconnected data), FC-02, FC-05 to FC-09, CS01 to CS19.

---

## 1. The workbook at a glance

| Sheet | Rows | Key | What it holds |
|---|---|---|---|
| README | 9 | n/a | Usage rules (order, unit, inventory, pricing, contact) and record counts, two of which are wrong (section 2). |
| Retailer_Master | 100 | `Retailer_ID` R001 to R100 | City, state, language, outlet type, segment, mapped distributor, `Synthetic_Contact_ID` (TEST-0001 to TEST-0100, `A01.contact_ids`), estimated monthly sales. |
| Product_Master | 20 | `SKU_ID` P001 to P020 | 5 brands (Parachute, Saffola, Livon, Set Wet, Nihar), 4 categories, pack size, MRP, billing price, selling unit, MOQ (`A01.catalogue`). |
| Purchase_History | 1,000 | retailer x SKU (unique) | One **summary** row per retailer x SKU, exactly 10 SKUs per retailer: last order date and quantity, previous quantity, average monthly quantity, days since last order. Each row has a unique `Transaction_ID` T00001 to T01000 (`A01.ph_10_per_retailer`, `A01.txn_ids`). |
| Distributor_Inventory | 200 | distributor x SKU (full grid) | 10 distributors x 20 SKUs: available units, stock status, last-updated date (`A01.inv_grid`). |
| Retailer_Preferences | 100 | `Retailer_ID` | Calling window, language, preferred brands, purchase frequency, typical order value, cross-sell label, do-not-call flag. |
| Call_Scenarios | 19 | CS01 to CS19 | Test scenarios with setup, expected behaviour and pass criteria. |

There are no null cells and no duplicate keys (`A01.nulls`, `A01.keys_unique`).

## 2. Where the README and the brief disagree with the data

The workbook wins on data facts; the brief wins on requirements.

| Claim | Source | Actual | Handling |
|---|---|---|---|
| 100 distributor-SKU inventory rows | README | **200** (10 x 20) | Use all 200 (`A01.rows.Distributor_Inventory`). |
| 20 test scenarios | README, brief Part C | **19** (CS01 to CS19) | Test all 19, plus the brief's 6 surprise scenarios and our own edge cases (`A01.rows.Call_Scenarios`). |
| "Saffola Gold is represented as 1-litre packs; 10 litres = 10 units" | README | A **5-litre** Saffola Gold pack (P007) also exists, and 21 retailers buy both packs | "Saffola Gold 10 litre" is ambiguous (10 x 1 L or 2 x 5 L), so the agent clarifies. The README default applies only to a retailer who buys only the 1 L pack, with an explicit read-back (`A06.both_gold_hindi`). |
| The illustrative "Sharma ji" call (12 x 500 ml, 8 x 200 ml, regular Saffola Gold) | brief Part D | Maps to **no** retailer: four "Sharma" shops exist and none has that history; R001 Sharma Traders, the likeliest model, is **do-not-call** | Treat the dialogue as illustrative. Replay it on the callable R059 Sharma Agency with R059's real numbers (section 5). Never claim R001 is the brief's retailer. |

## 3. Traps and how the design handles each

| # | Trap | Evidence | Design handling |
|---|---|---|---|
| T1 | **The as-of date is 2026-11-20, not today.** `Days_Since_Last_Order` equals 2026-11-20 minus `Order_Date` for every row; every inventory row was updated on 2026-11-20; orders span 2026-10-06 to 2026-11-13. | `A02.*` | `AS_OF_DATE = 2026-11-20` in config drives all recency maths. A separate, configurable **demo clock** drives calling windows. Business logic never reads the system clock. |
| T2 | **Dates are Excel text cells** (`'2026-11-11'`), not dates. | `A02.order_date_text`, `A02.last_updated_text` | Parsed explicitly with format `%Y-%m-%d`; every sheet is loaded as text and converted column by column (pandas 3 safety). |
| T3 | **Names are not identifiers.** 100 IDs share 78 names (e.g. "Sai Kirana Store" is R043 Delhi and R089 Nagpur). Two name+city pairs still collide: Friends Kirana Store (R038, R058, both Bhubaneswar) and City Traders (R053, R073, both Hyderabad). | `A03.*` | Everything is keyed by `Retailer_ID`. An outbound call is bound to a `Retailer_ID` through its `Synthetic_Contact_ID` before dialling, so the agent never resolves a retailer from a spoken name. Identity verification confirms shop and city only. |
| T4 | **Do-not-call retailers:** R001 (Hindi, Jaipur), R025 (Gujarati, Ahmedabad), R082 (Hindi, Lucknow). | `A04.dnc` | The planner's hard filter suppresses them and shows the reason; a runtime opt-out adds to the same list. 97 retailers remain callable. |
| T5 | **No box, case, carton or peti conversion exists anywhere.** Selling units are `piece` (16 SKUs), `1-litre pack` (P006, P008), `5-litre pack` (P007) and `sachet` (P011); MOQ is 1 for every SKU. | `A06.*` | A unit with no conversion data sets the line to `NEEDS_CLARIFICATION`, and the agent asks in the SKU's own selling unit (invariant I4; CS07, S5). Number words like *darjan* (12) are converted only by deterministic code and confirmed. |
| T6 | **Spoken product names are ambiguous.** "Parachute 200 ml" = P002, P004 or P005; Saffola Gold = 1 L or 5 L; "Saffola 1 litre" = Gold (P006) or Active (P008), and 26 retailers buy both; "Saffola 500 g" = Oats (P009) or Honey (P019), 19 buy both; "Set Wet" = gel (P014) or deodorant (P015), 21 buy both; brand-less "coconut oil 200 ml" spans P002, P004, P005 and Nihar P017. | `A07.*` (families in `A07.pack_families`) | A deterministic SKU resolver returns an **ambiguity set**; the order tool accepts a SKU only when it is uniquely resolved (I3). Otherwise the agent asks one two-option question (CS12). The LLM never picks a SKU silently. |
| T7 | **Billing price is exactly 0.8 x MRP** for every SKU (a 20% retailer margin). The data has no discounts or schemes. | `A08.billing_is_80pct` | Order value uses the billing price only (I7). Margin (MRP minus billing price) is a data fact the agent may quote. No discount, scheme, credit or delivery promise is ever offered (CS08). |
| T8 | **Stock constraints are common, not rare.** 80 of the 1,000 purchased retailer x SKU pairs are out of stock at the retailer's own distributor; 174 have a last-order quantity above current stock. Stock status bands are consistent: Available 16 to 180, Low 1 to 15, Out of stock 0 (16 OOS rows, 43 low). | `A09.*` | Stock is checked against the retailer's **mapped** distributor before any suggestion; a line is capped at available stock (I2, I2b). OOS SKUs never enter an order; the unmet demand is logged as a `DemandGap` and an in-stock alternative is offered (CS03, CS13, S2). |
| T9 | **Distributor coverage is synthetic:** each distributor serves 10 unrelated cities. | `A09.distributor_cities` | Only the `Retailer_Master.Distributor_ID` mapping is used; a distributor is never inferred from a city. |
| T10 | **Cross-sell labels are weak priors.** "Saffola Gold replenishment" (22 retailers): 4 never bought Saffola Gold (R018, R038, R039, R040). "Parachute 200 ml to 500 ml trade-up" (23): only 6 are valid (R011, R033, R045, R062, R069, R071); 11 have no Parachute Coconut Oil 200 ml (P002) history, 8 of whom buy only the Advansed 200 ml variants (which have no 500 ml pack); 6 already buy 500 ml. "Saffola Oats cross-sell" (13): all already buy an oats SKU; R012, R057 and R063 buy only Masala Oats, so plain oats is still a real suggestion. "Livon / Set Wet" (19): 14 already buy two or more of P012 to P015. | `A10.*` | A label is a conflict only when its own premise is false (already buying a product is not a conflict: the brief's own Part D suggests Saffola Gold because the store "regularly" orders it). The recommender recomputes opportunities from history and uses a label only when its premise holds; conflicts are listed in the console and here. |
| T11 | **Preferred brands that were never bought.** 32 retailers list a brand they have never purchased (mostly Livon, Set Wet or Nihar). | `A11.*` | A legitimate, explainable white-space cross-sell signal (phrased as a new suggestion, never as "you usually buy"). |
| T12 | **There is no co-purchase structure.** Pairwise SKU lift over the 100 x 20 bought matrix ranges 0.60 to 1.29 (5th to 95th percentile 0.80 to 1.10); each pair has only 13 to 35 co-buyers; every SKU is bought by 43% to 57% of retailers. | `A12.*` | Association rules or collaborative filtering on this data would fit noise, so the prototype uses explainable rules and peer white-space, and states the limitation. Association rules and collaborative filtering are proposed for production data. |
| T13 | **`Purchase_Frequency_Days` is assigned by segment** (High 4 to 11, Medium 11 to 18, Low 22 to 29, Rural / Semi-urban 27 to 33) and does not track purchase history: the median SKU cover days (`Last / (Avg/30)`) is 22 to 30 in every segment. | `A14.pfd_by_segment`, `A14.cover_days_by_segment` | Used only as a retailer-level cadence hint, never in the quantity formula or the urgency score; urgency comes from each SKU's own cycle. |
| T14 | **A typical order covers a subset of SKUs.** `Typical_Order_Value_INR` (Rs 1,212 to Rs 17,615) averages 0.42 (median 0.39) of the sum of last-order quantities x billing price, and correlates with estimated monthly sales (Pearson 0.90, Spearman 0.87). | `A14.tov_*` | The value sanity check (I5) compares an order total with 3 x typical order value, and the agent proactively mentions only the top 2 to 3 due SKUs, not all ten. |
| T15 | **A floating-point trap in the replenishment signal.** `due_ratio = Days x Avg / (30 x Last)`; 509 rows are due (>= 1.0) by integer comparison, but the literal float formula gives 508 because R013/P017 evaluates to 0.9999999999999999. The median is 1.0045 (quoted as 1.0). | `A15.*` | "Due" is defined everywhere by the integer comparison `Days x Avg >= 30 x Last`; the candidate threshold 0.8 likewise (646 rows). |
| T16 | **Every retailer has at least one due SKU** (most have 4 to 6), and every non-DNC retailer has at least one due SKU **in stock** at its distributor, so all 97 are eligible on the as-of date: 12 in the 10:00-12:00 window, 28 at 12:00-14:00, 18 at 15:00-17:00 and 39 at 17:00-19:00. 36 retailer x SKU pairs are due **and** out of stock. | `A15.every_retailer_has_due`, `A17.*` | The planner ranks rather than filters most retailers, and proactively mentions only the top 2 to 3 due SKUs. Due-and-OOS pairs are natural out-of-stock (S2) triggers and `DemandGap` sources. |
| T17 | **Calling windows use an ASCII hyphen** (`'17:00-19:00'`). | `A14.window_format` | Parsed as times; never string-matched. |
| T18 | **Segment support for the sanity check.** Every segment has at least 3 buyers of every SKU. | `A15.i5_segment_support` | For a SKU with no history at a retailer, I5 falls back to 3 x the median last-order quantity of that SKU in the retailer's segment. |

## 4. Languages and segments

- **10 languages:** Hindi 30, Tamil 15, Gujarati 10, Marathi 10, Telugu 10, Kannada 5, Malayalam 5, Bengali 5, Odia 5, Assamese 5. Callable (non-DNC): Hindi 28, Gujarati 9, the rest unchanged. The two sheets agree; each city has exactly one language; Mumbai retailers are Hindi (`A13.*`). 70% of retailers prefer a language other than Hindi, so non-Hindi calls are a core requirement, not an extra.
- **Segments:** Medium 49, Low 23, High 16, Rural / Semi-urban 12. **Outlet types:** Kirana 27, General Store 26, Mini-mart 25, Provision Store 22. **Windows:** 17:00-19:00 (40), 12:00-14:00 (29), 15:00-17:00 (19), 10:00-12:00 (12) (`A14.*`).

## 5. Demo fixtures (verified)

| Retailer | Profile | What it exercises |
|---|---|---|
| **R059 Sharma Agency** | Patna, Hindi, General Store, Low segment, D006, window 17:00-19:00 | The callable "Sharma" shop for replaying the brief's dialogue with real numbers. Parachute 500 ml (P001) is **due (1.91) and out of stock** at D006, so the request triggers S2; the alternatives in order are Parachute Coconut Oil 1 L (P003, 52 in stock) or 200 ml (P002, 14), then Advansed Jasmine/Aloe Vera 200 ml (P004 145, P005 59), then Nihar (P017 50, P018 7). R059 also buys Aloe Vera 200 ml (P005), so a bare "200 ml" is ambiguous and the agent asks once. Real history: P001 last 3 (previous 4, average 4); P002 last 5 (previous 4, average 6); "500 ml ke 15" trips the I5 check (15 > 12). Complaint grounding: T00582, 2026-11-08, Parachute 200 ml x 5. R059 has **never** bought Saffola Gold; its strongest history-backed cross-sell is Saffola Active 1 L (P008: due 2.8, 154 in stock). |
| **R064 Mahalaxmi Agency** | Indore, Hindi, D007, window 10:00-12:00 | Parachute 200 ml (P002) is out of stock (S2). Buys Parachute P001 to P003 and Saffola Gold 1 L (P006: due 1.6, 19 in stock), so its "Saffola Gold replenishment" label is valid: the **CS14 fixture**. |
| **R023 Patel Agency** | Delhi, Hindi, D003, window 12:00-14:00 | P001 has only 11 in stock, so "500 ml ke 15" hits the stock cap (CS13). Buys both Saffola Gold packs, so "10 litre" is ambiguous (E14). D003 has **no** out-of-stock SKU, so it cannot demonstrate S2. |
| **R043 Sai Kirana Store** | Delhi, Hindi, High segment, D005 | Both Saffola Gold packs and Saffola Oats 1 kg are out of stock; P003 last order was 40 against 13 in stock. Its shop name is shared with R089 (identity must use the ID). |

Out-of-stock SKUs by distributor (`A09.oos_by_distributor`): D001 P012; D002 P005, P009, P017, P019; D004 P003, P011, P013; D005 P006, P007, P010, P015; D006 P001; D007 P002; D008 P013; D009 P005. D003 and D010 have none.

## 6. Assumptions (labelled)

1. **A1:** `Purchase_History` rows are per retailer x SKU summaries, so per-SKU cycles are estimated from `Last`, `Previous`, `Avg_Monthly` and `Days_Since`; demand-forecasting methods (Croston, SBA, TSB) need transaction logs and are proposed for production.
2. **A2:** `Available_Stock_Units` is a snapshot at 2026-11-20; confirmed orders in our system decrement it for later calls (`available_now`, I2b). In production, live DMS stock replaces the snapshot.
3. **A3:** Calling windows are local time (IST) for every retailer (all cities are in India).
4. **A4:** A retailer's stated shelf stock in a call overrides the estimate for that call only.
5. **A5:** The brief's sample dialogue is illustrative; we reproduce its *flow*, never its numbers.

## 7. Limitations

- The data is synthetic and small (100 retailers); learned recommenders would overfit, which is why the prototype's logic is rule-based and explainable.
- Inventory is a single snapshot with no replenishment schedule, so "back in stock" dates cannot be promised; the agent offers a callback instead.
- There is no case-pack, credit, scheme or delivery data; the agent therefore never infers conversions or makes commercial promises.

## 8. Second-pass findings (independent sweep, 2026-12-08)

A second analysis script, written without reusing `scripts/audit_data.py` or the business-logic reference, re-derived the audit's numbers (no contradictions) and recomputed the golden business-logic fixture (no mismatches). It also found the traps below. Each changed the design; the decision IDs refer to `docs/design/ARCHITECTURE.md` section 2.15.

| # | Finding (evidence) | Design response |
|---|---|---|
| T19 | Float arithmetic mis-rounds the suggested quantity on 5 rows (R024/P014: exact 6, float 7; also R004/P008, R038/P010, R088/P013, R089/P006) and misclassifies R013/P017 (due ratio exactly 1.0, float 0.9999999999999999) | Exact integers and fractions for all quantity maths (D20); both rows are in the golden fixture |
| T20 | The I5 order-total check at 3 x `Typical_Order_Value_INR` fires on the agent's own top-3 suggestions for 8 retailers and on "same as last time" for 30: TOV is only ~0.42 of the retailer's full basket, because history is per-SKU visits | Order limit = 3 x max(TOV, basket value); line limit floor of 6 units (D19) |
| T21 | "Last order" is per SKU: 91 of 100 retailers have a single SKU on their latest date, and only 2.4% of within-retailer SKU pairs share a date | History is spoken per SKU with its date; complaints resolve the SKU first (D22) |
| T22 | Value-weighted cross-sell ranking put R064's 9 x Saffola Gold 5 L trade-up (Rs 7,380, sized by a segment median) above its history-backed, due Saffola Gold 1 L (the CS14 intent) | Reason tier first, value second; volume-equivalent trade-up quantities (D12c, D12d) |
| T23 | Category-level alternatives pair non-substitutes (Honey → Oats, Deodorant → Hair Gel); stock-first ordering offered Parachute 1 L before Advansed Jasmine 200 ml for Aloe Vera 200 ml | Substitute groups; within a tier, same sub-line, same pack, bought before, then stock; P014, P015, P016, P019 and P020 have no close alternative (D12e) |
| T24 | Spoken-name collisions that history cannot resolve: bare "Parachute" (90 of 97 callable retailers buy 2+ family members), all three Parachute 200 ml variants (10 retailers), bare "500 ml" (P001/P018, 26), bare "1 litre" (50); the catalogue spells "Advansed"; SKU IDs do not follow pack size | Resolver rules: clarify families, normalise "advanced", never infer the pack from the ID or price, always say product + pack (D21) |
| T25 | 24 retailers buy Saffola Gold only in the 5 L pack, so the README rule "Saffola Gold = 1-litre packs" is wrong for them | The 1 L default applies only to retailers who buy only the 1 L, and is read back (D21) |
| T26 | Selling units differ by SKU: Parachute 1 L is a "piece", Saffola 1 L a "1-litre pack", P007 a "5-litre pack", P011 a "sachet" | Per-SKU single-unit synonyms are accepted; only multi-unit words need clarification (D21) |
| T27 | Distributor stock is contended: in 63 (distributor, SKU) pairs the due retailers' raw suggestions exceed stock (D007/P006: 61 vs 19, shared by R063, R064, R066, R067, R068) | `available_now` decrements across calls; re-seed state between demo calls; "only N left" phrasing |
| T28 | The "Saffola Gold replenishment" label is stale: only 7 of its 22 retailers have a Gold SKU due and in stock on the as-of date | Labels are used last, and only when their premise and the current due/stock state hold |
| T29 | R023 is not a clean stock-constraint fixture: its own P001 sanity limit (6) is below the stock (11) | CS13 uses R081/P002 (stock 8, limit 54) |
| T30 | Sheet text defects: CS08 and CS18 expected-behaviour cells end in ";" (likely truncated); CS16 is named "Callback not consented" but describes do-not-call | CS16 is mapped to the do-not-call flow; the cells are quoted as they are |
| T31 | "Rural / Semi-urban" retailers are all in metro cities; 39 of 57 type-bearing shop names contradict `Outlet_Type` | Never verify by outlet type; never infer language from state; segment is a size tier |
| T32 | Two of five planner terms are constant on day one (no call history: recency 1.0, relationship 0.0 for everyone) | Documented in `docs/design/BUSINESS_LOGIC.md`; they differentiate once calls exist |
| T33 | Monthly Marico value per outlet differs by ~40% by method (sum of Avg x billing: median Rs 16,676; TOV x 30 / frequency: Rs 11,987) | The impact model states which baseline it uses |
| T34 | Two audit checks stored `passed` as the string "True" (numpy booleans serialised by `json.dumps`) | Fixed in `scripts/audit_data.py`; 83/83 are JSON booleans |
