"""Gemini speech-to-text as a Pipecat ``SegmentedSTTService``: the backup ear when Sarvam STT fails mid-call (E45).

Why it exists: the primary STT (Sarvam saaras:v4 realtime) is one WebSocket to one provider; if it cannot connect,
runs out of quota or keeps failing, the agent would stop hearing the retailer and the call would end in silence.
The voice channel therefore puts this service behind Sarvam in a ``ServiceSwitcher`` (see
:class:`telecaller.speech.failover.SpeechFailoverStrategy`); it receives audio only after a failover.

How it works: Pipecat's ``SegmentedSTTService`` buffers the audio between the local VAD's start and stop events and
hands one WAV segment to :meth:`GeminiSTTService.run_stt`; that segment goes to Gemini ``generateContent`` as inline
audio with a transcription instruction and a JSON response schema (``{"text": ...}``). Measured on six synthetic
Hindi/Hinglish/English order lines (``eval/spikes/gemini_stt_spike.py``, two runs): gemini-3.1-flash-lite found
17/17 order entities in both runs at a p50 of 1.8-2.1 s per segment.

What this module owns: the request body and the instruction (pure, testable), parsing the response, and the frame
contract (one ``TranscriptionFrame`` per segment, an ``ErrorFrame`` with an HTTP-derived category on failure).
It must never log or echo the API key (sent only in the ``x-goog-api-key`` header), never block the event loop,
and never edit what was heard beyond trimming whitespace (the engine's rails decide what a transcript means).
REQ: E45, FR-02, FR-03.
"""

from __future__ import annotations

import base64
import json
import re
from collections.abc import AsyncGenerator
from typing import Any

import httpx
from loguru import logger
from pipecat.frames.frames import CancelFrame, EndFrame, ErrorFrame, Frame, StartFrame, TranscriptionFrame
from pipecat.services.settings import STTSettings
from pipecat.services.stt_service import SegmentedSTTService
from pipecat.utils.errors import classify_http_status_code
from pipecat.utils.time import time_now_iso8601

from telecaller.speech.gemini_tts import GEMINI_API_BASE, GeminiHTTPError, api_error_message

#: The transcription instruction. Latin script for brand names (the SKU resolver matches them best), digits for
#: quantities (the quantity parser reads digits in every language), and nothing but the words: the first spike run
#: showed Flash models prefixing a "00:00" timestamp, which a quantity parser could misread.
STT_PROMPT = (
    "Transcribe the speech in this audio exactly as spoken, word for word. Write each word in the script its speaker "
    "would use: Indian-language words in their own script (Devanagari for Hindi and Marathi, Tamil script for Tamil, "
    "and so on) or in Latin letters if they were spoken as romanised Hinglish; English words and brand names such as "
    "Parachute, Saffola, Livon, Nihar and Set Wet in Latin script. Write quantities and pack sizes as digits. "
    "Return only the spoken words: no timestamps, no speaker labels, no translation, no summary and no corrections. "
    "If there is no speech, return an empty text."
)
#: Response schema: one field, so the answer is never prose around the transcript.
STT_RESPONSE_SCHEMA = {"type": "OBJECT", "properties": {"text": {"type": "STRING"}}, "required": ["text"]}
#: P99 time from the end of speech to the transcript, announced to Pipecat's turn logic (spike max 2.4 s).
GEMINI_STT_TTFS_P99_S = 2.5
#: A zero timestamp some models put before the words ("00:00 Send 20 ..."); never something a retailer says.
_LEADING_ZERO_TIMESTAMP = re.compile(r"^\s*\[?0{1,2}:00(?::00)?(?:\.\d+)?\]?\s*")


def build_stt_request(wav: bytes, *, thinking_level: str | None = "minimal") -> dict[str, Any]:
    """Build the ``generateContent`` body that asks Gemini for a verbatim transcript of one speech segment.

    Decision: inline audio in one request per segment, over the Gemini Live API, because the backup only has to
    work for the rest of one call and a plain HTTPS request has no session to keep alive or reconnect.

    Args:
        wav: One segment as a WAV file (16-bit mono PCM; ``SegmentedSTTService`` builds it).
        thinking_level: Gemini 3.x thinking level (``minimal`` is the fastest; None leaves the model default).

    Returns:
        The JSON body.
    """
    config: dict[str, Any] = {"responseMimeType": "application/json", "responseSchema": STT_RESPONSE_SCHEMA,
                              "temperature": 0}
    if thinking_level:
        config["thinkingConfig"] = {"thinkingLevel": thinking_level}
    audio = {"inlineData": {"mimeType": "audio/wav", "data": base64.b64encode(wav).decode("ascii")}}
    return {"contents": [{"role": "user", "parts": [audio, {"text": STT_PROMPT}]}], "generationConfig": config}


def parse_stt_response(payload: dict[str, Any]) -> str:
    """Extract the transcript from a ``generateContent`` answer.

    Accepts the schema-shaped JSON text (``{"text": "..."}``) and, defensively, a bare string; a missing candidate,
    a blocked answer or an empty text all mean "no speech" (an empty string), never an error. A leading "00:00"
    timestamp (seen in the spike) is removed; any other time ("10:30 baje") is kept, since a retailer may say it.

    Args:
        payload: The decoded JSON response.

    Returns:
        The transcript, stripped ("" when there was no speech).
    """
    candidates = payload.get("candidates") or []
    parts = ((candidates[0].get("content") or {}).get("parts") or []) if candidates else []
    raw = "".join(str(p.get("text", "")) for p in parts if isinstance(p, dict)).strip()
    if not raw:
        return ""
    try:
        data = json.loads(raw)
    except ValueError:
        data = raw  # the model ignored the schema and answered with the transcript itself
    if isinstance(data, dict):
        text = str(data.get("text") or "")
    else:
        text = data if isinstance(data, str) else ""
    return _LEADING_ZERO_TIMESTAMP.sub("", text).strip()


class GeminiSTTService(SegmentedSTTService):
    """Segment-at-a-time transcription with Gemini (AI Studio REST); the backup STT of every voice call.

    Frame contract (Pipecat 1.18 segmented services): ``run_stt`` receives one WAV segment per utterance (between
    the local VAD's start and stop events) and yields one ``TranscriptionFrame`` (no ``language``: the engine's local
    detector reads the language from the text, as in text mode) or one ``ErrorFrame`` whose category comes from the
    HTTP status. Empty transcripts yield nothing. REQ: E45.
    """

    def __init__(self, *, api_key: str, model: str, thinking_level: str | None = "minimal", timeout_s: float = 8.0,
                 base_url: str = GEMINI_API_BASE, **kwargs: Any) -> None:
        """Configure the service (no network call happens here).

        Args:
            api_key: AI Studio key (``GEMINI_API_KEY``); kept in memory only, sent as a header, never logged.
            model: Model id (``settings.speech_failover.stt_model``).
            thinking_level: Thinking level for Gemini 3.x (``minimal`` is fastest; None = model default).
            timeout_s: Per-request timeout; a timed-out segment is reported as an error, the call goes on.
            base_url: API root (overridable for tests).
            **kwargs: Passed to ``SegmentedSTTService`` (e.g. ``sample_rate``).

        Raises:
            ValueError: When no API key is given (fail when the pipeline is built, not mid-call).
        """
        if not api_key:
            raise ValueError("GeminiSTTService needs an API key (set GEMINI_API_KEY)")
        kwargs.setdefault("ttfs_p99_latency", GEMINI_STT_TTFS_P99_S)
        # language=None: Gemini detects the language itself, and the engine's local detector decides
        # the reply language (Pipecat logs an error when a settings field is left unset).
        kwargs.setdefault("settings", STTSettings(model=model, language=None))
        super().__init__(**kwargs)
        self._api_key, self._model, self._thinking_level = api_key, model, thinking_level
        self._base_url = base_url.rstrip("/")
        self._timeout_s = timeout_s
        self._client: httpx.AsyncClient | None = None

    def can_generate_metrics(self) -> bool:
        """Report that processing metrics are produced (they feed the latency observer).

        Returns:
            True.
        """
        return True

    def _ensure_client(self) -> httpx.AsyncClient:
        """Create the keep-alive HTTP client on first use (one per service, reused for every segment).

        Returns:
            The client.
        """
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=httpx.Timeout(self._timeout_s, connect=5.0),
                                             headers={"x-goog-api-key": self._api_key})
        return self._client

    async def _close_client(self) -> None:
        """Close the HTTP client (idempotent)."""
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    async def start(self, frame: StartFrame) -> None:
        """Start the service; the HTTP client opens lazily, since most calls never fail over.

        Args:
            frame: The start frame.
        """
        await super().start(frame)

    async def stop(self, frame: EndFrame) -> None:
        """Transcribe what is queued, then close the HTTP client.

        Args:
            frame: The end frame.
        """
        await super().stop(frame)
        await self._close_client()

    async def cancel(self, frame: CancelFrame) -> None:
        """Stop at once (hang-up) and close the HTTP client.

        Args:
            frame: The cancel frame.
        """
        await super().cancel(frame)
        await self._close_client()

    async def cleanup(self) -> None:
        """Release resources at teardown (the client too, in case stop/cancel never ran)."""
        await super().cleanup()
        await self._close_client()

    async def _transcribe(self, wav: bytes) -> str:
        """Run one ``generateContent`` request for a segment.

        Args:
            wav: The segment as a WAV file.

        Returns:
            The transcript ("" for no speech).

        Raises:
            GeminiHTTPError: Non-200 answer (the status is kept for error classification).
        """
        url = f"{self._base_url}/models/{self._model}:generateContent"
        response = await self._ensure_client().post(url, json=build_stt_request(wav,
                                                                                 thinking_level=self._thinking_level))
        if response.status_code != 200:
            raise GeminiHTTPError(response.status_code, api_error_message(response))
        return parse_stt_response(response.json())

    async def run_stt(self, audio: bytes) -> AsyncGenerator[Frame | None, None]:
        """Transcribe one speech segment and yield its final transcript.

        Args:
            audio: One utterance as a WAV file (``wants_wav_segments`` is True).

        Yields:
            One ``TranscriptionFrame`` for speech, nothing for silence, or one ``ErrorFrame`` naming the failure.
        """
        try:
            await self.start_processing_metrics()
            text = await self._transcribe(audio)
            await self.stop_processing_metrics()
        except GeminiHTTPError as exc:
            logger.warning(f"{self}: Gemini STT HTTP {exc.status}: {exc.message}")
            yield ErrorFrame(error=f"Gemini STT HTTP {exc.status}: {exc.message}",
                             category=classify_http_status_code(exc.status))
            return
        except Exception as exc:  # noqa: BLE001 - network or decoding errors are reported, never raised
            logger.warning(f"{self}: Gemini STT failed: {type(exc).__name__}: {exc}")
            yield ErrorFrame(error=f"Gemini STT failed: {type(exc).__name__}: {exc}", exception=exc)
            return
        if not text:
            return
        logger.debug(f"{self}: backup transcript: {text!r}")
        yield TranscriptionFrame(text, self._user_id, time_now_iso8601(), result={"provider": "gemini",
                                                                                   "model": self._model})
