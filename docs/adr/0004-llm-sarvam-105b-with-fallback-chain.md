# ADR 0004: LLM: sarvam-105b-conversations, with a fallback chain

- **Status:** Superseded on 2026-12-09 by ADR 0018 (the project owner chose Gemini as the main LLM; Sarvam is now the hedged fallback). Accepted 2026-12-08.
- **Decision ID:** D04, D05

## Context

An LLM is needed for open-ended turns (questions, unusual phrasings) with fast, correct tool calls in Hinglish and Tamil. The initial default was Gemini 3.6 Flash.

## Decision

Primary `sarvam-105b-conversations` (reasoning off, 2.5 s timeout, 1 retry); fallback `gemini-3.1-flash-lite` (4 s); if both fail, a scripted safe reply with a callback offer and a `system_failure` escalation.

## Why

- 25-case Hinglish/Tamil tool-calling test: 23/25, p50 0.32 s, p95 0.58 s (`eval/spikes/results/llm_sarvam-105b-conversations.json`).
- About Rs 0.1-0.3 per call at the introductory price; India-hosted; Apache-2.0 weights allow self-hosting later.
- Gemini 3.6 Flash leads third-party voice benchmarks but the project's paid key had no credit and the free tier took about 41 s per turn.

## Alternatives considered

| Option | Why not chosen |
|---|---|
| Gemini 3.6 Flash (initial default) | no paid credit; free tier 5/8 and 41 s per turn |
| gemini-3.1-flash-lite as primary | 16/25 with 5 errors or timeouts |
| sarvam-105b with reasoning | 8/25, p50 2.2 s |
| Claude Haiku 5.5 | not run (no key) |

## Consequences

The two misses (a false "noted"; a tool call with no reply) are blocked by rails and `say_hint` templates (ADR 0009); with rules first (D23) the LLM is used only for open-ended turns.

## Revisit if

Pass rate below 90% on the full evaluation, tool-turn p95 above 1.5 s, or a paid Gemini key becomes available (re-run the test first).

## Related

D10, D23
