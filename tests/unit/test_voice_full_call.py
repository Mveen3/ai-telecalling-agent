"""A whole voice call through the real pipeline, offline: barge-in (E33) and backchannels (E34) end to end.

``run_voice_call`` runs for real: the phone's WebSocket and the ring flow, the PCM/JSON serializer, Pipecat's FastAPI
WebSocket transport, the local Silero VAD, the dialogue processor and the rules-only engine. Only the two speech
services are replaced, so no network is used:

* ``ScriptedSTT`` turns the test phone's ``{"type": "test_say", "text": ...}`` messages into final transcripts and
  ``{"type": "test_partial", "text": ...}`` into partial (interim) transcripts;
* ``ScriptedTTS`` turns each line into PCM, 20 ms at a time in real time, and stops when it is interrupted.

What the tests prove: while the agent's line is playing, a backchannel ("हम्म") changes nothing, and a real request
stops the agent's audio at once (the phone receives ``{"type": "interrupt"}``), becomes a turn, and gets an answer;
a partial transcript carrying a request is enough to stop the agent before any final transcript exists, while a
partial that only acknowledges ("Yes, please tell me") is not.
REQ: E33, E34, E44, FC-04.
"""

from __future__ import annotations

import asyncio
import json
import math
import struct
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import anyio
import pytest
from fastapi.testclient import TestClient
from pipecat.frames.frames import (
    Frame,
    InputTransportMessageFrame,
    InterimTranscriptionFrame,
    InterruptionFrame,
    TranscriptionFrame,
    TTSAudioRawFrame,
    TTSSpeakFrame,
    TTSStartedFrame,
    TTSStoppedFrame,
)
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
from pipecat.transcriptions.language import Language
from pipecat.utils.time import time_now_iso8601
from starlette.testclient import WebSocketTestSession

import telecaller.channels.voice_ws as voice_ws
from telecaller.channels.dialogue_processor import STTBundle, TTSBundle
from tests.unit.test_live_calls import join, make_app, next_event, place_call, recv

#: Seconds of audio per line: a short opening, then lines long enough to be interrupted part-way.
OPENING_S, LINE_S = 1.0, 4.0
#: The phone's request, spoken while the agent's purpose line plays.
BARGE_IN = "रुकिए, Livon serum 100 ml ke 12 piece bhej dijiye."


def _tone(rate: int, seconds: float = 0.02) -> bytes:
    """A quiet 220 Hz tone (16-bit mono PCM), so the audio is never mistaken for silence.

    Args:
        rate: Sample rate.
        seconds: Length.

    Returns:
        The PCM bytes.
    """
    n = int(rate * seconds)
    return b"".join(struct.pack("<h", int(800 * math.sin(2 * math.pi * 220 * i / rate))) for i in range(n))


class ScriptedSTT(FrameProcessor):
    """Stands in for Sarvam STT: the phone's ``test_say`` / ``test_partial`` become final / partial transcripts."""

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        """Turn ``test_say`` / ``test_partial`` into a transcript; pass every other frame on.

        Args:
            frame: Incoming frame.
            direction: Its direction.
        """
        await super().process_frame(frame, direction)
        message = frame.message if isinstance(frame, InputTransportMessageFrame) else None
        if isinstance(message, dict) and message.get("type") == "test_say":
            await self.push_frame(TranscriptionFrame(str(message["text"]), "", time_now_iso8601(), Language.HI_IN,
                                                     result={"language_confidence": 0.95}, finalized=True))
            return
        if isinstance(message, dict) and message.get("type") == "test_partial":
            await self.push_frame(InterimTranscriptionFrame(str(message["text"]), "", time_now_iso8601(),
                                                            Language.HI_IN))
            return
        await self.push_frame(frame, direction)


class ScriptedTTS(FrameProcessor):
    """Stands in for Sarvam TTS: each line becomes ``OPENING_S`` or ``LINE_S`` of audio, cut short by an interruption.

    Attributes:
        lines: Every line it was asked to speak.
        sent: Audio chunks actually produced per line.
        planned: Audio chunks each line would have had uninterrupted.
    """

    def __init__(self, rate: int) -> None:
        """Prepare one 20 ms chunk of tone.

        Args:
            rate: Output sample rate.
        """
        super().__init__(name="scripted-tts")
        self.rate, self.chunk = rate, _tone(rate)
        self.lines: list[str] = []
        self.sent: list[int] = []
        self.planned: list[int] = []
        self._task: asyncio.Task | None = None

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        """Start speaking a line, stop on an interruption, pass everything else on.

        Args:
            frame: Incoming frame.
            direction: Its direction.
        """
        await super().process_frame(frame, direction)
        if isinstance(frame, TTSSpeakFrame):
            self.lines.append(frame.text)
            self.planned.append(int((OPENING_S if len(self.lines) == 1 else LINE_S) / 0.02))
            self.sent.append(0)
            await self._stop()
            self._task = self.create_task(self._play(len(self.lines) - 1))
            return
        if isinstance(frame, InterruptionFrame):
            await self._stop()
        await self.push_frame(frame, direction)

    async def _stop(self) -> None:
        """Cancel the line being produced, if any."""
        if self._task is not None:
            await self.cancel_task(self._task)
            self._task = None

    async def _play(self, index: int) -> None:
        """Produce one line's audio in real time.

        Args:
            index: The line's position in ``lines``.
        """
        context = f"line-{index}"
        await self.push_frame(TTSStartedFrame(context_id=context))
        for _ in range(self.planned[index]):
            await self.push_frame(TTSAudioRawFrame(self.chunk, self.rate, 1, context_id=context))
            self.sent[index] += 1
            await asyncio.sleep(0.02)
        await self.push_frame(TTSStoppedFrame(context_id=context))


def receive(ws: WebSocketTestSession, timeout: float) -> bytes | dict[str, Any]:
    """The next message from the voice socket: PCM bytes or a decoded JSON message.

    Args:
        ws: The voice socket.
        timeout: Seconds to wait.

    Returns:
        Bytes for audio, a dict for a text message.

    Raises:
        TimeoutError: Nothing arrived in time.
    """
    async def get() -> dict[str, Any]:
        """Await one ASGI message under a deadline.

        Returns:
            The message.
        """
        with anyio.fail_after(timeout):
            return await ws._send_rx.receive()

    message = ws.portal.call(get)
    assert message["type"] != "websocket.close", "the voice socket closed early"
    return message["bytes"] if message.get("bytes") is not None else json.loads(message["text"])


def read_until(ws: WebSocketTestSession, done: Callable[[bytes | dict[str, Any]], bool], timeout: float = 8.0,
               seen: list[Any] | None = None) -> bytes | dict[str, Any]:
    """Read messages until ``done`` accepts one.

    Args:
        ws: The voice socket.
        done: Predicate on each message.
        timeout: Overall deadline in seconds.
        seen: Optional list receiving every message read.

    Returns:
        The accepted message.
    """
    deadline = time.monotonic() + timeout
    while True:
        message = receive(ws, max(0.05, deadline - time.monotonic()))
        if seen is not None:
            seen.append(message)
        if done(message):
            return message


def read_audio_until_quiet(ws: WebSocketTestSession, quiet_s: float = 0.8, timeout: float = 10.0) -> int:
    """Read the agent's line until its audio has stopped for ``quiet_s``.

    Args:
        ws: The voice socket.
        quiet_s: Silence that marks the end of the line.
        timeout: Overall deadline.

    Returns:
        How many audio messages arrived.
    """
    deadline, chunks = time.monotonic() + timeout, 0
    while time.monotonic() < deadline:
        try:
            message = receive(ws, quiet_s)
        except TimeoutError:
            if chunks:
                return chunks
            continue
        chunks += isinstance(message, bytes)
    raise AssertionError("the agent's audio never stopped")


@pytest.fixture()
def live(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    """The hosted app with the real voice runner, scripted speech services and outputs under ``tmp_path``.

    Args:
        tmp_path: Temporary directory.
        monkeypatch: pytest monkeypatch.

    Yields:
        ``(client, tts, repo)``.
    """
    monkeypatch.setenv("SARVAM_API_KEY", "offline-test")  # required by the runner; never sent anywhere here
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    holder: dict[str, ScriptedTTS] = {}

    def fake_tts(settings: Any, voice_id: Any, *, sarvam_key: str, gemini_key: Any = None,
                 sample_rate: int | None = None) -> TTSBundle:
        """Build the scripted TTS in place of Sarvam.

        Returns:
            The bundle.
        """
        holder["tts"] = ScriptedTTS(sample_rate or settings.tts.sample_rate)
        return TTSBundle(processor=holder["tts"], sarvam=holder["tts"])

    def fake_stt(settings: Any, sarvam_key: str, *, silence_ms: int, gemini_key: Any = None) -> STTBundle:
        """Build the scripted STT in place of Sarvam.

        Returns:
            The bundle.
        """
        stt = ScriptedSTT(name="scripted-stt")
        return STTBundle(processor=stt, sarvam=stt)

    monkeypatch.setattr(voice_ws, "build_tts", fake_tts)
    monkeypatch.setattr(voice_ws, "build_stt_stage", fake_stt)
    app, repo = make_app(tmp_path, monkeypatch, voice_ws.run_voice_call)
    hub = app.state.live
    hub.settings = hub.settings.model_copy(update={
        "paths": hub.settings.paths.model_copy(update={"outputs": tmp_path / "outputs"}),
        "endpointing": hub.settings.endpointing.model_copy(update={"no_response_s": 30.0})})
    with TestClient(app) as client:
        yield client, holder, repo
    repo.close()


def test_E33_full_call_barge_in_stops_the_agent_and_backchannels_do_not(live: Any) -> None:
    """Opening -> identity -> while the purpose line plays: "हम्म" is ignored, a real request interrupts and is heard.

    Checks on the wire (what the phone receives), on the speech service (the interrupted line produced less audio
    than planned) and on the records (the request is a turn with an answer; the hang-up books a retry: E44).
    """
    client, holder, repo = live
    with client.websocket_connect("/ws/console") as console, join(client) as device:
        recv(console)
        call_id = place_call(client, recv(device)["device_id"]).json()["call_id"]
        token = next_event(device, "ring")["token"]
        with client.websocket_connect(f"/ws/voice/{call_id}?token={token}") as voice:
            assert receive(voice, 5.0)["type"] == "hello"
            assert read_audio_until_quiet(voice) > 0  # the opening (never interruptible) plays to the end
            voice.send_json({"type": "test_say", "text": "हाँ जी, बोल रहा हूँ"})
            for _ in range(10):  # the purpose line has started playing
                read_until(voice, lambda m: isinstance(m, bytes))
            voice.send_json({"type": "test_say", "text": "हम्म"})
            during: list[Any] = []
            for _ in range(25):  # ~0.5 s more of the same line
                read_until(voice, lambda m: isinstance(m, bytes), seen=during)
            assert not [m for m in during if isinstance(m, dict) and m.get("type") == "interrupt"]
            voice.send_json({"type": "test_say", "text": BARGE_IN})
            read_until(voice, lambda m: isinstance(m, dict) and m.get("type") == "interrupt", timeout=3.0)
            assert read_audio_until_quiet(voice) > 0  # the answer to the request
            voice.send_json({"type": "hangup"})
            end = read_until(voice, lambda m: isinstance(m, dict) and m.get("type") == "end")
            assert end["reason"] == "retailer_hung_up"
        ended = next_event(console, "call.ended")
        assert ended["call_id"] == call_id and ended["reason"] == "retailer_hung_up"

    tts = holder["tts"]
    assert len(tts.lines) == 3  # opening, purpose (interrupted), the answer to the request
    assert tts.sent[0] == tts.planned[0] and 0 < tts.sent[1] < tts.planned[1]
    log = repo.records("CallLog", call_id=call_id)[0]
    retailer = [t["text"] for t in log["turns"] if t["role"] == "retailer"]
    assert retailer == ["हाँ जी, बोल रहा हूँ", BARGE_IN]  # "हम्म" never became a turn
    agent_after = [t for t in log["turns"][log["turns"].index(next(t for t in log["turns"]
                                                                    if t["text"] == BARGE_IN)):]
                   if t["role"] == "agent"]
    assert agent_after and agent_after[0]["text"] == tts.lines[2]
    assert log["outcome"] == "DROPPED"
    assert [t["reason"] for t in repo.records("CallbackTask", retailer_id="R059")] == ["call_dropped"]


def test_E33_full_call_partial_transcript_stops_the_agent_before_any_final(live: Any) -> None:
    """While the purpose line plays: an acknowledging partial changes nothing; "Wait," in a partial stops the agent.

    The phone receives ``{"type": "interrupt"}`` within 0.3 s of the partial, before any final transcript was sent;
    the final that follows becomes the turn and is answered.
    """
    client, holder, repo = live
    with client.websocket_connect("/ws/console") as console, join(client) as device:
        recv(console)
        call_id = place_call(client, recv(device)["device_id"]).json()["call_id"]
        token = next_event(device, "ring")["token"]
        with client.websocket_connect(f"/ws/voice/{call_id}?token={token}") as voice:
            assert receive(voice, 5.0)["type"] == "hello"
            assert read_audio_until_quiet(voice) > 0  # the opening plays to the end
            voice.send_json({"type": "test_say", "text": "हाँ जी, बोल रहा हूँ"})
            for _ in range(10):  # the purpose line has started playing
                read_until(voice, lambda m: isinstance(m, bytes))
            voice.send_json({"type": "test_partial", "text": "Yes, please tell me"})
            during: list[Any] = []
            for _ in range(20):  # ~0.4 s more of the same line
                read_until(voice, lambda m: isinstance(m, bytes), seen=during)
            assert not [m for m in during if isinstance(m, dict) and m.get("type") == "interrupt"]
            sent_at = time.monotonic()
            voice.send_json({"type": "test_partial", "text": "Wait,"})
            read_until(voice, lambda m: isinstance(m, dict) and m.get("type") == "interrupt", timeout=3.0)
            assert time.monotonic() - sent_at < 0.3
            voice.send_json({"type": "test_say", "text": BARGE_IN})
            assert read_audio_until_quiet(voice) > 0  # the answer to the request
            voice.send_json({"type": "hangup"})
            read_until(voice, lambda m: isinstance(m, dict) and m.get("type") == "end")
        next_event(console, "call.ended")

    tts = holder["tts"]
    assert len(tts.lines) == 3 and 0 < tts.sent[1] < tts.planned[1]  # the purpose line was cut short
    log = repo.records("CallLog", call_id=call_id)[0]
    assert [t["text"] for t in log["turns"] if t["role"] == "retailer"] == ["हाँ जी, बोल रहा हूँ", BARGE_IN]
