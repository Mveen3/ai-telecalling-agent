"""Speech services the voice pipeline needs beyond what Pipecat ships.

Owns:
- ``gemini_tts.GeminiTTSService``: a Pipecat TTS service for call languages Sarvam Bulbul cannot speak yet
  (Assamese: Sarvam's ``as-IN`` is beta-gated and answers HTTP 400), which is also the backup voice when Sarvam
  TTS fails mid-call (E45); plus the pure helpers it is built from (request building, WAV/PCM decoding,
  language-code mapping, API error messages).
- ``gemini_stt.GeminiSTTService``: the backup speech-to-text (E45), a segmented service that sends each finished
  utterance to Gemini and returns one final transcript.
- ``failover.SpeechFailoverStrategy``: the switching rule for the STT ``ServiceSwitcher`` (move to the backup on
  provider-health errors, never switch back during a call).

Must never: hold business logic (what to say is decided by the dialogue engine), print or log an API key, or
import Pipecat at package import time (this file stays import-light so text-only tools never load the audio stack).
"""
