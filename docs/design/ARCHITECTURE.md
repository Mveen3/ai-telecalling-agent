# Architecture

An AI voice agent that phones General Trade (kirana) retailers in their own language, discloses that it is an AI, verifies who it is speaking to, recommends Marico products from the retailer's own purchase history, checks stock at the retailer's mapped distributor, and captures a read-back-confirmed order as structured JSON for an order-management system (OMS). It also handles complaints, callbacks, do-not-call requests and escalation to a human.

Status: implemented 2026-12-08; revised 2026-12-09: Gemini became the main LLM with Sarvam as a hedged fallback (D24), the voices became Bulbul v4 Flash personas (D25), and the demo is hosted on Google Cloud Run with a browser "ring" and voice over WebSocket (D26, section 2.16; deployment: `docs/operations/DEPLOYMENT.md`); Gemini became the backup for Sarvam speech during a call (D27), and silence, dropped calls and calls started by hand got their own rules (D28); revised 2026-12-10: an LLM check for ambiguous opt-outs, questions answered from the database, a per-call context pack and an advisory pre-call brief (D29), callbacks at the hour the retailer asks for (D30), a text-message channel on the same engine (D31, `docs/design/MESSAGING.md`), do-not-call decisions by console users, native lines for all 11 languages, and barge-in on partial transcripts (D08 update). Parts of the design that are not built yet are marked "designed, not built" where they appear; section 2.14 lists them. Provider measurements: `docs/design/MODEL_SELECTION.md`. Rules and worked examples: `docs/design/BUSINESS_LOGIC.md`. Scenario handling: `docs/design/EDGE_CASES.md`.

# Part 1: Summary

## 1.1 Stack

| Component | Choice | Why (one line) | Fallback | Decision |
|---|---|---|---|---|
| Voice interface | Hosted demo: the Marico console rings a retailer's phone browser; audio over a secure WebSocket (Pipecat `FastAPIWebsocketTransport`). Locally also a WebRTC call. Text messages (proactive outreach, replies at any hour) and a command-line text simulator run on the same engine | A real outbound-call experience with no telecom KYC; Cloud Run has no inbound UDP for WebRTC | The console's **Text messages** view; the command-line text simulator. A telephony adapter for a CPaaS media stream and an SMS or WhatsApp adapter are designed but not built | D13, D26, D31 |
| Speech-to-text | Sarvam `saaras:v4` realtime (`SarvamRealtimeSTTService`), `codemix` mode, automatic language ID, server VAD endpointing (300 ms of silence on WebRTC, 450 ms on the hosted call), `stream_type` fast (partial transcripts about every 0.5 s, for barge-in); brand keyterms off by default (`STT_KEYTERMS`, section 2.6) | Language ID 36/36 in our test, including 8 kHz audio with noise; all 10 dataset languages; India-hosted | Gemini `gemini-3.1-flash-lite`, one request per utterance, takes over on Sarvam's first connection, server, quota or key error and keeps the rest of the call (D27); without a Gemini key, an unheard retailer gets the silence ladder (D28) | D03, D08, D27 |
| Text-to-speech | Sarvam Bulbul v4 Flash personas chosen by the project owner: Sanchita (`sanchita_en_market`, female, default) or Aditya (`aditya_hi_conversational`, male), per call; one persona for every language of a call; Gemini TTS for Assamese | Owner's choice; 4x faster than v3 in our audition (p50 1.3 s per whole line); Sarvam's `as-IN` is beta-gated | Gemini TTS repeats the line and speaks the rest of the call when Sarvam TTS reports an error or plays no audio within 4 s (D27); Assamese without a Gemini key: the Bengali voice plus a review flag | D25, D27 |
| LLM | `gemini-3.6-flash`, thinking `minimal` (Gemini decided by the project owner; model chosen by measurement: 22/25, p50 0.81 s, p95 0.90 s); through the Gemini API locally and on Cloud Run (faster and more accurate than Vertex AI in the 2026-12-10 test; Vertex refused `gemini-3.6-flash` for the project); only for open-ended turns and a structured check of ambiguous opt-outs (rules decide everything else). Once per call, `gemini-3.1-pro-preview` writes an advisory pre-call brief in the background (D29) | Stronger reasoning; one cloud; the key stays in Secret Manager; the slow, strong model never sits in a live turn | Hedged: `sarvam-105b-conversations` (20/25, p50 0.29 s in the same session; 23/25 on 2026-12-08) starts in parallel if Gemini is silent after 1.2 s; then a scripted safe reply with a callback offer | D24 |
| Conversation logic | A deterministic phase state machine with per-phase prompts and tool whitelists, wrapped by code rails | The LLM phrases; code decides what happens and what is true | - | D09, D10 |
| Recommendation engine | Explainable rules with reason codes (repeat list, one cross-sell, out-of-stock alternatives), frozen as a golden fixture | The data has no co-purchase signal; every suggestion must be explainable | - | D12 |
| Data integration | Excel → validated Pydantic models → SQLite (WAL) repository; stock holds and the order insert each check stock in the same transaction that writes; a confirmed order is handed to an in-process OMS (meaning checks, idempotency key, acknowledgement), the same code behind the mock `POST /oms/v1/orders` | Swappable for Postgres or a distributor API; no duplicate, unconfirmed or oversold orders | - | D11, D17 |
| Hosting | One Cloud Run service (asia-south1, one instance, at most 3 concurrent calls): landing, Marico console (passcode), retailer phone app, live WebSockets, console API, mock OMS; keys in Secret Manager. Every call starts from a click in the console; nothing dials automatically | Public HTTPS URL, WebSockets, nothing to operate | Local run (`uvicorn telecaller.web.main:app`) | D26 |

## 1.2 Runtime at a glance

```mermaid
flowchart LR
    TXT["Text simulator (command line)"] --> ENG
    MSGS["Text messages: phone Messages screen, console thread, outreach every 30 min"] --> MSVC["MessagingService: one engine session per thread"]
    MSVC --> ENG
    BRIEF["Pre-call brief: gemini-3.1-pro-preview, once per call, validated by code"] -.-> ENG
    PHONE["Retailer phone browser (rings, then answers)"] --> TR["Voice WebSocket (FastAPIWebsocketTransport)"]
    WEB["Local browser call (WebRTC)"] --> TR
    TEL["Telephony adapter (not built)"] -.-> TR
    TR --> VAD["Local Silero VAD (latency timing only)"]
    VAD --> STT["Sarvam saaras:v4 STT (server VAD ends the turn)"]
    STT --> GATE["DialogueProcessor: echo guard, barge-in on partials, uninterruptible opening"]
    GATE --> ENG["Dialogue engine: rules first; Gemini (hedged by Sarvam) for open turns"]
    ENG <--> DOM["Domain tools: resolver, stock, pricing, cart, recommender"]
    ENG --> TTS["Bulbul v4 Flash persona (Gemini TTS for Assamese); numbers sent as digits"]
    TTS --> TR
    ENG --> BUS["Event bus"]
    BUS --> CON["Marico console (live call view over WebSocket)"]
    DOM --> DB[("SQLite store: records, stock holds, orders")]
    DOM --> OMS["OMS hand-off (in process; also POST /oms/v1/orders)"]
    GATE --> MET["Turn and latency logs"]
```

## 1.3 Design principles

1. **The LLM talks, the code decides.** Prices, stock, quantities, order state, policy and records live in deterministic, unit-tested Python. Every number the agent speaks comes from a tool result; the read-back is rendered from order state.
2. **Privacy by construction.** Purchase history enters the LLM context only after identity is verified (CS15).
3. **Explicit, versioned confirmation.** An order is created only by `confirm_order(version)` after a read-back of that exact version and a clear "yes" in its own turn; any change invalidates the read-back (CS04, CS17).
4. **Deterministic recommendations.** Code ranks; the LLM phrases one candidate at a time with its reason code. An output rail blocks any product the code did not surface.
5. **Graceful degradation.** Every external dependency has a fallback; a failure produces an apology and a callback offer, never an invented answer.
6. **One brain, many channels.** The hosted phone call, text messages, the local browser call, the command-line text simulator and a future telephony or WhatsApp adapter share one dialogue engine.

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
    S->>P: final transcript, language
    P->>P: echo guard, barge-in gate, opening guard
    P->>E: handle_turn
    E->>E: understanding gate and contradiction ledger
    alt UNCLEAR or CONTRADICTS
        E-->>P: repair question from a template
    else a rule or the order-line fast path applies (D23)
        E->>T: resolver, quantity parser, stock, cart
        T-->>E: result
        E-->>P: template filled by code
    else open-ended turn
        E->>L: phase prompt, tool whitelist, call state
        L-->>E: tool call, e.g. update_order_line
        E->>T: validate, re-resolve SKU, check stock
        Note over E,T: tools run in-process (engine time 0.008 s per turn in the voice smoke test)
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
    ORDER_CAPTURE --> READ_BACK: retailer done, after at most one more suggestion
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

**Interrupt flows**, allowed in every phase after the opening: complaint, request for a person, do-not-call, callback request, language switch, "are you a bot?", abuse, silence and a dropped call. An opt-out is also honoured during the opening (C-1). After an interrupt the flow resumes where it was or exits (`COMPLAINT`, `HUMAN_ESCALATION`, `DNC`, `DROPPED`, `NO_RESPONSE`). Silence gets two re-prompts, then an automatic retry and a polite close; a drop after identity books a retry whose call offers the unconfirmed order back (D28).

| Phase | Purpose | Tools allowed (besides interrupt tools) |
|---|---|---|
| PRECALL | Planner eligibility: do-not-call, hours, window, due-and-in-stock. A call or message started by hand (console ring, console message, or the command-line text simulator) is refused for do-not-call or outside 09:00-21:00; outside the retailer's window, or within 2 days of a completed call, it needs an operator override that is recorded on the call log (D28) | none (code only) |
| OPENING | Regional greeting, AI disclosure, recording notice, identity question; in voice the whole opening cannot be interrupted, except by an opt-out, and speech heard during it never confirms identity | `record_consent`, `verify_identity` |
| IDENTITY_VERIFIED, PURPOSE | Personalised reason for the call; "2 minute baat kar sakte hain?". A go-ahead ("haan", "boliye", "bataiye", "wahi bhej do") gets the proactive offer of the most-due SKU with its suggested quantity ("Livon Serum 50 ml ke 11 bhej doon?"); a brand remark ("Parachute ka stock kam hai") gets the last quantities of that brand's packs bought on one date | `get_retailer_context` |
| ORDER_CAPTURE, CLARIFY | Capture lines; ask targeted questions | `search_products`, `check_stock`, `get_alternatives`, `update_order_line`, `note_retailer_stock`, `get_last_order` |
| REPLENISH | Due SKUs from today's brands and categories not yet mentioned | as ORDER_CAPTURE |
| CROSS_SELL | One offer (a second only after a yes) | `check_stock`, `update_order_line` |
| READ_BACK, CONFIRM | Versioned read-back; a clear yes in its own turn (a question, deferral, contrast or hold is answered or re-asked, never confirmed; a deferral books a `confirm_later` callback) | `get_order_summary`, `update_order_line`, `confirm_order`, `cancel_order` |
| CLOSE | Outcome and goodbye | `end_call` |

Interrupt tools (every phase after OPENING): `log_complaint`, `escalate_to_human`, `set_do_not_call`, `schedule_callback`, `set_language`, `record_market_insight`, `end_call`.

**Move policy.** Each turn, code picks one move (`greet_disclose`, `verify_identity`, `acknowledge`, `ask_stock_level`, `ask_quantity`, `clarify`, `ask_repeat`, `resolve_contradiction`, `recommend_replenishment`, `offer_alternative`, `offer_cross_sell`, `answer_question`, `handle_objection`, `handle_complaint`, `back_off`, `schedule_callback`, `escalate`, `switch_language`, `read_back`, `confirm`, `close`). The LLM phrases it in at most two short sentences and one question. Prompts per phase carry no business logic.

**Rules first, LLM last (D23).** Each turn runs, in order: the language policy; code-decided interrupts (do-not-call, abuse, a request for a person, "are you a robot?"); the answer to the agent's pending question; phase rules (complaint, busy, refusal, discount, competitor, order summary, another shop, delivery, price objection, stated stock, price, "bas"); and a deterministic order-line fast path (SKU resolver + quantity parser + cart) that also splits a multi-item turn into lines, removes a named line, and keeps a shelf count ("10 pade hain") or a past quantity ("pichhli baar 20 liye the") out of the order. Only a turn none of these handle goes to the LLM, whose reply must pass the output rails. Every state-changing reply is a template filled with numbers from code. All six surprise scenarios and all 19 call scenarios pass offline with no LLM at all, which is also how the agent degrades if every provider fails.

**Understanding and context (D29, ADR 0023).** Data questions (why this quantity or product, the catalogue, the last orders) are answered by code before the pending question, and never change the cart. An ambiguous opt-out ("call mat karo") goes to a structured LLM check that returns `{"acts", "confidence"}` and is validated by code. Without an LLM, or below `llm.adjudication_min_confidence`, the agent asks a two-option question instead. A "not now" with a time always books a callback. The LLM's system prompt carries a per-call context pack ("Facts (JSON)": history only after identity, due SKUs, candidates with reasons, the in-stock catalogue, open callbacks and complaints), and the grounding rail allows exactly what that pack showed. The strongest model (`gemini-3.1-pro-preview`) writes an advisory pre-call brief once per call while the phone rings. Live turns stay on Flash for latency. The brief's lead product must be one of the code's candidates, and it is shown on the console.

**One suggestion per call, right after the first captured line (since 2026-12-10).** The reply that acknowledges the retailer's first line also carries the call's single suggestion: the cross-sell (D12 reason tiers) when a candidate exists, otherwise the top due replenishment item that was not already offered in the purpose offer. A "no" (or "bas") goes straight to the read-back and the declined SKU never enters the order later through a bare number or the context SKU. While the suggestion is open, a number with change words ("15 kar do", "make it twenty", "5 aur") changes the retailer's own line, not the suggestion; a plain counter ("5 bhej do") answers the suggestion. No suggestion follows a complaint or a refusal, and a later "bas" earns none. Reason: a suggestion after the retailer has said they are done reads as pushy (the offline judge flagged it in 3 of 10 sample calls), and riding on the first line costs no extra turn. Rules: `docs/design/BUSINESS_LOGIC.md` section 7.

**Framework boundary (D02).** `DialogueEngine` is plain Python with no Pipecat imports. One custom Pipecat `FrameProcessor` (`DialogueProcessor`) receives `TranscriptionFrame`s, calls the engine, and emits text for TTS. The text-message channel (`messaging/service.py`, channel `text_msg`), the command-line text simulator and the tests call the same engine directly, so every scenario runs offline with a scripted LLM. On text, the opening skips the identity question (a thread belongs to the shop's registered number) and has no silence ladder or voice words; everything else, including the read-back and STOP, is the same (`docs/design/MESSAGING.md`, ADR 0025).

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

Cart lines are `CONFIRMED_IN_CALL` (implicitly confirmed as captured: "Parachute 500 ml, 10 pieces, theek hai"), `PENDING` (a doubtful part awaiting an answer) or `NEEDS_CLARIFICATION`. `get_order_summary` issues a read-back version only when no line is pending or unclear. The read-back states every line with product, pack, quantity and unit, then the total, and asks for a clear yes or no. A "yes" in its own turn after the full read-back confirms; "haan... ruko, Saffola hata do" is a change, not a confirmation, and triggers a new read-back. On that yes, the cart re-checks every line against the stock available at the mapped distributor in the same transaction that stores the order (section 2.8). If another call took units after the read-back, nothing is stored: the cart returns `STOCK_CHANGED` with the short lines, the read-back is invalidated, and the agent reads the changed lines back for a fresh yes. A stored order is handed to the in-process OMS (`submit_order` in `domain/oms.py`) under the idempotency key call ID + read-back version, so a repeated "haan, confirm" never creates a second order or a second acknowledgement (D17). **No order** means no `CONFIRMED` record and no OMS hand-off; an unconfirmed cart is kept as a draft (`NOT_PLACED` or `CANCELLED`).

## 2.6 Language and speech

- **Language policy (D14).**
  - The call starts in `Preferred_Language` and mirrors the retailer: Hinglish is answered in Hinglish.
  - An explicit request ("English mein baat kijiye") switches immediately.
  - Otherwise the agent switches on the first final transcript that is a full sentence in another language: language confidence ≥ 0.8 and at least 3 words that are not brand, SKU, number or unit words (scenario S1).
  - A short romanised turn with no Hindi word that is plainly English ("I want 5 Parachute 200 ml", "Send ten Livon serum fifty ml") also switches at once; other short English turns switch on the second in a row. Hinglish full of loanwords ("order send kar do") and two-word phrases such as "That's all" never switch on their own.
  - Most Sarvam finals carry a language code but no confidence (30 of 37 turns in our logged calls). Then the local detector decides from the text (`language.resolve_detection`): it agrees with the code, or the text's script decides across script families, or the turn is undecided. A code outside the 11 supported languages (`sd-IN`, `pa-IN`) never switches the call.
  - Single English words ("order confirm karo") never flip Hindi.
  - Detection sits behind a `LanguageDetector` interface. Voice uses Sarvam's fields; text mode and tests use a deterministic local detector, so one rule runs on both paths.
- **STT (D03).** `codemix` mode; auto language ID set explicitly (Pipecat's default is `en-IN`); `should_interrupt=False`, because barge-in is decided by the gate below.
  - **Brand keyterms are off by default** (since 2026-12-09). `STT_KEYTERMS` selects `none` (default), `brands` (6 brand names) or `full` (21 brand and product phrases); Sarvam fixes the list when the socket opens. Evidence: in a live run with the full 21-phrase list, Sarvam returned a slice of the hint list as the transcript; runs without hints transcribed "Livon serum 100 ml के 12 piece भेज दीजिए।" correctly. Brand near-misses ("Safola", "Libon") are repaired by the phonetic SKU resolver (D21) instead.
  - **End-of-turn silence (server VAD).** 300 ms on the local WebRTC call (`endpointing.silence_ms_webrtc`), **450 ms on the hosted phone call over WebSocket** (`endpointing.silence_ms_ws`), and 500 ms set aside for a future phone-line adapter (`silence_ms_phone`). Evidence for 450 ms: at 300 ms, Sarvam split "Haan ji, boliye" at the comma into two turns; the second fragment arrived after the reply had started.
- **Turn-taking (D08), implemented in `channels/dialogue_processor.py`.** Sarvam's server VAD ends the turn, and each final transcript becomes one engine turn after three gates:
  - **Echo guard.** A transcript is dropped as the agent's own voice when it began while the agent was speaking or within 1 s after, has at least 3 words, is at most 10 characters longer than the agent's line, has at least 80% of its words in one of the agent's last two lines, and scores at least 85 on RapidFuzz `partial_ratio` against that line. Short answers ("haan", "nahi ji") are never treated as echo.
  - **Uninterruptible opening.** Speech heard while the opening plays (greeting, AI disclosure, recording notice, how to opt out, identity question) is dropped, so a "hello?" on picking up neither cuts the disclosure nor confirms identity. The exception is an opt-out ("call mat karna"): it stops the opening and is honoured at once; a possible opt-out is confirmed first (C-1).
  - **No-response timer (D28).** After `endpointing.no_response_s` (7 s) of silence following the agent's line, the engine re-prompts ("Hello? Can you hear me?" with the pending question), twice; the third silence books a retry and closes the call (`NO_RESPONSE`). The timer pauses while either side speaks and while a turn is processed; any sign of speech (local VAD, Sarvam's server VAD, a partial or a final) restarts the count, so it never re-prompts a retailer who is still talking.
  - **Barge-in gate.** While the agent speaks, backchannels and short replies ("haan", "hmm", "boliye", "theek hai", "seri", "avunu", "houdu" ...) neither interrupt nor confirm. Barge-in needs 2 words that are not backchannels, an always-interrupt word (nahi, ruko, rukiye, suniye, wait, stop, galat, illa, vaddu, beda, venda, nako, no) or a digit. Since 2026-12-10 partial transcripts decide it (`should_barge_in_early`): the agent stops on the first partial with a stop word or a digit, or with 2 content words (1 once the retailer has spoken for 1.2 s); words of the line now playing, backchannels and the English of translated acknowledgements do not count. Sarvam STT runs with `stream_type` fast (partials about every 0.5 s; `STT_STREAM_TYPE=balanced` reverts), which halved the wait for the first words. Live: the agent stopped 0.61 s after the retailer started speaking on a local server and 0.55 s on Cloud Run (2.06-2.28 s with the earlier 3-word rule). The phone also lowers the agent's volume about 0.2 s after the retailer talks over it (`TalkOverDetector` in `ui/assets/audio.js`); then it receives `{"type":"interrupt"}` and drops its queued audio. Final transcripts keep the earlier gate as a backstop (ADR 0007, 2026-12-10 update).
  - The engine's history keeps the full text of an interrupted reply; trimming it to the audio actually played is not implemented.
  - A code completeness wait (up to 0.7 s when a transcript ends mid-item) is configured (`endpointing.completeness_wait_s`) but not wired into the pipeline.
  - A local `SileroVADAnalyzer` is attached only because Pipecat's latency metrics need one; it never decides turns.
- **TTS (D06, revised by D25).** Indic text in native script with English product words in Latin script; quantities and prices are written as digits and units are translated per language (`templates.unit_word`, `phrasebook.UNIT_WORDS`); Sarvam's own text processing speaks the digits. The project has no number normaliser or pronunciation lexicon of its own (both were designed, not built); a listen test of a spoken read-back in each language is pending.
- **Spoken lines in 11 languages.** Hindi, English and Tamil are written by hand in `dialogue/templates.py`. Every line for Telugu, Kannada, Malayalam, Marathi, Gujarati, Bengali, Odia and Assamese lives in `dialogue/phrasebook.py` (1,130 lines, 140-142 per language). `scripts/build_phrasebook.py` drafted them with `gemini-3.1-pro-preview` from the English meaning and the Hindi register, then checked each in code (the same placeholders as the English line, well-formed gender markers, the target script, ASCII digits, length) and re-asked for failures; 47 lines were corrected by hand (`phrasebook.REVIEWED`). `tests/unit/test_phrasebook.py` checks that every key has a native line in all eight languages. A native-speaker listen test of these eight languages is still pending. Pipecat streams the reply sentence by sentence over Sarvam's streaming TTS. Fixed lines are not pre-rendered: the hosted end-to-end test measured the opening's audio 0.72 s after the phone answered (section 2.9). Since 2026-12-09 the voice is a Bulbul v4 Flash persona chosen per call (D25): its name and grammatical gender flow into every template through `⟪feminine|masculine⟫` markers (Hindi "बोल ⟪रही|रहा⟫ हूँ"), so a male voice never speaks a feminine verb. One persona speaks every language of a call.
- **Assamese (D07, revised by D25).** Text mode runs fully in Assamese. In voice, Sarvam's `as-IN` is beta-gated (HTTP 400 on 2026-12-09), so Assamese turns switch the pipeline to Gemini TTS (`gemini-3.8-flash-lite-tts`) and back. Without a Gemini key, the Bengali Bulbul voice reads the Assamese text and the call gets the review flag `tts_fallback:as-IN->bn-IN`. Calls spoken by Gemini TTS are not flagged automatically; a native-speaker listen test of the Assamese audio is a pending action.

## 2.7 Recommendation engine and planner

Deterministic rules with reason codes (`docs/design/BUSINESS_LOGIC.md`):
- **Daily planner.** Per calling window, a 0-100 priority (urgency, value, opportunity, relationship, recency, minus a stock-block penalty), with do-not-call suppression and "why now" reasons.
  - **Call history.** The plan reads the `CallLog` and `CallbackTask` records at the demo clock. A retailer with a completed call in the last 2 days (`business.min_days_between_calls`), so any retailer already reached on the demo day, is suppressed (`RECENTLY_CALLED`) unless an agent callback is due. A due agent callback (a time the retailer asked for, or a retry after a dropped or silent call) or an open complaint follow-up is itself a reason to call. Calls that never reached the retailer (`DROPPED`, `NO_RESPONSE`) do not count as completed.
  - **Who dials.** The console shows the ranked plan and the callback tasks; nothing dials them. Every call is started by a person (a click in the console; locally also the command-line text simulator or the WebRTC page); text messages also go out from the outreach rounds (D31). Calls and messages from the console and the text simulator pass the planner's rules as a pre-call check: do-not-call and calling hours block; the preferred window and a recent call warn, and the operator may override a warning (D28). A dialer and scheduler are roadmap items (`docs/business/ROADMAP.md` section 2).
- **Repeat list.** Due SKUs ranked by due ratio x line value.
- **One cross-sell.** Ranked by reason tier: history-backed first. After the retailer says they are done ("bas"), at most one more suggestion in total (section 2.2).
- **Out-of-stock alternatives.** Kept inside substitute groups.
- **Quantities.** Suggested quantities in exact arithmetic.

The reference implementation `scripts/business_logic_reference.py` (exists) writes `tests/fixtures/golden_business_logic.json` (exists), which the domain engine must reproduce.

## 2.8 Data layer, records and integration

- **Loading (D11).** The workbook is read once, validated into Pydantic models and stored in SQLite (WAL mode) behind a repository interface. Postgres or a distributor (DMS) API can replace it. On Cloud Run the database sits in the instance's `/tmp` and is re-seeded from the workbook at every start (`docs/operations/DEPLOYMENT.md` section 7).
- **Stock (invariants I2, I2b).** `available_now` = the snapshot at the retailer's mapped distributor, minus quantities in confirmed orders, minus unexpired holds of other calls.
  - Each cart line holds its units for the live call. The repository's `try_hold` measures `available_now` and writes the hold in one `BEGIN IMMEDIATE` transaction, so two calls cannot both take the last units; a refused change leaves the earlier hold as it was.
  - A hold expires after 900 s (`business.stock_hold_ttl_seconds`), so a dropped call cannot lock stock, and it is released when the call ends or its order is stored.
  - At confirmation, `place_order` compares every line with `available_now` in the transaction that inserts the order, and releases the call's holds in that same transaction. A short line stores nothing and the cart returns `STOCK_CHANGED` (section 2.5).
- **Derived features.** Computed from the as-of date 2026-11-20: due ratio, cover days, suggested quantity, cross-sell candidates and label-premise flags. `available_now` (above) is measured at call time from the stock ledger.
- **Clocks.** A separate demo clock drives call-time rules. The source file is never modified.
- **Runtime records:**
  - `CallLog` (turns, latencies, outcome, moves; its `cost_inr` field is not filled yet);
  - `OMSAck` (the OMS acknowledgement of a confirmed order);
  - `CallbackTask`, `ComplaintTicket`, `Escalation`;
  - `ClarificationEvent`;
  - `DNCUpdate`, `MarketInsight`, `DemandGap`;
  - `RecommendationEvent` (offered, accepted or declined);
  - `RetailerStockNote`, `ConsentRecord`, `CallAuditRecord`.
- **Order JSON** (schema in `docs/order.schema.json`, generated from the Pydantic `Order` model by `scripts/export_order_schema.py`):
  - header: `schema_version`, `order_id`, `idempotency_key`, `call_id`, `retailer_id`, `retailer_name`, `distributor_id`, `created_at`, `data_as_of`, `currency`;
  - `lines[]`: `sku_id`, `brand`, `product_name`, `pack_size`, `selling_unit`, `quantity_units`, `unit_price_inr` (billing), `mrp_inr`, `line_value_inr`, `stock_checked_units`, `stock_snapshot_date`, `source`;
  - totals: `total_units`, `order_value_inr`;
  - status: `confirmation_status` and `confirmation` (utterance, turn, timestamp, read-back version);
  - context: `language`, `channel`, `agent_version`, `notes`, `review_flags`.
- **OMS hand-off (`domain/oms.py`).** The cart stores a confirmed order, then hands it to `submit_order` in the same process. One function serves both producers of orders, so the rules cannot drift apart:
  - **Meaning, not just shape:** `CONFIRMED` with a read-back confirmation; a known retailer, its mapped distributor and known SKUs; prices and product facts from the product master; line values and totals that add up; each SKU at most once.
  - **Idempotent per key:** the first hand-off records an `OMSAck` (`oms_order_id`, `ACCEPTED`, receipt time); the same key and body later return that same acknowledgement, marked `duplicate`.
  - **A failed hand-off** keeps the confirmed order (the retailer has already heard it is placed) and adds the review flag `oms_submit_failed` to the call, so a person can re-submit it.
- **Mock OMS routes (FastAPI, behind the Marico sign-in when a passcode is set).**
  - `POST /oms/v1/orders` calls the same `submit_order`. It answers 201 with the acknowledgement; 422 for a semantic error or an `Idempotency-Key` header that differs from the body's key; 409 for a reused key with a different body, a reused `order_id`, or a new order above `available_now` at the mapped distributor (checked in the transaction that stores it).
  - `GET /oms/v1/orders/{id}` returns a stored order.
  - Exports go to `outputs/`; curated samples are kept in `outputs/samples/`.

## 2.9 Latency budget

Targets, measured at the listener from the end of the retailer's speech to the agent's first substantive audio:

| Turn type | p50 target | p95 target |
|---|---|---|
| No tool call | ≤ 1.5 s | ≤ 2.5 s |
| With a tool call | ≤ 2.5 s | ≤ 3.5 s |

A stock-check filler line exists in the templates but is not used: domain tools run in-process (engine time 0.008 s per turn below), and the LLM's tail is capped by the 1.2 s hedge.

| Stage | Budget | Measured (2026-12-09) | Evidence |
|---|---|---|---|
| End of turn (silence) and STT finalisation | 0.3-0.5 s | STT 0.51 s per turn in the voice smoke test (300 ms silence setting at the time; the hosted call now waits 450 ms) | `scripts/voice_ws_smoke.py`; Sarvam P80 finalisation 177 ms (third-party) |
| Understanding gate, rails, domain tools | < 0.1 s | 0.008 s per turn (engine time) | `scripts/voice_ws_smoke.py` |
| LLM (open-ended turns only) | 0.3-1.8 s | `gemini-3.6-flash` p50 0.81 s, p95 0.90 s; `sarvam-105b-conversations` p50 0.29 s (25 cases each, Gemini API from the development laptop) | `eval/spikes/results/llm_paid-gemini-3.6-flash-minimal.json`; hedge to Sarvam at 1.2 s |
| TTS first audio (streaming) | 0.25-0.6 s | First agent audio 0.29 s after the phone connected | `scripts/voice_ws_smoke.py`; vendor figure under 250 ms; REST audition p50 1.3 s per whole 10 s line (v3: 5.8 s), `outputs/voice/auditions/report.json` |
| Transport | ~0.05-0.15 s | Not measured separately (both tests ran against a local server) | WebSocket to Cloud Run in Mumbai over 4G or Wi-Fi; local WebRTC |

**Measured end to end (2026-12-09 and 2026-12-10, local server, real Sarvam and Gemini).**
- **Hosted flow** (`scripts/e2e_live_demo.py`, scripted phone and console; 13/13 checks pass): the opening's audio started 0.72 s after the phone answered. Turn 1, "Haan ji, boliye.", got the purpose line 0.59 s after the end of speech (to the first reply audio). Turn 2, "Livon serum 100 mL के 12 piece भेज दीजिए।", got "Livon Serum 100 ml, 12 पीस, ठीक है। और कुछ?" with P012 x 12 in the cart, 0.72 s after the end of speech. These figures include the 450 ms end-of-turn silence. Both replies are code templates, so neither turn includes an LLM call. A later run (15/15 checks, with a barge-in step added) measured the opening's audio 0.84 s after the answer and the two replies 0.92 s and 0.96 s after the end of speech; the barge-in stopped the agent 2.28 s after the retailer started speaking over it. The latest run (2026-12-10, 15/15, after the call-flow changes) measured the opening's audio 0.58 s after the answer, the replies 0.65 s and 0.72 s after the end of speech (turn 2 now carries the single suggestion), and the barge-in stop 2.06 s after the retailer started. After barge-in moved to partial transcripts (section 2.6), two more runs (15/15 each) measured the barge-in stop **0.61 s** after the retailer started speaking, and first reply audio 0.74-0.92 s after the end of speech, as before (ADR 0007, 2026-12-10 update).
- **Voice smoke test** (`scripts/voice_ws_smoke.py`, 300 ms silence at the time): server turn latency 0.62 s (STT 0.51 s, engine 0.008 s); first agent audio 0.29 s after connecting; the opening lasts about 10.5-11 s.
- **Hosted on Cloud Run** (2026-12-10; `scripts/e2e_live_demo.py --base-url` from a laptop in India to the `asia-south1` service; Gemini through the Gemini API). Current revision, with barge-in on partial transcripts: 15/15 on the first run after the deploy (cold instance: the opening's audio 2.36 s after answering) and 15/15 on a warm run: the opening's audio 0.34 s after answering, the two replies 0.69 s and 0.80 s after the end of speech, and barge-in stopped the agent **0.55 s** after the retailer started speaking. The earlier revision, before the barge-in change: first run 14/15, second run 15/15; the opening's audio 2.02 s after answering on the first call after the deploy and 0.30 s on the next; replies 0.65-0.74 s after the end of speech; barge-in stopped the agent 1.98 s after the retailer started speaking. The first run's one failure was a race in the test, not in the agent: the line it interrupted was short (about 4.5 s), and it ended on its own before the first transcript of the interruption arrived. Four open questions sent through the console's text call were answered by `gemini-3.6-flash` in 0.58-0.77 s (provider latency recorded in the turn's events), with no hedge to Sarvam and no LLM warnings in the service log.
- **Not yet measured:** p50/p95 of Gemini from Cloud Run (asia-south1) over many calls, live turns that call the LLM, and p50/p95 over many calls by turn type.

Levers in use: streaming at every stage; sentence-by-sentence synthesis; rules first, so most turns make no LLM call (D23); `say_hint` instead of a second LLM pass. Designed but not built: pre-rendered fixed lines, the filler, and prefetching the retailer's context at call start (the engine computes it on demand; measured engine time was 0.008 s per turn). Pipecat's `UserBotLatencyObserver` writes the listener-side latency of every turn to `outputs/voice/latency.jsonl` (and the opening's first-audio time); a split by tool and no-tool turns is not computed yet.

## 2.10 Failure modes and fallbacks

| Failure | Detection | Fallback | What the retailer hears | Record |
|---|---|---|---|---|
| STT outage, quota or rejected key | an error frame from Sarvam STT (connection, server, quota, rate limit, authentication, invalid request) or Sarvam giving up after 3 reconnects | the STT switcher moves to Gemini (`gemini-3.1-flash-lite`, per utterance) for the rest of the call (D27; at call start the backup was active 0.01 s after the refused connection); without a Gemini key, or when the backup fails twice in a row, the call ends as a system failure (D27): if the agent can still be heard it says one closing line; the call log gets outcome `SYSTEM_FAILURE`, a review flag `speech_outage:stt` or `speech_outage:tts`, an escalation and a callback owned by a person | the call goes on; each reply comes about 1.5-2 s later | review flag `speech_failover:stt`; console notice `call.failover` |
| The retailer stops answering | `endpointing.no_response_s` (7 s) of silence after the agent's line | two re-prompts, then an automatic retry (reason `no_response`) and a polite close (D28) | "Hello? Can you hear me?", then "I'll call back a little later" | `NO_RESPONSE` outcome; `CallbackTask` |
| LLM slow, timeout or error | no answer after 1.2 s; 3 s timeout; 4xx/5xx | Sarvam starts in parallel (hedge); first valid answer wins; then a scripted reply (tested in `tests/unit/test_llm_chain.py`) | a safe template; a callback offer if repeated | `system_failure` escalation after the chain fails |
| TTS failure | an error frame from Sarvam TTS, or no audio within `speech_failover.tts_timeout_s` (4 s) of a line (Sarvam only logs a closed socket) | Gemini TTS repeats the line in the persona's Gemini voice and speaks the rest of the call (D27); without a Gemini key, or when Gemini also stays silent, the call ends as a system failure (D27): if the agent can still be heard it says one closing line; the call log gets outcome `SYSTEM_FAILURE`, a review flag `speech_outage:stt` or `speech_outage:tts`, an escalation and a callback owned by a person. Assamese without a Gemini key: the Bengali voice | the same line, in a different voice | review flag `speech_failover:tts`; console notice; review flag for the Assamese fallback |
| Domain tool error | exception or validation error | no hallucinated answer | apology and callback offer | `system_failure` escalation |
| Network, WebSocket or WebRTC drop; hang-up; Pipecat idle timeout | transport disconnect, a hang-up message, or the idle timeout | the open cart is stored as a draft (`NOT_PLACED`), stock holds are released, the call log is stored and the console gets `call.ended`. After identity, an automatic retry is booked 30 minutes later inside the window; its call offers the draft back, re-checks stock and still needs a read-back and confirmation; after 2 automatic retries in a day a person takes over (D28). A console hang-up books no retry | - | `DROPPED` outcome; `CallbackTask` (reason `call_dropped`) |
| Stock taken by another call after the read-back | at confirmation, a line is above `available_now` (checked in the transaction that would store the order) | nothing is stored; the cart returns `STOCK_CHANGED` with the short lines and the read-back is invalidated | the changed lines, then a new read-back for a fresh yes | no order until that yes |
| OMS hand-off fails | `submit_order` raises or rejects the stored order | In the prototype the OMS runs in process, so there is no network hop; the order stays confirmed and stored under its unique idempotency key, and a person re-submits it. Designed for production: an outbox row written with the order and a sender that retries with the same idempotency key (`docs/business/ROADMAP.md` section 2) | the order is confirmed (the hand-off is invisible) | review flag `oms_submit_failed`; an `OMSAck` once accepted |
| Pre-call brief slow, failed or off | the brief is still `pending`, or `failed` (an exception, logged), or `off` (`LLM_BRIEF_MODEL=off` or no key) | the call runs without it: the brief is advisory, and the code's own suggestions and rules are unchanged; a brief that arrives later is added to the prompt from then on | nothing different | the console's brief card shows only a pending or ready brief; a failure is logged |
| A text-message turn fails | an exception in the engine turn | the thread's session is closed as a system failure; a person gets an escalation with a callback (`docs/design/MESSAGING.md`) | the apology line; a message is never left unanswered | `SYSTEM_FAILURE` outcome, `Escalation` |
| Assamese (no Sarvam voice) | the call language is in `tts.gemini_tts_languages` | Gemini TTS; without a Gemini key, the Bengali voice (E36) | Assamese audio, or Assamese text in the Bengali voice | `tts_fallback:as-IN->bn-IN` review flag in the fallback case |

## 2.11 Escalation and the human in the loop

**Triggers.** Escalation fires on any of the following (`docs/design/BUSINESS_LOGIC.md` section 8):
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

**The reviewer.** In the Marico console's Escalations view, the reviewer works a queue sorted by urgency and due time. A live SIP transfer to an escalation desk is a production roadmap item.

## 2.12 Observability and cost

**Per-turn logs in voice calls** (JSON lines, no secrets):
- `outputs/voice/turns.jsonl`: the transcript, the STT language, the phase, the moves, the reply and the engine time;
- `outputs/voice/latency.jsonl`: the listener-side latency of each turn (end of the retailer's speech to the agent's first audio) and the opening's first-audio time, from Pipecat's `UserBotLatencyObserver`;
- the `CallLog` record of every call (turns, moves, outcome).

Not logged yet: STT language confidence per turn, LLM time-to-first-token, TTS time-to-first-audio as separate stages, and tokens, characters and rupee cost (`CallLog.cost_inr` stays 0).

**KPIs and insights** (the console's Insights view, `/api/insights`; `/api/kpis` keeps the short form): calls, conversion, order value, value added by agent suggestions, the suggestion funnel by kind, sales by brand, category and SKU, outcomes and languages, computed from `CallLog`, orders and `RecommendationEvent`. The same view ranks what to push next (due SKUs in stock, from the recommender's own quantities), the biggest due baskets, distributor stock risk, lost demand on calls, and the open callbacks, escalations and complaints, and the do-not-call decisions (on the list or allowed again, and who decided), with a short "what to do next" list. `/api/export/insights.{xlsx,csv}` downloads all of it, and `/api/export/orders.{xlsx,csv}` the confirmed orders with one row per line (`api/insights.py`, `api/exports.py`). Latency and rupees per call are not KPIs yet. The estimated provider cost is Rs 5.69-7.19 per 3-minute call at Gemini's price through 2026-12-31, and Rs 6.52-9.54 from 2027-01-01 (`docs/design/MODEL_SELECTION.md` section 5). With telephony, other infrastructure and an escalation desk added, the base estimate is Rs 10.3 per connected call (`docs/business/IMPACT.md` section 4.1).

## 2.13 Privacy, security and compliance

**In the prototype:**
- **Privacy by construction:** no history before identity is verified.
- **Wrong party:** with the wrong person, no order is taken and only a callback time is asked for.
- **Do-not-call:** honoured from the sheet (R001, R025, R082) and at runtime, in every language and on text ("aaj se call mat karna", STOP), for calls and messages alike. A "not now" with a time books a callback instead, and an ambiguous phrase is checked before anything is recorded (D29). A console user can allow calls again, or mark a shop do not call, only with a reason and their name; the newest decision wins over the sheet's flag, and each one is an audited `DNCUpdate` record (`added` or `removed`).
- **Opening:** an AI disclosure, a recording notice and how to stop such calls, logged in a `ConsentRecord`; in voice the opening cannot be interrupted except by an opt-out, which is honoured at once (section 2.6).
- **Calling hours:** 09:00-21:00, inside the retailer's window or at a time it asked for. Calls started by hand outside the window need an operator override, recorded on the call log as `precall_override:<code>` (D28).
- **Data minimisation:** the LLM context holds only the facts of the retailer being called (the context pack, with purchase history only after identity is verified), never other retailers' data; the workbook has no phone numbers to mask.
- **Audit:** a `CallLog` per call (turns, moves, latencies, outcome, review flags such as `speech_failover:stt`, operator overrides), the `ConsentRecord` and the order JSON. The append-only `CallAuditRecord` with telephony fields (hashed phone number, CLI pool, A2P declaration ID) is for production lines.
- **Secrets:** loaded from `.env` locally and from Secret Manager on Cloud Run; never logged or committed. The Marico console needs a shared passcode (section 2.16).
- **Access control:** when a passcode is set (always on Cloud Run), the console API, the mock OMS routes, the database reset and the live-call routes answer 401 without the Marico session, and FastAPI's API documentation pages are switched off. The retailer phone page is public by design: it shows synthetic data only, and a phone can only receive a ring started from the signed-in console.
- **Synthetic contacts only:** `TEST-xxxx` IDs, no real calls.
- **Where data is processed:** the service runs on Cloud Run in Mumbai (`asia-south1`), and Sarvam processes speech (and the hedged LLM requests) in India (https://docs.sarvam.ai/api/pricing). The main LLM, the pre-call brief and Gemini speech (the Assamese voice and the speech backups, D25 and D27) go to the Gemini API with the key, which does not guarantee processing in India (Vertex AI was measured slower and refused `gemini-3.6-flash` for the project; ADR 0018, amendment). The demo sends only synthetic data, and the LLM sees only the facts of the retailer being called.
- **LLM processing in India (production):** Google's model-location pages list only Gemini 3.5 Flash, 3.5 Flash-Lite and 2.5 Flash in `asia-south1`, not `gemini-3.6-flash`, and only through Provisioned Throughput, a fixed commitment bought for a term and billed whether or not it is used. So it needs one of two changes (`docs/business/ROADMAP.md` section 2, ADR 0018): a Flash model listed in `asia-south1` on a Provisioned Throughput commitment, after re-running the tool-calling evaluation on that model; or Sarvam's India-hosted LLM, today's hedge, as the main LLM.

**For production (to be confirmed by counsel).** Under the TRAI Telecom Commercial Communications Customer Preference (Third Amendment) Regulations, 2026 (notified 18 September 2026):
- **AI calls are A2P calls.** A call started by an application without direct human dialling is an A2P call; the definition covers artificial-voice technologies.
- **Declaration first.** A sender must declare A2P use and its calling-line ranges to the operator in advance. Undeclared calls count as unsolicited.
- **Number series.** Promotional calls may use only the 140xx series.
- **Spam detection and penalties.** Operators run AI-based spam detection with escalating penalties.
- **Short-lived consent.** A relationship based on an inquiry lasts 7 days and must be written or digital.

Telecom consent is separate from consent under the Digital Personal Data Protection Rules, 2025. The production design therefore keeps the two apart and records both. Configuration placeholders: the CLI pool per call type, and an A2P declaration ID.

## 2.14 Module map (as built, 2026-12-10)

```
src/telecaller/
  config.py      settings.yaml loader (thresholds, providers, voices, endpointing, clocks)
  data/          loader.py (workbook → validated models), schemas.py, repository.py (SQLite WAL, stock holds,
                 idempotent orders)
  domain/        catalog.py (SKU resolver), quantity.py (quantity and unit normaliser), features.py (due ratio,
                 suggestions, exact arithmetic), order.py (cart and invariants I1-I10), recommender.py, planner.py
                 (call plan with call history), outcomes.py (order JSON and records, escalation due times),
                 callback_time.py, oms.py (OMS hand-off: meaning checks, idempotency, acknowledgements)
  dialogue/      engine.py (phases, moves, rules first, data questions, opt-out adjudication), understanding.py
                 (intents, opt-out kinds, backchannels, gate words), language.py (D14), rails.py (output rails),
                 prompts.py (LLM prompt, tools, per-call context pack), brief.py (pre-call brief, D29), templates.py
                 (hand-written Hindi, English, Tamil; gender markers), phrasebook.py (every line in the other eight
                 languages), snapshot.py (call event shape)
  messaging/     service.py (one engine session per text thread), outreach.py (30-minute scheduler), store.py
                 (TextMessage records), config.py (D31)
  providers/     llm.py (Gemini on the Gemini API or Vertex AI, Sarvam, the hedged chain, the judge client)
  speech/        gemini_tts.py (Gemini TTS: Assamese and the backup voice), gemini_stt.py (backup STT),
                 failover.py (STT switching rule)
  channels/      text_cli.py; dialogue_processor.py (shared Pipecat processor: echo guard, barge-in gate,
                 opening guard, events, per-language voice plan); voice_ws.py (hosted call over WebSocket);
                 voice_webrtc.py (local WebRTC call)
  api/           console_api.py (console JSON API, do-not-call admin, and the mock OMS routes over domain/oms.py;
                 also a standalone app for tests), insights.py, exports.py (Insights view, Excel and CSV)
  web/           main.py (app, pages, startup seeding), routes.py (sign-in, live REST, /ws/device, /ws/voice,
                 /ws/console), presence.py (devices, calls, ring tokens), events.py (event bus), auth.py,
                 messages.py (text-message routes for the console and the phone)
  ui/            index.html, console.html, retailer.html, assets/ (no build step)
eval/            run_eval.py (pass^k, samples, docs/evaluation/EVAL_REPORT.md), judge.py (offline Gemini judge), spikes/
tests/           unit/, scenarios/, fixtures/ (golden fixture)
scripts/         audit_data.py, business_logic_reference.py, export_order_schema.py, preflight.py,
                 reset_demo_state.py, deploy_gcp.sh, stage_build_context.sh, e2e_live_demo.py,
                 voice_ws_smoke.py, tts_audition.py, build_mock_data.py (the ?mock=1 preview data),
                 build_phrasebook.py (drafts and validates the eight-language phrasebook), build_ringtones.py
```

Designed but not built: an SMS or WhatsApp Business adapter for the text channel (`docs/design/MESSAGING.md`), the telephony adapter (real phone lines in India need a provider's KYC of a registered business, which the prototype does not have; `docs/business/ROADMAP.md` section 2), a dialer and scheduler (every call is started by a person; the plan and the callback tasks are shown, not dialled), an audio-replay evaluation on recorded calls, simulated-retailer personas for live-model runs, and a per-call cost log. Capacity for 5 lakh outlets a day is an estimate from the assumptions stated in `docs/business/ROADMAP.md` section 3; no capacity script is in the repository.

## 2.15 Decision table

| ID | Decision | Why | Alternatives rejected | Revisit if |
|---|---|---|---|---|
| D01 | Cascaded streaming STT → dialogue engine → TTS | Per-stage control and visibility; cascades are stronger on spoken tool use in Indic languages (VoiceAgentBench, arXiv 2510.07978); lets us pick Indian voices | Speech-to-speech models | A native-audio model beats the cascade on our Indic tool-use test |
| D02 | Pipecat 1.18 orchestration; engine outside the framework | Built-in Sarvam services, WebRTC, turn strategies, latency observers; offline tests share the engine | Pipecat Flows; LiveKit Agents; Vapi/Retell | A Pipecat defect blocks voice for over 2 hours |
| D03 | Sarvam `saaras:v4` realtime STT; brand keyterms off by default since 2026-12-09 (`STT_KEYTERMS`) | All 10 languages; language ID 36/36; India-hosted; the full keyterm list once came back as the transcript | Soniox (no Odia/Assamese); local models | Entity accuracy on real audio < 85% |
| D04 | `sarvam-105b-conversations` as the LLM (superseded by D24 on 2026-12-09; now the hedged fallback) | 23/25, p50 0.32 s, cheapest | Gemini 3.6 Flash (no credit; free tier 41 s); Flash-Lite (16/25, errors); reasoning mode (8/25) | Pass rate < 90% or p95 > 1.5 s |
| D05 | LLM fallback chain (revised by D24: Gemini, hedged Sarvam, scripted reply) | Never an invented answer | Single provider | - |
| D06 | Bulbul v3, `priya` (superseded by D25) | Provenance; one voice across languages | v4 Flash (persona gaps); voices without Indian training data | Listen tests fail |
| D07 | Assamese via a second vendor (revised by D25: Gemini TTS until Sarvam enables `as-IN`) | Bulbul's `as-IN` is beta-gated | Bengali voice for Assamese | Sarvam enables Assamese |
| D08 | Server VAD endpointing (300 ms WebRTC; 450 ms hosted call since 2026-12-09); barge-in gate, uninterruptible opening and echo guard in `DialogueProcessor`; since 2026-12-10 barge-in on the first partial transcript (`stream_type` fast) and volume ducking on the phone; completeness wait configured but not wired | Covers all languages; no stacked-VAD delay; at 300 ms the hosted call split "Haan ji, boliye" into two turns; barge-in stop 0.61 s live (2.06-2.28 s with the 3-word rule) | Smart Turn; fixed timeout; stopping on voice activity alone (every "haan" would cut the agent off) | > 10% premature cut-offs in recorded calls |
| D09 | Deterministic phase state machine | Phases cannot be skipped; testable | One free-form agent | - |
| D10 | Code rails around the LLM | Spike failure modes (false action claims, expanded product words, re-greeting) | Trusting tool arguments | - |
| D11 | SQLite behind a repository | Zero operations; swappable | Postgres; in-memory | Multi-instance deployment |
| D12 | Rules-based recommender with golden fixture; refinements (a)-(e) in `docs/design/BUSINESS_LOGIC.md`; since 2026-12-09 at most one more suggestion after the retailer says "bas" | Explainable; no co-purchase signal in the data | Collaborative filtering; LLM-chosen products | Real data with co-purchase signal |
| D13 | Browser WebRTC demo channel (decided by the project owner); telephony adapter designed, not built. Superseded for the hosted demo by D26; the local WebRTC call still works | No KYC; laptop-only | PSTN for the prototype | Pilot phase |
| D14 | Language policy with a detector interface | S1 must switch on the first full English sentence | Script-only detection | - |
| D15 | FastAPI + static console | One process; no build step | React SPA | - |
| D16 | Project `.venv` (decided by the project owner) | Reproducible: `python3 -m venv .venv` | Conda | - |
| D17 | Versioned read-back; idempotent OMS | No unconfirmed or duplicate orders | Confirm on any "yes" | - |
| D18 | Deterministic pass/fail + LLM judge for naturalness (judge now Gemini per D24; same-family caveat in ADR 0018) | Reproducible; the judge never decides pass/fail | Judge-only scoring | Judge agreement < 80% |
| D19 | Sanity limits calibrated to per-SKU history | 3 x typical order value fired on normal orders for 8-30 retailers | 3 x typical order value | A mishearing slips through |
| D20 | Exact arithmetic | Float maths mis-rounds 5 suggestions and 1 due flag | Floats with tolerance | - |
| D21 | SKU resolver rules (families, units, "Advansed") | Spoken names collide; units differ by SKU | Clarify everything; trust history | Over-asking > 1 per call |
| D22 | History per SKU with its date; no quantity carry-over to another pack | Orders in the data are per SKU | "The last order" as one basket | - |
| D23 | Rules first, LLM last: deterministic intents and an order-line fast path before any LLM call; templates for every state-changing reply | Compliance never depends on the model; no LLM latency on common turns; all scenarios pass offline with no LLM | LLM tool calling on every turn | Rules miss > 10% of real utterances in audio replay |
| D24 | Gemini as the main LLM (decided by the project owner): `gemini-3.6-flash`, thinking `minimal`, chosen by the paid-tier re-run (22/25, p50 0.81 s, p95 0.90 s); Sarvam as a hedged fallback after 1.2 s; the Gemini API on Cloud Run too (Vertex AI optional, ADR 0018 amendment) | Stronger reasoning; one cloud; hedging caps the tail | Sarvam primary; unhedged Gemini; other Gemini models (section 9.1 of `docs/design/MODEL_SELECTION.md`); native-audio models | Live tool-turn p95 > 1.5 s, or the evaluation pass rate drops |
| D25 | Bulbul v4 Flash personas Sanchita / Aditya (chosen by the project owner), one persona per call across languages, gender-aware templates, Gemini TTS for Assamese | Owner's choice; 4x faster than v3; consistent voice on language switches | v3 `priya`; native persona per language | A listen test fails; Sarvam enables `as-IN` |
| D26 | Hosted demo on Cloud Run: passcode console, phone join, ring with a single-use token, voice over WebSocket, one instance, at most 3 concurrent calls, every call started from the console | Real outbound-call feel without telecom; Cloud Run has no inbound UDP | WebRTC + TURN; Daily/LiveKit; a VM; PSTN | Real phone lines; more than one instance |
| D27 | Speech failover during a call: Sarvam STT → Gemini `gemini-3.1-flash-lite` per utterance (our switching rule: first provider-health error, no switch back); Sarvam TTS → Gemini TTS on an error or no audio within 4 s | The retailer is never left unheard or in silence; backup kept 17/17 entities in the spike (p50 2.13 s); no new vendor | Pipecat's failover strategy (waits ~12 s of reconnects, wraps around); Sarvam REST STT (same vendor); a new streaming vendor | Real-audio replay shows the backup below 85% entity accuracy |
| D28 | Silence ladder (two re-prompts, then a retry and a polite close); a drop after identity books a retry that offers the draft back; calls started by hand warn outside the window or after a recent call and record the operator's override | Silence is usually a line problem, so it earns a retry, not an escalation; a dropped order is recovered without auto-confirming; a demo can call any retailer while the record shows the bypass | Pipecat's idle timeout only; silence as an unclear turn; refusing calls outside the window | Audio replay shows re-prompts while the retailer is still thinking |
| D29 | Ambiguous opt-outs adjudicated by a structured, code-validated LLM check (else a two-option question); data questions answered by code; per-call context pack in the prompt; advisory pre-call brief from the strongest model | A false do-not-call loses the retailer for good; code still decides every state change; facts come from the pack | Wider regexes only; the LLM calling `set_do_not_call`; the strongest model on every turn | Adjudication disagrees with human labels on more than 10% |
| D30 | Callbacks at the hour the retailer asks for, with an audit flag; the pre-call check lets a due requested callback through; automatic retries keep 09:00-21:00 | A requested call is not unsolicited; the flag keeps every exception visible | Always adjusting into the hours; any hour for every call | Legal review says the hours cover requested callbacks too |
| D31 | Text messages on the same engine: one engine session per thread (channel `text_msg`), proactive outreach every 30 minutes (top 3 by planner priority, calling hours, 24 h cooldown, never do-not-call), replies answered at any hour, STOP opts out; messages stored, sessions in memory | Many retailers answer a text sooner than a call; one engine keeps every rail (read-back, stock, do-not-call) and the same tests | WhatsApp Business or an SMS gateway now (needs a verified business, templates, DLT registration); a separate chat prompt (two brains would drift); Cloud Scheduler (the demo is one instance) | The pilot moves to real WhatsApp or SMS; more than one instance |

## 2.16 Hosted demo: ring flow and live console (D26)

```mermaid
sequenceDiagram
    participant P as Retailer phone (/retailer)
    participant S as Cloud Run service
    participant C as Marico console (/console)
    P->>S: /ws/device?retailer_id=R059 (join)
    S-->>C: device.joined (live feed /ws/console)
    C->>S: POST /api/live/call {device_id, voice}
    S->>S: pre-call checks (do-not-call, hours, window), busy and 3-call limit; single-use ring token
    S-->>P: ring {call_id, token, agent_name}
    S-->>C: call.ringing
    P->>S: /ws/voice/{call_id}?token=... (accept)
    S-->>P: opening line (PCM 24 kHz) + captions
    loop each turn
        P->>S: retailer audio (PCM 16 kHz)
        S->>S: saaras:v4 STT → engine (rules, Gemini/Sarvam) → Bulbul v4 Flash
        S-->>P: agent audio, {"type":"interrupt"} on barge-in
        S-->>C: call.turn (transcript, phase, cart, order JSON)
    end
    S-->>P: end {summary}
    S-->>C: call.ended
```

- **Roles.** The Marico console requires a shared passcode (an HMAC-signed HttpOnly cookie, rate-limited sign-in). A retailer joins without a password as one dataset retailer; only a signed-in Marico user can ring a phone, and only after the do-not-call check.
- **Ring.** A ring carries a single-use token and expires after 30 s (`web.ring_timeout_s`); decline and no-answer are recorded and shown on the console.
- **Audio.** PCM16 mono at 16 kHz from the phone and 24 kHz to the phone over the voice WebSocket; `{"type":"interrupt"}` tells the phone to drop queued audio when the retailer barges in. The server runs the same Pipecat pipeline and the same engine as the local call.
- **Live console.** Every turn publishes a call snapshot (transcript, phase, language, cart, confirmed order JSON) on an in-process event bus that feeds the console's WebSocket. The pre-call brief appears on the call view once it is ready.
- **Text messages.** The phone's presence socket (`/ws/device`) also carries `message` and `typing` frames, and the console's feed carries `message.new`; replies go through REST routes (`/api/device/messages` for the phone, `/api/messages/...` for the console). An in-process scheduler runs the outreach rounds (`docs/design/MESSAGING.md`).
- **Limits.** One instance (presence and calls in memory), SQLite in `/tmp` re-seeded on start. At most 3 calls ring or run at once (`web.max_concurrent_calls`), because the thread pools that run engine turns and the hedged LLM request are sized for a demo; a fourth call is refused with 409 until one ends. Every call starts from a click in the console; nothing dials the plan or the callback tasks. The production path is in `docs/operations/DEPLOYMENT.md` section 7 and `docs/business/ROADMAP.md` section 2 (sticky call workers, shared state, a dialer and scheduler); capacity for 5 lakh outlets a day is in `docs/business/ROADMAP.md` section 3.

Full records for each decision: [docs/adr/](../adr/README.md).
