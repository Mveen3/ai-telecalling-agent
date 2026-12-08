# AI telecalling agent for Marico's General Trade retailers

A voice AI agent that phones kirana retailers in their own language, says it is an AI, checks it is speaking to the right shop, recommends Marico products from that shop's own purchase history, checks stock at the shop's mapped distributor, and captures a read-back-confirmed order as structured JSON for an order-management system. It handles complaints, callbacks, do-not-call requests and hand-offs to a human. One dialogue engine drives a text simulator, a browser voice call and the test suite.

**Demo video:** _link added at submission_ · **Sample calls without any API key:** [`outputs/samples/`](outputs/samples/) (Hindi, English, Tamil; transcripts and order JSON)

## How it works

```mermaid
flowchart LR
    WEB["Browser call (WebRTC)"] --> STT["Sarvam saaras:v4 speech-to-text"]
    TXT["Text simulator"] --> ENG
    STT --> ENG["Dialogue engine: phases, rules first, LLM last, rails"]
    ENG <--> DOM["Domain: SKU resolver, quantities, stock, cart, recommender, planner"]
    ENG --> TTS["Sarvam Bulbul v3 voice (priya)"]
    TTS --> WEB
    ENG --> REC[("SQLite records")]
    REC --> CON["Ops console and mock OMS"]
```

- **The LLM talks, the code decides.** Prices, stock, quantities, order state and policy live in tested Python. Every number the agent speaks comes from code. Every state-changing reply is a template filled by code.
- **Rules first, LLM last.** Do-not-call, a request for a person, complaints, refusals, yes/no at the read-back and order lines ("Parachute 500 ml ke 15") are handled by deterministic code with no LLM latency. The LLM (`sarvam-105b-conversations`) handles open-ended turns, behind output rails that block invented numbers and false "noted" claims.
- **Never guess.** Unclear speech gets a repeat request. "10 boxes" is clarified (no box size exists in the data). An ambiguous "Parachute small bottle" gets a choice. A new quantity with no change words is confirmed before anything changes. Two failed clarifications go to a human review queue.
- **Explainable recommendations.** Repeat items are ranked by how overdue they are; one cross-sell is offered per call, grounded in the shop's history; out-of-stock requests get a close substitute. See [docs/BUSINESS_LOGIC.md](docs/BUSINESS_LOGIC.md).

## Quickstart

```bash
python3 -m venv .venv && source .venv/bin/activate && pip install -r requirements.txt -r requirements-dev.txt && pip install -e .
python -m telecaller.channels.text_cli --retailer R059          # text call: you play the retailer (no API key needed)
cp .env.example .env   # add SARVAM_API_KEY, then: RETAILER_ID=R059 python -m telecaller.channels.voice_webrtc -t webrtc   (open http://localhost:7860)
```

Other commands:

| What | Command |
|---|---|
| Tests (offline, about 15 s) | `pytest` |
| Ops console + mock OMS | `uvicorn telecaller.api.console_api:app --port 8000` then open http://localhost:8000 |
| Evaluation report | `python eval/run_eval.py --k 3` (writes `docs/EVAL_REPORT.md` and `outputs/samples/`) |
| Pre-demo checks | `python scripts/preflight.py --online` |
| Reset demo data | `python scripts/reset_demo_state.py` |
| Data audit (83 checks) | `python scripts/audit_data.py` |

Python 3.11+ (developed on 3.14). The text simulator, the console, the tests and the evaluation need no keys. The voice call needs `SARVAM_API_KEY`.

## Results (2026-12-08)

| Measure | Result | Evidence |
|---|---|---|
| Automated tests | 198 pass, offline | `pytest` |
| Surprise scenarios S1-S6 and call scenarios CS01-CS19 | 30 of 30 scenario tests pass^3 (every run of 3) | [docs/EVAL_REPORT.md](docs/EVAL_REPORT.md) |
| Every callable retailer (97) opens, discloses and verifies identity in its language | pass | `test_P0_every_callable_retailer_opens_in_its_language` |
| Engine time per turn (rules path) | p50 0.5 ms, p95 1.4 ms | [docs/EVAL_REPORT.md](docs/EVAL_REPORT.md) |
| Speech-to-text (synthetic test audio) | language identified 36/36 incl. 8 kHz + noise; p50 0.46 s | [docs/MODEL_SELECTION.md](docs/MODEL_SELECTION.md) |
| LLM tool calling (25 Hinglish/Tamil cases) | 23/25, p50 0.32 s | [docs/MODEL_SELECTION.md](docs/MODEL_SELECTION.md) |
| Cost per 3-minute call | about Rs 6 (prototype stack, no telephony) | [docs/MODEL_SELECTION.md](docs/MODEL_SELECTION.md) section 5 |
| Golden business-logic fixture | reproduced exactly; independently recomputed | `tests/unit/test_business_logic_golden.py` |

## Requirement traceability

| Requirement (brief) | Code | Tests |
|---|---|---|
| Call proactively; when to call (planner) | `src/telecaller/domain/planner.py` | `test_planner_matches_golden_fixture` |
| Speak the retailer's language; switch language (S1) | `dialogue/language.py`, `dialogue/templates.py` | `test_S1_*`, `test_P0_every_callable_retailer_opens_in_its_language` |
| Recommend from history; how much | `domain/recommender.py`, `domain/features.py` | `test_replenishment_matches_golden_fixture`, `test_suggested_qty_exact_arithmetic` |
| Check distributor stock; out-of-stock request (S2) | `domain/order.py`, `data/repository.py` (`available_now`) | `test_S2_*`, `test_CS13_*`, `test_I2b_*` |
| Cross-sell and upsell | `domain/recommender.py` (`cross_sell_candidates`) | `test_CS14_*`, `test_cross_sell_tier_order_*` |
| Understand quantities and units ("10 boxes", S5) | `domain/quantity.py` | `test_M2_quantity_expressions` (55 expressions), `test_S5_*`, `test_CS07_*` |
| Resolve products ("small bottle") | `domain/catalog.py` | `test_CS12_*`, `test_E18_*` |
| Change quantities midway (S4) | `domain/order.py`, `dialogue/engine.py` | `test_S4_*`, `test_CS04_*`, `test_E56_*` |
| Read back and confirm; structured order JSON | `domain/order.py`, `domain/outcomes.py`, [docs/order.schema.json](docs/order.schema.json) | `test_I6_*`, `test_CS17_*`, `test_FR11_*` |
| Complaints about a previous order (S3) | `dialogue/engine.py` (`_complaint`) | `test_S3_*`, `test_CS06_*` |
| Refusal, busy, callback (S6) | `dialogue/engine.py`, `domain/callback_time.py` | `test_S6_*`, `test_CS02_*`, `test_E38_*` |
| Do-not-call; human hand-off; escalation queue | `dialogue/understanding.py`, `api/console_api.py` | `test_CS16_*`, `test_CS10_*`, `test_E62_*` |
| Integrate with an OMS | `api/console_api.py` (`POST /oms/v1/orders`, idempotent) | `test_FR11_oms_*` |

The full register (145 requirements with priorities and planned tests) is [docs/REQUIREMENTS.md](docs/REQUIREMENTS.md).

## Documents

- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md): architecture, the reasons for each choice, latency budget, failure modes (deliverable B)
- [docs/BUSINESS_LOGIC.md](docs/BUSINESS_LOGIC.md): when to call, what, how much, cross-sell, escalation, with worked examples (deliverable C)
- [docs/IMPACT.md](docs/IMPACT.md): business impact and unit economics (deliverable D)
- [docs/ROADMAP.md](docs/ROADMAP.md): pilot to production, and 5 lakh outlets a day (deliverables B and E)
- [docs/EDGE_CASES.md](docs/EDGE_CASES.md), [docs/MODEL_SELECTION.md](docs/MODEL_SELECTION.md), [docs/DATA_AUDIT.md](docs/DATA_AUDIT.md), [docs/EVAL_REPORT.md](docs/EVAL_REPORT.md), [docs/DEMO_SCRIPT.md](docs/DEMO_SCRIPT.md), [docs/ASSUMPTIONS.md](docs/ASSUMPTIONS.md), [docs/EVALUATION_GUIDE.md](docs/EVALUATION_GUIDE.md), [docs/adr/](docs/adr/)

## Repository layout

```
src/telecaller/  config.py · data/ (loader, schemas, SQLite repository) · domain/ (features, recommender, planner,
                 catalog, quantity, order, callback_time, outcomes) · dialogue/ (engine, understanding, language,
                 templates, rails, prompts) · providers/llm.py · channels/ (text_cli, voice_webrtc) · api/ · ui/
tests/           unit/ (data, domain, API) · scenarios/ (S1-S6, CS01-CS19) · fixtures/ (golden business logic)
eval/            spikes/ (model measurements) · run_eval.py
scripts/         audit_data.py · business_logic_reference.py · preflight.py · reset_demo_state.py · export_order_schema.py
docs/            requirements, data audit, model selection, architecture, business logic, edge cases, impact, roadmap
```

## Known limitations

- Speech accuracy was measured on synthetic voices; native-speaker listen tests and real retailer audio are pending.
- The browser call is a simulated outbound call; a telephony adapter (Exotel/Plivo/Twilio media streams) is designed but not built.
- Full spoken templates exist for Hindi, English and Tamil. The other eight languages have the opening, disclosure, identity question and read-back; the LLM phrases the rest. Assamese voice output needs a second TTS vendor (see [docs/adr/0006-assamese-voice.md](docs/adr/0006-assamese-voice.md)).
- The data is a small synthetic snapshot, so demand forecasting uses transparent heuristics instead of fitted models.

**Data note:** all retailer, product, price, purchase and inventory records are synthetic and illustrative, not Marico internal data. Public market figures in the impact and roadmap documents are cited separately.
