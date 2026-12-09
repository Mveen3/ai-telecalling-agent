# AI telecalling agent for Marico's General Trade retailers

A voice AI agent that phones kirana retailers in their own language, says it is an AI, checks it is speaking to the right shop, recommends Marico products from that shop's own purchase history, checks stock at the shop's mapped distributor, and captures a read-back-confirmed order as structured JSON for an order-management system. It handles complaints, callbacks, do-not-call requests and hand-offs to a human. One dialogue engine drives the hosted phone call, a local browser call, a text simulator and the test suite.

**Demo video:** _link added at submission_ · **Try it live:** _URL added after deployment_ (the console passcode is sent with the submission, never stored in this repository) · **Sample calls without any API key:** [`outputs/samples/`](outputs/samples/) (Hindi, English, Tamil; transcripts and order JSON) and a 43-second [audio clip](outputs/samples/audio/) of the agent in a live call

## How the live demo works

The Marico team rings a retailer's phone from a web console, and the retailer talks to the agent on that phone. No telephone numbers are used: the ring is a message to the retailer page open on the phone, and the audio travels over a secure WebSocket.

1. **The retailer joins.** On a phone, open `/retailer`, pick a shop from the synthetic dataset (for example R059, Sharma Agency, Patna) and keep the screen on. The phone shows as online in the console.
2. **Marico calls.** In `/console` (shared passcode), choose the agent's voice, Sanchita (female) or Aditya (male), and press **Call**. The server checks the do-not-call list and the calling hours, and sends the phone a single-use ring token. Outside the retailer's preferred calling window, or within two days of a completed call, the console first asks to confirm ("Call anyway"), and the override is recorded on the call log.
3. **The phone rings.** A full-screen incoming call with ringtone and vibration. The ring expires after 30 seconds; a decline or a missed ring is recorded on the console.
4. **They talk.** The agent greets the retailer in the shop's language, says it is an AI, gives the recording notice, says how to stop such calls and asks whether it is speaking to the right shop. The phone shows captions and the order. The console shows the call phase, transcript, cart, events, latency and the confirmed order JSON as the call happens. Either side can hang up.

<p>
  <img src="docs/screenshots/phone-incoming-call.png" alt="Retailer phone: full-screen incoming call from Marico's AI sales assistant Sanchita, calling Sharma Agency, with Decline and Accept buttons" width="240">
  <img src="docs/screenshots/phone-in-call.png" alt="Retailer phone during the call: Hindi captions, the call at the read-back step, and the order with two lines totalling 2,100 rupees" width="240">
</p>

<img src="docs/screenshots/console-live-call-light.png" alt="Marico console during a live call with R059 Sharma Agency: phase stepper at read-back, Hindi transcript, cart with Parachute Coconut Oil 200 ml x 10 and Livon Serum 50 ml x 15 totalling 2,100 rupees, and the event list">

_Screenshots taken in mock mode (`?mock=1`), which replays calls recorded from the real dialogue engine. Also: [console in the dark theme](docs/screenshots/console-live-call-dark.png), [landing page](docs/screenshots/landing.png), [call planner with "why now" reasons](docs/screenshots/console-call-planner.png), [insights](docs/screenshots/console-insights.png)._

## How it works

```mermaid
flowchart LR
    PHONE["Retailer phone browser"] -->|"voice WebSocket, 16 kHz audio"| STT["Sarvam saaras:v4 speech-to-text"]
    STT --> ENG["Dialogue engine: phases and rules first, Gemini gemini-3.6-flash for open turns, Sarvam LLM as hedged fallback"]
    TXT["Text simulator"] --> ENG
    ENG <--> DOM["Domain: SKU resolver, quantities, stock, cart, recommender, planner"]
    ENG --> TTS["Sarvam Bulbul v4 Flash persona, Gemini TTS for Assamese"]
    TTS -->|"24 kHz audio"| PHONE
    ENG -->|"live feed WebSocket"| CON["Marico console"]
    CON -->|"Call: single-use ring token"| PHONE
    ENG --> REC[("SQLite records")]
    REC --> OMS["Mock OMS API and console views"]
```

- **The LLM talks, the code decides.** Prices, stock, quantities, order state and policy live in tested Python. Every number the agent speaks comes from code. Every state-changing reply is a template filled by code.
- **Rules first, LLM last.** Do-not-call, a request for a person, complaints, refusals, yes/no at the read-back and order lines ("Parachute 500 ml ke 15") are handled by deterministic code with no LLM latency. Only a clear yes confirms an order: a hedge, a question or "ek minute" at the read-back ("theek hai, kal batata hoon", "haan par rate kya hai?") is answered or re-asked, never taken as a yes; the same rule guards the identity check, so "ho sakta hai, aap kaun?" hears who is calling and no purchase history. The LLM handles only open-ended turns, behind output rails that block invented numbers and false "noted" claims. It is Gemini `gemini-3.6-flash`; if Gemini has not answered within 1.2 s, Sarvam `sarvam-105b-conversations` starts in parallel and the first valid answer wins. If both fail, the agent gives a scripted safe reply and offers a callback.
- **Never guess.** Unclear speech gets a repeat request. "10 boxes" is clarified (no box size exists in the data). An ambiguous "Parachute small bottle" gets a choice. A new quantity with no change words is confirmed before anything changes. Two failed clarifications go to a human review queue.
- **Calls that go wrong recover.** Silence gets two re-prompts, then a retry is booked and the call closes politely. A call that drops after identity books a retry that offers the unconfirmed order back (never auto-confirmed). If Sarvam's speech-to-text or voice fails during a call, Gemini takes over for the rest of it, and the call is flagged for review; if no speech path is left, the call ends as a system failure and a person calls back.
- **Explainable recommendations.** After the retailer agrees to talk, the agent proposes the most overdue SKU with a quantity from the shop's own history ("Livon Serum 50 ml ke 11 bhej doon?"); a brand mention ("Parachute ka stock kam hai") gets the last quantities of that brand's packs. One suggestion per call rides on the first captured line, grounded in the shop's history, and its first "no" leads straight to the read-back. Out-of-stock requests get a close substitute, and the quantity is asked again, never carried over. "10 litre" of a 1-litre pack is 10 packs. See [docs/BUSINESS_LOGIC.md](docs/BUSINESS_LOGIC.md).

## Quickstart

```bash
python3 -m venv .venv && source .venv/bin/activate && pip install -r requirements.txt -r requirements-dev.txt && pip install -e .
pytest                                          # offline test suite, no keys
uvicorn telecaller.web.main:app --port 8000     # then open http://localhost:8000/console and http://localhost:8000/retailer
```

- **Without any key:** http://localhost:8000/console?mock=1 and http://localhost:8000/retailer?mock=1 replay recorded engine calls in the browser (no audio). Without `?mock=1`, the console's planner, records and text simulator run on the real engine with no keys; open-ended questions then get a request to repeat instead of an LLM answer.
- **Voice call on this laptop:** copy `.env.example` to `.env` and add `SARVAM_API_KEY` (speech). `GEMINI_API_KEY` is optional: without it, open turns use the Sarvam LLM, and Assamese lines are spoken by the Bengali voice with a review flag. Open `/retailer` and `/console` in two browser windows and use a headset. The microphone works on the laptop because `localhost` counts as a secure origin; a phone needs HTTPS (the Cloud Run URL or a tunnel).
- **Console sign-in** is off while `CONSOLE_PASSCODE` in `.env` is empty, and required once it is set.

Python 3.12+ (developed on 3.14).

## Other commands

`make help` lists one-word shortcuts for the commands below (`make test`, `make run`, `make e2e`, `make image`, ...).

| What | Command |
|---|---|
| Text simulator (you play the retailer; no key) | `python -m telecaller.channels.text_cli --retailer R059` |
| Evaluation report (scenario pass^k, sample calls) | `python eval/run_eval.py --k 3` (writes `docs/EVAL_REPORT.md` and `outputs/samples/`) |
| LLM judge (quality scores of the sample calls) | `python eval/judge.py` (writes `outputs/eval/judge.md`) |
| Pre-demo checks (key names, LLM plan, voices, live Sarvam and Gemini calls) | `python scripts/preflight.py --online` |
| End-to-end test of the ring flow with real providers | `python scripts/e2e_live_demo.py` (starts a local server); against a deployment: `E2E_PASSCODE=... python scripts/e2e_live_demo.py --base-url https://<service>.run.app` |
| Voice pipeline smoke test | `python scripts/voice_ws_smoke.py` |
| Voice audition (both personas, 10 languages) | `python scripts/tts_audition.py` |
| Local WebRTC call (one retailer, no console) | `RETAILER_ID=R059 VOICE=sanchita python -m telecaller.channels.voice_webrtc -t webrtc`, then open http://localhost:7860 |
| Reset demo data | `python scripts/reset_demo_state.py` |
| Data audit (83 checks) | `python scripts/audit_data.py` |
| Rebuild the `?mock=1` preview data from the real engine | `python scripts/build_mock_data.py` |
| Build the Cloud Run image locally (the same context a deploy uploads) | `make image` (`scripts/stage_build_context.sh build/context && docker build build/context`) |
| Deploy to Google Cloud Run | `PROJECT_ID=<id> ./scripts/deploy_gcp.sh` |

## Deploy

The hosted demo is one Google Cloud Run service in `asia-south1` (Mumbai), limited to one instance because online phones, rings and live calls are held in memory. It serves the landing page, the Marico console behind a shared passcode, the retailer phone app, the live WebSockets, the console API and the mock OMS. Audio goes over WebSockets because Cloud Run accepts no inbound UDP, which WebRTC media needs. Keys live in Secret Manager, and Gemini runs through Vertex AI with the service account's credentials, at location `global`, where pay-as-you-go Gemini Flash is offered. `PROJECT_ID=<id> ./scripts/deploy_gcp.sh` enables the APIs, creates a service account with only the roles it needs, copies the keys from `.env` into Secret Manager, builds the image from the `Dockerfile`, deploys it and prints the URL. Steps, checks, costs, teardown and the production path: [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md).

## Results (measured 2026-12-08 to 2026-12-10)

| Measure | Result | Evidence |
|---|---|---|
| Automated tests | 1,216 pass, offline, no keys | `pytest` |
| Scenario tests: S1-S6, CS01-CS19, key edge cases, the 97-retailer opening test, and other phrasings of ordinary replies (hedges at the read-back, box words, "aur kuch nahi chahiye", opt-outs, complaints such as "5 ki jagah 3 aaye", callback times, the brief's example call word for word, "kuch aur" at the read-back) | 226 of 226 pass^3 (every one of 3 runs passes) | [docs/EVAL_REPORT.md](docs/EVAL_REPORT.md), [`tests/scenarios/test_phrasing_regressions.py`](tests/scenarios/test_phrasing_regressions.py) |
| Every callable retailer (97) opens, discloses and verifies identity in its language | pass | `test_P0_every_callable_retailer_opens_in_its_language` |
| Hosted ring flow end to end (local server, real Sarvam and Gemini, scripted phone and console) | 15 of 15 checks pass (latest run, 2026-12-10). Opening audio 0.58 s after answer. First reply audio 0.65 s and 0.72 s after the retailer stopped speaking, including the 450 ms end-of-turn silence. "Livon serum 100ml के 12 piece भेज दीजिए।" put P012 x 12 in the cart. Barge-in: the agent's audio stopped 2.06 s after the retailer started "रुको, Saffola Gold एक लीटर के पाँच भी जोड़ दो।" over it, and the request was taken (heard as "Safola Gold 1 L", resolved to P006 x 5) | `scripts/e2e_live_demo.py` |
| Engine time per turn (rules path) | p50 0.6 ms, p95 1.2 ms | [docs/EVAL_REPORT.md](docs/EVAL_REPORT.md) |
| LLM tool calling (25 Hinglish/Tamil cases, paid tier) | `gemini-3.6-flash` (thinking `minimal`) 22/25, p50 0.81 s, p95 0.90 s; the Sarvam fallback scored 20/25 in the same session | [docs/MODEL_SELECTION.md](docs/MODEL_SELECTION.md) section 9.1 |
| Voices (Bulbul v4 Flash, production opening line, 10 languages) | 31 of 31 requests (both personas plus native comparison voices) returned audio; p50 1.3 s per whole ~10 s line (Bulbul v3: 5.8 s) | [docs/MODEL_SELECTION.md](docs/MODEL_SELECTION.md) section 9.2 |
| Speech-to-text (synthetic test audio) | language identified 36/36, incl. 8 kHz audio with noise; p50 0.46 s | [docs/MODEL_SELECTION.md](docs/MODEL_SELECTION.md) section 4.2 |
| LLM judge on the 11 sample calls | Mean **5.0 of 5** on all five criteria, no flags, in one run on the current samples (2026-12-10, [docs/JUDGE_REPORT.md](docs/JUDGE_REPORT.md)). Earlier runs on the previous 10 samples scored 4.94, 4.98 and 4.78; the 4.78 run flagged suggestions after the retailer said "bas" and led to the single-suggestion rule ([docs/BUSINESS_LOGIC.md](docs/BUSINESS_LOGIC.md) section 7). A top score from one run cannot separate small differences, and the judge is Gemini `gemini-3.6-flash`, the same model family as the agent's LLM, so it is a quality score only: pass/fail comes from the deterministic tests | `python eval/judge.py` |
| Cost per 3-minute call (estimate: speech, LLM and voice; no telephony) | Rs 5.69-7.19 at Gemini prices through 2026-12-31; Rs 6.52-9.54 from 2027-01-01. Hosting is a fixed cost, not a cost per call | [docs/MODEL_SELECTION.md](docs/MODEL_SELECTION.md) section 5 |
| Golden business-logic fixture | reproduced exactly; independently recomputed | `tests/unit/test_business_logic_golden.py` |

## Requirement traceability

Code paths are relative to `src/telecaller/`.

| Requirement (brief) | Code | Tests |
|---|---|---|
| Call proactively; when to call (planner) | [`domain/planner.py`](src/telecaller/domain/planner.py) | `test_DLC_planner_matches_golden_fixture` |
| Speak the retailer's language; switch language (S1) | [`dialogue/language.py`](src/telecaller/dialogue/language.py), [`dialogue/templates.py`](src/telecaller/dialogue/templates.py) | `test_S1_*`, `test_P0_every_callable_retailer_opens_in_its_language` |
| Recommend from history; how much | [`domain/recommender.py`](src/telecaller/domain/recommender.py), [`domain/features.py`](src/telecaller/domain/features.py) | `test_DLC_replenishment_matches_golden_fixture`, `test_D20_suggested_qty_exact_arithmetic` |
| Check distributor stock; out-of-stock request (S2) | [`domain/order.py`](src/telecaller/domain/order.py), [`data/repository.py`](src/telecaller/data/repository.py) (`available_now`) | `test_S2_*`, `test_CS13_*`, `test_I2b_*` |
| Cross-sell and upsell | [`domain/recommender.py`](src/telecaller/domain/recommender.py) (`cross_sell_candidates`) | `test_CS14_*`, `test_FR08_*`, `test_DLC_cross_sell_tier_order_*` |
| Understand quantities and units ("10 boxes", S5) | [`domain/quantity.py`](src/telecaller/domain/quantity.py) | `test_FR07_quantity_expressions` (55 expressions), `test_S5_*`, `test_CS07_*` |
| Resolve products ("small bottle") | [`domain/catalog.py`](src/telecaller/domain/catalog.py) | `test_CS12_*`, `test_E18_*` |
| Change quantities midway (S4) | [`domain/order.py`](src/telecaller/domain/order.py), [`dialogue/engine.py`](src/telecaller/dialogue/engine.py) | `test_S4_*`, `test_CS04_*`, `test_E56_*` |
| Read back and confirm; structured order JSON | [`domain/order.py`](src/telecaller/domain/order.py), [`domain/outcomes.py`](src/telecaller/domain/outcomes.py), [`docs/order.schema.json`](docs/order.schema.json) | `test_I6_*`, `test_CS17_*`, `test_FR11_*` |
| Complaints about a previous order (S3) | [`dialogue/engine.py`](src/telecaller/dialogue/engine.py) (`_complaint`) | `test_S3_*`, `test_CS06_*` |
| Refusal, busy, callback (S6) | [`dialogue/engine.py`](src/telecaller/dialogue/engine.py), [`domain/callback_time.py`](src/telecaller/domain/callback_time.py) | `test_S6_*`, `test_CS02_*`, `test_E38_*` |
| Do-not-call; human hand-off; escalation queue | [`dialogue/understanding.py`](src/telecaller/dialogue/understanding.py), [`api/console_api.py`](src/telecaller/api/console_api.py) | `test_CS16_*`, `test_CS10_*`, `test_E62_*`, `test_E02_do_not_call_retailer_is_never_rung` |
| Integrate with an OMS; no overselling between parallel calls | [`domain/oms.py`](src/telecaller/domain/oms.py) (`submit_order`: every confirmed order is handed over, idempotent per key), [`api/console_api.py`](src/telecaller/api/console_api.py) (`POST /oms/v1/orders`, same function), [`domain/order.py`](src/telecaller/domain/order.py) (stock re-checked at confirmation, `STOCK_CHANGED`) | `test_FR11_oms_*`, [`tests/unit/test_stock_oms_web.py`](tests/unit/test_stock_oms_web.py) |
| Hosted outbound call: ring a phone, voice over WebSocket | [`web/`](src/telecaller/web/) (`routes.py`, `presence.py`, `auth.py`), [`channels/voice_ws.py`](src/telecaller/channels/voice_ws.py) | [`tests/unit/test_live_calls.py`](tests/unit/test_live_calls.py), [`tests/unit/test_voice_ws.py`](tests/unit/test_voice_ws.py), [`tests/unit/test_web_auth.py`](tests/unit/test_web_auth.py), [`scripts/e2e_live_demo.py`](scripts/e2e_live_demo.py) (real providers, 15/15) |
| Live console: captions, phase, cart, order JSON | [`web/events.py`](src/telecaller/web/events.py), [`dialogue/snapshot.py`](src/telecaller/dialogue/snapshot.py), [`ui/console.html`](src/telecaller/ui/console.html) | `test_FC11_text_call_returns_and_publishes_snapshots`, `test_D26_console_socket_needs_cookie_and_same_origin` |
| Natural turn-taking: barge-in gate, echo guard, uninterruptible opening (an opt-out still stops it) | [`channels/dialogue_processor.py`](src/telecaller/channels/dialogue_processor.py) | `test_E33_full_call_barge_in_stops_the_agent_and_backchannels_do_not` (whole call through the real pipeline), `test_E33_*`, `test_E34_speech_during_opening_and_backchannels_are_not_turns`, `test_C1_opt_out_during_the_opening_stops_it_and_ends_the_call` |
| Silence, dropped calls, automatic retries and resuming an unconfirmed order | [`dialogue/engine.py`](src/telecaller/dialogue/engine.py) (`handle_silence`, `close_dropped`, `_offer_resume`), [`channels/dialogue_processor.py`](src/telecaller/channels/dialogue_processor.py) (no-response timer) | `test_E31_*`, `test_E44_*` |
| Backup speech providers when Sarvam fails during a call | [`speech/failover.py`](src/telecaller/speech/failover.py), [`speech/gemini_stt.py`](src/telecaller/speech/gemini_stt.py), [`channels/dialogue_processor.py`](src/telecaller/channels/dialogue_processor.py) (TTS watchdog) | [`tests/unit/test_speech_failover.py`](tests/unit/test_speech_failover.py), `test_E45_*` |
| Pre-call checks for calls started by hand (warning, audited override) | [`domain/planner.py`](src/telecaller/domain/planner.py) (`precall_check`) | `test_E03_*` |
| Voice personas and gender-aware lines | [`dialogue/templates.py`](src/telecaller/dialogue/templates.py) (`⟪f\|m⟫` markers), [`channels/dialogue_processor.py`](src/telecaller/channels/dialogue_processor.py) (`plan_tts`), [`speech/gemini_tts.py`](src/telecaller/speech/gemini_tts.py) | [`tests/unit/test_persona_templates.py`](tests/unit/test_persona_templates.py), `test_D25_plan_tts_uses_preset_persona_for_bulbul_languages`, `test_E36_*` |
| LLM chain with hedged fallback | [`providers/llm.py`](src/telecaller/providers/llm.py) | [`tests/unit/test_llm_chain.py`](tests/unit/test_llm_chain.py) (`test_D24_hedge_*`, `test_D24_FR12_hedge_both_fail_returns_none`) |

The full register (145 requirements with priorities and planned tests) is [docs/REQUIREMENTS.md](docs/REQUIREMENTS.md). [docs/EVALUATION_GUIDE.md](docs/EVALUATION_GUIDE.md) maps each evaluation parameter and deliverable to its evidence.

## Documents

- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md): architecture, the reasons for each choice (decisions D01-D28), latency budget, failure modes (deliverable B)
- [docs/BUSINESS_LOGIC.md](docs/BUSINESS_LOGIC.md): when to call, what, how much, cross-sell, escalation, with worked examples (deliverable C)
- [docs/IMPACT.md](docs/IMPACT.md): business impact and unit economics (deliverable D)
- [docs/ROADMAP.md](docs/ROADMAP.md): pilot to production, and 5 lakh outlets a day (deliverables B and E)
- [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md): the hosted demo on Google Cloud Run, costs, teardown and the production path
- [docs/adr/](docs/adr/README.md): decision records 0001-0022; the latest are [0020](docs/adr/0020-hosted-demo-cloud-run-websocket-ring.md) (hosted demo on Cloud Run), [0021](docs/adr/0021-speech-failover.md) (Gemini takes over when Sarvam speech fails during a call) and [0022](docs/adr/0022-silence-drops-and-precall-checks.md) (silence, dropped calls and pre-call checks)
- [docs/EDGE_CASES.md](docs/EDGE_CASES.md), [docs/MODEL_SELECTION.md](docs/MODEL_SELECTION.md), [docs/DATA_AUDIT.md](docs/DATA_AUDIT.md), [docs/EVAL_REPORT.md](docs/EVAL_REPORT.md), [docs/DEMO_SCRIPT.md](docs/DEMO_SCRIPT.md), [docs/ASSUMPTIONS.md](docs/ASSUMPTIONS.md), [docs/EVALUATION_GUIDE.md](docs/EVALUATION_GUIDE.md), [docs/REQUIREMENTS.md](docs/REQUIREMENTS.md)

## Repository layout

```
src/telecaller/  config.py · data/ (loader, schemas, SQLite repository) · domain/ (features, recommender, planner,
                 catalog, quantity, order, callback_time, outcomes) · dialogue/ (engine, understanding, language,
                 templates, rails, prompts, snapshot) · providers/llm.py (Gemini, Sarvam, hedged chain)
                 channels/ voice_ws.py (hosted call over WebSocket) · voice_webrtc.py (local call) ·
                           dialogue_processor.py (shared Pipecat processor: barge-in, echo guard, voices) · text_cli.py
                 speech/gemini_tts.py (Assamese voice) · web/ (app, routes, auth, presence, events)
                 api/console_api.py (console REST API, mock OMS) · ui/ (index.html landing, console.html,
                 retailer.html, assets/)
tests/           unit/ (data, domain, API, web, voice, LLM chain, personas) · scenarios/ (S1-S6, CS01-CS19) · fixtures/
eval/            spikes/ (model measurements) · run_eval.py · judge.py
scripts/         preflight.py · e2e_live_demo.py · voice_ws_smoke.py · tts_audition.py · deploy_gcp.sh ·
                 stage_build_context.sh · reset_demo_state.py · audit_data.py · business_logic_reference.py ·
                 export_order_schema.py · build_mock_data.py
docs/            architecture, business logic, edge cases, impact, roadmap, deployment, adr/, screenshots/
config/          settings.yaml (thresholds, providers, voices, endpointing, clocks)
data/            Marico_Synthetic_Data.xlsx (the synthetic workbook, read-only)
outputs/samples/ sample transcripts and order JSON; audio/ holds one live-call clip (other runtime outputs are git-ignored)
Dockerfile       the Cloud Run image (uvicorn telecaller.web.main:app); .dockerignore is an allowlist
Makefile         shortcuts for the commands above (make help)
```

## Known limitations

- The hosted demo needs the owner's Google Cloud deployment (project, billing, `gcloud` sign-in). Until it is deployed, the app runs locally and the "Try it live" link above is empty.
- Capacity of the demo: one process takes at most 3 calls at once (`web.max_concurrent_calls`), and every call starts from a click in the console; nothing dials the call plan or the callback tasks automatically. The dialer, scheduler and multi-instance design are on the roadmap ([docs/ROADMAP.md](docs/ROADMAP.md) sections 2-3).
- One Cloud Run instance: online phones, rings and live calls are held in memory. SQLite sits in `/tmp` and is re-seeded from the workbook on every start, so records are lost on a restart. The production path (Redis, Pub/Sub, Cloud SQL, SSO) is in [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md) section 7.
- Speech recognition was measured on synthetic voices, and the voices were checked by vendor audition and latency only. Native-speaker listen tests per language and real retailer audio are pending.
- Assamese is spoken with Gemini TTS until Sarvam enables `as-IN` (beta access). Without a Gemini key, the Bengali voice reads the Assamese lines and the call is flagged for review.
- No real phone lines: Indian providers give Indian numbers only after KYC of a registered business, so the ring reaches only a phone that has the retailer page open; the telephony adapter is designed but not built ([docs/ROADMAP.md](docs/ROADMAP.md) section 2).
- Full spoken templates exist for Hindi, English and Tamil. The other eight languages have native templates for the opening, the order question, line acknowledgements, the read-back, confirmation and closing; their clarification and suggestion lines fall back to English, and open-ended turns go to the LLM.
- The backup speech providers need `GEMINI_API_KEY`. The backup speech-to-text transcribes each utterance after it ends, so after a failover each reply comes about 1.5-2 s later, and the backup voice differs from the Bulbul persona. Without the key, a Sarvam outage ends the call as a system failure: an escalation and a callback owned by a person are recorded.
- The LLM judge uses the same model family as the agent's LLM, and its agreement with human labels is not yet measured.
- The data is a small synthetic snapshot, so demand forecasting uses transparent heuristics instead of fitted models.

**Data note:** all retailer, product, price, purchase and inventory records are synthetic and illustrative, not Marico internal data. Public market figures in the impact and roadmap documents are cited separately.
