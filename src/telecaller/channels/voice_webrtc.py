"""Laptop voice call over WebRTC: the same DialogueEngine and DialogueProcessor as the hosted call.

Run::

    RETAILER_ID=R059 VOICE=sanchita python -m telecaller.channels.voice_webrtc -t webrtc   # open http://localhost:7860

Pipeline (decisions D01, D02, D03, D06, D08)::

    WebRTC in -> VADProcessor (local Silero: latency timing, and the cut points of the backup STT) -> Sarvam
    saaras:v4 realtime STT (server VAD, auto language, codemix; Gemini segmented STT behind it as the backup)
    -> DialogueProcessor -> Bulbul v4 Flash persona of the chosen voice preset (Gemini TTS for Assamese and as the
    backup when GEMINI_API_KEY is set) -> WebRTC out

Both channels use :class:`~telecaller.channels.dialogue_processor.DialogueProcessor`, so turn-taking, echo guard,
language-dependent voices and logging behave the same.
Decision: keep this WebRTC runner next to the hosted WebSocket call (``voice_ws``), because WebRTC brings the
browser's echo cancellation and jitter buffer for laptop rehearsals, while Cloud Run (no inbound UDP) needs WebSocket.
REQ: FR-02, FR-03, FC-04, S1.
"""

from __future__ import annotations

import json
import os
import time
from typing import Any

from loguru import logger
from pipecat.audio.vad.silero import SileroVADAnalyzer
from pipecat.observers.user_bot_latency_observer import UserBotLatencyObserver
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.worker import PipelineParams, PipelineWorker
from pipecat.processors.audio.vad_processor import VADProcessor
from pipecat.runner.types import RunnerArguments
from pipecat.runner.utils import create_transport
from pipecat.transports.base_transport import TransportParams
from pipecat.workers.runner import WorkerRunner

from telecaller.channels.dialogue_processor import DialogueProcessor, build_stt_stage, build_tts
from telecaller.config import key_status, load_settings
from telecaller.data.repository import SQLiteRepository
from telecaller.dialogue.engine import DialogueEngine
from telecaller.providers.llm import build_chain

transport_params = {"webrtc": lambda: TransportParams(audio_in_enabled=True, audio_out_enabled=True)}


async def bot(runner_args: RunnerArguments) -> None:
    """Pipecat runner entry point: build the pipeline for one browser connection and run it to the end.

    Environment: ``RETAILER_ID`` (default R059), ``VOICE`` (a preset id from ``tts.voices``; default
    ``tts.default_voice``), ``SARVAM_API_KEY`` (required), ``GEMINI_API_KEY`` (optional: Assamese voice and the
    backup speech providers).

    Args:
        runner_args: Supplied by ``pipecat.runner.run.main``.

    Raises:
        RuntimeError: ``SARVAM_API_KEY`` is not set.
    """
    s = load_settings()
    if not key_status(["SARVAM_API_KEY"])["SARVAM_API_KEY"]:
        raise RuntimeError("SARVAM_API_KEY is not set in .env (needed for speech).")
    sarvam_key = os.environ["SARVAM_API_KEY"]
    voice = os.environ.get("VOICE") or s.tts.default_voice
    repo = SQLiteRepository(s.paths.resolve(s.paths.database), s.paths.resolve(s.paths.workbook))
    engine = DialogueEngine(repo, s, build_chain(s.llm))
    out_dir = s.paths.resolve(s.paths.outputs) / "voice"
    out_dir.mkdir(parents=True, exist_ok=True)
    gemini_key = os.environ.get("GEMINI_API_KEY") or None
    tts = build_tts(s, voice, sarvam_key=sarvam_key, gemini_key=gemini_key)
    stt = build_stt_stage(s, sarvam_key, silence_ms=s.endpointing.silence_ms_webrtc, gemini_key=gemini_key)
    dialogue = DialogueProcessor(engine, s, retailer_id=os.environ.get("RETAILER_ID", "R059"),
                                 channel="voice_webrtc", voice=voice, tts=tts, turns_log=out_dir / "turns.jsonl")
    dialogue.watch_stt(stt)

    transport = await create_transport(runner_args, transport_params)
    latency = UserBotLatencyObserver()

    @latency.event_handler("on_latency_measured")
    async def _on_latency(_observer: Any, seconds: float) -> None:
        """Record the listener-side latency of each turn (retailer stopped -> agent started speaking).

        Args:
            _observer: The observer.
            seconds: Measured latency.
        """
        with open(out_dir / "latency.jsonl", "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"call_id": dialogue.call_id, "channel": "voice_webrtc",
                                 "latency_s": round(seconds, 3), "at": time.time()}) + "\n")
        logger.info(f"turn latency {seconds:.2f} s")

    pipeline = Pipeline([transport.input(), VADProcessor(vad_analyzer=SileroVADAnalyzer()), stt.processor, dialogue,
                         tts.processor, transport.output()])
    # The Pipecat prebuilt browser client speaks RTVI, so RTVI stays at its default (on) for this channel.
    worker = PipelineWorker(pipeline, params=PipelineParams(enable_metrics=True, enable_usage_metrics=True,
                                                            audio_out_sample_rate=s.tts.sample_rate),
                            observers=[latency])

    @transport.event_handler("on_client_disconnected")
    async def _disconnected(_transport: Any, _client: Any) -> None:
        """The browser hung up: store the call and stop the pipeline.

        Args:
            _transport: The transport.
            _client: The client.
        """
        await dialogue.request_end("retailer_hung_up")
        await worker.cancel(reason="retailer_hung_up")

    runner = WorkerRunner(handle_sigint=runner_args.handle_sigint)
    await runner.add_workers(worker)
    await runner.run()


if __name__ == "__main__":
    from pipecat.runner.run import main

    main()
