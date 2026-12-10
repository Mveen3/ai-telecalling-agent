# ADR 0007: Turn-taking and barge-in

- **Status:** Accepted, 2026-12-08; amended 2026-12-09 (as built: barge-in gate, uninterruptible opening, echo guard, 450 ms on the hosted call) and 2026-12-10 (faster barge-in: partials every 0.5 s, early gate on partials, phone-side ducking, silence timer paused by any sign of speech; see the updates below)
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

## Update 2026-12-10: faster barge-in, and no re-prompt while the retailer speaks

**Problem.** When the retailer talked over the agent, the agent stopped about 2 s later: the hosted end-to-end test measured 2.06-2.28 s from the start of the retailer's speech to the phone's `interrupt`. The gate waited for an interim transcript of 3 or more words, and Sarvam sends partials in bursts. Separately, the "hello, can you hear me?" re-prompt once fired while the retailer was still talking or thinking aloud: the timer only knew about the local Silero VAD (minimum volume 0.6), which can miss quiet speech that Sarvam still transcribes.

**Measured** (probe streaming synthesised retailer lines in real time to `saaras:v4`, 16 kHz, `codemix`, 2026-12-10):

| Signal | Arrives after the retailer starts |
|---|---|
| Sarvam `vad.speech_start` | 0.27-0.38 s (no words, so it cannot tell "haan" from a request) |
| First partial with words, `stream_type=balanced` (Sarvam's default) | 1.06-2.02 s; once nothing but blank partials for the whole 3.3 s line |
| First partial with words, `stream_type=fast` | 0.56-1.04 s |
| Final transcript after the end of speech | 0.09-0.25 s in both modes; finals identical in 12 of 12 utterances |

Partials are often English translations of the Hindi ("रुको, ..." arrived as "Wait, ...", "नहीं नहीं, बारह नहीं ..." as "No, actually, not twelve", "हाँ जी ..." as "Yes"); finals keep the spoken words.

**Decisions.**

1. **`stream_type=fast`** for Sarvam realtime STT (`stt_stream_type`, override with `STT_STREAM_TYPE=balanced`), because it halves the wait for the first words without changing the finals the engine reads.
2. **Early gate on partials** (`should_barge_in_early`), only while the agent speaks and never during the opening. Only words the agent is not saying in the line now playing count (a word of that line heard back may be echo; fuzzy match at 85 for words of 4+ letters). A stop word ("ruko", "rukiye", "nahi", "wait", "no", "hold", "sorry" ...) or a digit stops the agent at once; otherwise 2 content words are needed, or 1 once the retailer has spoken for 1.2 s (`INTERIM_LONG_SPEECH_S`). Backchannels, go-ahead words ("boliye", "bilkul") and the English of translated acknowledgements ("yes", "please", "tell", "me", "go", "ahead", "okay" ...; `INTERIM_FILLERS`) are never content, nor are one-letter fragments still being decoded. Finals keep the 2026-12-09 gate (`should_barge_in`), so a real "please tell me the price" still interrupts there.
3. **Phone-side ducking** (`TalkOverDetector` and `PcmPlayer` in `ui/assets/audio.js`). While the agent's audio plays, the phone watches the echo-cancelled microphone's loudness every 20 ms. When at least 8 of the last 10 frames (160 ms) are louder than all of: 0.015 RMS, 3.2 times the learned noise floor, and 2.0 times the learned echo leak times the agent's playback level (the loudest chunk of the last 0.35 s), it lowers the agent to 18% volume (about -15 dB) with a 40 ms ramp. The server's `interrupt` then stops everything at once and resets the volume. With no `interrupt`, the volume comes back after 1.2 s once the retailer has been quiet for 250 ms, and always after 3 s; after a restore the phone needs 400 ms of quiet before it can duck again, so steady noise cannot make the volume pump. A muted microphone never ducks, and no duck outlives the agent's line.
4. **Silence timer** (E31). Any sign of speech restarts the no-response count: Silero start or stop, Sarvam's server-VAD start or stop (`ProposedUserStarted/StoppedSpeakingFrame`, which the processor now reads), a partial or a final. The timer does not run while either VAD reports speech, and when it fires it first checks that `no_response_s` has really passed since the last sign. After a switch to the backup STT, Sarvam's speech state is dropped, because its end-of-speech can no longer pass the switcher.

**Results.** Live hosted test (`scripts/e2e_live_demo.py`, local server, real Sarvam and Gemini, two runs): 15/15 checks both times; the agent stopped **0.61 s** after the retailer started speaking (2.06-2.28 s before), triggered by the partial "रुक" (the first syllables of "रुको"); first reply audio 0.74-0.92 s after the end of speech, as before. Against the deployed Cloud Run service (`--base-url`, revision with this change): 15/15 on the first run after the deploy and on a warm run; on the warm run the agent stopped **0.55 s** after the retailer started speaking, with replies 0.69 s and 0.80 s after the end of speech. A request without a stop word ("Saffola Gold ek litre ...") waits for its second content word, about 1.0-1.1 s in the probe. On the phone, the detector decides to duck after 140-180 ms of speech in the harness scenarios (normal, quiet and loud-over-strong-echo voices); the 40 ms ramp and the device's own audio latency (typically 20-80 ms; Bluetooth more) come on top, so the agent is heard to yield about 0.2-0.3 s after the retailer starts.

**Alternatives considered.**

| Option | Why not chosen |
|---|---|
| Stop the agent on voice activity alone (Silero or Sarvam's `vad.speech_start`, about 0.3 s) | Every "haan", cough or burst of echo would cut the agent off and lose the rest of its line; telling a backchannel from a request needs words |
| Stop playback on the phone at its own detection | Same problem, and a stopped line cannot be resumed mid-sentence; ducking is reversible |
| A neural VAD in the browser | Needs a model download and more CPU on low-end phones; a volume dip does not need it |
| A new phone-to-server "talking" message | A protocol change that would not stop the agent any sooner: the server still needs words before it can decide |
| Keep the 3-word interim rule | Measured 2.0-2.3 s |

**Risks and mitigations.**

- *Echo on a loudspeaker.* The browser's echo canceller removes most of it; the playback-relative gate learns the remaining leak from frames with no speech (up quickly, down slowly). In the harness, echo leaking up to 60% of the playback (100 ms late) never ducks, and a loud voice over a 30% leak still ducks in 140 ms. The worst case is a short volume dip, never a stop. On the server, words of the line now playing do not count in partials, and the 3-word echo guard still applies.
- *Quiet speaker next to loud playback.* The phone may not duck; the server still stops the agent on the words.
- *Translated partials.* A real interruption made only of filler words ("please tell me") waits for the final, as before. A single acknowledgement word that is not on the filler list ("correct", "perfect") needs a second word or 1.2 s of speech.
- *Sarvam's partial cadence* is a provider behaviour. `STT_STREAM_TYPE=balanced` restores the default, and the final-transcript gate remains the backstop.

**Tests.** `tests/unit/test_voice_barge_in.py`: the gate (stop words and digits, two content words then one, translated backchannels, echo words, fragments), the `fast` stream setting, the processor (a partial alone stops the agent, before its own caption; no stop for acknowledgements, echo words or during the opening; one word after 1.2 s), and E31 (partials and Sarvam's VAD keep the re-prompt off; the ladder works again after speech ends with no turn; failover drops Sarvam's speech state). `tests/unit/test_voice_full_call.py::test_E33_full_call_partial_transcript_stops_the_agent_before_any_final`: through the real pipeline, the phone receives `interrupt` within 0.3 s of a "Wait," partial, before any final exists. `tests/unit/test_ui_audio_js.py` with `tests/unit/js/talkover_harness.mjs` (Node): duck within 200 ms for normal, quiet and loud-over-echo voices; no duck for echo, clicks, the retailer's own turn or a muted microphone; restore after a backchannel (1.2 s) and after steady noise (3 s, no pumping); the server's interrupt stops ducked playback and resets the volume; no duck outlives the line.

The consequence above ("an interruption is detected on the final transcript") no longer holds: the server decides on the first partial that carries a request, and the phone lowers the agent's volume before that.

## Related

D02, D03
