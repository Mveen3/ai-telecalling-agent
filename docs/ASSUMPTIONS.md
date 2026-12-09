# Assumptions

Every assumption the prototype or the documents rely on, where it is used, and how a pilot would replace it with evidence. Updated 2026-12-09: A14 revised; A15-A21 added for the LLM, the voices, hosting, speech-recognition hints and end-of-turn timing.

| # | Assumption | Used in | How to validate |
|---|---|---|---|
| A1 | The data's as-of date is 2026-11-20; "Days since last order" counts from it | All recency logic | Confirm the snapshot date with the data owner |
| A2 | Billing price (0.8 x MRP) is what the retailer pays; the margin quoted is MRP minus billing price | Order value, objection handling | Distributor price lists |
| A3 | No case or box size exists, so any multi-unit word is clarified in selling units | Quantity normaliser (I4) | A case-pack master from the distributors |
| A4 | The workbook README's "Saffola Gold = 1-litre packs" applies only to retailers who buy only the 1 L pack | SKU resolver (D21) | Field check with retailers who buy both packs |
| A5 | A SKU is "due" when days since the last order cover its usual cycle (due ratio >= 1); 0.8 puts it on the repeat list | Planner, repeat list | Pilot: replenishment timeliness vs holdout |
| A6 | Safety stock of 7 days; suggestions capped at 1.5x the larger of the last two orders | How much to suggest | Pilot: acceptance of suggested quantities |
| A7 | Priority weights 35/25/15/15/10 and a 20-point stock-block penalty | Planner | A/B test of call order on strike rate |
| A8 | Sanity limit: 3x history (at least 6 units) per line; 3x the larger of typical order value and basket value per order | Re-confirmation (I5) | Audio replay: mishearings caught vs needless re-confirmations |
| A9 | Calling hours 09:00-21:00 local time, inside the retailer's preferred window unless it asks for a callback | Planner, callbacks | Counsel's review of current rules |
| A10 | Escalation SLAs: high 2 working hours, normal next calling window, low 2 days | Escalation packets | Desk capacity in the pilot |
| A11 | Synthetic voices are a fair first test of speech recognition | Model selection | Real retailer audio and native-speaker tests |
| A12 | Human calling-team costs and productivity ranges in `docs/IMPACT.md` | Unit economics | Marico's own tele-sales figures |
| A13 | Call outcomes per window (connect rate 65%, 3-minute calls) in `docs/ROADMAP.md` | Capacity model | Pilot call logs |
| A14 | Provider list prices as published on 2026-12-08 and 2026-12-09: Sarvam speech-to-text Rs 0.49 per minute; Bulbul v4 Flash Rs 20 per 10K characters; Sarvam LLM at its introductory Rs 10 / 25 per 1M input / output tokens (ends 2026-12-31); Gemini at its per-token list price | Cost per call | Contracted volume prices |
| A15 | Gemini `gemini-3.6-flash` with thinking `minimal` is fast enough for the open-ended turns it handles: p95 0.90 s in the 25-case test from the development laptop, under the 1.2 s after which Sarvam starts in parallel (`llm.hedge_after_s`) | LLM chain (D24) | Measure from Cloud Run (Mumbai) to Vertex AI `global` with `scripts/e2e_live_demo.py --base-url`; count how often the hedge fires in call logs |
| A16 | Gemini on Vertex AI's `global` endpoint is acceptable for the demo because every record is synthetic; processing pinned to India would need Provisioned Throughput in `asia-south1` | Hosted demo (D26) | Data-residency review before any real retailer data is used |
| A17 | The Bulbul v4 Flash personas chosen by the project owner, Sanchita and Aditya, sound acceptable in all 10 Bulbul languages, and one persona speaking every language of a call is acceptable to retailers | Voices (D25) | Native-speaker listen tests per language with the audition recordings; a failing language gets its own voice in `tts.language_overrides` |
| A18 | Gemini TTS (`gemini-3.8-flash-lite-tts`) is an acceptable Assamese voice until Sarvam enables `as-IN`; without a Gemini key, the Bengali voice reading Assamese is acceptable only with a review flag | Assamese voice (D25, E36) | Assamese native-speaker listen test; Sarvam beta access for `as-IN` |
| A19 | One Cloud Run instance, with online phones and live calls in memory and SQLite in `/tmp` re-seeded on every start, is enough for a demo; losing records on a restart is acceptable because they are synthetic | Hosted demo (D26) | Production path in `docs/DEPLOYMENT.md` section 7 (Redis, Pub/Sub, Cloud SQL) |
| A20 | Speech recognition without brand hints, followed by the phonetic SKU resolver, recovers brand names better than sending a hint list: a live run with the full 21-phrase list returned a slice of the list as the transcript, while runs without hints heard "Livon serum 100 ml के 12 piece भेज दीजिए।" correctly | Speech-to-text (`STT_KEYTERMS` = `none` by default; `brands` or `full` to compare) | Brand accuracy on replayed real calls under each setting |
| A21 | 450 ms of silence ends a turn on the hosted WebSocket call (300 ms split "Haan ji, boliye" at the comma into two turns), 300 ms on the local WebRTC call and 500 ms on phone lines | Turn-taking (`endpointing` in `config/settings.yaml`) | Audio replay: premature cut-offs against the added latency |
