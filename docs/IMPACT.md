# Business impact

What an AI telecaller changes for Marico's General Trade (GT) ordering, how each effect is measured in this system, and the unit economics against a human calling team. Every economic figure below is either computed from stated assumptions or labelled as an assumption to validate in a pilot. Figures about retailers and SKUs come from the synthetic challenge data and are illustrative.

## 1. Why this matters

- Marico reaches "over 5.8 million retail outlets across urban and rural India" through "more than 10,200 distributors and stockists" (Marico BRSR FY 2025-26, section A III-19). Calling 5 lakh outlets a day means each outlet hears from Marico about every 12 calling days.
- Management describes GT as a lasting advantage built on technology and direct distribution: "We are investing behind technology. We are investing behind direct distribution. And therefore, GT can be a source of sustainable competitive advantage" (Marico Q1 FY27 earnings call, 4 Aug 2026).
- NIQ's India FMCG snapshot for Q2 2026 finds that "categories facing steep price increases and higher Traditional Trade dependence account for most of the FMCG slowdown". Faster, better-timed replenishment in kiranas defends the channel brands still depend on.

## 2. What changes

| Today (typical GT ordering) | With the AI telecaller |
|---|---|
| Orders depend on a salesman's visit cycle; out-of-stocks between visits are lost sales | Each outlet is called when its own SKUs come due (per-SKU cover days), inside its preferred window |
| Recommendations depend on the salesman's memory | Recommendations come from the outlet's own history, ranked and explained ("pichhli baar 9 liye the, 32 din ho gaye") |
| Out-of-stock at the distributor surfaces at delivery | Stock is checked live at the mapped distributor; a close substitute is offered; unmet demand is logged as a `DemandGap` |
| Order errors are found late | Every line is read back and explicitly confirmed; the order JSON is idempotent, so no duplicates |
| Language limits who can call whom | One agent speaks the retailer's language (11 languages scripted; switches mid-call) |
| Complaints and requests are informal | Every complaint, callback, opt-out and escalation becomes a record with an owner and a due time |

## 3. KPIs and how this system measures them

| KPI | Definition | Source in this system |
|---|---|---|
| Connect rate | connected calls / dial attempts | `CallLog` (telephony adapter in production) |
| Order conversion (strike rate) | calls with a confirmed order / connected calls | `CallLog.outcome = ORDER_PLACED` |
| Average order value (AOV) | order value at billing price | `orders.order_value_inr` (`/api/kpis`) |
| Lines per order | order lines per confirmed order | `orders.lines` |
| Assortment penetration | accepted cross-sells per call; new SKUs per outlet per month | `RecommendationEvent` (offered/accepted/declined, by reason code) |
| Replenishment timeliness | share of due SKUs ordered within N days of due | `RecommendationEvent` + history |
| Lost-sales signal | out-of-stock requests by SKU and distributor | `DemandGap` |
| Cost per connected call / per order | provider usage plus telephony / orders | Section 4 model; a per-call cost log is not built yet |
| Service quality | escalation rate by reason; time to resolve; repeat-request rate; wrong commits | `Escalation`, `ClarificationEvent` |
| Compliance | opt-outs honoured; calls outside hours (target 0) | `DNCUpdate`, `CallAuditRecord` |

The Marico console's Insights view shows the order KPIs (`/api/kpis`: calls, conversion, average order value, lines per order, cross-sell acceptance); `eval/run_eval.py` reports scenario results per test run. Not measured yet: connect rate (needs the telephony adapter), cost per call (needs a per-call cost log) and replenishment timeliness (needs weeks of order history, i.e. the pilot).

## 4. Unit economics: human team vs AI

### 4.1 Cost per connected call

| Item | Human tele-caller | AI, API stack | AI, self-hosted models |
|---|---|---|---|
| Assumptions | loaded cost Rs 30,000-45,000 a month, 24-26 working days, 50-90 connected calls a day | telephony Rs 1.22-1.93 per call; STT Rs 0.57-1.47 (about 1.5 minutes of retailer speech up to the full 3 minutes); LLM `gemini-3.6-flash` Rs 1.01-5.84; TTS Bulbul v4 Flash Rs 1.43-2.40 (1,200 characters, 30% of lines pre-rendered except in the high case); other infrastructure Rs 0.2-0.5 | GPU fleet autoscaled across calling windows, plus telephony |
| Cost per connected call | **Rs 12.8-37.5** (base Rs 20.8) | **Rs 4.4-12.1** (base Rs 7.4) | **Rs 1.6-3.9** (base Rs 2.7) |

Provider prices are list prices as of 2026-12-09 (sources in `docs/MODEL_SELECTION.md` section 5), at Rs 95 per USD:
- Sarvam STT: Rs 0.49 per minute (the low case assumes a volume price of Rs 0.38).
- Bulbul v4 Flash: Rs 20 per 10K characters (the low case assumes a volume price of Rs 17; the high case used Bulbul v3 at Rs 30 before 2026-12-09).
- `gemini-3.6-flash`: USD 0.75 / 0.075 / 3.75 per 1M input / cached input / output tokens through 2026-12-31, and twice that from 2027-01-01.

The LLM token assumptions are unchanged: 10 turns of 3,500 input tokens (85% cached in the low case) and 120 output tokens. The low and base cases use Gemini's price through 2026-12-31, with and without caching; the high case uses the price from 2027-01-01 without caching. Because rules decide most turns without an LLM call (`docs/ARCHITECTURE.md`, D23), these token counts are an upper bound. With Sarvam's LLM, which the agent already uses as its hedged fallback, the LLM share would be Rs 0.09-0.38 and the base case Rs 4.8 per call (the 2026-12-08 figure).

The prototype's own figure is Rs 5.69-7.19 for a 3-minute call at Gemini's price through 2026-12-31 (`docs/MODEL_SELECTION.md` section 5). It has no telephony and no pre-rendered lines, and it streams STT for the full 3 minutes. The production base case assumes pre-rendered greetings and closings and a shorter average connected time. Hosting the demo on Cloud Run is a fixed cost of keeping one instance up, not a cost per call.

### 4.2 Cost per order

Cost per order = cost per connected call / strike rate.

| Strike rate | Human (base Rs 20.8) | AI, API (Rs 7.39) | AI, self-hosted (Rs 2.65) |
|---|---|---|---|
| 12.2% | Rs 170 | Rs 60.5 | Rs 21.7 |
| 30% | Rs 69 | Rs 24.6 | Rs 8.8 |
| 35% | Rs 59 | Rs 21.1 | Rs 7.6 |
| 45% | Rs 46 | Rs 16.4 | Rs 5.9 |

**Break-even:** against a human team converting 45% of connected calls, the AI on the API stack breaks even at a strike rate of about **16.0%** (10.5% with Sarvam as the LLM; self-hosted: about 5.7%). The pilot must show a strike rate well above that before scale-up.

### 4.3 At 5 lakh outlets a day

Capacity model in `docs/ROADMAP.md` section 3 (base case: 65% first-attempt connect, up to 3 attempts, 3-minute calls): about 7.6 lakh dial attempts and 4.6 lakh connected calls a day, about 1.19 crore calls a month.

| | Human team | AI, API stack | AI, self-hosted |
|---|---|---|---|
| Capacity needed | about 6,500 agents on seat; about 8,150 with 25% shrinkage | about 5,900 concurrent calls at the 17:00-19:00 peak | GPU fleet sized for the peak |
| Monthly cost | **Rs 28.5-36.7 crore** | **about Rs 8.8 crore** (about Rs 5.8 crore with Sarvam as the LLM) | **about Rs 3.1 crore** |

With Rs 1-2 crore a year of fixed platform and team cost and a saving of about Rs 13.4 per call, the AI pays back above about 2,500-5,000 calls a day, well below pilot volumes.

## 5. Revenue levers (to validate in the pilot)

These are hypotheses, not claims; the pilot measures each against a holdout.
- **Fewer stock-outs at the shelf:** calling when each SKU's own cover runs out (not on a fixed visit cycle) should raise replenishment timeliness. Measured as the share of due SKUs ordered within 3 days of due, treatment vs holdout.
- **Assortment:** one history-grounded cross-sell per call. Measured as cross-sell acceptance and new SKUs per outlet per month.
- **Recovered lost sales:** close substitutes for out-of-stock requests. Measured as accepted alternatives / `DemandGap` events.
- **Distributor planning:** `DemandGap` by SKU and distributor gives an early out-of-stock signal for replenishment.

## 6. Sensitivity

| Driver | Low | Base | High | Effect on AI cost per order at 35% strike |
|---|---|---|---|---|
| Cost per connected call (API) | Rs 4.44 | Rs 7.39 | Rs 12.14 | Rs 12.7 / 21.1 / 34.7 |
| Strike rate | 20% | 35% | 45% | Rs 36.9 / 21.1 / 16.4 (at Rs 7.39) |
| TTS share of pre-rendered lines | 0% | 30% | 50% | about +Rs 0.7 / 0 / -Rs 0.5 per call (Bulbul v4 Flash) |
| Gemini price from 2027-01-01 | 2027 price | price through 2026-12-31 | - | +Rs 1.0 (with caching) to +Rs 2.9 (without) per call |
| LLM vendor | Sarvam (the hedge) | Gemini | - | about -Rs 2.5 per call with Sarvam (Rs 0.38 instead of Rs 2.92 in the base case) |

## 7. Pilot design (how the numbers become evidence)

- **Scope:** 2 distributors, 2-3 languages (Hindi, Tamil, one more), about 1,500 outlets, 8 weeks; a matched holdout of outlets keeps the current process.
- **Go criteria for scale-up:** strike rate at least 2x the break-even rate; order accuracy at least 99% (confirmed vs delivered lines); opt-out rate below 2%; zero calls outside permitted hours; escalations resolved within SLA in 90% of cases; retailer CSAT at least the holdout's.
- **Measured weekly:** every KPI in Section 3, by language and distributor.

## 8. Assumptions and sources

- Human cost, productivity and strike-rate ranges: assumptions from typical Indian B2B tele-calling operations, to be replaced with Marico's own figures.
- Provider prices and measured latencies: `docs/MODEL_SELECTION.md` (sources and dates there; recomputed for the 2026-12-09 stack: Gemini LLM, Bulbul v4 Flash).
- Capacity: `docs/ROADMAP.md` section 3.
- Market context: Marico BRSR FY 2025-26; Marico Q1 FY27 earnings call (4 Aug 2026); NIQ India FMCG Quarterly Snapshot Q2 2026.
- Retailer, SKU and order figures in examples: synthetic challenge data (illustrative only).
