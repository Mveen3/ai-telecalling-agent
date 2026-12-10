# Evaluation guide: how to verify, and where the evidence is

How to check this submission with and without API keys, and a map from each evaluation parameter in the brief (Part E), each deliverable (Part B, section 5) and each requirement family to the code, tests and documents that cover it. Commands assume the setup from the README quickstart (`.venv` active, `pip install -e .` done).

## 1. Five-minute check

1. `pytest`: 1,429 tests pass offline with no keys and no network (no test calls a provider; the live checks are `scripts/preflight.py --online` and `scripts/e2e_live_demo.py`).
2. Read one complete call: [outputs/samples/01_hindi_full_order_R059.md](../../outputs/samples/01_hindi_full_order_R059.md) and its [order JSON](../../outputs/samples/01_hindi_full_order_R059.order.json).
3. Open [docs/evaluation/EVAL_REPORT.md](EVAL_REPORT.md): 270 of 270 scenario tests pass^3, engine time per turn, and the list of sample calls.
4. Look at the [screenshots](../screenshots) of the console and the retailer phone, or run the mock UI (section 2, step 4).

## 2. Verify without keys

| Step | Command or file | What to look for |
|---|---|---|
| 1. Test suite | `pytest` | 1,429 passed (2026-12-10). Scenario tests replay scripted retailers through the real engine on the rules path |
| 2. Sample calls | [outputs/samples/](../../outputs/samples) | Eleven transcripts (a full Hindi order, S1-S6, a cross-sell (CS14), a Tamil order, a stock limit (CS13) and the brief's example call replayed word for word), with order JSON for the nine that end in an order. [`audio/`](../../outputs/samples/audio) has the agent's side of one live call (43 s MP3) with its transcript |
| 3. Evaluation report | [docs/evaluation/EVAL_REPORT.md](EVAL_REPORT.md); regenerate with `python eval/run_eval.py --k 3` | Pass^3 per scenario test, engine latency, sample-call outcomes. The harness uses the rules path, so it needs no key |
| 4. Mock UI | `uvicorn telecaller.web.main:app --port 8000`, then http://localhost:8000/console?mock=1 and http://localhost:8000/retailer?mock=1 | The pages run their normal code against a built-in fake backend that replays calls recorded from the real engine (no audio). Add `&scene=call` to the console URL for a call in progress (with its pre-call brief) or `&scene=messages` for text threads; add `&scene=ringing`, `&scene=incall`, `&scene=ended` or `&scene=messages` to the retailer URL. The message threads in mock mode are scripted examples |
| 5. Real engine, no voice | The same server without `?mock=1`: **Text messages** (message a retailer, then reply from `/retailer` joined as that shop, or with the console's "Reply as the retailer (demo)"), **Call planner**, **Orders**, **Records** and **Insights** in the console (Orders and Insights download as Excel or CSV); or `python -m telecaller.channels.text_cli --retailer R059` | Type your own variant of a surprise scenario. Without LLM keys, an open-ended question gets a polite request to repeat instead of an answer, an ambiguous "call mat karna" gets a two-option question, and the pre-call brief is skipped; orders, stock, data questions ("11 hi kyon?"), complaints, callbacks and do-not-call work fully |
| 6. Data and business logic | `python scripts/audit_data.py`; `python scripts/business_logic_reference.py` | 83 data checks pass; worked examples for the planner, replenishment and cross-sell, which match `tests/fixtures/golden_business_logic.json` |

## 3. Verify with keys

Add keys to `.env` under the names in `.env.example`. `SARVAM_API_KEY` covers speech-to-text, the voices and the fallback LLM. `GEMINI_API_KEY` covers the main LLM when run locally, Assamese text-to-speech and the judge. Key values are never printed by any script.

| Check | Command | What passes (measured result, 2026-12-09 and 2026-12-10) |
|---|---|---|
| Keys and providers | `python scripts/preflight.py --online` | Key names present, the LLM plan (Gemini first, Sarvam hedged), the voices, one live Sarvam call and one live Gemini call |
| Voice pipeline | `python scripts/voice_ws_smoke.py` | A scripted phone opens the voice socket, hears the opening, speaks two retailer lines, gets a spoken reply to each and hangs up. Measured with the 300 ms end-of-turn silence used at the time: server turn latency 0.62 s (speech-to-text 0.51 s, engine 0.008 s); first agent audio 0.29 s after connect |
| Ring flow end to end | `python scripts/e2e_live_demo.py` (starts a local server); deployed: `E2E_PASSCODE=... python scripts/e2e_live_demo.py --base-url https://marico-gt-voice-agent.cloud.run` | 15 checks: sign-in, phone joins, console sees it, ring, voice hello, opening audio, two spoken turns with replies, cart update, a barge-in over the agent's line (the agent stops, the request is taken), hang-up seen by the console. Latest runs on a local server (two, 2026-12-10, after the barge-in change): 15/15; replies 0.74-0.92 s after the end of speech, including the 450 ms end-of-turn silence; the barge-in stopped the agent 0.61 s after the retailer started speaking (2.06-2.28 s before the change), and the request spoken over the agent was heard and answered. Against the deployed Cloud Run service (revision 00005, 2026-12-10): 15/15 on a cold and a warm run (the final revision 00006 also passed 15/15, warm: opening 0.38 s, replies 0.66/0.71 s, barge-in 0.50 s); warm: opening audio 0.34 s after answer, replies 0.69 s and 0.80 s, barge-in stop 0.55 s (cold: opening audio 2.36 s). The agent's audio is saved to `outputs/voice/e2e_agent.wav` |
| Voices | `python scripts/tts_audition.py` | Audio for both personas, plus native comparison voices, in 10 languages. Measured: 31/31 requests returned audio, p50 1.3 s per whole line. WAV files go to `outputs/voice/auditions/` for listen tests |
| Quality judge | `python eval/judge.py` | Scores of 1-5 for naturalness, language fit, task success, compliance and helpfulness per sample call, with reasons, in `outputs/eval/judge.md` and `judge.json`. Measured: mean 4.98 over the final 11 sample calls, no flags (2026-12-10; earlier runs: 4.96 before the single-question callback offer, and 4.94, 4.98 and 4.78 on the previous 10 samples, the last before the one-suggestion-after-"bas" change). Near-top scores from an uncalibrated judge are a reason for caution, not proof; report in [JUDGE_REPORT.md](JUDGE_REPORT.md). The judge is Gemini, the same model family as the agent's LLM, so it measures quality only; pass/fail comes from the deterministic tests |
| Live call on this laptop | `uvicorn telecaller.web.main:app --port 8000`; `/console` and `/retailer` in two windows, headset on | Join as R059, press **Call**, accept on the retailer page, and follow `docs/operations/DEMO_SCRIPT.md` |
| Local WebRTC call | `RETAILER_ID=R059 VOICE=sanchita python -m telecaller.channels.voice_webrtc -t webrtc`, then http://localhost:7860 | The same engine and voices over WebRTC, without the console |

## 4. Evaluation parameters (brief, Part E)

| Parameter | Evidence |
|---|---|
| **Working prototype and functional completeness** | Hosted ring flow: `src/telecaller/web/`, `channels/voice_ws.py`, the console and retailer pages in `ui/`; end-to-end test with real providers `scripts/e2e_live_demo.py` (15/15); local WebRTC call `channels/voice_webrtc.py`; text messages on the same engine `messaging/` (`tests/unit/test_messaging.py`); command-line text simulator `channels/text_cli.py`; sample calls with order JSON in `outputs/samples/`; scenario suite `tests/scenarios/` (270 of 270 pass^3); `docs/screenshots/`; demo video (README) |
| **Conversation quality and naturalness** | Templates in 11 languages with speaker-gender markers `dialogue/templates.py` (`tests/unit/test_persona_templates.py`): Hindi, English and Tamil written by hand, the other eight drafted by Gemini into `dialogue/phrasebook.py` and pending a native listen test (`tests/unit/test_phrasebook.py`); a voice per call, Sanchita or Aditya, one persona across languages (ADR 0019); language policy `dialogue/language.py` (`test_S1_*`); barge-in on partial transcripts (0.61 s), echo guard and an opening that cannot be interrupted `channels/dialogue_processor.py` (`test_E33_*`, `test_E34_*`, `tests/unit/test_voice_barge_in.py`); questions about the shop's own data answered by code (`test_live_feedback.py`); 450 ms end-of-turn silence on the hosted call; LLM judge scores (`eval/judge.py`) |
| **Business logic and personalisation** | `docs/design/BUSINESS_LOGIC.md` (formulas, worked examples on real IDs); planner, recommender, features and quantities in `src/telecaller/domain/`; golden fixture reproduced exactly `tests/unit/test_business_logic_golden.py`; independent recomputation in `docs/evaluation/DATA_AUDIT.md` section 8; the console's call planner with "why now" reasons; the pre-call brief (`dialogue/brief.py`, `tests/unit/test_call_brief.py`) |
| **Technical architecture and integration** | `docs/design/ARCHITECTURE.md` (decisions D01-D31; hosted demo in section 2.16); `docs/operations/DEPLOYMENT.md`; `docs/design/MESSAGING.md`; `docs/adr/` (0001-0025); LLM providers and the hedged chain `providers/llm.py` (`tests/unit/test_llm_chain.py`); order schema `docs/order.schema.json`; idempotent mock OMS `api/console_api.py` (`test_FR11_oms_*`); repository interface `data/repository.py`; console sign-in, presence and event bus in `web/` (`test_web_auth.py`, `test_live_calls.py`) |
| **Exception handling and reliability** | `docs/design/EDGE_CASES.md` (every CS, S and E case with its mechanism); order invariants (section 6); understanding ladder and escalation packets (`test_CS18_*`, `test_E62_*`); LLM hedge and scripted fallback (`test_D24_hedge_*`, `test_D24_FR12_hedge_both_fail_returns_none`); ring timeout, decline, busy and do-not-call refusals (`tests/unit/test_live_calls.py`); a "not now" never recorded as do-not-call, and the do-not-call admin with its audit trail (`test_C1_*`, `tests/unit/test_dnc_admin.py`); output rails `dialogue/rails.py` |
| **Commercial thinking and scalability** | `docs/business/IMPACT.md` (KPIs, unit economics, sensitivity, pilot design); `docs/business/ROADMAP.md` (capacity for 5 lakh outlets a day, compliance, operations); `docs/operations/DEPLOYMENT.md` section 7 (from the one-instance demo to production) |

## 5. Deliverables (brief, Part B, section 5)

| Deliverable | Where |
|---|---|
| A. Working prototype | Code in `src/telecaller/`; README quickstart; `outputs/samples/`; `docs/screenshots/`; demo video and hosted URL (README, added at submission) |
| B. Product and technology architecture | `docs/design/ARCHITECTURE.md`, `docs/design/MODEL_SELECTION.md`, `docs/operations/DEPLOYMENT.md`, `docs/adr/`; scale in `docs/business/ROADMAP.md` |
| C. Business logic | `docs/design/BUSINESS_LOGIC.md`, `scripts/business_logic_reference.py`, `tests/fixtures/golden_business_logic.json` |
| D. Business impact assessment | `docs/business/IMPACT.md` |
| E. Future roadmap | `docs/business/ROADMAP.md` |

## 6. Where each requirement is tested

Test names carry the requirement ID (`test_<ID>_<behaviour>`), so `pytest -k CS13` runs the tests for one requirement. The full register with priorities is `docs/evaluation/REQUIREMENTS.md`.

| Requirement family | Tests |
|---|---|
| S1-S6 surprise scenarios | `tests/scenarios/test_surprise_scenarios.py` |
| CS01-CS19 call scenarios, E19, E56 and the 97-retailer opening test (`test_P0_*`) | `tests/scenarios/test_call_scenarios.py` |
| Hosted call: phone presence, ring, decline, timeout, do-not-call refusal, voice socket (FR-01, FC-01, FC-11, E02) | `tests/unit/test_live_calls.py`, `tests/unit/test_voice_ws.py`, `tests/unit/test_web_auth.py`, `tests/unit/test_ui_audio_js.py` (microphone released on hang-up; skipped without Node) |
| Persona, AI disclosure naming the agent, gender-aware lines (FR-02, FR-03) | `tests/unit/test_persona_templates.py` |
| Barge-in, echo guard, speech during the opening (E33, E34) | `tests/unit/test_voice_ws.py`; a whole call through the real pipeline: `tests/unit/test_voice_full_call.py` |
| Silence re-prompts, dropped calls, retries and resume, opt-out during the opening, speech failover (E31, E44, E45, C-1) | `tests/unit/test_voice_resilience.py`, `tests/unit/test_speech_failover.py`, `tests/scenarios/test_edge_cases.py` |
| Pre-call warnings and the audited override (E03, C-2) | `tests/unit/test_api.py`, `tests/unit/test_live_calls.py`, `tests/unit/test_voice_resilience.py` |
| Assamese voice and its fallback (E36) | `tests/unit/test_gemini_tts.py`, `tests/unit/test_voice_ws.py` |
| LLM chain: Gemini on AI Studio and Vertex, hedged Sarvam, both-fail fallback (D05, D24, FR-12) | `tests/unit/test_llm_chain.py` |
| Judge parsing and scoring (D18) | `tests/unit/test_judge.py` |
| Order JSON and the mock OMS (FR-11), review queue (E62) | `tests/unit/test_api.py`, `tests/unit/test_order_and_callbacks.py` |
| Order invariants | `tests/unit/test_order_and_callbacks.py` (I1, I2, I2b, I5-I8, I10), `tests/unit/test_catalog.py` (I3), `tests/unit/test_quantity.py` (I4), `tests/unit/test_data_layer.py` (I2b: holds from other calls and earlier orders reduce the stock on offer) |
| Quantities and units, homophones, colloquial expressions (FR-07, CS11, E07-E13) | `tests/unit/test_quantity.py` (`test_FR07_quantity_expressions` covers 55 expressions) |
| Product resolution and ambiguity sets (CS12, D21, E14, E16, E18) | `tests/unit/test_catalog.py` |
| Data layer and audit numbers (A01, A08, E26) | `tests/unit/test_data_layer.py` |
| Planner, replenishment, cross-sell and sanity limits against the golden fixture (I5) | `tests/unit/test_business_logic_golden.py` |
| Opt-outs ("not now" vs do-not-call), requested callbacks, data questions, S4 corrections and other phrasing from live tests (C-1, C-2, FR-04, FR-07, S4) | `tests/scenarios/test_live_feedback.py`, `tests/scenarios/test_phrasing_regressions.py` |
| Do-not-call admin: allow calls again, mark do not call, audit trail, newest decision wins (C-3) | `tests/unit/test_dnc_admin.py` |
| Text messages: threads, replies hours later, orders by text, STOP, outreach rules, each phone sees only its own shop, input limits, sign-in, live push (MSG01-MSG09) | `tests/unit/test_messaging.py` |
| Pre-call brief: lead product must be a code candidate, numbers grounded, background run and cache, failure never blocks the call (FR-07) | `tests/unit/test_call_brief.py` |
| Spoken lines in eight machine-drafted languages: coverage, placeholders, gender markers, unit words, callback times, the draft validator (FR-03, C-1) | `tests/unit/test_phrasebook.py` |
| Barge-in on partial transcripts, early-stop rule, no-response timer (E31, E33, E34, D08) | `tests/unit/test_voice_barge_in.py` |
| Insights and Excel/CSV exports, ringtones | `tests/unit/test_insights_exports.py`, `tests/unit/test_ringtones.py` |

## 7. Surprise scenarios at a glance

| Scenario | Tests | Sample call |
|---|---|---|
| S1 Hindi → English | `test_S1_switches_to_english_on_first_full_sentence`, `test_S1_implicit_switch_without_request`, `test_S1_hinglish_with_english_words_stays_hindi` | [02_S1_hindi_to_english_R059.md](../../outputs/samples/02_S1_hindi_to_english_R059.md) |
| S2 Out-of-stock request | `test_S2_out_of_stock_request_gets_alternative_and_demand_gap`, `test_S2_quantity_not_carried_to_alternative` | [03_S2_out_of_stock_R059.md](../../outputs/samples/03_S2_out_of_stock_R059.md) |
| S3 Complaint about a previous order | `test_S3_complaint_grounded_in_transaction_and_escalated` | [04_S3_complaint_R059.md](../../outputs/samples/04_S3_complaint_R059.md) |
| S4 Quantity change midway | `test_S4_midway_quantity_change_reflected_in_final_order` | [05_S4_quantity_change_R059.md](../../outputs/samples/05_S4_quantity_change_R059.md) |
| S5 "10 boxes" | `test_S5_ten_boxes_clarified_before_any_line` | [06_S5_boxes_R059.md](../../outputs/samples/06_S5_boxes_R059.md) |
| S6 Refusal, then callback | `test_S6_refusal_then_callback_task_created_no_order` | [07_S6_refusal_callback_R059.md](../../outputs/samples/07_S6_refusal_callback_R059.md) |

The lines to say for each scenario in a live call, and what the console shows, are in [docs/operations/DEMO_SCRIPT.md](../operations/DEMO_SCRIPT.md) section 5.
