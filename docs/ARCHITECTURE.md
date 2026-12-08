# Architecture

An AI voice agent that phones General Trade (kirana) retailers in their own language, discloses that it is an AI, verifies who it is speaking to, recommends Marico products from the retailer's own purchase history, checks stock at the retailer's mapped distributor, and captures a read-back-confirmed order as structured JSON for an order-management system (OMS). It also handles complaints, callbacks, do-not-call requests and escalation to a human.

Status: design complete; implementation follows the module map in section 2.14 (the modules, commands and tests named here are planned unless marked as existing). Provider measurements: `docs/MODEL_SELECTION.md`. Rules and worked examples: `docs/BUSINESS_LOGIC.md`. Scenario handling: `docs/EDGE_CASES.md`.

# Part 1: Summary

## 1.1 Stack

| Component | Choice | Why (one line) | Fallback | Decision |
|---|---|---|---|---|
| Voice interface | Browser WebRTC "simulated outbound call" (Pipecat `SmallWebRTCTransport`), ring then answer; text simulator on the same engine | No telecom KYC for a prototype; identical dialogue engine in text and voice | Text simulator; telephony adapter stub for a CPaaS media stream later | D13 |
| Speech-to-text | Sarvam `saaras:v4` realtime (`SarvamRealtimeSTTService`), `codemix` mode, automatic language ID, brand keyterms, server VAD endpointing | Language ID 36/36 in our test, including 8 kHz audio with noise; all 10 dataset languages; India-hosted | REST transcription per turn, then apology and callback | D03, D08 |
| Text-to-speech | Sarvam Bulbul v3, female voice `priya` (`SarvamTTSService`, streaming), native-script text, pronunciation lexicon | Indian-built voices with stated provenance; the same voice in every language | HTTP TTS, then pre-rendered lines; Assamese per D07 | D06, D07 |
| LLM | `sarvam-105b-conversations`, tool calling, reasoning off | 23/25 tool cases, p50 0.32 s; about Rs 0.1-0.3 per call | Retry, then `gemini-3.1-flash-lite`, then a scripted safe reply with a callback offer | D04, D05 |
| Conversation logic | A deterministic phase state machine with per-phase prompts and tool whitelists, wrapped by code rails | The LLM phrases; code decides what happens and what is true | - | D09, D10 |
| Recommendation engine | Explainable rules with reason codes (repeat list, one cross-sell, out-of-stock alternatives), frozen as a golden fixture | The data has no co-purchase signal; every suggestion must be explainable | - | D12 |
| Data integration | Excel → validated Pydantic models → SQLite (WAL) repository; FastAPI mock OMS with idempotency keys | Swappable for Postgres or a distributor API; no duplicate or unconfirmed orders | - | D11, D17 |

## 1.2 Runtime at a glance

```mermaid
flowchart LR
    TXT["Text simulator"] --> ENG
    WEB["Browser call (WebRTC)"] --> TR["SmallWebRTCTransport"]
    TEL["Telephony adapter (stub)"] -.-> TR
    TR --> VAD["VAD endpointing and barge-in gate"]
    VAD --> STT["Sarvam saaras:v4 STT"]
    STT --> ENG["Dialogue engine: phases, rails, LLM tool calls"]
    ENG <--> DOM["Domain tools: resolver, stock, pricing, cart, recommender"]
    ENG --> NORM["TTS normaliser and lexicon"]
    NORM --> TTS["Sarvam Bulbul v3 (priya)"]
    TTS --> TR
    ENG --> BUS["Event bus"]
    BUS --> CON["Ops console"]
    BUS --> DB[("SQLite store")]
    BUS --> OMS["Mock OMS API"]
    BUS --> MET["Metrics and cost log"]
```

## 1.3 Design principles

1. **The LLM talks, the code decides.** Prices, stock, quantities, order state, policy and records live in deterministic, unit-tested Python. Every number the agent speaks comes from a tool result; the read-back is rendered from order state.
2. **Privacy by construction.** Purchase history enters the LLM context only after identity is verified (CS15).
3. **Explicit, versioned confirmation.** An order is created only by `confirm_order(version)` after a read-back of that exact version and a clear "yes" in its own turn; any change invalidates the read-back (CS04, CS17).
4. **Deterministic recommendations.** Code ranks; the LLM phrases one candidate at a time with its reason code. An output rail blocks any product the code did not surface.
5. **Graceful degradation.** Every external dependency has a fallback; a failure produces an apology and a callback offer, never an invented answer.
6. **One brain, many channels.** Text, browser voice and a future telephony adapter share one dialogue engine.

# Part 2: Detail

## 2.1 One turn, end to end

```mermaid
sequenceDiagram
    participant R as Retailer
    participant S as Sarvam STT
    participant P as DialogueProcessor
    participant E as DialogueEngine
    participant L as LLM
    participant T as Domain tools
    participant V as Sarvam TTS
    R->>S: audio stream
    S->>P: final transcript, language, confidence
    P->>E: handle_turn
    E->>E: understanding gate and contradiction ledger
    alt UNCLEAR or CONTRADICTS
        E-->>P: repair question from a template
    else CLEAR or PARTIAL
        E->>L: phase prompt, tool whitelist, call state
        L-->>E: tool call, e.g. update_order_line
        E->>T: validate, re-resolve SKU, check stock
        Note over E,T: a filler is spoken if a tool takes over 400 ms
        T-->>E: result with say_hint
        E->>E: output rails: grounding, SKU mention, action claim
        E-->>P: reply text (say_hint or LLM text)
    end
    P->>V: sentence by sentence
    V-->>R: audio
```

When the LLM returns only a tool call, the engine speaks the tool's `say_hint` template instead of making a second LLM call (observed in the spike, case CS05). This also saves about 0.3-0.6 s.

## 2.2 Dialogue engine

```mermaid
stateDiagram-v2
    [*] --> PRECALL
    PRECALL --> OPENING: eligible
    PRECALL --> [*]: suppressed
    OPENING --> IDENTITY_VERIFIED: identity confirmed
    OPENING --> WRONG_PARTY: wrong shop
    IDENTITY_VERIFIED --> PURPOSE
    PURPOSE --> ORDER_CAPTURE: agrees to talk
    PURPOSE --> CALLBACK: busy
    ORDER_CAPTURE --> CLARIFY: unclear or ambiguous
    CLARIFY --> ORDER_CAPTURE: resolved
    ORDER_CAPTURE --> REPLENISH: line captured
    REPLENISH --> CROSS_SELL
    CROSS_SELL --> READ_BACK
    ORDER_CAPTURE --> READ_BACK: retailer done
    READ_BACK --> CONFIRM: read-back played
    CONFIRM --> ORDER_CAPTURE: change requested
    CONFIRM --> CLOSE: explicit yes, order created
    ORDER_CAPTURE --> NOT_INTERESTED: refusal
    NOT_INTERESTED --> CALLBACK: accepts callback
    NOT_INTERESTED --> CLOSE: declines callback
    CALLBACK --> CLOSE
    WRONG_PARTY --> CLOSE
    CLOSE --> [*]
```

**Interrupt flows**, allowed in every phase after the opening: complaint, request for a person, do-not-call, callback request, language switch, "are you a bot?", abuse, silence and a dropped call. After an interrupt the flow resumes where it was or exits (`COMPLAINT`, `HUMAN_ESCALATION`, `DNC`, `DROPPED`).

| Phase | Purpose | Tools allowed (besides interrupt tools) |
|---|---|---|
| PRECALL | Planner eligibility: do-not-call, hours, window, due-and-in-stock | none (code only) |
| OPENING | Regional greeting, AI disclosure (not interruptible), recording notice, identity question | `record_consent`, `verify_identity` |
| IDENTITY_VERIFIED, PURPOSE | Personalised reason for the call; "2 minute baat kar sakte hain?" | `get_retailer_context` |
| ORDER_CAPTURE, CLARIFY | Capture lines; ask targeted questions | `search_products`, `check_stock`, `get_alternatives`, `update_order_line`, `note_retailer_stock`, `get_last_order` |
| REPLENISH | Due SKUs from today's brands and categories not yet mentioned | as ORDER_CAPTURE |
| CROSS_SELL | One offer (a second only after a yes) | `check_stock`, `update_order_line` |
| READ_BACK, CONFIRM | Versioned read-back; explicit yes in its own turn | `get_order_summary`, `update_order_line`, `confirm_order`, `cancel_order` |
| CLOSE | Outcome and goodbye | `end_call` |

Interrupt tools (every phase after OPENING): `log_complaint`, `escalate_to_human`, `set_do_not_call`, `schedule_callback`, `set_language`, `record_market_insight`, `end_call`.

**Move policy.** Each turn, code picks one move (`greet_disclose`, `verify_identity`, `acknowledge`, `ask_stock_level`, `ask_quantity`, `clarify`, `ask_repeat`, `resolve_contradiction`, `recommend_replenishment`, `offer_alternative`, `offer_cross_sell`, `answer_question`, `handle_objection`, `handle_complaint`, `back_off`, `schedule_callback`, `escalate`, `switch_language`, `read_back`, `confirm`, `close`). The LLM phrases it in at most two short sentences and one question. Prompts per phase carry no business logic.

**Rules first, LLM last (D23).** Each turn runs, in order: the language policy; code-decided interrupts (do-not-call, abuse, a request for a person, "are you a robot?"); the answer to the agent's pending question; phase rules (complaint, busy, refusal, discount, competitor, stated stock, price, "bas"); and a deterministic order-line fast path (SKU resolver + quantity parser + cart). Only a turn none of these handle goes to the LLM, whose reply must pass the output rails. Every state-changing reply is a template filled with numbers from code. All six surprise scenarios and all 19 call scenarios pass offline with no LLM at all, which is also how the agent degrades if every provider fails.

**Framework boundary (D02).** `DialogueEngine` is plain Python with no Pipecat imports. One custom Pipecat `FrameProcessor` (`DialogueProcessor`) receives `TranscriptionFrame`s, calls the engine, and emits text for TTS. The text simulator and the tests call the same engine directly, so every scenario runs offline with a scripted LLM.

## 2.3 Tool contracts

Every tool takes Pydantic-validated arguments (SKU IDs, units and actions are enums) and returns `{ok, data, errors, say_hint}`. Errors are speakable, e.g. `{status: OUT_OF_STOCK, available: 0, alternatives: [...]}`.

| Tool | Key arguments | Returns or errors | Rule enforced |
|---|---|---|---|
| `verify_identity` | answer | verified, attempts | History stays hidden until verified (CS15) |
| `get_retailer_context` | - | ranked due SKUs, reason codes, stock | Only after identity verification |
| `search_products` | query | ranked candidates, ambiguity flag, pack, price, stock | Never resolves by price or SKU-ID order (D21) |
| `check_stock`, `get_alternatives` | sku_id | `available_now`; ordered alternatives or "no close alternative" | Mapped distributor only (I2, I2b) |
| `update_order_line` | sku_id, qty, unit_spoken, action (add, set, remove), source, utterance | updated cart, or `NEEDS_CLARIFICATION` (ambiguity set), `NOT_IN_UTTERANCE`, `OUT_OF_STOCK`, `SANITY_CONFIRM` | Re-resolves the SKU from the raw utterance; quantity and product words must come from the retailer (I1-I5, I8, I10) |
| `get_order_summary` | - | read-back text, version, totals; no version while a line needs clarification | I6 |
| `confirm_order` | version, utterance | order JSON, OMS acknowledgement | Matching version, explicit yes, idempotent (I6, D17) |
| `cancel_order` | reason | cancelled draft | Never sent to the OMS |
| `schedule_callback` | time_text, reason | resolved time, speakable confirmation | Code parses time against the demo clock and permitted hours |
| `get_last_order` | sku_id | transaction ID, date, quantity | Per SKU (D22); after identity only |
| `log_complaint` | type, sku_id, order_ref, expected_qty, reported_qty, description, severity | ticket | Grounded in the transaction ID |
| `note_retailer_stock` | sku_id, level, units, utterance | stock note | Updates the suggestion (FR-04) |
| `record_consent` | purpose, granted | consent record | Recording notice and purposes |
| `escalate_to_human` | reason, urgency | escalation packet | Packet built by code (section 2.11) |
| `set_do_not_call` | reason | DNC update | Effective immediately and in all later plans |
| `record_market_insight` | kind, details | insight | Competitor schemes: no counter-offer |
| `set_language` | code | language | Language policy (section 2.6) |
| `end_call` | outcome, summary | call log | Outcome enum (ORDER_PLACED, NO_ORDER, CALLBACK_SCHEDULED, ...) |

## 2.4 Guardrails

**Input rails.**
- **Understanding gate.** Every final transcript is classed `CLEAR`, `PARTIAL`, `UNCLEAR` or `CONTRADICTS` before any tool can change state. Signals:
  - an empty or very short transcript;
  - low language confidence;
  - mostly out-of-catalogue words;
  - an echo of the agent's own speech;
  - nothing parsing for the slot just asked about;
  - a weak SKU match;
  - a number from a homophone set (सात/साथ, बीस/बीज, pandrah/pachaas, fifteen/fifty);
  - a quantity far from history.
- **Prompt-injection and abuse detection.** Refused and logged.

**Execution rails.**
- **SKU re-resolution.** `update_order_line` re-runs the SKU resolver on the raw utterance and never trusts the LLM's product words. In the spike, models expanded product words and assumed pack sizes.
- **`NOT_IN_UTTERANCE`.** A quantity or product the retailer did not say is rejected.
- **Contradiction ledger.** A self-repair ("das... nahi, baarah") is not a contradiction: the last value wins. A new value with no change words is confirmed first ("Pehle 10 bole the. Total 15 kar doon, ya 15 aur?").
- **The order invariants:**

| Invariant | Rule | Enforced in |
|---|---|---|
| I1 | Positive integer in selling units, at least the MOQ (1) | order cart |
| I2, I2b | Quantity ≤ `available_now` at the mapped distributor (snapshot minus confirmed orders since, plus short-lived holds) | inventory, order cart |
| I3 | SKU uniquely resolved, else clarify | resolver, order cart |
| I4 | A unit with no conversion data (box, carton, case, peti, crate) → `NEEDS_CLARIFICATION` | quantity normaliser |
| I5 | A retailer-stated quantity above the sanity limit, or an order total above the order limit, is re-confirmed (D19) | order cart |
| I6 | Order only via `confirm_order` with the matching read-back version, no open clarifications, never a zero-line order, never a duplicate | order cart, OMS client |
| I7 | Prices only from the product master; no discounts, schemes, credit or delivery promises | pricing, output rail |
| I8 | An out-of-stock SKU never enters an order; unmet demand is logged as a `DemandGap` | order cart |
| I9 | "You regularly buy X" only when X is in the retailer's history | grounding rail |
| I10 | Self-repair: the last stated value wins; `set` and `add` are distinct | contradiction ledger |

**Output rails.**
- **Number grounding.** Every number in a reply must come from one of: a tool result in this call; the retailer's own words; a catalogue pack size; a fixed allow-list ("2 minute").
- **SKU-mention rail.** Every product named must come from one of: the cart; the recommender's candidates; a domain-tool result in this call; the retailer's request.
- **Action-claim rail.** A reply that claims a state change ("noted", "add kar diya") with no matching tool call is blocked and regenerated. Seen in the spike as case E51.
- **Phase-aware greeting rail.** No re-greeting mid-call.
- **Style limits.** At most about 25 words and one question per turn.

## 2.5 Order lifecycle and confirmation

Cart lines are `CONFIRMED_IN_CALL` (implicitly confirmed as captured: "Parachute 500 ml, 10 pieces, theek hai"), `PENDING` (a doubtful part awaiting an answer) or `NEEDS_CLARIFICATION`. `get_order_summary` issues a read-back version only when no line is pending or unclear. The read-back states every line with product, pack, quantity and unit, then the total, and asks for a clear yes or no. A "yes" in its own turn after the full read-back confirms; "haan... ruko, Saffola hata do" is a change, not a confirmation, and triggers a new read-back. `confirm_order` posts to the OMS with `Idempotency-Key` = call ID + version, so a repeated "haan, confirm" never creates a second order (D17). **No order** means no `CONFIRMED` record and no OMS call; an unconfirmed cart is kept as a draft (`NOT_PLACED` or `CANCELLED`).

## 2.6 Language and speech

- **Language policy (D14).**
  - The call starts in `Preferred_Language` and mirrors the retailer: Hinglish is answered in Hinglish.
  - An explicit request ("English mein baat kijiye") switches immediately.
  - Otherwise the agent switches on the first final transcript that is a full sentence in another language: language confidence ≥ 0.8 and at least 3 words that are not brand, SKU, number or unit words (scenario S1).
  - Single English words ("order confirm karo") never flip Hindi.
  - Detection sits behind a `LanguageDetector` interface. Voice uses Sarvam's fields; text mode and tests use a deterministic local detector, so one rule runs on both paths.
- **STT (D03).** `codemix` mode; auto language ID set explicitly; up to 50 brand keyterms; silence about 300 ms on WebRTC (500 ms on phone lines).
- **Turn-taking (D08).** Sarvam's server VAD ends the turn through `ExternalUserTurnStopStrategy`.
  - A code completeness check waits up to 0.7 s more when a transcript ends mid-item (a SKU with no quantity, or a trailing "aur").
  - A barge-in gate, built on `MinWordsUserTurnStartStrategy`, interrupts the agent only for at least 2 non-backchannel words, an always-interrupt word (nahi, ruko, wait, galat, illa, vaddu, beda, venda, nako, no), a number or a unit.
  - Backchannels (haan, ji, achha, theek hai, hmm, seri, avunu, houdu ...) never interrupt and never confirm while the agent speaks.
  - An echo guard drops interim text that matches the agent's own recent speech.
  - A local `SileroVADAnalyzer` is attached only because Pipecat's latency metrics need one; it never decides turns.
- **TTS (D06).** Indic text in native script with English product words in Latin script; a deterministic per-language normaliser for numbers, rupee amounts and units; a pronunciation lexicon for all 20 SKU names; sentence-level streaming; pre-rendered greeting, disclosure and closing lines. The voice is female, so Hindi verb forms use "rahi" (`{raha|rahi}` templates).
- **Assamese (D07).** Text mode runs fully in Assamese. In voice, the fixed Assamese lines are pre-rendered with Indic Parler-TTS. Live Assamese turns use Azure `as-IN` when a key is available; otherwise the agent offers Hindi or English after the opening and flags the call for review.

## 2.7 Recommendation engine and planner

Deterministic rules with reason codes (`docs/BUSINESS_LOGIC.md`):
- **Daily planner.** Per calling window, a 0-100 priority (urgency, value, opportunity, relationship, recency, minus a stock-block penalty), with do-not-call suppression and "why now" reasons.
- **Repeat list.** Due SKUs ranked by due ratio x line value.
- **One cross-sell.** Ranked by reason tier: history-backed first.
- **Out-of-stock alternatives.** Kept inside substitute groups.
- **Quantities.** Suggested quantities in exact arithmetic.

The reference implementation `scripts/business_logic_reference.py` (exists) writes `tests/fixtures/golden_business_logic.json` (exists), which the domain engine must reproduce.

## 2.8 Data layer, records and integration

- **Loading (D11).** The workbook is read once, validated into Pydantic models and stored in SQLite (WAL mode) behind a repository interface. Postgres or a distributor (DMS) API can replace it.
- **Derived features.** Computed from the as-of date 2026-11-20: due ratio, cover days, suggested quantity, cross-sell candidates, label-premise flags and `available_now`.
- **Clocks.** A separate demo clock drives call-time rules. The source file is never modified.
- **Runtime records:**
  - `CallLog` (turns, latencies, cost, outcome, moves);
  - `CallbackTask`, `ComplaintTicket`, `Escalation`;
  - `ClarificationEvent`;
  - `DNCUpdate`, `MarketInsight`, `DemandGap`;
  - `RecommendationEvent` (offered, accepted or declined);
  - `RetailerStockNote`, `ConsentRecord`, `CallAuditRecord`.
- **Order JSON** (schema in `docs/order.schema.json`, planned):
  - header: `schema_version`, `order_id`, `idempotency_key`, `call_id`, `retailer_id`, `retailer_name`, `distributor_id`, `created_at`, `data_as_of`, `currency`;
  - `lines[]`: `sku_id`, `brand`, `product_name`, `pack_size`, `selling_unit`, `quantity_units`, `unit_price_inr` (billing), `mrp_inr`, `line_value_inr`, `stock_checked_units`, `stock_snapshot_date`, `source`;
  - totals: `total_units`, `order_value_inr`;
  - status: `confirmation_status` and `confirmation` (utterance, turn, timestamp, read-back version);
  - context: `language`, `channel`, `agent_version`, `notes`, `review_flags`.
- **Mock OMS (FastAPI).**
  - `POST /oms/v1/orders` validates the schema, honours `Idempotency-Key`, echoes `order_id` and returns `oms_order_id` with `ACCEPTED`.
  - `GET /oms/v1/orders/{id}` returns a stored order.
  - Exports go to `outputs/`; curated samples are kept in `outputs/samples/`.

## 2.9 Latency budget

Targets, measured at the listener from the end of the retailer's speech to the agent's first substantive audio:

| Turn type | p50 target | p95 target |
|---|---|---|
| No tool call | ≤ 1.5 s | ≤ 2.5 s |
| With a tool call (a filler is spoken within 1.2 s if needed) | ≤ 2.5 s | ≤ 3.5 s |

| Stage | Budget | Evidence |
|---|---|---|
| End of turn (silence) and STT finalisation | 0.3-0.5 s | 300 ms silence setting; Sarvam P80 finalisation 177 ms (third-party) |
| Understanding gate, rails, domain tools | < 0.1 s | In-process Python and SQLite (target) |
| LLM | 0.3-0.6 s | p50 0.315 s, p95 0.58 s (`eval/spikes/results/llm_sarvam-105b-conversations.json`) |
| TTS first audio (streaming) | 0.3-0.6 s | To be measured in M5; REST took p50 5.8 s per whole line (`eval/spikes/results/speech_sarvam.json`), so streaming and sentence chunks are required |
| Transport | ~0.1 s | Local WebRTC |

Levers: stream every stage; synthesise sentence by sentence; prefetch the retailer's context, recommendations and stock at call start, injecting them only after identity is verified; pre-render fixed lines; speak `say_hint` instead of a second LLM pass. Pipecat's `UserBotLatencyObserver` and per-turn logs report p50 and p95 separately for tool and no-tool turns.

## 2.10 Failure modes and fallbacks

| Failure | Detection | Fallback | What the retailer hears | Record |
|---|---|---|---|---|
| STT stream drops | socket error or silence timeout | reconnect with backoff; REST transcription per turn | "Ek second... aawaaz phir se aayi" | latency and error log |
| LLM timeout or error | 2.5 s timeout, 5xx | one retry, then `gemini-3.1-flash-lite`, then a scripted reply | a safe template; a callback offer if repeated | `system_failure` escalation after the chain fails |
| TTS failure | error frame | HTTP TTS, then pre-rendered lines | same content, or a callback offer | error log |
| Domain tool error | exception or validation error | no hallucinated answer | apology and callback offer | `system_failure` escalation |
| Network or WebRTC drop | transport disconnect | cart kept as a draft (`NOT_PLACED`); a callback task | - | `DROPPED` outcome |
| OMS unavailable | POST error | retry with the same idempotency key; order kept as `CONFIRMED` locally | the order is confirmed (the retry is invisible) | outbox entry |
| Language the stack cannot serve well | language policy | offer Hindi or English (E36) | the offer, in the retailer's language | review flag |

## 2.11 Escalation and the human in the loop

**Triggers.** Escalation fires on any of the following (`docs/BUSINESS_LOGIC.md` section 8):
- an explicit request for a person (one request is enough);
- a complaint about a previous order;
- a commercial request repeated after one refusal;
- the understanding ladder exhausted (2 failed clarifications on a slot, or 3 unclear turns);
- a contradiction unresolved after 2 questions;
- abuse;
- an order for another shop;
- a legal, quality or safety claim;
- a tool or full-chain failure;
- a question the data cannot answer.

**What the agent does.** It says honestly what happens next, calls `escalate_to_human`, offers a callback booked for a human, and offers to continue today's order. It does not offer to continue after abuse, an identity doubt or a do-not-call request.

**The packet.** Code builds it, so it cannot contain invented facts:
- a 3-5 line summary from the call state;
- the last 6 turns and the audio reference;
- open questions;
- the callback or ticket link;
- a due time from `escalation.sla_hours`;
- a status of `OPEN → ASSIGNED → RESOLVED` or `CLOSED_NO_ACTION`.

**Review flags.** Low urgency: big orders, late-resolved lines, blocked replies, unsupported languages and repeated identity attempts.

**The reviewer.** In the ops console, the reviewer works an Escalations queue sorted by urgency and due time. A live SIP transfer to an escalation desk is a production roadmap item.

## 2.12 Observability and cost

**Per-turn logs** (structured JSON, no secrets):
- transcript, language and confidence;
- phase and move;
- tool calls and results;
- STT finalisation, LLM time-to-first-token, TTS time-to-first-audio and the listener-side total;
- tokens, characters and rupee cost.

**KPIs:** conversion, average order value, lines per order, cross-sell acceptance, latency and rupees per call. They are computed from `CallLog` and `RecommendationEvent`. The estimated cost is about Rs 6.1-6.3 per 3-minute call (`docs/MODEL_SELECTION.md` section 5).

## 2.13 Privacy, security and compliance

**In the prototype:**
- **Privacy by construction:** no history before identity is verified.
- **Wrong party:** with the wrong person, no order is taken and only a callback time is asked for.
- **Do-not-call:** honoured from the sheet (R001, R025, R082) and at runtime, in every language ("call mat karo").
- **Opening:** an AI disclosure that cannot be interrupted and a recording notice, both logged in a `ConsentRecord`.
- **Calling hours:** 09:00-21:00, inside the retailer's window or at a time it asked for.
- **Data minimisation:** the LLM context holds only what the phase needs, and phone numbers are masked.
- **Audit:** an append-only `CallAuditRecord` per call.
- **Secrets:** loaded from `.env`, never logged or committed.
- **Synthetic contacts only:** `TEST-xxxx` IDs, no real calls.
- **Hosting:** Sarvam processes speech and LLM requests in India (https://docs.sarvam.ai/api/pricing).

**For production (to be confirmed by counsel).** Under the TRAI Telecom Commercial Communications Customer Preference (Third Amendment) Regulations, 2026 (notified 18 September 2026):
- **AI calls are A2P calls.** A call started by an application without direct human dialling is an A2P call; the definition covers artificial-voice technologies.
- **Declaration first.** A sender must declare A2P use and its calling-line ranges to the operator in advance. Undeclared calls count as unsolicited.
- **Number series.** Promotional calls may use only the 140xx series.
- **Spam detection and penalties.** Operators run AI-based spam detection with escalating penalties.
- **Short-lived consent.** A relationship based on an inquiry lasts 7 days and must be written or digital.

Telecom consent is separate from consent under the Digital Personal Data Protection Rules, 2025. The production design therefore keeps the two apart and records both. Configuration placeholders: the CLI pool per call type, and an A2P declaration ID.

## 2.14 Module map (planned)

```
src/telecaller/
  config.py                     settings.yaml loader (thresholds, providers, voices, clocks)
  data/        loader, schemas, repository, audit
  domain/      catalog (resolver), quantity (normaliser), inventory, pricing, order (cart + invariants),
               recommender, planner, outcomes, escalation, callback_time
  dialogue/    phases, moves, tools, rails, grounding, understanding, persona, language, prompts/, engine
  speech/      normalizer (numbers, Rs, units → words), lexicon, endpointing
  providers/   llm/ stt/ tts/ (interfaces, Sarvam and Gemini implementations, offline mocks)
  channels/    text_cli, web_chat, voice_webrtc (DialogueProcessor), telephony_stub
  api/         oms_mock, console_api
  ui/          static ops console: planner, live call, records, escalations, KPIs
  observability/ logging, metrics, cost
eval/          spikes/ (exists), personas/, simulator, judge, audio_replay, run_eval
tests/         unit/, scenarios/, voice/, fixtures/ (golden fixture exists)
scripts/       audit_data.py (exists), business_logic_reference.py (exists), preflight, reset_demo_state, capacity_model
```

## 2.15 Decision table

| ID | Decision | Why | Alternatives rejected | Revisit if |
|---|---|---|---|---|
| D01 | Cascaded streaming STT → dialogue engine → TTS | Per-stage control and visibility; cascades are stronger on spoken tool use in Indic languages (VoiceAgentBench, arXiv 2510.07978); lets us pick Indian voices | Speech-to-speech models | A native-audio model beats the cascade on our Indic tool-use test |
| D02 | Pipecat 1.18 orchestration; engine outside the framework | Built-in Sarvam services, WebRTC, turn strategies, latency observers; offline tests share the engine | Pipecat Flows; LiveKit Agents; Vapi/Retell | A Pipecat defect blocks voice for over 2 hours |
| D03 | Sarvam `saaras:v4` realtime STT | All 10 languages; language ID 36/36; India-hosted | Soniox (no Odia/Assamese); local models | Entity accuracy on real audio < 85% |
| D04 | `sarvam-105b-conversations` as the LLM (initial default Gemini 3.6 Flash; decided by the project owner after measurement) | 23/25, p50 0.32 s, cheapest | Gemini 3.6 Flash (no credit; free tier 41 s); Flash-Lite (16/25, errors); reasoning mode (8/25) | Pass rate < 90% or p95 > 1.5 s |
| D05 | LLM fallback chain | Never an invented answer | Single provider | Paid Gemini available |
| D06 | Bulbul v3, `priya`, streaming, native script, lexicon | Provenance; one voice across languages | v4 Flash (persona gaps); voices without Indian training data | Listen tests fail |
| D07 | Assamese via Parler (fixed lines) and Azure (live) | Bulbul has no Assamese | Bengali voice for Assamese | Sarvam adds Assamese |
| D08 | Server VAD endpointing; barge-in gate; completeness wait | Covers all languages; no stacked-VAD delay | Smart Turn; fixed timeout | > 10% premature cut-offs in audio replay |
| D09 | Deterministic phase state machine | Phases cannot be skipped; testable | One free-form agent | - |
| D10 | Code rails around the LLM | Spike failure modes (false action claims, expanded product words, re-greeting) | Trusting tool arguments | - |
| D11 | SQLite behind a repository | Zero operations; swappable | Postgres; in-memory | Multi-instance deployment |
| D12 | Rules-based recommender with golden fixture; refinements (a)-(e) in `docs/BUSINESS_LOGIC.md` | Explainable; no co-purchase signal in the data | Collaborative filtering; LLM-chosen products | Real data with co-purchase signal |
| D13 | Browser WebRTC demo channel; telephony adapter stub (decided by the project owner) | No KYC; laptop-only | PSTN for the prototype | Pilot phase |
| D14 | Language policy with a detector interface | S1 must switch on the first full English sentence | Script-only detection | - |
| D15 | FastAPI + static console | One process; no build step | React SPA | - |
| D16 | Project `.venv` (decided by the project owner) | Reproducible: `python3 -m venv .venv` | Conda | - |
| D17 | Versioned read-back; idempotent OMS | No unconfirmed or duplicate orders | Confirm on any "yes" | - |
| D18 | Deterministic pass/fail + cross-family LLM judge | Reproducible; no self-preference | Same-family judge | Judge agreement < 80% |
| D19 | Sanity limits calibrated to per-SKU history | 3 x typical order value fired on normal orders for 8-30 retailers | 3 x typical order value | A mishearing slips through |
| D20 | Exact arithmetic | Float maths mis-rounds 5 suggestions and 1 due flag | Floats with tolerance | - |
| D21 | SKU resolver rules (families, units, "Advansed") | Spoken names collide; units differ by SKU | Clarify everything; trust history | Over-asking > 1 per call |
| D22 | History per SKU with its date; no quantity carry-over to another pack | Orders in the data are per SKU | "The last order" as one basket | - |
| D23 | Rules first, LLM last: deterministic intents and an order-line fast path before any LLM call; templates for every state-changing reply | Compliance never depends on the model; no LLM latency on common turns; all scenarios pass offline with no LLM | LLM tool calling on every turn | Rules miss > 10% of real utterances in audio replay |

ADRs with the full context for each row are kept in `docs/adr/` as the implementation proceeds.
