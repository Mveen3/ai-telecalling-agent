"""Browser voice call over WebRTC (milestone M5): the same DialogueEngine, spoken.

Run::

    RETAILER_ID=R059 python -m telecaller.channels.voice_webrtc      # then open http://localhost:7860

Pipeline (decisions D01, D02, D03, D06, D08)::

    WebRTC in -> VADProcessor (local Silero: latency timing only) -> Sarvam saaras:v4 realtime STT
    (server VAD endpointing, auto language, codemix, brand keyterms) -> DialogueProcessor (wraps the
    framework-independent engine) -> Sarvam Bulbul v3 TTS (voice priya, streaming) -> WebRTC out

Decisions recorded here:
* ``endpointing="vad"``: Sarvam's server decides when the retailer finished speaking; it covers all ten
  languages, whereas Smart Turn is untrained on seven of them, and a second VAD deciding turns cost ~0.8 s.
  Pipecat still needs a local VAD analyzer to time latency, so one is attached; it never ends a turn.
* ``language=None`` on STT: auto-detect per utterance (Pipecat's default is en-IN), which the engine's
  language policy needs for S1. The TTS language follows the engine via ``TTSUpdateSettingsFrame``.
* One custom processor, not Pipecat Flows: the phase machine and rails stay testable offline.
REQ: FR-02, FR-03, FC-04, S1, M5.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from typing import Any

from loguru import logger
from pipecat.audio.vad.silero import SileroVADAnalyzer
from pipecat.frames.frames import (
    BotStartedSpeakingFrame,
    BotStoppedSpeakingFrame,
    EndWorkerFrame,
    Frame,
    InterimTranscriptionFrame,
    InterruptionFrame,
    TranscriptionFrame,
    TTSSpeakFrame,
    TTSUpdateSettingsFrame,
)
from pipecat.observers.user_bot_latency_observer import UserBotLatencyObserver
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.runner import PipelineRunner
from pipecat.pipeline.task import PipelineParams, PipelineTask
from pipecat.processors.audio.vad_processor import VADProcessor
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
from pipecat.runner.types import RunnerArguments
from pipecat.runner.utils import create_transport
from pipecat.services.sarvam.stt import SarvamRealtimeSTTService
from pipecat.services.sarvam.tts import SarvamTTSService
from pipecat.transcriptions.language import Language
from pipecat.transports.base_transport import TransportParams

from telecaller.config import key_status, load_settings
from telecaller.data.repository import SQLiteRepository
from telecaller.dialogue.engine import DialogueEngine, Reply, Session
from telecaller.dialogue.understanding import is_backchannel
from telecaller.providers.llm import build_chain

#: Recognition hints for brand and product words (Sarvam accepts up to 50; set once per connection).
KEYTERMS = ["Marico", "Parachute", "Parachute Advansed", "Saffola", "Saffola Gold", "Saffola Active", "Saffola Oats",
            "Masala Oats", "Saffola Honey", "Peanut Butter", "Livon", "Livon Serum", "Set Wet", "Set Wet Gel",
            "Set Wet Deodorant", "Nihar", "Nihar Naturals", "Hair Cream", "Coconut Oil", "Aloe Vera", "Jasmine"]


def to_engine_code(language: Any) -> str | None:
    """Pipecat language (enum or text) -> the engine's code (Sarvam's od-IN for Odia).

    Args:
        language: ``Language`` enum, string or None.

    Returns:
        A code such as "hi-IN", or None.
    """
    if language is None:
        return None
    code = getattr(language, "value", str(language))
    return {"or-IN": "od-IN", "or": "od-IN"}.get(code, code)


def to_pipecat_language(code: str) -> Language:
    """Engine code -> Pipecat ``Language`` (Odia is OR_IN in Pipecat; the Sarvam service maps it to od-IN).

    Args:
        code: Engine language code.

    Returns:
        The enum.
    """
    return Language("or-IN" if code == "od-IN" else code)


def language_confidence(result: Any) -> float | None:
    """Read Sarvam's language confidence from the raw STT payload, if present.

    Args:
        result: ``TranscriptionFrame.result``.

    Returns:
        Confidence in [0, 1], or None.
    """
    for key in ("language_confidence", "language_probability"):
        val = result.get(key) if isinstance(result, dict) else getattr(result, key, None)
        if val is None and isinstance(result, dict) and isinstance(result.get("data"), dict):
            val = result["data"].get(key)
        if isinstance(val, int | float):
            return float(val)
    return None


class DialogueProcessor(FrameProcessor):
    """The only Pipecat-specific piece: final transcripts in, agent text out (decision D02)."""

    def __init__(self, engine: DialogueEngine, retailer_id: str, latency_log: str) -> None:
        """Bind the processor to one call.

        Args:
            engine: The shared dialogue engine.
            retailer_id: Retailer to call.
            latency_log: JSONL file for per-turn records.
        """
        super().__init__()
        self.engine, self.retailer_id, self.latency_log = engine, retailer_id, latency_log
        self.session: Session | None = None
        self._bot_speaking = False

    async def start_call(self) -> None:
        """Open the call: greeting, AI disclosure, recording notice and identity question."""
        self.session, reply = await asyncio.to_thread(self.engine.start, self.retailer_id, "voice_webrtc")
        await self.push_frame(TTSUpdateSettingsFrame(
            delta=SarvamTTSService.Settings(language=to_pipecat_language(self.session.language))))
        await self._speak(reply)

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        """Route final transcripts to the engine; swallow interim ones; pass everything else on.

        Args:
            frame: Incoming frame.
            direction: Frame direction.
        """
        await super().process_frame(frame, direction)
        if isinstance(frame, BotStartedSpeakingFrame | BotStoppedSpeakingFrame):
            self._bot_speaking = isinstance(frame, BotStartedSpeakingFrame)
            await self.push_frame(frame, direction)
            return
        if isinstance(frame, TranscriptionFrame):
            if self.session is None or self.session.ended or not frame.text.strip():
                return
            if self._bot_speaking:
                if is_backchannel(frame.text):
                    # E34: "haan", "hmm" while the agent speaks: not an interruption, never a confirmation.
                    logger.debug(f"backchannel ignored: {frame.text!r}")
                    return
                # E33: real speech barges in: stop the agent's audio now, then handle the turn.
                # Decision: push InterruptionFrame downstream instead of broadcast_interruption(), which would
                # reset this processor's own task while it is handling the frame.
                await self.push_frame(InterruptionFrame())
                self._bot_speaking = False
            t0 = time.perf_counter()
            before = self.session.language
            reply = await asyncio.to_thread(self.engine.handle, self.session, frame.text,
                                            to_engine_code(frame.language), language_confidence(frame.result))
            if self.session.language != before:
                await self.push_frame(TTSUpdateSettingsFrame(
                    delta=SarvamTTSService.Settings(language=to_pipecat_language(self.session.language))))
            self._log_turn(frame, reply, time.perf_counter() - t0)
            await self._speak(reply)
            return
        if isinstance(frame, InterimTranscriptionFrame):
            return  # the engine acts on final transcripts only
        await self.push_frame(frame, direction)

    async def _speak(self, reply: Reply) -> None:
        """Send the reply to TTS; after the closing line, end the pipeline gracefully (audio is flushed first).

        Args:
            reply: The engine's reply.
        """
        if reply.text:
            await self.push_frame(TTSSpeakFrame(reply.text))
        if reply.end:
            await self.push_frame(EndWorkerFrame())

    def _log_turn(self, frame: TranscriptionFrame, reply: Reply, engine_s: float) -> None:
        """Append one turn's transcript, language, moves and engine time to the latency log.

        Args:
            frame: The final transcript.
            reply: The engine's reply.
            engine_s: Seconds spent in the engine (rules, tools and any LLM call).
        """
        rec = {"call_id": self.session.call_id if self.session else None, "text": frame.text,
               "stt_language": to_engine_code(frame.language), "reply": reply.text, "moves": reply.moves,
               "phase": reply.phase, "engine_s": round(engine_s, 3), "at": time.time()}
        with open(self.latency_log, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")

    async def call_dropped(self) -> None:
        """The browser disconnected: close the session so the draft and the call log are stored."""
        if self.session and not self.session.ended:
            self.session.outcome = self.session.outcome or "DROPPED"
            self.session.ended = True
            await asyncio.to_thread(self.engine._finish, self.session)


transport_params = {"webrtc": lambda: TransportParams(audio_in_enabled=True, audio_out_enabled=True)}


async def bot(runner_args: RunnerArguments) -> None:
    """Pipecat runner entry point: build the pipeline for one browser connection.

    Args:
        runner_args: Supplied by ``pipecat.runner.run.main``.
    """
    s = load_settings()
    if not key_status(["SARVAM_API_KEY"])["SARVAM_API_KEY"]:
        raise RuntimeError("SARVAM_API_KEY is not set in .env (needed for speech).")
    api_key = os.environ["SARVAM_API_KEY"]
    repo = SQLiteRepository(s.paths.resolve(s.paths.database), s.paths.resolve(s.paths.workbook))
    engine = DialogueEngine(repo, s, build_chain(s.llm))
    out_dir = s.paths.resolve(s.paths.outputs) / "voice"
    out_dir.mkdir(parents=True, exist_ok=True)
    dialogue = DialogueProcessor(engine, os.environ.get("RETAILER_ID", "R059"), str(out_dir / "turns.jsonl"))

    transport = await create_transport(runner_args, transport_params)
    stt = SarvamRealtimeSTTService(
        api_key=api_key, endpointing="vad", keyterms=KEYTERMS, should_interrupt=False,  # gated in DialogueProcessor
        settings=SarvamRealtimeSTTService.Settings(model=s.stt.model, language=None, mode=s.stt.mode or "codemix",
                                                   silence_duration_ms=s.endpointing.silence_ms_webrtc))
    tts = SarvamTTSService(api_key=api_key, settings=SarvamTTSService.Settings(
        model=s.tts.model, voice=s.tts.voice, language=Language.HI_IN, pace=s.tts.pace, enable_preprocessing=True))
    latency = UserBotLatencyObserver()

    @latency.event_handler("on_latency_measured")
    async def _on_latency(observer: Any, seconds: float) -> None:
        """Record the listener-side latency of each turn (user stopped -> bot started speaking)."""
        with open(out_dir / "latency.jsonl", "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"latency_s": round(seconds, 3), "at": time.time()}) + "\n")
        logger.info(f"turn latency {seconds:.2f} s")

    pipeline = Pipeline([transport.input(), VADProcessor(vad_analyzer=SileroVADAnalyzer()), stt, dialogue, tts,
                         transport.output()])
    task = PipelineTask(pipeline, params=PipelineParams(enable_metrics=True, enable_usage_metrics=True),
                        observers=[latency])

    @transport.event_handler("on_client_connected")
    async def _connected(transport_: Any, client: Any) -> None:
        """The browser answered: start the call."""
        await dialogue.start_call()

    @transport.event_handler("on_client_disconnected")
    async def _disconnected(transport_: Any, client: Any) -> None:
        """The browser hung up: store the call and stop the pipeline."""
        await dialogue.call_dropped()
        await task.cancel()

    await PipelineRunner(handle_sigint=runner_args.handle_sigint).run(task)


if __name__ == "__main__":
    from pipecat.runner.run import main

    main()
