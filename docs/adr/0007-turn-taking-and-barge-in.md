# ADR 0007: Turn-taking and barge-in

- **Status:** Accepted, 2026-12-08
- **Decision ID:** D08

## Context

Retailers pause mid-order ("ek minute... haan, Parachute...") and say "haan" or "hmm" while the agent speaks; the agent must not cut them off, must not treat a backchannel as a confirmation, and must stop at once when interrupted.

## Decision

Sarvam's server VAD decides end of turn (`endpointing="vad"`, about 300 ms silence). A local Silero VAD is attached only because Pipecat times latency with it. STT interruptions are off (`should_interrupt=False`); `DialogueProcessor` gates them: while the agent speaks, a pure backchannel is ignored and real speech (or "nahi", "ruko", "wait") interrupts.

## Why

- Smart Turn is not trained on 7 of the 10 languages and is bypassed with server endpointing; a second VAD deciding turns cost about 0.8 s in Sarvam's test.
- Ignoring backchannels while speaking means a "haan" during the read-back can never confirm an order (`test_E34_backchannels_are_not_turns`).

## Alternatives considered

| Option | Why not chosen |
|---|---|
| Smart Turn as the end-of-turn model | untrained on most of the languages |
| Raw VAD interruptions | every "hmm" would cut the agent off |

## Consequences

An interruption is detected on the final transcript (after the retailer's phrase), not on the first syllable.

## Revisit if

Audio replay shows more than 10% premature cut-offs or missed interruptions.

## Related

D02, D03
