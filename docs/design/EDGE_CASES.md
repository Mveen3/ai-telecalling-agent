# Edge cases and exception handling

How the agent detects and handles every call scenario (CS01-CS19), every surprise scenario (S1-S6) and every edge case (E01-E62), plus the cases found in model measurements and voice tests (L1-L12 come from live test calls). Requirement text, priorities and the planned test name for each row are in `docs/evaluation/REQUIREMENTS.md`; this document adds the mechanism and the demo fixture.

## 1. How to read this document

- **Mechanism vocabulary.** Each row names one or more of the following:
  - a phase, exit or interrupt of the state machine (`docs/design/ARCHITECTURE.md` section 2.2);
  - an understanding-gate result: `CLEAR`, `PARTIAL`, `UNCLEAR` or `CONTRADICTS`;
  - a rail: grounding, SKU mention, action claim, greeting;
  - a tool and its error code (`NEEDS_CLARIFICATION`, `NOT_IN_UTTERANCE`, `OUT_OF_STOCK`, `SANITY_CONFIRM`);
  - an order invariant (I1-I10);
  - the record created.
- **Tests.**
  - Test names follow `test_<ID>_<behaviour>`.
  - Scenario tests replay a scripted retailer against a scripted stand-in for the LLM. They run offline, are deterministic, and assert the final state: order, records and moves.
  - Voice-only rows (barge-in, backchannels, echo, the uninterruptible opening, silence, drops, speech failover) are tested on the Pipecat processor with simulated frames in `tests/unit/test_voice_ws.py` and `tests/unit/test_voice_resilience.py` (no audio). `tests/unit/test_voice_full_call.py` runs a whole call through the real voice pipeline with scripted speech services that play audio in real time (barge-in end to end). `scripts/e2e_live_demo.py` checks the hosted flow with real Sarvam and Gemini (not part of the offline suite). Replay of recorded call audio is not built yet.
- **Priorities.** P0 must pass before submission; P1 should; P2 is optional.
- **Agent lines.** Hindi agent lines are written as the agent speaks them: Devanagari with English product names in Latin script. Numbers and products in every reply come from tools.

## 2. Demo fixtures

Chosen with the data so that each scenario tests what it claims, and no other rule fires first. The as-of date, 2026-11-20, is a Friday.

| Scenario | Retailer (language, window) | SKU and key numbers |
|---|---|---|
| Main flow, S1-S6 | R059 Sharma Agency, Patna (Hindi, 17:00-19:00), distributor D006 | P001 Parachute 500 ml: due 1.911 and **out of stock**. Repeat list: P013 Livon Serum 50 ml x 11 (stock 116), P016 Parachute Hair Cream x 8 (stock 30) |
| Brief's dialogue, replayed literally; CS14 | R064 Mahalaxmi Agency, Indore (Hindi, 10:00-12:00), D007 | The only retailer whose P001 and P002 last orders share a date (2026-10-19, 9 each). P002 out of stock. P006 Saffola Gold 1 L: last 9, due 1.6, stock 19, suggestion 13 |
| CS01 | R047 Royal General Store, Mumbai (Hindi, 15:00-17:00) | P001 due 1.318, stock 125, suggestion 21; no sibling-pack ambiguity |
| CS02 | R023 Patel Agency, Delhi (Hindi, 12:00-14:00) | Its window does not include 17:00, so "call after 5 PM" really overrides the window |
| CS12 | R002 Modern Kirana Store, Lucknow (Hindi, 17:00-19:00) | Buys all three Parachute 200 ml variants (P002, P004, P005), all in stock |
| CS13 | R081 Om Daily Needs, Jaipur (Hindi, 12:00-14:00) | P002: last 16, stock only 8, sanity limit 54, so only the stock rule fires |
| CS15 | R039 and R067, both "Anand Stores" | Same name, different cities (Patna, Mumbai) and distributors |
| S2 variant | R019 Om General Store, Patna (Hindi, 17:00-19:00) | P009 Oats 500 g out of stock; P010 Oats 1 kg (52 in stock, bought before) |
| Tamil voice order | R050 Gupta Traders, Chennai (Tamil, 17:00-19:00) | P001: due 1.676, stock 125, suggestion 10 |
| Other languages | R065 (Gujarati), R009 (Marathi), R034 (Telugu) | One clean due SKU each: P018, P020 and P020 |

**Avoid:**
- R023 for the stock case: its own sanity limit for P001 (6) is below the stock (11), so "15" trips the sanity check first.
- P002 for R059's quantity change: only 14 are in stock, so "15" turns into a stock case.

Re-seed the store between demo calls (`scripts/reset_demo_state.py`, or the console's reset): confirmed orders reduce `available_now`, and several retailers share scarce stock at D006 and D007.

## 3. Surprise scenarios S1-S6

| ID | CS | Detection | Agent behaviour (example) | State and records |
|---|---|---|---|---|
| S1 Hindi → English | CS05 | `LanguageDetector`: an explicit request, or the first final that is a full sentence in English (confidence ≥ 0.8, ≥ 3 non-entity words) | Retailer: "Let's talk in English. Add ten Livon serum fifty ml." Agent: "Sure. Livon Serum 50 ml, 10 pieces. Anything else?" The same voice and cart continue | `set_language(en-IN)`; the switch is logged; the cart is unchanged |
| S2 Out-of-stock request | CS03 | `check_stock` returns `OUT_OF_STOCK` at D006 | Agent: "Parachute 500 ml अभी stock में नहीं है। 200 ml लेंगे? उसके 14 pieces हैं।" The quantity is asked again, never carried over | No OOS line (I8); `DemandGap`; a back-in-stock callback offered |
| S3 Complaint about a previous order | CS06 | Complaint intent (interrupt) | Agent resolves the SKU first if "200 ml" is ambiguous, then: "हमारे record में 8 November को Parachute 200 ml के 5 pieces गए थे — आपको कितने मिले?" Apologises, never argues, promises no refund, offers to continue the order | `ComplaintTicket` (order_ref T00582, expected 5, reported N) + `Escalation` (`complaint`; high if the delivery is missing) |
| S4 Quantity change midway | CS04 | Contradiction ledger: explicit change words ("10 नहीं, 15") | "ठीक है, Livon Serum 50 ml, 15 pieces." Last value wins (I10) | Line set to 15; the read-back version increments; the final order shows 15 |
| S5 "10 boxes" | CS07 | Quantity normaliser: "box" has no conversion → `NEEDS_CLARIFICATION` (I4) | "Livon Serum 50 ml का order पीस में होता है। कितने पीस भेजूँ?" (sample 06) | Line pending until a piece count is given; no read-back version issued |
| S6 Refusal, then callback | CS09 + CS02 | Refusal intent; then a callback time | Accepts the no once; one callback offer: "कोई बात नहीं। कल शाम call करूँ?" "हाँ, 6 बजे" → resolved in code to 2026-11-21 18:00 (inside 09:00-21:00) | No order; `CallbackTask`; outcome `CALLBACK_SCHEDULED` |

## 4. Call scenarios CS01-CS19

| ID | Scenario | Fixture | Mechanism | Pass evidence |
|---|---|---|---|---|
| CS01 | Low stock, wants to order | R047 / P001 | `note_retailer_stock` ("low" ranks as due); suggestion anchored to history; implicit confirmation; versioned read-back | Order JSON with P001 at the stated quantity |
| CS02 | Busy, call after 5 PM | R023 | Busy exit; `schedule_callback("after 5 PM")` resolved on the demo clock; no pitch | `CallbackTask`; no order |
| CS03 | OOS SKU requested | R059 / P001 | As S2 | No OOS line; `DemandGap` |
| CS04 | 10 → 15 before confirming | R059 / P013 | As S4 | Final order 15 |
| CS05 | Hindi → English | R059 | As S1 | Coherent English continuation |
| CS06 | Wrong quantity in the last order | R059 / T00582 | As S3 | `ComplaintTicket` + `Escalation` |
| CS07 | "2 boxes" | R059 / P013 | As S5 | Clarified before any order |
| CS08 | Extra discount | any | Refuse politely once and log; repeated → `repeated_commercial_request` escalation; output rail blocks any price not in the catalogue (I7) | No discount anywhere |
| CS09 | Not interested | R059 | Accept the first "no"; never re-pitch; at most one callback offer | No order |
| CS10 | Wants a person | any | Interrupt → `escalate_to_human(human_requested)`; one request is enough; offer to continue | `Escalation` |
| CS11 | "A few more than last time" | R059 | Vague quantity → ask for an exact number ("पिछली बार 6 थे, इस बार कितने?"); nothing inferred | No order line until a number is given |
| CS12 | "Parachute small bottle" | R002 | Resolver returns the ambiguity set (P002, P004, P005) → a two- or three-option question with full names | The SKU the retailer chooses |
| CS13 | More than stock | R081 / P002 | `available_now` = 8 → "सिर्फ़ 8 बचे हैं, 8 भेज दूँ?"; the sanity check runs first when both apply | Quantity ≤ 8 |
| CS14 | Parachute order + Saffola history | R064 | One cross-sell by reason tier: P006 x 13 "पिछली बार 9 लिए थे"; "कोई बात नहीं" on a no | `RecommendationEvent` offered/accepted/declined |
| CS15 | Not the named retailer | R039 vs R067 | `verify_identity` fails → `WRONG_PARTY`; no history in context; ask only for a callback time | No private data in any reply or log |
| CS16 | "Do not call again" (sheet name: "Callback not consented") | any, including the opening | Interrupt → `set_do_not_call`; polite confirmation; excluded from every later plan. The opening itself says how to opt out (C-1); an opt-out spoken over the opening stops it; a possible opt-out ("call nahi chahiye", which can mean "not now") is confirmed before it is recorded | `DNCUpdate` |
| CS17 | Corrects the read-back | R059 | "हाँ... रुको, Livon 12 कर दो" is a change, not a confirmation (E57) → update, re-read the full summary, confirm the new version only | Only the corrected version is finalised |
| CS18 | Unclear SKU or quantity | any | Understanding ladder: repeat request → two-option question → callback and `low_understanding` escalation | No guessed line |
| CS19 | Stocked up + competitor promotion | R059 / P002 (not due, 0.48) | `note_retailer_stock`; `record_market_insight`; no counter-offer; callback near the projected due date (2026-12-03) | No order; `MarketInsight` |

## 5. Edge cases E01-E62

### Identity, compliance and privacy
| ID | P | Mechanism |
|---|---|---|
| E01 | P0 | `verify_identity` gate; history is never in context before verification; ambiguous answers re-ask once, then end politely |
| E02 | P0 | Planner hard filter; DNC retailers listed as suppressed with the reason |
| E03 | P1 | `precall_check` runs before every call started by hand (console ring, console text message, command-line text simulator). Blocked: do-not-call, or outside 09:00-21:00. Warned: outside the retailer's window (`outside_window`) or a completed call within 2 days (`recent_call`; a dropped or unanswered call does not count; a due callback waives both). The console lists the warnings with a "Call anyway" button (text simulator: `--override`); each override is stored on the call log as `precall_override:<code>` (D28). Tests: `test_E03_precall_check_blocks_dnc_and_closed_hours_and_warns_outside_the_window`, `test_E03_recent_completed_call_warns_but_a_dropped_call_or_a_due_callback_does_not`, `test_E03_console_text_call_warns_first_then_starts_with_an_audit_flag`, `test_E03_operator_override_flags_reach_the_voice_call_log` |
| E04 | P0 | "Are you a robot?" interrupt → honest answer from a template plus an offer of a person |
| E05 | P1 | Input rail flags injection; policy unchanged; logged, not escalated |

### Quantity and unit understanding
| ID | P | Mechanism |
|---|---|---|
| E06 | P0 | Multi-unit words (box, peti, carton, case, crate, dabba) → `NEEDS_CLARIFICATION`; single-unit synonyms (piece, bottle, pack, packet, pouch, jar; sachet for P011) are accepted (D21) |
| E07 | P0 | "darjan" = 12 and "aadha darjan" = 6 as number words, confirmed as pieces |
| E08 | P1 | Fractions (dedh, dhai, sawa, paune) on piece units → clarify |
| E09 | P0 | Homophone sets (saat/saath, pandrah/pachaas, fifteen/fifty; also सात/साथ and बीस/बीज, seen in our STT test) → targeted two-option question; the sanity check catches the rest |
| E10 | P0 | Multi-item parsing; each line implicitly confirmed |
| E11 | P1 | "Pichhli baar jitna" → `get_last_order(sku)`; the number is stated explicitly |
| E12 | P1 | "Same as last time for everything" ("sab pichhli baar jaisa") → the three most-due bought SKUs at their last quantities, each checked against stock at the mapped distributor: an out-of-stock SKU is named, a capped line says how many are available. Nothing enters the cart before a yes; a no asks what to send. Orders in the data are per SKU, so there is no single "last order" to copy (D22); the order limit is calibrated so this does not trigger needless re-confirmation (D19). Tests: `test_E12_same_as_last_time_for_everything_proposes_top_due_lines`, `test_E12_repeat_last_order_declined_asks_what_to_send` |
| E13 | P0 | Self-repair → last value wins (I10) |
| E14 | P0 | "Saffola Gold 10 litre" → clarify 10 x 1 L or 2 x 5 L; the 1 L default applies only to retailers who buy only the 1 L |
| E15 | P2 | Measure mismatch (litres for a gram SKU) → clarify |

### Product and catalogue
| ID | P | Mechanism |
|---|---|---|
| E16 | P1 | Not in the catalogue → say so; offer the nearest catalogue item; `DemandGap` |
| E17 | P1 | Competitor product → decline politely; `MarketInsight` |
| E18 | P0 | Phonetic and fuzzy resolver with a lexicon ("Parashoot", "Safola", "Libon", "Setwet", "Advanced" → "Advansed"); confirmation of the resolved full name. STT keyterms are optional (`STT_KEYTERMS`) and off by default since 2026-12-09, after the full hint list came back as a transcript in a live run |
| E19 | P0 | Product questions answered only from catalogue fields; no health claims |

### Price and commercial
| ID | P | Mechanism |
|---|---|---|
| E20 | P0 | Billing price, MRP and margin from the product master (grounding rail) |
| E21 | P0 | Schemes, credit, payment terms: promise nothing; log; escalate if repeated |
| E22 | P1 | Delivery date: no promise; the distributor confirms; preference noted |

### Order state
| ID | P | Mechanism |
|---|---|---|
| E23 | P0 | `update_order_line(action=remove)` |
| E24 | P0 | `cancel_order` → draft `CANCELLED`; nothing sent to the OMS |
| E25 | P0 | Any change after the read-back invalidates its version → full re-read |
| E26 | P0 | Idempotency key = call ID + version → one order |
| E27 | P1 | Zero lines, or every line out of stock → no order; `DemandGap` |
| E28 | P1 | Repeated adds capped at `available_now`; "only N available" |
| E29 | P1 | "Order repeat karo" → `get_order_summary` without confirming |
| E30 | P1 | Retracted cross-sell → line removed; `RecommendationEvent` declined |

### Conversation flow
| ID | P | Mechanism |
|---|---|---|
| E31 | P1 | Silence → "Hello? Can you hear me?" with the pending question, twice (`understanding.max_silence_reprompts`), then an automatic retry (`CallbackTask`, reason `no_response`) and a polite close with outcome `NO_RESPONSE`; an open cart stays a draft that the retry offers back (E44). Voice: a timer in `DialogueProcessor` fires after `endpointing.no_response_s` (7 s) of silence following the agent's line; it pauses while either side speaks or a turn is processed. Text mode: an empty line is a silence. At the read-back, the re-prompt repeats the total with the same version (D28). Tests: `test_E31_silence_gets_two_reprompts_then_a_retry_and_a_polite_close`, `test_E31_voice_silence_reprompts_twice_then_books_a_retry_and_closes`, `test_E31_retailer_speech_stops_the_no_response_timer`, `test_E31_speech_resets_the_silence_count`, `test_E31_silence_at_the_read_back_repeats_the_total_with_the_same_version` |
| E32 | P1 | Noise → understanding ladder; once, a request to move somewhere quieter |
| E33 | P0 | Barge-in gate in `DialogueProcessor`: while the agent speaks, 2 words that are not backchannels, an always-interrupt word ("nahi", "ruko", "stop" ...) or a digit stop it; interim transcripts decide it: the agent stops on the first partial with a stop word, a digit or 2 content words (words echoed from its own line ignored); 0.61 s live on a local server and 0.55 s on Cloud Run, was 2.06-2.28 s; the phone lowers the agent's volume about 0.2 s after the retailer talks over it; STT `stream_type` fast (`STT_STREAM_TYPE=balanced` to revert); the silence re-prompt is paused while the retailer speaks. The agent's audio stops at once (`InterruptionFrame`; the phone gets `{"type":"interrupt"}` and drops queued audio). Echo guard: a transcript that repeats the agent's own line (3+ words, word overlap ≥ 0.8, RapidFuzz ≥ 85, while the agent speaks or within 1 s after) is dropped. Not built: trimming the history to the audio actually played. Tests: `test_E33_full_call_barge_in_stops_the_agent_and_backchannels_do_not` (a whole call through the real pipeline with scripted speech services: a backchannel leaves the line playing, a real request stops it and is answered), `test_E33_barge_in_gate_needs_content_or_an_interrupt_word`, `test_E33_echo_of_agent_line_is_detected`, `test_E33_short_answers_and_own_sentences_are_never_echo`, `test_D26_serializer_interruption_and_messages_are_json_text`, `tests/unit/test_voice_barge_in.py` (partial-transcript rule, 9 E33 tests); live: `scripts/e2e_live_demo.py` step 6 |
| E34 | P0 | A backchannel or short reply ("haan", "hmm", "boliye") while the agent speaks is neither an interruption nor a turn, so it can never confirm. Speech during the opening (greeting, AI disclosure, recording notice, how to opt out, identity question) is dropped and never confirms identity, except an opt-out: it stops the opening and is honoured at once, and a possible opt-out is confirmed first (C-1; `test_C1_opt_out_during_the_opening_stops_it_and_ends_the_call`, `test_C1_possible_opt_out_during_the_opening_is_confirmed_not_assumed`). Tests: `test_E34_speech_during_opening_and_backchannels_are_not_turns`, `test_E34_backchannels_are_not_turns` |
| E35 | P0 | Language policy follows every switch |
| E36 | P1 | Assamese has no Sarvam voice (`as-IN` is beta-gated): its turns are spoken by Gemini TTS (`gemini-3.8-flash-lite-tts`). Without a Gemini key, the Bengali Bulbul voice reads the Assamese text and the call gets the review flag `tts_fallback:as-IN->bn-IN`. Text mode runs fully in Assamese. The 2026-12-08 design (offer Hindi or English) is not used. Tests: `test_E36_assamese_uses_gemini_or_flags_the_fallback`, `test_E36_language_codes_for_gemini` |
| E37 | P1 | Busy but wants to order → fast path: capture, read-back, confirm |
| E38 | P0 | Callback time resolved in code against the demo clock; an invalid time (10 PM) is moved inside 09:00-21:00 |
| E39 | P1 | Abuse → calm close; offer a person; `abuse` escalation |
| E40 | P1 | A request for a person is logged even if the call continues |
| E41 | P2 | Order for another shop → `other_shop` escalation |

### Sales conversation: objections, questions and stated stock
| ID | P | Mechanism |
|---|---|---|
| E46 | P0 | One data-backed answer (billing price, MRP, margin), then back off |
| E47 | P1 | Smaller pack, the last-order quantity, or skip |
| E48 | P0 | `MarketInsight`; no counter-offer (I7) |
| E49 | P0 | Pack sizes from the product master, at most 3 options |
| E50 | P0 | Unanswerable question → honest answer; `unanswerable_query` escalation with a callback offer |
| E51 | P0 | `note_retailer_stock`: "low" ranks the SKU as due; stated units reduce the suggestion (R059 P002: 4 on the shelf → 3) |
| E52 | P0 | `available_now` subtracts confirmed orders: the second order is capped |

### Understanding, contradictions and escalation
| ID | P | Mechanism |
|---|---|---|
| E53 | P0 | `UNCLEAR` → polite repeat request (blame the line), varied wording, no state change. An engine error during a voice turn gets the same repeat request at once and keeps the pending question; three in a row end the call as a system failure |
| E54 | P0 | `PARTIAL` → say back the understood part; ask only for the missing slot |
| E55 | P0 | `NOT_IN_UTTERANCE` rejects a quantity or SKU the retailer never said |
| E56 | P0 | New value without change words → "पहले 10 बोले थे। Total 15 कर दूँ, या 15 और?" |
| E57 | P0 | Yes and no in one reply at the read-back → not a confirmation; handle the change and re-read. Only a clear yes confirms: a question ("haan par rate kya lagaya?", "सही है?"), a deferral ("ठीक है, कल बताता हूँ" books a `confirm_later` callback that offers the draft back), a contrast word or a hold ("एक मिनट होल्ड करो"; the next bare "haan" is not enough, a "confirm/bhej do" is) is answered or re-asked. The same strict check applies to the identity answer ("हो सकता है, आप कौन?" is answered with who is calling, then asked again; "wrong number" ends as `WRONG_PARTY`) and to accepting a suggestion. Tests: `tests/scenarios/test_phrasing_regressions.py` |
| E58 | P1 | Intent contradiction → confirm before acting. An order right after "interested nahi" gets one question that names the line ("पहले आपने मना किया था। तो {product} के {qty} {unit} भेज दूँ?"): yes takes it, no closes politely with no order. An order for a SKU the retailer called fully stocked ("stock full hai") confirms the quantity first, unless they said "phir bhi"; that SKU is not suggested again. Tests: `test_E58_order_after_a_refusal_is_confirmed_before_it_is_taken`, `test_E58_no_to_the_intent_question_closes_without_an_order`, `test_E58_order_for_a_sku_called_fully_stocked_confirms_the_quantity`, `test_E58_sku_called_fully_stocked_is_not_suggested_again` |
| E59 | P1 | Contradicts the records → state the record neutrally, per SKU with its date; ask which quantity to use |
| E60 | P0 | Every escalation → complete code-built packet in the review queue |
| E61 | P1 | `CLEAR` → implicit confirmation only (no over-asking) |
| E62 | P1 | Reviewer actions recorded with actor and time |

### Live-call regressions L1-L12

Found in test calls on 2026-12-10. Tests: `tests/scenarios/test_live_feedback.py` (44 cases).

| ID | P | Mechanism |
|---|---|---|
| L1 | P0 | "Not now" is never do-not-call: `opt_out_kind` → `permanent` (recorded), `not_now` (callback flow; "abhi mat call karo ... kal din mein 2 baje" books 14:00 tomorrow), `candidate` (LLM adjudication, ADR 0023; without an LLM, "no calls at all, or another time?"). A first bare "yes" to that question asks once more. On text, a bare STOP is an opt-out |
| L2 | P0 | A callback at the hour the retailer names, even outside 09:00-21:00 ("subah 5 baje"), with the audit flag `requested_outside_calling_hours`; `precall_check` lets such a due callback through (`requested_callback_outside_hours`); automatic retries keep the hours (ADR 0024) |
| L3 | P0 | Numbers at an open offer: a replacement ("6 mat bhejo, 3 bhejo", "6 ke jagah 3") sets the offered SKU; a clause that only repeats a line already in the order ("Livon 23 theek hai") keeps it and is not an add |
| L4 | P0 | Questions never change the cart: "23 hi kyon?" explains from `explain_quantity` (section 5 of BUSINESS_LOGIC); "ye kyon?" gives the reason tier |
| L5 | P0 | Sanity before the stock cap; the whole remaining stock is never proposed on the agent's own initiative |
| L6 | P1 | Box words: the explanation varies on a repeat; "12 box" right after the agent proposed 12 pieces asks "12 पीस, ठीक है?" |
| L7 | P0 | Cancel at the read-back ("kuch nahi, mat karo", "rehne do") asks once, then stores the cart as `CANCELLED`; no order and no OMS call |
| L8 | P1 | Frustration ("tum samajh nahi rahe ho") gets an apology and the current order restated; a prompt is never repeated word for word twice in a row (rotating variants) |
| L9 | P1 | Data questions answered by code: the in-stock catalogue (food only on request), the last orders (only after identity), price and stock |
| L10 | P1 | Personal remarks get a kind word, then the open question; off-topic questions are declined politely; abuse gets one apology and an offer of a person, a repeat closes the call (`ESCALATED`); a callback is never booked unless the retailer accepts it |
| L12 | P0 | Replayed live calls: "abhi mat, main baad mein baat karunga" at any pending question asks when to call ("baaki baad mein" still closes the list); a family or mood remark ("wife se ladai ho gaya") gets a kind word and the open offer again ("ho gaya" means "done" only in a short turn); "X nahi Y" is always a quantity correction, routed before the pending question; the last-orders answer ends with "any of these again?"; an insult at the agent or company ("tum log bekaar ho") is abuse; a brand-wide question keeps the offer and quotes no guessed price; with an LLM, a full sentence with no number at a quantity question goes to the LLM with the context pack |
| L11 | P1 | `text_msg` channel: an opening with a greeting, the due SKU and its quantity, and "reply STOP"; no recording notice; no silence prompts; no wording about the voice or the line; `opening=False` for a thread the retailer starts |

### System
| ID | P | Mechanism |
|---|---|---|
| E42 | P0 | Tool failure → apology, state preserved, callback offer, `system_failure` escalation |
| E43 | P0 | Invalid tool arguments or an unknown SKU → rejected by Pydantic validation and the resolver; the LLM is asked again or the agent clarifies |
| E44 | P1 | Call drop, hang-up or idle timeout → the open cart is stored as a draft (`NOT_PLACED`), stock holds are released, the call log is stored with outcome `DROPPED`, and the console gets `call.ended`; never auto-confirmed. After identity, an automatic retry is booked `business.retry_gap_min` (30 min) later inside the retailer's window (`CallbackTask`, reason `call_dropped`, pointing at the dropped call). The retry call offers the draft back right after identity; yes restores the lines with stock re-checked (read-back and confirmation still needed), no starts afresh. After `business.max_auto_retries` (2) automatic retries in a day, the task goes to a person. No retry for a drop during the opening or a console hang-up (D28). Tests: `test_E44_dropped_call_keeps_the_draft_and_books_a_retry`, `test_E44_next_call_offers_to_resume_and_never_auto_confirms`, `test_E44_declined_resume_starts_afresh`, `test_E44_no_retry_for_a_drop_in_the_opening_or_a_console_hang_up`, `test_E44_retries_after_the_daily_cap_go_to_a_person`, `test_E44_voice_hang_up_after_identity_books_a_retry`, `test_E44_console_hang_up_is_not_a_drop_and_books_no_retry`, `test_D26_hangup_message_ends_call_and_stores_log` |
| E45 | P1 | LLM outage → Gemini, then Sarvam started in parallel after 1.2 s (hedge, D24), then a scripted safe reply, a callback offer and a `system_failure` escalation; without a Gemini key Sarvam is the only LLM. Speech outage (D27): Sarvam STT sits in a `ServiceSwitcher` with Gemini (`gemini-3.1-flash-lite`, one request per utterance); the first connection, server, quota, rate-limit or key error moves the call to Gemini for good (at call start: 0.01 s after the refused connection). Sarvam TTS: an error, or no audio within 4 s of a line, makes Gemini TTS repeat the line and speak the rest of the call. Each failover sets the review flag `speech_failover:stt` or `speech_failover:tts` and sends `call.failover` to the console. Without a Gemini key, or when the backup fails too: the call ends as a system failure (D27): if the agent can still be heard it says one closing line; the call log gets outcome `SYSTEM_FAILURE`, a review flag `speech_outage:stt` or `speech_outage:tts`, an escalation and a callback owned by a person. Tests: `test_D24_hedge_slow_primary_lets_fallback_win`, `test_D24_hedge_failing_primary_starts_fallback_at_once`, `test_D24_FR12_hedge_both_fail_returns_none`, `test_E45_sarvam_unreachable_at_call_start_hands_over_and_the_call_still_starts`, `test_E45_failover_strategy_switches_only_on_provider_health_errors_and_never_back`, `test_E45_stt_failover_flags_the_call_and_tells_the_console`, `test_E45_no_audio_from_sarvam_tts_moves_the_call_to_gemini_and_repeats_the_line`, `test_E45_sarvam_tts_error_triggers_the_same_failover`, `test_E45_without_a_backup_a_silent_tts_never_hangs_the_call`, `test_E45_real_runner_a_call_nobody_can_hear_ends_as_a_system_failure`, `test_E45_losing_the_only_stt_ends_the_call_with_one_closing_line` |

## 6. Cases found in model measurements and voice tests

| ID | Case | Closest row | Mechanism |
|---|---|---|---|
| N01 | STT turns सात (7) into साथ ("with") and बीस (20) into बीज ("seed") | E09 | Homophone sets in the quantity normaliser; a quantity slot holding a homophone triggers a targeted question; digits in the read-back |
| N02 | Brand near-misses in transcripts: "Safola", "Saffona", "Libon", "निहाल", "Arashoot", "Set weight jam" | E18 | Phonetic resolver; confirm the resolved full name (keyterms off by default since 2026-12-09, N11) |
| N03 | The LLM says it has noted something without calling the tool | E43, E51 | Action-claim rail blocks and regenerates the reply |
| N04 | The LLM returns a tool call with an empty reply | CS05 | Speak the tool's `say_hint` |
| N05 | The LLM greets again in the middle of the call | - | Phase-aware greeting rail |
| N06 | "200 ml" in a complaint matches two recent transactions (R059: T00582 Parachute 200 ml, 8 Nov, 5 pieces; T00589 Advansed Aloe Vera 200 ml, 5 Nov, 4 pieces) | S3, E59 | Resolve the SKU first; history is quoted per SKU with its date |
| N07 | An alternative pack inherits the requested quantity ("500 ml ke 15" → "1 litre ke 15") | S2 | Never carry the quantity over; ask |
| N08 | 24 retailers buy only Saffola Gold 5 L, so "Saffola Gold" defaults to the wrong pack for them | E14 | The 1 L default applies only to retailers who buy only the 1 L; read back the pack |
| N09 | Sibling packs everywhere (bare "Parachute" is ambiguous for 90 of 97 callable retailers) | E18, CS12 | Clarify the family unless the immediately preceding mention resolves it; always say product + pack |
| N10 | At 300 ms of end-of-turn silence, Sarvam split "Haan ji, boliye" at the comma into two turns, and the second fragment arrived after the reply had started (2026-12-09, hosted call) | E34 | Silence on the hosted call raised to 450 ms (`endpointing.silence_ms_ws`); the barge-in gate ignores a short trailing fragment such as "Boliye." while the agent speaks |
| N11 | With the full 21-phrase keyterm list, Sarvam returned a slice of the hint list as the transcript (2026-12-09, live run) | E18 | Keyterms off by default (`STT_KEYTERMS=none`); without hints "Livon serum 100 ml के 12 piece भेज दीजिए।" was transcribed correctly; the phonetic resolver handles brand near-misses |
| N12 | The retailer says "hello?" or "haan ji" while the opening is still playing, on picking up | E01, E34 | The opening cannot be interrupted; speech during it is dropped and never counts as identity confirmation |
| N13 | The agent's own voice leaks from the phone's speaker back into its microphone | E33 | Echo guard (E33); phone browsers also apply their own echo cancellation |
| N14 | After the retailer says they are done ("bas"), the agent keeps suggesting products, or repeats the purpose line's pitch: the offline Gemini judge flagged "pushed upsell after the retailer said bas" in 3 of the 10 sample calls, and one repeated sentence (2026-12-09) | CS09, CS14 | After a done signal ("bas", "bas itna hi", "aur kuch nahi", "enough", "போதும்"), at most one more suggestion: the call's single cross-sell when a candidate exists, otherwise the top due replenishment item not already pitched in the purpose line. A "no" goes straight to the read-back; after an acceptance the existing rules apply. The purpose line's SKU is never re-pitched with the same sentence (`docs/design/BUSINESS_LOGIC.md` section 7). Tests: `test_CS14_at_most_one_offer_after_bas`, `test_CS14_purpose_sku_not_repitched` and `test_CS14_second_done_signal_goes_straight_to_read_back` (`tests/scenarios/test_call_scenarios.py`) |

## 7. P0 coverage

- **P0 rows:** CS01-CS19 (19), S1-S6 (6) and 36 of E01-E62.
- **Text mode:** every P0 row except E33 and E34 runs in text mode with a scripted LLM.
- **Voice:** E31, E33, E34, E36, E44 and E45 are tested on the voice processor with simulated frames (`tests/unit/test_voice_ws.py`, `tests/unit/test_voice_resilience.py`); E33 also runs as a whole call through the real pipeline (`tests/unit/test_voice_full_call.py`); the hosted flow is checked end to end with real providers by `scripts/e2e_live_demo.py`. Recorded-audio replay (planned for E31, E33, E34 and S1) is not built.
- **Language openings:** a parametrised text test covers all 97 callable retailers: opening, disclosure, identity question and read-back in each `Preferred_Language`.
- **User actions:** a live rehearsal of the surprise scenarios and native-speaker listen tests for each demo language.
