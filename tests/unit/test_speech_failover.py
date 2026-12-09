"""Offline tests of the backup speech providers (E45): Gemini segmented STT, the failover strategy, stage builders.

No network: Gemini answers come from ``httpx.MockTransport``; the strategy is driven with stand-in services whose
only job is to be told they became active; one test runs the real Sarvam realtime STT against a closed local
port. REQ: E45.
"""

from __future__ import annotations

import asyncio
import base64
import json
import socket
from typing import Any

import httpx
import pytest
from pipecat.frames.frames import ErrorFrame, Frame, TranscriptionFrame
from pipecat.pipeline.service_switcher import ServiceSwitcher
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
from pipecat.utils.errors import ErrorCategory

from telecaller.channels.dialogue_processor import build_stt_stage, build_tts, plan_tts
from telecaller.speech.failover import SpeechFailoverStrategy, warrants_failover
from telecaller.speech.gemini_stt import STT_PROMPT, GeminiSTTService, build_stt_request, parse_stt_response


def _answer(text: str) -> dict[str, Any]:
    """A ``generateContent`` answer carrying the schema-shaped transcript.

    Args:
        text: The transcript.

    Returns:
        The JSON payload.
    """
    return {"candidates": [{"content": {"parts": [{"text": json.dumps({"text": text}, ensure_ascii=False)}]}}]}


def _service(handler: Any) -> GeminiSTTService:
    """A Gemini STT service whose HTTP client is served by ``handler`` (no network).

    Args:
        handler: ``httpx.MockTransport`` handler.

    Returns:
        The service.
    """
    svc = GeminiSTTService(api_key="test-key", model="gemini-test", thinking_level="minimal")
    svc._client = httpx.AsyncClient(transport=httpx.MockTransport(handler), headers={"x-goog-api-key": "test-key"})
    return svc


def _collect(svc: GeminiSTTService, audio: bytes = b"RIFF0000WAVE") -> list[Frame]:
    """Run ``run_stt`` on one segment and collect what it yields.

    Args:
        svc: The service.
        audio: The segment bytes.

    Returns:
        The yielded frames (None entries dropped).
    """
    async def go() -> list[Frame]:
        """Drain the generator, then close the client.

        Returns:
            The frames.
        """
        frames = [f async for f in svc.run_stt(audio) if f is not None]
        await svc._close_client()
        return frames

    return asyncio.run(go())


# ------------------------------------------------------------------------------------------ Gemini STT
def test_E45_gemini_stt_request_sends_inline_wav_with_schema_and_thinking_level() -> None:
    """The request carries the segment as inline WAV, the verbatim instruction, a JSON schema and the thinking level."""
    body = build_stt_request(b"RIFFdata", thinking_level="minimal")
    audio, prompt = body["contents"][0]["parts"]
    assert audio["inlineData"]["mimeType"] == "audio/wav"
    assert base64.b64decode(audio["inlineData"]["data"]) == b"RIFFdata"
    assert prompt["text"] == STT_PROMPT and "brand names" in STT_PROMPT
    cfg = body["generationConfig"]
    assert cfg["responseMimeType"] == "application/json" and cfg["temperature"] == 0
    assert cfg["thinkingConfig"] == {"thinkingLevel": "minimal"}
    assert "thinkingConfig" not in build_stt_request(b"x", thinking_level=None)["generationConfig"]


def test_E45_gemini_stt_response_parsing_tolerates_shapes_and_silence() -> None:
    """Schema JSON, bare text, empty text, no candidates and a blocked answer all parse without raising."""
    assert parse_stt_response(_answer(" Livon serum 100 ml ke 12 piece ")) == "Livon serum 100 ml ke 12 piece"
    assert parse_stt_response({"candidates": [{"content": {"parts": [{"text": "हाँ जी"}]}}]}) == "हाँ जी"
    assert parse_stt_response(_answer("")) == ""
    assert parse_stt_response({"candidates": []}) == ""
    assert parse_stt_response({"promptFeedback": {"blockReason": "OTHER"}}) == ""
    # The spike saw Flash models prefix a zero timestamp; it is removed, a spoken time is kept.
    assert parse_stt_response(_answer("00:00 Send 20 Set Wet gel")) == "Send 20 Set Wet gel"
    assert parse_stt_response(_answer("10:30 baje call karna")) == "10:30 baje call karna"


def test_E45_gemini_stt_yields_one_final_transcript_and_sends_the_key_as_a_header() -> None:
    """A spoken segment becomes one TranscriptionFrame (no language: the engine's detector reads the text)."""
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        """Answer like Gemini and keep the request.

        Args:
            request: The request.

        Returns:
            The response.
        """
        seen.append(request)
        return httpx.Response(200, json=_answer("Parachute ke pandrah bhej do"))

    frames = _collect(_service(handler))
    assert len(frames) == 1 and isinstance(frames[0], TranscriptionFrame)
    assert frames[0].text == "Parachute ke pandrah bhej do" and frames[0].language is None
    assert seen[0].url.path.endswith("/models/gemini-test:generateContent")
    assert seen[0].headers["x-goog-api-key"] == "test-key" and "test-key" not in str(seen[0].url)


def test_E45_gemini_stt_silence_yields_nothing_and_failures_yield_categorised_errors() -> None:
    """No speech -> no frame; HTTP 429 -> RATE_LIMIT error; a network failure -> an error frame, never a raise."""
    assert _collect(_service(lambda _r: httpx.Response(200, json=_answer("")))) == []
    limited = _collect(_service(lambda _r: httpx.Response(429, json={"error": {"message": "quota"}})))
    assert len(limited) == 1 and isinstance(limited[0], ErrorFrame)
    assert limited[0].category == ErrorCategory.RATE_LIMIT and "429" in limited[0].error

    def broken(_request: httpx.Request) -> httpx.Response:
        """Fail like a dropped network.

        Args:
            _request: The request.

        Raises:
            httpx.ConnectError: Always.
        """
        raise httpx.ConnectError("network down")

    failed = _collect(_service(broken))
    assert len(failed) == 1 and isinstance(failed[0], ErrorFrame) and "network down" in failed[0].error


def test_E45_gemini_stt_needs_a_key() -> None:
    """A missing key fails when the pipeline is built, not in the middle of a call."""
    with pytest.raises(ValueError):
        GeminiSTTService(api_key="", model="gemini-test")


# ------------------------------------------------------------------------------------------ failover strategy
class _Service(FrameProcessor):
    """Stand-in speech service: records the frames the switcher queues for it when it becomes active."""

    def __init__(self, name: str) -> None:
        """Name the service.

        Args:
            name: Display name.
        """
        super().__init__(name=name)
        self.queued: list[Frame] = []

    async def queue_frame(self, frame: Frame, direction: FrameDirection = FrameDirection.DOWNSTREAM,
                          callback: Any = None) -> None:
        """Record a frame instead of processing it.

        Args:
            frame: The frame.
            direction: Its direction.
            callback: Unused.
        """
        self.queued.append(frame)


def _error(processor: FrameProcessor, category: ErrorCategory) -> ErrorFrame:
    """An error frame as Pipecat delivers it to a strategy (category settled, processor set).

    Args:
        processor: The service that reported it.
        category: Its category.

    Returns:
        The frame.
    """
    return ErrorFrame(error=f"{category.value} failure", processor=processor, category=category)


def test_E45_failover_strategy_switches_only_on_provider_health_errors_and_never_back() -> None:
    """UNKNOWN errors keep Sarvam; a connectivity error moves to Gemini; Gemini failing never sends the call back."""
    async def go() -> None:
        """Drive the strategy through one failure sequence."""
        sarvam, gemini = _Service("sarvam-stt"), _Service("gemini-stt")
        strategy = SpeechFailoverStrategy([sarvam, gemini])
        switched: list[FrameProcessor] = []

        @strategy.event_handler("on_service_switched")
        async def _on_switch(_s: Any, service: FrameProcessor) -> None:
            """Record a switch.

            Args:
                _s: The strategy.
                service: The new active service.
            """
            switched.append(service)

        assert await strategy.handle_error(_error(sarvam, ErrorCategory.UNKNOWN)) is None
        assert await strategy.handle_error(_error(gemini, ErrorCategory.CONNECTIVITY)) is None  # not active
        assert strategy.active_service is sarvam
        assert await strategy.handle_error(_error(sarvam, ErrorCategory.CONNECTIVITY)) is gemini
        assert strategy.active_service is gemini
        assert await strategy.handle_error(_error(gemini, ErrorCategory.SERVER)) is None  # no wrap-around
        assert strategy.active_service is gemini
        await asyncio.sleep(0.05)  # event handlers run as tasks
        assert switched == [gemini]

    asyncio.run(go())


def test_E45_unusable_primary_fails_over_even_on_an_unknown_error() -> None:
    """A service that can no longer work (reconnects exhausted, key refused) hands over whatever the category."""
    async def go() -> None:
        """Mark the primary unusable, then report an UNKNOWN error."""
        sarvam, gemini = _Service("sarvam-stt"), _Service("gemini-stt")
        strategy = SpeechFailoverStrategy([sarvam, gemini])
        await sarvam.set_usable(False)
        err = _error(sarvam, ErrorCategory.UNKNOWN)
        assert warrants_failover(err, sarvam)
        assert await strategy.handle_error(err) is gemini

    asyncio.run(go())


def _closed_local_port() -> int:
    """A local TCP port with nothing listening on it (bound, then released), so a connect is refused at once.

    Returns:
        The port number.
    """
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def test_E45_sarvam_unreachable_at_call_start_hands_over_and_the_call_still_starts() -> None:
    """The real Sarvam realtime STT cannot connect when the call opens: Gemini takes over and StartFrame passes.

    Sarvam connects during pipeline setup, before the StartFrame. Its refused connection (a CONNECTIVITY error)
    reaches the switcher once the StartFrame arrives, so the backup is active before the retailer speaks, and the
    pipeline starts instead of waiting out Sarvam's reconnect attempts. No network leaves the machine.
    """
    from pipecat.services.sarvam.stt import SarvamRealtimeSTTService
    from pipecat.tests.utils import SleepFrame, run_test

    sarvam = SarvamRealtimeSTTService(
        api_key="offline", base_url=f"ws://127.0.0.1:{_closed_local_port()}/ws", endpointing="vad",
        should_interrupt=False, settings=SarvamRealtimeSTTService.Settings(model="saaras:v4", language=None))
    gemini = GeminiSTTService(api_key="offline", model="gemini-3.1-flash-lite")
    switcher = ServiceSwitcher(services=[sarvam, gemini], strategy_type=SpeechFailoverStrategy)
    switched: list[FrameProcessor] = []

    @switcher.strategy.event_handler("on_service_switched")
    async def _on_switched(_strategy: Any, service: FrameProcessor) -> None:
        """Record the service the strategy switched to."""
        switched.append(service)

    # run_test raises if the StartFrame does not reach the end of the pipeline within start_timeout.
    asyncio.run(run_test(switcher, frames_to_send=[SleepFrame(sleep=0.3)], start_timeout=10))
    assert switcher.strategy.active_service is gemini
    assert switched == [gemini]


# ------------------------------------------------------------------------------------------ stage builders
def test_E45_stt_stage_has_a_backup_only_with_a_gemini_key_and_failover_enabled(settings: Any) -> None:
    """Gemini key + failover on -> a switcher (Sarvam first); no key or failover off -> Sarvam alone."""
    stage = build_stt_stage(settings, "sarvam-test", silence_ms=450, gemini_key="gemini-test")
    assert isinstance(stage.processor, ServiceSwitcher) and isinstance(stage.backup, GeminiSTTService)
    assert stage.processor.strategy.active_service is stage.sarvam
    assert isinstance(stage.processor.strategy, SpeechFailoverStrategy)
    assert build_stt_stage(settings, "sarvam-test", silence_ms=450).backup is None
    disabled = settings.speech_failover.model_copy(update={"enabled": False})
    off = settings.model_copy(update={"speech_failover": disabled})
    single = build_stt_stage(off, "sarvam-test", silence_ms=450, gemini_key="gemini-test")
    assert single.backup is None and single.processor is single.sarvam


def test_E45_tts_stage_keeps_gemini_as_the_backup_even_with_no_gemini_language(settings: Any) -> None:
    """With failover on, a Gemini key always adds Gemini TTS behind Sarvam; without a key Sarvam stands alone."""
    no_gemini_langs = settings.model_copy(update={"tts": settings.tts.model_copy(update={"gemini_tts_languages": []})})
    bundle = build_tts(no_gemini_langs, "sanchita", sarvam_key="sarvam-test", gemini_key="gemini-test")
    assert bundle.gemini is not None and isinstance(bundle.processor, ServiceSwitcher)
    assert build_tts(no_gemini_langs, "sanchita", sarvam_key="sarvam-test").gemini is None


def test_E45_after_a_sarvam_tts_failure_every_language_is_spoken_by_gemini(settings: Any) -> None:
    """After a Sarvam failure, Hindi and Tamil go to Gemini (the preset's Gemini voice); with no key, nothing moves."""
    for language in ("hi-IN", "ta-IN"):
        plan = plan_tts(settings, "sanchita", language, gemini_available=True, sarvam_ok=False)
        assert (plan.service, plan.language) == ("gemini", language)
        assert plan.voice == settings.tts.preset("sanchita").gemini_voice
    stays = plan_tts(settings, "sanchita", "hi-IN", gemini_available=False, sarvam_ok=False)
    assert stays.service == "sarvam"
