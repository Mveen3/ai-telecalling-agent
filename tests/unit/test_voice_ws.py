"""Offline tests of the voice channel: the phone's wire format, the echo guard, TTS routing and the processor.

No network: the dialogue engine runs rules-only (``llm=None``) on a fresh test database, and no speech service is
constructed (the processor is driven with synthetic transcript and speaking frames through Pipecat's test runner).
REQ: FR-02, FR-03, E33, E34, E36, S1.
"""

from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace
from typing import Any

import pytest
from pipecat.frames.frames import (
    BotStartedSpeakingFrame,
    BotStoppedSpeakingFrame,
    ClientConnectedFrame,
    InputAudioRawFrame,
    InputTransportMessageFrame,
    InterruptionFrame,
    OutputAudioRawFrame,
    OutputTransportMessageFrame,
    OutputTransportMessageUrgentFrame,
    TranscriptionFrame,
    TTSSpeakFrame,
    TTSUpdateSettingsFrame,
    VADUserStoppedSpeakingFrame,
)
from pipecat.processors.frame_processor import FrameProcessor
from pipecat.tests.utils import SleepFrame, run_test
from pipecat.transcriptions.language import Language

from telecaller.channels.dialogue_processor import (
    DialogueProcessor,
    TTSBundle,
    call_summary,
    is_probable_echo,
    language_confidence,
    normalise_for_echo,
    plan_tts,
    should_barge_in,
    to_engine_code,
    to_pipecat_language,
)
from telecaller.channels.voice_ws import PcmJsonSerializer
from telecaller.dialogue.engine import DialogueEngine


def _serializer(in_rate: int = 16000, out_rate: int = 24000) -> PcmJsonSerializer:
    """A serializer set up as the transport would (pipeline input rate 16 kHz).

    Args:
        in_rate: Wire input rate.
        out_rate: Wire output rate.

    Returns:
        The ready serializer.
    """
    ser = PcmJsonSerializer(in_rate=in_rate, out_rate=out_rate)
    asyncio.run(ser.setup(SimpleNamespace(audio_in_sample_rate=16000)))
    return ser


# ------------------------------------------------------------------------------------------ wire format
def test_D26_serializer_binary_in_becomes_16k_mono_audio_frame() -> None:
    """Binary PCM16 from the phone becomes an ``InputAudioRawFrame`` at 16 kHz mono, odd trailing bytes dropped."""
    ser = _serializer()
    pcm = bytes(range(256)) * 5  # 1280 bytes = 640 samples (40 ms at 16 kHz)
    frame = asyncio.run(ser.deserialize(pcm + b"\x01"))
    assert isinstance(frame, InputAudioRawFrame)
    assert (frame.sample_rate, frame.num_channels, frame.audio) == (16000, 1, pcm)
    assert asyncio.run(ser.deserialize(b"\x01")) is None  # less than one sample


def test_D26_serializer_audio_out_is_raw_pcm_without_header() -> None:
    """Agent audio at the wire rate goes out unchanged as bytes (no WAV header): the phone plays raw PCM16."""
    ser = _serializer()
    pcm = b"\x10\x00\xf0\xff" * 480  # 960 samples = 40 ms at 24 kHz
    out = asyncio.run(ser.serialize(OutputAudioRawFrame(audio=pcm, sample_rate=24000, num_channels=1)))
    assert out == pcm and isinstance(out, bytes)


def test_D26_serializer_interruption_and_messages_are_json_text() -> None:
    """Barge-in becomes ``{"type": "interrupt"}``; transport messages go out as JSON (non-ASCII kept readable)."""
    ser = _serializer()
    assert json.loads(asyncio.run(ser.serialize(InterruptionFrame()))) == {"type": "interrupt"}
    caption = {"type": "caption", "speaker": "agent", "text": "नमस्ते", "final": True, "language": "hi-IN"}
    text = asyncio.run(ser.serialize(OutputTransportMessageUrgentFrame(message=caption)))
    assert json.loads(text) == caption and "नमस्ते" in text
    assert not ser.end_sent.is_set()
    end = {"type": "end", "reason": "agent_closed", "summary": {"outcome": "ORDER_PLACED"}}
    assert json.loads(asyncio.run(ser.serialize(OutputTransportMessageFrame(message=end))))["reason"] == "agent_closed"
    assert ser.end_sent.is_set()  # the runner waits for this before tearing the socket down


def test_D26_serializer_ignores_rtvi_and_untyped_messages() -> None:
    """RTVI protocol messages and messages without a string ``type`` never reach the phone."""
    ser = _serializer()
    rtvi = OutputTransportMessageUrgentFrame(message={"label": "rtvi-ai", "type": "bot-ready"})
    assert asyncio.run(ser.serialize(rtvi)) is None
    assert asyncio.run(ser.serialize(OutputTransportMessageUrgentFrame(message={"text": "no type"}))) is None
    assert asyncio.run(ser.serialize(OutputTransportMessageUrgentFrame(message="plain string"))) is None


def test_D26_serializer_hangup_and_malformed_text() -> None:
    """``{"type": "hangup"}`` becomes an ``InputTransportMessageFrame``; malformed JSON is dropped, not raised."""
    ser = _serializer()
    frame = asyncio.run(ser.deserialize('{"type": "hangup"}'))
    assert isinstance(frame, InputTransportMessageFrame) and frame.message == {"type": "hangup"}
    for bad in ("not json", "[1, 2]", '{"type": 5}', ""):
        assert asyncio.run(ser.deserialize(bad)) is None


# ------------------------------------------------------------------------------------------ echo guard
def test_E33_echo_of_agent_line_is_detected() -> None:
    """A stretch of the agent's own line heard back through the microphone is echo (no false barge-in)."""
    agent = "Livon Serum 100 ml ka stock hai. Kitne piece bhej doon?"
    assert is_probable_echo("livon serum 100 ml ka stock hai", agent)
    hindi = "नमस्ते जी, मैं मैरिको की तरफ़ से AI सहायक बोल रही हूँ।"
    assert is_probable_echo("मैरिको की तरफ़ से AI सहायक बोल रही", hindi)


def test_E33_short_answers_and_own_sentences_are_never_echo() -> None:
    """Short answers ("haan ji") and the retailer's own sentences are real speech even if words overlap."""
    agent = "Livon Serum 100 ml, 12 piece. Kya main order confirm kar doon?"
    assert not is_probable_echo("haan ji", agent)
    assert not is_probable_echo("haan 12 piece", agent)  # a repeated quantity is a real answer
    assert not is_probable_echo("nahi 15 piece kar dijiye aur ek Parachute bhi", agent)
    assert not is_probable_echo("", agent) and not is_probable_echo("haan ji bilkul theek", "")


def test_E33_barge_in_gate_needs_content_or_an_interrupt_word() -> None:
    """D08 gate: two content words, an always-interrupt word or a digit interrupt; "boliye"/"haan ji" do not."""
    assert should_barge_in("nahi") and should_barge_in("रुको") and should_barge_in("15")
    assert should_barge_in("Parachute bhi chahiye") and should_barge_in("15 nahi 50")
    assert not should_barge_in("Boliye.") and not should_barge_in("haan ji") and not should_barge_in("हम्म")
    assert not should_barge_in("")


def test_D08_normalise_for_echo_keeps_indic_vowel_signs() -> None:
    """Punctuation goes, combining vowel signs stay (otherwise different Hindi words would compare equal)."""
    assert normalise_for_echo("हाँ जी, बोलिए!") == "हाँ जी बोलिए"
    assert normalise_for_echo("Kitne PIECE?") == "kitne piece"
    assert normalise_for_echo("बोल") != normalise_for_echo("बाल")


def test_FR03_language_code_helpers() -> None:
    """Odia maps between Sarvam's od-IN and Pipecat's or-IN; Sarvam's LID confidence is read from the payload."""
    assert to_engine_code(Language.OR_IN) == "od-IN" and to_engine_code(Language.HI_IN) == "hi-IN"
    assert to_engine_code(None) is None
    assert to_pipecat_language("od-IN") == Language.OR_IN and to_pipecat_language("ta-IN") == Language.TA_IN
    assert language_confidence({"language_confidence": 0.91}) == pytest.approx(0.91)
    assert language_confidence({"data": {"language_probability": 0.5}}) == pytest.approx(0.5)
    assert language_confidence({"language_confidence": True}) is None and language_confidence(None) is None


# ------------------------------------------------------------------------------------------ TTS routing
def test_D25_plan_tts_uses_preset_persona_for_bulbul_languages(settings: Any) -> None:
    """Hindi and Tamil use the chosen preset's Bulbul persona; an unknown preset falls back to the default."""
    plan = plan_tts(settings, "aditya", "hi-IN", gemini_available=True)
    assert (plan.service, plan.voice, plan.language, plan.review_flag) == (
        "sarvam", settings.tts.speaker_for("aditya", "hi-IN"), "hi-IN", None)
    default = plan_tts(settings, "no-such-voice", "ta-IN", gemini_available=False)
    assert default.voice == settings.tts.speaker_for(settings.tts.default_voice, "ta-IN")


def test_E36_assamese_uses_gemini_or_flags_the_fallback(settings: Any) -> None:
    """Assamese goes to Gemini TTS with the preset's Gemini voice; without Gemini, Bengali voice + review flag."""
    lang = settings.tts.gemini_tts_languages[0]
    gemini = plan_tts(settings, "sanchita", lang, gemini_available=True)
    assert (gemini.service, gemini.voice, gemini.language) == ("gemini", settings.tts.preset("sanchita").gemini_voice,
                                                               lang)
    fallback = plan_tts(settings, "sanchita", "as-IN", gemini_available=False)
    assert fallback.service == "sarvam" and fallback.language == "bn-IN"
    assert fallback.review_flag == "tts_fallback:as-IN->bn-IN"


def test_D26_call_summary_without_session() -> None:
    """A call that never started still yields a complete summary (the web backend relies on its keys)."""
    summary = call_summary(None, call_id="call-x", reason="error", duration_s=-1.0)
    assert summary == {"call_id": "call-x", "outcome": None, "order_id": None, "total_inr": None, "duration_s": 0.0,
                       "turns": 0, "reason": "error"}


# ------------------------------------------------------------------------------------------ processor (offline)
class _FakeTTS(FrameProcessor):
    """Stand-in for the Sarvam service: only its identity matters (settings frames are addressed to it)."""


def _processor(repo: Any, settings: Any, events: list[dict[str, Any]], **kwargs: Any) -> DialogueProcessor:
    """A rules-only processor for retailer R059 that records every console event.

    Args:
        repo: Test repository.
        settings: Settings.
        events: List receiving the events.
        **kwargs: Extra processor arguments.

    Returns:
        The processor.
    """
    async def sink(event: dict[str, Any]) -> None:
        """Collect one event.

        Args:
            event: The event.
        """
        events.append(event)

    engine = DialogueEngine(repo, settings, None)
    fake = _FakeTTS()
    return DialogueProcessor(engine, settings, retailer_id="R059", channel="voice_ws", voice="aditya",
                             call_id="call-test-1", on_event=sink, client_messages=True,
                             tts=TTSBundle(processor=fake, sarvam=fake), **kwargs)


def test_FC01_processor_opens_call_and_runs_one_turn(repo: Any, settings: Any, tmp_path: Any) -> None:
    """Connect -> opening spoken in the shop's language with the preset persona; one turn -> reply, events, log."""
    events: list[dict[str, Any]] = []
    proc = _processor(repo, settings, events, turns_log=tmp_path / "turns.jsonl")
    transcript = TranscriptionFrame("हाँ जी, बोल रहा हूँ", "retailer", "2026-12-09T10:00:00", Language.HI_IN,
                                    result={"language_confidence": 0.97}, finalized=True)
    frames = [ClientConnectedFrame(), SleepFrame(sleep=0.8), BotStartedSpeakingFrame(), BotStoppedSpeakingFrame(),
              VADUserStoppedSpeakingFrame(stop_secs=0.2, timestamp=time.time()), transcript, SleepFrame(sleep=0.8),
              BotStartedSpeakingFrame(), SleepFrame(sleep=0.1)]
    down, _ = asyncio.run(run_test(proc, frames_to_send=frames))
    speak = [f for f in down if isinstance(f, TTSSpeakFrame)]
    assert len(speak) == 2 and all(f.text for f in speak)  # the opening and the reply
    voice = next(f for f in down if isinstance(f, TTSUpdateSettingsFrame))
    assert voice.delta.voice == settings.tts.speaker_for("aditya", proc.session.language)
    kinds = [e["type"] for e in events]
    assert kinds[0] == "call.caption" or "call.started" in kinds
    started = next(e for e in events if e["type"] == "call.started")
    assert started["call_id"] == "call-test-1" and started["agent"]["text"] == speak[0].text
    turn = next(e for e in events if e["type"] == "call.turn")
    assert turn["user"]["text"] == "हाँ जी, बोल रहा हूँ" and turn["agent"]["text"] == speak[1].text
    assert {"engine_s", "turn_s"} <= set(turn["latency"])
    assert {"call.agent_speaking", "call.caption"} <= set(kinds)
    phone = [f.message["type"] for f in down if isinstance(f, OutputTransportMessageUrgentFrame)]
    assert {"caption", "state"} <= set(phone)
    logged = [json.loads(line) for line in (tmp_path / "turns.jsonl").read_text(encoding="utf-8").splitlines()]
    assert logged[0]["text"] == "हाँ जी, बोल रहा हूँ" and "turn_s" in logged[0]["latency"]


def test_E34_speech_during_opening_and_backchannels_are_not_turns(repo: Any, settings: Any) -> None:
    """A "hello?" during the (uninterruptible) opening and a "हम्म" while the agent speaks never reach the engine."""
    events: list[dict[str, Any]] = []
    proc = _processor(repo, settings, events)

    def final(text: str) -> TranscriptionFrame:
        """A final Hindi transcript.

        Args:
            text: Transcript text.

        Returns:
            The frame.
        """
        return TranscriptionFrame(text, "retailer", "2026-12-09T10:00:00", Language.HI_IN, finalized=True)

    # Transcripts are data frames and speaking events are system frames (processed first), so each transcript is
    # followed by a short sleep to keep the order a real call has.
    frames = [ClientConnectedFrame(), SleepFrame(sleep=0.8), BotStartedSpeakingFrame(),
              final("हेलो हेलो कौन बोल रहा है"), SleepFrame(sleep=0.2), BotStoppedSpeakingFrame(),
              BotStartedSpeakingFrame(), final("हम्म"), SleepFrame(sleep=0.2), final("Boliye."),
              SleepFrame(sleep=0.3)]
    down, _ = asyncio.run(run_test(proc, frames_to_send=frames))
    assert len([f for f in down if isinstance(f, TTSSpeakFrame)]) == 1  # the opening only
    assert not any(isinstance(f, InterruptionFrame) for f in down)
    assert not [e for e in events if e["type"] == "call.turn"]
    assert proc.session is not None and [t["role"] for t in proc.session.turns].count("retailer") == 0


def test_D26_hangup_message_ends_call_and_stores_log(repo: Any, settings: Any) -> None:
    """The phone's ``{"type": "hangup"}`` ends the call: outcome DROPPED, call log stored, runner signalled."""
    events: list[dict[str, Any]] = []
    proc = _processor(repo, settings, events)
    frames = [ClientConnectedFrame(), SleepFrame(sleep=0.8), InputTransportMessageFrame(message={"type": "hangup"}),
              SleepFrame(sleep=0.3)]
    asyncio.run(run_test(proc, frames_to_send=frames))
    assert proc.end_requested.is_set() and proc.end_reason == "retailer_hung_up"
    assert proc.session is not None and proc.session.ended and proc.session.outcome == "DROPPED"
    logs = repo.records("CallLog", call_id="call-test-1")
    assert len(logs) == 1 and logs[0]["outcome"] == "DROPPED"
    ended = proc.ended_event("retailer_hung_up")
    assert ended is not None and ended["type"] == "call.ended" and ended["ended"] is True
    assert ended["summary"]["reason"] == "retailer_hung_up" and ended["summary"]["turns"] >= 1
    assert proc.end_message("retailer_hung_up")["type"] == "end"


def test_D26_agent_closing_line_sends_end_after_audio_and_ends_pipeline(repo: Any, settings: Any) -> None:
    """A wrong-party answer makes the engine close: the goodbye is spoken, then a queued end message and EndWorker."""
    events: list[dict[str, Any]] = []
    proc = _processor(repo, settings, events)
    answer = TranscriptionFrame("नहीं, यह दूसरी दुकान है", "retailer", "2026-12-09T10:00:00", Language.HI_IN,
                                finalized=True)
    frames = [ClientConnectedFrame(), SleepFrame(sleep=0.8), BotStartedSpeakingFrame(), BotStoppedSpeakingFrame(),
              answer, SleepFrame(sleep=0.8)]
    down, _ = asyncio.run(run_test(proc, frames_to_send=frames))
    names = [type(f).__name__ for f in down]
    end_msgs = [f for f in down if isinstance(f, OutputTransportMessageFrame) and f.message.get("type") == "end"]
    assert len(end_msgs) == 1 and end_msgs[0].message["reason"] == "agent_closed"
    assert end_msgs[0].message["summary"]["outcome"] == "WRONG_PARTY"
    # Queued (not urgent) and after the goodbye's TTSSpeakFrame, so the phone hears the whole line first.
    assert names.index("OutputTransportMessageFrame") > max(i for i, n in enumerate(names) if n == "TTSSpeakFrame")
    assert proc.end_reason == "agent_closed" and proc.session.ended and not proc.end_requested.is_set()
    assert len(repo.records("CallLog", call_id="call-test-1")) == 1  # stored once, by the engine
