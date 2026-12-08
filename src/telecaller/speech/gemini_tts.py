"""Gemini text-to-speech as a Pipecat ``TTSService``: the voice for languages Sarvam Bulbul cannot speak yet.

Why it exists: every call language must be spoken, and Sarvam's ``as-IN`` (Assamese) is beta-gated (HTTP 400
"Please request beta access to as-IN" for every Bulbul persona, measured 2026-12-09), while Gemini TTS speaks
Assamese (``speechConfig.languageCode = "as-IN"``; 3.4-4.6 s per 10-second line from this laptop). The voice
pipeline routes only the languages in ``settings.tts.gemini_tts_languages`` here; every other language stays on
Sarvam Bulbul v4 Flash (streaming, lower latency).

What this module owns:
* the AI Studio REST request (``models/{model}:generateContent`` with ``responseModalities ["AUDIO"]``);
* decoding the returned ``inlineData``: a complete WAV (``audio/wav``, 24 kHz) or raw 16-bit PCM
  (``audio/L16;codec=pcm;rate=24000``), into mono 16-bit little-endian PCM;
* mapping engine language codes to the BCP-47 tags Gemini expects (Sarvam's Odia ``od-IN`` is ``or-IN``);
* the frame sequence Pipecat 1.18 expects from an HTTP TTS service: the base class opens the audio context and
  pushes ``TTSStartedFrame``/``TTSStoppedFrame`` (``push_start_frame``/``push_stop_frames``), ``run_tts`` yields
  ``TTSAudioRawFrame``s (or an ``ErrorFrame``) for the context.

It must never log or echo the API key (sent only in the ``x-goog-api-key`` header), never block the event loop
(``httpx.AsyncClient`` with keep-alive), and never change the text it is given (the engine decides every word).
REQ: FR-03 (speak the retailer's language), E36 (Assamese), DL-A.
"""

from __future__ import annotations

import base64
import re
import struct
from collections.abc import AsyncGenerator
from dataclasses import dataclass
from typing import Any

import httpx
import numpy as np
from loguru import logger
from pipecat.frames.frames import CancelFrame, EndFrame, ErrorFrame, Frame, StartFrame, TTSAudioRawFrame
from pipecat.services.settings import TTSSettings
from pipecat.services.tts_service import TTSService
from pipecat.transcriptions.language import Language
from pipecat.utils.errors import classify_http_status_code

#: AI Studio REST root. Decision: AI Studio (API key) over Vertex AI for TTS, because the Assamese path is a
#: low-volume fallback and one key is all it needs; Vertex would add service-account auth to the voice process.
GEMINI_API_BASE = "https://generativelanguage.googleapis.com/v1beta"
#: Gemini TTS returns 24 kHz mono 16-bit audio; used when a raw-PCM MIME type omits ``rate=``.
DEFAULT_SAMPLE_RATE = 24000
#: Engine/Sarvam language codes that differ from the BCP-47 tags Gemini expects.
_GEMINI_LANGUAGE_CODES = {"od-IN": "or-IN", "od": "or-IN", "or": "or-IN", "as": "as-IN"}
#: MIME types (lower case, without parameters) that carry a complete WAV file.
_WAV_TYPES = {"audio/wav", "audio/x-wav", "audio/wave", "audio/vnd.wave"}
#: MIME types that carry headerless 16-bit PCM (rate and channels in the parameters).
_PCM_TYPES = {"audio/l16", "audio/pcm", "audio/raw", "audio/x-raw", "audio/s16le"}
#: Sentence ends in the scripts the agent speaks (Latin, Devanagari/Bengali-Assamese danda).
_SENTENCE_END = re.compile(r"(?<=[.!?।॥])\s+")


def gemini_language_code(code: str | Language | None) -> str:
    """Map an engine or Pipecat language code to the BCP-47 tag Gemini TTS expects.

    Args:
        code: A code such as ``"as-IN"``, ``"od-IN"`` (Sarvam's Odia) or a Pipecat ``Language``; None means
            Assamese, the language this service exists for.

    Returns:
        A tag such as ``"as-IN"`` or ``"or-IN"`` (region upper-cased; unknown codes pass through).
    """
    raw = getattr(code, "value", code) or "as-IN"
    text = str(raw).strip()
    if text in _GEMINI_LANGUAGE_CODES:
        return _GEMINI_LANGUAGE_CODES[text]
    lang, _, region = text.replace("_", "-").partition("-")
    tag = f"{lang.lower()}-{region.upper()}" if region else lang.lower()
    return _GEMINI_LANGUAGE_CODES.get(tag, tag)


def build_tts_request(text: str, *, language: str, voice: str) -> dict[str, Any]:
    """Build the ``generateContent`` body that asks Gemini for speech only.

    Args:
        text: The exact line to speak (already rendered by the engine).
        language: Language code (mapped with :func:`gemini_language_code`).
        voice: Gemini prebuilt voice name, e.g. ``"Kore"`` (female preset) or ``"Puck"`` (male preset).

    Returns:
        The JSON body.
    """
    return {
        "contents": [{"role": "user", "parts": [{"text": text}]}],
        "generationConfig": {
            "responseModalities": ["AUDIO"],
            "speechConfig": {"languageCode": gemini_language_code(language),
                             "voiceConfig": {"prebuiltVoiceConfig": {"voiceName": voice}}},
        },
    }


def split_for_tts(text: str, *, min_chars: int = 40) -> list[str]:
    """Split a line into sentence chunks for sequential synthesis, merging chunks shorter than ``min_chars``.

    Decision: synthesise sentence by sentence over one whole-line request, because Gemini TTS answers only once
    the whole input is synthesised (3.4-4.6 s for a 10-second line); the first short sentence starts playing
    sooner while the next one is synthesised (synthesis runs faster than real time, so playback does not stall).
    Short fragments are merged so each request still carries natural prosody.

    Args:
        text: The line.
        min_chars: Minimum characters per chunk (shorter pieces join the next one, or the last chunk).

    Returns:
        Non-empty chunks in order; ``[]`` for blank text.
    """
    chunks: list[str] = []
    buf = ""
    for piece in _SENTENCE_END.split(text.strip()):
        piece = piece.strip()
        if not piece:
            continue
        buf = f"{buf} {piece}" if buf else piece
        if len(buf) >= min_chars:
            chunks.append(buf)
            buf = ""
    if buf:
        if chunks and len(buf) < min_chars:
            chunks[-1] = f"{chunks[-1]} {buf}"
        else:
            chunks.append(buf)
    return chunks


def extract_inline_audio(response: dict[str, Any]) -> tuple[str, bytes]:
    """Return the audio MIME type and bytes from a ``generateContent`` response.

    Args:
        response: Parsed JSON response.

    Returns:
        ``(mime_type, audio_bytes)``.

    Raises:
        ValueError: With a clear reason when the response carries no audio (blocked prompt, no candidates,
            or a candidate without ``inlineData``).
    """
    candidates = response.get("candidates") or []
    if not candidates:
        reason = (response.get("promptFeedback") or {}).get("blockReason")
        raise ValueError(f"Gemini TTS returned no candidates (blockReason={reason})")
    parts = (candidates[0].get("content") or {}).get("parts") or []
    for part in parts:
        inline = part.get("inlineData") or part.get("inline_data") or {}
        if inline.get("data"):
            mime = inline.get("mimeType") or inline.get("mime_type") or ""
            return mime, base64.b64decode(inline["data"])
    raise ValueError(f"Gemini TTS returned no audio (finishReason={candidates[0].get('finishReason')})")


def parse_wav(data: bytes) -> tuple[bytes, int, int, int]:
    """Strip a WAV container: walk the RIFF chunks and return the PCM samples and their format.

    Decision: a chunk walk over "drop the first 44 bytes", because encoders may add ``LIST``/``fact`` chunks
    before ``data`` (a fixed offset would play the header as a click) and streaming encoders write a data size
    of 0 or 0xFFFFFFFF (taken here as "to the end of the payload").

    Args:
        data: A complete RIFF/WAVE payload.

    Returns:
        ``(pcm_bytes, sample_rate, channels, bits_per_sample)``; ``pcm_bytes`` is trimmed to whole frames.

    Raises:
        ValueError: Not a RIFF/WAVE payload, no ``fmt``/``data`` chunk, or a non-PCM encoding.
    """
    if len(data) < 12 or data[:4] != b"RIFF" or data[8:12] != b"WAVE":
        raise ValueError("not a RIFF/WAVE payload")
    pos, fmt = 12, None
    while pos + 8 <= len(data):
        chunk_id, size = data[pos:pos + 4], int.from_bytes(data[pos + 4:pos + 8], "little")
        body = pos + 8
        if chunk_id == b"fmt ":
            if size < 16 or body + 16 > len(data):
                raise ValueError("truncated WAV fmt chunk")
            audio_format, channels, rate, _byte_rate, _align, bits = struct.unpack("<HHIIHH", data[body:body + 16])
            if audio_format not in (1, 0xFFFE):  # 1 = PCM; 0xFFFE = WAVE_FORMAT_EXTENSIBLE (PCM sub-format)
                raise ValueError(f"unsupported WAV encoding (format tag {audio_format}); expected PCM")
            if channels < 1 or rate < 1 or bits not in (8, 16, 24, 32):
                raise ValueError("invalid WAV fmt chunk")
            fmt = (rate, channels, bits)
        elif chunk_id == b"data":
            if fmt is None:
                raise ValueError("WAV data chunk before its fmt chunk")
            rate, channels, bits = fmt
            end = len(data) if size in (0, 0xFFFFFFFF) or body + size > len(data) else body + size
            frame_bytes = channels * bits // 8
            pcm = data[body:end]
            return pcm[:len(pcm) - len(pcm) % frame_bytes], rate, channels, bits
        pos = body + size + (size & 1)  # RIFF chunks are padded to an even length
    raise ValueError("no data chunk in WAV payload")


def _mono16(pcm: bytes, channels: int) -> bytes:
    """Down-mix interleaved 16-bit PCM to mono (the call is mono end to end).

    Args:
        pcm: Interleaved little-endian 16-bit samples.
        channels: Channel count.

    Returns:
        Mono 16-bit little-endian PCM.
    """
    if channels == 1:
        return pcm
    samples = np.frombuffer(pcm, dtype="<i2").reshape(-1, channels).astype(np.int32)
    return samples.mean(axis=1).astype("<i2").tobytes()


def decode_tts_audio(mime_type: str, data: bytes, *, default_rate: int = DEFAULT_SAMPLE_RATE) -> tuple[bytes, int]:
    """Turn Gemini's ``inlineData`` into mono 16-bit little-endian PCM plus its sample rate.

    Handles both shapes Gemini TTS has returned: a complete WAV (``audio/wav``, measured 2026-12-09) and raw PCM
    (``audio/L16;codec=pcm;rate=24000``). Raw "L16" from Gemini is little-endian in practice (Google's samples write
    it straight into a WAV file), so it is not byte-swapped.

    Args:
        mime_type: The ``inlineData.mimeType`` value.
        data: The decoded audio bytes.
        default_rate: Rate for raw PCM whose MIME type has no ``rate=`` parameter.

    Returns:
        ``(pcm, sample_rate)``.

    Raises:
        ValueError: For an unsupported MIME type or sample width (never silently plays noise).
    """
    base, *params = [p.strip() for p in (mime_type or "").lower().split(";")]
    if base in _WAV_TYPES or data[:4] == b"RIFF":
        pcm, rate, channels, bits = parse_wav(data)
        if bits != 16:
            raise ValueError(f"unsupported WAV sample width: {bits} bits (expected 16)")
        return _mono16(pcm, channels), rate
    if base in _PCM_TYPES:
        opts = dict(p.partition("=")[::2] for p in params if "=" in p)
        rate = int(opts.get("rate") or default_rate)
        channels = int(opts.get("channels") or 1)
        pcm = data[:len(data) - len(data) % (2 * channels)]
        return _mono16(pcm, channels), rate
    raise ValueError(f"unsupported audio format from Gemini TTS: {mime_type!r}")


@dataclass
class GeminiTTSSettings(TTSSettings):
    """Runtime settings of :class:`GeminiTTSService`: ``model``, ``voice`` (a prebuilt voice name) and ``language``.

    No extra fields: Gemini TTS has no pace or pitch control in this request shape, so the persona is fixed by the
    preset's ``gemini_voice`` and the language by the call (updated with ``TTSUpdateSettingsFrame``).
    """


class GeminiTTSService(TTSService):
    """Pipecat TTS over Gemini's ``generateContent`` (AI Studio REST), one request per sentence chunk.

    Frame contract (Pipecat 1.18 HTTP services): the base class creates the audio context and pushes
    ``TTSStartedFrame`` before ``run_tts`` and ``TTSStoppedFrame`` after it (``push_start_frame=True``,
    ``push_stop_frames=True``); ``run_tts`` yields ``TTSAudioRawFrame``s carrying their own sample rate (the base
    resamples to the pipeline's output rate), or one ``ErrorFrame`` with the reason. REQ: FR-03, E36.
    """

    Settings = GeminiTTSSettings
    _settings: GeminiTTSSettings

    def __init__(self, *, api_key: str, model: str, voice: str = "Kore", language: str = "as-IN",
                 sample_rate: int | None = DEFAULT_SAMPLE_RATE, base_url: str = GEMINI_API_BASE,
                 timeout_s: float = 20.0, split_sentences: bool = True, **kwargs: Any) -> None:
        """Configure the service (no network call happens here).

        Args:
            api_key: AI Studio key (``GEMINI_API_KEY``); kept in memory only, sent as a header, never logged.
            model: TTS model id, e.g. ``settings.tts.gemini_tts_model``.
            voice: Prebuilt voice name from the active preset (``VoicePreset.gemini_voice``).
            language: Initial language code (Assamese by default).
            sample_rate: Output rate of this service (Gemini speaks 24 kHz; the base resamples if they differ).
            base_url: API root (overridable for tests and proxies).
            timeout_s: Per-request timeout (a 10-second line took up to 4.6 s).
            split_sentences: Synthesise sentence chunks one after another (lower time to first audio).
            **kwargs: Passed to ``TTSService``.

        Raises:
            ValueError: When no API key is given (fail at build time, not mid-call).
        """
        if not api_key:
            raise ValueError("GeminiTTSService needs an API key (set GEMINI_API_KEY)")
        super().__init__(sample_rate=sample_rate, push_start_frame=True, push_stop_frames=True,
                         settings=GeminiTTSSettings(model=model, voice=voice, language=language), **kwargs)
        self._api_key = api_key
        self._base_url = base_url.rstrip("/")
        self._timeout_s = timeout_s
        self._split_sentences = split_sentences
        self._client: httpx.AsyncClient | None = None

    def can_generate_metrics(self) -> bool:
        """Report that TTFB and usage metrics are produced (they feed the latency observer).

        Returns:
            True.
        """
        return True

    def language_to_service_language(self, language: Language) -> str | None:
        """Convert a Pipecat ``Language`` into Gemini's BCP-47 tag (``od``/``or`` both become ``or-IN``).

        Args:
            language: The language.

        Returns:
            The tag Gemini expects.
        """
        return gemini_language_code(language)

    def _ensure_client(self) -> httpx.AsyncClient:
        """Create the keep-alive HTTP client on first use (one per service, reused for every line).

        Returns:
            The client.
        """
        if self._client is None:
            # Decision: one pooled httpx.AsyncClient over a client per request, because TLS setup to Google costs
            # ~100-200 ms that every Assamese turn would otherwise pay again.
            self._client = httpx.AsyncClient(timeout=httpx.Timeout(self._timeout_s, connect=5.0),
                                             headers={"x-goog-api-key": self._api_key})
        return self._client

    async def _close_client(self) -> None:
        """Close the HTTP client (idempotent)."""
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    async def start(self, frame: StartFrame) -> None:
        """Start the service and open the HTTP client so the first Assamese line does not pay for it.

        Args:
            frame: The start frame.
        """
        await super().start(frame)
        self._ensure_client()

    async def stop(self, frame: EndFrame) -> None:
        """Stop after pending audio has played, then close the HTTP client.

        Args:
            frame: The end frame.
        """
        await super().stop(frame)
        await self._close_client()

    async def cancel(self, frame: CancelFrame) -> None:
        """Cancel at once (hang-up) and close the HTTP client.

        Args:
            frame: The cancel frame.
        """
        await super().cancel(frame)
        await self._close_client()

    async def cleanup(self) -> None:
        """Release resources at teardown (the client too, in case stop/cancel never ran)."""
        await super().cleanup()
        await self._close_client()

    async def _synthesise(self, text: str) -> tuple[bytes, int]:
        """Run one ``generateContent`` request and decode its audio.

        Args:
            text: One chunk of the line.

        Returns:
            ``(pcm, sample_rate)``.

        Raises:
            GeminiTTSHTTPError: Non-200 answer (status kept for error classification).
            ValueError: A 200 answer without usable audio.
        """
        url = f"{self._base_url}/models/{self._settings.model}:generateContent"
        body = build_tts_request(text, language=str(self._settings.language), voice=str(self._settings.voice))
        response = await self._ensure_client().post(url, json=body)
        if response.status_code != 200:
            raise GeminiTTSHTTPError(response.status_code, _error_message(response))
        mime, audio = extract_inline_audio(response.json())
        return decode_tts_audio(mime, audio, default_rate=DEFAULT_SAMPLE_RATE)

    async def run_tts(self, text: str, context_id: str) -> AsyncGenerator[Frame | None, None]:
        """Synthesise ``text`` and yield its audio for the context (sentence by sentence when enabled).

        Args:
            text: The line to speak.
            context_id: The audio context created by the base class.

        Yields:
            ``TTSAudioRawFrame`` per chunk, or one ``ErrorFrame`` that names the failure (HTTP status or reason).
        """
        chunks = split_for_tts(text) if self._split_sentences else [text]
        try:
            await self.start_tts_usage_metrics(text)
            for chunk in chunks:
                pcm, rate = await self._synthesise(chunk)
                if pcm:
                    yield TTSAudioRawFrame(audio=pcm, sample_rate=rate, num_channels=1, context_id=context_id)
        except GeminiTTSHTTPError as exc:
            logger.warning(f"{self}: Gemini TTS HTTP {exc.status}: {exc.message}")
            yield ErrorFrame(error=f"Gemini TTS HTTP {exc.status}: {exc.message}",
                             category=classify_http_status_code(exc.status))
        except Exception as exc:  # network errors, decoding errors: reported, never raised into the pipeline
            logger.warning(f"{self}: Gemini TTS failed: {type(exc).__name__}: {exc}")
            yield ErrorFrame(error=f"Gemini TTS failed: {type(exc).__name__}: {exc}", exception=exc)
        finally:
            await self.stop_ttfb_metrics()


class GeminiTTSHTTPError(RuntimeError):
    """A non-200 answer from the Gemini API, with its status code and the API's own message (no secrets)."""

    def __init__(self, status: int, message: str) -> None:
        """Keep the status and message.

        Args:
            status: HTTP status code.
            message: The API's error message (truncated).
        """
        super().__init__(f"HTTP {status}: {message}")
        self.status, self.message = status, message


def _error_message(response: httpx.Response) -> str:
    """Extract the API's error message from a failed response, truncated for logs.

    Args:
        response: The failed response.

    Returns:
        ``error.message`` when the body is the usual JSON error, else the start of the body.
    """
    try:
        return str((response.json().get("error") or {}).get("message") or response.text)[:200]
    except ValueError:
        return response.text[:200]
