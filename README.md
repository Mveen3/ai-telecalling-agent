# AI telecalling agent for Marico's General Trade retailers

A voice AI agent that phones kirana retailers in their own language, says it is an AI, checks it is speaking to the right shop, recommends Marico products from that shop's own purchase history, checks stock at the shop's mapped distributor, and captures a read-back-confirmed order as structured JSON for an order-management system. It handles complaints, callbacks, do-not-call requests and hand-offs to a human. The same assistant also works by text message: it messages a shop when a product is due and answers each reply at once, whenever it comes. One dialogue engine drives the hosted phone call, the text messages, a local browser call, a command-line text simulator and the test suite.

**Try it live:** [marico-gt-voice-agent.cloud.run](https://marico-gt-voice-agent.cloud.run) (retailer phone: `/retailer`; Marico console: `/console`, with the evaluation passcode on slide 1 of the [Solution deck](docs/slides/Solution_Presentation.pdf), which also has a QR code to the demo) · **Sample calls without any API key:** [`outputs/samples/`](outputs/samples) (Hindi, English, Tamil; transcripts and order JSON) and a 43-second [audio clip](outputs/samples/audio) of the agent in a live call

## How the live demo works

The Marico team rings a retailer's phone from a web console, and the retailer talks to the agent on that phone. No telephone numbers are used: the ring is a message to the retailer page open on the phone, and the audio travels over a secure WebSocket.

1. **The retailer joins.** On a phone, open `/retailer`, pick a shop from the synthetic dataset (for example R059, Sharma Agency, Patna) and keep the screen on. The phone shows as online in the console.
2. **Marico calls.** In `/console` (shared passcode), choose the agent's voice, Sanchita (female) or Aditya (male), and press **Call**. The server checks the do-not-call list and the calling hours, and sends the phone a single-use ring token. Outside the retailer's preferred calling window, or within two days of a completed call, the console first asks to confirm ("Call anyway"), and the override is recorded on the call log.
3. **The phone rings.** A full-screen incoming call with a ringtone and vibration, while the console plays a soft ringback. The ringtone is unlocked by the retailer's first tap on the page, as mobile browsers require; if the browser still blocks it, the ringing screen shows **Tap to hear the ringtone**. The ring expires after 30 seconds; a decline or a missed ring is recorded on the console.
4. **They talk.** The agent greets the retailer in the shop's language, says it is an AI, gives the recording notice, says how to stop such calls and asks whether it is speaking to the right shop. The phone shows captions and the order. The console shows the call phase, transcript, cart and events as the call happens, then the confirmed order (its JSON is one click away). While the phone rings, Gemini `gemini-3.1-pro-preview` writes an advisory pre-call brief (which of the code's suggestions to lead with, talking points, likely objections), and the console shows it. Either side can hang up. The retailer can talk over the agent: it stops about 0.6 s after the retailer starts speaking.
5. **After the call.** **Orders** lists every confirmed order with its lines, retailer margin and who added each line (retailer or agent suggestion), and downloads as Excel or CSV. **Insights** turns calls, orders, suggestions, lost demand, the due pipeline and distributor stock into a "what to do next" list, headline numbers and tables, and exports all of it as one Excel workbook or CSV file.
6. **Text messages.** Every 30 minutes, within calling hours, the assistant messages up to 3 shops that have a due product in stock (in the planner's order, at most once a day per shop, never a do-not-call shop). The retailer replies on the phone's **Messages** screen at any hour, and gets an answer at once, with the conversation so far as context. Orders, read-back confirmation, complaints, callbacks and STOP work as on a call. The console's **Text messages** view shows every thread, can send a message or run a round now, and can type as the retailer. Details: [docs/design/MESSAGING.md](docs/design/MESSAGING.md).
7. **Do-not-call decisions.** A shop that opted out is never rung or messaged. If it later asks to be called again, a console user can **Allow calls again…** (or **Mark do not call…**) with a reason and their name; the newest decision wins over the sheet's flag, and every decision is kept as an audit record.

<p>
  <img src="docs/screenshots/phone-incoming-call.png" alt="Retailer phone: full-screen incoming call from Marico's AI sales assistant Sanchita, calling Sharma Agency, with a tap-to-hear-the-ringtone hint and Decline and Accept buttons" width="240">
  <img src="docs/screenshots/phone-in-call.png" alt="Retailer phone during the call: Hindi captions including the change from 10 to 15 pieces, the call at the read-back step, and the order with two lines totalling 2,100 rupees" width="240">
</p>

<img src="docs/screenshots/console-live-call-light.png" alt="Marico console during a live call with R059 Sharma Agency: online retailers with a Call button each and an Allow calls button on a do-not-call shop, the phase stepper at read-back, the Hindi transcript including a mid-call quantity change from 10 to 15, the pre-call brief written by Gemini 3.1 Pro, and the cart with Parachute Coconut Oil 200 ml x 10 and Livon Serum 50 ml x 15 totalling 2,100 rupees">

<p>
  <img src="docs/screenshots/console-text-messages.png" alt="Marico console, Text messages view: three threads (Tamil waiting for a reply, Hindi order confirmed, callback booked), the R059 Sharma Agency thread with the order confirmed by text, the pre-call brief, and the Run outreach now and Message a retailer buttons" width="620">
  <img src="docs/screenshots/phone-messages.png" alt="Retailer phone, Messages screen: the assistant offers 10 Livon Serum 50 ml with rate, MRP and how to STOP; the retailer replies haan 10 bhej do and haan, and the order is confirmed" width="200">
</p>

_Screenshots taken in mock mode (`?mock=1`), which replays calls recorded from the real dialogue engine; the message threads in mock mode are scripted examples. Also: [console in the dark theme](docs/screenshots/console-live-call-dark.png), [landing page](docs/screenshots/landing.png), [call planner with "why now" reasons](docs/screenshots/console-call-planner.png), [orders with Excel/CSV download](docs/screenshots/console-orders.png), [insights](docs/screenshots/console-insights.png)._

## How it works

```mermaid
flowchart LR
    PHONE["Retailer phone browser"] -->|"voice WebSocket, 16 kHz audio"| STT["Sarvam saaras:v4 speech-to-text"]
    STT --> ENG["Dialogue engine: phases and rules first, Gemini gemini-3.6-flash for open turns, Sarvam LLM as hedged fallback"]
    PHONE -->|"Messages screen: replies at any hour"| MSG["Text messages: outreach every 30 min, one engine session per thread"]
    MSG --> ENG
    TXT["Text simulator (command line)"] --> ENG
    BRIEF["Pre-call brief: gemini-3.1-pro-preview, advisory, checked by code"] -.-> ENG
    ENG <--> DOM["Domain: SKU resolver, quantities, stock, cart, recommender, planner"]
    ENG --> TTS["Sarvam Bulbul v4 Flash persona, Gemini TTS for Assamese"]
    TTS -->|"24 kHz audio"| PHONE
    ENG -->|"live feed WebSocket"| CON["Marico console"]
    CON -->|"Call: single-use ring token"| PHONE
    ENG --> REC[("SQLite records")]
    REC --> OMS["Mock OMS API and console views"]
```

- **The LLM talks, the code decides.** Prices, stock, quantities, order state and policy live in tested Python. Every number the agent speaks comes from code. Every state-changing reply is a template filled by code.
- **Rules first, LLM last.** Do-not-call, a request for a person, complaints, refusals, yes/no at the read-back and order lines ("Parachute 500 ml ke 15") are handled by deterministic code with no LLM latency. Only a clear yes confirms an order: a hedge, a question or "ek minute" at the read-back ("theek hai, kal batata hoon", "haan par rate kya hai?") is answered or re-asked, never taken as a yes; the same rule guards the identity check, so "ho sakta hai, aap kaun?" hears who is calling and no purchase history. The LLM handles only open-ended turns, behind output rails that block invented numbers and false "noted" claims; its prompt carries a per-call pack of facts from the database (history only after identity, due products, suggestions with reasons, the in-stock catalogue). It is Gemini `gemini-3.6-flash`; if Gemini has not answered within 1.2 s, Sarvam `sarvam-105b-conversations` starts in parallel and the first valid answer wins. If both fail, the agent gives a scripted safe reply and offers a callback.
- **A "not now" is never a do-not-call.** "Aaj se call mat karna" is recorded at once; "abhi mat karo, kal dopahar 2 baje call karna" books a callback at the hour asked for, even outside 09:00-21:00 (with an audit flag; calls the agent starts itself stay inside those hours). An ambiguous "call mat karo" goes to a structured LLM check whose answer code validates; without an LLM the agent asks "no calls at all, or another time?".
- **Questions answered from data.** "11 hi kyon?" gets the arithmetic behind the suggestion (last order, monthly sales, days to cover); "kya kya hai?" gets the products in stock; "pichhli baar kya liya tha?" gets the last orders, only after identity. A question never changes the cart.
- **Never guess.** Unclear speech gets a repeat request. "10 boxes" is clarified (no box size exists in the data). An ambiguous "Parachute small bottle" gets a choice. A new quantity with no change words is confirmed before anything changes. Two failed clarifications go to a human review queue.
- **Calls that go wrong recover.** Silence gets two re-prompts, then a retry is booked and the call closes politely. A call that drops after identity books a retry that offers the unconfirmed order back (never auto-confirmed). If Sarvam's speech-to-text or voice fails during a call, Gemini takes over for the rest of it, and the call is flagged for review; if no speech path is left, the call ends as a system failure and a person calls back.
- **Explainable recommendations.** After the retailer agrees to talk, the agent proposes the most overdue SKU with a quantity from the shop's own history ("Livon Serum 50 ml ke 11 bhej doon?"); a brand mention ("Parachute ka stock kam hai") gets the last quantities of that brand's packs. One suggestion per call rides on the first captured line, grounded in the shop's history, and its first "no" leads straight to the read-back. Out-of-stock requests get a close substitute, and the quantity is asked again, never carried over. "10 litre" of a 1-litre pack is 10 packs. See [docs/design/BUSINESS_LOGIC.md](docs/design/BUSINESS_LOGIC.md).

## Quickstart

```bash
python3 -m venv .venv && source .venv/bin/activate && pip install -r requirements.txt -r requirements-dev.txt && pip install -e .
pytest                                          # offline test suite, no keys
uvicorn telecaller.web.main:app --port 8000     # then open http://localhost:8000/console and http://localhost:8000/retailer
```

- **Without any key:** http://localhost:8000/console?mock=1 and http://localhost:8000/retailer?mock=1 replay recorded engine calls and message threads in the browser (no audio). Without `?mock=1`, the console's planner, records and **Text messages** run on the real engine with no keys; open-ended questions then get a request to repeat instead of an LLM answer, and no pre-call brief is written. `MESSAGING_OUTREACH=off` stops the 30-minute outreach rounds.
- **Voice call on this laptop:** copy `.env.example` to `.env` and add `SARVAM_API_KEY` (speech). `GEMINI_API_KEY` is optional: without it, open turns use the Sarvam LLM, and Assamese lines are spoken by the Bengali voice with a review flag. Open `/retailer` and `/console` in two browser windows and use a headset. The microphone works on the laptop because `localhost` counts as a secure origin; a phone needs HTTPS (the Cloud Run URL or a tunnel).
- **Console sign-in** is off while `CONSOLE_PASSCODE` in `.env` is empty, and required once it is set.

Python 3.12+ (developed on 3.14).

## Other commands

`make help` lists one-word shortcuts for the commands below (`make test`, `make run`, `make e2e`, `make image`, ...).

| What | Command |
|---|---|
| Text simulator (you play the retailer; no key) | `python -m telecaller.channels.text_cli --retailer R059` |
| Evaluation report (scenario pass^k, sample calls) | `python eval/run_eval.py --k 3` (writes `docs/evaluation/EVAL_REPORT.md` and `outputs/samples/`) |
| LLM judge (quality scores of the sample calls) | `python eval/judge.py` (writes `outputs/eval/judge.md`) |
| Pre-demo checks (key names, LLM plan, voices, live Sarvam and Gemini calls) | `python scripts/preflight.py --online` |
| End-to-end test of the ring flow with real providers | `python scripts/e2e_live_demo.py` (starts a local server); against a deployment: `E2E_PASSCODE=... python scripts/e2e_live_demo.py --base-url https://<service>.run.app` |
| Voice pipeline smoke test | `python scripts/voice_ws_smoke.py` |
| Voice audition (both personas, 10 languages) | `python scripts/tts_audition.py` |
| Local WebRTC call (one retailer, no console) | `RETAILER_ID=R059 VOICE=sanchita python -m telecaller.channels.voice_webrtc -t webrtc`, then open http://localhost:7860 |
| Reset demo data | `python scripts/reset_demo_state.py` |
| Data audit (83 checks) | `python scripts/audit_data.py` |
| Rebuild the `?mock=1` preview data from the real engine | `python scripts/build_mock_data.py` |
| Draft missing lines of the eight-language phrasebook with Gemini, validated in code (needs `GEMINI_API_KEY`) | `python scripts/build_phrasebook.py` (`--dry-run` makes no API call) |
| One text-message outreach round now (also a console button) | `POST /api/messages/outreach` |
| Build the Cloud Run image locally (the same context a deploy uploads) | `make image` (`scripts/stage_build_context.sh build/context && docker build build/context`) |
| Deploy to Google Cloud Run | `PROJECT_ID=<id> ./scripts/deploy_gcp.sh` |

## Deploy

The hosted demo is one Google Cloud Run service in `asia-south1` (Mumbai), limited to one instance because online phones, rings and live calls are held in memory. It serves the landing page, the Marico console behind a shared passcode, the retailer phone app, the live WebSockets, the console API and the mock OMS. Audio goes over WebSockets because Cloud Run accepts no inbound UDP, which WebRTC media needs. Keys live in Secret Manager. Gemini is reached through the Gemini API, which measured faster and more accurate from India than Vertex AI (22/25 at p50 0.78 s against 21/25 at p50 1.05 s or more; Vertex AI also refused `gemini-3.6-flash` for the project); `GEMINI_BACKEND=vertex` switches to Vertex AI with the service account's credentials. `PROJECT_ID=<id> ./scripts/deploy_gcp.sh` enables the APIs, creates a service account with only the roles it needs, copies the keys from `.env` into Secret Manager, builds the image from the `Dockerfile`, deploys it and prints the URL. Steps, checks, costs, teardown and the production path: [docs/operations/DEPLOYMENT.md](docs/operations/DEPLOYMENT.md).

## Results (measured 2026-12-08 to 2026-12-10)

| Measure | Result | Evidence |
|---|---|---|
| Automated tests | 1,429 pass, offline, no keys | `pytest` |
| Scenario tests: S1-S6, CS01-CS19, key edge cases, the 97-retailer opening test, and other phrasings of ordinary replies (hedges at the read-back, box words, "aur kuch nahi chahiye", opt-outs and "not now" requests, complaints such as "5 ki jagah 3 aaye", callback times, the brief's example call word for word, "kuch aur" at the read-back, "why this quantity?", catalogue and last-order questions, text-message threads) | 270 of 270 pass^3 (every one of 3 runs passes) | [docs/evaluation/EVAL_REPORT.md](docs/evaluation/EVAL_REPORT.md), [`tests/scenarios/test_phrasing_regressions.py`](tests/scenarios/test_phrasing_regressions.py), [`tests/scenarios/test_live_feedback.py`](tests/scenarios/test_live_feedback.py) |
| Every callable retailer (97) opens, discloses and verifies identity in its language | pass | `test_P0_every_callable_retailer_opens_in_its_language` |
| Hosted ring flow end to end (local server, real Sarvam and Gemini, scripted phone and console) | 15 of 15 checks pass (2026-12-10). First reply audio 0.74-0.92 s after the retailer stopped speaking, including the 450 ms end-of-turn silence; "Livon serum 100ml के 12 piece भेज दीजिए।" put P012 x 12 in the cart. Barge-in: the agent's audio stopped **0.61 s** after the retailer started speaking over it, and the request was heard and answered; the phone also lowers the agent's volume about 0.2 s after the retailer starts | `scripts/e2e_live_demo.py`, [ADR 0007](docs/adr/0007-turn-taking-and-barge-in.md) |
| Same flow against the deployed Cloud Run service (`asia-south1`, real Sarvam and Gemini) | 15 of 15 checks pass on revision 00005 (2026-12-10, two runs) and again on the final revision 00006 (warm run: opening 0.38 s, replies 0.66 s and 0.71 s, barge-in 0.50 s). Revision 00005, warm run: the opening's audio 0.34 s after the phone answered; first reply audio 0.69 s and 0.80 s after the retailer stopped speaking (turns answered by rules); barge-in: the agent stopped **0.55 s** after the retailer started speaking over it. The first call after the deploy (cold instance) also passed, with the opening's audio 2.36 s after answering. On the earlier revision, open questions were answered by `gemini-3.6-flash` from Cloud Run in 0.58-0.77 s, with no Sarvam hedge needed | `scripts/e2e_live_demo.py --base-url` |
| Engine time per turn (rules path) | p50 1.0 ms, p95 2.1 ms (68 turns) | [docs/evaluation/EVAL_REPORT.md](docs/evaluation/EVAL_REPORT.md) |
| LLM tool calling (25 Hinglish/Tamil cases, paid tier) | `gemini-3.6-flash` (thinking `minimal`) 22/25, p50 0.81 s, p95 0.90 s; the Sarvam fallback scored 20/25 in the same session | [docs/design/MODEL_SELECTION.md](docs/design/MODEL_SELECTION.md) section 9.1 |
| Voices (Bulbul v4 Flash, production opening line, 10 languages) | 31 of 31 requests (both personas plus native comparison voices) returned audio; p50 1.3 s per whole ~10 s line (Bulbul v3: 5.8 s) | [docs/design/MODEL_SELECTION.md](docs/design/MODEL_SELECTION.md) section 9.2 |
| Speech-to-text (synthetic test audio) | language identified 36/36, incl. 8 kHz audio with noise; p50 0.46 s | [docs/design/MODEL_SELECTION.md](docs/design/MODEL_SELECTION.md) section 4.2 |
| LLM judge on the 11 sample calls | Mean **4.98 of 5** (naturalness 4.91, the other four criteria 5.0), no flags, on the final samples (2026-12-10, [docs/evaluation/JUDGE_REPORT.md](docs/evaluation/JUDGE_REPORT.md)). Its notes led to changes: one suggestion at most after "bas" (an earlier 4.78 run) and a single question in the callback offer (the 4.96 run before the final one). The judge is Gemini `gemini-3.6-flash`, the same family as the agent's LLM, and is not yet calibrated on human labels, so it is a quality score only: pass/fail comes from the deterministic tests | `python eval/judge.py` |
| Cost per 3-minute call (estimate: speech, LLM and voice; no telephony) | Rs 5.69-7.19 at Gemini prices through 2026-12-31; Rs 6.52-9.54 from 2027-01-01. Hosting is a fixed cost, not a cost per call | [docs/design/MODEL_SELECTION.md](docs/design/MODEL_SELECTION.md) section 5 |
| Golden business-logic fixture | reproduced exactly; independently recomputed | `tests/unit/test_business_logic_golden.py` |

## Requirement traceability

Code paths are relative to `src/telecaller/`.

| Requirement (brief) | Code | Tests |
|---|---|---|
| Call proactively; when to call (planner) | [`domain/planner.py`](src/telecaller/domain/planner.py) | `test_DLC_planner_matches_golden_fixture` |
| Speak the retailer's language; switch language (S1) | [`dialogue/language.py`](src/telecaller/dialogue/language.py), [`dialogue/templates.py`](src/telecaller/dialogue/templates.py) (Hindi, English, Tamil written by hand), [`dialogue/phrasebook.py`](src/telecaller/dialogue/phrasebook.py) (every line in the other eight languages, drafted by [`scripts/build_phrasebook.py`](scripts/build_phrasebook.py) and validated in code) | `test_S1_*`, `test_P0_every_callable_retailer_opens_in_its_language`, [`tests/unit/test_phrasebook.py`](tests/unit/test_phrasebook.py) (`test_FR03_every_line_has_a_native_version_in_eight_languages`) |
| Recommend from history; how much | [`domain/recommender.py`](src/telecaller/domain/recommender.py), [`domain/features.py`](src/telecaller/domain/features.py) | `test_DLC_replenishment_matches_golden_fixture`, `test_D20_suggested_qty_exact_arithmetic` |
| Check distributor stock; out-of-stock request (S2) | [`domain/order.py`](src/telecaller/domain/order.py), [`data/repository.py`](src/telecaller/data/repository.py) (`available_now`) | `test_S2_*`, `test_CS13_*`, `test_I2b_*` |
| Cross-sell and upsell | [`domain/recommender.py`](src/telecaller/domain/recommender.py) (`cross_sell_candidates`) | `test_CS14_*`, `test_FR08_*`, `test_DLC_cross_sell_tier_order_*` |
| Understand quantities and units ("10 boxes", S5) | [`domain/quantity.py`](src/telecaller/domain/quantity.py) | `test_FR07_quantity_expressions` (55 expressions), `test_S5_*`, `test_CS07_*` |
| Resolve products ("small bottle") | [`domain/catalog.py`](src/telecaller/domain/catalog.py) | `test_CS12_*`, `test_E18_*` |
| Change quantities midway (S4) | [`domain/order.py`](src/telecaller/domain/order.py), [`dialogue/engine.py`](src/telecaller/dialogue/engine.py) | `test_S4_*`, `test_CS04_*`, `test_E56_*` |
| Read back and confirm; structured order JSON | [`domain/order.py`](src/telecaller/domain/order.py), [`domain/outcomes.py`](src/telecaller/domain/outcomes.py), [`docs/order.schema.json`](docs/order.schema.json) | `test_I6_*`, `test_CS17_*`, `test_FR11_*` |
| Complaints about a previous order (S3) | [`dialogue/engine.py`](src/telecaller/dialogue/engine.py) (`_complaint`) | `test_S3_*`, `test_CS06_*` |
| Refusal, busy, callback (S6); a callback at the hour the retailer asks for | [`dialogue/engine.py`](src/telecaller/dialogue/engine.py), [`domain/callback_time.py`](src/telecaller/domain/callback_time.py), [`domain/planner.py`](src/telecaller/domain/planner.py) (`precall_check`) | `test_S6_*`, `test_CS02_*`, `test_E38_*`, `test_C2_callback_at_5am_is_kept_with_an_audit_flag`, `test_C2_precall_allows_a_requested_callback_outside_hours` |
| Do-not-call; human hand-off; escalation queue | [`dialogue/understanding.py`](src/telecaller/dialogue/understanding.py) (`opt_out_kind`: permanent, not now, ambiguous), [`dialogue/engine.py`](src/telecaller/dialogue/engine.py) (`_adjudicate`), [`api/console_api.py`](src/telecaller/api/console_api.py) | `test_CS16_*`, `test_CS10_*`, `test_E62_*`, `test_E02_do_not_call_retailer_is_never_rung`, `test_C1_not_now_with_a_time_books_a_callback_not_do_not_call`, `test_C1_llm_adjudicates_*` |
| Do-not-call decisions by staff: allow calls again or mark do not call, with reason, name and audit trail | [`api/console_api.py`](src/telecaller/api/console_api.py) (`POST /api/retailers/{id}/do-not-call`, `GET /api/do-not-call`), [`data/repository.py`](src/telecaller/data/repository.py) (`set_do_not_call`, `dnc_state`) | [`tests/unit/test_dnc_admin.py`](tests/unit/test_dnc_admin.py) (`test_C3_*`) |
| Questions answered from the database (why this quantity or product, catalogue, last orders); per-call facts for the LLM | [`dialogue/engine.py`](src/telecaller/dialogue/engine.py) (`_data_question`), [`domain/recommender.py`](src/telecaller/domain/recommender.py) (`explain_quantity`), [`dialogue/prompts.py`](src/telecaller/dialogue/prompts.py) (`build_context`) | [`tests/scenarios/test_live_feedback.py`](tests/scenarios/test_live_feedback.py) (`test_FR07_why_this_quantity_explains_and_leaves_the_cart`, `test_FR04_catalogue_question_lists_products_in_stock`, `test_CS15_last_orders_only_after_identity`, `test_FR04_system_prompt_carries_the_context_pack`) |
| Pre-call brief from the strongest Gemini model (advisory, validated by code) | [`dialogue/brief.py`](src/telecaller/dialogue/brief.py) | [`tests/unit/test_call_brief.py`](tests/unit/test_call_brief.py), `test_FR07_pre_call_brief_reaches_the_prompt_and_the_console` |
| Text messages: proactive outreach, replies at any hour, orders and STOP by text | [`messaging/`](src/telecaller/messaging) (`service.py`, `outreach.py`, `store.py`), [`web/messages.py`](src/telecaller/web/messages.py) | [`tests/unit/test_messaging.py`](tests/unit/test_messaging.py) (`test_MSG01`-`test_MSG09`), `test_FR02_text_message_*`, `test_C1_stop_on_text_message_is_an_opt_out` |
| Integrate with an OMS; no overselling between parallel calls | [`domain/oms.py`](src/telecaller/domain/oms.py) (`submit_order`: every confirmed order is handed over, idempotent per key), [`api/console_api.py`](src/telecaller/api/console_api.py) (`POST /oms/v1/orders`, same function), [`domain/order.py`](src/telecaller/domain/order.py) (stock re-checked at confirmation, `STOCK_CHANGED`) | `test_FR11_oms_*`, [`tests/unit/test_stock_oms_web.py`](tests/unit/test_stock_oms_web.py) |
| Hosted outbound call: ring a phone, voice over WebSocket | [`web/`](src/telecaller/web) (`routes.py`, `presence.py`, `auth.py`), [`channels/voice_ws.py`](src/telecaller/channels/voice_ws.py) | [`tests/unit/test_live_calls.py`](tests/unit/test_live_calls.py), [`tests/unit/test_voice_ws.py`](tests/unit/test_voice_ws.py), [`tests/unit/test_web_auth.py`](tests/unit/test_web_auth.py), [`scripts/e2e_live_demo.py`](scripts/e2e_live_demo.py) (real providers, 15/15) |
| Live console: captions, phase, cart, order JSON | [`web/events.py`](src/telecaller/web/events.py), [`dialogue/snapshot.py`](src/telecaller/dialogue/snapshot.py), [`ui/console.html`](src/telecaller/ui/console.html) | `test_FC11_text_call_returns_and_publishes_snapshots`, `test_D26_console_socket_needs_cookie_and_same_origin` |
| Sales and operations insights; Excel and CSV downloads of orders and insights | [`api/insights.py`](src/telecaller/api/insights.py), [`api/exports.py`](src/telecaller/api/exports.py), [`api/console_api.py`](src/telecaller/api/console_api.py) (`/api/insights`, `/api/export/{orders,insights}.{xlsx,csv}`) | [`tests/unit/test_insights_exports.py`](tests/unit/test_insights_exports.py) |
| Incoming-call ringtone on the phone, ringback on the console | [`ui/assets/audio.js`](src/telecaller/ui/assets/audio.js) (`Ringtone`), [`scripts/build_ringtones.py`](scripts/build_ringtones.py) (original synthesised tones) | [`tests/unit/test_ringtones.py`](tests/unit/test_ringtones.py) |
| Natural turn-taking: barge-in on the first partial transcript, volume ducking on the phone, echo guard, uninterruptible opening (an opt-out still stops it) | [`channels/dialogue_processor.py`](src/telecaller/channels/dialogue_processor.py) (`should_barge_in_early`, `stt_stream_type`), [`ui/assets/audio.js`](src/telecaller/ui/assets/audio.js) (`TalkOverDetector`) | `test_E33_full_call_barge_in_stops_the_agent_and_backchannels_do_not` (whole call through the real pipeline), [`tests/unit/test_voice_barge_in.py`](tests/unit/test_voice_barge_in.py), `test_E33_*`, `test_E34_speech_during_opening_and_backchannels_are_not_turns`, `test_C1_opt_out_during_the_opening_stops_it_and_ends_the_call` |
| Silence, dropped calls, automatic retries and resuming an unconfirmed order | [`dialogue/engine.py`](src/telecaller/dialogue/engine.py) (`handle_silence`, `close_dropped`, `_offer_resume`), [`channels/dialogue_processor.py`](src/telecaller/channels/dialogue_processor.py) (no-response timer) | `test_E31_*`, `test_E44_*` |
| Backup speech providers when Sarvam fails during a call | [`speech/failover.py`](src/telecaller/speech/failover.py), [`speech/gemini_stt.py`](src/telecaller/speech/gemini_stt.py), [`channels/dialogue_processor.py`](src/telecaller/channels/dialogue_processor.py) (TTS watchdog) | [`tests/unit/test_speech_failover.py`](tests/unit/test_speech_failover.py), `test_E45_*` |
| Pre-call checks for calls started by hand (warning, audited override) | [`domain/planner.py`](src/telecaller/domain/planner.py) (`precall_check`) | `test_E03_*` |
| Voice personas and gender-aware lines | [`dialogue/templates.py`](src/telecaller/dialogue/templates.py) (`⟪f\|m⟫` markers), [`channels/dialogue_processor.py`](src/telecaller/channels/dialogue_processor.py) (`plan_tts`), [`speech/gemini_tts.py`](src/telecaller/speech/gemini_tts.py) | [`tests/unit/test_persona_templates.py`](tests/unit/test_persona_templates.py), `test_D25_plan_tts_uses_preset_persona_for_bulbul_languages`, `test_E36_*` |
| LLM chain with hedged fallback | [`providers/llm.py`](src/telecaller/providers/llm.py) | [`tests/unit/test_llm_chain.py`](tests/unit/test_llm_chain.py) (`test_D24_hedge_*`, `test_D24_FR12_hedge_both_fail_returns_none`) |

The full register (145 requirements with priorities and planned tests) is [docs/evaluation/REQUIREMENTS.md](docs/evaluation/REQUIREMENTS.md). [docs/evaluation/EVALUATION_GUIDE.md](docs/evaluation/EVALUATION_GUIDE.md) maps each evaluation parameter and deliverable to its evidence.

## Documents

The full index, grouped into design, evaluation, operations and business, is [docs/README.md](docs/README.md). The challenge deliverables map to:

| Deliverable | Document |
|---|---|
| A. Working prototype | This repository, the live demo above, [outputs/samples/](outputs/samples/README.md) and [docs/screenshots/](docs/screenshots/) |
| B. Product and technology architecture (decisions D01-D31) | [docs/design/ARCHITECTURE.md](docs/design/ARCHITECTURE.md), [docs/design/MODEL_SELECTION.md](docs/design/MODEL_SELECTION.md), [docs/adr/](docs/adr/README.md) (records 0001-0025) |
| B. Roadmap to 5 lakh outlets called in a day | [docs/business/ROADMAP.md](docs/business/ROADMAP.md) (scale section) |
| C. Business logic: when to call, what, how much, cross-sell, escalation | [docs/design/BUSINESS_LOGIC.md](docs/design/BUSINESS_LOGIC.md) |
| D. Business impact assessment | [docs/business/IMPACT.md](docs/business/IMPACT.md) |
| E. Future roadmap: prototype to production | [docs/business/ROADMAP.md](docs/business/ROADMAP.md) |
| Exception handling (S1-S6, CS01-CS19, edge cases) | [docs/design/EDGE_CASES.md](docs/design/EDGE_CASES.md) |
| Presentation decks | [docs/slides/](docs/slides/) (solution, 5 slides; scalability, 3 slides) |

## Repository layout

```
src/telecaller/  config.py · data/ (loader, schemas, SQLite repository) · domain/ (features, recommender, planner,
                 catalog, quantity, order, callback_time, outcomes, oms) · dialogue/ (engine, understanding, language,
                 templates, phrasebook, rails, prompts, brief, snapshot) · providers/llm.py (Gemini, Sarvam, hedged chain)
                 messaging/ (text threads, outreach scheduler, message store)
                 channels/ voice_ws.py (hosted call over WebSocket) · voice_webrtc.py (local call) ·
                           dialogue_processor.py (shared Pipecat processor: barge-in, echo guard, voices) · text_cli.py
                 speech/ (Gemini TTS and STT backups, failover) · web/ (app, routes, auth, presence, events, messages)
                 api/console_api.py (console REST API, mock OMS) · api/insights.py, api/exports.py (insights, Excel/CSV) · ui/ (index.html landing, console.html,
                 retailer.html, assets/)
tests/           unit/ (data, domain, API, web, voice, messaging, LLM chain, personas) · scenarios/ (S1-S6, CS01-CS19) · fixtures/
eval/            spikes/ (model measurements) · run_eval.py · judge.py
scripts/         preflight.py · e2e_live_demo.py · voice_ws_smoke.py · tts_audition.py · deploy_gcp.sh ·
                 stage_build_context.sh · reset_demo_state.py · audit_data.py · business_logic_reference.py ·
                 export_order_schema.py · build_mock_data.py · build_ringtones.py · build_phrasebook.py
docs/            README.md (index) · design/ · evaluation/ · operations/ · business/ · adr/ · slides/ · screenshots/ ·
                 order.schema.json
config/          settings.yaml (thresholds, providers, voices, endpointing, clocks)
data/            Marico_Synthetic_Data.xlsx (the synthetic workbook, read-only)
outputs/samples/ sample transcripts and order JSON; audio/ holds one live-call clip (other runtime outputs are git-ignored)
Dockerfile       the Cloud Run image (uvicorn telecaller.web.main:app); .dockerignore is an allowlist
Makefile         shortcuts for the commands above (make help)
```

## Known limitations

- The hosted demo runs on the owner's Google Cloud project (deployed 2026-12-10); the console passcode for the evaluation is on slide 1 of the Solution deck and is changed after the evaluation. Redeploying elsewhere needs a Google Cloud project with billing and a `gcloud` sign-in ([docs/operations/DEPLOYMENT.md](docs/operations/DEPLOYMENT.md)).
- Capacity of the demo: one process takes at most 3 calls at once (`web.max_concurrent_calls`), and every call starts from a click in the console; nothing dials the call plan or the callback tasks automatically. The dialer, scheduler and multi-instance design are on the roadmap ([docs/business/ROADMAP.md](docs/business/ROADMAP.md) sections 2-3).
- One Cloud Run instance: online phones, rings and live calls are held in memory. SQLite sits in `/tmp` and is re-seeded from the workbook on every start, so records are lost on a restart. The production path (Redis, Pub/Sub, Cloud SQL, SSO) is in [docs/operations/DEPLOYMENT.md](docs/operations/DEPLOYMENT.md) section 7.
- Speech recognition was measured on synthetic voices, and the voices were checked by vendor audition and latency only. Native-speaker listen tests per language and real retailer audio are pending.
- Assamese is spoken with Gemini TTS until Sarvam enables `as-IN` (beta access). Without a Gemini key, the Bengali voice reads the Assamese lines and the call is flagged for review.
- No real phone lines: Indian providers give Indian numbers only after KYC of a registered business, so the ring reaches only a phone that has the retailer page open; the telephony adapter is designed but not built ([docs/business/ROADMAP.md](docs/business/ROADMAP.md) section 2).
- Every agent line exists in all 11 languages. Hindi, English and Tamil are written by hand and run as full flows in the tests. The other eight (Telugu, Kannada, Malayalam, Marathi, Gujarati, Bengali, Odia, Assamese) were drafted by Gemini `gemini-3.1-pro-preview`, checked in code (placeholders, gender markers, script, length) and partly corrected by hand (47 lines); a native-speaker listen test is still pending for them, including how the voices read numbers: quantities and prices reach the voice as digits, and Sarvam's own text processing speaks them.
- Text messages run on the retailer phone page, not on SMS or WhatsApp. Live text sessions are held in memory (messages are stored), and on Cloud Run the 30-minute outreach timer runs only while the service is active, so "Run outreach now" in the console sends a round at once ([docs/design/MESSAGING.md](docs/design/MESSAGING.md)).
- The backup speech providers need `GEMINI_API_KEY`. The backup speech-to-text transcribes each utterance after it ends, so after a failover each reply comes about 1.5-2 s later, and the backup voice differs from the Bulbul persona. Without the key, a Sarvam outage ends the call as a system failure: an escalation and a callback owned by a person are recorded.
- The LLM judge uses the same model family as the agent's LLM, and its agreement with human labels is not yet measured.
- The data is a small synthetic snapshot, so demand forecasting uses transparent heuristics instead of fitted models.

**Data note:** all retailer, product, price, purchase and inventory records are synthetic and illustrative, not Marico internal data. Public market figures in the impact and roadmap documents are cited separately.
