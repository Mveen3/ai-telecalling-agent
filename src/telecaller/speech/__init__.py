"""Speech services the voice pipeline needs beyond what Pipecat ships.

Owns: ``gemini_tts.GeminiTTSService``, a Pipecat TTS service for call languages Sarvam Bulbul cannot speak yet
(Assamese: Sarvam's ``as-IN`` is beta-gated, HTTP 400 on 2026-12-09), plus the pure helpers it is built from
(request building, WAV/PCM decoding, language-code mapping).

Must never: hold business logic (what to say is decided by the dialogue engine), print or log an API key, or
import Pipecat at package import time (this file stays import-light so text-only tools never load the audio stack).
"""
