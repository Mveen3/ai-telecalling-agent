# Business impact

What an AI telecaller changes for Marico's General Trade (GT) ordering, how each effect is measured in this system, and the unit economics against a human calling team. Every economic figure below is computed from the assumptions stated next to it, or labelled as an assumption to validate in a pilot. Figures about retailers and SKUs come from the synthetic challenge data and are illustrative.

## 1. Why this matters

- Marico reaches "over 5.8 million retail outlets across urban and rural India" through "more than 10,200 distributors and stockists" (Marico BRSR FY 2025-26, section A III-19). Calling 5 lakh outlets a day means each outlet hears from Marico about every 12 calling days, about twice a month.
- Management describes GT as a lasting advantage built on technology and direct distribution: "We are investing behind technology. We are investing behind direct distribution. And therefore, GT can be a source of sustainable competitive advantage" (Marico Q1 FY27 earnings call, 4 Aug 2026).
- NIQ's India FMCG snapshot for Q2 2026 finds that "categories facing steep price increases and higher Traditional Trade dependence account for most of the FMCG slowdown". Faster, better-timed replenishment in kiranas defends the channel brands still depend on.

## 2. What changes

| Today (typical GT ordering) | With the AI telecaller |
|---|---|
| Orders depend on a salesman's visit cycle; out-of-stocks between visits are lost sales | Each outlet is called when its own SKUs come due (per-SKU cover days), inside its preferred window |
| Recommendations depend on the salesman's memory | Recommendations come from the outlet's own history, ranked and explained ("pichhli baar 9 liye the, 32 din ho gaye") |
| Out-of-stock at the distributor surfaces at delivery | Stock is checked live at the mapped distributor; a close substitute is offered; unmet demand is logged as a `DemandGap` |
| Order errors are found late | Every line is read back and explicitly confirmed; the order JSON is idempotent, so no duplicates |
| Language limits who can call whom | One agent speaks the retailer's language and switches mid-call (every line native in 11 languages: Hindi, English and Tamil written by hand with full flows tested; eight drafted by Gemini and pending a native listen test). A retailer who would rather not talk can order by text message on the same engine |
| Complaints and requests are informal | Every complaint, callback, opt-out and escalation becomes a record with an owner and a due time |

The prototype builds the per-call behaviour in the right-hand column. Deciding whom to call is built as a ranked plan per calling window, but nothing dials that plan automatically yet: every call starts from a click in the Marico console (`docs/business/ROADMAP.md` section 2). Text messages are the one automatic channel: every 30 minutes inside calling hours the system texts up to 3 retailers with stock due (`docs/design/MESSAGING.md`).

## 3. KPIs and how this system measures them

| KPI | Definition | Source in this system |
|---|---|---|
| Retailer engagement | reach = outlets connected / outlets scheduled in a window; connect rate = connected calls / dial attempts; opt-outs per connected call | `CallLog` (dial attempts need the telephony adapter in production), `DNCUpdate` |
| Calling productivity | human: connected calls per agent-day; AI: concurrent calls at the peak | Section 4.3 and `docs/business/ROADMAP.md` section 3 |
| Order conversion (strike rate) | calls with a confirmed order / connected calls | `CallLog.outcome = ORDER_PLACED` |
| Average order value (AOV) | order value at billing price | `orders.order_value_inr` (`/api/kpis`) |
| Lines per order | order lines per confirmed order | `orders.lines` |
| Assortment penetration | SKUs bought per outlet (of 20); accepted cross-sells per call; new SKUs per outlet per month | Orders plus `RecommendationEvent` (offered/accepted/declined, by reason code) |
| Replenishment timeliness | share of due SKUs ordered within N days of due | `RecommendationEvent` + history |
| Lost-sales signal | out-of-stock requests by SKU and distributor | `DemandGap` |
| Cost per connected call / per order | provider usage plus telephony / orders | Section 4 model; a per-call cost log is not built yet |
| Service quality | escalation rate by reason; time to resolve; repeat-request rate; wrong commits | `Escalation`, `ClarificationEvent` |
| Compliance | opt-outs honoured; calls outside hours (target 0) | `DNCUpdate`, `CallAuditRecord` |

The Marico console's Insights view shows the order KPIs (`/api/kpis`: calls, conversion, average order value, lines per order, cross-sell acceptance); `eval/run_eval.py` reports scenario results per test run. Not measured yet: connect rate and reach (need the telephony adapter), cost per call (needs a per-call cost log) and replenishment timeliness (needs weeks of order history, i.e. the pilot).

### 3.1 Baselines and pilot hypotheses

The workbook has no call-outcome history, so the engagement and conversion baselines are labelled assumptions. The AOV and assortment baselines are computed from the workbook (100 retailers, 20 SKUs, data as of 2026-11-20). Each hypothesis is an assumption that the pilot tests against a matched holdout (Section 7); none is a forecast.

| KPI | Baseline | Hypothesis to test in the pilot | Basis of the hypothesis |
|---|---|---|---|
| Retailer engagement | Assumption: 65% of first attempts connect, and 91% of scheduled outlets are reached inside their window after up to 3 attempts (`docs/business/ROADMAP.md` section 3). Public reference: 88% of 14,000+ outlets connected in a voice-AI ordering proof of concept (Section 4.2) | Reach of at least 85% of scheduled outlets; opt-outs below 2% of connected calls | Each outlet is called in its own preferred window (40% of retailers prefer 17:00-19:00) and language, when its own SKUs come due |
| Order conversion | Assumption: a human team converts 45% of connected scheduled re-order calls (to be replaced with Marico's figure). Data: all 97 callable retailers have at least one due SKU on 2026-11-20 (mean 5.1 of their 10 SKUs) | The AI converts 35% (the assumption used in Section 4) | Every call opens with a due SKU from the outlet's own history that is in stock at its distributor |
| Average order value | `Typical_Order_Value_INR`: mean Rs 6,336, median Rs 5,946 (interquartile range Rs 3,228-8,176). In the purchase history an order date carries 1.1 SKU lines on average (89% are single-line) | AOV up 2-5% | An extra accepted line is worth about Rs 1,100 at the median (last order quantity x billing price over the 1,000 history rows), about 18% of the median order value; if 10-25% of calls (assumption) accept the one cross-sell, AOV rises by about Rs 110-275 |
| Assortment penetration | Each retailer buys 10 of the 20 SKUs (50%), 4.2 of the 5 brands and 3.8 of the 4 categories on average; each SKU is bought by 43-57 of the 100 retailers; 32 retailers name a preferred brand they have never bought | About 0.1-0.2 new SKUs per outlet per month | About 2 calls per outlet a month (Section 1), with 5-10% of calls (assumption) adding a SKU the outlet has never bought |

## 4. Unit economics: human team vs AI

### 4.1 Cost per connected call, as built

"As built" means the call as the prototype runs it today: speech-to-text streams for the whole call, every line (the opening and closing included) is synthesised live, and the LLM is `gemini-3.6-flash`. A production deployment adds telephony, other infrastructure and a human escalation desk. Usage per call, prices and the exchange rate (Rs 93 per USD) follow `docs/design/MODEL_SELECTION.md` section 5; a connected call lasts 3 minutes.

| Item (Rs per connected call) | Assumption | Low | Base | High |
|---|---|---|---|---|
| Telephony (not in the prototype) | Rs 0.35 / 0.50 / 0.55 per minute for 3.5 billed minutes (3 minutes of talk plus setup, 60-second pulses); no provider quote yet | 1.22 | 1.75 | 1.93 |
| Speech-to-text, `saaras:v4` | streams for all 3 minutes; Rs 0.38 per minute (Business plan) in the low case, Rs 0.49 (pay-as-you-go) otherwise | 1.14 | 1.47 | 1.47 |
| LLM, `gemini-3.6-flash` | 12 requests per call, each with 2,000 repeated and 500 new input tokens and 60 output tokens. Low: price through 2026-12-31 with the repeated tokens cached. Base: the same price without caching (the paid-tier test saw 0 cached tokens). High: price from 2027-01-01 without caching | 0.84 | 2.34 | 4.69 |
| Text-to-speech, Bulbul v4 Flash | 1,690 characters synthesised live (1,500 of conversation, about 190 for the opening and closing); Rs 17 per 10K characters (assumed volume price) in the low case, Rs 20 otherwise | 2.87 | 3.38 | 3.38 |
| Other infrastructure | hosting, storage and logs (assumption) | 0.20 | 0.30 | 0.50 |
| Escalation desk | about 285 reviewers on shift at Rs 35,000 loaded (`docs/business/ROADMAP.md` section 7) over 1.19 crore calls a month; no shrinkage allowance in the low case, 25% otherwise | 0.84 | 1.05 | 1.05 |
| **Cost per connected call** | | **Rs 7.1** | **Rs 10.3** | **Rs 13.0** |

In the base column, the speech and LLM rows add up to the prototype's own cost in `docs/design/MODEL_SELECTION.md` section 5 (Rs 7.19 per 3-minute call without caching at the 2026 price); the other rows are what production adds. Without the desk's shrinkage allowance the base is Rs 10.1, so the as-built base is about **Rs 10.1-10.3 per connected call**.

Three usage assumptions are generous rather than measured: rules decide most turns without any LLM request (`docs/design/ARCHITECTURE.md`, D23), so 12 requests per call is an upper bound; the paid-tier test measured a median request of 1,744 input and 35 output tokens, below the 2,500 and 60 assumed; and the ten scripted sample calls in `outputs/samples/` synthesise 423-878 characters each (median 687), well below the 1,690 assumed for live calls with repeats, clarifications and LLM answers. Section 6 shows what each changes.

**Human tele-caller** (assumption from published ranges for Indian BPO tele-calling, to be replaced with Marico's own figures): loaded cost Rs 30,000-45,000 a month (salary, statutory contributions, seat, dialer, telephony and supervision), 24-26 working days and 50-90 connected calls a day give **Rs 12.8-37.5 per connected call, base Rs 20.8** (Rs 35,000, 24 days, 70 calls). This per-call figure carries no shrinkage allowance while the AI's desk does, which favours the human team in every comparison below.

### 4.2 Cost per order

Cost per order = cost per connected call / strike rate (orders per connected call).

| Strike rate | Where the rate comes from | Human (Rs 20.8 per call) | AI as built (Rs 10.3 per call) |
|---|---|---|---|
| 12.2% | The public proof of concept below | Rs 171 | Rs 84.4 |
| 20% | | Rs 104 | Rs 51.5 |
| 30% | | Rs 69.4 | Rs 34.3 |
| 35% | The AI's assumed rate on scheduled re-order calls | Rs 59.5 | Rs 29.4 |
| 45% | The human team's assumed rate | Rs 46.3 | Rs 22.9 |

The 12.2% row is the only public figure found for a comparable agent. In a September 2026 proof of concept reported by CXOToday (25 Nov 2026), a voice AI ordering agent (SquadStack.ai on Bizom's retail platform) called 14,000+ kirana and chemist outlets whose salesman had missed the visit, connected 88% and took 1,500+ orders worth Rs 16 lakh: 12.2% of connected outlets. Every order there was incremental (no visit had taken place), so the rate describes missed-visit calls. Scheduled re-order calls to known retailers with due SKUs are expected to convert better, but that is an assumption the pilot must confirm.

**Break-even:** against a human team converting 45% of connected calls (Rs 46 per order), the AI as built breaks even at a strike rate of about **22%** (21.8-22.2%; 15% in the low case, 28% in the high case). At the assumed 35%, the AI costs about **Rs 29 per order against Rs 59.5** for a human team at the same rate. The conclusion depends on the AI's strike rate clearing about 22%, which is what the pilot has to show (Section 7).

### 4.3 At 5 lakh outlets a day

The capacity model in `docs/business/ROADMAP.md` section 3 (base case: 65% of first attempts connect, up to 3 attempts 30 minutes apart inside the outlet's window, 3-minute calls) gives about 7.6 lakh dial attempts and 4.56 lakh connected calls a day, about 1.19 crore connected calls a month over 26 calling days.

| | Human team | AI as built |
|---|---|---|
| Capacity needed | about 6,500 agents on seat each calling day at 70 connected calls each; about 8,150 on payroll with 25% shrinkage | about 8,800 concurrent calls, 12,600 telephony channels and 80 new calls per second at the 17:00-19:00 peak; an escalation desk of about 285 reviewers on shift (about 356 on payroll) |
| Monthly cost | **Rs 24.4-36.7 crore** (8,147 agents x Rs 30,000-45,000; Rs 28.5 crore at Rs 35,000) | **about Rs 12.0-12.2 crore** at the base cost (Rs 11.0 crore of per-call cost plus Rs 1.0-1.25 crore for the desk); Rs 8.4-15.4 crore across the low and high cases |

**Fixed cost and payback:** with Rs 1-2 crore a year of fixed platform and team cost (assumption: engineering, compliance and integrations) and a saving of about Rs 17 per order (Rs 46 per human order at 45% minus Rs 29 per AI order at 35%), the AI recovers its fixed cost above about 1,900-3,800 orders a day, i.e. about 5,400-10,900 connected calls a day at a 35% strike rate (312 calling days a year). The pilot (about 1,500 outlets, so at most about 1,500 calls a day even if every outlet were called daily) is below that volume: it exists to measure strike rate, accuracy and cost per call, not to pay back. The scale-up phase (50,000 outlets a day, `docs/business/ROADMAP.md` section 1) is well above it.

### 4.4 Costs not modelled

These are real costs of a production deployment that the figures above leave out:
- **Telephony capacity:** renting about 12,600 channels and the calling numbers behind them, and raising per-account calls-per-second limits to about 80. Provider defaults are far lower and are raised by negotiation; Section 4.1 has only per-minute charges.
- **Gemini Provisioned Throughput:** needed for reserved LLM capacity or for processing in India (`docs/business/ROADMAP.md` section 2). It is a fixed commitment for a term, paid whether or not it is used.
- **Written confirmations for callbacks:** under TRAI's 2026 amendment an inquiry-based relationship lasts 7 days and must be recorded in writing or digitally (`docs/business/ROADMAP.md` section 6), so callbacks need an SMS or WhatsApp confirmation, each with a per-message cost.
- **Consent onboarding:** if these calls are classed as promotional (to be confirmed by counsel), retailers who have blocked promotional calls can be called only after they register consent. Collecting it, for example through distributors and salesmen, costs money and time that depend on how many retailers have blocked such calls, which is unknown.
- **Quality review:** `docs/business/ROADMAP.md` section 7 reviews a 2-5% sample of calls. At 5 minutes a call (assumption) that is about 95-240 more reviewers, about Rs 0.3-0.8 crore a month at Rs 35,000.

## 5. Revenue levers (to validate in the pilot)

These are hypotheses, not claims; the pilot measures each against a holdout (baselines in Section 3.1).
- **Fewer stock-outs at the shelf:** calling when each SKU's own cover runs out (not on a fixed visit cycle) should raise replenishment timeliness. Measured as the share of due SKUs ordered within 3 days of due, treatment vs holdout.
- **Assortment:** one history-grounded cross-sell per call. Measured as cross-sell acceptance and new SKUs per outlet per month.
- **Recovered lost sales:** close substitutes for out-of-stock requests. Measured as accepted alternatives / `DemandGap` events.
- **Distributor planning:** `DemandGap` by SKU and distributor gives an early out-of-stock signal for replenishment.

## 6. Sensitivity

Each row changes one driver from the as-built base (Rs 10.3 per connected call, 35% strike rate).

| Driver | Change | AI cost per connected call | AI cost per order at 35% |
|---|---|---|---|
| Gemini price from 2027-01-01 | list price doubles; no caching | Rs 12.6 (+2.34) | Rs 36.1 |
| Prompt caching | 2,000 of 2,500 input tokens cached, price through 2026-12-31 | Rs 8.8 (-1.50) | Rs 25.1 |
| LLM request size as measured | 1,744 input and 35 output tokens per request | Rs 9.6 (-0.73) | Rs 27.3 |
| LLM vendor | `sarvam-105b-conversations` (today's hedge) instead of Gemini, no caching, Sarvam's introductory price | Rs 8.3 (-2.03) | Rs 23.6 |
| Hedge, worst case | every LLM request also sent to Sarvam | +Rs 0.32 (introductory price) to +Rs 0.93 (list price) | +Rs 0.9 to +Rs 2.7 |
| TTS characters per call | 880 (the scripted full Hindi order) / 2,000 | Rs 8.7 (-1.62) / Rs 10.9 (+0.62) | Rs 24.8 / Rs 31.2 |
| Pre-rendered opening and closing (planned, not built) | about 190 characters not synthesised per call | Rs 9.9 (-0.38) | Rs 28.3 |
| Speech-to-text only while the retailer speaks (planned, not built) | 1.5 of 3 minutes billed | Rs 9.6 (-0.74) | Rs 27.3 |
| Escalation rate | 1.5% / 6% of connected calls instead of 3% | Rs 9.8 (-0.53) / Rs 11.4 (+1.05) | Rs 27.9 / Rs 32.4 |
| Strike rate | 20% / 45% | Rs 10.3 | Rs 51.5 / Rs 22.9 |

At Sarvam's list price the vendor switch saves about Rs 3.8 per call against Gemini's 2027 price. The hedge rarely fires: it starts only when Gemini has not answered within 1.2 s, and Gemini's p95 was 0.90 s in the paid-tier test (`docs/design/MODEL_SELECTION.md` section 5).

Self-hosted open models (Indic speech-to-text and text-to-speech, an open LLM on a GPU fleet) are not costed here: how many calls one GPU serves for Indic speech has not been benchmarked, so there is no defensible per-call figure yet (`docs/business/ROADMAP.md` section 2).

## 7. Pilot design (how the numbers become evidence)

- **Scope:** 2 distributors, 2-3 languages (Hindi, Tamil, one more), about 1,500 outlets, 8 weeks; a matched holdout of outlets keeps the current process.
- **Go criteria for scale-up:** a strike rate of at least 1.5x the break-even rate, recomputed from the pilot's measured cost per connected call and Marico's own human cost per order (about 33% with this document's base figures, where break-even is about 22%); order accuracy at least 99% (confirmed vs delivered lines); opt-out rate below 2%; zero calls outside permitted hours; escalations resolved within SLA in 90% of cases; retailer CSAT at least the holdout's.
- **Measured weekly:** every KPI in Section 3, by language and distributor, plus the measured cost per connected call (it replaces the Section 4.1 estimate once per-call cost logging exists).

## 8. Assumptions and sources

- Human cost, productivity and strike rates: assumptions from published ranges for Indian BPO tele-calling, to be replaced with Marico's own figures.
- Provider prices, usage per call and the exchange rate (Rs 93 per USD): `docs/design/MODEL_SELECTION.md` section 5 (prices read 2026-12-09).
- Assumptions of this document: telephony at Rs 0.35-0.55 per minute, other infrastructure Rs 0.2-0.5 per call, the volume prices in the low case, 3% of connected calls escalating at 10 minutes each, 5 minutes per quality review, Rs 1-2 crore a year of fixed cost, and the acceptance rates in Section 3.1.
- Capacity, calling-window shares and retries: `docs/business/ROADMAP.md` section 3.
- Workbook baselines: computed from `data/Marico_Synthetic_Data.xlsx` (Retailer_Preferences, Purchase_History, Product_Master); synthetic and illustrative.
- Public proof of concept: CXOToday, 25 Nov 2026, https://cxotoday.com/media-coverage/bizom-partners-with-squadstack-ai-to-bring-voice-ai-ordering-to-indias-kirana-stores/
- Market context: Marico BRSR FY 2025-26; Marico Q1 FY27 earnings call (4 Aug 2026); NIQ India FMCG Quarterly Snapshot Q2 2026.
