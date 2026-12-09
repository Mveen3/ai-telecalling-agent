# ADR 0018: LLM: Gemini Flash as the main LLM, with Sarvam as a hedged fallback

- **Status:** Accepted, 2026-12-09 (decided by the project owner). Supersedes ADR 0004 for the primary model. Model chosen by the paid-tier re-run: `gemini-3.6-flash`, thinking `minimal`.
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
  - Details: `docs/MODEL_SELECTION.md` section 9.1.

## Decision

1. **Primary:** `gemini-3.6-flash` with `thinking_level: minimal`, the best pass rate with a sub-second p95 in the paid-tier re-run. It is set in `llm.primary`; `LLM_PRIMARY_MODEL` overrides it without a rebuild.
   - Locally it is reached through the Gemini API key.
   - On Cloud Run it is reached through **Vertex AI** with the service account's own credentials. Location defaults to `global`, because Google's model pages list pay-as-you-go Gemini Flash only on `global` and the `us`/`eu` multi-regions. In `asia-south1` (Mumbai) the same pages list only some Flash models (Gemini 3.5 Flash, 3.5 Flash-Lite and 2.5 Flash, not `gemini-3.6-flash`), and only through Provisioned Throughput, a fixed commitment bought for a term.
2. **Hedged fallback:** if Gemini has not answered within `llm.hedge_after_s` (1.2 s), `sarvam-105b-conversations` starts in parallel, and the first valid answer is used. If both fail, the engine speaks its scripted safe reply, offers a callback and raises a `system_failure` escalation.
3. **Evaluation judge:** Gemini with `thinking_level: medium`, offline. It scores naturalness and compliance; deterministic tests still decide pass or fail.

## Why

- **Owner's decision.** Gemini's Flash models are stronger general reasoners than the current primary, and the whole product moves to one cloud.
- **No key in production.** Vertex AI authenticates with the Cloud Run service account.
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
- **Data handling.** On the paid tier and Vertex AI, prompts are not used to train Google models. The `global` endpoint does not guarantee processing in India, so the hosted demo handles synthetic data only. Processing in India would need either a Flash model listed in `asia-south1` on a Provisioned Throughput commitment (after re-running the tool-calling test on that model) or Sarvam's India-hosted LLM as the primary (`docs/ROADMAP.md` section 2).

## Revisit if

- Live calls show a tool-turn p95 above 1.5 s, or the full evaluation's pass rate drops: change the model id (`gemini-3.5-flash` is the runner-up), or make Sarvam the primary again.
- Vertex AI offers the chosen model in `asia-south1` (pay-as-you-go or Provisioned Throughput), or real retailer data must be processed in India.

## Related

ADR 0004 (superseded), ADR 0009 (rails), ADR 0017 (judge), D23 (rules first)
