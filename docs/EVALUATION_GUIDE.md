# Evaluation guide: where to find the evidence

A map from each evaluation parameter in the brief (Part E) and each deliverable (Part B, section 5) to the files, tests and documents that evidence it. Every test named here runs offline with `pytest`.

## Evaluation parameters

| Parameter (weight) | Evidence |
|---|---|
| **Working prototype and functional completeness (25%)** | Browser voice call `src/telecaller/channels/voice_webrtc.py`; text simulator `channels/text_cli.py`; end-to-end sample calls with order JSON in `outputs/samples/`; scenario suite `tests/scenarios/` (30 of 30 pass^3, `docs/EVAL_REPORT.md`); demo video (README) |
| **Conversation quality and naturalness (20%)** | Persona and templates in 11 languages `dialogue/templates.py` (native script, female voice forms); language policy `dialogue/language.py` (`test_S1_*`); short turns and one question per turn; barge-in gate for backchannels (`test_E34_backchannels_are_not_turns`); voice choice and evidence `docs/MODEL_SELECTION.md` |
| **Business logic and personalisation (20%)** | `docs/BUSINESS_LOGIC.md` (formulas, worked examples on real IDs); planner, recommender, quantities `src/telecaller/domain/`; golden fixture reproduced exactly `tests/unit/test_business_logic_golden.py`; independent recomputation (`docs/DATA_AUDIT.md` section 8) |
| **Technical architecture and integration (15%)** | `docs/ARCHITECTURE.md` (decisions D01-D23 with reasons and alternatives); provider interfaces with fallbacks `providers/llm.py`; order schema `docs/order.schema.json`; idempotent mock OMS `api/console_api.py` (`test_FR11_oms_*`); SQLite repository behind an interface `data/repository.py` |
| **Exception handling and reliability (10%)** | `docs/EDGE_CASES.md` (every CS, S and E case with its mechanism); order invariants I1-I10, one test each `tests/unit/test_order_and_callbacks.py`; understanding ladder and escalation packets (`test_CS18_*`, `test_E62_*`); LLM fallback chain and rails `dialogue/rails.py` |
| **Commercial thinking and scalability (10%)** | `docs/IMPACT.md` (KPIs, unit economics, sensitivity, pilot design); `docs/ROADMAP.md` (capacity for 5 lakh outlets a day, compliance, operations) |

## Deliverables

| Deliverable | Where |
|---|---|
| A. Working prototype | Code in `src/telecaller/`; README quickstart; `outputs/samples/`; demo video |
| B. Product and technology architecture | `docs/ARCHITECTURE.md`, `docs/MODEL_SELECTION.md`, `docs/adr/` |
| C. Business logic | `docs/BUSINESS_LOGIC.md`, `scripts/business_logic_reference.py`, `tests/fixtures/golden_business_logic.json` |
| D. Business impact assessment | `docs/IMPACT.md` |
| E. Future roadmap | `docs/ROADMAP.md` |

## Surprise scenarios

| Scenario | Tests | Sample call |
|---|---|---|
| S1 Hindi → English | `test_S1_switches_to_english_on_first_full_sentence`, `test_S1_implicit_switch_without_request`, `test_S1_hinglish_with_english_words_stays_hindi` | `outputs/samples/02_S1_hindi_to_english_R059.md` |
| S2 Out-of-stock request | `test_S2_out_of_stock_request_gets_alternative_and_demand_gap`, `test_S2_quantity_not_carried_to_alternative` | `03_S2_out_of_stock_R059.md` |
| S3 Complaint about a previous order | `test_S3_complaint_grounded_in_transaction_and_escalated` | `04_S3_complaint_R059.md` |
| S4 Quantity change midway | `test_S4_midway_quantity_change_reflected_in_final_order` | `05_S4_quantity_change_R059.md` |
| S5 "10 boxes" | `test_S5_ten_boxes_clarified_before_any_line` | `06_S5_boxes_R059.md` |
| S6 Refusal then callback | `test_S6_refusal_then_callback_task_created_no_order` | `07_S6_refusal_callback_R059.md` |

## How to verify in five minutes

1. `pytest` (198 tests, about 15 seconds, no keys).
2. Read `outputs/samples/01_hindi_full_order_R059.md` and its `.order.json`.
3. `python -m telecaller.channels.text_cli --retailer R059` and try your own variant of a surprise scenario.
4. Skim the summary of `docs/ARCHITECTURE.md` and the worked examples in `docs/BUSINESS_LOGIC.md`.
