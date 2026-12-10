"""Offline tests of early barge-in on partial transcripts (E33, E34) and of the silence timer during speech (E31).

The barge-in gate for partial transcripts (``should_barge_in_early``) is tested as a pure function with the kinds of
text Sarvam's partials carry: romanised or Devanagari words, fragments still being decoded ("S", "Par"), and English
translations ("Wait", "No, actually", "Yes, please tell me" for "हाँ जी, बोलिए"). The processor tests run the dialogue
processor in Pipecat's test runner with a stand-in engine turn and synthetic frames, so nothing touches the network.
REQ: E31, E33, E34, D08.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from pipecat.frames.frames import (
    BotStartedSpeakingFrame,
    ClientConnectedFrame,
    Frame,
    InterimTranscriptionFrame,
    InterruptionFrame,
    ProposedUserStartedSpeakingFrame,
    ProposedUserStoppedSpeakingFrame,
    VADUserStartedSpeakingFrame,
)
from pipecat.processors.frame_processor import FrameProcessor
from pipecat.tests.utils import SleepFrame, run_test
from pipecat.transcriptions.language import Language

from telecaller.channels.dialogue_processor import (
    INTERIM_LONG_SPEECH_S,
    build_stt,
    should_barge_in_early,
    stt_stream_type,
)
from tests.unit.test_voice_resilience import OPENING_PLAYED, _fast, _final, _processor, _spoken
from tests.unit.test_voice_robustness import FIRST_ANSWER, QUESTION, _listening, _reply_playing

#: The agent's read-back being spoken while the retailer interrupts it.
READ_BACK = "Saffola Gold 1 litre ke 5 piece, confirm kar doon?"


def _partial(text: str) -> InterimTranscriptionFrame:
    """A partial transcript as Sarvam's realtime STT sends it.

    Args:
        text: The partial text.

    Returns:
        The frame.
    """
    return InterimTranscriptionFrame(text, "retailer", "2026-12-10T10:00:00", Language.HI_IN)


def _interrupted(down: list[Frame]) -> bool:
    """Whether the processor stopped the agent (pushed an interruption downstream).

    Args:
        down: Downstream frames.

    Returns:
        True when an ``InterruptionFrame`` was pushed.
    """
    return any(isinstance(f, InterruptionFrame) for f in down)


def _caption_index(down: list[Frame], text: str) -> int:
    """Position of the retailer caption with ``text`` among the frames sent to the phone.

    Args:
        down: Downstream frames.
        text: The caption text.

    Returns:
        Its index.
    """
    return next(i for i, f in enumerate(down) if isinstance(getattr(f, "message", None), dict)
                and f.message.get("type") == "caption" and f.message.get("text") == text)


# ------------------------------------------------------------------------------------------ the pure gate
@pytest.mark.parametrize("text", ["Wait", "Wait,", "No, actually", "रुको", "nahi", "Rukiye", "hold on", "15",
                                  "नहीं"])
def test_E33_partial_stop_word_or_digit_barges_in_alone(text: str) -> None:
    """A stop word (also as Sarvam's English translation) or a digit the agent did not say interrupts at once."""
    assert should_barge_in_early(text, [QUESTION], speech_s=0.4)


def test_E33_partial_needs_two_content_words_then_one_after_long_speech() -> None:
    """Early in an utterance two content words are needed; after ``INTERIM_LONG_SPEECH_S`` one is enough."""
    assert not should_barge_in_early("Parachute", [QUESTION], speech_s=0.5)
    assert should_barge_in_early("Parachute", [QUESTION], speech_s=INTERIM_LONG_SPEECH_S + 0.1)
    assert should_barge_in_early("Parachute bhi", [QUESTION], speech_s=0.5)
    assert should_barge_in_early("Safola Gold", [QUESTION], speech_s=0.5)


@pytest.mark.parametrize("text", ["Yes", "Yes.", "Yes, please tell me", "Okay, go ahead", "Hmm", "haan ji boliye",
                                  "I'm listening", "Yes sir", "हाँ जी, बोलिए", "theek hai ji", "H"])
def test_E34_translated_backchannel_partials_never_barge_in(text: str) -> None:
    """Backchannels, go-ahead words and their English translations carry no request, however long the speech."""
    assert not should_barge_in_early(text, [QUESTION], speech_s=0.5)
    assert not should_barge_in_early(text, [QUESTION], speech_s=3.0)


def test_E33_partial_words_from_the_agents_own_line_do_not_count() -> None:
    """Words the agent is saying may be its echo: "Safola Gold" or "5" over the read-back wait; a new word does not."""
    assert not should_barge_in_early("Safola Gold", [READ_BACK], speech_s=0.5)  # fuzzy match to "Saffola"
    assert not should_barge_in_early("5", [READ_BACK], speech_s=0.5)
    assert should_barge_in_early("Saffola Gold nahi", [READ_BACK], speech_s=0.5)
    assert should_barge_in_early("Saffola Active chahiye", [READ_BACK], speech_s=0.5)


def test_E33_partial_fragments_are_not_content() -> None:
    """One-letter fragments of a word still being decoded never count; one longer fragment waits for more."""
    assert not should_barge_in_early("S", [QUESTION], speech_s=2.0)
    assert not should_barge_in_early("S N", [QUESTION], speech_s=0.5)
    assert not should_barge_in_early("Par", [QUESTION], speech_s=0.5)


# ------------------------------------------------------------------------------------------ speech-to-text setup
def test_D08_stt_stream_type_defaults_to_fast_with_an_override() -> None:
    """Sarvam's partial cadence: ``fast`` by default, ``STT_STREAM_TYPE=balanced`` to compare, junk falls back."""
    assert stt_stream_type({}) == "fast"
    assert stt_stream_type({"STT_STREAM_TYPE": " Balanced "}) == "balanced"
    assert stt_stream_type({"STT_STREAM_TYPE": "turbo"}) == "fast"


def test_D08_realtime_stt_is_built_with_fast_partials(settings: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """The STT service asks Sarvam for partials every ~0.5 s (built offline: the socket opens only at setup)."""
    monkeypatch.delenv("STT_STREAM_TYPE", raising=False)
    stt = build_stt(settings, "offline-test", silence_ms=450)
    assert stt._settings.stream_type == "fast"


# ------------------------------------------------------------------------------------------ the processor
def test_E33_partial_with_a_request_stops_the_agent_before_the_final(repo: Any, settings: Any) -> None:
    """"Wait, ..." in a partial stops the agent at once; the final transcript then becomes the turn as usual."""
    proc = _processor(repo, settings, [])
    heard = _listening(proc.engine, QUESTION)
    request = "रुको, Parachute 500 ml ke 10 piece bhi"
    frames = [*_reply_playing(), _partial("Wait,"), SleepFrame(sleep=0.2), _final(request), SleepFrame(sleep=0.4)]
    down, _ = asyncio.run(run_test(proc, frames_to_send=frames))
    stops = [i for i, f in enumerate(down) if isinstance(f, InterruptionFrame)]
    assert len(stops) == 1  # one stop, from the partial; the final finds the agent already silent
    assert stops[0] < _caption_index(down, "Wait,")  # stopped while handling the partial, not later
    assert heard == [FIRST_ANSWER, request]


@pytest.mark.parametrize("text", ["Wait,", "Safola Gold", "नहीं"])
def test_E33_short_partial_alone_is_enough_to_stop_the_agent(repo: Any, settings: Any, text: str) -> None:
    """No final needed: a one- or two-word partial carrying a request stops the agent (the final comes later).

    The earlier rule waited for three words, which took Sarvam's second or third burst of partials.
    """
    proc = _processor(repo, settings, [])
    _listening(proc.engine, QUESTION)
    down, _ = asyncio.run(run_test(proc, frames_to_send=[*_reply_playing(), _partial(text), SleepFrame(sleep=0.2)]))
    assert _interrupted(down)


def test_E34_translated_backchannel_partial_never_stops_the_agent(repo: Any, settings: Any) -> None:
    """"Yes, please tell me" (Sarvam's partial for "हाँ जी, बोलिए") leaves the agent speaking."""
    proc = _processor(repo, settings, [])
    heard = _listening(proc.engine, QUESTION)
    frames = [*_reply_playing(), _partial("Yes,"), SleepFrame(sleep=0.1), _partial("Yes, please tell me"),
              SleepFrame(sleep=0.3)]
    down, _ = asyncio.run(run_test(proc, frames_to_send=frames))
    assert not _interrupted(down)
    assert heard == [FIRST_ANSWER]


def test_E33_partial_echo_of_the_agents_words_does_not_stop_it(repo: Any, settings: Any) -> None:
    """Words of the line being spoken ("Livon serum") heard back in a partial do not cut the agent off."""
    proc = _processor(repo, settings, [])
    _listening(proc.engine, QUESTION)
    down, _ = asyncio.run(run_test(proc, frames_to_send=[*_reply_playing(), _partial("Livon serum"),
                                                         SleepFrame(sleep=0.2)]))
    assert not _interrupted(down)


def test_E33_partial_never_interrupts_the_opening(repo: Any, settings: Any) -> None:
    """The opening (with the AI disclosure) is not interruptible: even "Wait, ..." in a partial leaves it playing."""
    proc = _processor(repo, settings, [])
    frames = [ClientConnectedFrame(), SleepFrame(sleep=0.8), BotStartedSpeakingFrame(), SleepFrame(sleep=0.2),
              _partial("Wait, Parachute chahiye"), SleepFrame(sleep=0.2)]
    down, _ = asyncio.run(run_test(proc, frames_to_send=frames))
    assert not _interrupted(down)


def test_E33_one_content_word_barges_in_once_speech_has_gone_on(repo: Any, settings: Any) -> None:
    """One content word right after the retailer starts waits; the same word after 1.2 s of speech interrupts."""
    early = _processor(repo, settings, [])
    _listening(early.engine, QUESTION)
    frames = [*_reply_playing(), VADUserStartedSpeakingFrame(start_secs=0.2), _partial("Parachute"),
              SleepFrame(sleep=0.2)]
    down, _ = asyncio.run(run_test(early, frames_to_send=frames))
    assert not _interrupted(down)
    late = _processor(repo, settings, [])
    _listening(late.engine, QUESTION)
    frames = [*_reply_playing(), VADUserStartedSpeakingFrame(start_secs=0.2),
              SleepFrame(sleep=INTERIM_LONG_SPEECH_S), _partial("Parachute"), SleepFrame(sleep=0.2)]
    down, _ = asyncio.run(run_test(late, frames_to_send=frames))
    assert _interrupted(down)


# ------------------------------------------------------------------------------------------ E31 silence during speech
def test_E31_partials_keep_the_reprompt_away_while_the_local_vad_hears_nothing(repo: Any, settings: Any) -> None:
    """Quiet speech the local VAD misses still produces partials: no "can you hear me?" while the retailer talks.

    The no-response time is 0.3 s here and the retailer talks for 1.2 s before the final arrives.
    """
    events: list[dict[str, Any]] = []
    proc = _processor(repo, _fast(settings, no_response_s=0.3), events)
    talking: list[Frame] = []
    for words in ["Parachute", "Parachute 500", "Parachute 500 ml", "Parachute 500 ml ke", "Parachute 500 ml ke 10",
                  "Parachute 500 ml ke 10 piece"]:
        talking += [_partial(words), SleepFrame(sleep=0.2)]
    frames = [*OPENING_PLAYED, SleepFrame(sleep=0.1), *talking, _final("हाँ जी, बोल रहा हूँ"), SleepFrame(sleep=0.2)]
    asyncio.run(run_test(proc, frames_to_send=frames))
    assert proc.session is not None and proc.session.silence_count == 0
    assert not [e for e in events if e["type"] == "call.turn" and "silence_reprompt" in e["moves"]]


def test_E31_sarvam_speech_start_holds_the_timer_until_its_speech_end(repo: Any, settings: Any) -> None:
    """Sarvam's server VAD alone keeps the re-prompt off until its speech end; then the ladder works again.

    No local VAD frame and no partial: 0.8 s of Sarvam-detected speech gets no re-prompt; after its speech end with
    no turn, one "can you hear me?" follows.
    """
    events: list[dict[str, Any]] = []
    proc = _processor(repo, _fast(settings, no_response_s=0.3), events)
    frames = [*OPENING_PLAYED, SleepFrame(sleep=0.1), ProposedUserStartedSpeakingFrame(), SleepFrame(sleep=0.8)]
    asyncio.run(run_test(proc, frames_to_send=frames))
    assert proc.session is not None and proc.session.silence_count == 0  # 0.8 s of speech > 0.3 s: no re-prompt

    events_after: list[dict[str, Any]] = []
    proc = _processor(repo, _fast(settings, no_response_s=0.3), events_after)
    frames = [*OPENING_PLAYED, SleepFrame(sleep=0.1), ProposedUserStartedSpeakingFrame(), SleepFrame(sleep=0.5),
              ProposedUserStoppedSpeakingFrame(), SleepFrame(sleep=0.45)]
    down, _ = asyncio.run(run_test(proc, frames_to_send=frames))
    assert proc.session is not None and proc.session.silence_count == 1
    assert len(_spoken(down)) == 2  # the opening and one "can you hear me?"


def test_E31_stt_failover_forgets_sarvams_speech_state(repo: Any, settings: Any) -> None:
    """After the switch to the backup STT, Sarvam's speech state is dropped.

    Sarvam's end-of-speech can no longer pass the switcher, so keeping the state would leave the no-response timer
    off for the rest of the call.
    """
    proc = _processor(repo, settings, [])
    proc._stt_speaking = True
    asyncio.run(proc.on_stt_failover(FrameProcessor(name="gemini-stt")))
    assert proc._stt_speaking is False
