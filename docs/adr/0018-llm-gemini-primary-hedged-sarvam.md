# ADR 0018: LLM: Gemini Flash as the main LLM, with Sarvam as a hedged fallback

- **Status:** Accepted, 2026-12-09 (decided by the project owner). Supersedes ADR 0004 for the primary model. Model chosen by the paid-tier re-run: `gemini-3.6-flash`, thinking `minimal`. Amended 2026-12-10: the hosted demo reaches Gemini through the Gemini API, not Vertex AI, after measuring both routes (see "Amendment" below).
- **Decision ID:** D24

## Context

The project owner wants one model family with stronger reasoning for every place an LLM is used: open-ended turns in the call and the offline evaluation judge. The demo will be hosted on Google Cloud with Vertex AI. Speech stays with Sarvam.

The engine is "rules first, LLM last" (D23). Order lines, quantities, confirmations, opt-outs, complaints and callbacks are decided by tested code. The LLM only phrases open-ended turns, and its replies pass output rails. So the LLM's latency affects only some turns, but on those turns it adds directly to the silence the retailer hears.

Measured on 2026-12-09 from the development laptop:
- `sarvam-105b-conversations`: p50 0.32 s, p95 0.58 s, 23/25 on the 25-case Hinglish/Tamil tool-calling test (`eval/spikes/results/`).
- Gemini over the Gemini API: 1-7 s per reply with HTTP 503 "high demand" and 429 errors. The key's project turned out to be on the **free tier** (20 requests per day per model), so these numbers do not represent the paid service.
- `gemini-3.7-flash` and `gemini-3.8-flash` reject `thinkingLevel: minimal` (HTTP 400); `low` is their floor.
- Paid-tier re-run with a billed key (same harness, 25 cases each):
  - `gemini-3.6-flash` (minimal): 22/25, p50 0.81 s, p95 0.90 s.
  - `gemini-3.5-flash` (minimal): 22/25, p95 1.14 s.
  - Flash-Lite models: 19-20/25, p50 0.60-0.68 s.
  - 3.7 and 3.8 Flash (low): 20-21/25, p50 about 3 s.
  - Sarvam, same session: 20/25, p50 0.29 s.
  - Details: `docs/design/MODEL_SELECTION.md` section 9.1.

## Decision

1. **Primary:** `gemini-3.6-flash` with `thinking_level: minimal`, the best pass rate with a sub-second p95 in the paid-tier re-run. It is set in `llm.primary`; `LLM_PRIMARY_MODEL` overrides it without a rebuild.
   - Locally it is reached through the Gemini API key.
   - On Cloud Run it is also reached through the Gemini API, with the key in Secret Manager (amended 2026-12-10; the original plan was Vertex AI with the service account, kept as `GEMINI_BACKEND=vertex`).
2. **Hedged fallback:** if Gemini has not answered within `llm.hedge_after_s` (1.2 s), `sarvam-105b-conversations` starts in parallel, and the first valid answer is used. If both fail, the engine speaks its scripted safe reply, offers a callback and raises a `system_failure` escalation.
3. **Evaluation judge:** Gemini with `thinking_level: medium`, offline. It scores naturalness and compliance; deterministic tests still decide pass or fail.

## Why

- **Owner's decision.** Gemini's Flash models are stronger general reasoners than the current primary, and the whole product moves to one cloud.
- **Hedging caps the worst case.** A slow Gemini turn costs at most about 1.2 s plus Sarvam's 0.3-0.6 s, instead of a multi-second silence. This is the "hedged request" pattern for tail latency (Dean and Barroso, *The Tail at Scale*, CACM 2013).
- **The rules-first engine keeps the exposure small.** Most turns never call an LLM.

## Alternatives considered

| Option | Why not chosen |
|---|---|
| Keep Sarvam as the primary | Fastest measured option. Not chosen because the owner prefers Gemini's reasoning; it stays as the hedge. |
| Gemini with no hedge | A slow or overloaded turn would leave the retailer in silence; observed 503s and 2-7 s replies on 2026-12-09 |
| Gemini Live / native-audio models | Replaces the cascade (ADR 0001), so no Indian-trained voice choice and weaker control of each stage |
| Claude Haiku, GPT models | No keys; not run |

## Consequences

- **Two LLM vendors in the call path.** A losing hedged request still finishes in the background and is billed, at a few paise.
- **The judge is from the same family as the agent's open turns.** Mitigations: most agent lines are code templates rather than LLM text, and pass/fail never depends on the judge. The planned calibration against about 20 human-labelled transcripts has not been done yet (ADR 0017).
- **Data handling.** On the paid tier and Vertex AI, prompts are not used to train Google models. Neither the Gemini API nor Vertex `global` guarantees processing in India, so the hosted demo handles synthetic data only. Processing in India would need Vertex AI in `asia-south1` (a Flash model answered pay-as-you-go there on 2026-12-10; confirm the residency terms) or Sarvam's India-hosted LLM as the primary (`docs/business/ROADMAP.md` section 2).

## Amendment (2026-12-10): Gemini API over Vertex AI on Cloud Run

The first deployment used Vertex AI with the service account. Every Gemini request failed and the hedge answered with Sarvam, because Vertex AI returned HTTP 404 for `gemini-3.6-flash` ("not found or your project does not have access") in every location probed on 2026-12-10: `global`, the `us` and `eu` multi-regions, `asia-south1`, `asia-southeast1`, `asia-northeast1`, `us-central1` and `europe-west4` (`asia-south2` answered HTTP 501 for every model). The same 25-case harness was then run from India on both routes (`eval/spikes/results/llm_r2-*.json`, `llm_vertex-*.json`):

| Route and model | Passed | p50 | p95 |
|---|---|---|---|
| **Gemini API, `gemini-3.6-flash`** | **22/25** | **0.78 s** | **1.02 s** |
| Gemini API, `gemini-3.5-flash` | 22/25 | 0.82 s | 0.98 s |
| Vertex AI `asia-southeast1`, `gemini-3.5-flash` | 21/25 | 1.05 s | 1.34 s |
| Vertex AI `asia-south1`, `gemini-3.5-flash` | 21/25 | 1.14 s | 1.44 s |
| Vertex AI `global`, `gemini-3.5-flash` | 21/25 | 1.19 s | 9.81 s |
| `sarvam-105b-conversations` (2026-12-09 run) | 20/25 | 0.29 s | - |

**Decision:** the deploy script defaults to `GEMINI_BACKEND=ai_studio` with `gemini-3.6-flash`. It is the most accurate and the fastest Gemini option measured, about 0.3 s per open turn quicker than the best Vertex route, and the Vertex `global` tail (p95 9.8 s) would trip the 1.2 s hedge often. Sarvam stays the hedge: Gemini is neither very slow nor less accurate than Sarvam here, so the owner's condition for making Sarvam the main LLM (both at once) is not met.

**Trade-offs:** production now holds an API key (in Secret Manager, readable only by the service account) instead of keyless service-account access, and neither route guarantees processing in India, so the demo stays on synthetic data. `GEMINI_BACKEND=vertex` (default `gemini-3.5-flash` in `asia-southeast1`) restores keyless access in one redeploy. Notably, `gemini-3.5-flash` answered pay-as-you-go requests in `asia-south1` (Mumbai) in this test, which is the most direct route for processing in India once its data-residency terms are confirmed.

## Revisit if

- Live calls show a tool-turn p95 above 1.5 s, or the full evaluation's pass rate drops: change the model id (`gemini-3.5-flash` is the runner-up), or make Sarvam the primary again.
- Vertex AI gives this project access to `gemini-3.6-flash` (re-run the harness on Vertex, ideally `asia-south1`), or real retailer data must be processed in India (move to Vertex `asia-south1` or Sarvam).

## Related

ADR 0004 (superseded), ADR 0009 (rails), ADR 0017 (judge), D23 (rules first)
