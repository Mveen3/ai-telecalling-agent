# ADR 0005: Text-to-speech: Sarvam Bulbul v3, voice priya

- **Status:** Superseded on 2026-12-09 by ADR 0019 (Bulbul v4 Flash personas chosen by the project owner). Previously: Accepted, 2026-12-08
- **Decision ID:** D06

## Context

The voice must be trained on native Indian speakers, sound natural in 10 languages, keep one persona through a language switch, and stream.

## Decision

Bulbul v3 with the female voice `priya` over WebSocket, sentence by sentence, native-script text with English product names, Hindi verbs in feminine forms ("बोल रही हूँ"), preprocessing on for numbers.

## Why

- Indian-built voices with stated provenance; the same speaker in every Bulbul language.
- Whole-line REST synthesis took p50 5.8 s in our test, so streaming and pre-rendered fixed lines are required (`docs/design/MODEL_SELECTION.md` 4.2).

## Alternatives considered

| Option | Why not chosen |
|---|---|
| Bulbul v4 Flash | cheaper (Rs 20 per 10K characters) but no Malayalam or Odia personas and male-only Tamil personas |
| ElevenLabs, Cartesia, Google voices | no documented Indian training data (provenance rule) |
| Indic Parler-TTS for live speech | too slow on a 4 GB GPU for live turns |

## Consequences

Text-to-speech is about 70% of the per-call cost; pre-rendering fixed lines saves about 30% of characters.

## Revisit if

A native-speaker listen test fails in a language, or v4 Flash passes the same test (cost saving).

## Related

D07
