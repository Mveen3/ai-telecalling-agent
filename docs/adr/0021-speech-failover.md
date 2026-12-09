# ADR 0021: Speech failover: Gemini takes over when Sarvam speech fails during a call

- **Status:** Accepted, 2026-12-09. Extends ADR 0003 (speech-to-text) and ADR 0019 (text-to-speech).
- **Decision ID:** D27

## Context

Every voice call depends on Sarvam twice: `saaras:v4` realtime speech-to-text and Bulbul v4 Flash text-to-speech. The LLM already had a hedged fallback (ADR 0018), but a Sarvam outage, quota error or rejected key left the call deaf or mute: the retailer heard nothing, and the call ended only when Pipecat's idle timeout fired. Requirement E45 asks for a failover to a secondary provider during the call.

Two Pipecat facts shaped the design (Pipecat 1.18 source):
- When the Sarvam STT socket drops, the service tries to reconnect 3 times about 4 s apart and only then marks itself unusable. For those ~12 s it is still "usable", so a switcher that waits for unusability leaves the retailer unheard.
- Sarvam TTS reports a closed socket ("WebSocket not ready") only as a log warning, with no error frame. The only reliable signal is that no audio starts after a line was sent.

## Decision

- **STT.** A Pipecat `ServiceSwitcher` holds `[SarvamRealtimeSTTService, GeminiSTTService]` with our own `SpeechFailoverStrategy` (`speech/failover.py`):
  - it switches to the backup on the first provider-health error from the active service: connectivity, server, quota, rate limit, authentication, authorisation, invalid request, or a service that has become unusable;
  - it never switches back during a call and never wraps around to Sarvam.
- **Backup STT** (`speech/gemini_stt.py`): a segmented service. The local Silero VAD cuts each utterance; the WAV goes inline to `gemini-3.1-flash-lite` with a JSON schema (`{"text": ...}`), temperature 0, and a prompt that asks for the words as spoken (Devanagari or romanised Hinglish as the speaker used, brand names in Latin script, quantities as digits). The language is left to the engine's local detector.
- **TTS.** A switcher holds `[Sarvam TTS, GeminiTTSService]`. The dialogue processor arms a watchdog for every line it sends: if no audio starts within `speech_failover.tts_timeout_s` (4 s), or the Sarvam TTS reports an error, it interrupts, switches to Gemini TTS with the persona's Gemini voice, and speaks the same line again. Every later line, in every language, is spoken by Gemini (`plan_tts(..., sarvam_ok=False)`).
- **Without a backup** (no `GEMINI_API_KEY`, or `speech_failover.enabled: false`): Sarvam runs alone as before. A line that never plays (or two given-up lines in a row) means no voice is left, and the call ends as a system failure: outcome `SYSTEM_FAILURE`, review flag `speech_outage:tts`, an escalation and a callback owned by a person. The silence ladder (ADR 0022) is kept for a retailer who stops answering, not for a voice that cannot speak. The same applies when every speech-to-text service is unusable (`speech_outage:stt`); the agent then says one closing line, because it can still be heard.
- **Records:** the review flag `speech_failover:stt` or `speech_failover:tts` on the call log and order, and a `call.failover` event that the console shows as a notice.

## Why

- **The retailer is not left in silence.** At call start, the backup was active 0.01 s after Sarvam's connection was refused (test `test_E45_sarvam_unreachable_at_call_start_hands_over_and_the_call_still_starts`, real Sarvam service against a closed local port). A wait for unusability would have cost about 12 s.
- **Measured backup quality** (`eval/spikes/gemini_stt_spike.py`, six synthetic retailer lines with 17 order entities, Hindi, Hinglish and English): `gemini-3.1-flash-lite` kept 17/17 entities with no artefacts, p50 2.13 s per utterance. `gemini-3.6-flash` (thinking `minimal`) was faster (p50 1.61 s) but in one line dropped "Please send 20", losing the quantity, and wrote a "00:00" timestamp instead; `gemini-3.5-flash` kept 17/17 at p50 1.96 s but wrote brand names in Devanagari. A live check through the shipped service returned "Parachute ke 15 aur Saffola Gold ke 5" in 2.2 s.
- **Same vendor as the LLM.** Gemini is already the main LLM (ADR 0018) and the Assamese voice (ADR 0019), so the failover adds no new account or key.
- **No switching back.** A provider that failed once in a call is likely to fail again; flipping back and forth would change the voice twice.

## Alternatives considered

| Option | Why not chosen |
|---|---|
| Pipecat's `ServiceSwitcherStrategyFailover` | Switches only when the service becomes unusable (about 12 s of reconnects for Sarvam STT) and wraps around to the first service |
| Sarvam REST STT per turn as the backup | Same vendor: an outage or a rejected key usually hits both |
| A streaming backup STT (Soniox, Deepgram, Google Chirp) | New account and key on the last day; Soniox has no Odia or Assamese |
| End the call with an apology | Loses the order; the retry booking (ADR 0022) still applies if the backup also fails |

## Consequences

- A failed-over turn is slower: about 2 s of transcription after the retailer stops speaking, instead of ~0.5 s. The call stays usable but less snappy, and it is flagged for review.
- Gemini returns no language label, so the engine's local language detector decides the reply language for those turns (the same detector as text mode, ADR 0013).
- Synthetic test audio is cleaner than a shop floor; the backup's accuracy on real audio is not measured.
- Calls in which Gemini speaks are spoken by a Gemini voice that differs from the Bulbul persona; the console notice and the review flag make this visible.

## Revisit if

- Sarvam offers a regional failover endpoint, or a streaming backup with Odia and Assamese becomes available.
- Real-audio replay shows the backup below 85% entity accuracy.
