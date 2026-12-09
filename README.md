# AI telecalling agent for Marico's General Trade retailers

A voice AI agent that phones kirana retailers in their own language, says it is an AI, checks it is speaking to the right shop, recommends Marico products from that shop's own purchase history, checks stock at the shop's mapped distributor, and captures a read-back-confirmed order as structured JSON for an order-management system. It handles complaints, callbacks, do-not-call requests and hand-offs to a human. One dialogue engine drives the hosted phone call, a local browser call, a text simulator and the test suite.

**Demo video:** _link added at submission_ · **Try it live:** _URL added after deployment_ · **Sample calls without any API key:** [`outputs/samples/`](outputs/samples/) (Hindi, English, Tamil; transcripts and order JSON)

## How the live demo works

The Marico team rings a retailer's phone from a web console, and the retailer talks to the agent on that phone. No telephone numbers are used: the ring is a message to the retailer page open on the phone, and the audio travels over a secure WebSocket.

1. **The retailer joins.** On a phone, open `/retailer`, pick a shop from the synthetic dataset (for example R059, Sharma Agency, Patna) and keep the screen on. The phone shows as online in the console.
2. **Marico calls.** In `/console` (shared passcode), choose the agent's voice, Sanchita (female) or Aditya (male), and press **Call**. The server checks the do-not-call list and sends the phone a single-use ring token.
3. **The phone rings.** A full-screen incoming call with ringtone and vibration. The ring expires after 30 seconds; a decline or a missed ring is recorded on the console.
4. **They talk.** The agent greets the retailer in the shop's language, says it is an AI, gives the recording notice and asks whether it is speaking to the right shop. The phone shows captions and the order. The console shows the call phase, transcript, cart, events, latency and the confirmed order JSON as the call happens. Either side can hang up.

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
- **Rules first, LLM last.** Do-not-call, a request for a person, complaints, refusals, yes/no at the read-back and order lines ("Parachute 500 ml ke 15") are handled by deterministic code with no LLM latency. The LLM handles only open-ended turns, behind output rails that block invented numbers and false "noted" claims. It is Gemini `gemini-3.6-flash`; if Gemini has not answered within 1.2 s, Sarvam `sarvam-105b-conversations` starts in parallel and the first valid answer wins. If both fail, the agent gives a scripted safe reply and offers a callback.
- **Never guess.** Unclear speech gets a repeat request. "10 boxes" is clarified (no box size exists in the data). An ambiguous "Parachute small bottle" gets a choice. A new quantity with no change words is confirmed before anything changes. Two failed clarifications go to a human review queue.
- **Explainable recommendations.** Repeat items are ranked by how overdue they are; one cross-sell is offered per call, grounded in the shop's history; once the retailer says that is all ("bas"), the agent makes at most one more suggestion and takes the first "no"; out-of-stock requests get a close substitute. See [docs/BUSINESS_LOGIC.md](docs/BUSINESS_LOGIC.md).

## Quickstart

```bash
python3 -m venv .venv && source .venv/bin/activate && pip install -r requirements.txt -r requirements-dev.txt && pip install -e .
pytest                                          # offline test suite, no keys
uvicorn telecaller.web.main:app --port 8000     # then open http://localhost:8000/console and http://localhost:8000/retailer
```

- **Without any key:** http://localhost:8000/console?mock=1 and http://localhost:8000/retailer?mock=1 replay recorded engine calls in the browser (no audio). Without `?mock=1`, the console's planner, records and text simulator run on the real engine with no keys; open-ended questions then get a request to repeat instead of an LLM answer.
- **Voice call on this laptop:** copy `.env.example` to `.env` and add `SARVAM_API_KEY` (speech). `GEMINI_API_KEY` is optional: without it, open turns use the Sarvam LLM, and Assamese lines are spoken by the Bengali voice with a review flag. Open `/retailer` and `/console` in two browser windows and use a headset. The microphone works on the laptop because `localhost` counts as a secure origin; a phone needs HTTPS (the Cloud Run URL or a tunnel).
- **Console sign-in** is off while `CONSOLE_PASSCODE` in `.env` is empty, and required once it is set.

Python 3.11+ (developed on 3.14).

## Other commands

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
| Deploy to Google Cloud Run | `PROJECT_ID=<id> ./scripts/deploy_gcp.sh` |

## Deploy

The hosted demo is one Google Cloud Run service in `asia-south1` (Mumbai), limited to one instance because online phones, rings and live calls are held in memory. It serves the landing page, the Marico console behind a shared passcode, the retailer phone app, the live WebSockets, the console API and the mock OMS. Audio goes over WebSockets because Cloud Run accepts no inbound UDP, which WebRTC media needs. Keys live in Secret Manager, and Gemini runs through Vertex AI with the service account's credentials, at location `global`, where pay-as-you-go Gemini Flash is offered. `PROJECT_ID=<id> ./scripts/deploy_gcp.sh` enables the APIs, creates a service account with only the roles it needs, copies the keys from `.env` into Secret Manager, builds the image from the `Dockerfile`, deploys it and prints the URL. Steps, checks, costs, teardown and the production path: [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md).

## Results (measured 2026-12-08 and 2026-12-09)

| Measure | Result | Evidence |
|---|---|---|
| Automated tests | 381 pass, offline, no keys | `pytest` |
| Scenario tests: S1-S6, CS01-CS19, key edge cases, the 97-retailer opening test | 35 of 35 pass^3 (every one of 3 runs passes) | [docs/EVAL_REPORT.md](docs/EVAL_REPORT.md) |
| Every callable retailer (97) opens, discloses and verifies identity in its language | pass | `test_P0_every_callable_retailer_opens_in_its_language` |
| Hosted ring flow end to end (local server, real Sarvam and Gemini, scripted phone and console) | 13 of 13 checks pass. Opening audio 0.72 s after answer. First reply audio 0.59 s and 0.72 s after the retailer stopped speaking, including the 450 ms end-of-turn silence. "Livon serum 100 mL के 12 piece भेज दीजिए।" put P012 x 12 in the cart | `scripts/e2e_live_demo.py` |
| Engine time per turn (rules path) | p50 0.5 ms, p95 1.2 ms | [docs/EVAL_REPORT.md](docs/EVAL_REPORT.md) |
| LLM tool calling (25 Hinglish/Tamil cases, paid tier) | `gemini-3.6-flash` (thinking `minimal`) 22/25, p50 0.81 s, p95 0.90 s; the Sarvam fallback scored 20/25 in the same session | [docs/MODEL_SELECTION.md](docs/MODEL_SELECTION.md) section 9.1 |
| Voices (Bulbul v4 Flash, production opening line, 10 languages) | 31 of 31 requests (both personas plus native comparison voices) returned audio; p50 1.3 s per whole ~10 s line (Bulbul v3: 5.8 s) | [docs/MODEL_SELECTION.md](docs/MODEL_SELECTION.md) section 9.2 |
| Speech-to-text (synthetic test audio) | language identified 36/36, incl. 8 kHz audio with noise; p50 0.46 s | [docs/MODEL_SELECTION.md](docs/MODEL_SELECTION.md) section 4.2 |
| LLM judge on the 10 sample calls | Mean **4.98 of 5**: naturalness 4.9, language fit 5.0, task success 5.0, compliance 5.0, helpfulness 5.0; no flags ([docs/JUDGE_REPORT.md](docs/JUDGE_REPORT.md)). The run before the change scored 4.78 (naturalness 4.4) with 4 flags: in 3 calls the agent still offered products after the retailer said that was all ("bas"), and 1 call repeated a sentence. Those flags led to the rule of at most one more suggestion after "bas" ([docs/BUSINESS_LOGIC.md](docs/BUSINESS_LOGIC.md) section 7). One run of 10 calls; the judge is Gemini `gemini-3.6-flash`, the same model family as the agent's LLM, so it is a quality score only: pass/fail comes from the deterministic tests | `python eval/judge.py` |
| Cost per 3-minute call (estimate: speech, LLM and voice; no telephony) | Rs 5.69-7.19 at Gemini prices through 2026-12-31; Rs 6.52-9.54 from 2027-01-01. Hosting is a fixed cost, not a cost per call | [docs/MODEL_SELECTION.md](docs/MODEL_SELECTION.md) section 5 |
| Golden business-logic fixture | reproduced exactly; independently recomputed | `tests/unit/test_business_logic_golden.py` |

## Requirement traceability

Code paths are relative to `src/telecaller/`.

| Requirement (brief) | Code | Tests |
|---|---|---|
| Call proactively; when to call (planner) | [`domain/planner.py`](src/telecaller/domain/planner.py) | `test_planner_matches_golden_fixture` |
| Speak the retailer's language; switch language (S1) | [`dialogue/language.py`](src/telecaller/dialogue/language.py), [`dialogue/templates.py`](src/telecaller/dialogue/templates.py) | `test_S1_*`, `test_P0_every_callable_retailer_opens_in_its_language` |
| Recommend from history; how much | [`domain/recommender.py`](src/telecaller/domain/recommender.py), [`domain/features.py`](src/telecaller/domain/features.py) | `test_replenishment_matches_golden_fixture`, `test_suggested_qty_exact_arithmetic` |
| Check distributor stock; out-of-stock request (S2) | [`domain/order.py`](src/telecaller/domain/order.py), [`data/repository.py`](src/telecaller/data/repository.py) (`available_now`) | `test_S2_*`, `test_CS13_*`, `test_I2b_*` |
| Cross-sell and upsell | [`domain/recommender.py`](src/telecaller/domain/recommender.py) (`cross_sell_candidates`) | `test_CS14_*`, `test_cross_sell_tier_order_*` |
| Understand quantities and units ("10 boxes", S5) | [`domain/quantity.py`](src/telecaller/domain/quantity.py) | `test_M2_quantity_expressions` (55 expressions), `test_S5_*`, `test_CS07_*` |
| Resolve products ("small bottle") | [`domain/catalog.py`](src/telecaller/domain/catalog.py) | `test_CS12_*`, `test_E18_*` |
| Change quantities midway (S4) | [`domain/order.py`](src/telecaller/domain/order.py), [`dialogue/engine.py`](src/telecaller/dialogue/engine.py) | `test_S4_*`, `test_CS04_*`, `test_E56_*` |
| Read back and confirm; structured order JSON | [`domain/order.py`](src/telecaller/domain/order.py), [`domain/outcomes.py`](src/telecaller/domain/outcomes.py), [`docs/order.schema.json`](docs/order.schema.json) | `test_I6_*`, `test_CS17_*`, `test_FR11_*` |
| Complaints about a previous order (S3) | [`dialogue/engine.py`](src/telecaller/dialogue/engine.py) (`_complaint`) | `test_S3_*`, `test_CS06_*` |
| Refusal, busy, callback (S6) | [`dialogue/engine.py`](src/telecaller/dialogue/engine.py), [`domain/callback_time.py`](src/telecaller/domain/callback_time.py) | `test_S6_*`, `test_CS02_*`, `test_E38_*` |
| Do-not-call; human hand-off; escalation queue | [`dialogue/understanding.py`](src/telecaller/dialogue/understanding.py), [`api/console_api.py`](src/telecaller/api/console_api.py) | `test_CS16_*`, `test_CS10_*`, `test_E62_*`, `test_E02_do_not_call_retailer_is_never_rung` |
| Integrate with an OMS | [`api/console_api.py`](src/telecaller/api/console_api.py) (`POST /oms/v1/orders`, idempotent) | `test_FR11_oms_*` |
| Hosted outbound call: ring a phone, voice over WebSocket | [`web/`](src/telecaller/web/) (`routes.py`, `presence.py`, `auth.py`), [`channels/voice_ws.py`](src/telecaller/channels/voice_ws.py) | [`tests/unit/test_live_calls.py`](tests/unit/test_live_calls.py), [`tests/unit/test_voice_ws.py`](tests/unit/test_voice_ws.py), [`tests/unit/test_web_auth.py`](tests/unit/test_web_auth.py), [`scripts/e2e_live_demo.py`](scripts/e2e_live_demo.py) (real providers, 13/13) |
| Live console: captions, phase, cart, order JSON | [`web/events.py`](src/telecaller/web/events.py), [`dialogue/snapshot.py`](src/telecaller/dialogue/snapshot.py), [`ui/console.html`](src/telecaller/ui/console.html) | `test_FC11_text_call_returns_and_publishes_snapshots`, `test_console_socket_needs_cookie_and_same_origin` |
| Natural turn-taking: barge-in gate, echo guard, uninterruptible opening | [`channels/dialogue_processor.py`](src/telecaller/channels/dialogue_processor.py) | `test_E33_*`, `test_E34_speech_during_opening_and_backchannels_are_not_turns` |
| Voice personas and gender-aware lines | [`dialogue/templates.py`](src/telecaller/dialogue/templates.py) (`⟪f\|m⟫` markers), [`channels/dialogue_processor.py`](src/telecaller/channels/dialogue_processor.py) (`plan_tts`), [`speech/gemini_tts.py`](src/telecaller/speech/gemini_tts.py) | [`tests/unit/test_persona_templates.py`](tests/unit/test_persona_templates.py), `test_plan_tts_uses_preset_persona_for_bulbul_languages`, `test_E36_*` |
| LLM chain with hedged fallback | [`providers/llm.py`](src/telecaller/providers/llm.py) | [`tests/unit/test_llm_chain.py`](tests/unit/test_llm_chain.py) (`test_D24_hedge_*`, `test_D24_FR12_hedge_both_fail_returns_none`) |

The full register (145 requirements with priorities and planned tests) is [docs/REQUIREMENTS.md](docs/REQUIREMENTS.md). [docs/EVALUATION_GUIDE.md](docs/EVALUATION_GUIDE.md) maps each evaluation parameter and deliverable to its evidence.

## Documents

- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md): architecture, the reasons for each choice (decisions D01-D26), latency budget, failure modes (deliverable B)
- [docs/BUSINESS_LOGIC.md](docs/BUSINESS_LOGIC.md): when to call, what, how much, cross-sell, escalation, with worked examples (deliverable C)
- [docs/IMPACT.md](docs/IMPACT.md): business impact and unit economics (deliverable D)
- [docs/ROADMAP.md](docs/ROADMAP.md): pilot to production, and 5 lakh outlets a day (deliverables B and E)
- [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md): the hosted demo on Google Cloud Run, costs, teardown and the production path
- [docs/adr/](docs/adr/README.md): decision records 0001-0020; the latest are [0018](docs/adr/0018-llm-gemini-primary-hedged-sarvam.md) (Gemini as the main LLM, Sarvam hedged), [0019](docs/adr/0019-tts-bulbul-v4-flash-personas.md) (Bulbul v4 Flash personas) and [0020](docs/adr/0020-hosted-demo-cloud-run-websocket-ring.md) (hosted demo on Cloud Run)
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
                 retailer.html, assets/, tools/build_mock_data.py)
tests/           unit/ (data, domain, API, web, voice, LLM chain, personas) · scenarios/ (S1-S6, CS01-CS19) · fixtures/
eval/            spikes/ (model measurements) · run_eval.py · judge.py
scripts/         preflight.py · e2e_live_demo.py · voice_ws_smoke.py · tts_audition.py · deploy_gcp.sh ·
                 reset_demo_state.py · audit_data.py · business_logic_reference.py · export_order_schema.py
docs/            architecture, business logic, edge cases, impact, roadmap, deployment, adr/, screenshots/
Dockerfile       the Cloud Run image (uvicorn telecaller.web.main:app)
```

## Known limitations

- The hosted demo needs the owner's Google Cloud deployment (project, billing, `gcloud` sign-in). Until it is deployed, the app runs locally and the "Try it live" link above is empty.
- One Cloud Run instance: online phones, rings and live calls are held in memory. SQLite sits in `/tmp` and is re-seeded from the workbook on every start, so records are lost on a restart. The production path (Redis, Pub/Sub, Cloud SQL, SSO) is in [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md) section 7.
- Speech recognition was measured on synthetic voices, and the voices were checked by vendor audition and latency only. Native-speaker listen tests per language and real retailer audio are pending.
- Assamese is spoken with Gemini TTS until Sarvam enables `as-IN` (beta access). Without a Gemini key, the Bengali voice reads the Assamese lines and the call is flagged for review.
- No real phone lines: Indian providers give Indian numbers only after KYC of a registered business, so the ring reaches only a phone that has the retailer page open; the telephony adapter is designed but not built ([docs/ROADMAP.md](docs/ROADMAP.md) section 2).
- Full spoken templates exist for Hindi, English and Tamil. The other eight languages have native templates for the opening, the order question, line acknowledgements, the read-back, confirmation and closing; their clarification and suggestion lines fall back to English, and open-ended turns go to the LLM.
- The LLM judge uses the same model family as the agent's LLM, and its agreement with human labels is not yet measured.
- The data is a small synthetic snapshot, so demand forecasting uses transparent heuristics instead of fitted models.

**Data note:** all retailer, product, price, purchase and inventory records are synthetic and illustrative, not Marico internal data. Public market figures in the impact and roadmap documents are cited separately.
