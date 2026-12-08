"""The Pipecat side of a voice call: ONE custom processor around the framework-independent dialogue engine.

Every voice channel (the hosted phone call over a WebSocket, ``voice_ws``; the laptop WebRTC call, ``voice_webrtc``)
places this processor between speech-to-text and text-to-speech::

    transport in -> VAD (timing only) -> Sarvam STT -> DialogueProcessor -> TTS (Bulbul v4 Flash | Gemini) -> out

What this module owns:
* starting the call when the client connects (greeting, AI disclosure, recording notice, identity question) and
  turning each final transcript into one engine turn, whose reply is spoken word for word;
* the turn-taking gates the engine never sees: backchannels while the agent speaks (E34), barge-in (E33) and an
  echo guard (the agent's own voice leaking back into the retailer's microphone);
* the voice per language: the Bulbul persona of the chosen preset in the call's language, Gemini TTS for languages
  Sarvam cannot speak (``settings.tts.gemini_tts_languages``, Assamese), and a review flag instead of a crash when
  no Gemini key is configured (E36);
* live events for the Marico console (``call.started``, ``call.caption``, ``call.agent_speaking``, ``call.turn``) and,
  when enabled, caption/state/end messages for the phone; the per-turn log ``outputs/voice/turns.jsonl``.

It must never decide a business outcome (the engine does), change or invent the words it speaks, log secrets, or let
an event-publishing failure end a live call. Decision D02: one processor instead of Pipecat Flows, so the phase
machine, rails and tools stay testable offline in text mode. REQ: FR-02, FR-03, FC-04, S1, E33, E34, E36, M5.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
import unicodedata
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from loguru import logger
from pipecat.frames.frames import (
    BotStartedSpeakingFrame,
    BotStoppedSpeakingFrame,
    ClientConnectedFrame,
    EndWorkerFrame,
    Frame,
    InputTransportMessageFrame,
    InterimTranscriptionFrame,
    InterruptionFrame,
    ManuallySwitchServiceFrame,
    OutputTransportMessageFrame,
    OutputTransportMessageUrgentFrame,
    TranscriptionFrame,
    TTSSpeakFrame,
    TTSUpdateSettingsFrame,
    VADUserStartedSpeakingFrame,
    VADUserStoppedSpeakingFrame,
)
from pipecat.pipeline.service_switcher import ServiceSwitcher, ServiceSwitcherStrategyManual
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
from pipecat.services.sarvam.stt import SarvamRealtimeSTTService
from pipecat.services.sarvam.tts import SarvamTTSService
from pipecat.transcriptions.language import Language
from rapidfuzz import fuzz

from telecaller.config import Settings
from telecaller.dialogue.engine import DialogueEngine, Reply, Session
from telecaller.dialogue.snapshot import call_snapshot, cart_view
from telecaller.dialogue.understanding import ALWAYS_INTERRUPT, BACKCHANNELS, is_backchannel
from telecaller.speech.gemini_tts import GeminiTTSService

#: Async callback receiving one console event (the web backend's bus sink); it must never raise.
EventSink = Callable[[dict[str, Any]], Awaitable[None]]

#: Every brand and product phrase of the catalogue (Sarvam accepts up to 50 keyterms, fixed when the socket connects).
KEYTERMS = ["Marico", "Parachute", "Parachute Advansed", "Saffola", "Saffola Gold", "Saffola Active", "Saffola Oats",
            "Masala Oats", "Saffola Honey", "Peanut Butter", "Livon", "Livon Serum", "Set Wet", "Set Wet Gel",
            "Set Wet Deodorant", "Nihar", "Nihar Naturals", "Hair Cream", "Coconut Oil", "Aloe Vera", "Jasmine"]
#: Only the brand names whose spoken forms Sarvam misheard in the speech spike (Safola, Libon, Nihal) plus the rest.
BRAND_KEYTERMS = ["Marico", "Parachute", "Saffola", "Livon", "Nihar", "Set Wet"]
#: ``STT_KEYTERMS`` environment values -> the hint list sent to Sarvam.
KEYTERM_SETS = {"none": [], "brands": BRAND_KEYTERMS, "full": KEYTERMS}
#: Hint list used when ``STT_KEYTERMS`` is unset.
DEFAULT_KEYTERM_SET = "none"

#: An utterance that starts while the agent speaks, or within this many seconds after its audio stopped, may be the
#: agent's own voice leaking back (the phone keeps ~0.2-0.5 s of audio buffered after the server stops sending).
ECHO_TAIL_S = 1.0
#: Echo needs at least this many words: shorter answers ("haan", "nahi ji") are never dropped as echo.
ECHO_MIN_TOKENS = 3
#: Share of the heard words that must also be in the agent's line, and the minimum fuzzy match (0-100).
ECHO_MIN_OVERLAP = 0.8
ECHO_MIN_SCORE = 85.0
#: Interim captions are forwarded at most this often (the console and phone redraw on every caption).
INTERIM_CAPTION_MIN_S = 0.25
#: An interim transcript barges in only with this many words (a final transcript barges in with any real speech).
INTERIM_BARGE_IN_MIN_TOKENS = 3
#: A turn event waits for the reply's first audio (to report the listener-side latency) at most this long.
TURN_EVENT_MAX_WAIT_S = 4.0
#: Sarvam language used when a call language needs Gemini TTS but no Gemini key exists (same script family).
TTS_FALLBACK_LANGUAGE = {"as-IN": "bn-IN"}


# ------------------------------------------------------------------------------------------------ pure helpers
def to_engine_code(language: Any) -> str | None:
    """Convert a Pipecat language (enum or text) into the engine's code (Sarvam's ``od-IN`` for Odia).

    Args:
        language: ``Language`` enum, string or None.

    Returns:
        A code such as ``"hi-IN"``, or None.
    """
    if language is None:
        return None
    code = getattr(language, "value", str(language))
    return {"or-IN": "od-IN", "or": "od-IN"}.get(code, code)


def to_pipecat_language(code: str) -> Language:
    """Convert an engine code into a Pipecat ``Language`` (Odia is ``or-IN`` there; the Sarvam service maps it back).

    Args:
        code: Engine language code such as ``"ta-IN"`` or ``"od-IN"``.

    Returns:
        The enum member.
    """
    return Language("or-IN" if code == "od-IN" else code)


def language_confidence(result: Any) -> float | None:
    """Read Sarvam's language-identification confidence from the raw STT payload, if present.

    Args:
        result: ``TranscriptionFrame.result`` (a dict for Sarvam realtime STT).

    Returns:
        Confidence in [0, 1], or None when the payload carries none.
    """
    for key in ("language_confidence", "language_probability"):
        val = result.get(key) if isinstance(result, dict) else getattr(result, key, None)
        if val is None and isinstance(result, dict) and isinstance(result.get("data"), dict):
            val = result["data"].get(key)
        if isinstance(val, int | float) and not isinstance(val, bool):
            return float(val)
    return None


def normalise_for_echo(text: str) -> str:
    """Normalise text for echo comparison: NFC, lower case, letters/marks/digits only, single spaces.

    Decision: keep Unicode letters, combining marks and digits (categories L, M, N) over an ASCII regex, because
    Indic scripts carry vowel signs as combining marks; dropping them would make unrelated Hindi words look equal.

    Args:
        text: A transcript or an agent line.

    Returns:
        The normalised text ("" for blank input).
    """
    t = unicodedata.normalize("NFC", text or "").lower()
    kept = "".join(ch if unicodedata.category(ch)[0] in "LMN" else " " for ch in t)
    return " ".join(kept.split())


def is_probable_echo(transcript: str, agent_text: str, *, min_tokens: int = ECHO_MIN_TOKENS,
                     min_overlap: float = ECHO_MIN_OVERLAP, min_score: float = ECHO_MIN_SCORE) -> bool:
    """Decide whether a transcript is most likely the agent's own line heard back through the retailer's microphone.

    The channel calls this only for utterances that began while the agent was speaking or within ``ECHO_TAIL_S``
    after it stopped. Decision: word overlap AND a RapidFuzz partial match over either test alone, because a retailer
    who repeats a quantity ("haan, 12 piece") shares a few words with the read-back, while a leaked echo repeats a
    stretch of the line almost verbatim; short utterances are never echo, so a quick "haan" always counts.

    Args:
        transcript: What the STT heard.
        agent_text: A line the agent spoke (or is speaking).
        min_tokens: Minimum words in the transcript before it can be called echo.
        min_overlap: Minimum share of the transcript's words that also occur in the agent's line.
        min_score: Minimum ``fuzz.partial_ratio`` (0-100) between the two normalised texts.

    Returns:
        True when the transcript should be ignored as echo. REQ: E33 (no false barge-in from the agent's voice).
    """
    heard, said = normalise_for_echo(transcript), normalise_for_echo(agent_text)
    if not heard or not said:
        return False
    words = heard.split()
    if len(words) < min_tokens or len(heard) > len(said) + 10:
        return False  # too short to judge, or longer than the line: the retailer said something of their own
    said_words = set(said.split())
    overlap = sum(w in said_words for w in words) / len(words)
    return overlap >= min_overlap and fuzz.partial_ratio(heard, said) >= min_score


def should_barge_in(text: str) -> bool:
    """The barge-in gate (decision D08): does speech heard while the agent talks deserve to cut it off?

    Rules: an always-interrupt word ("nahi", "ruko", "galat", "stop", ...) or a digit interrupts even alone; otherwise
    at least two words that are not backchannels ("haan", "ji", "achha", ...) are needed. Everything else ("boliye",
    "hmm", "haan ji") is let through without stopping the agent and without becoming a turn.

    Args:
        text: A transcript heard while the agent was speaking.

    Returns:
        True to interrupt the agent and handle the transcript as a turn. REQ: E33, E34.
    """
    words = [w for w in normalise_for_echo(text).split() if w]
    if any(w in ALWAYS_INTERRUPT or w.isdigit() for w in words):
        return True
    return sum(w not in BACKCHANNELS for w in words) >= 2


@dataclass(frozen=True)
class TTSPlan:
    """Which TTS service speaks the call's current language, with which voice, and any review flag to record."""

    service: Literal["sarvam", "gemini"]
    voice: str
    language: str
    review_flag: str | None = None


def plan_tts(settings: Settings, voice_id: str | None, language: str, *, gemini_available: bool) -> TTSPlan:
    """Choose the TTS service, persona and spoken language for one call language.

    Rules: languages in ``tts.gemini_tts_languages`` (Assamese: Sarvam's ``as-IN`` is beta-gated) use Gemini TTS with
    the preset's Gemini voice; without a Gemini key they fall back to Sarvam in the closest supported language
    (``bn-IN`` for Assamese, same script family) and raise a review flag (E36); every other language uses the
    preset's Bulbul persona (with any per-language override).

    Args:
        settings: Project settings.
        voice_id: Voice preset id (unknown ids fall back to the default preset).
        language: The engine's language code.
        gemini_available: Whether a Gemini TTS service exists in this pipeline.

    Returns:
        The plan.
    """
    tts = settings.tts
    if language in tts.gemini_tts_languages:
        if gemini_available:
            return TTSPlan("gemini", tts.preset(voice_id).gemini_voice, language)
        # Decision: speak a close Sarvam language and flag the call for review over failing the turn, because a
        # silent agent loses the call while an accented line still carries the order (E36 asks for a review flag).
        fallback = TTS_FALLBACK_LANGUAGE.get(language, "hi-IN")
        return TTSPlan("sarvam", tts.speaker_for(voice_id, fallback), fallback,
                       review_flag=f"tts_fallback:{language}->{fallback}")
    return TTSPlan("sarvam", tts.speaker_for(voice_id, language), language)


def call_summary(sess: Session | None, *, call_id: str, reason: str, duration_s: float) -> dict[str, Any]:
    """The end-of-call summary shared by the ``call.ended`` event, the phone's end message and the runner result.

    Args:
        sess: The call's session (None when the engine never started it).
        call_id: The call id.
        reason: Why the call ended: ``agent_closed`` | ``retailer_hung_up`` | ``console_hung_up`` | ``timeout`` |
            ``error``.
        duration_s: Seconds since the call was answered.

    Returns:
        ``{"call_id", "outcome", "order_id", "total_inr", "duration_s", "turns", "reason"}``.
    """
    order = sess.cart.order if sess is not None else None
    return {"call_id": call_id, "outcome": sess.outcome if sess is not None else None,
            "order_id": order.get("order_id") if order else None,
            "total_inr": order.get("order_value_inr") if order else None,
            "duration_s": round(max(0.0, duration_s), 1), "turns": len(sess.turns) if sess is not None else 0,
            "reason": reason}


# ------------------------------------------------------------------------------------------------ service builders
@dataclass
class TTSBundle:
    """The TTS processor placed in the pipeline and the services it can route to (for language switches).

    Attributes:
        processor: What goes into the pipeline: a ``ServiceSwitcher`` when Gemini TTS exists, else the Sarvam service.
        sarvam: The Sarvam Bulbul service (always present).
        gemini: The Gemini TTS service, or None without a Gemini key.
    """

    processor: FrameProcessor
    sarvam: FrameProcessor
    gemini: FrameProcessor | None = None


def stt_keyterms(env: dict[str, str] | None = None) -> list[str]:
    """The recognition hints for Sarvam STT, chosen by the ``STT_KEYTERMS`` environment variable.

    Decision: no hints by default (``none``) over the full catalogue list, because in live WebSocket calls on
    2026-12-09 the full 21-phrase list made saaras:v4 return a slice of the list itself ("Parachute Advansed, Set Wet
    Gel, Set Wet Deodorant, Nihar, ...") for the spoken line "Livon serum 100 ml ke 12 piece bhej dijiye", while two
    calls without hints transcribed the same line correctly ("Livon serum 100 ml के 12 piece भेज दीजिए।"); brand
    near-misses are repaired downstream by the phonetic SKU resolver. ``brands`` (six names, not yet measured) and
    ``full`` stay available for A/B listening tests.

    Args:
        env: Environment mapping (default ``os.environ``).

    Returns:
        The keyterm list (possibly empty); unknown values fall back to the default set.
    """
    choice = (env if env is not None else os.environ).get("STT_KEYTERMS", DEFAULT_KEYTERM_SET).strip().lower()
    return list(KEYTERM_SETS.get(choice, KEYTERM_SETS[DEFAULT_KEYTERM_SET]))


def build_stt(settings: Settings, api_key: str, *, silence_ms: int) -> SarvamRealtimeSTTService:
    """Build the Sarvam realtime STT used by every voice channel (decision D03).

    Decisions: ``endpointing="vad"`` (Sarvam's server decides when the retailer finished: it covers all ten call
    languages, while Smart Turn is untrained on seven and a second turn-deciding VAD cost ~0.8 s); ``language=None``
    (auto-detect per utterance, which the language policy needs for S1; Pipecat's default would be en-IN);
    ``should_interrupt=False`` (barge-in is gated in :class:`DialogueProcessor`, so a "haan" never cuts the agent off).

    Args:
        settings: Project settings (``stt.model``, ``stt.mode``).
        api_key: ``SARVAM_API_KEY`` (never logged).
        silence_ms: Server-VAD silence that ends a turn (``endpointing.silence_ms_webrtc``).

    Returns:
        The STT service.
    """
    return SarvamRealtimeSTTService(
        api_key=api_key, endpointing="vad", keyterms=stt_keyterms() or None, should_interrupt=False,
        settings=SarvamRealtimeSTTService.Settings(model=settings.stt.model, language=None,
                                                   mode=settings.stt.mode or "codemix", silence_duration_ms=silence_ms))


def build_tts(settings: Settings, voice_id: str | None, *, sarvam_key: str, gemini_key: str | None = None,
              sample_rate: int | None = None) -> TTSBundle:
    """Build the TTS stage: Sarvam Bulbul (``settings.tts.model``) and, with a Gemini key, Gemini TTS behind a switch.

    Decision: a ``ServiceSwitcher`` with manual switching over two pipelines or a custom router, because Pipecat routes
    frames only to the active service and the dialogue processor already knows when the language changes; the
    Sarvam service stays first (active) since nearly every call language is a Bulbul language.

    Args:
        settings: Project settings (``tts`` section).
        voice_id: Voice preset id (persona and Gemini voice).
        sarvam_key: ``SARVAM_API_KEY``.
        gemini_key: ``GEMINI_API_KEY`` or None/"" (then Sarvam only; see :func:`plan_tts`).
        sample_rate: Output sample rate (default ``settings.tts.sample_rate``).

    Returns:
        The bundle.
    """
    rate = sample_rate or settings.tts.sample_rate
    first = plan_tts(settings, voice_id, "hi-IN", gemini_available=False)
    sarvam = SarvamTTSService(api_key=sarvam_key, sample_rate=rate, settings=SarvamTTSService.Settings(
        model=settings.tts.model, voice=first.voice, language=Language.HI_IN, pace=settings.tts.pace))
    if not gemini_key or not settings.tts.gemini_tts_languages:
        return TTSBundle(processor=sarvam, sarvam=sarvam)
    gemini = GeminiTTSService(api_key=gemini_key, model=settings.tts.gemini_tts_model,
                              voice=settings.tts.preset(voice_id).gemini_voice,
                              language=settings.tts.gemini_tts_languages[0], sample_rate=rate)
    switcher = ServiceSwitcher(services=[sarvam, gemini], strategy_type=ServiceSwitcherStrategyManual)
    return TTSBundle(processor=switcher, sarvam=sarvam, gemini=gemini)


# ------------------------------------------------------------------------------------------------ the processor
class DialogueProcessor(FrameProcessor):
    """Final transcripts in, the engine's words out, plus the call's live events (decision D02).

    Lifecycle: the transport's ``ClientConnectedFrame`` starts the call; every final transcript becomes one engine
    turn; the engine's closing line ends the pipeline gracefully (its audio is flushed first); a hang-up, disconnect,
    timeout or console hang-up calls :meth:`request_end`, which stores the call log and sets ``end_requested`` for the
    channel runner to stop the pipeline. REQ: FR-02, FR-03, S1, E33, E34, E36.
    """

    def __init__(self, engine: DialogueEngine, settings: Settings, *, retailer_id: str, channel: str = "voice_ws",
                 voice: str | None = None, call_id: str | None = None, on_event: EventSink | None = None,
                 client_messages: bool = False, tts: TTSBundle | None = None, turns_log: str | Path | None = None,
                 clock: Callable[[], float] = time.monotonic) -> None:
        """Bind the processor to one call.

        Args:
            engine: The shared dialogue engine (with or without an LLM chain).
            settings: Project settings.
            retailer_id: The retailer being called (by ID only: names repeat in the data).
            channel: Channel name recorded in the call log (``voice_ws`` or ``voice_webrtc``).
            voice: Voice preset id (unknown or None = the default preset).
            call_id: Id created before the call was answered (the console's ring flow), else the engine makes one.
            on_event: Async sink for console events (None = no events, e.g. the laptop WebRTC demo).
            client_messages: Also send caption/state/end JSON messages to the client (the phone page).
            tts: The TTS bundle, so language switches can change persona or service (None = leave TTS alone).
            turns_log: JSONL file for per-turn records (None = no file).
            clock: Monotonic clock (injectable for tests).
        """
        super().__init__()
        self.engine, self.cfg, self.retailer_id, self.channel = engine, settings, retailer_id, channel
        self.voice_id = voice if voice in settings.tts.voices else settings.tts.default_voice
        self.requested_call_id = call_id
        self.client_messages, self.tts = client_messages, tts
        self.turns_log = Path(turns_log) if turns_log else None
        self.session: Session | None = None
        self.end_reason: str | None = None
        self.end_requested = asyncio.Event()
        self.started_at: float | None = None
        self._sink, self._clock = on_event, clock
        # Decision: one lock around every engine call of this session, because a hang-up can arrive (as a system
        # frame) while a turn is still running in a worker thread; the log must be stored after that turn, not
        # concurrently with it.
        self._engine_lock = asyncio.Lock()
        self._started = False
        self._agent_closed = False  # the engine said its closing line
        self._aborted = False  # hang-up, disconnect, timeout, console hang-up or error: speak no more
        self._bot_speaking = False
        self._bot_stopped_at = float("-inf")
        self._barged_in = False  # an interruption was already sent for the current agent utterance
        # The opening (greeting, AI disclosure, recording notice, identity question) is never interrupted: speech
        # while it plays is not barge-in and is not taken as an answer to a question not yet asked.
        self._opening_pending = False
        self._opening_playing = False
        self._agent_texts: deque[str] = deque(maxlen=2)  # the lines an echo could come from
        self._utterance_in_echo_window = False
        self._user_stopped_wall: float | None = None
        self._last_interim: tuple[str, float] = ("", float("-inf"))
        self._pending_turn: tuple[dict[str, Any], dict[str, Any], dict[str, Any], float | None] | None = None
        self._pending_timer: asyncio.TimerHandle | None = None
        self._active_tts = tts.sarvam if tts else None
        self._tts_plan: TTSPlan | None = None

    # ------------------------------------------------------------------ public API (channels and the runner)
    @property
    def call_id(self) -> str:
        """The call id: the session's once started, else the one requested by the ring flow (or "")."""
        return self.session.call_id if self.session else (self.requested_call_id or "")

    def duration_s(self) -> float:
        """Seconds since the call started (0 before it started).

        Returns:
            Elapsed seconds.
        """
        return 0.0 if self.started_at is None else self._clock() - self.started_at

    def summary(self, reason: str) -> dict[str, Any]:
        """The end-of-call summary (see :func:`call_summary`).

        Args:
            reason: Why the call ended.

        Returns:
            The summary dict.
        """
        return call_summary(self.session, call_id=self.call_id, reason=reason, duration_s=self.duration_s())

    def end_message(self, reason: str) -> dict[str, Any]:
        """The phone's end message: ``{"type": "end", "reason", "summary"}``.

        Args:
            reason: Why the call ended.

        Returns:
            The message.
        """
        return {"type": "end", "reason": reason, "summary": self.summary(reason)}

    def ended_event(self, reason: str) -> dict[str, Any] | None:
        """The ``call.ended`` console event (final snapshot plus reason and summary), or None before the call started.

        Args:
            reason: Why the call ended.

        Returns:
            The event, or None (the web backend then publishes its own from the call registry).
        """
        if self.session is None:
            return None
        return call_snapshot(self.engine.repo, self.session, None, kind="call.ended",
                             extra={"reason": reason, "summary": self.summary(reason)})

    async def start_call(self) -> None:
        """Open the call once: greeting, AI disclosure, recording notice and identity question, in the shop's language.

        A failure to start (e.g. a do-not-call retailer reaching this point) ends the call with reason ``error``;
        do-not-call retailers are refused before ringing, so this is a safety net (non-negotiable: honour DNC).
        """
        if self._started:
            return
        self._started = True
        self.started_at = self._clock()
        try:
            async with self._engine_lock:
                sess, reply = await asyncio.to_thread(self.engine.start, self.retailer_id, self.channel, self.voice_id,
                                                      self.requested_call_id)
        except Exception as exc:  # noqa: BLE001 - PermissionError (DNC), unknown retailer, database errors
            logger.error(f"call {self.call_id}: could not start for {self.retailer_id}: {type(exc).__name__}: {exc}")
            await self.request_end("error")  # the channel runner tells the phone and stops the pipeline
            return
        self.session = sess
        await self._apply_voice(sess.language)
        await self._emit(self._snapshot(reply, kind="call.started"))
        await self._send_state()
        self._opening_pending = bool(reply.text)
        await self._speak(reply)

    async def request_end(self, reason: str) -> None:
        """End the call now (hang-up, disconnect, timeout, console hang-up, error): store the log, stop speaking.

        The first reason wins (e.g. a socket closing after the agent's goodbye stays ``agent_closed``). The runner
        waits on ``end_requested`` and then stops the pipeline.

        Args:
            reason: ``retailer_hung_up`` | ``console_hung_up`` | ``timeout`` | ``error``.
        """
        if self.end_reason is None:
            self.end_reason = reason
        self._aborted = True
        await self._close_session()
        self.end_requested.set()

    # ------------------------------------------------------------------ frame routing
    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        """Route frames: start on connect, track speaking/VAD state, gate transcripts, handle the phone's hang-up.

        Args:
            frame: Incoming frame.
            direction: Frame direction.
        """
        await super().process_frame(frame, direction)
        if isinstance(frame, ClientConnectedFrame):
            await self.push_frame(frame, direction)
            # Decision: start on ClientConnectedFrame (it reaches this processor after StartFrame) over the
            # transport's on_client_connected event, so frames pushed for the opening line can never overtake
            # StartFrame; a task keeps audio flowing while the engine opens the call.
            self.create_task(self.start_call(), name="start-call")
            return
        if isinstance(frame, VADUserStartedSpeakingFrame):
            self._utterance_in_echo_window = self._bot_speaking or (
                self._clock() - frame.start_secs - self._bot_stopped_at) <= ECHO_TAIL_S
        elif isinstance(frame, VADUserStoppedSpeakingFrame):
            self._user_stopped_wall = frame.timestamp - frame.stop_secs
        elif isinstance(frame, BotStartedSpeakingFrame | BotStoppedSpeakingFrame):
            await self._on_bot_speaking(isinstance(frame, BotStartedSpeakingFrame))
        elif isinstance(frame, InputTransportMessageFrame) and direction == FrameDirection.DOWNSTREAM:
            if isinstance(frame.message, dict) and frame.message.get("type") == "hangup":
                await self.request_end("retailer_hung_up")
        elif isinstance(frame, InterimTranscriptionFrame):
            await self._on_interim(frame)
            return  # the engine acts on final transcripts only
        elif isinstance(frame, TranscriptionFrame):
            await self._on_final(frame)
            return
        await self.push_frame(frame, direction)

    async def cleanup(self) -> None:
        """Publish a turn still waiting for its audio, then release the processor."""
        if self._pending_timer is not None:
            self._pending_timer.cancel()
        await self._flush_turn()
        await super().cleanup()

    # ------------------------------------------------------------------ transcripts
    def _in_echo_window(self) -> bool:
        """Whether the current utterance could be the agent's own voice (it began while or just after it spoke).

        Returns:
            True inside the echo window.
        """
        return self._bot_speaking or self._utterance_in_echo_window

    def _is_echo(self, text: str) -> bool:
        """Whether ``text`` matches a recent agent line closely enough to be echo (see :func:`is_probable_echo`).

        Args:
            text: Transcript.

        Returns:
            True for probable echo.
        """
        return any(is_probable_echo(text, said) for said in self._agent_texts)

    async def _on_interim(self, frame: InterimTranscriptionFrame) -> None:
        """Forward a throttled live caption; barge in early when real speech (not echo, not a backchannel) builds up.

        Args:
            frame: Interim transcript.
        """
        text = (frame.text or "").strip()
        if not text or self.session is None or self._agent_closed or self._aborted:
            return
        echo_window = self._in_echo_window()
        if echo_window and self._is_echo(text):
            return
        if (self._bot_speaking and not self._barged_in and not self._opening_playing and should_barge_in(text)
                and len(normalise_for_echo(text).split()) >= INTERIM_BARGE_IN_MIN_TOKENS):
            # Decision: barge in on a 3-word interim instead of waiting for the final (which arrives only after
            # Sarvam's end-of-turn silence), so the agent stops within ~0.5 s of real speech; shorter interims wait,
            # because echo and backchannels cannot be told apart in one or two words.
            await self._barge_in()
        now = self._clock()
        last_text, last_at = self._last_interim
        if text != last_text and now - last_at >= INTERIM_CAPTION_MIN_S:
            self._last_interim = (text, now)
            await self._caption("retailer", text, final=False, language=to_engine_code(frame.language))

    async def _on_final(self, frame: TranscriptionFrame) -> None:
        """Gate a final transcript (echo, backchannel, barge-in), then run it as one engine turn.

        Args:
            frame: Final transcript.
        """
        text = (frame.text or "").strip()
        if not text or self.session is None or self._agent_closed or self._aborted:
            return
        self._last_interim = ("", float("-inf"))
        if self._in_echo_window() and self._is_echo(text):
            logger.info(f"call {self.call_id}: echo of the agent's line ignored: {text!r}")
            await self._caption("retailer", "", final=True)  # clear the live line
            return
        if self._opening_playing:
            # Decision: drop speech heard while the opening plays (a "hello?" on picking up) over queueing it as a
            # turn, because the AI disclosure is not interruptible and "haan ji" said before the identity question
            # must never count as identity confirmation (CS15: no history before verification).
            logger.info(f"call {self.call_id}: speech during the opening ignored: {text!r}")
            await self._caption("retailer", "", final=True)
            return
        if self._bot_speaking and not self._barged_in:
            if is_backchannel(text) or not should_barge_in(text):
                # E34: "haan", "hmm", "boliye" while the agent speaks: not an interruption, never a confirmation.
                # Measured 2026-12-09: Sarvam split "हाँ जी, बोलिए" at the comma; the tail "Boliye." arrived after
                # the reply started and, treated as a turn, cut the reply off with a needless "please repeat".
                logger.debug(f"call {self.call_id}: short utterance while the agent speaks ignored: {text!r}")
                await self._caption("retailer", "", final=True)
                return
            # E33: real speech while the agent speaks: stop the agent's audio now, then handle the turn.
            await self._barge_in()
        await self._run_turn(frame, text)

    async def _barge_in(self) -> None:
        """Stop the agent's audio at once (TTS contexts, the output queue and the phone's playback buffer).

        Decision: push ``InterruptionFrame`` downstream over ``broadcast_interruption()``, which would also reset this
        processor's own task while it is handling the frame; downstream is all that must stop.
        """
        self._barged_in = True
        await self.push_frame(InterruptionFrame())
        if self._bot_speaking:
            self._bot_speaking = False
            self._bot_stopped_at = self._clock()
            await self._emit({"type": "call.agent_speaking", "call_id": self.call_id, "speaking": False})

    async def _run_turn(self, frame: TranscriptionFrame, text: str) -> None:
        """Send one final transcript to the engine and speak its reply.

        Args:
            frame: The final transcript frame (language and Sarvam payload).
            text: Its stripped text.
        """
        sess = self.session
        assert sess is not None  # guarded by the caller
        heard_wall, user_stopped = time.time(), self._user_stopped_wall
        stt_language = to_engine_code(frame.language)
        await self._caption("retailer", text, final=True, language=stt_language)
        before = sess.language
        t0 = self._clock()
        try:
            async with self._engine_lock:
                if self._aborted or sess.ended:
                    return
                reply = await asyncio.to_thread(self.engine.handle, sess, text, stt_language,
                                                language_confidence(frame.result))
        except Exception as exc:  # noqa: BLE001 - one failed turn must not end a live call
            logger.exception(f"call {self.call_id}: engine turn failed: {type(exc).__name__}")
            return
        engine_s = self._clock() - t0
        if sess.language != before:
            await self._apply_voice(sess.language)
        stt_s = heard_wall - user_stopped if user_stopped is not None and 0 <= heard_wall - user_stopped < 30 else None
        latency = {"stt_s": None if stt_s is None else round(stt_s, 3), "engine_s": round(engine_s, 3)}
        record = {"call_id": sess.call_id, "text": text, "stt_language": stt_language,
                  "stt_language_confidence": language_confidence(frame.result), "reply": reply.text,
                  "moves": reply.moves, "phase": reply.phase, "language": reply.language, "at": time.time()}
        event = self._snapshot(reply, kind="call.turn", user_text=text, user_language=stt_language)
        await self._queue_turn(event, record, latency, user_stopped if stt_s is not None else None,
                               wait_for_audio=bool(reply.text) and not self._aborted)
        await self._send_state()
        await self._speak(reply)

    # ------------------------------------------------------------------ speaking
    async def _speak(self, reply: Reply) -> None:
        """Caption and speak the reply; after the closing line, send the end message and end the pipeline gracefully.

        Args:
            reply: The engine's reply.
        """
        if self._aborted:
            return
        if reply.text:
            self._agent_texts.append(reply.text)
            await self._caption("agent", reply.text, final=True, language=reply.language)
            await self.push_frame(TTSSpeakFrame(reply.text))
        if reply.end:
            self._agent_closed = True
            self.end_reason = self.end_reason or "agent_closed"
            if self.client_messages:
                # Decision: a queued OutputTransportMessageFrame (not the urgent kind) for the end message, because
                # the TTS service emits queued frames after the audio before them, so the phone hears the whole
                # goodbye before it shows the summary; EndWorkerFrame then flushes and stops the pipeline.
                await self.push_frame(OutputTransportMessageFrame(message=self.end_message("agent_closed")))
            await self.push_frame(EndWorkerFrame(reason="agent_closed"))

    async def _apply_voice(self, language: str) -> None:
        """Point TTS at the call's language: the preset's persona, or Gemini TTS for Sarvam-less languages.

        Args:
            language: The engine's current language code.
        """
        if self.tts is None:
            return
        plan = plan_tts(self.cfg, self.voice_id, language, gemini_available=self.tts.gemini is not None)
        if plan == self._tts_plan:
            return
        target = self.tts.gemini if plan.service == "gemini" and self.tts.gemini is not None else self.tts.sarvam
        if target is not self._active_tts and self.tts.processor is not self.tts.sarvam:
            await self.push_frame(ManuallySwitchServiceFrame(service=target))
            self._active_tts = target
        if plan.service == "gemini":
            delta: Any = GeminiTTSService.Settings(language=plan.language, voice=plan.voice)
        else:
            delta = SarvamTTSService.Settings(language=to_pipecat_language(plan.language), voice=plan.voice)
        await self.push_frame(TTSUpdateSettingsFrame(delta=delta, service=target))
        self._tts_plan = plan
        if plan.review_flag and self.session is not None and plan.review_flag not in self.session.cart.review_flags:
            logger.warning(f"call {self.call_id}: no TTS for {language}; speaking {plan.language} ({plan.review_flag})")
            self.session.cart.review_flags.append(plan.review_flag)

    async def _on_bot_speaking(self, speaking: bool) -> None:
        """Track the agent's speaking state, publish it, and release a turn event waiting for the reply's audio.

        Args:
            speaking: True on ``BotStartedSpeakingFrame``, False on ``BotStoppedSpeakingFrame``.
        """
        if speaking == self._bot_speaking:
            return
        self._bot_speaking = speaking
        if speaking:
            self._barged_in = False
            self._opening_playing, self._opening_pending = self._opening_pending, False
        else:
            self._bot_stopped_at = self._clock()
            self._opening_playing = False
        await self._emit({"type": "call.agent_speaking", "call_id": self.call_id, "speaking": speaking})
        if speaking:
            await self._flush_turn(audio_started_wall=time.time())

    # ------------------------------------------------------------------ turn events and logs
    async def _queue_turn(self, event: dict[str, Any], record: dict[str, Any], latency: dict[str, Any],
                          user_stopped_wall: float | None, *, wait_for_audio: bool) -> None:
        """Hold a ``call.turn`` event until the reply's first audio, so it carries the listener-side latency.

        Decision: publish the turn when the agent starts speaking (or after ``TURN_EVENT_MAX_WAIT_S``) over at once,
        because the console's latency figure should be what the retailer experiences (end of their speech to the
        agent's first sound); captions keep the console live in the meantime.

        Args:
            event: The ``call.turn`` snapshot.
            record: The turn's log record.
            latency: Known stage timings (``stt_s``, ``engine_s``).
            user_stopped_wall: Wall-clock time the retailer stopped speaking (None if unknown).
            wait_for_audio: Whether audio will follow (False publishes now).
        """
        await self._flush_turn()
        self._pending_turn = (event, record, latency, user_stopped_wall)
        if not wait_for_audio:
            await self._flush_turn()
            return
        loop = asyncio.get_running_loop()
        self._pending_timer = loop.call_later(TURN_EVENT_MAX_WAIT_S,
                                              lambda: self.create_task(self._flush_turn(), name="flush-turn"))

    async def _flush_turn(self, audio_started_wall: float | None = None) -> None:
        """Publish the pending turn event (with ``latency.turn_s`` when the audio start is known) and log the turn.

        Args:
            audio_started_wall: Wall-clock time the reply's audio started, if this flush is caused by it.
        """
        if self._pending_timer is not None:
            self._pending_timer.cancel()
            self._pending_timer = None
        pending, self._pending_turn = self._pending_turn, None
        if pending is None:
            return
        event, record, latency, user_stopped = pending
        if audio_started_wall is not None and user_stopped is not None:
            latency["turn_s"] = round(audio_started_wall - user_stopped, 3)
        latency = {k: v for k, v in latency.items() if v is not None}
        event["latency"] = latency or None
        record["latency"] = latency
        self._write_turn_log(record)
        await self._emit(event)

    def _write_turn_log(self, record: dict[str, Any]) -> None:
        """Append one turn (transcript, language, reply, moves, phase, latency) to ``turns.jsonl``.

        Args:
            record: The JSON-serialisable record.
        """
        if self.turns_log is None:
            return
        try:
            self.turns_log.parent.mkdir(parents=True, exist_ok=True)
            with self.turns_log.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
        except OSError as exc:  # a full disk must not end the call
            logger.warning(f"turn log not written: {exc}")

    def _snapshot(self, reply: Reply | None, *, kind: str, user_text: str | None = None,
                  user_language: str | None = None) -> dict[str, Any]:
        """Build a call event in the shared snapshot shape.

        Args:
            reply: The agent's reply (None for events without one).
            kind: Event type.
            user_text: The retailer's final transcript, if any.
            user_language: The STT language for it.

        Returns:
            The event dict.
        """
        assert self.session is not None
        return call_snapshot(self.engine.repo, self.session, reply, kind=kind, user_text=user_text,
                             user_language=user_language)

    # ------------------------------------------------------------------ outputs: console events and phone messages
    async def _emit(self, event: dict[str, Any] | None) -> None:
        """Publish one console event; a failing sink is logged and never ends the call.

        Args:
            event: The event (None is ignored).
        """
        if self._sink is None or event is None:
            return
        try:
            await self._sink(event)
        except Exception:  # noqa: BLE001 - see the docstring
            logger.exception(f"call {self.call_id}: event sink failed for {event.get('type')}")

    async def _send_client(self, message: dict[str, Any]) -> None:
        """Send a JSON message to the phone at once (``OutputTransportMessageUrgentFrame``), if enabled.

        Args:
            message: The message (``caption``, ``state`` or ``end``).
        """
        if self.client_messages:
            await self.push_frame(OutputTransportMessageUrgentFrame(message=message))

    async def _caption(self, speaker: str, text: str, *, final: bool, language: str | None = None) -> None:
        """Publish a caption to the console and the phone (empty text clears the live line).

        Args:
            speaker: ``"retailer"`` or ``"agent"``.
            text: Caption text.
            final: Whether the text is final.
            language: Language code (defaults to the call's current language).
        """
        lang = language or (self.session.language if self.session else None)
        await self._emit({"type": "call.caption", "call_id": self.call_id, "speaker": speaker, "text": text,
                          "final": final, "language": lang})
        await self._send_client({"type": "caption", "speaker": speaker, "text": text, "final": final,
                                 "language": lang})

    async def _send_state(self) -> None:
        """Send the phone the call's phase, language and cart after a turn."""
        if self.session is not None and self.client_messages:
            await self._send_client({"type": "state", "phase": self.session.phase, "language": self.session.language,
                                     "cart": cart_view(self.engine.repo, self.session)})

    async def _close_session(self) -> None:
        """Close the session if the engine has not: outcome ``DROPPED`` (unless already set), log and draft stored."""
        async with self._engine_lock:
            sess = self.session
            if sess is None or sess.ended:
                return
            sess.outcome = sess.outcome or "DROPPED"
            sess.ended = True
            try:
                await asyncio.to_thread(self.engine._finish, sess)
            except Exception:  # noqa: BLE001 - the call is ending anyway; the error is logged
                logger.exception(f"call {sess.call_id}: call log not stored")
