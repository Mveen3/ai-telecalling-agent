"""The hosted demo's voice call: the retailer's phone browser talks to the agent over one WebSocket.

Wire protocol (shared with ``ui/assets/retailer.js``)::

    phone -> server   binary: PCM16 LE mono 16 kHz (20 ms frames)      text: {"type": "hangup"}
    server -> phone   text first: {"type": "hello", "in_rate", "out_rate", "agent_name", "voice"}
                      binary: PCM16 LE mono at ``settings.tts.sample_rate`` (agent speech)
                      text: {"type": "interrupt"} (flush playback: barge-in), {"type": "caption", ...},
                            {"type": "state", "phase", "language", "cart"}, {"type": "end", "reason", "summary"}

Pipeline (decisions D01-D03, D06, D08)::

    FastAPIWebsocketTransport in -> VADProcessor (local Silero: latency timing, and the cut points of the backup STT)
    -> STT switcher [Sarvam saaras:v4 realtime | Gemini segmented backup] -> DialogueProcessor (engine)
    -> TTS switcher [Bulbul v4 Flash persona | Gemini TTS for Assamese and as the backup] -> transport out

With ``GEMINI_API_KEY`` set, a Sarvam failure mid-call moves that direction to Gemini for the rest of the call (E45).

Decision: raw PCM over a WebSocket, over WebRTC, for the hosted demo, because Cloud Run accepts no inbound UDP;
PCM16 needs no codec in the browser (an AudioWorklet plays it) and ~32/48 kB/s up/down is fine for a short call.

What this module owns: the serializer between those bytes and Pipecat frames, and ``run_voice_call``, which runs
one answered call to its end and reports it. It must never publish secrets, never decide what the agent says (the
engine does) and never leave a call slot held: every exit path stores the call log and returns or re-raises.
REQ: FR-02, FR-03, FC-04, DL-A, S1-S6 (spoken).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import time
from collections.abc import Awaitable, Callable
from typing import Any

from loguru import logger
from pipecat.audio.vad.silero import SileroVADAnalyzer
from pipecat.frames.frames import (
    Frame,
    InputAudioRawFrame,
    InputTransportMessageFrame,
    InterruptionFrame,
    OutputAudioRawFrame,
    OutputTransportMessageFrame,
    OutputTransportMessageUrgentFrame,
)
from pipecat.observers.user_bot_latency_observer import UserBotLatencyObserver
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.worker import PipelineParams, PipelineWorker
from pipecat.processors.audio.vad_processor import VADProcessor
from pipecat.serializers.base_serializer import FrameSerializer
from pipecat.transports.websocket.fastapi import FastAPIWebsocketParams, FastAPIWebsocketTransport
from pipecat.workers.runner import WorkerRunner
from starlette.websockets import WebSocket, WebSocketState

from telecaller.channels.dialogue_processor import DialogueProcessor, build_stt_stage, build_tts, call_summary
from telecaller.config import Settings
from telecaller.dialogue.engine import DialogueEngine

#: Sample rate of the phone's microphone stream (the client resamples to it; Sarvam STT expects 16 kHz).
IN_RATE = 16000
#: How long the end message may take to leave before the pipeline (and with it the socket) is torn down.
END_MESSAGE_WAIT_S = 0.5
#: How long a cancelled pipeline may take to stop before its task is abandoned.
PIPELINE_STOP_WAIT_S = 3.0


class PcmJsonSerializer(FrameSerializer):
    """Frames <-> the phone's wire format: binary PCM16 audio both ways, JSON text for control messages.

    Decision: a small custom serializer over Pipecat's Protobuf/RTVI serializers, because the phone page is plain
    JavaScript with no Pipecat client: raw PCM plays through an AudioWorklet and four JSON message types suffice.
    """

    def __init__(self, *, in_rate: int = IN_RATE, out_rate: int = 24000) -> None:
        """Configure the wire rates.

        Args:
            in_rate: Microphone PCM rate sent by the phone.
            out_rate: TTS PCM rate sent to the phone (the base class resamples if a frame differs).
        """
        super().__init__(FrameSerializer.InputParams(audio_in_sample_rate=in_rate, audio_out_sample_rate=out_rate))
        #: Set once the ``end`` message has been serialized (the runner waits for it before tearing down).
        self.end_sent = asyncio.Event()

    async def serialize(self, frame: Frame) -> str | bytes | None:
        """Encode an outgoing frame for the phone.

        Args:
            frame: Outgoing frame.

        Returns:
            PCM bytes for audio, JSON text for interruptions and messages, None for everything else.
        """
        if self.should_ignore_frame(frame):
            return None  # RTVI protocol messages are not part of this wire format
        if isinstance(frame, OutputAudioRawFrame):
            audio = await self._resample_audio_out(frame)
            return audio or None
        if isinstance(frame, InterruptionFrame):
            await self._reset_audio_out()  # never resume half-resampled audio from the interrupted line
            return json.dumps({"type": "interrupt"})
        if isinstance(frame, OutputTransportMessageFrame | OutputTransportMessageUrgentFrame):
            message = frame.message
            if not isinstance(message, dict) or not isinstance(message.get("type"), str):
                return None
            if message["type"] == "end":
                self.end_sent.set()
            return json.dumps(message, ensure_ascii=False, default=str)
        return None

    async def deserialize(self, data: str | bytes) -> Frame | None:
        """Decode an incoming WebSocket message.

        Args:
            data: Binary PCM16 audio or a JSON text message.

        Returns:
            ``InputAudioRawFrame`` for audio, ``InputTransportMessageFrame`` for a JSON object with a string ``type``
            (``hangup`` is acted on by the dialogue processor), None for anything malformed.
        """
        if isinstance(data, bytes | bytearray | memoryview):
            raw = bytes(data)
            raw = raw[:len(raw) - len(raw) % 2]  # whole 16-bit samples only
            if not raw:
                return None
            rate = self._sample_rate or self.audio_in_sample_rate or IN_RATE
            audio = await self._resample_audio_in(raw) if self._sample_rate else raw
            return InputAudioRawFrame(audio=audio, sample_rate=rate, num_channels=1)
        try:
            message = json.loads(data)
        except (TypeError, ValueError):
            return None
        if not isinstance(message, dict) or not isinstance(message.get("type"), str):
            return None
        return InputTransportMessageFrame(message=message)


def _socket_open(websocket: WebSocket) -> bool:
    """Whether both sides of the WebSocket are still connected.

    Args:
        websocket: The socket.

    Returns:
        True if a message can still be sent.
    """
    return (websocket.client_state == WebSocketState.CONNECTED
            and websocket.application_state == WebSocketState.CONNECTED)


async def _send_json(websocket: WebSocket, message: dict[str, Any]) -> bool:
    """Send one JSON text message directly on the socket (outside the pipeline), ignoring a closed socket.

    Args:
        websocket: The socket.
        message: The message.

    Returns:
        Whether it was sent.
    """
    if not _socket_open(websocket):
        return False
    try:
        await websocket.send_text(json.dumps(message, ensure_ascii=False, default=str))
        return True
    except Exception as exc:  # noqa: BLE001 - the phone may vanish at any moment
        logger.debug(f"voice socket send failed: {type(exc).__name__}")
        return False


def _append_jsonl(path: Any, record: dict[str, Any]) -> None:
    """Append one JSON record to a log file (best effort).

    Args:
        path: File path.
        record: JSON-serialisable record.
    """
    try:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError as exc:
        logger.warning(f"latency log not written: {exc}")


async def run_voice_call(websocket: WebSocket, *, engine: DialogueEngine, settings: Settings, retailer_id: str,
                         call_id: str, voice: str | None, on_event: Callable[[dict[str, Any]], Awaitable[None]],
                         max_seconds: int, audit_flags: list[str] | None = None) -> dict[str, Any]:
    """Run one answered call on an accepted WebSocket until it ends, publishing its events; return its summary.

    Ends when the agent says its closing line (``agent_closed``), the phone hangs up or disconnects
    (``retailer_hung_up``), ``max_seconds`` pass (``timeout``) or the task is cancelled by a console hang-up
    (``console_hung_up``: the log is stored, the phone gets an end message, then ``CancelledError`` is re-raised).
    Publishes ``call.started``, ``call.caption``, ``call.agent_speaking``, ``call.turn`` (through the dialogue
    processor) and ``call.ended`` (here, once the session exists; otherwise the caller publishes it).

    Args:
        websocket: The phone's voice socket, already accepted by the caller.
        engine: The shared dialogue engine (built once by the web app, with its LLM chain).
        settings: Project settings.
        retailer_id: The retailer being called.
        call_id: The id issued when the call started ringing.
        voice: Voice preset id chosen in the console (None = default).
        on_event: Async event sink (never raises).
        max_seconds: Hard limit on the call's length.
        audit_flags: Pre-call rules the operator overrode to place this call (E03), stored on the call log.

    Returns:
        ``{"call_id", "outcome", "order_id", "total_inr", "duration_s", "turns", "reason"}``.

    Raises:
        RuntimeError: ``SARVAM_API_KEY`` is missing (the phone is told first).
        asyncio.CancelledError: Re-raised after a graceful end when the console hangs up.
    """
    voice_id = voice if voice in settings.tts.voices else settings.tts.default_voice
    preset = settings.tts.preset(voice_id)
    out_rate = settings.tts.sample_rate
    hello = {"type": "hello", "in_rate": IN_RATE, "out_rate": out_rate, "agent_name": preset.agent_name,
             "voice": voice_id}
    if not await _send_json(websocket, hello):
        return call_summary(None, call_id=call_id, reason="retailer_hung_up", duration_s=0.0)
    sarvam_key, gemini_key = os.environ.get("SARVAM_API_KEY", ""), os.environ.get("GEMINI_API_KEY", "")
    if not sarvam_key:
        summary = call_summary(None, call_id=call_id, reason="error", duration_s=0.0)
        await _send_json(websocket, {"type": "end", "reason": "error", "summary": summary})
        raise RuntimeError("SARVAM_API_KEY is not set: the voice call cannot run")

    out_dir = settings.paths.resolve(settings.paths.outputs) / "voice"
    out_dir.mkdir(parents=True, exist_ok=True)
    tts = build_tts(settings, voice_id, sarvam_key=sarvam_key, gemini_key=gemini_key or None, sample_rate=out_rate)
    stt = build_stt_stage(settings, sarvam_key, silence_ms=settings.endpointing.silence_ms_ws,
                          gemini_key=gemini_key or None)
    dialogue = DialogueProcessor(engine, settings, retailer_id=retailer_id, channel="voice_ws", voice=voice_id,
                                 call_id=call_id, on_event=on_event, client_messages=True, tts=tts,
                                 turns_log=out_dir / "turns.jsonl", audit_flags=audit_flags)
    dialogue.watch_stt(stt)
    serializer = PcmJsonSerializer(in_rate=IN_RATE, out_rate=out_rate)
    transport = FastAPIWebsocketTransport(websocket, FastAPIWebsocketParams(
        audio_in_enabled=True, audio_out_enabled=True, audio_in_sample_rate=IN_RATE, audio_out_sample_rate=out_rate,
        add_wav_header=False, serializer=serializer))
    pipeline = Pipeline([transport.input(), VADProcessor(vad_analyzer=SileroVADAnalyzer()), stt.processor,
                         dialogue, tts.processor, transport.output()])
    latency = UserBotLatencyObserver()
    # Decision: RTVI off, because the phone speaks this module's four-message protocol, not RTVI; the default RTVI
    # processor would add per-frame observer work and messages the serializer would only discard.
    params = PipelineParams(audio_in_sample_rate=IN_RATE, audio_out_sample_rate=out_rate, enable_metrics=True,
                            enable_usage_metrics=True)
    worker = PipelineWorker(pipeline, params=params, observers=[latency], enable_rtvi=False, name=f"voice-{call_id}")

    @latency.event_handler("on_latency_measured")
    async def _on_latency(_observer: Any, seconds: float) -> None:
        """Log the listener-side latency of a turn (retailer stopped speaking -> agent audio started).

        Args:
            _observer: The observer.
            seconds: Measured latency.
        """
        _append_jsonl(out_dir / "latency.jsonl", {"call_id": call_id, "channel": "voice_ws",
                                                  "latency_s": round(seconds, 3), "at": time.time()})

    @latency.event_handler("on_first_bot_speech_latency")
    async def _on_first_speech(_observer: Any, seconds: float) -> None:
        """Log the time from the phone connecting to the opening line's first audio.

        Args:
            _observer: The observer.
            seconds: Measured time.
        """
        _append_jsonl(out_dir / "latency.jsonl", {"call_id": call_id, "channel": "voice_ws",
                                                  "first_speech_s": round(seconds, 3), "at": time.time()})

    @worker.event_handler("on_idle_timeout")
    async def _on_idle(_worker: Any) -> None:
        """Nothing was heard or said for Pipecat's idle period: the worker cancels itself; record why.

        Args:
            _worker: The worker.
        """
        dialogue.end_reason = dialogue.end_reason or "timeout"

    @transport.event_handler("on_client_disconnected")
    async def _on_disconnected(_transport: Any, _websocket: Any) -> None:
        """The phone closed the socket without a goodbye: end the call as a retailer hang-up.

        Args:
            _transport: The transport.
            _websocket: The socket.
        """
        await dialogue.request_end("retailer_hung_up")

    runner = WorkerRunner(handle_sigint=False, name=f"voice-runner-{call_id}")
    await runner.add_workers(worker)
    run_task = asyncio.create_task(runner.run(), name=f"voice-pipeline-{call_id}")
    end_wait = asyncio.create_task(dialogue.end_requested.wait(), name=f"voice-end-{call_id}")

    async def stop(reason: str) -> None:
        """End the call from outside the pipeline: store the log, tell the phone, then cancel the pipeline.

        Args:
            reason: End reason (the first one recorded by the processor wins).
        """
        await dialogue.request_end(reason)
        if _socket_open(websocket) and not run_task.done():
            await worker.queue_frame(OutputTransportMessageUrgentFrame(
                message=dialogue.end_message(dialogue.end_reason or reason)))
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(serializer.end_sent.wait(), END_MESSAGE_WAIT_S)
        await worker.cancel(reason=reason)
        done, _ = await asyncio.wait({run_task}, timeout=PIPELINE_STOP_WAIT_S)
        if not done:
            logger.warning(f"call {call_id}: pipeline did not stop in {PIPELINE_STOP_WAIT_S} s; abandoning it")
            run_task.cancel()

    try:
        done, _ = await asyncio.wait({run_task, end_wait}, timeout=max_seconds,
                                     return_when=asyncio.FIRST_COMPLETED)
        if run_task not in done:
            await stop("timeout" if not done else dialogue.end_reason or "retailer_hung_up")
    except asyncio.CancelledError:
        # The console hung up (the web backend cancelled this task): end gracefully, then let the cancel through.
        with contextlib.suppress(Exception):
            await stop("console_hung_up")
            await _publish_end(dialogue, on_event, dialogue.end_reason or "console_hung_up")
        raise
    finally:
        end_wait.cancel()
    if run_task.done() and not run_task.cancelled() and run_task.exception() is not None:
        logger.error(f"call {call_id}: pipeline failed: {type(run_task.exception()).__name__}")
        await dialogue.request_end("error")
    reason = dialogue.end_reason or "error"
    if dialogue.session is not None and not dialogue.session.ended:
        await dialogue.request_end(reason)  # the pipeline stopped on its own (idle timeout, fatal service error)
    if not serializer.end_sent.is_set():
        await _send_json(websocket, dialogue.end_message(reason))  # a no-op once the pipeline closed the socket
    await _publish_end(dialogue, on_event, reason)
    return dialogue.summary(reason)


async def _publish_end(dialogue: DialogueProcessor, on_event: Callable[[dict[str, Any]], Awaitable[None]],
                       reason: str) -> None:
    """Publish ``call.ended`` with the final snapshot, once a session exists (else the caller publishes its own).

    Args:
        dialogue: The call's processor.
        on_event: Event sink.
        reason: End reason.
    """
    event = dialogue.ended_event(reason)
    if event is None:
        return
    try:
        await on_event(event)
    except Exception:  # noqa: BLE001 - publishing must never turn an ended call into a failed one
        logger.exception(f"call {dialogue.call_id}: call.ended not published")
