# ADR 0017: Evaluation: deterministic pass/fail, an LLM judge only for naturalness

- **Status:** Accepted, 2026-12-08
- **Decision ID:** D18

## Context

Results must be reproducible; naturalness needs a human-like judgement.

## Decision

Scenario tests decide pass/fail (pass^k, `eval/run_eval.py`); an LLM judge from a different model family (Gemini, offline, synthetic transcripts only) scores naturalness, calibrated on about 20 hand-labelled transcripts (a user action).

## Why

- Deterministic tests give identical results on every run; a different-family judge avoids self-preference.

## Alternatives considered

| Option | Why not chosen |
|---|---|
| Judge-only scoring | not reproducible |
| Human-only scoring | slow |

## Consequences

The judge is not yet run; the report says so.

## Revisit if

Judge agreement with the labelled set below 80%.

## Related

D04
