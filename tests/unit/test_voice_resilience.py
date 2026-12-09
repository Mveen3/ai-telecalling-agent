"""Offline tests of the voice call's resilience: silence, opt-out during the opening, drops and provider failures.

The dialogue processor runs inside Pipecat's test runner with a rules-only engine on a fresh database; speaking and
transcript frames are synthetic and the speech services are stand-ins, so nothing touches the network. Timers are
shortened on a copy of the settings (the session-wide settings object is never changed).
REQ: C-1, E31, E44, E45.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from pipecat.frames.frames import (
    BotStartedSpeakingFrame,
    BotStoppedSpeakingFrame,
    ClientConnectedFrame,
    EndWorkerFrame,
    ErrorFrame,
    Frame,
    InputTransportMessageFrame,
    InterruptionFrame,
    ManuallySwitchServiceFrame,
    TranscriptionFrame,
    TTSSpeakFrame,
    TTSUpdateSettingsFrame,
    VADUserStartedSpeakingFrame,
    VADUserStoppedSpeakingFrame,
)
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.service_switcher import ServiceSwitcher
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
from pipecat.tests.utils import SleepFrame, run_test
from pipecat.transcriptions.language import Language
from pipecat.utils.errors import ErrorCategory

from telecaller.channels.dialogue_processor import (
    STT_FAILOVER_FLAG,
    TTS_FAILOVER_FLAG,
    DialogueProcessor,
    STTBundle,
    TTSBundle,
)
from telecaller.dialogue.engine import DialogueEngine
from telecaller.speech.failover import SpeechFailoverStrategy


class _FakeTTS(FrameProcessor):
    """Stand-in for a TTS service or the TTS switcher: only its identity matters."""


class _FailingTTS(FrameProcessor):
    """Stand-in Sarvam TTS that reports an error for the first line it is given, then passes frames on."""

    def __init__(self) -> None:
        """Start with no line failed yet."""
        super().__init__(name="sarvam-tts")
        self.failed = False

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        """Fail the first ``TTSSpeakFrame`` (an error upstream, as Sarvam's socket would); pass everything else.

        Args:
            frame: Incoming frame.
            direction: Its direction.
        """
        await super().process_frame(frame, direction)
        if isinstance(frame, TTSSpeakFrame) and not self.failed:
            self.failed = True
            await self.push_error("Sarvam TTS socket closed", category=ErrorCategory.CONNECTIVITY)
            return
        await self.push_frame(frame, direction)


class _Service(FrameProcessor):
    """Stand-in STT service for the switcher: records frames queued for it when it becomes active."""

    async def queue_frame(self, frame: Frame, direction: FrameDirection = FrameDirection.DOWNSTREAM,
                          callback: Any = None) -> None:
        """Accept a frame without processing it.

        Args:
            frame: The frame.
            direction: Its direction.
            callback: Unused.
        """


def _fast(settings: Any, *, no_response_s: float | None = None, tts_timeout_s: float | None = None) -> Any:
    """A copy of the settings with shorter timers.

    Args:
        settings: The session-wide settings (left unchanged).
        no_response_s: New ``endpointing.no_response_s``.
        tts_timeout_s: New ``speech_failover.tts_timeout_s``.

    Returns:
        The copy.
    """
    endpointing = settings.endpointing.model_copy(
        update={"no_response_s": no_response_s or settings.endpointing.no_response_s})
    failover = settings.speech_failover.model_copy(
        update={"tts_timeout_s": tts_timeout_s or settings.speech_failover.tts_timeout_s})
    return settings.model_copy(update={"endpointing": endpointing, "speech_failover": failover})


def _processor(repo: Any, settings: Any, events: list[dict[str, Any]], *, tts: TTSBundle | None = None,
               **kwargs: Any) -> DialogueProcessor:
    """A rules-only processor for retailer R059 (Hindi, window 17:00-19:00) that records console events.

    Args:
        repo: Test repository.
        settings: Settings (possibly with shortened timers).
        events: List receiving the events.
        tts: TTS bundle (default: one stand-in, no Gemini, so no failover).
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

    fake = _FakeTTS()
    return DialogueProcessor(DialogueEngine(repo, settings, None), settings, retailer_id="R059", channel="voice_ws",
                             voice="sanchita", call_id="call-res-1", on_event=sink, client_messages=True,
                             tts=tts or TTSBundle(processor=fake, sarvam=fake), **kwargs)


def _final(text: str) -> TranscriptionFrame:
    """A final Hindi transcript with a confident language tag.

    Args:
        text: Transcript text.

    Returns:
        The frame.
    """
    return TranscriptionFrame(text, "retailer", "2026-12-09T10:00:00", Language.HI_IN,
                              result={"language_confidence": 0.95}, finalized=True)


def _spoken(down: list[Frame]) -> list[str]:
    """The lines sent to TTS, in order.

    Args:
        down: Downstream frames.

    Returns:
        Their texts.
    """
    return [f.text for f in down if isinstance(f, TTSSpeakFrame)]


#: The agent finished its opening line (speaking frames are system frames, so they are processed at once).
OPENING_PLAYED = [ClientConnectedFrame(), SleepFrame(sleep=0.8), BotStartedSpeakingFrame(), BotStoppedSpeakingFrame()]


# ------------------------------------------------------------------------------------------ E31 no response
def test_E31_voice_silence_reprompts_twice_then_books_a_retry_and_closes(repo: Any, settings: Any) -> None:
    """Silence after each agent line: two "can you hear me?" re-prompts, then a retry callback and a polite close."""
    events: list[dict[str, Any]] = []
    proc = _processor(repo, _fast(settings, no_response_s=0.3), events)
    played = [BotStartedSpeakingFrame(), BotStoppedSpeakingFrame(), SleepFrame(sleep=0.6)]
    frames = [*OPENING_PLAYED, SleepFrame(sleep=0.6), *played, *played, SleepFrame(sleep=0.2)]
    down, _ = asyncio.run(run_test(proc, frames_to_send=frames))
    spoken = _spoken(down)
    assert len(spoken) == 4  # opening, re-prompt 1, re-prompt 2, closing line
    sess = proc.session
    assert sess is not None and sess.ended and sess.outcome == "NO_RESPONSE" and sess.silence_count == 3
    assert any(isinstance(f, EndWorkerFrame) for f in down)
    turns = [e for e in events if e["type"] == "call.turn"]
    assert [("silence_reprompt" in e["moves"]) for e in turns] == [True, True, False]
    assert "schedule_callback" in turns[-1]["moves"]
    tasks = repo.records("CallbackTask", retailer_id="R059")
    assert [(t["reason"], t["owner"]) for t in tasks] == [("no_response", "agent")]


def test_E31_retailer_speech_stops_the_no_response_timer(repo: Any, settings: Any) -> None:
    """Speaking longer than the timeout is not silence, and an answer that becomes a turn resets the ladder."""
    events: list[dict[str, Any]] = []
    proc = _processor(repo, _fast(settings, no_response_s=0.3), events)
    frames = [*OPENING_PLAYED, SleepFrame(sleep=0.1), VADUserStartedSpeakingFrame(), SleepFrame(sleep=0.6),
              VADUserStoppedSpeakingFrame(stop_secs=0.2), SleepFrame(sleep=0.05), _final("हाँ जी, बोल रहा हूँ"),
              SleepFrame(sleep=0.6)]
    down, _ = asyncio.run(run_test(proc, frames_to_send=frames))
    assert len(_spoken(down)) == 2  # the opening and the reply to the answer; no re-prompt
    assert proc.session is not None and proc.session.silence_count == 0
    assert not [e for e in events if e["type"] == "call.turn" and "silence" in e["moves"]]


# ------------------------------------------------------------------------------------------ C-1 opt-out
@pytest.mark.parametrize("phrase", ["aisi calls mat karo", "please stop these calls"])
def test_C1_opt_out_during_the_opening_stops_it_and_ends_the_call(repo: Any, settings: Any, phrase: str) -> None:
    """The opening says "tell me at any time"; an opt-out while it plays interrupts it and is honoured at once."""
    events: list[dict[str, Any]] = []
    proc = _processor(repo, settings, events)
    frames = [ClientConnectedFrame(), SleepFrame(sleep=0.8), BotStartedSpeakingFrame(), _final(phrase),
              SleepFrame(sleep=0.6)]
    down, _ = asyncio.run(run_test(proc, frames_to_send=frames))
    assert any(isinstance(f, InterruptionFrame) for f in down)
    assert proc.session is not None and proc.session.outcome == "DNC" and proc.session.ended
    assert repo.is_do_not_call("R059")
    assert len(_spoken(down)) == 2 and any(isinstance(f, EndWorkerFrame) for f in down)


def test_C1_possible_opt_out_during_the_opening_is_confirmed_not_assumed(repo: Any, settings: Any) -> None:
    """"calls nahi chahiye" during the opening stops it and asks whether to stop calls; nothing is recorded yet."""
    events: list[dict[str, Any]] = []
    proc = _processor(repo, settings, events)
    frames = [ClientConnectedFrame(), SleepFrame(sleep=0.8), BotStartedSpeakingFrame(), _final("calls nahi chahiye"),
              SleepFrame(sleep=0.6)]
    down, _ = asyncio.run(run_test(proc, frames_to_send=frames))
    assert any(isinstance(f, InterruptionFrame) for f in down)
    assert proc.session is not None and proc.session.pending is not None
    assert proc.session.pending.kind == "dnc_confirm" and not repo.is_do_not_call("R059")


# ------------------------------------------------------------------------------------------ E44 dropped calls
def test_E44_voice_hang_up_after_identity_books_a_retry(repo: Any, settings: Any) -> None:
    """The phone hangs up after the identity check: DROPPED, and a retry inside the window (18:00 for R059)."""
    events: list[dict[str, Any]] = []
    proc = _processor(repo, settings, events)
    frames = [*OPENING_PLAYED, _final("हाँ जी, बोल रहा हूँ"), SleepFrame(sleep=0.6),
              InputTransportMessageFrame(message={"type": "hangup"}), SleepFrame(sleep=0.3)]
    asyncio.run(run_test(proc, frames_to_send=frames))
    assert proc.end_reason == "retailer_hung_up" and proc.session.outcome == "DROPPED"
    tasks = repo.records("CallbackTask", retailer_id="R059")
    assert len(tasks) == 1 and tasks[0]["reason"] == "call_dropped" and tasks[0]["due_at"] == "2026-11-20T18:00:00"


def test_E44_console_hang_up_is_not_a_drop_and_books_no_retry(repo: Any, settings: Any) -> None:
    """The operator ending the call is a decision, not a dropped line: the log is stored, no retry is booked."""
    events: list[dict[str, Any]] = []
    proc = _processor(repo, settings, events)
    asyncio.run(run_test(proc, frames_to_send=[*OPENING_PLAYED, _final("हाँ जी, बोल रहा हूँ"), SleepFrame(sleep=0.6)]))
    asyncio.run(proc.request_end("console_hung_up"))
    assert proc.session.ended and proc.session.outcome == "DROPPED"
    assert len(repo.records("CallLog", call_id="call-res-1")) == 1
    assert repo.records("CallbackTask", retailer_id="R059") == []


def test_E03_operator_override_flags_reach_the_voice_call_log(repo: Any, settings: Any) -> None:
    """Pre-call rules overridden in the console are stored on the voice call's log (audit trail)."""
    events: list[dict[str, Any]] = []
    proc = _processor(repo, settings, events, audit_flags=["precall_override:outside_window"])
    asyncio.run(run_test(proc, frames_to_send=[*OPENING_PLAYED, InputTransportMessageFrame(
        message={"type": "hangup"}), SleepFrame(sleep=0.3)]))
    log = repo.records("CallLog", call_id="call-res-1")[0]
    assert log["audit_flags"] == ["precall_override:outside_window"]


# ------------------------------------------------------------------------------------------ E45 provider failures
def _failover_bundle() -> TTSBundle:
    """A TTS bundle with a switcher stand-in, a Sarvam stand-in and a Gemini stand-in.

    Returns:
        The bundle.
    """
    return TTSBundle(processor=_FakeTTS(name="tts-switcher"), sarvam=_FakeTTS(name="sarvam-tts"),
                     gemini=_FakeTTS(name="gemini-tts"))


def test_E45_no_audio_from_sarvam_tts_moves_the_call_to_gemini_and_repeats_the_line(repo: Any,
                                                                                      settings: Any) -> None:
    """The opening never starts playing: after the TTS timeout the line is said again by Gemini, and it is flagged."""
    events: list[dict[str, Any]] = []
    tts = _failover_bundle()
    fast = _fast(settings, tts_timeout_s=0.3)
    proc = _processor(repo, fast, events, tts=tts)
    down, _ = asyncio.run(run_test(proc, frames_to_send=[ClientConnectedFrame(), SleepFrame(sleep=1.0)]))
    spoken = _spoken(down)
    assert len(spoken) == 2 and spoken[0] == spoken[1]  # the opening, then the same opening again
    switch = [f for f in down if isinstance(f, ManuallySwitchServiceFrame)]
    assert len(switch) == 1 and switch[0].service is tts.gemini
    names = [type(f).__name__ for f in down]
    assert names.index("InterruptionFrame") < names.index("ManuallySwitchServiceFrame") < len(names) - 1
    gemini_settings = [f for f in down if isinstance(f, TTSUpdateSettingsFrame) and f.service is tts.gemini]
    assert gemini_settings and gemini_settings[-1].delta.voice == fast.tts.preset("sanchita").gemini_voice
    assert TTS_FAILOVER_FLAG in proc.session.cart.review_flags
    failover = [e for e in events if e["type"] == "call.failover"]
    assert len(failover) == 1 and failover[0]["service"] == "tts"


def test_E45_sarvam_tts_error_triggers_the_same_failover(repo: Any, settings: Any) -> None:
    """An error from Sarvam TTS travelling upstream switches to Gemini at once and the line is said again."""
    events: list[dict[str, Any]] = []
    failing = _FailingTTS()
    tts = TTSBundle(processor=_FakeTTS(name="tts-switcher"), sarvam=failing, gemini=_FakeTTS(name="gemini-tts"))
    proc = _processor(repo, settings, events, tts=tts)
    down, up = asyncio.run(run_test(Pipeline([proc, failing]),
                                    frames_to_send=[ClientConnectedFrame(), SleepFrame(sleep=0.8)]))
    assert any(isinstance(f, ErrorFrame) for f in up)  # the error still reaches the worker's log
    spoken = _spoken(down)
    assert len(spoken) == 1  # the first copy was swallowed by the failing service; the repeat got through
    assert any(isinstance(f, ManuallySwitchServiceFrame) and f.service is tts.gemini for f in down)
    assert TTS_FAILOVER_FLAG in proc.session.cart.review_flags


def test_E45_without_a_backup_a_silent_tts_never_hangs_the_call(repo: Any, settings: Any) -> None:
    """No Gemini: a line that never plays is given up after 3 TTS timeouts, so the call does not hang.

    The retailer never heard the agent at all, so it ends as a system failure, not as "no response" with a retry.
    """
    events: list[dict[str, Any]] = []
    proc = _processor(repo, _fast(settings, tts_timeout_s=0.1, no_response_s=0.3), events)
    down, _ = asyncio.run(run_test(proc, frames_to_send=[ClientConnectedFrame(), SleepFrame(sleep=1.2)]))
    assert len(_spoken(down)) == 1  # the opening; no re-prompt into a line nobody hears
    assert proc.session.ended and proc.session.outcome == "SYSTEM_FAILURE" and proc.session.silence_count == 0
    assert proc.end_requested.is_set() and proc.end_reason == "error"


def test_E45_stt_failover_flags_the_call_and_tells_the_console(repo: Any, settings: Any) -> None:
    """The STT switcher moving to the backup raises ``speech_failover:stt`` and a ``call.failover`` event."""
    events: list[dict[str, Any]] = []
    proc = _processor(repo, settings, events)
    sarvam, backup = _Service(name="sarvam-stt"), _Service(name="gemini-stt")
    switcher = ServiceSwitcher(services=[sarvam, backup], strategy_type=SpeechFailoverStrategy)
    proc.watch_stt(STTBundle(processor=switcher, sarvam=sarvam, backup=backup))
    asyncio.run(run_test(proc, frames_to_send=OPENING_PLAYED))

    async def fail() -> None:
        """Report a connectivity error from Sarvam STT and let the event handler run."""
        err = ErrorFrame(error="Unable to connect", processor=sarvam, category=ErrorCategory.CONNECTIVITY)
        assert await switcher.strategy.handle_error(err) is backup
        await asyncio.sleep(0.05)

    asyncio.run(fail())
    assert STT_FAILOVER_FLAG in proc.session.cart.review_flags
    assert [e["service"] for e in events if e["type"] == "call.failover"] == ["stt"]
    asyncio.run(proc.request_end("retailer_hung_up"))
    assert STT_FAILOVER_FLAG in repo.records("CallLog", call_id="call-res-1")[0]["review_flags"]
