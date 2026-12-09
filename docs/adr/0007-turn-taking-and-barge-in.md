# ADR 0007: Turn-taking and barge-in

- **Status:** Accepted, 2026-12-08; amended 2026-12-09 (as built: barge-in gate, uninterruptible opening, echo guard, 450 ms on the hosted call; see the update below)
- **Decision ID:** D08

## Context

Retailers pause mid-order ("ek minute... haan, Parachute...") and say "haan" or "hmm" while the agent speaks; the agent must not cut them off, must not treat a backchannel as a confirmation, and must stop at once when interrupted.

## Decision

Sarvam's server VAD decides end of turn (`endpointing="vad"`, about 300 ms silence; 450 ms on the hosted WebSocket call since 2026-12-09). A local Silero VAD is attached only because Pipecat times latency with it. STT interruptions are off (`should_interrupt=False`); `DialogueProcessor` gates them: while the agent speaks, a pure backchannel is ignored and real speech (or "nahi", "ruko", "wait") interrupts.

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

## Update 2026-12-09: as built

Implemented in `src/telecaller/channels/dialogue_processor.py`, shared by the hosted WebSocket call and the local WebRTC call. Each final transcript passes three gates before it becomes an engine turn:

- **Barge-in gate** (`should_barge_in`). While the agent speaks, an always-interrupt word ("nahi", "ruko", "wait", "stop", "galat", and their Tamil, Telugu, Kannada, Malayalam and Marathi equivalents) or a digit interrupts even alone; otherwise at least 2 words that are not backchannels are needed. Backchannels and short replies ("haan", "hmm", "boliye", "theek hai") neither interrupt nor become a turn. An interim transcript of 3 or more words that passes the gate stops the agent before the final arrives, so the consequence above ("detected on the final transcript") no longer holds for longer interruptions. The phone receives `{"type":"interrupt"}` and drops its queued audio. Tests: `test_E33_barge_in_gate_needs_content_or_an_interrupt_word`, `test_E34_backchannels_are_not_turns`.
- **Uninterruptible opening.** Speech heard while the opening plays (greeting, AI disclosure, recording notice, how to opt out, identity question) is dropped: a "hello?" on picking up neither cuts the disclosure off nor answers the identity question before it is asked. The one exception is an opt-out ("call mat karna", "don't call me"): it stops the opening at once and is honoured (C-1); a possible opt-out is confirmed first. Tests: `test_E34_speech_during_opening_and_backchannels_are_not_turns`, `test_C1_opt_out_during_the_opening_stops_it_and_ends_the_call`, `test_C1_possible_opt_out_during_the_opening_is_confirmed_not_assumed`.
- **Echo guard** (`is_probable_echo`). A transcript is dropped as the agent's own voice leaking back from the phone's speaker only when all of these hold: it began while the agent was speaking or within 1.0 s after its audio stopped (`ECHO_TAIL_S`); it has at least 3 words (`ECHO_MIN_TOKENS`), so "haan" or "nahi ji" is never echo; it is at most 10 characters longer than the agent's line; at least 80% of its words occur in one of the agent's last two lines (`ECHO_MIN_OVERLAP` 0.8); and RapidFuzz `partial_ratio` against that line is at least 85 (`ECHO_MIN_SCORE`). Tests: `test_E33_echo_of_agent_line_is_detected`, `test_E33_short_answers_and_own_sentences_are_never_echo`.
- **End-of-turn silence: 450 ms on the hosted call** (`endpointing.silence_ms_ws` in `config/settings.yaml`). At 300 ms, Sarvam split "Haan ji, boliye" at the comma into two turns, and the second fragment arrived after the reply had started. At 450 ms the hosted end-to-end test (`scripts/e2e_live_demo.py`, 13/13 checks, local server, real Sarvam and Gemini) measured first reply audio 0.59 s and 0.72 s after the end of speech, including the 450 ms. The local WebRTC call keeps 300 ms (`silence_ms_webrtc`); 500 ms is set aside for a phone-line adapter (`silence_ms_phone`). A split that still happens cannot cut the reply off, because the barge-in gate ignores a short trailing fragment such as "Boliye.".
- **Not built.** The completeness wait (up to 0.7 s when a transcript ends mid-item, `endpointing.completeness_wait_s`) is configured but not wired into the pipeline; the engine's history keeps the full text of an interrupted reply instead of trimming it to the audio actually played.
- **Barge-in, end to end.** `test_E33_full_call_barge_in_stops_the_agent_and_backchannels_do_not` runs a whole call through the real pipeline (`run_voice_call`, the WebSocket transport, the VAD and the dialogue processor) with scripted speech services that play audio in real time: a backchannel during the agent's line leaves it playing, a real request stops it (the phone gets `interrupt`) and is answered. The live check is step 6 of `scripts/e2e_live_demo.py`.
- **Silence after the agent's line** is handled by a re-prompt ladder, not by Pipecat's idle timeout (ADR 0022).

## Related

D02, D03
