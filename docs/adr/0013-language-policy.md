# ADR 0013: Language policy and detector interface

- **Status:** Accepted, 2026-12-08
- **Decision ID:** D14

## Context

Scenario S1 is judged on switching from Hindi to English; Hinglish must stay Hindi; voice and text modes must behave the same.

## Decision

Start in the preferred language; switch at once on an explicit request; otherwise switch on the first full sentence in another language (confidence ≥ 0.8, at least 3 non-entity words). A `LanguageDetector` interface: STT fields in voice, a local deterministic detector in text and tests.

## Why

- `test_S1_*` (explicit, implicit, Hinglish-stays-Hindi) pass on the rules path.

## Alternatives considered

| Option | Why not chosen |
|---|---|
| Script-only detection | an STT set to Hindi may write English in Devanagari |
| Always wait two turns | fails S1 |

## Consequences

Thresholds need tuning on real audio.

## Revisit if

-

## Related

D06, D03
