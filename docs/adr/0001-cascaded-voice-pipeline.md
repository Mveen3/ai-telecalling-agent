# ADR 0001: Cascaded voice pipeline (STT → dialogue engine → TTS)

- **Status:** Accepted, 2026-12-08
- **Decision ID:** D01

## Context

The agent must take orders reliably by voice in 10 Indian languages, call tools exactly (stock, cart, records), and expose every stage for latency and quality measurement.

## Decision

Stream audio through speech-to-text, a dialogue engine (code plus an LLM), and text-to-speech, each a replaceable stage.

## Why

- Cascades are stronger on spoken tool use in Indic languages than speech-to-speech models (VoiceAgentBench, arXiv 2510.07978).
- Each stage can use the best Indian provider (Sarvam STT and Bulbul voices) and be measured on its own (`docs/design/MODEL_SELECTION.md`).
- Code sits between understanding and speaking, so prices, stock and order state never depend on a model.

## Alternatives considered

| Option | Why not chosen |
|---|---|
| Speech-to-speech model (native audio in and out) | weaker Indic tool use; no choice of Indian-trained voice; opaque state, hard to test |
| Single vendor voice-agent platform | less control over rules, rails and records; per-minute platform fees |

## Consequences

Three network hops per turn, so every stage streams and fixed lines are pre-rendered (latency budget in `docs/design/ARCHITECTURE.md` 2.9).

## Revisit if

A native-audio model beats the cascade on our Indic tool-use test set.

## Related

D02, D03, D04, D06
