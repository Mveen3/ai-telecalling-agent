"""Offline tests of the voice call's robustness: total speech outages, engine errors and quick answers.

The dialogue processor runs inside Pipecat's test runner with a rules-only engine on a fresh database (the quick-answer
tests replace the engine's turn with a recorder, so they test only which transcripts become turns and when). Speech
services are stand-ins: a TTS that never produces audio (or reports errors as Sarvam and Gemini would), and an STT that
turns test messages into transcripts, errors or a lost service. Timers are shortened on a copy of the settings. One
test runs the real voice runner (``run_voice_call`` behind the hosted app) with a TTS that never speaks.

What is proved:
* a total speech outage ends the call as ``SYSTEM_FAILURE`` (escalation, callback owned by a person, review flag),
  never as the silence ladder's ``NO_RESPONSE`` with an automatic retry, and the phone gets "end" while the console
  gets ``call.ended``; a single recoverable failure does not end the call;
* an engine error during a turn gets an immediate spoken repeat request with the pending question kept, and failing
  turns in a row end the call instead of looping;
* a short answer said over the last words of the agent's question is the retailer's turn once the agent stops, while
  a backchannel earlier in the line, a word over a statement, an echo of the line's tail, or a superseding barge-in
  is not.
REQ: CS15, E33, E34, E45, E53.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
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
    OutputTransportMessageFrame,
    TranscriptionFrame,
    TTSSpeakFrame,
)
from pipecat.pipeline.pipeline import Pipeline
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
from pipecat.tests.utils import SleepFrame, run_test
from pipecat.transcriptions.language import Language
from pipecat.utils.errors import ErrorCategory

import telecaller.channels.voice_ws as voice_ws
from telecaller.channels.dialogue_processor import (
    ANSWER_HOLD_S,
    ENGINE_FAILURE_FLAG,
    STT_OUTAGE_FLAG,
    TTS_FAILOVER_FLAG,
    TTS_OUTAGE_FLAG,
    DialogueProcessor,
    STTBundle,
    TTSBundle,
    is_question_line,
    is_tail_echo,
)
from telecaller.dialogue.engine import Reply
from telecaller.dialogue.templates import say
from tests.unit.test_live_calls import join, make_app, next_event, place_call, recv
from tests.unit.test_voice_full_call import ScriptedSTT, read_until, receive
from tests.unit.test_voice_resilience import (
    OPENING_PLAYED,
    _FailingTTS,
    _FakeTTS,
    _fast,
    _final,
    _processor,
    _spoken,
)


# ------------------------------------------------------------------------------------------ stand-ins and helpers
class _BrokenVoices(FrameProcessor):
    """Stand-in TTS switcher in which every line fails on the active service (Sarvam first, Gemini after a switch).

    Each ``TTSSpeakFrame`` becomes a connectivity ``ErrorFrame`` attributed to the active service, as Sarvam's socket
    and Gemini's HTTP request would report an unreachable provider; ``ManuallySwitchServiceFrame`` changes the active
    service. Nothing is ever spoken.
    """

    def __init__(self, sarvam: FrameProcessor) -> None:
        """Start with Sarvam active (the processor switches to Gemini with ``ManuallySwitchServiceFrame``).

        Args:
            sarvam: The Sarvam stand-in (identity only).
        """
        super().__init__(name="tts-switcher")
        self.active = sarvam
        self.failed: list[str] = []

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        """Fail each line on the active service, follow manual switches, pass everything else on.

        Args:
            frame: Incoming frame.
            direction: Its direction.
        """
        await super().process_frame(frame, direction)
        if isinstance(frame, ManuallySwitchServiceFrame):
            self.active = frame.service
            return
        if isinstance(frame, TTSSpeakFrame):
            self.failed.append(self.active.name)
            await self.push_error_frame(ErrorFrame(error=f"{self.active.name} unreachable", processor=self.active,
                                                   category=ErrorCategory.CONNECTIVITY))
            return
        await self.push_frame(frame, direction)


class _ScriptedSTT(FrameProcessor):
    """Stand-in STT service driven by test messages addressed to it by name.

    ``{"to": name, "type": "error"}`` reports a connectivity error (as an unreachable provider would),
    ``{"to": name, "type": "lost"}`` makes the service unusable (Pipecat's verdict after a rejected key or after
    reconnection gave up), and ``{"to": name, "type": "say", "text": ...}`` produces a final Hindi transcript.
    """

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        """Act on a message addressed to this service; pass every other frame on.

        Args:
            frame: Incoming frame.
            direction: Its direction.
        """
        await super().process_frame(frame, direction)
        message = frame.message if isinstance(frame, InputTransportMessageFrame) else None
        if isinstance(message, dict) and message.get("to") == self.name:
            if message["type"] == "error":
                await self.push_error(f"{self.name} unreachable", category=ErrorCategory.CONNECTIVITY)
            elif message["type"] == "lost":
                await self.set_usable(False)
            elif message["type"] == "say":
                await self.push_frame(TranscriptionFrame(message["text"], "retailer", "2026-12-09T10:00:00",
                                                         Language.HI_IN, result={"language_confidence": 0.95},
                                                         finalized=True))
            return
        await self.push_frame(frame, direction)


def _to(name: str, kind: str, text: str = "") -> InputTransportMessageFrame:
    """A test message for a scripted STT service.

    Args:
        name: The service's name.
        kind: ``error`` | ``lost`` | ``say``.
        text: Transcript text for ``say``.

    Returns:
        The frame.
    """
    return InputTransportMessageFrame(message={"to": name, "type": kind, "text": text})


def _end_messages(down: list[Frame]) -> list[dict[str, Any]]:
    """The queued end messages sent to the phone.

    Args:
        down: Downstream frames.

    Returns:
        Their payloads.
    """
    return [f.message for f in down if isinstance(f, OutputTransportMessageFrame) and f.message.get("type") == "end"]


def _assert_system_failure(repo: Any, proc: DialogueProcessor, flag: str) -> None:
    """The call was closed as a system failure: outcome, escalation, human callback, review flag, no auto retry.

    Args:
        repo: Test repository.
        proc: The call's processor.
        flag: The review flag naming the failure.
    """
    sess = proc.session
    assert sess is not None and sess.ended and sess.outcome == "SYSTEM_FAILURE"
    escalations = repo.records("Escalation", call_id=sess.call_id)
    assert [e["reason"] for e in escalations] == ["system_failure"]
    tasks = repo.records("CallbackTask", retailer_id=sess.retailer_id)
    assert [(t["reason"], t["owner"]) for t in tasks] == [("system_failure", "human")]  # no "no_response" retry
    log = repo.records("CallLog", call_id=sess.call_id)
    assert len(log) == 1 and log[0]["outcome"] == "SYSTEM_FAILURE" and flag in log[0]["review_flags"]
    assert proc.end_reason == "error"
    assert proc.summary("error")["outcome"] == "SYSTEM_FAILURE"


# ------------------------------------------------------------------------------------------ E45 total TTS outage
def test_E45_without_a_backup_a_voice_that_never_speaks_ends_the_call_as_a_system_failure(repo: Any,
                                                                                         settings: Any) -> None:
    """No Gemini and the opening never plays: after the give-up wait the call closes, without a silence re-prompt."""
    events: list[dict[str, Any]] = []
    proc = _processor(repo, _fast(settings, tts_timeout_s=0.1, no_response_s=0.2), events)
    down, _ = asyncio.run(run_test(proc, frames_to_send=[ClientConnectedFrame(), SleepFrame(sleep=1.2)]))
    assert len(_spoken(down)) == 1  # the opening only: no "hello, can you hear me?" into a dead line
    assert proc.session.silence_count == 0
    _assert_system_failure(repo, proc, TTS_OUTAGE_FLAG)
    assert proc.end_requested.is_set()  # the runner tells the phone ("end") and the console (call.ended)
    ended = proc.ended_event("error")
    assert ended is not None and ended["summary"]["outcome"] == "SYSTEM_FAILURE"
    assert proc.end_message("error") == {"type": "end", "reason": "error", "summary": proc.summary("error")}


def test_E45_sarvam_and_gemini_both_silent_end_the_call_as_a_system_failure(repo: Any, settings: Any) -> None:
    """Sarvam sends no audio, Gemini takes over and says the line again, and sends none either: system failure."""
    events: list[dict[str, Any]] = []
    tts = TTSBundle(processor=_FakeTTS(name="tts-switcher"), sarvam=_FakeTTS(name="sarvam-tts"),
                    gemini=_FakeTTS(name="gemini-tts"))
    proc = _processor(repo, _fast(settings, tts_timeout_s=0.2, no_response_s=0.2), events, tts=tts)
    down, _ = asyncio.run(run_test(proc, frames_to_send=[ClientConnectedFrame(), SleepFrame(sleep=2.0)]))
    spoken = _spoken(down)
    assert len(spoken) == 2 and spoken[0] == spoken[1]  # the opening, then the same line from the backup voice
    assert any(isinstance(f, ManuallySwitchServiceFrame) and f.service is tts.gemini for f in down)
    _assert_system_failure(repo, proc, TTS_OUTAGE_FLAG)
    assert TTS_FAILOVER_FLAG in repo.records("CallLog", call_id="call-res-1")[0]["review_flags"]
    assert proc.session.silence_count == 0


def test_E45_gemini_error_after_the_failover_ends_the_call_without_waiting(repo: Any, settings: Any) -> None:
    """Both providers report errors for the line: the call closes at once, long before any TTS timeout."""
    events: list[dict[str, Any]] = []
    sarvam, gemini = _FakeTTS(name="sarvam-tts"), _FakeTTS(name="gemini-tts")
    broken = _BrokenVoices(sarvam)
    proc = _processor(repo, _fast(settings, tts_timeout_s=30.0), events,
                      tts=TTSBundle(processor=broken, sarvam=sarvam, gemini=gemini))
    asyncio.run(run_test(Pipeline([proc, broken]), frames_to_send=[ClientConnectedFrame(), SleepFrame(sleep=0.8)]))
    assert broken.failed == ["sarvam-tts", "gemini-tts"]  # one try each: failover, then the backup failed too
    _assert_system_failure(repo, proc, TTS_OUTAGE_FLAG)
    assert proc.end_requested.is_set()


def test_E45_one_sarvam_error_with_a_backup_ready_is_a_failover_not_an_end(repo: Any, settings: Any) -> None:
    """A single recoverable failure keeps the call: Sarvam's error moves the line to Gemini, which is heard."""
    events: list[dict[str, Any]] = []
    failing = _FailingTTS()
    proc = _processor(repo, _fast(settings, tts_timeout_s=30.0), events,
                      tts=TTSBundle(processor=_FakeTTS(name="tts-switcher"), sarvam=failing,
                                    gemini=_FakeTTS(name="gemini-tts")))
    frames = [ClientConnectedFrame(), SleepFrame(sleep=0.8), BotStartedSpeakingFrame(), BotStoppedSpeakingFrame(),
              SleepFrame(sleep=0.2)]
    down, _ = asyncio.run(run_test(Pipeline([proc, failing]), frames_to_send=frames))
    assert len(_spoken(down)) == 1  # the first copy was swallowed by the failing service; Gemini's repeat got through
    sess = proc.session
    assert sess is not None and not sess.ended and sess.outcome is None
    assert repo.records("Escalation", call_id="call-res-1") == []
    assert not proc.end_requested.is_set() and proc.end_reason is None


def test_E45_a_voice_that_worked_gets_one_more_line_before_the_call_fails(repo: Any, settings: Any) -> None:
    """A voice heard earlier gets one more line: the reply and the re-prompt both lost, then a system failure.

    The opening was heard; the reply never plays, one re-prompt is tried, and when it is lost too (two lines in a row
    with no audio) the call closes as a system failure, never as ``NO_RESPONSE``.
    """
    events: list[dict[str, Any]] = []
    # Give-up wait 3 x 0.4 s: long enough for the opening's audio (simulated at 0.8 s) to start in time.
    proc = _processor(repo, _fast(settings, tts_timeout_s=0.4, no_response_s=0.2), events)
    frames = [*OPENING_PLAYED, _final("हाँ जी, बोल रहा हूँ"), SleepFrame(sleep=4.0)]
    down, _ = asyncio.run(run_test(proc, frames_to_send=frames))
    assert len(_spoken(down)) == 3  # the opening (heard), the reply (lost), one re-prompt (lost)
    assert proc.session.silence_count == 1
    _assert_system_failure(repo, proc, TTS_OUTAGE_FLAG)


# ------------------------------------------------------------------------------------------ E45 total STT outage
def test_E45_losing_the_only_stt_ends_the_call_with_one_closing_line(repo: Any, settings: Any) -> None:
    """Sarvam STT can no longer work and there is no backup: one closing line, then a graceful end.

    The agent is still audible, so it says why the call ends; the phone gets the end message after the line.
    """
    events: list[dict[str, Any]] = []
    stt = _ScriptedSTT(name="sarvam-stt")
    proc = _processor(repo, settings, events)
    proc.watch_stt(STTBundle(processor=stt, sarvam=stt))
    frames = [*OPENING_PLAYED, _to("sarvam-stt", "lost"), SleepFrame(sleep=0.5)]
    down, _ = asyncio.run(run_test(Pipeline([stt, proc]), frames_to_send=frames))
    sess = proc.session
    closing = say(sess.language, "low_understanding", gender=sess.gender, agent=sess.agent_name)
    assert _spoken(down)[-1] == closing
    _assert_system_failure(repo, proc, STT_OUTAGE_FLAG)
    end = _end_messages(down)
    assert len(end) == 1 and end[0]["reason"] == "error" and end[0]["summary"]["outcome"] == "SYSTEM_FAILURE"
    names = [type(f).__name__ for f in down]
    assert names.index("OutputTransportMessageFrame") > max(i for i, n in enumerate(names) if n == "TTSSpeakFrame")
    assert any(isinstance(f, EndWorkerFrame) and f.reason == "error" for f in down)


def test_E45_backup_stt_failing_twice_in_a_row_ends_the_call(repo: Any, settings: Any) -> None:
    """The backup STT is the last one left: two errors in a row are an outage, errors with a transcript between not.

    Call 1: an error, a transcript (the STT works), an error: the call goes on. Call 2: two errors in a row: it ends.
    """
    events: list[dict[str, Any]] = []
    sarvam, backup = _ScriptedSTT(name="sarvam-stt"), _ScriptedSTT(name="gemini-stt")
    proc = _processor(repo, settings, events)
    proc.watch_stt(STTBundle(processor=sarvam, sarvam=sarvam, backup=backup))
    frames = [*OPENING_PLAYED, _to("gemini-stt", "error"), SleepFrame(sleep=0.1),
              _to("gemini-stt", "say", "हाँ जी, बोल रहा हूँ"), SleepFrame(sleep=0.6), BotStartedSpeakingFrame(),
              BotStoppedSpeakingFrame(), _to("gemini-stt", "error"), SleepFrame(sleep=0.3)]
    down, _ = asyncio.run(run_test(Pipeline([sarvam, backup, proc]), frames_to_send=frames))
    assert proc.session is not None and not proc.session.ended  # errors with a transcript between: no outage
    frames_2 = [*OPENING_PLAYED, _to("gemini-stt", "error"), SleepFrame(sleep=0.1), _to("gemini-stt", "error"),
                SleepFrame(sleep=0.5)]
    sarvam_2, backup_2 = _ScriptedSTT(name="sarvam-stt"), _ScriptedSTT(name="gemini-stt")
    proc_2 = DialogueProcessor(proc.engine, settings, retailer_id="R059", call_id="call-res-2", voice="sanchita",
                               tts=TTSBundle(processor=_FakeTTS(), sarvam=_FakeTTS()), client_messages=True)
    proc_2.watch_stt(STTBundle(processor=sarvam_2, sarvam=sarvam_2, backup=backup_2))
    asyncio.run(run_test(Pipeline([sarvam_2, backup_2, proc_2]), frames_to_send=frames_2))
    assert proc_2.session is not None and proc_2.session.outcome == "SYSTEM_FAILURE"
    assert STT_OUTAGE_FLAG in repo.records("CallLog", call_id="call-res-2")[0]["review_flags"]


def test_E45_stt_lost_before_the_call_opened_ends_it_without_an_opening(repo: Any, settings: Any) -> None:
    """The STT is gone before the engine opened the call: nothing is said, the call is closed as a system failure."""
    events: list[dict[str, Any]] = []
    stt = _ScriptedSTT(name="sarvam-stt")
    proc = _processor(repo, settings, events)
    proc.watch_stt(STTBundle(processor=stt, sarvam=stt))
    frames = [_to("sarvam-stt", "lost"), SleepFrame(sleep=0.1), ClientConnectedFrame(), SleepFrame(sleep=0.8)]
    down, _ = asyncio.run(run_test(Pipeline([stt, proc]), frames_to_send=frames))
    assert _spoken(down) == []
    _assert_system_failure(repo, proc, STT_OUTAGE_FLAG)
    assert proc.end_requested.is_set()


# ------------------------------------------------------------------------------------------ E53 engine errors
def _flaky(engine: Any, failures: int) -> list[str]:
    """Make the engine's ``handle`` raise for its first ``failures`` calls, then behave normally.

    The fault is raised before the engine sees the turn, as an unexpected bug would surface. Each call records the
    phase and pending question it found (as text, a snapshot), so a test can show a failed turn left them unchanged.

    Args:
        engine: The call's dialogue engine (patched on the instance only).
        failures: How many turns fail.

    Returns:
        ``"<phase> <pending question>"`` as found by each call, in order.
    """
    original, seen = engine.handle, []

    def handle(*args: Any, **kwargs: Any) -> Any:
        """Record the session's state, raise for the first ``failures`` calls, then run the real turn.

        Args:
            *args: The turn's arguments (the session first).
            **kwargs: The turn's keyword arguments.

        Returns:
            The engine's reply.

        Raises:
            RuntimeError: While failures remain.
        """
        sess = args[0]
        seen.append(f"{sess.phase} {sess.pending!r}")
        if len(seen) <= failures:
            raise RuntimeError("engine fault (test)")
        return original(*args, **kwargs)

    engine.handle = handle
    return seen


def test_E53_engine_error_gets_an_immediate_repeat_request_and_keeps_the_pending_question(repo: Any,
                                                                                          settings: Any) -> None:
    """The identity answer hits an engine error: "please say it again" at once, and the identity question stands.

    The no-response timer keeps its default (7 s), so a repeat line within the test's second can only come from the
    failure path; the repeated answer is then read against the still-pending identity question.
    """
    events: list[dict[str, Any]] = []
    proc = _processor(repo, settings, events)
    seen = _flaky(proc.engine, failures=1)
    frames = [*OPENING_PLAYED, _final("हाँ जी, बोल रहा हूँ"), SleepFrame(sleep=0.4), BotStartedSpeakingFrame(),
              BotStoppedSpeakingFrame(), _final("हाँ जी, बोल रहा हूँ"), SleepFrame(sleep=0.6)]
    down, _ = asyncio.run(run_test(proc, frames_to_send=frames))
    sess = proc.session
    assert sess is not None and len(seen) == 2
    assert seen[1] == seen[0] and seen[0].startswith("OPENING")  # the retry met the same phase and pending question
    spoken = _spoken(down)
    assert len(spoken) == 3 and spoken[1] == say(sess.language, "repeat", gender=sess.gender, agent=sess.agent_name)
    assert sess.silence_count == 0
    captions = [e["text"] for e in events if e["type"] == "call.caption" and e["speaker"] == "agent" and e["final"]]
    assert spoken[1] in captions  # the console sees the repeat request too
    assert sess.phase != "OPENING" and not sess.ended  # through the real engine: the repeated answer verified the shop


def test_E53_engine_failing_turn_after_turn_ends_the_call_as_a_system_failure(repo: Any, settings: Any) -> None:
    """Every turn fails: two repeat requests, then one closing line and a system failure instead of a loop."""
    events: list[dict[str, Any]] = []
    proc = _processor(repo, settings, events)
    _flaky(proc.engine, failures=99)
    answer = "हाँ जी, बोल रहा हूँ"
    played = [SleepFrame(sleep=0.3), BotStartedSpeakingFrame(), BotStoppedSpeakingFrame()]
    frames = [*OPENING_PLAYED, _final(answer), *played, _final(answer), *played, _final(answer), SleepFrame(sleep=0.6)]
    down, _ = asyncio.run(run_test(proc, frames_to_send=frames))
    sess = proc.session
    repeat = say(sess.language, "repeat", gender=sess.gender, agent=sess.agent_name)
    closing = say(sess.language, "low_understanding", gender=sess.gender, agent=sess.agent_name)
    assert _spoken(down)[1:] == [repeat, repeat, closing]
    _assert_system_failure(repo, proc, ENGINE_FAILURE_FLAG)
    end = _end_messages(down)
    assert len(end) == 1 and end[0]["reason"] == "error"


# ------------------------------------------------------------------------------------------ E33/E34 quick answers
#: The agent's question after every stand-in turn, and a statement for the control case.
QUESTION = "Livon serum 50 ml ke 10 piece, order confirm kar doon?"
STATEMENT = "Theek hai, Livon serum 50 ml ke 10 piece note kar liye."
#: The retailer's identity answer: a full sentence, so it is a turn at once (nothing to hold).
FIRST_ANSWER = "हाँ जी, बोल रहा हूँ"


def _listening(engine: Any, line: str) -> list[str]:
    """Replace the engine's turn with a stand-in that records each transcript and always answers with ``line``.

    The processor decides which transcripts become turns and when; the dialogue rules behind a turn are not under test
    here, so the stand-in keeps these tests independent of the engine's wording.

    Args:
        engine: The call's dialogue engine (patched on this instance only).
        line: The agent's line after every turn (a question or a statement).

    Returns:
        The transcripts the engine received, in order.
    """
    heard: list[str] = []

    def handle(sess: Any, text: str, language: str | None = None, confidence: float | None = None) -> Reply:
        """Record the turn and answer with the fixed line.

        Args:
            sess: The call.
            text: The retailer's transcript.
            language: The STT's language (unused).
            confidence: The STT's language confidence (unused).

        Returns:
            The fixed line, in the call's phase and language.
        """
        heard.append(text)
        return Reply(line, sess.phase, sess.language, moves=["acknowledge"])

    engine.handle = handle
    return heard


def _reply_playing() -> list[Frame]:
    """The opening was heard, the retailer answered, and the agent's reply has been playing for 0.2 s.

    Returns:
        Fresh frames for one test.
    """
    return [*OPENING_PLAYED, _final(FIRST_ANSWER), SleepFrame(sleep=0.4), BotStartedSpeakingFrame(),
            SleepFrame(sleep=0.2)]


def test_E34_quick_yes_over_the_end_of_a_question_is_taken_when_the_agent_stops(repo: Any, settings: Any) -> None:
    """"हाँ" said over the last words of "... confirm kar doon?" is the retailer's turn as soon as the agent stops.

    It used to be dropped as a backchannel, leaving both sides waiting for the no-response timer (7 s by default,
    never reached here). It is held, not a barge-in: the question is allowed to finish.
    """
    proc = _processor(repo, settings, [])
    heard = _listening(proc.engine, QUESTION)
    frames = [*_reply_playing(), _final("हाँ"), SleepFrame(sleep=0.3), BotStoppedSpeakingFrame(), SleepFrame(sleep=0.4)]
    down, _ = asyncio.run(run_test(proc, frames_to_send=frames))
    assert heard == [FIRST_ANSWER, "हाँ"]
    assert _spoken(down)[1:] == [QUESTION, QUESTION]  # the answer got its reply at once, not "hello?" after 7 s
    assert proc.session.silence_count == 0
    assert not any(isinstance(f, InterruptionFrame) for f in down)


def test_E34_backchannel_earlier_in_a_question_is_still_ignored(repo: Any, settings: Any) -> None:
    """"हाँ" while the agent speaks on for longer than the hold (mid-question) stays a backchannel: no turn."""
    proc = _processor(repo, settings, [])
    heard = _listening(proc.engine, QUESTION)
    frames = [*_reply_playing(), _final("हाँ"), SleepFrame(sleep=ANSWER_HOLD_S + 0.8), BotStoppedSpeakingFrame(),
              SleepFrame(sleep=0.4)]
    down, _ = asyncio.run(run_test(proc, frames_to_send=frames))
    assert heard == [FIRST_ANSWER]
    assert _spoken(down)[1:] == [QUESTION]


def test_E34_short_word_over_the_end_of_a_statement_is_not_an_answer(repo: Any, settings: Any) -> None:
    """The agent's line asks nothing, so "हाँ" over its end is an acknowledgement and never becomes a turn."""
    proc = _processor(repo, settings, [])
    heard = _listening(proc.engine, STATEMENT)
    frames = [*_reply_playing(), _final("हाँ"), SleepFrame(sleep=0.3), BotStoppedSpeakingFrame(), SleepFrame(sleep=0.4)]
    asyncio.run(run_test(proc, frames_to_send=frames))
    assert heard == [FIRST_ANSWER]


def test_E33_echo_of_the_question_tail_is_never_taken_as_an_answer(repo: Any, settings: Any) -> None:
    """"confirm" heard as the agent ends "... confirm?" is its own last word leaking back, never a confirmation."""
    proc = _processor(repo, settings, [])
    heard = _listening(proc.engine, "Livon serum 50 ml ke 10 piece, confirm?")
    frames = [*_reply_playing(), _final("confirm"), SleepFrame(sleep=0.3), BotStoppedSpeakingFrame(),
              SleepFrame(sleep=0.4)]
    asyncio.run(run_test(proc, frames_to_send=frames))
    assert heard == [FIRST_ANSWER]


def test_E33_barge_in_supersedes_a_held_answer(repo: Any, settings: Any) -> None:
    """A held "हाँ" then "नहीं रुकिए, पंद्रह पीस कर दीजिए": the agent is cut off and only the correction is a turn."""
    proc = _processor(repo, settings, [])
    heard = _listening(proc.engine, QUESTION)
    correction = "नहीं रुकिए, पंद्रह पीस कर दीजिए"
    frames = [*_reply_playing(), _final("हाँ"), SleepFrame(sleep=0.2), _final(correction), SleepFrame(sleep=0.4),
              BotStoppedSpeakingFrame(), SleepFrame(sleep=0.4)]
    down, _ = asyncio.run(run_test(proc, frames_to_send=frames))
    assert heard == [FIRST_ANSWER, correction]
    assert any(isinstance(f, InterruptionFrame) for f in down)


def test_E34_answer_split_at_a_comma_is_joined_into_one_turn(repo: Any, settings: Any) -> None:
    """Sarvam can split "हाँ जी, बोलिए" at the comma: both parts heard over the question's end make one turn."""
    proc = _processor(repo, settings, [])
    heard = _listening(proc.engine, QUESTION)
    frames = [*_reply_playing(), _final("हाँ जी,"), SleepFrame(sleep=0.2), _final("बोलिए।"), SleepFrame(sleep=0.2),
              BotStoppedSpeakingFrame(), SleepFrame(sleep=0.4)]
    asyncio.run(run_test(proc, frames_to_send=frames))
    assert heard == [FIRST_ANSWER, "हाँ जी, बोलिए।"]


def test_E34_quick_yes_just_after_the_question_ends_is_a_turn(repo: Any, settings: Any) -> None:
    """The grace window after the question: a "हाँ" whose transcript lands just after the agent stopped is a turn."""
    proc = _processor(repo, settings, [])
    heard = _listening(proc.engine, QUESTION)
    frames = [*_reply_playing(), BotStoppedSpeakingFrame(), SleepFrame(sleep=0.1), _final("हाँ"), SleepFrame(sleep=0.4)]
    asyncio.run(run_test(proc, frames_to_send=frames))
    assert heard == [FIRST_ANSWER, "हाँ"]


def test_E34_quick_haan_ji_over_the_identity_question_is_the_answer(repo: Any, settings: Any) -> None:
    """The opening ends with the identity question: "हाँ जी" over its last words reaches the engine once it ends."""
    proc = _processor(repo, settings, [])
    heard = _listening(proc.engine, QUESTION)
    frames = [ClientConnectedFrame(), SleepFrame(sleep=0.8), BotStartedSpeakingFrame(), SleepFrame(sleep=0.2),
              _final("हाँ जी"), SleepFrame(sleep=0.3), BotStoppedSpeakingFrame(), SleepFrame(sleep=0.4)]
    down, _ = asyncio.run(run_test(proc, frames_to_send=frames))
    assert is_question_line(_spoken(down)[0])  # the opening's last sentence asks who is speaking
    assert heard == ["हाँ जी"]


def test_CS15_haan_ji_during_the_disclosure_is_not_an_identity_answer(repo: Any, settings: Any) -> None:
    """"हाँ जी" while the opening plays on for longer than the hold (the AI disclosure) is ignored, as before."""
    proc = _processor(repo, settings, [])
    heard = _listening(proc.engine, QUESTION)
    frames = [ClientConnectedFrame(), SleepFrame(sleep=0.8), BotStartedSpeakingFrame(), SleepFrame(sleep=0.2),
              _final("हाँ जी"), SleepFrame(sleep=ANSWER_HOLD_S + 0.8), BotStoppedSpeakingFrame(),
              SleepFrame(sleep=0.4)]
    asyncio.run(run_test(proc, frames_to_send=frames))
    assert heard == []
    assert proc.session.phase == "OPENING"  # identity is still unverified


@pytest.mark.parametrize(("line", "question"), [
    ("Kya main Sharma Traders, Jaipur se baat kar rahi hoon?", True),
    ('Order confirm kar doon?"', True),  # a closing quote after the question mark
    ("இது சரியா？", True),  # full-width question mark
    ("ठीक है, दस पीस, सही है ना", True),  # Hindi question tag
    ("I will note ten pieces, okay", True),  # English question tag
    ("ठीक है, दस पीस नोट कर लिए।", False),
    ("", False),
])
def test_E34_question_lines_are_recognised(line: str, question: bool) -> None:
    """Lines ending in a question mark (any script) or a question tag are questions; statements are not.

    Args:
        line: The agent's line.
        question: Whether it asks the retailer something.
    """
    assert is_question_line(line) is question


def test_E33_tail_echo_is_only_the_lines_last_words() -> None:
    """A short transcript made only of the line's last words is its echo; an answer word or an early word is not."""
    line = "Livon serum 50 ml ke 10 piece, confirm?"
    assert is_tail_echo("confirm", line) and is_tail_echo("10 piece confirm", line)
    assert not is_tail_echo("हाँ", line) and not is_tail_echo("haan confirm", line)
    assert not is_tail_echo("Livon", line)  # the line's first word is not its tail
    assert not is_tail_echo("", line)


# ------------------------------------------------------------------------------------------ E45 through the real runner
class _DeadTTS(FrameProcessor):
    """Stand-in for an unreachable Sarvam TTS: it accepts every line and never produces a sound."""

    def __init__(self) -> None:
        """Start with no line received."""
        super().__init__(name="sarvam-tts")
        self.lines: list[str] = []

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        """Swallow each line; pass every other frame on, so the pipeline starts and stops as usual.

        Args:
            frame: Incoming frame.
            direction: Its direction.
        """
        await super().process_frame(frame, direction)
        if isinstance(frame, TTSSpeakFrame):
            self.lines.append(frame.text)
            return
        await self.push_frame(frame, direction)


@pytest.fixture()
def silent_line(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    """The hosted app with the real voice runner, a TTS that never speaks, no Gemini backup and a short TTS timeout.

    Args:
        tmp_path: Temporary directory.
        monkeypatch: pytest monkeypatch.

    Yields:
        ``(client, tts, repo)``.
    """
    monkeypatch.setenv("SARVAM_API_KEY", "offline-test")  # required by the runner; never sent anywhere here
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    tts = _DeadTTS()

    def fake_tts(settings: Any, voice_id: Any, *, sarvam_key: str, gemini_key: Any = None,
                 sample_rate: int | None = None) -> TTSBundle:
        """The dead TTS in place of Sarvam, with no backup.

        Returns:
            The bundle.
        """
        return TTSBundle(processor=tts, sarvam=tts)

    def fake_stt(settings: Any, sarvam_key: str, *, silence_ms: int, gemini_key: Any = None) -> STTBundle:
        """A scripted STT in place of Sarvam (the retailer never gets to answer here).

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
        "speech_failover": hub.settings.speech_failover.model_copy(update={"tts_timeout_s": 0.3})})
    with TestClient(app) as client:
        yield client, tts, repo
    repo.close()


def test_E45_real_runner_a_call_nobody_can_hear_ends_as_a_system_failure(silent_line: Any) -> None:
    """The real voice runner with a TTS that never speaks: the phone gets "end", the console a SYSTEM_FAILURE.

    Such a call used to send no audio for half a minute and be recorded as "no response" with an automatic retry; now
    it ends once the opening is given up (3 x the 0.3 s TTS timeout here), with a person owning the callback.
    """
    client, tts, repo = silent_line
    with client.websocket_connect("/ws/console") as console, join(client) as device:
        recv(console)
        call_id = place_call(client, recv(device)["device_id"]).json()["call_id"]
        token = next_event(device, "ring")["token"]
        with client.websocket_connect(f"/ws/voice/{call_id}?token={token}") as voice:
            assert receive(voice, 5.0)["type"] == "hello"
            seen: list[Any] = []
            end = read_until(voice, lambda m: isinstance(m, dict) and m.get("type") == "end", timeout=8.0, seen=seen)
            assert end["reason"] == "error" and end["summary"]["outcome"] == "SYSTEM_FAILURE"
            assert not [m for m in seen if isinstance(m, bytes)]  # not one byte of audio reached the phone
        ended = next_event(console, "call.ended")
        assert ended["call_id"] == call_id and ended["reason"] == "error"
        assert ended["summary"]["outcome"] == "SYSTEM_FAILURE"
    assert len(tts.lines) == 1  # the opening only: no silence re-prompts into a dead line
    log = repo.records("CallLog", call_id=call_id)
    assert len(log) == 1 and log[0]["outcome"] == "SYSTEM_FAILURE" and TTS_OUTAGE_FLAG in log[0]["review_flags"]
    assert [e["reason"] for e in repo.records("Escalation", call_id=call_id)] == ["system_failure"]
    tasks = repo.records("CallbackTask", retailer_id="R059")
    assert [(t["reason"], t["owner"]) for t in tasks] == [("system_failure", "human")]
