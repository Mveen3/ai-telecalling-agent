"""The dialogue engine: one brain for the text simulator, the browser voice call and tests (decision D02).

Per retailer turn, in order:
1. language policy (D14): explicit request or a full sentence in another language switches;
2. global interrupts, decided by code (D23): do-not-call (a phrase that may only mean "not now" is confirmed first),
   abuse, request for a person, "are you a robot?";
3. the pending question, if the agent asked one (identity, quantity, which SKU, a re-confirmation, an offer,
   the read-back, a callback time, a complaint quantity);
4. phase rules: complaint, busy, refusal, discount, competitor, order summary, other shop, delivery, price
   objection, stated stock, price, "bas", and the deterministic order-line fast path (resolver + quantity parser
   + cart), which also splits multi-item turns, removes lines, and keeps shelf counts and past quantities out of
   the order;
5. only then the LLM, for open-ended turns, under output rails; on failure a scripted safe reply.

Outside the turn pipeline: ``handle_silence`` runs the no-response ladder (E31) and ``close_dropped`` closes a call
that was cut off, keeping its draft and booking a retry whose next call offers to resume the order (E44).

Conversation shape (the brief's illustrative dialogue): identity, then the personalised purpose; a go-ahead gets a
proactive offer of the most-due SKU with its suggested quantity; "<brand> ka stock kam hai" gets the last quantities
of that brand's packs; the single suggestion (cross-sell, else a due replenishment item) follows the first captured
order turn; a strict read-back gate (``U.is_confirmation``) places the order.

Decision: rules first, LLM last (D23), over LLM tool calling on every turn, because order lines, confirmations
and opt-outs then run through tested code with no LLM latency; every state-changing reply is a code template.
Decision: plain Python with no framework imports (D02), so the voice processor, the text simulator and the
tests all drive the same object.
REQ: FR-02, FR-03, FR-07, FR-09, FR-10, FC-04, FC-08, FC-12, CS01-CS19, S1-S6, C-1, E03, E12, E31, E44, E58.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta
from typing import Any

from telecaller.config import Settings
from telecaller.data.repository import SQLiteRepository
from telecaller.dialogue import understanding as U
from telecaller.dialogue.brief import BriefService, CallBrief
from telecaller.dialogue.language import LanguagePolicy, LocalLanguageDetector, resolve_detection
from telecaller.dialogue.phrasebook import OR_WORDS, time_phrase
from telecaller.dialogue.prompts import (
    UNDERSTANDING_ACTS,
    brief_facts,
    build_context,
    render_context,
    understanding_prompt,
)
from telecaller.dialogue.rails import check_reply
from telecaller.dialogue.templates import LANGUAGE_CODES, T, has_template, say, unit_word
from telecaller.domain import recommender
from telecaller.domain.callback_time import CallbackTime, next_retry_time, resolve_callback_time
from telecaller.domain.catalog import _measure_volumes as _measures
from telecaller.domain.catalog import _pack, clarification_options, resolve_sku
from telecaller.domain.features import sku_states
from telecaller.domain.order import Cart
from telecaller.domain.outcomes import (
    CallbackTask,
    CallLog,
    ComplaintTicket,
    ConsentRecord,
    DemandGap,
    DNCUpdate,
    Escalation,
    MarketInsight,
    RecommendationEvent,
    RetailerStockNote,
    escalation_due_at,
)
from telecaller.domain.quantity import (
    is_same_as_last_time,
    is_vague_quantity,
    normalise,
    parse_quantity,
    replacement_pair,
)
from telecaller.providers.llm import LLMChain, parse_json_reply

#: Typed channels: identity comes from the channel for text messages; nothing is said about hearing or the line.
TEXT_CHANNELS = frozenset({"text_sim", "text_msg"})
#: Template keys whose line mentions hearing, the voice or the phone line; text channels use ``<key>_text``.
VOICE_ONLY_KEYS = frozenset({"repeat", "repeat_2", "repeat_short", "repeat_short_2", "repeat_short_3",
                             "low_understanding"})
#: Template keys that speak of "calling" the retailer; text messages use ``<key>_text`` ("messages", "STOP").
CALL_WORDING_KEYS = frozenset({"who_am_i", "dnc_ack", "dnc_confirm"})
#: Prompts that are rotated when the agent would say the same one again in the next turn (2-3 variants each).
VARIANTS: dict[str, tuple[str, ...]] = {
    "anything_else": ("anything_else", "anything_else_2", "anything_else_3"),
    "ask_order": ("ask_order", "ask_order_2"),
    "callback_ask_time": ("callback_ask_time", "callback_ask_time_2"),
    "decline_ack": ("decline_ack", "decline_ack_2"),
    "what_to_change": ("what_to_change", "what_to_change_2"),
    "repeat_short": ("repeat_short", "repeat_short_2", "repeat_short_3"),
}
#: Food categories, for "kuch khane wala item?" (catalogue answers).
FOOD_CATEGORIES = frozenset({"Edible oil", "Foods"})
#: Most items named in one catalogue or history answer (a spoken list longer than this is hard to follow).
MAX_SPOKEN_ITEMS = 4
#: Languages the agent can speak (every language with a template table); an STT label outside it never switches.
SUPPORTED_LANGUAGES = frozenset(T)
#: Callback reasons booked by the engine itself (not asked for by the retailer); their next call offers to resume.
RETRY_REASONS = ("call_dropped", "no_response")
#: Callbacks whose next call offers the open draft back: automatic retries and "I'll confirm tomorrow".
RESUME_REASONS = (*RETRY_REASONS, "confirm_later")
#: Words that apply one quantity to every product just named ("dono ke 10" = 10 of each).
BOTH_WORDS = re.compile(r"(?<![\w\u0900-\u0dff])(dono|donon|both|दोनों|दोनो|இரண்டும்|ரெண்டும்)(?![\w\u0900-\u0dff])")
#: Lines proposed for "same as last time for everything" (E12).
#: Decision: the three most-due SKUs at their last quantities, over all ten bought SKUs, because a spoken proposal of
#: more than three lines is hard to follow on a call, and the retailer can still add any other product.
REPEAT_ALL_MAX_LINES = 3
#: Separators between items in one turn: commas and the word "and" in romanised Hindi, English and the native scripts.
#: Explicit confirmation words: after a hold, only these confirm the read-back (a bare "haan" is re-asked).
EXPLICIT_CONFIRM = re.compile(r"confirm|कन्फर्म|place|bhej|भेज|kar do|kar dijiye|कर दो|कर दीजिए|कर दीजिये|"
                              r"அனுப்பு|பண்ணுங்க|send")
#: Words that mark a reported quantity in a complaint ("5 ki jagah 3", "sirf 3", "3 hi aaye", "3 தான்").
INSTEAD_WORDS = re.compile(r"jagah|जगह|instead|பதிலா|பதிலாக")
ONLY_WORDS = re.compile(r"(?<![\w\u0900-\u0dff])(hi|ही|sirf|सिर्फ|only|just|தான்|மட்டும்)(?![\w\u0900-\u0dff])")
#: Self-repair and change words: with a bare number at a suggestion they change the retailer's own line (S4).
#: A request word closing a turn that names the offered product ("Livon do", "Livon chahiye na"): a yes to the offer.
WANTS_IT = re.compile(r"(?<![\w\u0900-\u0dff])(do|dena|dijiye|dijie|chahiye|chaiye|chaahiye|चाहिए|दो|देना|दीजिए)"
                      r"(\s+(na|naa|ji|please|ना|जी))?\s*$")
CHANGE_WORDS = re.compile(r"(?<![\w\u0900-\u0dff])(actually|sorry|galti|pehle|ruko|change|instead|total|"
                          r"make it|matlab|रुको|पहले|सॉरी|गलती|मतलब|टोटल)(?![\w\u0900-\u0dff])")
ITEM_SPLIT = re.compile(r"\s*(?:[,;]|\s(?:aur|and|plus|phir|tatha|also)\s|\sऔर\s|\sமற்றும்\s|\sమరియు\s|\sಮತ್ತು\s|"
                        r"\sആൻഡ്\s|\sआणि\s|\sઅને\s|\sএবং\s|\sଏବଂ\s)\s*", re.IGNORECASE)


@dataclass
class Pending:
    """A question the agent asked and is waiting for (its prompt can be re-rendered in a new language)."""

    kind: str
    data: dict[str, Any] = field(default_factory=dict)
    prompt_key: str = ""
    prompt_values: dict[str, Any] = field(default_factory=dict)


@dataclass
class Reply:
    """What the agent says this turn, plus what happened (for logs, the console and tests)."""

    text: str
    phase: str
    language: str
    moves: list[str] = field(default_factory=list)
    events: list[dict[str, Any]] = field(default_factory=list)
    end: bool = False


@dataclass
class Session:
    """State of one call."""

    call_id: str
    retailer_id: str
    channel: str
    policy: LanguagePolicy
    cart: Cart
    phase: str = "OPENING"
    pending: Pending | None = None
    turns: list[dict[str, Any]] = field(default_factory=list)
    offered: set[str] = field(default_factory=set)
    context_sku: str | None = None
    identity_attempts: int = 0
    unclear_streak: int = 0
    clarify_counts: dict[str, int] = field(default_factory=dict)
    discount_requests: int = 0
    callback_offered: bool = False
    cross_sell_offers: int = 0
    cross_sell_accepted: int = 0
    # The SKU the purpose line named ("{name} may be running low ..."); the replenishment fallback after the
    # retailer's "bas" skips it, so the purpose sentence is never repeated for the same SKU.
    purpose_sku: str | None = None
    # True once the call's single agent-initiated suggestion (cross-sell, else a due replenishment item) was made:
    # right after the first captured order turn, or at the retailer's "bas" when none qualified earlier.
    done_offer_made: bool = False
    # Suggested quantity of the purpose SKU (the proactive offer after a go-ahead).
    purpose_qty: int | None = None
    # SKUs the agent just named together (the brand-history line, a "which one?" question): a bare pack size or a
    # bare number in the next turn is resolved among them ("500 ml ke 15 aur 200 ml ke 10").
    context_skus: list[str] = field(default_factory=list)
    # SKUs the retailer declined in this call: a bare number never falls back to one of them (S4 after a declined
    # cross-sell).
    declined: set[str] = field(default_factory=set)
    # "Who is this?" answers given during the opening (at most two, then the identity attempts count).
    who_answers: int = 0
    # True once the retailer declined in this call (CS09); an order taken afterwards gets no extra suggestion.
    refused: bool = False
    # Later items of a multi-item turn ("Parachute ke 10 aur Livon ke 5"), taken one at a time after the first (E10).
    queued_lines: list[str] = field(default_factory=list)
    complaint_logged: bool = False
    # SKUs the retailer said are fully stocked in this call (E58): an order for one is confirmed before it is taken.
    stock_full: set[str] = field(default_factory=set)
    # Silent turns in a row (E31); any speech resets it.
    silence_count: int = 0
    # The unconfirmed order of an earlier call that was cut off (E44), offered once identity is verified:
    # ``{"task_id", "call_id", "lines": [(sku, qty), ...]}``.
    resume: dict[str, Any] | None = None
    # Pre-call rules overridden for this call (E03), e.g. ``precall_override:recent_call``; copied into the call log.
    audit_flags: list[str] = field(default_factory=list)
    outcome: str | None = None
    ended: bool = False
    started_at: str = ""
    # The active voice preset (config ``tts.voices``): it fixes the agent's spoken name and the grammatical gender
    # of first-person verbs ("बोल रही हूँ" vs "बोल रहा हूँ") for every template and the LLM prompt.
    voice_id: str = "sanchita"
    agent_name: str = "Sanchita"
    gender: str = "female"
    # Quantities the agent itself proposed per SKU (offers, suggestions): "12 box" right after "12 पीस भेज दूँ?"
    # is read as those pieces and checked once, never multiplied by a guessed box size (CS07, E06).
    proposed: dict[str, int] = field(default_factory=dict)
    # Facts gathered once at start (profile, history, due SKUs with their quantity inputs, in-stock catalogue,
    # open callbacks and complaints) for the LLM prompt and the data answers (docs/adr/0023).
    context: dict[str, Any] = field(default_factory=dict)
    # The ready pre-call brief, refreshed every turn (the console snapshot shows it; advisory only).
    brief: CallBrief | None = None
    # Abusive turns in this call: the first gets an apology and an offer of a person, a repeat closes the call (E39).
    abuse_count: int = 0

    @property
    def text_channel(self) -> bool:
        """True for typed channels (text simulator, text messages): no voice, line or silence wording."""
        return self.channel in TEXT_CHANNELS

    @property
    def language(self) -> str:
        """Current language code."""
        return self.policy.current


class DialogueEngine:
    """Runs calls: ``start`` opens one, ``handle`` processes each retailer turn."""

    def __init__(self, repo: SQLiteRepository, settings: Settings, llm: LLMChain | None = None,
                 clock: Callable[[], datetime] | None = None, brief_service: BriefService | None = None) -> None:
        """Wire the engine.

        Args:
            repo: Data repository (catalogue, history, stock, holds and records).
            settings: Validated settings (business thresholds, understanding limits, voices).
            llm: LLM chain for open-ended turns (None = rules only, e.g. offline tests).
            clock: Demo clock (defaults to the configured demo time).
            brief_service: Pre-call brief service (default ``BriefService()``); used only when an LLM is configured.
        """
        self.repo, self.s, self.llm = repo, settings, llm
        self.clock = clock or (lambda: settings.demo_clock)
        self.detector = LocalLanguageDetector()
        # Decision: the strongest model (gemini-3.1-pro-preview by default) writes an advisory pre-call brief once
        # per call in the background; live turns stay on the fast model for latency. The brief only adds talking
        # points to the prompt: it never changes the cart, the offers or the flow (docs/adr/0023).
        self.brief_service = (brief_service if brief_service is not None else BriefService()) if llm is not None \
            else None

    def call_brief(self, sess: Session) -> CallBrief | None:
        """The ready pre-call brief for this call's retailer, if any (advisory talking points for the LLM prompt).

        Args:
            sess: The call.

        Returns:
            The brief when its status is ``ready``, else None.
        """
        if self.brief_service is None:
            return None
        brief = self.brief_service.get(sess.retailer_id)
        return brief if brief is not None and brief.status == "ready" else None

    # ================================================================== call lifecycle
    def start(self, retailer_id: str, channel: str = "text_sim", voice: str | None = None,
              call_id: str | None = None, audit_flags: list[str] | None = None,
              opening: bool = True) -> tuple[Session, Reply]:
        """Open a call: eligibility, then greeting, AI disclosure, recording notice, opt-out line and identity question.

        On the ``text_msg`` channel the channel itself identifies the shop (the message thread belongs to its
        number), so there is no identity question and no recording notice: the first message is the greeting as
        Marico's AI assistant, the personalised purpose (the most-due product with its suggested quantity) and the
        opt-out line ("reply STOP"). With ``opening=False`` (a thread the retailer started) the reply text is empty
        and the session is ready for ``handle``.

        Args:
            retailer_id: Retailer to call (by ID only).
            channel: text_sim, text_msg, voice_webrtc, voice_ws or pstn.
            voice: Voice preset id from ``tts.voices`` (None = the configured default); it sets the agent's name
                and the grammatical gender of its lines.
            call_id: An ID created before the call was answered (the console's ring flow), else a new one.
            audit_flags: Pre-call rules the operator overrode for this call (E03); stored on the call log.
            opening: False to skip the first message (text messages started by the retailer).

        Returns:
            The session and the opening reply.

        Raises:
            PermissionError: For a do-not-call retailer (never dialled: E02, CS16).
        """
        if self.repo.is_do_not_call(retailer_id):
            raise PermissionError(f"{retailer_id} is on the do-not-call list")
        r = self.repo.retailer(retailer_id)
        lang = LANGUAGE_CODES.get(r.preferred_language, "hi-IN")
        call_id = call_id or f"call-{uuid.uuid4().hex[:10]}"
        voice_id = voice if voice in self.s.tts.voices else self.s.tts.default_voice
        preset = self.s.tts.preset(voice_id)
        cart = Cart(self.repo, self.s, retailer_id, call_id, channel=channel, language=lang)
        policy = LanguagePolicy(lang, self.s.language_switch.min_confidence, self.s.language_switch.min_content_words)
        sess = Session(call_id, retailer_id, channel, policy, cart, started_at=self.clock().isoformat(),
                       voice_id=voice_id, agent_name=preset.agent_name, gender=preset.gender,
                       audit_flags=list(audit_flags or []), resume=self._find_resume(retailer_id))
        if self.llm is not None:
            # The context pack is built once per call (the LLM prompt reads it every turn); the rules path does not
            # need it, so offline runs skip the work.
            sess.context = build_context(self, retailer_id, call_id)
            if self.brief_service is not None and self.brief_service.enabled:
                facts, skus = brief_facts(sess.context)
                self.brief_service.request(retailer_id, facts, skus)  # non-blocking; ready a few seconds later
                sess.brief = self.call_brief(sess)  # a cached brief from an earlier call is ready at once
        if channel == "text_msg":
            reply = self._text_opening(sess, opening)
        else:
            reply = self._ask(sess, "identity", "opening", {"shop": r.retailer_name, "city": r.city},
                              ["greet_disclose", "verify_identity"])
        if reply.text:
            self._log(sess, "agent", reply.text, reply.moves)
        return sess, reply

    def _text_opening(self, sess: Session, opening: bool) -> Reply:
        """First text message: greeting as Marico's AI assistant, personalised purpose with a quantity, opt-out line.

        Decision: no identity question on ``text_msg``, over the voice opening, because the thread belongs to the
        shop's registered number (the channel verified it); purchase history may be used from the first message.

        Args:
            sess: The new session (channel ``text_msg``).
            opening: False when the retailer started the thread: no message, the session waits for ``handle``.

        Returns:
            The first message (pending offer of the most-due SKU, or the open order question), or an empty reply.
        """
        sess.phase = "ORDER_CAPTURE"
        self._close_retries(sess)
        if not opening:
            return Reply("", sess.phase, sess.language, [])
        r = self.repo.retailer(sess.retailer_id)
        greet = self._say(sess, "text_greeting", shop=r.retailer_name)
        opt_out = self._say(sess, "text_opt_out")
        top = recommender.replenishment_candidates(self.repo, sess.retailer_id, self.s.business, sess.call_id)
        if top and top[0]["suggested"]:
            c = top[0]
            sku = c["sku"]
            qty = min(c["suggested"], sess.cart.available(sku))
            sess.purpose_sku, sess.purpose_qty, sess.context_sku = sku, qty, sku
            sess.offered.add(sku)
            self._record("RecommendationEvent", sess, RecommendationEvent(
                retailer_id=sess.retailer_id, call_id=sess.call_id, sku_id=sku, kind="replenishment",
                reason_code="PURPOSE_DUE"))
            ask = self._ask(sess, "offer", "text_purpose", {**self._names(sess, sku), "qty": qty, "last": c["last"],
                                                            "days": c["days_since"]},
                            ["greet_disclose", "recommend_replenishment"],
                            data={"sku": sku, "qty": qty, "kind": "purpose", "source": "recommendation"})
            sess.pending.prompt_key = "purpose_offer"  # a re-ask is the short offer, not the whole first message
            sess.pending.prompt_values = {**self._names(sess, sku), "qty": qty}
        else:
            ask = self._ask(sess, "order", "text_purpose_generic", {}, ["greet_disclose", "ask_quantity"])
            sess.pending.prompt_key = "ask_order"
        return Reply(f"{greet} {ask.text} {opt_out}", sess.phase, sess.language, ask.moves)

    def handle(self, sess: Session, text: str, language: str | None = None, confidence: float | None = None) -> Reply:
        """Process one final retailer transcript.

        Args:
            sess: The call.
            text: What the retailer said.
            language: STT language code, if the channel provides one.
            confidence: STT language confidence.

        Returns:
            The agent's reply.
        """
        if sess.ended:
            return Reply(self._say(sess, "closing"), sess.phase, sess.language, end=True)
        if not text.strip():
            return self.handle_silence(sess)
        sess.silence_count = 0
        sess.brief = self.call_brief(sess)
        self._log(sess, "retailer", text, [])
        if sess.pending is None or sess.pending.kind not in ("brand_qty", "choose_sku"):
            sess.context_skus = []
        reply = self._drain_queue(sess, self._handle(sess, text.strip(), language, confidence))
        reply = self._vary(sess, self._maybe_suggest(sess, reply))
        if reply.text:
            self._log(sess, "agent", reply.text, reply.moves)
        if reply.end:
            self._finish(sess)
        return reply

    def _vary(self, sess: Session, reply: Reply) -> Reply:
        """Rotate a closing prompt that the agent said at the end of its previous turn too ("और कुछ?" twice).

        Decision: rotate 2-3 hand-written variants of the common prompts (``VARIANTS``), over letting the LLM
        rephrase them, because these prompts follow state changes whose wording must stay exact and instant; only
        variants with a native template in the call language are used (no English fallback mid-sentence).

        Args:
            sess: The call (its transcript so far, before this reply is logged).
            reply: The reply about to be said.

        Returns:
            The reply, with its closing prompt swapped for the next variant when it would repeat.
        """
        if not reply.text:
            return reply
        prev = next((t["text"] for t in reversed(sess.turns) if t["role"] == "agent"), "")
        for keys in VARIANTS.values():
            usable = [k for k in keys if k == keys[0] or has_template(sess.language, k)]
            if len(usable) < 2:
                continue
            lines = [self._say(sess, k) for k in usable]
            tail = next((ln for ln in lines if reply.text.endswith(ln)), None)
            if tail is None:
                continue
            if not prev.endswith(tail):
                return reply
            nxt = lines[(lines.index(tail) + 1) % len(lines)]
            return Reply(reply.text[:-len(tail)] + nxt, reply.phase, reply.language, reply.moves, reply.events,
                         reply.end)
        return reply

    def handle_silence(self, sess: Session) -> Reply:
        """The retailer said nothing after the agent's line (E31): re-prompt, then book a retry and close politely.

        The voice channel calls this after ``endpointing.no_response_s`` of silence; the text simulator calls it for an
        empty turn. Silence 1 and 2 (``understanding.max_silence_reprompts``) get "hello, can you hear me?" plus the
        pending question; the next one books an automatic retry (reason ``no_response``) and ends the call with outcome
        ``NO_RESPONSE``. An open cart is kept as a draft that the retry call offers to resume (E44).

        Decision: a silence ladder separate from the understanding ladder (E53), over counting silence as an unclear
        turn, because silence usually means a dropped line or a busy shop, which deserves a retry, not a hand-off to a
        person for "low understanding".

        Args:
            sess: The call.

        Returns:
            The re-prompt, or the closing line (``end=True``). REQ: E31, E44.
        """
        if sess.ended:
            return Reply("", sess.phase, sess.language, end=True)
        if sess.text_channel:
            # A typed conversation has no "can you hear me?": an empty message is ignored and nothing is booked.
            return Reply("", sess.phase, sess.language)
        sess.silence_count += 1
        self._log(sess, "retailer", "(silence)", ["silence"])
        if sess.silence_count > self.s.understanding.max_silence_reprompts:
            task = self._book_retry(sess, "no_response")
            reply = self._end(sess, "NO_RESPONSE", "silence_end", ["schedule_callback", "close"])
            if task is not None:
                reply.events.append({"tool": "schedule_callback", "due_at": task.due_at, "reason": "no_response"})
        else:
            reply = self._silence_reprompt(sess, "silence_1" if sess.silence_count == 1 else "silence_2")
        self._log(sess, "agent", reply.text, reply.moves)
        if reply.end:
            self._finish(sess)
        return reply

    def close_dropped(self, sess: Session, *, retry: bool = True) -> None:
        """Close a call that was cut off before the agent closed it: hang-up, lost connection, timeout (E44).

        The open cart is stored as a ``NOT_PLACED`` draft and never confirmed; stock holds are released. When the
        retailer had been reached (identity verified) and the call simply dropped, an automatic retry is booked inside
        the retailer's window; that next call offers to resume the draft (``_find_resume``). A call whose outcome was
        already decided (a refusal, a callback, an order) keeps it and gets no retry.

        Args:
            sess: The call (ignored when the engine already ended it).
            retry: False when the operator ended the call on purpose (a console hang-up is not a drop).
        """
        if sess.ended:
            return
        sess.outcome = sess.outcome or "DROPPED"
        sess.ended, sess.pending = True, None
        if retry and sess.outcome == "DROPPED" and sess.phase != "OPENING":
            self._book_retry(sess, "call_dropped")
        self._finish(sess)

    def close_failed(self, sess: Session, reason: str = "speech_outage") -> None:
        """Close a call the system could not carry: every speech provider failed, so the retailer heard nothing.

        Decision: a ``system_failure`` escalation with a callback owned by a person, over the silence ladder's
        ``NO_RESPONSE`` outcome and automatic retry, because the retailer did not fail to answer: our side failed, so a
        person should look at it before the shop is called again. The open cart is kept as a draft (never confirmed).

        Args:
            sess: The call (ignored when it already ended).
            reason: What failed, written into the escalation summary (``speech_outage``, ``tts_outage`` ...).
        """
        if sess.ended:
            return
        self._escalate(sess, "system_failure", "normal", [f"The call could not continue: {reason}."],
                       callback_owner="human")
        sess.outcome, sess.phase, sess.pending, sess.ended = "SYSTEM_FAILURE", "CLOSE", None, True
        self._finish(sess)

    # ================================================================== the turn pipeline
    def _handle(self, sess: Session, text: str, language: str | None, confidence: float | None) -> Reply:
        """Run the five stages described in the module docstring and stop at the first that answers.

        Args:
            sess: The call.
            text: The retailer's final transcript, stripped.
            language: Language code reported by the STT for this turn (None in text mode: the local detector runs).
            confidence: The STT's language confidence (None in text mode).

        Returns:
            The agent's reply; a polite repeat request when the turn is empty.
        """
        if not text:
            return self._unclear(sess)
        moves: list[str] = []
        explicit = U.asks_language(text)
        detected, conf = self._detect(text, language, confidence)
        if explicit is not None and explicit not in SUPPORTED_LANGUAGES:
            explicit = None
        if sess.policy.update(text, detected, conf, explicit):
            sess.cart.language = sess.language
            moves.append("switch_language")
            if explicit and self._only_language_request(text):
                return self._reprompt(sess, ["switch_language"], prefix="language_switched")
        # ---- global interrupts (code-decided, every phase)
        # Opt-outs are split three ways (docs/adr/0023): a permanent opt-out is recorded at once; "not now" or any
        # request for a later call goes to the callback flow and is NEVER recorded as do-not-call; anything else is
        # adjudicated by the LLM's understanding check when available, else confirmed with a two-option question.
        in_dnc_question = sess.pending is not None and sess.pending.kind == "dnc_confirm"
        opt_out = U.opt_out_kind(text, text_channel=sess.text_channel)
        if opt_out == "permanent":
            return self._record_dnc(sess, text, "retailer asked", moves)
        if opt_out == "not_now" and not in_dnc_question:
            return self._not_now(sess, text, moves)
        if opt_out == "candidate" and not in_dnc_question:
            return self._opt_out_candidate(sess, text, moves)
        if U.wants_later_call(text) and not in_dnc_question \
                and resolve_sku(self.repo, text, sess.retailer_id).status not in ("RESOLVED", "AMBIGUOUS"):
            # "5 baje subah call karna" while an offer is open: a callback request, never a quantity of 5.
            when = self._resolve_when(sess, text)
            if when.when is not None and when.note != "any_time":
                return self._not_now(sess, text, moves)
            if parse_quantity(text).value is None and (U.is_not_now(text) or U.mentions_later(text)) \
                    and not re.search(r"\b(baaki|baki|baqi|rest)\b|बाकी|बाक़ी", U.fold(text)):
                # "Baaki baad mein" closes today's list (the rest later): the read-back path handles it, not a callback.
                # "Abhi mat, main baad mein baat karunga": not now, talk later -> ask when, whatever was pending.
                return self._not_now(sess, text, moves)
        if U.is_abusive(text):
            return self._abuse(sess, moves)
        # Decision: "are you a robot / a human?" before a request for a person, because "kya aap insaan ho?" asks
        # about the agent; answering it honestly beats escalating a request nobody made (E04).
        if U.asks_if_robot(text):
            return self._reprompt(sess, moves + ["answer_question"], prefix="robot_answer")
        if U.wants_human(text) and sess.phase != "OPENING":
            self._escalate(sess, "human_requested", "normal", ["Retailer asked to speak to a person."],
                           callback_owner="human")
            sess.phase = "ORDER_CAPTURE"
            return self._ask(sess, "continue_order", "human_ack", {}, moves + ["escalate"])
        pk = sess.pending.kind if sess.pending else None
        if sess.phase != "OPENING" and U.is_personal_share(text) and not self._has_order_line(sess, text) \
                and not U.refers_to_past_order(text):
            # Checked before complaints: "tabiyat kharab hai" is about the retailer, not a damaged product.
            return self._side_remark(sess, text, "personal_ack", moves + ["acknowledge"])
        if sess.phase != "OPENING" and pk not in ("complaint_sku", "complaint_qty") and U.is_complaint(text):
            # Decision: a complaint outranks every pending question and the order path, so "5 ki jagah 3 hi aaye"
            # is never read as an order for 3 or as a change to the current line (S3, CS06).
            return self._complaint(sess, text, moves)
        if pk != "identity" and U.asks_who(text):
            return self._reprompt(sess, moves + ["answer_question"], prefix="who_am_i")
        if U.wants_hold(text) and not self._has_order_line(sess, text) and parse_quantity(text).value is None:
            # "ruko, 15 karo" carries a value: it is a change, not "hold on" (S4).
            # "Ek minute", "hold karo": wait without acting; the pending question (a read-back too) stays open and a
            # bare "haan" afterwards is not taken as a confirmation (see _on_readback).
            if sess.pending is not None:
                sess.pending.data["held"] = True
            return Reply(self._say(sess, "hold_ack"), sess.phase, sess.language, moves + ["back_off"])
        if U.is_frustrated(text) and sess.phase != "OPENING":
            # Checked before a plain repeat request: "tum samajh nahi rahe ho" needs an apology and the cart, not
            # the same question again.
            return self._frustrated(sess, moves)
        if U.wants_repeat(text) and not self._has_order_line(sess, text) and not U.asks_for_this_call(text) \
                and not U.wants_repeat_all(text) and parse_quantity(text).value is None:
            # "Dobara bolo" / "samjha nahi": the retailer asked the agent to repeat, so the move is answer_question;
            # ask_repeat is kept for turns the agent did not understand, so the unclear-turn rate stays accurate.
            return self._reprompt(sess, moves + ["answer_question"])
        # ---- "X nahi Y" / "X ki jagah Y": always a quantity correction, never a refusal (checked before the
        # pending question, whose "nahi" rules would otherwise read it as a "no").
        out = self._replacement(sess, text, moves)
        if out is not None:
            return out
        # ---- questions the database answers (never a cart change), then off-topic requests
        out = self._data_question(sess, text, moves)
        if out is not None:
            return out
        # ---- pending question
        if sess.pending is not None:
            out = self._on_pending(sess, text, moves)
            if out is not None:
                return out
        # ---- phase rules
        out = self._phase_rules(sess, text, moves)
        if out is not None:
            return out
        # ---- LLM for open-ended turns
        return self._llm_turn(sess, text, moves)

    # ================================================================== pending questions
    def _on_pending(self, sess: Session, text: str, moves: list[str]) -> Reply | None:
        """Answer the agent's outstanding question; None when the turn is about something else.

        Each pending kind (identity, purpose, quantity, more, choose_sku, measure, sanity, homophone, new_value,
        offer, readback, callback, complaint, dnc_confirm, intent_confirm, repeat_all, resume) has its own small rule
        set. A turn that names another product or carries another intent falls through to the phase rules.

        Args:
            sess: The call; ``sess.pending`` is set.
            text: The retailer's words.
            moves: Moves taken so far this turn.

        Returns:
            The reply, or None to let the phase rules (and then the LLM) handle the turn.
        """
        p = sess.pending
        assert p is not None
        k = p.kind
        lang = sess.language
        if k == "identity":
            return self._on_identity(sess, text, moves)
        if k in ("purpose", "continue_order"):
            return self._on_purpose(sess, text, moves)
        if k == "brand_qty":
            return self._on_brand_qty(sess, text, moves)
        if k == "quantity":
            q = parse_quantity(text)
            if self._mentions_other_sku(sess, text, p.data["sku"]):
                sess.pending = None
                return None
            if p.data.get("boxes") and self._box_size(text):
                # E-13: the retailer gave the box size after the unit question ("ek box mein 12 hote hain").
                total = p.data["boxes"] * self._box_size(text)
                return self._ask(sess, "box_total", "box_total", {**self._names(sess, p.data["sku"]), "qty": total},
                                 moves + ["clarify"], data={"sku": p.data["sku"], "qty": total})
            if p.data.get("max") and q.value is None and (U.is_confirmation(text, lang) or re.search(
                    r"jitna hai|jitne hai|sab|saare|sare|all of|जितना है|जितने हैं|सब|सारे", U.fold(text))):
                sess.pending = None  # "jitne hain utne bhej do" after the stock line: the units in stock
                return self._apply(sess, p.data["sku"], p.data["max"], "set", p.data.get("source", "retailer"), text,
                                   moves)
            if q.value is None and self.llm is not None and U.states_shelf_count(text):
                # "Livon abhi bhi thoda pada hai": a remark about the shelf, not a vague quantity ("thoda"); the LLM
                # answers it from the context pack and the quantity question stays open.
                return None
            if q.value is not None or q.reason in ("MULTI_UNIT", "HOMOPHONE", "FRACTION", "RANGE") \
                    or is_same_as_last_time(text) or is_vague_quantity(text):
                sess.pending = None
                return self._order_line(sess, text, sku=p.data["sku"], moves=moves,
                                        source=p.data.get("source", "retailer"))
            if U.is_done(text) or U.is_refusal(text) or U.declines_offer(text) \
                    or (U.is_negative(text) and not U.is_affirmative(text, lang)):
                sess.pending = None  # the retailer does not want this one after all
                sess.declined.add(p.data["sku"])
                if sess.cart.lines:
                    return self._next_after_capture(sess, moves)
                return self._ask(sess, "order", "ask_order", {}, moves + ["back_off"])
            if U.asks_price(text):
                # "Livon ka rate badh gaya kya?" while a quantity is asked: answer the price, then ask again.
                return self._reprompt(sess, moves + ["answer_question"], prefix="price_answer",
                                      prefix_values=self._price_values(p.data["sku"]))
            if self.llm is not None and len(text.split()) >= 4:
                # Decision: a full sentence with no number is something else (a remark, a question, a shelf note),
                # so it goes on to the phase rules and the LLM with the context pack, over a clarify that repeats
                # "kitne bhejoon?" word for word (live calls). The quantity question stays pending.
                return None
            return self._clarify_again(sess, "quantity", moves)
        if k == "box_total":
            if U.is_confirmation(text, lang):
                sess.pending = None
                return self._apply(sess, p.data["sku"], p.data["qty"], "set", "retailer", text, moves)
            q = parse_quantity(text)
            if q.value is not None and not q.needs_clarification:
                sess.pending = None
                return self._apply(sess, p.data["sku"], q.value, "set", "retailer", text, moves)
            return self._clarify_again(sess, "quantity", moves)
        if k in ("more", "order"):
            return self._on_more(sess, text, moves)
        if k == "choose_sku":
            cands = p.data["candidates"]
            idx = U.selection_index(text, len(cands))
            # Decision: resolve the answer among the options just offered (and the brand already said), over a fresh
            # resolution, so "500 ml wala" or "coconut oil wala" picks one of them (Part D, E-24).
            res = resolve_sku(self.repo, text, sess.retailer_id, context_skus=set(cands))
            chosen = cands[idx] if idx is not None else (res.sku if res.sku in cands else None)
            if chosen is None and res.status == "AMBIGUOUS":
                narrowed = [c for c in res.candidates if c in cands]
                chosen = narrowed[0] if len(narrowed) == 1 else None
            brands = {self.repo.product(c).brand for c in cands}
            if chosen is None and len(brands) == 1:
                # E49: the retailer picked a pack of the same brand that was not among the three named ("500 ml wala"
                # after "200 ml, Aloe Vera 200 ml or Hair Cream?"): resolve it within that brand, over repeating the
                # same three options, because the question was only a shortlist of the brand's packs.
                brand = next(iter(brands))
                fresh = resolve_sku(self.repo, text if brand.lower() in text.lower() else f"{brand} {text}",
                                    sess.retailer_id)
                if fresh.sku and self.repo.product(fresh.sku).brand == brand:
                    chosen = fresh.sku
            if chosen is None:
                if U.is_negative(text) or U.is_refusal(text) or U.declines_offer(text):
                    sess.pending = None
                    nxt = self._ask(sess, "more", "anything_else", {}, moves) if sess.cart.lines \
                        else self._ask(sess, "order", "ask_order", {}, moves)
                    return Reply(f"{self._say(sess, 'decline_ack')} {nxt.text}", sess.phase, sess.language,
                                 nxt.moves + ["back_off"])
                return self._clarify_again(sess, "sku", moves)
            sess.pending = None
            offer_kind = p.data.get("offer_kind")
            if offer_kind and chosen != cands[0]:
                # "15 for which?" -> "Livon": the number replaces the retailer's own line (S4) and the suggestion
                # (always the first option) is declined; no second "total or more?" question.
                q_first = parse_quantity(p.data.get("qty_text", ""))
                self._offer_outcome(sess, cands[0], offer_kind, "declined")
                sess.declined.add(cands[0])
                sess.context_sku = chosen
                if q_first.value is not None:
                    return self._apply(sess, chosen, q_first.value, "set", "retailer", p.data.get("qty_text", ""),
                                       moves)
            q_now = parse_quantity(text)
            qty_text = text if q_now.value is not None and not self._is_pack_number(chosen, q_now.value, text) \
                else p.data.get("qty_text", "")
            q0 = parse_quantity(qty_text)
            if qty_text and q0.value is not None and self._is_pack_number(chosen, q0.value, qty_text):
                # E-24: "Parachute 500 bhejo" -> "500 ml wala": the 500 was the pack, not a count of 500 bottles.
                qty_text = ""
            return self._order_line(sess, qty_text, sku=chosen, moves=moves)
        if k == "measure":
            idx = U.selection_index(text, 2)
            if idx is not None or U.is_confirmation(text, lang):
                sku = p.data["candidates"][idx or 0]
                qty = p.data["n_small"] if sku == p.data["small"] else p.data["n_big"]
                sess.pending = None
                return self._apply(sess, sku, qty, "set", "retailer", text, moves)
            res = resolve_sku(self.repo, text, sess.retailer_id, context_skus=set(p.data["candidates"]))
            if res.sku:
                sess.pending = None
                small = res.sku == p.data["small"]
                q = parse_quantity(text)
                qty = q.value if q.value is not None else (p.data["n_small"] if small else p.data["n_big"])
                return self._apply(sess, res.sku, qty, "set", "retailer", text, moves)
            return self._clarify_again(sess, "measure", moves)
        if k == "sanity":
            q = parse_quantity(text)
            sku = p.data["sku"]
            if q.value is not None and q.value != p.data["qty"] and not q.needs_clarification:
                sess.pending = None
                return self._apply(sess, sku, q.value, "set", "retailer", text, moves)
            guess = p.data.get("guess")
            if guess and U.is_confirmation(text, lang) and q.value is None:
                sess.pending = None  # "15 kehna tha?" -> "haan": the likely number
                return self._apply(sess, sku, guess, "set", "retailer", text, moves)
            if (U.is_confirmation(text, lang) and not guess) or q.value == p.data["qty"]:
                # The large number is confirmed: only now is it checked against the stock (I5 before I2).
                sess.pending = None
                return self._apply(sess, sku, p.data["qty"], "set", "retailer", text, moves, sanity_confirmed=True)
            if U.is_negative(text):
                sess.cart.apply(sku, 0, "remove")
                return self._ask(sess, "quantity", "ask_quantity", self._names(sess, sku), moves + ["clarify"],
                                 data={"sku": sku})
            return self._clarify_again(sess, "quantity", moves)
        if k == "homophone":
            q = parse_quantity(text)
            alts = p.data["alternatives"]
            if len(alts) == 1 and U.is_confirmation(text, lang) and q.value is None:
                sess.pending = None  # "20 बोला?" -> "haan"
                return self._apply(sess, p.data["sku"], alts[0], "set", "retailer", text, moves)
            if q.value in alts or (q.value is not None and not q.needs_clarification):
                sess.pending = None
                return self._apply(sess, p.data["sku"], q.value, "set", "retailer", text, moves)
            return self._clarify_again(sess, "quantity", moves)
        if k == "new_value":
            sku, new = p.data["sku"], p.data["new"]
            choice = U.new_value_choice(text)
            if choice == "add":
                sess.pending = None
                return self._apply(sess, sku, new, "add", "retailer", text, moves)
            if choice == "set" or U.is_confirmation(text, lang):
                sess.pending = None
                return self._apply(sess, sku, new, "set", "retailer", text, moves)
            q = parse_quantity(text)
            if q.value is not None and not q.needs_clarification:
                sess.pending = None
                return self._apply(sess, sku, q.value, "set", "retailer", text, moves)
            return self._clarify_again(sess, "quantity", moves)
        if k == "offer":
            return self._on_offer(sess, text, moves)
        if k == "readback":
            return self._on_readback(sess, text, moves)
        if k in ("callback_time", "callback_offer"):
            return self._on_callback(sess, text, moves)
        if k == "complaint_sku":
            cands = p.data["candidates"]
            idx = U.selection_index(text, len(cands))
            res = resolve_sku(self.repo, text, sess.retailer_id)
            sku = cands[idx] if idx is not None else (res.sku if res.sku in cands else None)
            if sku is None and res.status == "AMBIGUOUS":
                inter = [c for c in res.candidates if c in cands]
                sku = inter[0] if len(inter) == 1 else None
            if sku is None:
                return self._clarify_again(sess, "complaint_sku", moves)
            sess.pending = None
            return self._complaint_for(sess, sku, moves, p.data.get("text", ""))
        if k == "complaint_qty":
            q = parse_quantity(text)
            reported = q.value if q.value is not None else (0 if U.is_negative(text) else None)
            if reported is None:
                return self._clarify_again(sess, "complaint_qty", moves)
            sess.pending = None
            return self._log_complaint(sess, p.data, reported, text, moves)
        if k == "dnc_confirm":
            # "No more calls at all, or another time?": a later time or "kisi aur samay" is a callback; a clear
            # "band karo" / "mat karna" records the opt-out; a bare "haan" (which option?) is asked once more as a
            # plain yes/no before anything is recorded.
            when = self._resolve_when(sess, text)
            if U.wants_later_call(text) or U.opt_out_kind(text) == "not_now" \
                    or (when.when is not None and when.note != "any_time"):
                sess.pending = p.data.get("previous")
                return self._not_now(sess, text, moves)
            if U.picks_permanent_opt_out(text) or (p.data.get("asked_yes") and U.is_confirmation(text, lang)):
                return self._record_dnc(sess, text, "confirmed opt-out", moves)
            if U.is_confirmation(text, lang) and not p.data.get("asked_yes"):
                return self._ask(sess, "dnc_confirm", "dnc_confirm_yes", {}, moves + ["clarify"],
                                 data={**p.data, "asked_yes": True})
            # Not an opt-out after all: go back to the question the retailer was answering.
            sess.pending = p.data.get("previous")
            if sess.phase == "OPENING":
                r = self.repo.retailer(sess.retailer_id)
                return self._ask(sess, "identity", "identity_retry", {"shop": r.retailer_name},
                                 moves + ["verify_identity"])
            if self._has_order_line(sess, text) or self._other_intent(text):
                return None
            if sess.pending is None:
                return self._ask(sess, "continue_order", "continue_order", {}, moves)
            return self._reprompt(sess, moves)
        if k == "cancel_check":
            # "So shall I place the order, or leave it?": a send word reads the order back for a proper yes; a no or
            # "rehne do" drops it (nothing reaches the OMS).
            if U.wants_drop_order(text) or U.wants_cancel_order(text) or (U.is_negative(text)
                                                                         and not U.has_go_verb(text)):
                return self._drop_order(sess, text, moves)
            if U.has_go_verb(text) or U.is_confirmation(text, lang):
                sess.pending = None
                return self._read_back(sess, moves)
            if self._has_order_line(sess, text) or self._other_intent(text):
                sess.pending = None
                return None
            return self._clarify_again(sess, "intent", moves)
        if k == "abuse_offer":
            # After the apology: a yes hands the retailer to a person; a no closes politely; else the call goes on.
            if U.wants_human(text) or self._accepts(text, lang) or U.is_affirmative(text, lang):
                self._escalate(sess, "human_requested", "normal",
                               ["Retailer accepted a call from a person after an abusive turn."],
                               callback_owner="human")
                return self._end(sess, "ESCALATED", "abuse_handoff", moves + ["escalate", "close"])
            if U.is_negative(text) or U.is_refusal(text) or U.is_done(text):
                return self._end(sess, "ESCALATED", "closing", moves + ["close"])
            sess.pending = p.data.get("previous")
            return None
        if k == "intent_confirm":
            return self._on_intent_confirm(sess, text, moves)
        if k == "repeat_all":
            return self._on_repeat_all(sess, text, moves)
        if k == "resume":
            return self._on_resume(sess, text, moves)
        return None

    # ================================================================== identity, purpose and the opening offers
    def _on_identity(self, sess: Session, text: str, moves: list[str]) -> Reply:
        """The answer to "am I speaking with {shop}?": nothing about the shop is said before a clear yes (CS15).

        "Wrong number" closes politely; "aap kaun?" is answered (name, company, purpose) and the question asked again;
        a hedge ("ho sakta hai") or an unclear answer is asked again once; a no or a second failed attempt closes as
        WRONG_PARTY with no history disclosed.

        Args:
            sess: The call; ``sess.pending`` is the identity question.
            text: The retailer's answer.
            moves: Moves taken so far this turn.

        Returns:
            The purpose line (identity verified), the re-asked question, or the polite close. REQ: CS15, E01.
        """
        r = self.repo.retailer(sess.retailer_id)
        if U.is_wrong_number(text):
            return self._end(sess, "WRONG_PARTY", "wrong_party", moves + ["close"])
        if U.asks_who(text) and sess.who_answers < 2:
            sess.who_answers += 1
            ask = self._ask(sess, "identity", "identity_retry", {"shop": r.retailer_name},
                            moves + ["answer_question", "verify_identity"])
            return Reply(f"{self._say(sess, 'who_am_i')} {ask.text}", ask.phase, ask.language, ask.moves)
        if self._identity_yes(sess, text):
            sess.pending = None
            return self._identity_verified(sess, text, moves)
        sess.identity_attempts += 1
        if (U.is_negative(text) and not U.is_hedge(text)) or sess.identity_attempts >= 2:
            return self._end(sess, "WRONG_PARTY", "wrong_party", moves + ["close"])
        return self._ask(sess, "identity", "identity_retry", {"shop": r.retailer_name}, moves + ["verify_identity"])

    def _identity_yes(self, sess: Session, text: str) -> bool:
        """True when the identity answer is a clear yes or a go-ahead ("haan ji", "ji boliye", "speaking").

        Decision: hedges and "who is this?" never verify, over accepting any yes-word, because "हो सकता है, आप कौन?"
        (maybe, who's this?) unlocked the purchase history before; a yes followed by "busy" or "not now" still
        verifies, because "haan ji, par abhi time nahi hai" confirms the shop and declines only the time.

        Args:
            sess: The call (its language selects the yes-words).
            text: The retailer's answer.

        Returns:
            Whether the shop's identity is confirmed.
        """
        lang = sess.language
        if U.is_hedge(text) or U.asks_who(text) or U.is_wrong_number(text):
            return False
        if U.is_affirmative(text, lang) or U.is_go_ahead(text, lang):
            return True
        return U.has_yes_word(text, lang) and (U.is_busy(text) or U.is_refusal(text) or U.is_complaint(text))

    def _on_purpose(self, sess: Session, text: str, moves: list[str]) -> Reply | None:
        """The answer to "can we talk for two minutes?" (or "shall I take today's order?" after a hand-off).

        A go-ahead gets the proactive offer of the purpose SKU with its suggested quantity; "<brand> ka stock kam
        hai" gets the brand's last quantities (Part D); "aap hi bata do" gets the usual-order proposal; "aur kya hai
        naya?" gets a suggestion; a named product goes to the order path; a no is accepted at once (CS09).

        Args:
            sess: The call; ``sess.pending`` is ``purpose`` or ``continue_order``.
            text: The retailer's words.
            moves: Moves taken so far this turn.

        Returns:
            The reply, or None when the phase rules should take the turn (busy, an order line, other intents).
        """
        p = sess.pending
        assert p is not None
        lang = sess.language
        named = self._has_order_line(sess, text)
        if U.is_busy(text) and not named:
            return None  # the busy rule books the callback
        if p.kind == "purpose":
            level = U.stock_statement(text)
            if level is not None and parse_quantity(text).value is None:
                sess.pending, sess.phase = None, "ORDER_CAPTURE"
                return self._stock_remark(sess, text, level, moves)
            if not named and U.wants_suggestion(text):
                sess.pending, sess.phase = None, "ORDER_CAPTURE"
                return self._propose_repeat_all(sess, moves)
            if not named and U.asks_what_else(text):
                # E-28: "aur kya hai naya?" before any order is a request for a suggestion, never the end of the call.
                sess.pending, sess.phase = None, "ORDER_CAPTURE"
                offer = self._offer_cross_sell(sess, moves)
                if offer is not None:
                    sess.done_offer_made = True
                    return offer
                return self._purpose_offer(sess, moves)
            if not named and is_same_as_last_time(text) and sess.purpose_sku:
                sess.pending, sess.phase = None, "ORDER_CAPTURE"
                return self._order_line(sess, text, sku=sess.purpose_sku, moves=moves)
        if named or U.wants_repeat_all(text):
            sess.pending, sess.phase = None, "ORDER_CAPTURE"
            return None
        if U.is_refusal(text) or (U.is_negative(text) and not U.is_affirmative(text, lang)):
            return self._refusal(sess, moves, text)
        # "Wahi bhej do" ("send that") at the purpose question is consent too: the offer then names the quantity.
        if U.is_go_ahead(text, lang) or U.is_affirmative(text, lang) \
                or (U.has_go_verb(text) and not U.is_question(text) and not U.defers(text)):
            sess.pending, sess.phase = None, "ORDER_CAPTURE"
            if p.kind == "purpose":
                return self._purpose_offer(sess, moves)
            return self._ask(sess, "order", "ask_order", {}, moves + ["ask_quantity"])
        return None

    def _purpose_offer(self, sess: Session, moves: list[str]) -> Reply:
        """The proactive offer after a go-ahead: "Livon Serum 50 ml ke 10 bhej doon?" (FR-05, FR-06).

        Decision: propose the most-due SKU with its suggested quantity (BUSINESS_LOGIC.md section 5), over an open
        "what should I send?", because the agent then explains how much to order from the retailer's own history,
        and a retailer who wants something else simply says so.

        Args:
            sess: The call (``purpose_sku`` and ``purpose_qty`` set by ``_identity_verified``).
            moves: Moves taken so far this turn.

        Returns:
            The offer (pending ``offer`` of kind ``purpose``), or the open order question when there is no purpose SKU
            in stock or the language has no template for the offer.
        """
        sku, qty = sess.purpose_sku, sess.purpose_qty
        if sku and qty and sku not in sess.cart.lines and sess.cart.available(sku) > 0 \
                and has_template(sess.language, "purpose_offer"):
            qty = min(qty, sess.cart.available(sku))
            sess.context_sku = sku
            sess.offered.add(sku)
            self._record("RecommendationEvent", sess, RecommendationEvent(
                retailer_id=sess.retailer_id, call_id=sess.call_id, sku_id=sku, kind="replenishment",
                reason_code="PURPOSE_DUE"))
            return self._ask(sess, "offer", "purpose_offer", {**self._names(sess, sku), "qty": qty},
                             moves + ["recommend_replenishment"],
                             data={"sku": sku, "qty": qty, "kind": "purpose", "source": "recommendation"})
        return self._ask(sess, "order", "ask_order", {}, moves + ["ask_quantity"])

    def _stock_remark(self, sess: Session, text: str, level: str, moves: list[str]) -> Reply | None:
        """A stated shelf level: "Parachute ka stock thoda kam hai", "Livon to abhi pada hai", "stock kam hai".

        "Low" for a brand or family the retailer buys in several packs gets the last quantities of up to two of those
        packs and "how many this time?" (Part D); for one SKU, "noted" and a quantity question. "Enough" is recorded
        (no pitch for that SKU this call: CS19) with a callback offer, or "anything else?" when the cart has lines.

        Args:
            sess: The call.
            text: The retailer's words.
            level: ``low`` or ``enough`` (``U.stock_statement``).
            moves: Moves taken so far this turn.

        Returns:
            The reply, or None when the remark names no product and there is none in focus.
        """
        res = resolve_sku(self.repo, text, sess.retailer_id)
        bought = {h.sku_id: h for h in self.repo.history(sess.retailer_id)}
        if res.status == "RESOLVED" and res.sku:
            skus = [res.sku]
        elif res.status in ("AMBIGUOUS", "MEASURE"):
            skus = list(res.candidates)
        else:
            focus = sess.context_sku or sess.purpose_sku
            skus = [focus] if focus else []
        if not skus:
            return None
        family_bought = [k for k in skus if k in bought]
        if level == "enough":
            targets = family_bought or skus[:1]
            for k in targets:
                self._record("RetailerStockNote", sess, RetailerStockNote(
                    retailer_id=sess.retailer_id, call_id=sess.call_id, sku_id=k, level="enough", utterance=text))
                sess.stock_full.add(k)
            if sess.cart.lines:
                return self._ask(sess, "more", "stock_noted", {}, moves + ["acknowledge"], then_key="anything_else")
            if U.mentions_call(text):
                # S6: "stock bhara hai, 10 din baad call karna": the time is already given, so it is booked at once,
                # over offering a callback and asking "when?" again.
                when = self._resolve_when(sess, text)
                if when.when is not None:
                    return self._book_callback(sess, text, when, "stocked up", moves + ["acknowledge"])
            return self._ask(sess, "callback_offer", "stock_noted", {}, moves + ["acknowledge"],
                             data={"reason": "stocked up"}, then_key="callback_offer")
        if len(skus) == 1 or len(family_bought) == 1:
            sku = skus[0] if len(skus) == 1 else family_bought[0]
            self._record("RetailerStockNote", sess, RetailerStockNote(
                retailer_id=sess.retailer_id, call_id=sess.call_id, sku_id=sku, level="low", utterance=text))
            sess.stock_full.discard(sku)
            return self._note_then_ask(sess, sku, moves)
        if len(family_bought) >= 2:
            return self._brand_history(sess, family_bought, bought, text, moves)
        opts = clarification_options(self.repo, res)
        return self._ask(sess, "choose_sku", "clarify_sku", {"options": self._join_options(sess, opts)},
                         moves + ["clarify"], data={"candidates": list(res.candidates[:3]), "qty_text": ""})

    def _brand_history(self, sess: Session, family: list[str], bought: dict[str, Any], text: str,
                       moves: list[str]) -> Reply:
        """"Aapne pichhli baar 500 ml ke 12 aur 200 ml ke 8 liye the. Is baar kitne?" (Part D).

        Up to two packs of the family the retailer buys: in stock first, then the most recent order, then the most
        due. Decision (D22): one "pichhli baar" sentence only when both packs were last ordered on the same date;
        otherwise each pack is said with its own "last time", because orders in the data are per SKU.

        Args:
            sess: The call.
            family: The family's SKUs the retailer has bought (two or more).
            bought: The retailer's history records by SKU.
            text: The retailer's words (stored on the stock notes).
            moves: Moves taken so far this turn.

        Returns:
            The history line with a pending ``brand_qty`` question over the named packs.
        """
        due = {st.record.sku_id: st.due_ratio for st in sku_states(self.repo, sess.retailer_id, sess.call_id)}
        in_stock = [k for k in family if sess.cart.available(k) > 0]
        by_date: dict[Any, list[str]] = {}
        for k in in_stock:
            by_date.setdefault(bought[k].order_date, []).append(k)
        shared = [ks for _, ks in sorted(by_date.items(), reverse=True) if len(ks) >= 2]
        if shared:
            # Decision: two packs from the same last order first, over the two most recent dates, because one
            # "pichhli baar ... aur ..." sentence is then true as said (D22) and matches how the brief's retailer
            # answers ("500 ml ke 15 aur 200 ml ke 10").
            pick = sorted(shared[0], key=lambda k: (-float(due.get(k, 0)), k))[:2]
        else:
            pick = sorted(family, key=lambda k: (sess.cart.available(k) <= 0, -bought[k].order_date.toordinal(),
                                                 -float(due.get(k, 0)), k))[:2]
        for k in pick:
            self._record("RetailerStockNote", sess, RetailerStockNote(
                retailer_id=sess.retailer_id, call_id=sess.call_id, sku_id=k, level="low", utterance=text))
            sess.stock_full.discard(k)
        prods = [self.repo.product(k) for k in pick]
        same_line = len({pr.product_name for pr in prods}) == 1
        same_date = bought[pick[0]].order_date == bought[pick[-1]].order_date
        key, line_key = ("brand_history_same", "brand_line_same") if same_date else \
            ("brand_history_each", "brand_line_each")
        parts = [self._say(sess, line_key, pack=pr.pack_size if same_line else pr.display_name,
                           qty=bought[pr.sku_id].last_qty, unit=unit_word(sess.language, pr.selling_unit))
                 for pr in prods]
        joiner = {"hi-IN": " और ", "en-IN": " and ", "ta-IN": ", "}.get(sess.language, ", ") if same_date else ", "
        sess.context_skus = list(pick)
        sess.context_sku = None
        return self._ask(sess, "brand_qty", key, {"lines": joiner.join(parts)}, moves + ["acknowledge", "ask_quantity"],
                         data={"skus": list(pick)},
                         events=[{"tool": "get_last_order", "sku_id": k,
                                  "transaction_id": bought[k].transaction_id} for k in pick])

    def _on_brand_qty(self, sess: Session, text: str, moves: list[str]) -> Reply | None:
        """The answer to the brand-history question: quantities for the packs just named.

        "500 ml ke 15 aur 200 ml ke 10" resolves each part among the named packs; "dono ke 10" puts 10 on each;
        "pichhli baar jitna" repeats each last quantity; a bare number asks which pack.

        Args:
            sess: The call; ``sess.pending`` is the ``brand_qty`` question.
            text: The retailer's answer.
            moves: Moves taken so far this turn.

        Returns:
            The captured lines, a clarification, or None when the retailer moved on to something else.
        """
        p = sess.pending
        assert p is not None
        skus = list(p.data["skus"])
        sess.context_skus = skus
        q = parse_quantity(text)
        if (is_same_as_last_time(text) or (BOTH_WORDS.search(U.fold(text)) and q.value is not None)) \
                and not self._names_other_product(sess, text, skus):
            sess.pending = None
            qty_for = {k: (self._last_qty(sess, k) or 0) if is_same_as_last_time(text) else q.value for k in skus}
            notes, events = self._apply_lines(sess, [(k, n) for k, n in qty_for.items() if n], text)
            lines = " ".join(self._say(sess, "line_added", **self._names(sess, e["sku_id"]), qty=e["qty"])
                             for e in events)
            sess.pending = Pending("more", prompt_key="anything_else")
            return Reply(" ".join([lines, *notes, self._say(sess, "anything_else")]).strip(), sess.phase,
                         sess.language, moves + ["acknowledge"], events)
        if self._has_order_line(sess, text) or q.value is not None or q.measures:
            sess.pending = None
            return self._order_line(sess, text, moves=moves)
        if U.is_negative(text) or U.is_refusal(text) or U.declines_offer(text):
            sess.pending = None
            ask = self._ask(sess, "order", "ask_order", {}, moves + ["back_off"])
            return Reply(f"{self._say(sess, 'decline_ack')} {ask.text}", ask.phase, ask.language, ask.moves)
        if self._other_intent(text):
            sess.pending = None
            return None
        return self._clarify_again(sess, "quantity", moves)

    def _names_other_product(self, sess: Session, text: str, skus: list[str]) -> bool:
        """True when the words resolve to a product outside the ones just named.

        Args:
            sess: The call.
            text: The retailer's words.
            skus: The products just named.

        Returns:
            Whether a different product was named.
        """
        res = resolve_sku(self.repo, text, sess.retailer_id)
        return res.status == "RESOLVED" and res.sku not in skus

    def _on_more(self, sess: Session, text: str, moves: list[str]) -> Reply | None:
        """The answer to "anything else?" (pending ``more``) or "what should I send today?" (pending ``order``).

        Rule order: "bas" / "aur kuch nahi chahiye" (done, checked before refusal: E-27); "total kitna hua?"; a named
        product or another intent goes to the phase rules; a bare number changes the line just captured (S4), never
        a product the retailer declined, and asks which line when several could be meant; a no at "what should I
        send?" is a refusal; a no at "anything else?" ends the list; "suggest karo" proposes the usual order.

        Args:
            sess: The call.
            text: The retailer's words.
            moves: Moves taken so far this turn.

        Returns:
            The reply, or None to let the phase rules (and then the LLM) take the turn.
        """
        p = sess.pending
        assert p is not None
        lang = sess.language
        q = parse_quantity(text)
        named = self._has_order_line(sess, text)
        p = sess.pending
        if p is not None and p.prompt_key in ("what_to_change", "what_to_change_2") and sess.cart.lines \
                and not named and q.value is None:
            # E24: "kya badalna hai?" after a "no" at the read-back. "Kuch nahi, mat karo" / "rehne do" / "cancel"
            # means do not place the order; a bare "kuch nahi" (nothing to change? or nothing at all?) is asked once.
            if U.wants_drop_order(text) or U.wants_cancel_order(text):
                return self._drop_order(sess, text, moves)
            if U.says_nothing_else(text) or U.is_refusal(text) or U.is_done(text):
                return self._ask(sess, "cancel_check", "cancel_check", {}, moves + ["clarify"])
        if (U.is_done(text) or U.rest_later(text)) and not named and q.value is None:
            sess.pending = None
            if not sess.cart.lines:
                return self._refusal(sess, moves, text)
            return self._next_after_capture(sess, moves)
        if U.asks_total(text) and not named and q.value is None and sess.cart.lines:
            return self._total_answer(sess, moves)
        if named or self._other_intent(text):
            sess.pending = None
            return None
        if q.value is not None or q.reason in ("RANGE", "HOMOPHONE"):
            target = self._bare_number_target(sess)
            if target is not None:
                sess.pending = None
                return self._order_line(sess, text, sku=target, moves=moves)
            if len(sess.cart.lines) > 1:
                cands = list(sess.cart.lines)[-3:]
                opts = [self.repo.product(k).display_name for k in cands]
                return self._ask(sess, "choose_sku", "which_line", {"options": self._join_options(sess, opts)},
                                 moves + ["clarify"], data={"candidates": cands, "qty_text": text})
        if U.wants_suggestion(text):
            sess.pending, sess.phase = None, "ORDER_CAPTURE"
            return self._propose_repeat_all(sess, moves)
        if U.is_negative(text) and not U.is_affirmative(text, lang) or U.declines_offer(text):
            sess.pending = None
            if not sess.cart.lines:
                return self._refusal(sess, moves, text)
            return self._next_after_capture(sess, moves)
        if U.wants_more_items(text):
            return self._reopen_list(sess, moves)  # "kuch aur" / "aur add karo": checked before the request verb
        if U.has_go_verb(text) and sess.cart.lines and not U.is_question(text) \
                and p.prompt_key != "what_to_change":
            # "Bhej do" / "likh lo" to "anything else?" (nothing named, no number, no other intent): send what is in
            # the cart. Decision: the list is complete over asking again, because the request verb has no new item
            # to apply to; the read-back still asks for an explicit yes before anything is placed (I6).
            sess.pending = None
            return self._next_after_capture(sess, moves)
        if U.is_affirmative(text, lang) or U.is_go_ahead(text, lang):
            if sess.cart.lines and re.search(r"confirm|कन्फर्म|place", U.fold(text)):
                sess.pending = None  # "haan confirm": the retailer is done; go to the suggestion or the read-back
                return self._next_after_capture(sess, moves)
            if sess.cart.lines and p.kind == "order":
                # A second bare "haan" with nothing named: the list is complete; read back instead of asking again.
                sess.pending = None
                return self._read_back(sess, moves)
            # "Haan" to "what should I change?" asks for the change; to "anything else?" asks what to add.
            key = "what_to_change" if p.prompt_key == "what_to_change" else "ask_order"
            return self._ask(sess, "order", key, {}, moves + ["ask_quantity"])
        return None

    def _reopen_list(self, sess: Session, moves: list[str]) -> Reply:
        """"Kuch aur" / "ek aur cheez": go back to taking lines and ask what to add (nothing is confirmed).

        Args:
            sess: The call.
            moves: Moves taken so far this turn.

        Returns:
            "Sure, what else shall I add?" (pending ``order``); a later "bas" reads the order back again.
            REQ: FR-09, E-57, I6.
        """
        sess.pending = None
        sess.phase = "ORDER_CAPTURE"
        return self._ask(sess, "order", "add_more", {}, moves + ["ask_quantity"])

    def _bare_number_target(self, sess: Session) -> str | None:
        """The cart line a bare number refers to ("15 kar do" after a line): S4, E-1.

        Args:
            sess: The call.

        Returns:
            The line just discussed when it is in the cart and was not declined; the only line when there is exactly
            one; otherwise None (the agent asks which line).
        """
        if sess.context_sku in sess.cart.lines and sess.context_sku not in sess.declined:
            return sess.context_sku
        if len(sess.cart.lines) == 1:
            return next(iter(sess.cart.lines))
        return None

    def _total_answer(self, sess: Session, moves: list[str]) -> Reply:
        """"Total kitna hua?": the cart total from code, then the pending question again (E-30).

        Args:
            sess: The call (cart lines exist).
            moves: Moves taken so far this turn.

        Returns:
            The total and the re-asked question.
        """
        total = sum(ln.quantity * self.repo.product(k).billing_price_inr for k, ln in sess.cart.lines.items())
        return self._reprompt(sess, moves + ["answer_question"], prefix="total_answer", prefix_values={"total": total})

    def _maybe_suggest(self, sess: Session, reply: Reply) -> Reply:
        """Replace the first "anything else?" after a captured order turn with the call's single suggestion.

        Decision: the suggestion follows the first captured order turn (as in the brief's illustrative dialogue:
        the retailer orders Parachute, the agent suggests Saffola Gold, then reads the order back), over waiting for
        "bas", because the retailer hears it while the order is still open and can say yes in one word. It is made
        at most once per call, never after a refusal or a complaint, and never while items are still queued.

        Args:
            sess: The call.
            reply: The reply computed for this turn.

        Returns:
            The reply with the suggestion appended, or unchanged.
        """
        if reply.end or sess.done_offer_made or sess.refused or sess.complaint_logged or sess.queued_lines:
            return reply
        if sess.pending is None or sess.pending.kind != "more" or not sess.cart.lines:
            return reply
        if not any(e.get("tool") == "update_order_line" and e.get("qty") for e in reply.events):
            return reply
        more = self._say(sess, "anything_else")
        if not reply.text.endswith(more):
            return reply
        offer = self._offer_cross_sell(sess, reply.moves) or self._offer_replenishment(sess, reply.moves)
        if offer is None:
            return reply
        sess.done_offer_made = True
        head = reply.text[: -len(more)].rstrip()
        return Reply(f"{head} {self._say(sess, 'suggest_intro')} {offer.text}", offer.phase, offer.language,
                     offer.moves, reply.events + offer.events, offer.end)

    def _detect(self, text: str, language: str | None, confidence: float | None) -> tuple[str, float]:
        """The language of a turn for the switch rule (D14), from the STT label and the text itself.

        Decision: when the STT gives a language but no confidence (30 of 37 real transcripts), the local detector
        decides from the text, over treating the label as confidence 0 (which never switched) or 1 (Hinglish
        labelled en-IN flipped calls to English); an unsupported label (sd-IN, pa-IN) never switches. The rule lives
        in ``language.resolve_detection`` so the voice channel and the tests share one implementation.

        Args:
            text: The final transcript.
            language: The STT language code (None in text mode).
            confidence: The STT language confidence (None when not provided).

        Returns:
            (language code, confidence) for ``LanguagePolicy.update``; ``("und", 0.0)`` when undecided.
        """
        return resolve_detection(text, language, confidence, self.detector)
        if confidence is not None:
            return language, confidence
        local, local_conf = self.detector.detect(text)
        if local == language:
            return language, local_conf
        letters = [ch for ch in text if ch.isalpha()]
        native = sum(1 for ch in letters if ord(ch) >= 0x0900)
        if letters and native / len(letters) >= 0.3 and local in SUPPORTED_LANGUAGES:
            return local, local_conf
        return "und", 0.0

    @staticmethod
    def _box_size(text: str) -> int | None:
        """The units per box the retailer states after the unit question ("ek box mein 12 hote hain") (E-13).

        Args:
            text: The retailer's words.

        Returns:
            The number of units in one box, or None.
        """
        m = re.search(r"(?:box|dabba|dabbe|डिब्बा|डिब्बे|डब्बा|peti|पेटी|carton|case)\w*\s+(?:mein|me|main|में|of|has|"
                      r"per)?\s*(\d+)", normalise(text))
        if m:
            return int(m.group(1)) or None
        m = re.search(r"(\d+)\s+(?:pieces?|piece|पीस|bottle|बोतल)?\s*(?:per|ek|1|har)\s+(?:box|dabba|डिब्बा)",
                      normalise(text))
        return int(m.group(1)) if m else None

    def _is_pack_number(self, sku: str, value: int, text: str) -> bool:
        """True when a bare number is the pack size of the chosen SKU, not a count ("Parachute 500" -> 500 ml) (E-24).

        Args:
            sku: The chosen SKU.
            value: The number heard.
            text: The words it came from (a unit word after it makes it a count).

        Returns:
            Whether the number equals the SKU's pack amount and no unit word marks it as a count.
        """
        amount = self.repo.product(sku).pack_size.split()[0]
        return str(value) == amount and parse_quantity(text).unit_word is None

    # ================================================================== phase rules
    def _phase_rules(self, sess: Session, text: str, moves: list[str]) -> Reply | None:
        """Deterministic handling of the common intents after identity verification.

        Rule order: complaint; cancel the whole order; availability question ("X hai kya?"); busy; a callback
        request with a time ("kal 11 baje call karna"); refusal; competitor scheme; an order after a refusal (asked
        first: E58); credit; discount; "same as last time for everything" (E12); "aap hi bata do"; order summary;
        total; other shop; delivery; price objection; stated stock; price question; product question; order line;
        a bare number for the line in focus; "bas" (done); "aur kya hai?" (what else).

        Args:
            sess: The call.
            text: The retailer's words.
            moves: Moves taken so far this turn.

        Returns:
            The reply, or None when no rule applies (the turn then goes to the LLM).
        """
        if sess.phase == "OPENING":
            return None
        named = self._has_order_line(sess, text)
        q = parse_quantity(text)
        if U.is_complaint(text) and (U.refers_to_past_order(text) or not named):
            return self._complaint(sess, text, moves)
        if U.wants_cancel_order(text) and sess.cart.lines and self._removal_target(sess, text) is None:
            return self._cancel_order(sess, text, moves)
        if named and q.value is None and U.asks_availability(text):
            return self._availability(sess, text, moves)
        if not named and q.value is None and U.asks_availability(text) and U.is_question(text):
            # "Kitna bacha hai stock mein?" with no product: the product the call is about (the last line, else the
            # purpose SKU). Decision: answer for that product over "voice not clear", because the answer names it and
            # the retailer can correct it in the next turn; the reply never states a unit count (I2).
            focus = self._focus_sku(sess, text)
            if focus is not None:
                return self._availability_answer(sess, focus, moves)
        if U.is_busy(text) and not named:
            when = self._resolve_when(sess, text)
            if when.when is not None:
                return self._book_callback(sess, text, when, "busy", moves)
            return self._ask(sess, "callback_time", "busy", {}, moves + ["schedule_callback"],
                             data={"reason": "busy"})
        if U.mentions_call(text) and not named:
            # "Kal 11 baje call karna": a callback request with a time, also without a busy word (S6).
            when = self._resolve_when(sess, text)
            if when.when is not None:
                return self._book_callback(sess, text, when, "retailer request", moves)
        if U.is_refusal(text) and not named:
            return self._refusal(sess, moves, text)
        if U.mentions_competitor(text):
            self._record("MarketInsight", sess, MarketInsight(retailer_id=sess.retailer_id, call_id=sess.call_id,
                                                               kind="competitor", details=text))
            return self._reprompt(sess, moves + ["handle_objection"], prefix="insight_ack")
        if sess.refused and sess.phase == "NOT_INTERESTED" and self._is_order_request(sess, text):
            return self._confirm_intent_after_refusal(sess, text, moves)
        if U.wants_credit(text):
            # I7: credit and payment terms are never negotiated by the agent; a repeat goes to a person.
            sess.discount_requests += 1
            if sess.discount_requests >= 2:
                self._escalate(sess, "repeated_commercial_request", "normal",
                               ["Retailer repeated a discount/credit request after one refusal."])
            return self._reprompt(sess, moves + ["handle_objection"], prefix="credit_refuse")
        if U.wants_discount(text):
            sess.discount_requests += 1
            if sess.discount_requests >= 2:
                self._escalate(sess, "repeated_commercial_request", "normal",
                               ["Retailer repeated a discount/credit request after one refusal."])
            # Decision: "Parachute ke 10, discount milega?" keeps the line and refuses the discount in one reply,
            # over dropping the order words, because the retailer did ask for 10.
            line = self._order_line(sess, text, moves=moves) if named and q.value is not None else None
            price = self._last_price(sess)
            key = "discount_refuse" if price != "-" else "discount_refuse_generic"
            if line is not None:
                return Reply(f"{self._say(sess, key, price=price)} {line.text}", line.phase, line.language,
                             line.moves + ["handle_objection"], line.events, line.end)
            return self._reprompt(sess, moves + ["handle_objection"], prefix=key, prefix_values={"price": price})
        if (U.wants_repeat_all(text) or U.wants_suggestion(text)) and not named:
            sess.phase = "ORDER_CAPTURE"
            return self._propose_repeat_all(sess, moves)
        if U.wants_order_summary(text):
            return self._order_summary(sess, moves)
        if U.asks_total(text) and sess.cart.lines and not named:
            return self._total_answer(sess, moves)
        if U.mentions_other_shop(text):
            # Decision (E41): another outlet's order goes to a person, over adding it to this retailer's cart,
            # because the order JSON is bound to this Retailer_ID and its mapped distributor.
            self._escalate(sess, "other_shop", "normal", ["Retailer asked to order for another shop or branch."],
                           callback_owner="human")
            return self._ask(sess, "continue_order", "human_ack", {}, moves + ["escalate"])
        if U.asks_delivery(text) and q.value is None:
            # The agent never promises a delivery date (I7); a person calls back with the distributor's answer.
            self._escalate(sess, "unanswerable_query", "low", [f"Delivery question: {text}"])
            return self._reprompt(sess, moves + ["answer_question"], prefix="unanswerable")
        if U.is_price_objection(text):
            sku = self._focus_sku(sess, text)
            if sku:
                # E46: one data-backed answer (rate, MRP, margin) and no counter-offer; the pending question follows.
                return self._reprompt(sess, moves + ["handle_objection"], prefix="price_answer",
                                      prefix_values=self._price_values(sku))
        level = U.stock_statement(text)
        if level is not None and not q.value:
            out = self._stock_remark(sess, text, level, moves)
            if out is not None:
                return out
        if U.asks_price(text):
            sku = self._focus_sku(sess, text)
            if sku:
                return self._reprompt(sess, moves + ["answer_question"], prefix="price_answer",
                                      prefix_values=self._price_values(sku))
        if named and U.asks_sizes(text) and q.value is None:
            return self._pack_options(sess, text, moves)
        if named and U.is_question(text) and q.value is None:
            return self._product_question(sess, text, moves)
        if named:
            sess.phase = "ORDER_CAPTURE" if sess.phase in ("PURPOSE", "IDENTITY_VERIFIED") else sess.phase
            return self._order_line(sess, text, moves=moves)
        if (q.value is not None or q.reason in ("RANGE", "HOMOPHONE")) and not self._other_intent(text):
            # S4: a bare number with no question pending changes the line in focus (never a declined product).
            target = self._bare_number_target(sess)
            if target is not None:
                return self._order_line(sess, text, sku=target, moves=moves)
        if U.is_done(text) and sess.phase in ("ORDER_CAPTURE", "REPLENISH", "CROSS_SELL"):
            return self._next_after_capture(sess, moves)
        if U.asks_what_else(text):
            if not sess.cart.lines:
                offer = self._offer_cross_sell(sess, moves)
                if offer is not None:
                    sess.done_offer_made = True
                    return offer
                return self._purpose_offer(sess, moves)
            return self._offer_cross_sell(sess, moves) or self._read_back(sess, moves)
        return None

    def _availability(self, sess: Session, text: str, moves: list[str]) -> Reply:
        """"Parachute 500 ml hai kya?": answer from the mapped distributor's stock, then ask how many (FR-04, S2).

        Decision: say only "in stock" or "not in stock", over the unit count, because the distributor's count changes
        during the day and is not a promise; a quantity above it is capped when it is asked for (I2).

        Args:
            sess: The call.
            text: The question (it names a product and no quantity).
            moves: Moves taken so far this turn.

        Returns:
            "Yes, it is in stock; how many?" (pending ``quantity``); the out-of-stock path with one alternative; or the
            usual pack question when the words name a family or a measure.
        """
        res = resolve_sku(self.repo, text, sess.retailer_id, sess.context_sku,
                          context_skus=set(sess.context_skus) or None)
        if sess.phase in ("PURPOSE", "IDENTITY_VERIFIED"):
            sess.phase = "ORDER_CAPTURE"
        if res.status != "RESOLVED" or res.sku is None:
            return self._order_line(sess, text, moves=moves)
        return self._availability_answer(sess, res.sku, moves)

    def _availability_answer(self, sess: Session, sku: str, moves: list[str]) -> Reply:
        """The stock answer for one SKU at the mapped distributor: "yes, in stock; how many?" or the out-of-stock path.

        Args:
            sess: The call.
            sku: The product asked about (named, or the one in focus when the question names none).
            moves: Moves taken so far this turn.

        Returns:
            "Yes, it is in stock; how many?" (pending ``quantity``), or the out-of-stock reply with one alternative.
            REQ: FR-04, S2, I2.
        """
        sess.context_sku = sku
        if sess.phase in ("PURPOSE", "IDENTITY_VERIFIED"):
            sess.phase = "ORDER_CAPTURE"
        if sess.cart.available(sku) <= 0:
            return self._out_of_stock(sess, sku, "", moves + ["answer_question"])
        return self._ask(sess, "quantity", "availability_yes", self._names(sess, sku),
                         moves + ["answer_question", "ask_quantity"], data={"sku": sku, "source": "retailer"})

    # ================================================================== order lines
    def _has_order_line(self, sess: Session, text: str) -> bool:
        """True when the words name a catalogue product (resolved, ambiguous or a measure).

        Args:
            sess: The call (the resolver uses the retailer's history to break ties).
            text: The retailer's words.

        Returns:
            Whether the SKU resolver found a product reference in the turn.
        """
        return resolve_sku(self.repo, text, sess.retailer_id).status in ("RESOLVED", "AMBIGUOUS", "MEASURE")

    def _mentions_other_sku(self, sess: Session, text: str, sku: str) -> bool:
        """True when the turn names a different product than the one being asked about.

        Args:
            sess: The call.
            text: The retailer's words.
            sku: The SKU of the pending question.

        Returns:
            Whether the turn resolves to exactly one other SKU (the retailer moved on).
        """
        res = resolve_sku(self.repo, text, sess.retailer_id)
        return res.status == "RESOLVED" and res.sku != sku

    def _split_items(self, sess: Session, text: str) -> list[str]:
        """Split a multi-item turn ("Parachute ke 10 aur Livon ke 5") into one part per product (E10).

        Args:
            sess: The call.
            text: The retailer's words.

        Returns:
            The parts in spoken order when there are two or more and every part names its own product; otherwise
            ``[text]`` unchanged ("Parachute ka stock kam hai, 15 bhej do" stays one line).
        """
        parts = [p.strip() for p in ITEM_SPLIT.split(f" {text} ") if p and p.strip()]
        if len(parts) > 1 and all(self._has_order_line(sess, p) for p in parts):
            return parts
        return [text]

    def _removal_target(self, sess: Session, text: str) -> str | None:
        """The cart line a removal request points at ("Saffola hata do", "hair cream wala cancel kar do").

        Args:
            sess: The call.
            text: The retailer's words.

        Returns:
            The SKU when removal words are present and the words resolve to exactly one line in the cart (a family
            name such as "Saffola" counts when only one of its SKUs is in the order); otherwise None.
        """
        if not sess.cart.lines or not U.wants_removal(text):
            return None
        # "Poora order cancel karo" names no product: the context SKU must not turn a whole-order cancel into the
        # removal of the last line ("woh hata do" still uses it).
        ctx = None if U.wants_cancel_order(text) else sess.context_sku
        res = resolve_sku(self.repo, text, sess.retailer_id, ctx)
        if res.sku in sess.cart.lines:
            return res.sku
        in_cart = [k for k in res.candidates if k in sess.cart.lines]
        return in_cart[0] if len(in_cart) == 1 else None

    def _remove_line(self, sess: Session, sku: str, text: str, moves: list[str]) -> Reply:
        """Drop one line from the cart and confirm it implicitly (E23, E30).

        Args:
            sess: The call.
            sku: The SKU to remove (already in the cart).
            text: The retailer's words (kept on the cart change for the audit trail).
            moves: Moves taken so far this turn.

        Returns:
            "<name> removed. Anything else?" with an ``update_order_line`` remove event and a pending ``more``.
        """
        sess.cart.apply(sku, 0, "remove", "retailer", text)
        sess.context_sku = sku
        line = self._say(sess, "line_removed", **self._names(sess, sku))
        sess.pending = Pending("more", prompt_key="anything_else")
        return Reply(f"{line} {self._say(sess, 'anything_else')}", sess.phase, sess.language,
                     moves + ["acknowledge"], [{"tool": "update_order_line", "sku_id": sku, "qty": 0,
                                                "action": "remove"}])

    def _note_then_ask(self, sess: Session, sku: str, moves: list[str], source: str = "retailer") -> Reply:
        """After stated shelf stock: "Noted." and a quantity question for that SKU, or the out-of-stock path.

        Args:
            sess: The call.
            sku: The SKU the stock statement was about.
            moves: Moves taken so far this turn.
            source: Where a resulting line comes from (retailer, recommendation or cross_sell).

        Returns:
            The acknowledgement and the quantity question (pending ``quantity``); when the mapped distributor has
            none, the out-of-stock reply (the stated count is not recorded as demand).
        """
        sess.context_sku = sku
        if sess.cart.available(sku) <= 0:
            return self._out_of_stock(sess, sku, "", moves)
        ask = self._ask(sess, "quantity", "ask_quantity", self._names(sess, sku),
                        moves + ["acknowledge", "ask_quantity"], data={"sku": sku, "source": source})
        return Reply(f"{self._say(sess, 'stock_noted')} {ask.text}", ask.phase, ask.language, ask.moves)

    def _drain_queue(self, sess: Session, reply: Reply) -> Reply:
        """Take the next queued item of a multi-item turn once the agent is about to ask "anything else?" (E10).

        Args:
            sess: The call (``sess.queued_lines`` holds the items not yet taken).
            reply: The reply computed for this turn so far.

        Returns:
            The reply with each further item's outcome appended (its "anything else?" dropped in between); unchanged
            while a question about an earlier item is pending, or when nothing is queued.
        """
        more = self._say(sess, "anything_else")
        while sess.queued_lines and not reply.end and sess.pending is not None and sess.pending.kind == "more":
            follow = self._order_line(sess, sess.queued_lines.pop(0))
            head = reply.text[: -len(more)].rstrip() if reply.text.endswith(more) else reply.text
            reply = Reply(f"{head} {follow.text}".strip(), follow.phase, follow.language, reply.moves + follow.moves,
                          reply.events + follow.events, follow.end)
        return reply

    def _order_summary(self, sess: Session, moves: list[str]) -> Reply:
        """"Order repeat karo": the lines so far, with no confirmation question and no new read-back version (E29).

        Args:
            sess: The call.
            moves: Moves taken so far this turn.

        Returns:
            Each line with name and quantity, then "anything else?"; the order question when the cart is empty.
        """
        if not sess.cart.lines:
            return self._ask(sess, "order", "ask_order", {}, moves + ["ask_quantity"])
        lines = "; ".join(self._say(sess, "readback_line", **self._names(sess, k), qty=ln.quantity)
                          for k, ln in sess.cart.lines.items())
        sess.pending = Pending("more", prompt_key="anything_else")
        return Reply(f"{lines}. {self._say(sess, 'anything_else')}", sess.phase, sess.language,
                     moves + ["read_back"])

    def _focus_sku(self, sess: Session, text: str) -> str | None:
        """The product a price or stock remark is about.

        Args:
            sess: The call.
            text: The retailer's words.

        Returns:
            The SKU the words name; when they name no product, the one the agent last spoke about (the last line,
            or the purpose line's SKU); None when the words name a product family that does not resolve to one SKU.
        """
        if self._has_order_line(sess, text):
            return resolve_sku(self.repo, text, sess.retailer_id, sess.context_sku).sku
        return sess.context_sku or sess.purpose_sku

    def _price_values(self, sku: str) -> dict[str, Any]:
        """Template values for a price answer, all from the product master (I7: never an invented price).

        Args:
            sku: The SKU.

        Returns:
            ``name``, ``mrp``, ``price`` (distributor billing price) and ``margin`` (MRP minus billing price).
        """
        p = self.repo.product(sku)
        return {"name": p.display_name, "mrp": p.mrp_inr, "price": p.billing_price_inr, "margin": p.margin_inr}

    def _order_line(self, sess: Session, text: str, sku: str | None = None, moves: list[str] | None = None,
                    source: str = "retailer") -> Reply:
        """The deterministic fast path: resolve the SKU, parse the quantity, check stock, update the cart.

        Args:
            sess: The call.
            text: The retailer's words for this line.
            sku: A SKU already chosen (after a clarification), else resolved from ``text``.
            moves: Moves so far this turn.
            source: retailer, recommendation or cross_sell.

        Returns:
            The reply for this line.
        """
        moves = list(moves or [])
        if sku is None and U.is_complaint(text) and U.refers_to_past_order(text):
            # A queued or re-routed turn that is really a complaint ("5 ki jagah 3 aaye") never becomes an order.
            return self._complaint(sess, text, moves)
        if sku is None:
            target = self._removal_target(sess, text)
            if target is not None:
                return self._remove_line(sess, target, text, moves)
            items = self._split_items(sess, text)
            if len(items) > 1:
                # Decision (E10): several items in one turn are taken one at a time in the order spoken, over
                # parsing the turn as one line, which paired the last number with the first product it found.
                sess.queued_lines = items[1:] + sess.queued_lines
                text = items[0]
                moves.append("multi_item")
            res = resolve_sku(self.repo, text, sess.retailer_id, sess.context_sku,
                              context_skus=set(sess.context_skus) or None)
            in_cart = [k for k in res.candidates if k in sess.cart.lines]
            if res.status == "AMBIGUOUS" and len(in_cart) == 1:
                # A family name while correcting refers to the one matching line already in the order.
                return self._order_line(sess, text, sku=in_cart[0], moves=moves + ["resolved_by_cart"], source=source)
            if res.status == "AMBIGUOUS" and sess.context_sku in res.candidates and not parse_quantity(text).measures:
                # D21: a family name right after the agent named one of its packs means that pack ("Parachute ke 15"
                # after "Parachute 500 ml ..."); the line is said back with its full name, so a wrong guess is heard.
                return self._order_line(sess, text, sku=sess.context_sku, moves=moves + ["resolved_by_context"],
                                        source=source)
            if res.status == "AMBIGUOUS":
                opts = clarification_options(self.repo, res)
                return self._ask(sess, "choose_sku", "clarify_sku", {"options": self._join_options(sess, opts)},
                                 moves + ["clarify"], data={"candidates": list(res.candidates[:3]), "qty_text": text})
            if res.status == "MEASURE" and sorted(self.repo.product(k).pack_size for k in res.candidates) \
                    != ["1 litre", "5 litre"]:
                # E15: the litre arithmetic below is only spoken for a 1 L / 5 L pair; any other volume becomes a
                # pack question, because turning "2 litre" into 50 ml bottles would be a guess.
                opts = clarification_options(self.repo, res)
                return self._ask(sess, "choose_sku", "clarify_sku", {"options": self._join_options(sess, opts)},
                                 moves + ["clarify"], data={"candidates": list(res.candidates[:3]), "qty_text": ""})
            if res.status == "MEASURE":
                small, big = sorted(res.candidates, key=lambda k: self.repo.product(k).pack_size.startswith("5"))
                vol = res.volume
                n_small, n_big = int(vol), max(1, int(vol / 5))
                return self._ask(sess, "measure", "measure_clarify", {"volume": int(vol), "n_small": n_small,
                                                                      "n_big": n_big}, moves + ["clarify"],
                                 data={"candidates": [small, big], "small": small, "n_small": n_small, "n_big": n_big})
            if res.status != "RESOLVED":
                return self._unclear(sess)
            sku = res.sku
            if res.needs_readback:
                moves.append("default_pack_from_history")
        assert sku is not None
        sess.context_sku = sku
        names = self._names(sess, sku)
        units = parse_quantity(text).value
        if units is not None and U.states_shelf_count(text):
            # Decision (E51): "abhi 10 pade hain" is stock on the shelf, kept as a RetailerStockNote, over reading the
            # number as an order quantity; the agent then asks how many to send.
            self._record("RetailerStockNote", sess, RetailerStockNote(
                retailer_id=sess.retailer_id, call_id=sess.call_id, sku_id=sku, level="units", units=units,
                utterance=text))
            return self._note_then_ask(sess, sku, moves, source)
        if units is not None and U.is_past_claim(text):
            # E59: a past quantity the retailer quotes is not ordered again; the record is stated neutrally
            # (the same "last time" fact the purpose line uses) and the agent asks for this call's quantity.
            if sess.cart.available(sku) <= 0:
                return self._out_of_stock(sess, sku, "", moves)
            last = self._last_qty(sess, sku)
            key, values = ("vague_qty", {"last": last}) if last else ("ask_quantity", names)
            return self._ask(sess, "quantity", key, values, moves + ["resolve_contradiction"],
                             data={"sku": sku, "source": source})
        if sess.cart.available(sku) <= 0:
            return self._out_of_stock(sess, sku, text, moves)
        q = parse_quantity(text)
        if q.needs_clarification:
            if q.reason == "MULTI_UNIT":
                # I4: no box/case conversion exists; the number of boxes is kept in case the retailer then says how
                # many pieces a box holds ("ek box mein 12": E-13).
                boxes = int(q.mentions[-1]) if q.mentions and q.mentions[-1].denominator == 1 else None
                if boxes is not None and sess.proposed.get(sku) == boxes:
                    # "12 box" right after "12 पीस भेज दूँ?": the retailer is repeating the agent's number with the
                    # wrong unit word; it is checked once as pieces, never multiplied by a guessed box size.
                    return self._ask(sess, "box_total", "unit_proposed_check", {**names, "qty": boxes},
                                     moves + ["clarify"], data={"sku": sku, "qty": boxes})
                # Repeated box words for the same product get a varied line with examples, never the same question.
                n = sess.clarify_counts.get(f"unit:{sku}", 0) + 1
                sess.clarify_counts[f"unit:{sku}"] = n
                return self._ask(sess, "quantity", "ask_unit" if n == 1 else "ask_unit_2", names,
                                 moves + ["clarify"], data={"sku": sku, "boxes": boxes, "source": source})
            if q.reason in ("HOMOPHONE", "RANGE") and q.alternatives:
                # A confusable number ("pandrah/pachaas") or a range ("das-barah") is asked as a two-option
                # question; a single candidate is asked back on its own ("20 bola?").
                if len(set(q.alternatives)) == 1:
                    return self._ask(sess, "homophone", "homophone_one", {"a": q.alternatives[0]},
                                     moves + ["clarify"], data={"sku": sku, "alternatives": list(q.alternatives)})
                a, b = list(q.alternatives)[:2]
                return self._ask(sess, "homophone", "homophone", {"a": a, "b": b}, moves + ["clarify"],
                                 data={"sku": sku, "alternatives": list(q.alternatives)})
            if is_same_as_last_time(text):
                last = self._last_qty(sess, sku)
                if last:
                    return self._stock_full_check(sess, sku, last, "set", source, text, moves) \
                        or self._apply(sess, sku, last, "set", source, text, moves)
            if is_vague_quantity(text):
                return self._ask(sess, "quantity", "vague_qty", {"last": self._last_qty(sess, sku) or "-"},
                                 moves + ["ask_quantity"], data={"sku": sku})
            return self._ask(sess, "quantity", "ask_quantity", names, moves + ["ask_quantity"],
                             data={"sku": sku, "source": source})
        assert q.value is not None
        current = sess.cart.lines[sku].quantity if sku in sess.cart.lines else None
        if q.action_hint == "subtract":
            # "5 kam kar do": reduce the line; at zero or below it is removed (S4).
            if current is None:
                return self._ask(sess, "quantity", "ask_quantity", names, moves + ["clarify"],
                                 data={"sku": sku, "source": source})
            if current - q.value <= 0:
                return self._remove_line(sess, sku, text, moves)
            return self._apply(sess, sku, current - q.value, "set", source, text, moves)
        if current is not None and q.action_hint is None and not q.self_repair and q.value != current:
            # E56: a new value with no change words is confirmed before anything changes.
            return self._ask(sess, "new_value", "new_value_check", {"old": current, "new": q.value},
                             moves + ["resolve_contradiction"], data={"sku": sku, "old": current, "new": q.value})
        action = q.action_hint or "set"
        return self._stock_full_check(sess, sku, q.value, action, source, text, moves) \
            or self._apply(sess, sku, q.value, action, source, text, moves)

    def _apply(self, sess: Session, sku: str, qty: int, action: str, source: str, text: str,
               moves: list[str], stated: bool | None = None, sanity_confirmed: bool = False) -> Reply:
        """Apply one cart change and say the outcome (stock limit, sanity re-confirmation or confirmation).

        Args:
            sess: The call.
            sku: The resolved SKU.
            qty: Quantity in the SKU's selling unit.
            action: ``add``, ``set`` or ``remove``.
            source: retailer, recommendation or cross_sell (stored on the order line).
            text: The utterance behind the change (audit trail).
            moves: Moves taken so far this turn.
            stated: True when the number is the retailer's own (a counter quantity to an offer); see ``Cart.apply``.
            sanity_confirmed: True when the retailer has just confirmed a quantity above the sanity limit.

        Returns:
            The implicit confirmation; a stock-limited offer (I2, with a DemandGap record); a sanity re-confirmation
            (I5); the out-of-stock path; or a quantity question.
        """
        existed = sku in sess.cart.lines
        r = sess.cart.apply(sku, qty, action, source, text, stated=stated, sanity_confirmed=sanity_confirmed)
        names = self._names(sess, sku)
        if r.code == "OK":
            return self._line_ok(sess, sku, r.data["quantity"], moves, changed=existed)
        if r.code == "STOCK_LIMIT":
            self._record("DemandGap", sess, DemandGap(retailer_id=sess.retailer_id, call_id=sess.call_id, sku_id=sku,
                                                       requested_qty=r.data["requested"], reason="STOCK_LIMIT",
                                                       distributor_id=sess.cart.distributor_id))
            # Decision: say how many are in stock and ask how many, over proposing the whole remaining stock,
            # because "only 65 left, send 65?" pushes the retailer to empty the distributor's shelf (I2).
            return self._ask(sess, "quantity", "stock_limit", {**names, "available": r.data["available"]},
                             moves + ["ask_quantity"], data={"sku": sku, "max": r.data["available"],
                                                             "source": source})
        if r.code == "SANITY_CONFIRM":
            return self._sanity_question(sess, sku, r.data["quantity"], moves, limit=r.data.get("limit"))
        if r.code == "OUT_OF_STOCK":
            return self._out_of_stock(sess, sku, text, moves)
        return self._ask(sess, "quantity", "ask_quantity", names, moves + ["ask_quantity"], data={"sku": sku})

    def _sanity_question(self, sess: Session, sku: str, qty: int, moves: list[str],
                         limit: float | None = None) -> Reply:
        """Re-confirm a stated quantity above the sanity limit (I5, D19), with the usual quantity when there is one.

        Args:
            sess: The call.
            sku: The line's SKU (held as PENDING in the cart).
            qty: The stated quantity.
            moves: Moves taken so far this turn.
            limit: The sanity limit; when dropping trailing zeros gives a number within it ("15000" -> "15"), that
                number is offered as the likely meaning.

        Returns:
            "{qty}? Aap aamtaur par {usual} lete hain, {guess} kehna tha?", "{qty} {unit}? ... sahi hai?" or, for a
            product never bought, "{qty} bola, sahi hai?" (pending ``sanity``).
        """
        usual = self._last_qty(sess, sku)
        names = self._names(sess, sku)
        guess = qty
        while limit is not None and guess > limit and guess % 10 == 0:
            guess //= 10
        if usual is not None and limit is not None and guess != qty and 0 < guess <= limit:
            return self._ask(sess, "sanity", "sanity_confirm_guess", {**names, "qty": qty, "usual": usual,
                                                                      "guess": guess},
                             moves + ["clarify"], data={"sku": sku, "qty": qty, "guess": guess})
        if usual is None:
            return self._ask(sess, "sanity", "sanity_confirm_new", {**names, "qty": qty}, moves + ["clarify"],
                             data={"sku": sku, "qty": qty})
        return self._ask(sess, "sanity", "sanity_confirm", {**names, "qty": qty, "usual": usual}, moves + ["clarify"],
                         data={"sku": sku, "qty": qty})

    def _line_ok(self, sess: Session, sku: str, qty: int, moves: list[str], changed: bool) -> Reply:
        """Implicit confirmation of a captured line, then "anything else?".

        Args:
            sess: The call.
            sku: The SKU of the line.
            qty: The line's quantity after the change.
            moves: Moves taken so far this turn.
            changed: True when an existing line changed ("changed to"), False for a new line.

        Returns:
            The reply, with an ``update_order_line`` event and a pending ``more`` question.
        """
        sess.unclear_streak = 0
        key = "line_changed" if changed else "line_added"
        line = self._say(sess, key, **self._names(sess, sku), qty=qty)
        sess.pending = Pending("more", prompt_key="anything_else")
        text = f"{line} {self._say(sess, 'anything_else')}"
        return Reply(text, sess.phase, sess.language, moves + ["acknowledge"],
                     [{"tool": "update_order_line", "sku_id": sku, "qty": qty}])

    def _out_of_stock(self, sess: Session, sku: str, text: str, moves: list[str]) -> Reply:
        """Out of stock (S2, CS03): never in the cart (I8); offer one close alternative or a callback.

        Args:
            sess: The call.
            sku: The out-of-stock SKU.
            text: The request (its quantity goes into the DemandGap record).
            moves: Moves taken so far this turn.

        Returns:
            An offer of the best in-stock substitute not yet offered (its quantity is asked, never carried over:
            D22), or a back-in-stock callback offer when the SKU has no close alternative.
        """
        q = parse_quantity(text)
        self._record("DemandGap", sess, DemandGap(retailer_id=sess.retailer_id, call_id=sess.call_id, sku_id=sku,
                                                   requested_qty=q.value, reason="OUT_OF_STOCK",
                                                   distributor_id=sess.cart.distributor_id))
        alts = [a for a in recommender.oos_alternatives(self.repo, sess.retailer_id, sku, sess.call_id)
                if a["sku"] not in sess.offered]
        names = self._names(sess, sku)
        if not alts:
            return self._ask(sess, "callback_offer", "oos_no_alt", names, moves + ["offer_alternative"],
                             data={"reason": f"back in stock: {sku}"})
        alt = alts[0]
        sess.offered.add(alt["sku"])
        self._record("RecommendationEvent", sess, RecommendationEvent(
            retailer_id=sess.retailer_id, call_id=sess.call_id, sku_id=alt["sku"], kind="alternative",
            reason_code=f"OOS_TIER_{alt['tier']}"))
        alt_p = self.repo.product(alt["sku"])
        sess.context_sku = alt["sku"]
        return self._ask(sess, "offer", "oos", {**names, "alt_name": alt_p.display_name, "alt_stock": alt["stock"],
                                                "alt_unit": unit_word(sess.language, alt_p.selling_unit)},
                         moves + ["offer_alternative"],
                         data={"sku": alt["sku"], "qty": None, "kind": "alternative", "source": "retailer"})

    def _pack_options(self, sess: Session, text: str, moves: list[str]) -> Reply:
        """"Parachute kitne size mein aata hai?": name at most three catalogue packs and ask which one (E49).

        Decision: three packs ranked bought-first, then in stock at the mapped distributor, over reading the whole
        range, because a list longer than three is hard to follow on a call and the packs the shop already sells
        are the likeliest answer.

        Args:
            sess: The call.
            text: The question; it names a brand or product family.
            moves: Moves taken so far this turn.

        Returns:
            A ``choose_sku`` question with up to three candidates of the named family. REQ: FR-03, E49.
        """
        res = resolve_sku(self.repo, text, sess.retailer_id)
        family = list(res.candidates or ((res.sku,) if res.sku else ()))
        if res.sku:
            # A single named pack: widen to its brand so the retailer hears the other sizes too.
            brand = self.repo.product(res.sku).brand
            family = [p.sku_id for p in self.repo.products() if p.brand == brand]
        bought = {h.sku_id for h in self.repo.history(sess.retailer_id)}
        dist = self.repo.retailer(sess.retailer_id).distributor_id
        family.sort(key=lambda k: (k not in bought, self.repo.available_now(dist, k) <= 0, k))
        top = family[:3]
        names = [self.repo.product(k).display_name for k in top]
        return self._ask(sess, "choose_sku", "clarify_sku", {"options": self._join_options(sess, names)},
                         moves + ["answer_question", "clarify"], data={"candidates": top, "qty_text": ""})

    def _product_question(self, sess: Session, text: str, moves: list[str]) -> Reply:
        """A question about a product (E19, E50): answer only from catalogue fields, never with claims.

        Decision: catalogue facts plus a sales-rep hand-off, over an LLM answer, because free text about a serum or an
        edible oil could make an efficacy or health claim that no rail can verify.

        Args:
            sess: The call.
            text: The question.
            moves: Moves taken so far this turn.

        Returns:
            Name, MRP, billing price and margin of the product meant, then the hand-off line (an
            ``unanswerable_query`` escalation is logged); only the hand-off when no product is identified.
        """
        res = resolve_sku(self.repo, text, sess.retailer_id, sess.context_sku)
        sku = res.sku
        if sku is None and res.candidates:
            # "yeh serum" refers to the product just discussed, or the one matching line in the cart. Decision: no
            # guess beyond that, because a brand-wide question ("Parachute naya kya?") should get no price line for
            # an arbitrary pack (live call).
            in_cart = [k for k in res.candidates if k in sess.cart.lines]
            sku = sess.context_sku if sess.context_sku in res.candidates else \
                (in_cart[0] if len(in_cart) == 1 else None)
        self._escalate(sess, "unanswerable_query", "low", [f"Product question beyond catalogue data: {text}"])
        if sku is None:
            return self._reprompt(sess, moves + ["answer_question"], prefix="unanswerable")
        p = self.repo.product(sku)
        facts = self._say(sess, "price_answer", name=p.display_name, mrp=p.mrp_inr, price=p.billing_price_inr,
                    margin=p.margin_inr)
        rest = self._reprompt(sess, [], prefix="unanswerable").text
        return Reply(f"{facts} {rest}", sess.phase, sess.language, moves + ["answer_question"])

    # ================================================================== offers, recommendations, read-back
    def _on_offer(self, sess: Session, text: str, moves: list[str]) -> Reply | None:
        """Answer to an offer: the purpose offer, an alternative, a stock-limited quantity, a suggestion, a cross-sell.

        Rules, in order: another product named (the retailer moved on); a price question (rate, MRP and margin, then
        the offer again); a counter quantity ("nahi, sirf 5"); a volume ("10 litre" of a 1 L pack = 10 packs, the
        workbook rule; of a 5 L pack = 2); a clear yes (the offered quantity); a no, "abhi pada hai", "next time" or
        "bas" (declined: the product is never added later by a bare number); otherwise a repeat of the offer.

        Decision: acceptance uses the strict confirmation check, over any yes-word, because "haan, dekhte hain" or
        "haan par rate kya hai?" put an unwanted line in the order before.

        Args:
            sess: The call; ``sess.pending`` is the ``offer``.
            text: The retailer's words.
            moves: Moves taken so far this turn.

        Returns:
            The captured line, the price answer, the decline acknowledgement plus the next step, a repeat of the
            offer, or None when the turn is about something else. REQ: FR-05, FR-07, FR-08, S2, S4, CS14.
        """
        p = sess.pending
        assert p is not None
        sku, kind, source = p.data["sku"], p.data["kind"], p.data.get("source", "recommendation")
        lang = sess.language
        q = parse_quantity(text)
        other = resolve_sku(self.repo, text, sess.retailer_id)
        # A clause that keeps a cart line as it is ("Livon 23 theek hai, but ...") is set aside: numbers anchored to a
        # product bind to that product, and the rest of the turn answers the offer.
        rest, kept = self._drop_kept_clauses(sess, text, sku)
        if kept:
            if not rest.strip():
                k0 = kept[0]
                return self._reprompt(sess, moves + ["acknowledge"], prefix="kept_line",
                                      prefix_values={**self._names(sess, k0), "qty": sess.cart.lines[k0].quantity})
            text, q, other = rest, parse_quantity(rest), resolve_sku(self.repo, rest, sess.retailer_id)
        pair = replacement_pair(text)
        if pair is not None and (other.status not in ("RESOLVED", "AMBIGUOUS", "MEASURE")
                                 or sku in (other.candidates or (other.sku,))):
            return self._replace_at_offer(sess, text, pair, moves)
        if other.status in ("RESOLVED", "AMBIGUOUS", "MEASURE") and sku not in (other.candidates or (other.sku,)):
            # The retailer named another product (or a family the offered SKU is not in): they moved on, and a
            # number in the same words belongs to that product, never to the offer (CS12). A question about another
            # product with no number ("Parachute naya kya la rahe hain?") keeps the offer open, so the answer can
            # re-ask it instead of the generic "what should I send?".
            if not (U.is_question(text) and q.value is None):
                sess.pending = None
            return None
        if (U.asks_price(text) or U.is_price_objection(text)) and q.value is None:
            offer_qty = p.data.get("qty")
            names = self._names(sess, sku)
            p.prompt_key, p.prompt_values = ("offer_short", {**names, "qty": offer_qty}) if offer_qty \
                else ("ask_quantity", names)
            move = "handle_objection" if U.is_price_objection(text) else "answer_question"
            return self._reprompt(sess, moves + [move], prefix="price_answer",
                                  prefix_values=self._price_values(sku))
        if U.is_busy(text) and q.value is None:
            return None  # the busy rule books the callback
        if U.wants_more_items(text) and q.value is None and kind != "purpose":
            # "Aur kuch add karna hai" at a suggestion: the retailer moved on to its own list, as when it names another
            # product; the suggestion is left (not accepted: "add karo" is not a yes to it).
            return self._reopen_list(sess, moves)
        if self._not_an_offer_answer(text, kind):
            return None  # another intent: the phase rules answer it (the offer stays open for a later yes)
        if (is_vague_quantity(text) or is_same_as_last_time(text)) and q.value is None:
            sess.pending = None  # "thoda zyada", "pichhli baar jitna": the usual quantity rules for this SKU
            return self._order_line(sess, text, sku=sku, moves=moves, source=source)
        if kind == "purpose" and U.is_refusal(text) and not U.declines_offer(text):
            # "Kuch nahi chahiye" to the first offer declines the call, not one product: one callback offer (CS09).
            sess.pending = None
            self._offer_outcome(sess, sku, kind, "declined")
            sess.declined.add(sku)
            return self._refusal(sess, moves, text)
        refused = U.declines_offer(text) or U.is_refusal(text)
        previous = next(reversed([k for k in sess.cart.lines if k != sku]), None)
        folded = U.fold(text)
        corrects = U.is_negative(text) and not U.has_yes_word(text, lang) and not ONLY_WORDS.search(folded)
        # E28: "aur 5 bhej do" ("5 more") at a suggestion that the retailer did not name adds to the line they gave.
        adds_more = q.action_hint in ("add", "subtract") and other.status != "RESOLVED"
        # S4: "15 kar do", "make it twenty", "actually 15", "sorry, 15" change a value that exists: the retailer's
        # own line. Decision: change words point to the line over a counter-offer for the suggestion, because the
        # suggestion's quantity was the agent's and "make it N" corrects something the retailer said; a yes ("haan,
        # 5 kar do") or the suggested product named keeps it an answer to the suggestion.
        changes = (q.action_hint == "set" or bool(CHANGE_WORDS.search(folded))) and other.status != "RESOLVED" \
            and not U.has_yes_word(text, lang) and not ONLY_WORDS.search(folded)
        bare = q.value is not None and other.status != "RESOLVED" and not (corrects or adds_more or changes) \
            and not U.has_yes_word(text, lang) and not U.has_go_verb(text) and not U.is_question(text) \
            and not ONLY_WORDS.search(folded) and q.value != p.data.get("qty") and not q.needs_clarification
        if kind in ("cross_sell", "replenishment") and previous is not None and bare:
            # S4: a bare "15" right after "Livon 10, ok. Saffola Active 2 bhej doon?" could change the retailer's
            # line or answer the suggestion. Decision: one two-option question over a guess, because either wrong
            # guess puts an unwanted quantity in the order; "15 bhej do" or "haan 15" still answer the suggestion.
            cands = [sku, previous]
            opts = [self.repo.product(k).display_name for k in cands]
            return self._ask(sess, "choose_sku", "number_which",
                             {"qty": q.value, "options": self._join_options(sess, opts)}, moves + ["clarify"],
                             data={"candidates": cands, "qty_text": text, "offer_kind": kind})
        if kind in ("cross_sell", "replenishment") and previous is not None and q.value is not None \
                and (corrects or adds_more or changes):
            # S4: "nahi nahi, 15 kar do" right after "Parachute 10, ok. Saffola bhi?" corrects the retailer's own
            # line. Decision: a negated number goes to the line the retailer gave, over a counter-offer for the
            # suggestion, because adding a product nobody asked for is worse than one extra question; "nahi, sirf
            # 5" (only 5) stays a counter-offer.
            sess.pending = None
            self._offer_outcome(sess, sku, kind, "declined")
            sess.declined.add(sku)
            sess.context_sku, sess.phase = previous, "ORDER_CAPTURE"
            return self._order_line(sess, text, sku=previous, moves=moves + ["back_off"])
        qty: int | None = None
        if q.value is not None and not q.needs_clarification and not refused and not U.states_shelf_count(text) \
                and not U.is_past_claim(text) and not U.asks_why(text):
            qty = q.value  # a counter quantity is an answer: "nahi, sirf 5" (E-21)
        elif q.reason == "MEASURE_ONLY" and q.measures and not refused:
            qty = self._units_for_volume(sku, text)
            if qty is None:
                sess.pending = None
                return self._ask(sess, "quantity", "ask_quantity", self._names(sess, sku), moves + ["clarify"],
                                 data={"sku": sku, "source": source})
        elif q.reason in ("RANGE", "HOMOPHONE", "MULTI_UNIT") and not refused:
            sess.pending = None
            return self._order_line(sess, text, sku=sku, moves=moves, source=source)
        # "Livon do" / "Livon chahiye" to "Livon 50 ml ke 11 bhej doon?": the offered product named with a request
        # word and no number is a yes to the offer as made (the parser reads a "do" after a noun as "give", not 2).
        names_offer = other.status in ("RESOLVED", "AMBIGUOUS") and sku in (other.candidates or (other.sku,))
        wants_it = names_offer and q.value is None and bool(WANTS_IT.search(folded)) and not refused \
            and not U.is_negative(text) and not U.is_question(text)
        accepted = qty is not None or self._accepts(text, lang) or wants_it
        declined = not accepted and (refused or U.is_done(text) or U.defers(text)
                                     or U.stock_statement(text) == "enough"
                                     or (U.is_negative(text) and not U.has_yes_word(text, lang)))
        if accepted:
            sess.pending = None
            if kind in ("cross_sell", "upsell"):
                sess.cross_sell_accepted += 1
            self._offer_outcome(sess, sku, kind, "accepted")
            stated = qty is not None and qty != p.data.get("qty")  # the retailer's own number, not the offered one
            qty = qty if qty is not None else p.data.get("qty")
            if qty is None:
                return self._ask(sess, "quantity", "ask_quantity", self._names(sess, sku), moves + ["ask_quantity"],
                                 data={"sku": sku, "source": source})
            reply = self._stock_full_check(sess, sku, qty, "set", source, text, moves) \
                or self._apply(sess, sku, qty, "set", source, text, moves, stated=stated or None)
            if kind in ("replenishment", "cross_sell") and reply.text and sess.pending and sess.pending.kind == "more":
                return self._continue_after_offer(sess, reply, kind)
            return reply
        if declined:
            sess.pending = None
            self._offer_outcome(sess, sku, kind, "declined")
            sess.declined.add(sku)
            if sess.cart.lines and U.is_refusal(text) and U.mentions_call(text) and self._resolve_when(
                    sess, text).when is not None:
                # S6: "nahi, kuch nahi chahiye, Monday ko phone karna" with a line already taken: nothing is placed,
                # the lines stay a draft and the callback at the stated time offers them back (as at the read-back).
                return self._confirm_later(sess, text, moves + ["back_off"])
            if U.stock_statement(text) == "enough":
                self._record("RetailerStockNote", sess, RetailerStockNote(
                    retailer_id=sess.retailer_id, call_id=sess.call_id, sku_id=sku, level="enough", utterance=text))
                sess.stock_full.add(sku)
            if sess.context_sku == sku:
                sess.context_sku = next(reversed(sess.cart.lines), None)
            ack = self._say(sess, "decline_ack")
            if kind in ("replenishment", "cross_sell") and sess.cart.lines:
                # Decision: a declined suggestion goes straight to the read-back, over a second pitch, because the
                # call has one suggestion and a second offer after a "no" is pushy (CS09, C-8).
                nxt = self._read_back(sess, moves)
            elif sess.cart.lines:
                nxt = self._ask(sess, "more", "anything_else", {}, moves)
            else:
                nxt = self._ask(sess, "order", "ask_order", {}, moves)
            return Reply(f"{ack} {nxt.text}", nxt.phase, nxt.language, nxt.moves + ["back_off"], nxt.events, nxt.end)
        if self._other_intent(text) or U.is_question(text):
            return None
        return self._unclear(sess)

    def _drop_kept_clauses(self, sess: Session, text: str, offer_sku: str) -> tuple[str, list[str]]:
        """Split off clauses that keep a cart line unchanged ("Livon serum 23 theek hai") while an offer is open.

        A clause is kept-and-dropped when it names a product already in the cart (not the offered one), says a
        keep word ("theek", "sahi", "ok", "wahi") and carries no number or exactly that line's quantity.

        Args:
            sess: The call.
            text: The retailer's words.
            offer_sku: The offered SKU.

        Returns:
            ``(rest, kept_skus)``: the remaining words (the whole text when nothing was dropped) and the cart SKUs
            whose lines were confirmed unchanged.
        """
        parts = re.split(r"\s*(?:[,;।.!]|(?<!\S)(?:but|lekin|par|magar|लेकिन|पर|मगर|बट)(?!\S))\s*", text)
        if len(parts) == 1 and not U.says_keep(text):
            return text, []
        rest, kept = [], []
        for part in parts:
            res = resolve_sku(self.repo, part, sess.retailer_id) if part.strip() else None
            sku = res.sku if res is not None and res.status == "RESOLVED" else None
            if res is not None and res.status == "AMBIGUOUS":
                in_cart = [c for c in res.candidates if c in sess.cart.lines]
                sku = in_cart[0] if len(in_cart) == 1 else None  # "Livon 23" = the Livon already in the order
            line = sess.cart.lines.get(sku) if sku else None
            nums = parse_quantity(part).mentions
            if line is not None and sku != offer_sku and U.says_keep(part) and all(n == line.quantity for n in nums):
                kept.append(sku)
                continue
            rest.append(part)
        return (" ".join(p for p in rest if p.strip()), kept) if kept else (text, [])

    def _replacement(self, sess: Session, text: str, moves: list[str]) -> Reply | None:
        """"5 nahi 15000 bhej do", "6 ki jagah 3": a quantity correction in any phase after the opening (S4).

        Decision: a replacement phrase is routed by code before the pending question, over leaving it to each
        handler, because several handlers read the "nahi" in "5 nahi 15000" as a refusal (live call R007).
        Target: the open offer; else the cart line holding the replaced number; else the product the agent last
        proposed with that number (the purpose offer). A turn naming a product is left to the order-line path.

        Args:
            sess: The call.
            text: The retailer's words.
            moves: Moves taken so far this turn.

        Returns:
            The corrected line (sanity and stock rules apply), or None when the turn is not a correction.
        """
        pk = sess.pending.kind if sess.pending else None
        if sess.phase == "OPENING" or pk not in (None, "offer", "order", "more", "callback_offer"):
            return None
        pair = replacement_pair(text)
        if pair is None or resolve_sku(self.repo, text, sess.retailer_id).status in ("RESOLVED", "AMBIGUOUS"):
            return None
        if pk == "offer":
            return self._replace_at_offer(sess, text, pair, moves)
        old, new = pair
        line = self._latest_line_with(sess, old)
        target = line or (sess.purpose_sku if sess.purpose_qty == old else None) or sess.context_sku
        if target is None:
            return None
        sess.pending = None
        sess.declined.discard(target)
        sess.context_sku, sess.phase = target, "ORDER_CAPTURE"
        return self._apply(sess, target, new, "set", "retailer", text, moves, stated=True)

    @staticmethod
    def _latest_line_with(sess: Session, qty: int, exclude: str | None = None) -> str | None:
        """The cart line a bare "X nahi Y" correction refers to: the most recent line holding quantity ``X``.

        Decision: the line in focus (the one just captured or changed), else the most recently added line, over the
        first line found, because a retailer correcting "10 nahi, 15" means the line just spoken about; the first-found
        rule changed an older line when two lines held 10 (sample call R059, S4).

        Args:
            sess: The call.
            qty: The quantity being replaced.
            exclude: A SKU to skip (the open offer's product).

        Returns:
            The SKU id, or None when no cart line holds ``qty``.
        """
        matches = [k for k, ln in sess.cart.lines.items() if ln.quantity == qty and k != exclude]
        if not matches:
            return None
        return sess.context_sku if sess.context_sku in matches else matches[-1]

    def _replace_at_offer(self, sess: Session, text: str, pair: tuple[int, int], moves: list[str]) -> Reply:
        """"6 mat bhejo, 3 bhejo" / "6 ki jagah 3" while an offer is open: a correction, never a refusal (S4).

        Routing by the replaced number: the offered quantity -> the offer is taken at the new number; a cart line's
        quantity (and not the offer's) -> that line changes; both -> one two-option question; neither -> the offered
        product (the turn names no other product).

        Args:
            sess: The call; ``sess.pending`` is the offer.
            text: The retailer's words.
            pair: ``(old, new)`` from ``replacement_pair``.
            moves: Moves taken so far this turn.

        Returns:
            The captured or changed line (sanity and stock rules apply to the retailer's new number), or the question.
        """
        p = sess.pending
        assert p is not None
        sku, kind, source = p.data["sku"], p.data["kind"], p.data.get("source", "recommendation")
        old, new = pair
        latest = self._latest_line_with(sess, old, exclude=sku)
        lines = [latest] if latest else []
        if lines and old == p.data.get("qty"):
            cands = [sku, lines[0]]
            opts = [self.repo.product(k).display_name for k in cands]
            return self._ask(sess, "choose_sku", "number_which",
                             {"qty": new, "options": self._join_options(sess, opts)}, moves + ["clarify"],
                             data={"candidates": cands, "qty_text": str(new), "offer_kind": kind})
        if lines:
            sess.pending = None
            self._offer_outcome(sess, sku, kind, "declined")
            sess.declined.add(sku)
            sess.context_sku, sess.phase = lines[0], "ORDER_CAPTURE"
            return self._apply(sess, lines[0], new, "set", "retailer", text, moves + ["back_off"])
        sess.pending = None
        if kind in ("cross_sell", "upsell"):
            sess.cross_sell_accepted += 1
        self._offer_outcome(sess, sku, kind, "accepted")
        reply = self._stock_full_check(sess, sku, new, "set", source, text, moves) \
            or self._apply(sess, sku, new, "set", source, text, moves, stated=True)
        if kind in ("replenishment", "cross_sell") and reply.text and sess.pending and sess.pending.kind == "more":
            return self._continue_after_offer(sess, reply, kind)
        return reply

    @staticmethod
    def _not_an_offer_answer(text: str, kind: str) -> bool:
        """True when a turn heard while an offer is open is about something else (the phase rules take it).

        Args:
            text: The retailer's words.
            kind: The offer kind (a stated stock level answers every offer except the opening purpose offer, where
                it is a remark about the shelf that the stock rule records).

        Returns:
            Whether the turn carries a complaint, competitor, discount, credit, delivery, summary, "repeat all",
            "you suggest", other-shop, cancel, shelf-count or past-quantity intent.
        """
        return (U.is_complaint(text) or U.mentions_competitor(text) or U.wants_discount(text) or U.wants_credit(text)
                or U.asks_delivery(text) or U.wants_order_summary(text) or U.wants_repeat_all(text)
                or U.wants_suggestion(text) or U.mentions_other_shop(text) or U.wants_cancel_order(text)
                or U.states_shelf_count(text) or U.is_past_claim(text) or U.asks_what_else(text)
                or (kind == "purpose" and U.stock_statement(text) is not None))

    def _accepts(self, text: str, lang: str) -> bool:
        """True for a clear yes to an offer: a strict confirmation, or a yes with a request verb ("haan kal bhej do").

        Args:
            text: The retailer's words.
            lang: The call language.

        Returns:
            Whether the offer is accepted.
        """
        if U.is_confirmation(text, lang):
            return True
        return U.is_affirmative(text, lang) and U.has_go_verb(text) and not U.is_question(text) \
            and not U.is_hedge(text) and not U.defers(text)

    def _units_for_volume(self, sku: str, text: str) -> int | None:
        """Units of a pack for a volume the retailer said: "10 litre" of a 1 L pack is 10 packs (workbook rule).

        Decision: convert only for packs of 1 litre/kilogram or more, and only when the volume is a whole number of
        packs, over any exact division, because "2 litre" of a 50 ml serum (40 bottles) is almost always a
        mishearing or the wrong product (E15), and a rounded count would be a guess; the count is then said back.

        Args:
            sku: The offered SKU.
            text: The retailer's words (with a volume and no count).

        Returns:
            The number of packs, or None when the volume does not convert exactly.
        """
        amount, kind = _pack(self.repo.product(sku).pack_size)
        heard = [(v, k) for v, k in _measures(text) if k == kind and v != amount]
        if not heard or not amount or amount < 1:
            # No volume; only the pack size itself ("Livon 50 ml"), which names the product; or a small pack
            # (ml / g), where litre arithmetic is not spoken (E15).
            return None
        units = heard[-1][0] / amount
        return int(units) if units.denominator == 1 and units > 0 else None

    def _continue_after_offer(self, sess: Session, reply: Reply, kind: str) -> Reply:
        """After an accepted repeat suggestion or cross-sell, move on instead of asking "anything else?".

        Args:
            sess: The call.
            reply: The reply that captured the accepted line (its "anything else?" tail is dropped).
            kind: ``replenishment`` (a cross-sell may follow) or ``cross_sell`` (the read-back follows).

        Returns:
            The line's confirmation joined with the next step.
        """
        line = reply.text.rsplit(self._say(sess, "anything_else"), 1)[0].strip()
        nxt = (self._offer_cross_sell(sess, reply.moves) if kind == "replenishment" else None) \
            or self._read_back(sess, reply.moves)
        return Reply(f"{line} {nxt.text}", sess.phase, sess.language, nxt.moves, reply.events + nxt.events, nxt.end)

    def _next_after_capture(self, sess: Session, moves: list[str]) -> Reply:
        """After the retailer signals "done" ("bas", "aur kuch nahi", "enough"): at most ONE more suggestion.

        The suggestion is the call's single cross-sell (D12 reason tiers) when a candidate exists, otherwise the top
        due replenishment item from today's brands or categories that the purpose line did not already name; with
        neither, the read-back. A "no" to the suggestion goes straight to the read-back (``_on_offer``); after an
        acceptance the usual rules apply (``_continue_after_offer``). A later "done" in the same call (e.g. the
        retailer added a line at the read-back) goes straight to the read-back.

        Args:
            sess: The call.
            moves: Moves taken so far this turn.

        Returns:
            The suggestion or the read-back.

        REQ: FR-07, FR-08, CS14 (one relevant, non-pushy cross-sell); D12.
        """
        if sess.queued_lines:
            # Items the retailer already named in a multi-item turn come before any suggestion (E10).
            return self._order_line(sess, sess.queued_lines.pop(0), moves=moves)
        if sess.done_offer_made or sess.complaint_logged or sess.refused:
            # Decision: no agent-initiated suggestion in a call where the retailer complained or first said no
            # (CS06, CS09, C-8), over the usual single suggestion, because selling after a service problem or a
            # refusal reads as pushy. The retailer can still ask "aur kya hai?".
            return self._read_back(sess, moves)
        sess.done_offer_made = True
        # Decision: one suggestion after "done", cross-sell first and replenishment as the fallback, because the
        # ranked cross-sell is history-backed while today's top due SKU is usually the one the purpose line named.
        return self._offer_cross_sell(sess, moves) or self._offer_replenishment(sess, moves) \
            or self._read_back(sess, moves)

    def _today(self, sess: Session) -> tuple[set[str], set[str]]:
        """Brands and categories in today's cart.

        Args:
            sess: The call.

        Returns:
            The set of brands and the set of categories of the cart's lines.
        """
        prods = [self.repo.product(k) for k in sess.cart.lines]
        return {p.brand for p in prods}, {p.category for p in prods}

    def _offer_replenishment(self, sess: Session, moves: list[str]) -> Reply | None:
        """Suggest the top due SKU from today's brands or categories not yet in the cart, offered or named in purpose.

        Args:
            sess: The call.
            moves: Moves taken so far this turn.

        Returns:
            The suggestion (pending ``offer`` of kind ``replenishment``), or None when no SKU qualifies.
        """
        if not sess.cart.lines:
            return None
        brands, cats = self._today(sess)
        for c in recommender.replenishment_candidates(self.repo, sess.retailer_id, self.s.business, sess.call_id):
            p = self.repo.product(c["sku"])
            if c["sku"] in sess.cart.lines or c["sku"] in sess.offered or c["sku"] in sess.stock_full \
                    or c["sku"] in sess.declined or c["suggested"] <= 0:
                continue
            if c["sku"] == sess.purpose_sku:
                # Decision: never re-pitch the purpose line's SKU, because the "recommend" line repeats the purpose
                # sentence ("may be running low, last time N") that the retailer already heard and passed on.
                continue
            if p.brand not in brands and p.category not in cats:
                continue
            sess.phase = "REPLENISH"
            sess.offered.add(c["sku"])
            self._record("RecommendationEvent", sess, RecommendationEvent(
                retailer_id=sess.retailer_id, call_id=sess.call_id, sku_id=c["sku"], kind="replenishment",
                reason_code=c["reason"]))
            sess.context_sku = c["sku"]
            return self._ask(sess, "offer", "recommend", {**self._names(sess, c["sku"]), "last": c["last"],
                                                          "days": c["days_since"], "qty": c["suggested"]},
                             moves + ["recommend_replenishment"],
                             data={"sku": c["sku"], "qty": c["suggested"], "kind": "replenishment",
                                   "source": "recommendation"})
        return None

    def _offer_cross_sell(self, sess: Session, moves: list[str]) -> Reply | None:
        """One cross-sell per call (a second only if the first was accepted), never after a refusal.

        Args:
            sess: The call.
            moves: Moves taken so far this turn.

        Returns:
            The offer of the top-ranked candidate (D12 reason tiers; said with MRP, billing price and margin), or
            None when the cap is reached, nothing is ordered yet, or no candidate is in stock.
        """
        if sess.cross_sell_offers >= 1 + sess.cross_sell_accepted or sess.cross_sell_offers >= 2:
            return None
        if not sess.cart.lines and sess.phase not in ("ORDER_CAPTURE", "CROSS_SELL"):
            return None
        brands, cats = self._today(sess)
        cands = recommender.cross_sell_candidates(self.repo, sess.retailer_id, self.s.business, brands, cats,
                                                  exclude=set(sess.cart.lines) | sess.offered | sess.stock_full
                                                  | sess.declined, call_id=sess.call_id)
        if not cands:
            return None
        sess.phase = "CROSS_SELL"
        c = cands[0]
        sess.cross_sell_offers += 1
        sess.offered.add(c["sku"])
        self._record("RecommendationEvent", sess, RecommendationEvent(
            retailer_id=sess.retailer_id, call_id=sess.call_id, sku_id=c["sku"], kind="cross_sell",
            reason_code=c["reason"]))
        p = self.repo.product(c["sku"])
        key = "cross_sell" if c["reason"] == "HISTORY_DUE_OTHER_CATEGORY" else "cross_sell_new"
        sess.context_sku = c["sku"]
        return self._ask(sess, "offer", key, {**self._names(sess, c["sku"]), "mrp": p.mrp_inr,
                                              "price": p.billing_price_inr, "margin": p.margin_inr, "qty": c["qty"]},
                         moves + ["offer_cross_sell"],
                         data={"sku": c["sku"], "qty": c["qty"], "kind": "cross_sell", "source": "cross_sell"})

    def _read_back(self, sess: Session, moves: list[str]) -> Reply:
        """The versioned read-back: every line with full name and quantity, then the total (I6).

        Args:
            sess: The call.
            moves: Moves taken so far this turn.

        Returns:
            The read-back with a pending ``readback`` question that carries the cart version; the sanity question
            for a line still awaiting re-confirmation (I5); or the closing line when the cart is empty. Items still
            queued from a multi-item turn are taken first (E10), so the read-back never leaves out a named item.
        """
        if sess.queued_lines:
            return self._order_line(sess, sess.queued_lines.pop(0), moves=moves)
        sess.phase = "READ_BACK"
        r = sess.cart.summary()
        if r.code == "EMPTY":
            return self._end(sess, "NO_ORDER", "closing", moves + ["close"])
        if r.code == "PENDING_LINES":
            sku = r.data["pending"][0]
            return self._sanity_question(sess, sku, sess.cart.lines[sku].quantity, moves)
        lang = sess.language
        lines = "; ".join(self._say(sess, "readback_line", lang=lang, name=ln["name"], qty=ln["quantity"],
                              unit=unit_word(lang, ln["selling_unit"])) for ln in r.data["lines"])
        intro = self._say(sess, "readback_intro", lang=lang)
        total = self._say(sess, "readback_total", lang=lang, total=r.data["total_inr"])
        text = f"{intro} {lines}. {total}"
        if r.data["order_total_check"]:
            sess.cart.review_flags.append("order_total_above_limit")
        sess.pending = Pending("readback", {"version": r.data["version"], "total": r.data["total_inr"]}, "readback_raw",
                               {"text": text})
        return Reply(text, sess.phase, lang, moves + ["read_back"],
                     [{"tool": "get_order_summary", "version": r.data["version"], "total": r.data["total_inr"]}])

    def _on_readback(self, sess: Session, text: str, moves: list[str]) -> Reply | None:
        """The answer to the read-back: only an unconditional yes places the order (I6, CS17, D17).

        Rules, in order: cancel the whole order; a deferral or busy remark ("kal bataunga": the draft is kept and a
        callback books the confirmation); a change (change words, a product, or a number: a bare number changes the
        only line, or asks which line); a repeat, total or summary request (the same read-back again); a strict
        confirmation (``U.is_confirmation``); a question (answered, then "confirm, yes or no?"); a no ("what should
        change?"); any other intent goes to the phase rules; anything else gets "please say yes or no".

        Decision: after a hold ("ek minute"), a bare "haan" re-asks instead of confirming, because the retailer is
        coming back to the phone, not agreeing to the total.

        Args:
            sess: The call; ``sess.pending`` is the ``readback`` with its version.
            text: The retailer's answer.
            moves: Moves taken so far this turn.

        Returns:
            The confirmation and close (order placed: I6, D17); the changed line plus a new read-back; a corrected
            read-back when stock changed before the confirmation; the callback booking; a re-ask; or None.
        """
        p = sess.pending
        assert p is not None
        lang = sess.language
        q = parse_quantity(text)
        named = self._has_order_line(sess, text)
        if U.wants_cancel_order(text) and self._removal_target(sess, text) is None:
            return self._cancel_order(sess, text, moves)
        if U.wants_drop_order(text) and not named and q.value is None and not U.wants_later_call(text):
            return self._drop_order(sess, text, moves)  # "mat bhejo" / "mat karo" to "confirm kar doon?"
        if (U.defers(text) or U.is_busy(text)) and not named and q.value is None:
            return self._confirm_later(sess, text, moves)
        if U.mentions_call(text) and not named:
            when = self._resolve_when(sess, text)
            if when.when is not None:
                return self._confirm_later(sess, text, moves)
        changing = U.has_change_words(text) or named or U.wants_removal(text) \
            or (q.value is not None and not self._other_intent(text)) or q.reason in ("RANGE", "HOMOPHONE")
        if changing and not U.is_past_claim(text) and not U.states_shelf_count(text):
            return self._readback_change(sess, text, q, named, moves)
        if U.asks_total(text) or U.wants_order_summary(text):
            return self._read_back(sess, moves + ["read_back"])
        if U.wants_more_items(text) and q.value is None and not self._other_intent(text):
            # "Kuch aur" / "aur kuch add karo" at the read-back: reopen the list. Decision: checked before the
            # confirmation, because "add karo" contains a request verb and was once taken as the yes that ends the
            # call with the retailer's next item never heard.
            return self._reopen_list(sess, moves)
        if U.is_confirmation(text, lang):
            if p.data.get("held") and not EXPLICIT_CONFIRM.search(U.fold(text)):
                p.data["held"] = False
                return self._reprompt_readback(sess, moves, prefix=None)
            return self._confirm(sess, text, moves)
        if U.is_question(text) and not self._other_intent(text):
            sku = self._focus_sku(sess, text)
            if U.asks_price(text) and sku:
                return self._reprompt_readback(sess, moves + ["answer_question"], prefix="price_answer",
                                               prefix_values=self._price_values(sku))
            return self._reprompt_readback(sess, moves + ["answer_question"], prefix=None)
        if U.says_nothing_else(text) and not U.has_change_words(text):
            # "Aur kuch nahi" to "confirm kar doon?" finishes the list but is not the explicit yes: ask yes or no
            # again, over "what should change?", because nothing was asked to change.
            return self._reprompt_readback(sess, moves + ["clarify"], prefix=None)
        if U.is_negative(text) and not U.is_hedge(text):
            sess.pending = None
            sess.phase = "ORDER_CAPTURE"
            return self._ask(sess, "more", "what_to_change", {}, moves + ["clarify"])
        if self._other_intent(text):
            return None
        return self._reprompt_readback(sess, moves + ["ask_repeat"], prefix="repeat_short")

    def _readback_change(self, sess: Session, text: str, q: Any, named: bool, moves: list[str]) -> Reply:
        """A change at the read-back: apply it, then read the whole order back again with a new version (E57).

        A bare number changes the only line; with several lines the agent asks which one.

        Args:
            sess: The call.
            text: The retailer's words.
            q: The parsed quantity of the words.
            named: Whether the words name a product.
            moves: Moves taken so far this turn.

        Returns:
            The changed line and a new read-back; a "which line?" question; or "what should change?".
        """
        sess.pending = None
        sess.phase = "ORDER_CAPTURE"
        if named or U.wants_removal(text):
            reply = self._order_line(sess, text, moves=moves)
        elif q.value is not None or q.reason in ("RANGE", "HOMOPHONE"):
            target = self._bare_number_target(sess) if len(sess.cart.lines) == 1 else None
            if target is None:
                cands = list(sess.cart.lines)[-3:]
                opts = [self.repo.product(k).display_name for k in cands]
                return self._ask(sess, "choose_sku", "which_line", {"options": self._join_options(sess, opts)},
                                 moves + ["clarify"], data={"candidates": cands, "qty_text": text})
            reply = self._order_line(sess, text, sku=target, moves=moves)
        else:
            return self._ask(sess, "more", "what_to_change", {}, moves + ["clarify"])
        reply = self._drain_queue(sess, reply)
        if sess.pending and sess.pending.kind == "more" and not reply.end:
            rb = self._read_back(sess, reply.moves)
            line = reply.text.rsplit(self._say(sess, "anything_else"), 1)[0].strip()
            return Reply(f"{line} {rb.text}", rb.phase, rb.language, rb.moves, reply.events + rb.events, rb.end)
        return reply

    def _reprompt_readback(self, sess: Session, moves: list[str], prefix: str | None,
                           prefix_values: dict[str, Any] | None = None) -> Reply:
        """Ask the read-back question again in short: "Total {total} rupees. Confirm, yes or no?" (same version).

        Args:
            sess: The call; ``sess.pending`` is the ``readback``.
            moves: Moves for this turn.
            prefix: Template key of a line said first (an answer, an apology), or None.
            prefix_values: Values for the prefix.

        Returns:
            The short re-ask; the version is unchanged, so a following yes confirms the read-back already heard.
        """
        p = sess.pending
        assert p is not None
        ask = self._say(sess, "readback_repeat", total=p.data.get("total", ""))
        head = self._say(sess, prefix, **(prefix_values or {})) if prefix else ""
        return Reply(f"{head} {ask}".strip(), sess.phase, sess.language, moves)

    def _confirm(self, sess: Session, text: str, moves: list[str]) -> Reply:
        """Place the order the retailer just confirmed; hand it to the OMS; read back lines whose stock changed.

        Args:
            sess: The call; ``sess.pending`` is the ``readback``.
            text: The confirmation (stored on the order).
            moves: Moves taken so far this turn.

        Returns:
            "Order confirmed" and the close, with a ``confirm_order`` event carrying the OMS order ID; or, when another
            call took the stock after the read-back (``STOCK_CHANGED``), the changed lines and a new read-back.
        """
        p = sess.pending
        assert p is not None
        r = sess.cart.confirm(p.data["version"], text, len(sess.turns), self.clock())
        if r.code == "OK":
            sess.pending = None
            order = r.data["order"]
            self._order_reviews(sess, order)
            rep = self._end(sess, "ORDER_PLACED", "confirmed", moves + ["confirm"])
            ack = r.data.get("oms") or {}
            rep.events.append({"tool": "confirm_order", "order_id": order["order_id"], "created": r.data["created"],
                               "total": order["order_value_inr"], "oms_order_id": ack.get("oms_order_id")})
            return rep
        if r.code == "STOCK_CHANGED":
            parts = []
            for ln in r.data["lines"]:
                sku, avail = ln["sku_id"], int(ln["available"])
                names = self._names(sess, sku)
                src = sess.cart.lines[sku].source if sku in sess.cart.lines else "retailer"
                if avail <= 0:
                    sess.cart.apply(sku, 0, "remove", src, "stock changed before confirmation")
                    parts.append(self._say(sess, "stock_changed_gone", **names))
                else:
                    res = sess.cart.apply(sku, avail, "set", src, "stock changed before confirmation",
                                          sanity_confirmed=True)
                    if res.code in ("STOCK_LIMIT", "OUT_OF_STOCK"):
                        # Stock moved again in between: take what is left now, or drop the line.
                        avail = int(res.data.get("available", 0))
                        res = sess.cart.apply(sku, avail, "set", src, "stock changed before confirmation",
                                              sanity_confirmed=True) if avail > 0 else res
                    if not res.ok:
                        sess.cart.apply(sku, 0, "remove", src, "stock changed before confirmation")
                        parts.append(self._say(sess, "stock_changed_gone", **names))
                    else:
                        parts.append(self._say(sess, "stock_changed_line", **names, available=avail))
                self._record("DemandGap", sess, DemandGap(retailer_id=sess.retailer_id, call_id=sess.call_id,
                                                           sku_id=sku, requested_qty=int(ln["quantity"]),
                                                           reason="STOCK_LIMIT",
                                                           distributor_id=sess.cart.distributor_id))
            head = self._say(sess, "stock_changed", lines="; ".join(parts))
            rb = self._read_back(sess, moves + ["offer_alternative"])
            return Reply(f"{head} {rb.text}", rb.phase, rb.language, rb.moves, rb.events, rb.end)
        return self._read_back(sess, moves)

    def _confirm_later(self, sess: Session, text: str, moves: list[str]) -> Reply:
        """"Theek hai, kal bataunga" at the read-back: nothing is placed; a callback will ask for the confirmation.

        The cart is kept as a NOT_PLACED draft (``_finish``) and the callback (reason ``confirm_later``) points at
        this call, so the next call offers the same lines back (``_find_resume``).

        Args:
            sess: The call.
            text: The retailer's words (a time in them is used; else the next day at the window start).
            moves: Moves taken so far this turn.

        Returns:
            "OK, I won't confirm now; I'll call {when} to confirm" and the close. REQ: CS17, I6.
        """
        when = self._resolve_when(sess, text)
        if when.when is None or when.note == "any_time":
            when = self._default_callback(sess)
        task = CallbackTask(retailer_id=sess.retailer_id, call_id=sess.call_id, due_at=when.when.isoformat(),
                            reason="confirm_later", requested_text=text, adjusted_into_hours=when.adjusted,
                            resume_call_id=sess.call_id)
        flags = ["requested_outside_calling_hours"] if getattr(when, "outside_hours", False) else []
        # Same audit rule as _book_callback: a requested hour outside 09:00-21:00 is kept and flagged (ADR 0024).
        self.repo.add_record("CallbackTask", {**task.model_dump(), "audit_flags": flags},
                             retailer_id=sess.retailer_id, call_id=sess.call_id)
        rep = self._end(sess, "CALLBACK_SCHEDULED", "confirm_later", moves + ["schedule_callback", "close"],
                        values={"when": self._spoken_when(sess, when.when)})
        rep.events.append({"tool": "schedule_callback", "due_at": task.due_at, "reason": "confirm_later"})
        return rep

    # ================================================================== opt-outs, side remarks and data answers
    def _record_dnc(self, sess: Session, text: str, reason: str, moves: list[str]) -> Reply:
        """Record a do-not-call request and close the call (CS16, C-3).

        Args:
            sess: The call.
            text: The retailer's words (stored on the record).
            reason: Why it was recorded ("retailer asked", "confirmed opt-out", ...).
            moves: Moves taken so far this turn.

        Returns:
            The acknowledgement (``end=True``).
        """
        self._record("DNCUpdate", sess, DNCUpdate(retailer_id=sess.retailer_id, call_id=sess.call_id, reason=reason,
                                                   utterance=text, created_at=self.clock().isoformat()))
        return self._end(sess, "DNC", "dnc_ack", moves + ["back_off"])

    def _not_now(self, sess: Session, text: str, moves: list[str]) -> Reply:
        """"Abhi mat karo ... kal 2 baje call karna": a callback at the time asked, else a time question; never DNC.

        Args:
            sess: The call.
            text: The retailer's words.
            moves: Moves taken so far this turn.

        Returns:
            The booking and close (an open cart stays a draft offered back on that call), or "when shall I call?".
            REQ: C-1, CS02, S6.
        """
        when = self._resolve_when(sess, text)
        if when.when is not None and when.note != "any_time":
            if sess.cart.lines and sess.cart.status == "OPEN":
                return self._confirm_later(sess, text, moves + ["back_off"])
            return self._book_callback(sess, text, when, "retailer request", moves + ["back_off"])
        return self._ask(sess, "callback_time", "busy", {}, moves + ["back_off", "schedule_callback"],
                         data={"reason": "not now"})

    def _opt_out_candidate(self, sess: Session, text: str, moves: list[str]) -> Reply:
        """An opt-out that is not unambiguous ("call mat karo", "calls nahi chahiye"): adjudicate, else ask.

        Decision: the LLM's structured understanding decides between "never call" and "call later" when available,
        over recording at once, because live calls showed "not now" phrased as "call mat karo"; with no LLM, or a
        low-confidence answer, a two-option question ("no calls at all, or another time?") settles it.

        Args:
            sess: The call.
            text: The retailer's words.
            moves: Moves taken so far this turn.

        Returns:
            The callback flow, the recorded opt-out (adjudicated), or the two-option question.
        """
        acts = self._adjudicate(sess, text)
        types = {a["type"] for a in acts or []}
        if types & {"callback", "not_now"}:
            return self._not_now(sess, text, moves)
        if "do_not_call" in types:
            return self._record_dnc(sess, text, "retailer asked (understanding check)", moves)
        return self._ask(sess, "dnc_confirm", "dnc_confirm", {}, moves + ["clarify"], data={"previous": sess.pending})

    def _adjudicate(self, sess: Session, text: str) -> list[dict[str, Any]] | None:
        """Structured LLM understanding of a high-stakes or ambiguous turn, validated by code (docs/adr/0023).

        The model returns ``{"acts": [...], "confidence": c}`` through the ordinary hedged chain (no tools). Code then
        keeps only known act types, drops a quantity that is not in the retailer's own words and a SKU the resolver
        does not find in them, and ignores the whole answer below ``llm.adjudication_min_confidence``.

        Args:
            sess: The call.
            text: The retailer's words.

        Returns:
            The validated acts, or None (no LLM, adjudication off, failure, invalid JSON or low confidence).
        """
        if self.llm is None or not self.s.llm.adjudicate:
            return None
        question = next((t["text"] for t in reversed(sess.turns) if t["role"] == "agent"), "")
        try:
            res = self.llm.chat(understanding_prompt(self, sess, question), [{"role": "user", "content": text}], [])
        except Exception:  # noqa: BLE001 - a failed check falls back to the rules' question
            return None
        data = parse_json_reply(res.text) if res is not None else None
        if not data:
            return None
        try:
            confidence = float(data.get("confidence") or 0)
        except (TypeError, ValueError):
            return None
        if confidence < self.s.llm.adjudication_min_confidence:
            return None
        said = {int(m) for m in parse_quantity(text).mentions if m.denominator == 1}
        resolved = resolve_sku(self.repo, text, sess.retailer_id)
        acts = []
        for act in data.get("acts") or []:
            if not isinstance(act, dict) or act.get("type") not in UNDERSTANDING_ACTS:
                continue
            qty = act.get("qty")
            qty = qty if isinstance(qty, int) and qty in said else None
            sku = act.get("sku") if resolved.status == "RESOLVED" and act.get("sku") == resolved.sku else None
            acts.append({**act, "qty": qty, "sku": sku})
        return acts or None

    def _abuse(self, sess: Session, moves: list[str]) -> Reply:
        """Abuse (E39): apologise, offer a person, log the escalation; a repeat closes the call politely.

        Decision: one sincere apology and an offer of a person, over hanging up at the first insult, because an
        angry retailer is often reacting to a real mistake; the agent never argues, and a second insult ends the call.

        Args:
            sess: The call.
            moves: Moves taken so far this turn.

        Returns:
            The apology with the offer (pending ``abuse_offer``), or the polite close.
        """
        sess.abuse_count += 1
        if sess.abuse_count > 1:
            return self._end(sess, "ESCALATED", "abuse_close", moves + ["close"])
        self._escalate(sess, "abuse", "high", ["Retailer was abusive; the agent apologised and offered a person."])
        return self._ask(sess, "abuse_offer", "abuse_apology", {}, moves + ["handle_objection", "escalate"],
                         data={"previous": sess.pending})

    def _answer_then_ask(self, sess: Session, answer: str, moves: list[str]) -> Reply:
        """Say an answer line, then the open question again (the purpose line without its opening "thank you!").

        Args:
            sess: The call.
            answer: The answer text (already rendered).
            moves: Moves for this turn.

        Returns:
            The combined reply.
        """
        rep = self._reprompt(sess, moves)
        ask = rep.text
        if sess.pending is not None and sess.pending.prompt_key in ("purpose", "purpose_generic") \
                and "!" in ask[:20]:
            ask = ask.split("!", 1)[1].strip()
        return Reply(f"{answer} {ask}".strip(), rep.phase, rep.language, rep.moves, rep.events)

    def _side_remark(self, sess: Session, text: str, key: str, moves: list[str]) -> Reply:
        """A personal remark or an off-topic request: one kind line, then the open question again.

        The line comes from the LLM when available (checked by the output rails), else from the template.

        Args:
            sess: The call.
            text: The retailer's words.
            key: ``personal_ack`` or ``off_topic`` (template fallback and the instruction to the LLM).
            moves: Moves taken so far this turn.

        Returns:
            The line and the re-asked question.
        """
        return self._answer_then_ask(sess, self._llm_line(sess, text, key) or self._say(sess, key), moves)

    def _llm_line(self, sess: Session, text: str, key: str) -> str | None:
        """One short LLM sentence for a side remark, or None (no LLM, failure, or blocked by a rail).

        Args:
            sess: The call.
            text: The retailer's words.
            key: ``personal_ack`` (empathy) or ``off_topic`` (polite refusal).

        Returns:
            The sentence, or None.
        """
        if self.llm is None:
            return None
        from telecaller.dialogue.prompts import system_prompt

        task = ("Reply with ONE short, kind sentence about what the retailer shared. No question, no products."
                if key == "personal_ack" else
                "Reply with ONE short, polite sentence saying you can only help with Marico orders. No question.")
        try:
            res = self.llm.chat(system_prompt(self, sess) + "\n" + task, [{"role": "user", "content": text}], [])
        except Exception:  # noqa: BLE001 - the template line is used instead
            return None
        line = (res.text or "").strip() if res is not None else ""
        ok, _ = check_reply(line, self._allowed_facts(sess, text), had_state_change=False)
        return line if ok and len(line.split()) <= 20 and "?" not in line else None

    def _frustrated(self, sess: Session, moves: list[str]) -> Reply:
        """"Tum samajh nahi rahe ho": a short apology, the cart in one line, and "what should I fix?".

        Args:
            sess: The call.
            moves: Moves taken so far this turn.

        Returns:
            The apology with the restated cart (pending ``more``), or with "what should I send?" when it is empty.
        """
        sess.unclear_streak = 0
        lines = [self._say(sess, "readback_line", **self._names(sess, k), qty=ln.quantity)
                 for k, ln in sorted(sess.cart.lines.items())]
        if not lines:
            rep = self._ask(sess, "order", "frustration_empty", {}, moves + ["acknowledge", "clarify"])
            sess.pending.prompt_key = "ask_order"
            return rep
        rep = self._ask(sess, "more", "frustration", {"lines": ", ".join(lines)}, moves + ["acknowledge", "clarify"])
        sess.pending.prompt_key, sess.pending.prompt_values = "what_to_change_2", {}
        return rep

    def _data_question(self, sess: Session, text: str, moves: list[str]) -> Reply | None:
        """Questions the database answers, and off-topic requests; a question never changes the cart.

        Order: "why this many / why this product?" (recommender explanations); "what did I order last time?"
        (history, after identity: CS15); "what do you have?" (in-stock catalogue, due items first); off-topic.

        Args:
            sess: The call.
            text: The retailer's words.
            moves: Moves taken so far this turn.

        Returns:
            The answer followed by the open question, or None when the turn is not such a question.
        """
        if sess.phase == "OPENING":
            return None
        if U.asks_why(text) and not U.asks_price(text) and not U.is_price_objection(text):
            out = self._why(sess, text, moves)
            if out is not None:
                return out
        if self._has_order_line(sess, text):
            return None
        if U.asks_last_orders(text) and not U.wants_repeat_all(text):
            return self._last_orders(sess, moves)
        if U.asks_catalog(text) and not re.search(r"naya|new|नया", U.fold(text)):
            return self._catalog(sess, text, moves)
        if U.is_off_topic(text) and not U.asks_price(text):
            return self._side_remark(sess, text, "off_topic", moves + ["back_off"])
        return None

    def _why(self, sess: Session, text: str, moves: list[str]) -> Reply | None:
        """Explain a quantity or a product from the recommender's real inputs, then re-ask the open question.

        The SKU is the one named, else the one whose offered or ordered quantity the retailer quoted ("23 kyon?"),
        else the open offer, else the product in focus.

        Args:
            sess: The call.
            text: The why-question.
            moves: Moves taken so far this turn.

        Returns:
            The explanation and the re-asked question, or None when there is nothing to explain.
            REQ: FR-05, FR-06.
        """
        p = sess.pending
        offer_sku = p.data.get("sku") if p is not None and p.kind == "offer" else None
        offer_qty = p.data.get("qty") if offer_sku else None
        q = parse_quantity(text)
        res = resolve_sku(self.repo, text, sess.retailer_id)
        sku = res.sku if res.status == "RESOLVED" else None
        if sku is None and q.value is not None:
            sku = offer_sku if q.value == offer_qty else next(
                (k for k, ln in sess.cart.lines.items() if ln.quantity == q.value), None)
        sku = sku or offer_sku or sess.context_sku or next(reversed(sess.cart.lines), None)
        if sku is None:
            return None
        names = self._names(sess, sku)
        line = sess.cart.lines.get(sku)
        parts: list[str] = []
        if U.why_target(text) == "qty":
            shown = offer_qty if sku == offer_sku and offer_qty else (line.quantity if line else None)
            info = recommender.explain_quantity(self.repo, sess.retailer_id, sku, self.s.business, sess.call_id)
            if line is not None and sku != offer_sku and line.source == "retailer":
                parts.append(self._say(sess, "why_qty_yours", qty=line.quantity))
            elif info is not None and (shown is None or shown == info["suggested"]):
                key = "why_qty_stock" if info["est_on_hand"] > 0 else "why_qty"
                parts.append(self._say(sess, key, last=info["last"], days=info["days"], avg=info["avg"],
                                       horizon=info["horizon_days"], on_hand=info["est_on_hand"],
                                       qty=shown or info["suggested"]))
                if info["capped"]:
                    parts.append(self._say(sess, "why_qty_capped"))
        if not parts:
            why = recommender.explain_product(self.repo, sess.retailer_id, sku, self.s.business, sess.call_id)
            if why is not None:
                parts.append(self._say(sess, f"why_{why['reason']}", **names, brand=self.repo.product(sku).brand,
                                       days=why["days"] or ""))
            elif U.why_target(text) == "qty":
                parts.append(self._say(sess, "why_qty_none"))
        if not parts:
            return None
        return self._answer_then_ask(sess, " ".join(parts), moves + ["answer_question"])

    def _catalog(self, sess: Session, text: str, moves: list[str]) -> Reply:
        """"Kya-kya hai?": up to four in-stock products, personalised (due items first, then preferred brands).

        Args:
            sess: The call.
            text: The question ("kuch khane wala?" limits it to food).
            moves: Moves taken so far this turn.

        Returns:
            The list and "shall I send any of these?", or "nothing like that in stock".
        """
        food = U.catalog_filter(text) == "food"
        due = [c["sku"] for c in recommender.replenishment_candidates(self.repo, sess.retailer_id, self.s.business,
                                                                     sess.call_id)]
        pref = set(self.repo.preference(sess.retailer_id).preferred_brands)
        others = [p.sku_id for p in sorted(self.repo.products(), key=lambda p: (p.brand not in pref, p.sku_id))]
        items: list[str] = []
        for sku in dict.fromkeys(due + others):
            if food and self.repo.product(sku).category not in FOOD_CATEGORIES:
                continue
            if sku in sess.cart.lines or sess.cart.available(sku) <= 0:
                continue
            items.append(sku)
            if len(items) == MAX_SPOKEN_ITEMS:
                break
        if sess.phase == "PURPOSE":
            sess.phase = "ORDER_CAPTURE"
        if not items:
            return self._reprompt(sess, moves + ["answer_question"], prefix="catalog_none")
        names = ", ".join(self.repo.product(k).display_name for k in items)
        return self._ask(sess, "order", "catalog_answer", {"items": names}, moves + ["answer_question"])

    def _last_orders(self, sess: Session, moves: list[str]) -> Reply:
        """"Maine pichhli baar kya liya tha?": up to three recent SKUs with dates, newest first, then the question.

        Only reached after identity is verified (``_data_question`` skips the opening), so no history is disclosed
        to an unverified person (CS15).

        Args:
            sess: The call.
            moves: Moves taken so far this turn.

        Returns:
            The recent orders and the re-asked open question.
        """
        states = sorted(sku_states(self.repo, sess.retailer_id), key=lambda st: (st.record.order_date, st.sku_id),
                        reverse=True)[:3]
        items = [self._say(sess, "last_order_item", date=st.record.order_date.strftime("%-d %B"),
                           name=self.repo.product(st.sku_id).display_name, qty=st.record.last_qty) for st in states]
        if sess.pending is None or sess.pending.kind in ("order", "more", "callback_offer"):
            # Decision: a short "any of these again?" after the history, over re-asking the open question, because
            # the open question was often the whole catalogue list (live call R007: two lists in one reply).
            return self._ask(sess, "order", "last_orders_q", {"items": "; ".join(items)},
                             moves + ["answer_question"])
        return self._answer_then_ask(sess, self._say(sess, "last_orders", items="; ".join(items)),
                                     moves + ["answer_question"])

    # ================================================================== callbacks, refusals, complaints
    def _refusal(self, sess: Session, moves: list[str], text: str = "") -> Reply:
        """Accept the first "no" (CS09); offer one callback, never re-pitch (S6).

        A refusal that already names a time ("aaj nahi, kal 11 baje call karna") books that callback at once; a "no"
        after lines were captured ends the list and goes to the read-back, because the retailer declines more items,
        not the order already given.

        Args:
            sess: The call.
            moves: Moves taken so far this turn.
            text: The retailer's words ("" when the caller has none).

        Returns:
            The read-back, the callback booking, a single callback offer, or the closing line when a callback was
            already offered in this call. REQ: CS09, S6.
        """
        if sess.cart.lines and sess.cart.status == "OPEN":
            return self._read_back(sess, moves)
        # A call whose main event was a logged complaint keeps that outcome (end_call enum: COMPLAINT_LOGGED).
        sess.outcome = "COMPLAINT_LOGGED" if sess.complaint_logged else "NOT_INTERESTED"
        sess.phase, sess.refused = "NOT_INTERESTED", True
        when = self._resolve_when(sess, text) \
            if text else None
        if when is not None and when.when is not None and when.note != "any_time":
            sess.callback_offered = True
            return self._book_callback(sess, text, when, "declined today", moves + ["back_off"])
        if sess.callback_offered:
            return self._end(sess, sess.outcome, "closing", moves + ["close"])
        sess.callback_offered = True
        return self._ask(sess, "callback_offer", "callback_offer", {}, moves + ["back_off", "schedule_callback"],
                         data={"reason": "declined today"})

    def _on_callback(self, sess: Session, text: str, moves: list[str]) -> Reply | None:
        """The answer to a callback offer ("shall I call later?") or a time question ("when should I call?").

        Rules: an order instead of a time is an order (after a refusal it is confirmed first: E58); a time in the
        words is booked (moved into calling hours and proposed when needed); after a proposed time, a yes keeps it;
        "any time" or a yes to the time question books the next day at the start of the retailer's window; a no to
        the offer closes politely; after two answers with no usable time the default is booked instead of asking a
        third time.

        Args:
            sess: The call; ``sess.pending`` is ``callback_offer`` or ``callback_time``.
            text: The retailer's words.
            moves: Moves taken so far this turn.

        Returns:
            The booking and close, a time question, the close, or None when the turn is about something else.
            REQ: CS02, S6, E38.
        """
        p = sess.pending
        assert p is not None
        lang = sess.language
        reason = p.data.get("reason", "retailer request")
        if self._is_order_request(sess, text):
            # An order in reply to a callback offer ("nahi, Livon ke 6 bhej do") is an order, not a "no".
            if sess.refused and sess.phase == "NOT_INTERESTED":
                return self._confirm_intent_after_refusal(sess, text, moves)
            sess.pending = None
            return None
        when = self._resolve_when(sess, text)
        if when.when is not None and when.note != "any_time":
            return self._book_callback(sess, text, when, reason, moves)
        proposed = p.data.get("proposed")
        if proposed and self._accepts(text, lang):
            return self._book_callback(sess, text, CallbackTime(datetime.fromisoformat(proposed), True), reason, moves,
                                       accepted=True)
        no = U.is_negative(text) and not U.has_yes_word(text, lang)
        if p.kind == "callback_offer" and (no or U.is_refusal(text) or U.declines_offer(text) or U.is_done(text)):
            return self._end(sess, sess.outcome or "NOT_INTERESTED", "closing", moves + ["close"])
        if when.note == "any_time" or (p.kind == "callback_time" and not proposed and U.is_affirmative(text, lang)):
            return self._book_callback(sess, text, self._default_callback(sess), reason, moves, accepted=True)
        if p.kind == "callback_offer" and (U.is_affirmative(text, lang) or U.is_go_ahead(text, lang)):
            return self._ask(sess, "callback_time", "callback_ask_time", {}, moves + ["schedule_callback"],
                             data={"reason": reason})
        if self._other_intent(text) or self._has_order_line(sess, text):
            sess.pending = None
            return None
        n = sess.clarify_counts.get("callback_time", 0) + 1
        sess.clarify_counts["callback_time"] = n
        if n >= self.s.understanding.max_clarifications_per_slot:
            if p.kind == "callback_offer":
                # The retailer never accepted a callback: close politely and book nothing (a callback nobody asked
                # for is an unwanted call).
                return self._end(sess, sess.outcome or "NOT_INTERESTED", "closing", moves + ["close"])
            # Decision: book the default time over asking a third time, because the retailer agreed to a callback
            # and the exact hour matters less than not looping; the time is said aloud.
            return self._book_callback(sess, text, self._default_callback(sess), reason, moves, accepted=True)
        return self._ask(sess, "callback_time", "callback_ask_time", {}, moves + ["schedule_callback"],
                         data={"reason": reason})

    def _default_callback(self, sess: Session) -> CallbackTime:
        """The default callback time: the next day at the start of the retailer's preferred window.

        Args:
            sess: The call.

        Returns:
            The callback time (not an adjustment: the window start is inside calling hours).
        """
        day = self.clock().date() + timedelta(days=1)
        return CallbackTime(datetime.combine(day, self._window_start(sess)), False, "default")

    def _cancel_order(self, sess: Session, text: str, moves: list[str]) -> Reply:
        """"Order cancel kar do": nothing is placed, the draft is stored as CANCELLED, one callback is offered (E24).

        Decision: a fresh cart replaces the cancelled one, over clearing its lines in place, so an order taken after
        the retailer changes their mind (asked first: E58) can never carry a cancelled line.

        Args:
            sess: The call (its cart has lines).
            text: The retailer's words.
            moves: Moves taken so far this turn.

        Returns:
            "Order cancelled, nothing will be sent. Shall I call later?" with a pending ``callback_offer``.
        """
        r = sess.cart.cancel()
        self.repo.add_record("OrderDraft", r.data["draft"], retailer_id=sess.retailer_id, call_id=sess.call_id)
        sess.cart = Cart(self.repo, self.s, sess.retailer_id, sess.call_id, channel=sess.channel,
                         language=sess.language)
        sess.outcome, sess.phase, sess.refused, sess.callback_offered = "NO_ORDER", "NOT_INTERESTED", True, True
        sess.queued_lines = []
        return self._ask(sess, "callback_offer", "order_cancelled", {}, moves + ["back_off", "schedule_callback"],
                         data={"reason": "order cancelled"}, events=[{"tool": "cancel_order", "text": text}])

    def _drop_order(self, sess: Session, text: str, moves: list[str]) -> Reply:
        """"Kuch nahi, mat karo" at the read-back: nothing is placed, the draft is kept as CANCELLED, polite close.

        Decision: close without a callback offer, over the order-cancel flow's "shall I call later?", because the
        retailer has just said not to go ahead and a further question after that is pushy (CS09).

        Args:
            sess: The call (its cart has lines).
            text: The retailer's words.
            moves: Moves taken so far this turn.

        Returns:
            The close (``end=True``); no order reaches the OMS. REQ: E24, I6.
        """
        r = sess.cart.cancel()
        self.repo.add_record("OrderDraft", r.data["draft"], retailer_id=sess.retailer_id, call_id=sess.call_id)
        sess.cart = Cart(self.repo, self.s, sess.retailer_id, sess.call_id, channel=sess.channel,
                         language=sess.language)
        sess.queued_lines = []
        rep = self._end(sess, "NO_ORDER", "order_dropped", moves + ["back_off", "close"])
        rep.events.append({"tool": "cancel_order", "text": text})
        return rep

    def _book_callback(self, sess: Session, text: str, when: Any, reason: str, moves: list[str],
                       *, accepted: bool = False) -> Reply:
        """Create the callback task and close (CS02, S6, E38); a time moved into calling hours is proposed first.

        Args:
            sess: The call.
            text: The retailer's words for the time (stored as ``requested_text``).
            when: The resolved time (``CallbackTime`` with ``when`` and ``adjusted``).
            reason: Why the callback is booked (busy, declined today, back in stock ...).
            moves: Moves taken so far this turn.
            accepted: True when the retailer already accepted this time (a proposed time, or the default).

        Returns:
            The booking confirmation and close; when the time had to move into calling hours and was not yet
            accepted, the adjusted time is proposed (no task is written until the retailer agrees).
        """
        spoken = self._spoken_when(sess, when.when)
        if when.adjusted and not accepted:
            sess.pending = Pending("callback_time", {"reason": reason, "proposed": when.when.isoformat()},
                                   "callback_adjusted", {"when": spoken})
            return Reply(self._say(sess, "callback_adjusted", when=spoken), sess.phase, sess.language,
                         moves + ["schedule_callback"])
        task = CallbackTask(retailer_id=sess.retailer_id, call_id=sess.call_id, due_at=when.when.isoformat(),
                            reason=reason, requested_text=text, adjusted_into_hours=when.adjusted)
        flags = ["requested_outside_calling_hours"] if getattr(when, "outside_hours", False) else []
        # The audit flag rides on the stored record (the CallbackTask model has no flags field yet).
        self.repo.add_record("CallbackTask", {**task.model_dump(), "audit_flags": flags},
                             retailer_id=sess.retailer_id, call_id=sess.call_id)
        outcome = "CALLBACK_SCHEDULED" if not sess.cart.lines else sess.outcome or "CALLBACK_SCHEDULED"
        rep = self._end(sess, outcome, "callback_booked", moves + ["schedule_callback"], values={"when": spoken})
        rep.events.append({"tool": "schedule_callback", "due_at": task.due_at})
        return rep

    def _complaint(self, sess: Session, text: str, moves: list[str]) -> Reply:
        """Complaint about a previous order (S3, CS06): resolve the SKU first, then quote the record.

        Args:
            sess: The call.
            text: The complaint.
            moves: Moves taken so far this turn.

        Returns:
            The quoted last order of the SKU meant, or a "which product?" question with up to three of the
            retailer's bought SKUs (matched by name or pack, else the most recent orders: D22).
        """
        bought = {h.sku_id: h for h in self.repo.history(sess.retailer_id)}
        res = resolve_sku(self.repo, text, sess.retailer_id)
        if res.sku and res.sku in bought:
            return self._complaint_for(sess, res.sku, moves, text)
        cands = [k for k in res.candidates if k in bought] if res.status == "AMBIGUOUS" else []
        if not cands:
            heard = _measures(text)
            by_pack = [k for k in bought if heard and _pack(self.repo.product(k).pack_size) in heard]
            cands = sorted(by_pack, key=lambda k: bought[k].order_date, reverse=True)
        if not cands:
            # "200 ml" may match two recent transactions (D22): offer the most recent ones by date.
            cands = [h.sku_id for h in sorted(bought.values(), key=lambda h: h.order_date, reverse=True)[:2]]
        if len(cands) == 1:
            return self._complaint_for(sess, cands[0], moves, text)
        opts = [self.repo.product(k).display_name for k in cands[:3]]
        return self._ask(sess, "complaint_sku", "complaint_which_sku", {"options": self._join_options(sess, opts)},
                         moves + ["handle_complaint"], data={"candidates": cands[:3], "text": text})

    def _complaint_for(self, sess: Session, sku: str, moves: list[str], text: str = "") -> Reply:
        """Quote the last order of that SKU (get_last_order), then log the complaint or ask what arrived.

        Args:
            sess: The call.
            sku: A SKU the retailer has bought.
            moves: Moves taken so far this turn.
            text: The complaint's words (a reported quantity or damage in them is logged at once).

        Returns:
            The quote and the logged complaint when the words say what happened; otherwise the acknowledgement with
            the last order's date and quantity and a pending ``complaint_qty`` question that carries the transaction
            ID as ``order_ref``. REQ: CS06, S3.
        """
        h = next(h for h in self.repo.history(sess.retailer_id) if h.sku_id == sku)
        names = self._names(sess, sku)
        date = h.order_date.strftime("%-d %B")
        data = {"sku": sku, "order_ref": h.transaction_id, "expected": h.last_qty}
        event = {"tool": "get_last_order", "sku_id": sku, "transaction_id": h.transaction_id}
        ctype = U.complaint_type(text)
        reported = self._reported_qty(text)
        if ctype != "wrong_quantity" or reported is not None:
            # The complaint already says what happened ("5 ki jagah 3 aaye", "2 bottle leak thi"): quote the record
            # and log it, over asking "how many came?" again.
            quote = self._say(sess, "complaint_quote", **names, date=date, qty=h.last_qty)
            rep = self._log_complaint(sess, data, reported, text, moves, ctype=ctype)
            return Reply(f"{quote} {rep.text}", rep.phase, rep.language, rep.moves, [event, *rep.events], rep.end)
        return self._ask(sess, "complaint_qty", "complaint_ack", {**names, "date": date, "qty": h.last_qty},
                         moves + ["handle_complaint"], data=data, events=[event])

    @staticmethod
    def _reported_qty(text: str) -> int | None:
        """The quantity a complaint says arrived: "5 ki jagah 3 aaye" = 3, "sirf 3 mile" = 3, "3 தான் வந்தது" = 3.

        Args:
            text: The complaint.

        Returns:
            The reported quantity, or None when the words do not say it.
        """
        nums = [int(m) for m in parse_quantity(text).mentions if m.denominator == 1]
        if not nums:
            return None
        t = U.fold(text)
        if INSTEAD_WORDS.search(t) and len(nums) >= 2:
            return nums[-1]
        if ONLY_WORDS.search(t) or re.search(r"(?<![\w\u0900-\u0dff])(kam|कम|short)(?![\w\u0900-\u0dff])", t):
            return nums[-1]
        return None

    def _log_complaint(self, sess: Session, data: dict[str, Any], reported: int | None, text: str,
                       moves: list[str], ctype: str = "wrong_quantity") -> Reply:
        """ComplaintTicket + Escalation (high if nothing arrived), then offer to continue the order.

        Args:
            sess: The call.
            data: The complaint's facts: ``sku``, ``order_ref`` (transaction ID) and ``expected`` quantity.
            reported: The quantity the retailer says arrived (0 = nothing; None = not stated, e.g. damage).
            text: The retailer's words (stored as the description).
            moves: Moves taken so far this turn.
            ctype: Ticket type: ``wrong_quantity``, ``damaged`` or ``wrong_item``.

        Returns:
            The apology line with an offer to continue the order.
        """
        ticket = ComplaintTicket(retailer_id=sess.retailer_id, call_id=sess.call_id, type=ctype,
                                 sku_id=data["sku"], order_ref=data["order_ref"], expected_qty=data["expected"],
                                 reported_qty=reported, description=text,
                                 severity="high" if reported == 0 else "normal")
        tid = self._record("ComplaintTicket", sess, ticket)
        sess.complaint_logged = True
        p = self.repo.product(data["sku"])
        detail = f"reported {reported}" if reported is not None else ctype.replace("_", " ")
        self._escalate(sess, "complaint", "high" if reported == 0 else "normal",
                       [f"Complaint on {data['order_ref']} ({p.display_name}): expected {data['expected']}, "
                        f"{detail}."], complaint_ref=tid)
        sess.phase = "ORDER_CAPTURE"
        return self._ask(sess, "continue_order", "complaint_logged", {}, moves + ["handle_complaint", "escalate"],
                         events=[{"tool": "log_complaint", "order_ref": data["order_ref"]}])

    # ================================================================== identity and LLM
    def _identity_verified(self, sess: Session, text: str, moves: list[str]) -> Reply:
        """Identity confirmed: record consent, then state the personalised purpose (history now allowed).

        Args:
            sess: The call.
            text: The confirming turn (it may already carry an order line: "haan, 10 Parachute bhejo").
            moves: Moves taken so far this turn.

        Returns:
            The order line's reply when the turn carries one; the "same as last time" proposal (E12); the offer to
            resume an earlier call's unconfirmed order (E44); else the purpose line naming the top due SKU (its last
            order and days since), or a generic purpose line.
        """
        sess.phase = "PURPOSE"
        self._record("ConsentRecord", sess, ConsentRecord(retailer_id=sess.retailer_id, call_id=sess.call_id,
                                                           purpose="recording_and_order_call", granted=True,
                                                           language=sess.language,
                                                           created_at=self.clock().isoformat()))
        self._close_retries(sess)
        if U.is_complaint(text):
            sess.phase = "ORDER_CAPTURE"
            return self._complaint(sess, text, moves)
        if U.is_busy(text) or U.is_refusal(text):
            # "Haan ji, par abhi busy hoon": the shop is confirmed and the time is declined.
            out = self._phase_rules(sess, text, moves)
            if out is not None:
                return out
        if self._has_order_line(sess, text):
            sess.phase, sess.resume = "ORDER_CAPTURE", None
            return self._order_line(sess, text, moves=moves)
        if U.wants_repeat_all(text):
            sess.phase, sess.resume = "ORDER_CAPTURE", None
            return self._propose_repeat_all(sess, moves)
        if sess.resume:
            return self._offer_resume(sess, moves)
        top = recommender.replenishment_candidates(self.repo, sess.retailer_id, self.s.business, sess.call_id)
        if top and has_template(sess.language, "purpose"):
            c = top[0]
            sess.purpose_sku = c["sku"]  # never re-pitched with the same sentence (see _offer_replenishment)
            sess.purpose_qty = c["suggested"] or None
            sess.context_sku = c["sku"]
            return self._ask(sess, "purpose", "purpose", {**self._names(sess, c["sku"]), "last": c["last"],
                                                          "days": c["days_since"]}, moves + ["acknowledge"])
        key = "purpose_generic" if has_template(sess.language, "purpose_generic") else "ask_order"
        return self._ask(sess, "purpose", key, {}, moves + ["acknowledge"])

    def _llm_turn(self, sess: Session, text: str, moves: list[str]) -> Reply:
        """Open-ended turn: ask the LLM, map tool calls to engine actions, check the reply with the rails.

        Args:
            sess: The call.
            text: The retailer's words.
            moves: Moves taken so far this turn.

        Returns:
            The engine's own action for a recognised tool call (order line re-resolved from the raw words, callback,
            complaint, escalation, opt-out confirmation, end of call); else the LLM's text if the rails pass it;
            else a repeat request. When every provider fails: a callback offer and a ``system_failure`` escalation.
        """
        if self.llm is None:
            return self._unclear(sess)
        from telecaller.dialogue.prompts import TOOLS, system_prompt
        history = [{"role": "assistant" if t["role"] == "agent" else "user", "content": t["text"]}
                   for t in sess.turns[-8:] if "silence" not in t.get("moves", [])]
        result = self.llm.chat(system_prompt(self, sess), history, TOOLS)
        if result is None:
            self._escalate(sess, "system_failure", "normal", ["Every LLM provider failed during the call."])
            return self._ask(sess, "callback_offer", "system_failure", {}, moves + ["schedule_callback"],
                             data={"reason": "system failure"})
        for call in result.tool_calls:
            name = call.get("name")
            if name == "update_order_line" and self._has_order_line(sess, text):
                return self._order_line(sess, text, moves=moves)  # re-resolve from the RAW utterance (D10)
            if name == "update_order_line" and sess.context_sku and sess.context_sku not in sess.declined \
                    and not U.is_question(text) and (parse_quantity(text).value is not None or U.has_go_verb(text)):
                # "Wahi bhej do": no product words, so the line is the product in focus; the quantity still comes
                # from the retailer's own words (or is asked), never from the LLM's arguments. A question or a turn
                # with no number and no "send" verb never becomes an order line, whatever the LLM asked for (E55).
                return self._order_line(sess, text, sku=sess.context_sku, moves=moves)
            if name == "cancel_order" and sess.cart.lines and U.wants_cancel_order(text):
                return self._cancel_order(sess, text, moves)
            if name == "schedule_callback":
                when = self._resolve_when(sess, text)
                if when.when is not None:
                    return self._book_callback(sess, text, when, "retailer request", moves)
                return self._ask(sess, "callback_time", "callback_ask_time", {}, moves + ["schedule_callback"])
            if name == "log_complaint":
                return self._complaint(sess, text, moves)
            if name == "escalate_to_human":
                self._escalate(sess, "human_requested", "normal", ["Retailer asked for a person (LLM-detected)."])
                return self._ask(sess, "continue_order", "human_ack", {}, moves + ["escalate"])
            if name == "set_do_not_call":
                # Safety: an opt-out that code did not detect is confirmed before it is recorded.
                return self._ask(sess, "dnc_confirm", "dnc_confirm", {}, moves + ["clarify"])
            if name == "end_call":
                return self._end(sess, sess.outcome or "NO_ORDER", "closing", moves + ["close"])
        ok, reason = check_reply(result.text, self._allowed_facts(sess, text), had_state_change=False)
        if ok and result.text:
            sess.unclear_streak = 0
            return Reply(result.text, sess.phase, sess.language, moves + ["answer_question"],
                         [{"llm": result.provider, "latency_s": round(result.latency_s, 3)}])
        return self._unclear(sess, blocked=reason)

    def _allowed_facts(self, sess: Session, text: str) -> dict[str, set[str]]:
        """Numbers and brands an LLM reply may mention (grounding and SKU-mention rails).

        Args:
            sess: The call (cart lines, offered SKUs, the product in focus).
            text: The retailer's words (numbers and brands they said may be repeated back).

        Returns:
            ``{"numbers": ..., "brands": ...}`` as sets of strings (brands in lower case).
        """
        nums: set[str] = {"2"}
        brands: set[str] = set()
        skus = set(sess.cart.lines) | sess.offered | ({sess.context_sku} if sess.context_sku else set())
        for k in skus:
            p = self.repo.product(k)
            brands.add(p.brand.lower())
            nums |= {str(p.mrp_inr), str(p.billing_price_inr), str(p.margin_inr), p.pack_size.split()[0]}
        for ln in sess.cart.lines.values():
            nums.add(str(ln.quantity))
        if sess.cart.lines:
            nums.add(str(sum(ln.quantity * self.repo.product(k).billing_price_inr
                             for k, ln in sess.cart.lines.items())))
        # History facts the agent itself may quote: last and previous quantities and days since the last order.
        for h in self.repo.history(sess.retailer_id):
            if h.sku_id in skus or h.sku_id == sess.purpose_sku:
                nums |= {str(h.last_qty), str(h.previous_qty), str(h.days_since_last_order)}
        if sess.purpose_qty:
            nums.add(str(sess.purpose_qty))
        if sess.context:
            # Decision: the rails allow exactly what the prompt showed (the context pack, rendered with the same
            # identity rule), over a separate list, so a fact the model was given can be quoted and nothing else.
            shown = render_context(sess.context, sess.phase != "OPENING")
            nums |= set(re.findall(r"\d+", shown))
            brands |= {p.brand.lower() for p in self.repo.products() if p.brand.lower() in shown.lower()}
        nums |= set(re.findall(r"\d+", text))
        return {"numbers": nums, "brands": brands | {b.lower() for b in self._brands_in(text)}}

    def _brands_in(self, text: str) -> set[str]:
        """Brands the retailer named this turn.

        Args:
            text: The retailer's words.

        Returns:
            The brand the resolver recognised as a one-element set, or an empty set.
        """
        res = resolve_sku(self.repo, text)
        return {res.brand} if res.brand else set()

    # ================================================================== silence, dropped calls and resuming (E31, E44)
    def _silence_reprompt(self, sess: Session, key: str) -> Reply:
        """"Hello, can you hear me?" followed by the question the agent is waiting on (E31).

        Args:
            sess: The call.
            key: ``silence_1`` or ``silence_2``.

        Returns:
            The re-prompt: the identity question during the opening (never the whole opening again), a short
            "can we talk for two minutes?" after the purpose line, the read-back total at the read-back (the version
            stays the same), otherwise the pending question re-rendered.
        """
        p = sess.pending
        if p is not None and p.kind == "identity":
            question = self._say(sess, "identity_retry", shop=self.repo.retailer(sess.retailer_id).retailer_name)
        elif p is not None and p.kind == "purpose" and has_template(sess.language, "purpose_retry"):
            question = self._say(sess, "purpose_retry")
        elif p is not None and p.kind == "readback" and p.data.get("total") is not None:
            question = self._say(sess, "readback_total", total=p.data["total"])
        else:
            question = self._reprompt(sess, []).text
        return Reply(f"{self._say(sess, key)} {question}".strip(), sess.phase, sess.language, ["silence_reprompt"])

    def _book_retry(self, sess: Session, reason: str) -> CallbackTask:
        """Book the automatic retry for a call that dropped or got no answer (E31, E44).

        The retry falls ``business.retry_gap_min`` later inside the retailer's preferred window (C-2), and points at
        this call (``resume_call_id``) when the cart has lines, so the next call can offer to resume them. After
        ``business.max_auto_retries`` automatic retries on the same day, the task goes to a person (``owner="human"``)
        instead of another automatic attempt.

        Args:
            sess: The call.
            reason: ``call_dropped`` or ``no_response``.

        Returns:
            The booked task.
        """
        when = next_retry_time(self.clock(), self.s.business.retry_gap_min, self._window(sess), self.s.calling_hours)
        assert when.when is not None
        day = when.when.date().isoformat()
        earlier = [t for t in self.repo.records("CallbackTask", retailer_id=sess.retailer_id)
                   if t.get("reason") in RETRY_REASONS and str(t.get("due_at", "")).startswith(day)]
        owner = "human" if len(earlier) >= self.s.business.max_auto_retries else "agent"
        task = CallbackTask(retailer_id=sess.retailer_id, call_id=sess.call_id, due_at=when.when.isoformat(),
                            reason=reason, requested_text="", owner=owner, adjusted_into_hours=when.adjusted,
                            resume_call_id=sess.call_id if sess.cart.lines else None)
        self._record("CallbackTask", sess, task)
        return task

    def _find_resume(self, retailer_id: str) -> dict[str, Any] | None:
        """The unconfirmed order of the retailer's last cut-off call, if a retry for it is still open (E44).

        Args:
            retailer_id: The retailer being called.

        Returns:
            ``{"task_id", "call_id", "lines"}`` with the draft's lines, or None when there is no open automatic retry
            with a draft, or the retry is more than ``business.min_days_between_calls`` days overdue (a stale order
            is not read back to the retailer).
        """
        tasks = [t for t in self.repo.records("CallbackTask", retailer_id=retailer_id)
                 if t.get("status", "OPEN") == "OPEN" and t.get("reason") in RESUME_REASONS and t.get("resume_call_id")]
        if not tasks:
            return None
        task = tasks[-1]
        overdue = self.clock() - datetime.fromisoformat(task["due_at"])
        if overdue > timedelta(days=self.s.business.min_days_between_calls):
            return None
        drafts = self.repo.records("OrderDraft", call_id=task["resume_call_id"])
        lines = [(ln["sku_id"], int(ln["quantity"])) for ln in drafts[-1]["lines"]] if drafts else []
        return {"task_id": task["_id"], "call_id": task["resume_call_id"], "lines": lines} if lines else None

    def _close_retries(self, sess: Session) -> None:
        """Mark the retailer's open automatic retries done: this call reached the retailer (identity verified).

        Args:
            sess: The call that reached the retailer.
        """
        for t in self.repo.records("CallbackTask", retailer_id=sess.retailer_id):
            if t.get("status", "OPEN") == "OPEN" and t.get("reason") in RESUME_REASONS:
                payload = {k: v for k, v in t.items() if not k.startswith("_")}
                payload.update(status="DONE", closed_by_call_id=sess.call_id)
                self.repo.update_record(t["_id"], payload)

    def _offer_resume(self, sess: Session, moves: list[str]) -> Reply:
        """"Our last call got cut off. The order then had: ... Shall we continue with it?" (E44).

        Args:
            sess: The call (``sess.resume`` is set).
            moves: Moves taken so far this turn.

        Returns:
            The offer, with a pending ``resume`` question. Nothing enters the cart until the retailer says yes, and the
            order is confirmed only through the usual read-back.
        """
        assert sess.resume is not None
        lines = "; ".join(self._say(sess, "readback_line", **self._names(sess, k), qty=q)
                          for k, q in sess.resume["lines"])
        return self._ask(sess, "resume", "resume_offer", {"lines": lines}, moves + ["offer_resume"],
                         data={"lines": sess.resume["lines"], "from": sess.resume["call_id"]})

    def _on_resume(self, sess: Session, text: str, moves: list[str]) -> Reply | None:
        """The answer to the resume offer: yes restores the lines (stock re-checked), no starts afresh.

        A product named without a yes or a no continues the old order and adds the new line, since the retailer heard
        "shall we continue?" and went on ordering.

        Args:
            sess: The call; ``sess.pending`` is the ``resume`` question.
            text: The retailer's answer.
            moves: Moves taken so far this turn.

        Returns:
            The restored order with "anything else?" (or the new line's reply); "let's start afresh" with the order
            question; None when the retailer declined and named a product (the phase rules take it); or a repeat of the
            question.
        """
        p = sess.pending
        assert p is not None
        named = self._has_order_line(sess, text)
        declined = (U.is_negative(text) and not U.is_affirmative(text)) or U.is_refusal(text)
        if declined:
            sess.pending, sess.resume, sess.phase = None, None, "ORDER_CAPTURE"
            if named:
                return None
            ask = self._ask(sess, "order", "ask_order", {}, moves + ["back_off"])
            return Reply(f"{self._say(sess, 'resume_fresh')} {ask.text}", sess.phase, sess.language, ask.moves)
        if U.is_affirmative(text) or named or U.asks_for_this_call(text):
            sess.pending = None
            return self._restore_lines(sess, p.data, text if named else "", moves)
        return self._clarify_again(sess, "resume", moves)

    def _restore_lines(self, sess: Session, data: dict[str, Any], extra: str, moves: list[str]) -> Reply:
        """Put a cut-off call's lines back in the cart, each capped by today's stock at the mapped distributor (I2).

        Args:
            sess: The call.
            data: The ``resume`` question's data: ``lines`` and ``from`` (the earlier call ID).
            extra: Words naming a further product to take after the restored lines ("" for none).
            moves: Moves taken so far this turn.

        Returns:
            "I've put that order back", any stock notes, then "anything else?" (or the extra line's reply).
        """
        sess.phase, sess.resume = "ORDER_CAPTURE", None
        notes, events = self._apply_lines(sess, data["lines"], f"resumed from {data['from']}")
        head = " ".join([self._say(sess, "resume_done"), *notes])
        if extra:
            follow = self._order_line(sess, extra, moves=moves)
            return Reply(f"{head} {follow.text}", follow.phase, follow.language, follow.moves + ["resume_order"],
                         events + follow.events, follow.end)
        sess.pending = Pending("more", prompt_key="anything_else")
        return Reply(f"{head} {self._say(sess, 'anything_else')}", sess.phase, sess.language,
                     moves + ["resume_order"], events)

    def _apply_lines(self, sess: Session, lines: list[tuple[str, int]], utterance: str,
                     source: str = "retailer") -> tuple[list[str], list[dict[str, Any]]]:
        """Add several lines at once (a resumed order, "same as last time for everything"), re-checking stock.

        Args:
            sess: The call.
            lines: ``(sku, quantity)`` pairs.
            utterance: The audit-trail text stored on each cart change.
            source: The order-line source (``retailer``: the retailer asked for these lines).

        Returns:
            Spoken notes for lines that are out of stock or capped by stock, and one ``update_order_line`` event per
            line added (a line above the sanity limit is held for re-confirmation at the read-back, I5).
        """
        notes: list[str] = []
        events: list[dict[str, Any]] = []
        for sku, qty in lines:
            available = sess.cart.available(sku)
            if available <= 0:
                notes.append(self._say(sess, "repeat_all_oos", **self._names(sess, sku)))
                continue
            take = min(qty, available)
            r = sess.cart.apply(sku, take, "set", source, utterance)
            if r.code not in ("OK", "SANITY_CONFIRM"):
                continue
            if take < qty:
                notes.append(self._say(sess, "repeat_all_limited", **self._names(sess, sku), available=take))
            sess.context_sku = sku
            events.append({"tool": "update_order_line", "sku_id": sku, "qty": take})
        return notes, events

    # ================================================================== "same as last time for everything" (E12)
    def _propose_repeat_all(self, sess: Session, moves: list[str]) -> Reply:
        """Propose the usual order: the most-due bought SKUs at their last quantities, stock-checked (E12).

        Orders in the data are per SKU, each with its own date (D22), so there is no single "last order" to copy. The
        agent proposes the ``REPEAT_ALL_MAX_LINES`` bought SKUs with the highest due ratio that are in stock at the
        mapped distributor, each at its last-order quantity capped by stock; it names one due SKU that is out of stock
        and every capped line. Nothing enters the cart before the retailer says yes.

        Args:
            sess: The call.
            moves: Moves taken so far this turn.

        Returns:
            The proposal with a pending ``repeat_all`` question, or the order question when nothing is in stock.
        """
        lines: list[tuple[str, int]] = []
        notes: list[str] = []
        oos_named = False
        for st in sorted(sku_states(self.repo, sess.retailer_id, sess.call_id), key=lambda st: -st.due_ratio):
            sku = st.record.sku_id
            if sku in sess.cart.lines:
                continue
            available = sess.cart.available(sku)
            if available <= 0:
                if not oos_named and st.is_due(self.s.business):
                    notes.append(self._say(sess, "repeat_all_oos", **self._names(sess, sku)))
                    oos_named = True
                continue
            take = min(st.record.last_qty, available)
            if take < st.record.last_qty:
                notes.append(self._say(sess, "repeat_all_limited", **self._names(sess, sku), available=take))
            lines.append((sku, take))
            if len(lines) == REPEAT_ALL_MAX_LINES:
                break
        if not lines:
            return self._ask(sess, "order", "repeat_all_none", {}, moves + ["ask_quantity"])
        spoken = "; ".join(self._say(sess, "readback_line", **self._names(sess, k), qty=q) for k, q in lines)
        ask = self._ask(sess, "repeat_all", "repeat_all", {"lines": spoken}, moves + ["recommend_replenishment"],
                        data={"lines": lines})
        return Reply(" ".join([*notes, ask.text]), ask.phase, ask.language, ask.moves,
                     [{"tool": "get_retailer_context", "proposed": [k for k, _ in lines]}])

    def _on_repeat_all(self, sess: Session, text: str, moves: list[str]) -> Reply | None:
        """The answer to the "same as last time" proposal (E12).

        Args:
            sess: The call; ``sess.pending`` is the ``repeat_all`` question.
            text: The retailer's answer.
            moves: Moves taken so far this turn.

        Returns:
            The lines added (then the extra product the retailer named, if any) and "anything else?"; "no problem"
            and the order question after a no; None when the retailer named their own product instead; or a repeat of
            the question.
        """
        p = sess.pending
        assert p is not None
        named = self._has_order_line(sess, text)
        declined = (U.is_negative(text) and not U.is_affirmative(text)) or U.is_refusal(text)
        if declined:
            sess.pending = None
            if named:
                return None
            ask = self._ask(sess, "order", "ask_order", {}, moves + ["back_off"])
            return Reply(f"{self._say(sess, 'decline_ack')} {ask.text}", sess.phase, sess.language, ask.moves)
        if U.is_affirmative(text) or U.asks_for_this_call(text):
            sess.pending = None
            notes, events = self._apply_lines(sess, p.data["lines"], text)
            head = " ".join([self._say(sess, "repeat_all_added", n=len(events)), *notes])
            if named:
                follow = self._order_line(sess, text, moves=moves)
                return Reply(f"{head} {follow.text}", follow.phase, follow.language, follow.moves,
                             events + follow.events, follow.end)
            sess.pending = Pending("more", prompt_key="anything_else")
            return Reply(f"{head} {self._say(sess, 'anything_else')}", sess.phase, sess.language,
                         moves + ["acknowledge"], events)
        if named:
            sess.pending = None
            return None
        return self._clarify_again(sess, "repeat_all", moves)

    # ================================================================== intent contradictions (E58)
    def _is_order_request(self, sess: Session, text: str) -> bool:
        """True when a turn asks for goods today: a named product with a quantity or a request word, or "repeat all".

        Args:
            sess: The call.
            text: The retailer's words.

        Returns:
            Whether the turn is an order request (a refusal, complaint, past purchase or shelf-stock remark is not).
        """
        if U.is_refusal(text) or U.is_complaint(text) or U.is_past_claim(text) or U.stock_statement(text) is not None:
            return False
        if U.wants_repeat_all(text):
            return True
        return self._has_order_line(sess, text) and (parse_quantity(text).value is not None
                                                     or U.asks_for_this_call(text))

    def _confirm_intent_after_refusal(self, sess: Session, text: str, moves: list[str]) -> Reply:
        """An order right after "not interested" (E58): ask once whether the retailer changed their mind.

        Decision: one short question that already names the line ("earlier you said no; so shall I send 10 Parachute
        Hair Cream?"), over taking the order silently or asking a bare "are you sure?", because the retailer answers
        the intent and the line in one word and nothing reaches the cart on a misheard "no".

        Args:
            sess: The call (refused earlier in this call).
            text: The order request.
            moves: Moves taken so far this turn.

        Returns:
            The question, with a pending ``intent_confirm`` that keeps the request's words.
        """
        res = resolve_sku(self.repo, text, sess.retailer_id, sess.context_sku)
        q = parse_quantity(text)
        if res.status == "RESOLVED" and res.sku and q.value is not None and not q.needs_clarification \
                and not U.wants_repeat_all(text):
            key, values = "intent_after_refusal_line", {**self._names(sess, res.sku), "qty": q.value}
        else:
            key, values = "intent_after_refusal", {}
        return self._ask(sess, "intent_confirm", key, values, moves + ["resolve_contradiction"],
                         data={"kind": "refusal", "text": text,
                               "sku": res.sku if res.status == "RESOLVED" else None})

    def _stock_full_check(self, sess: Session, sku: str, qty: int, action: str, source: str, text: str,
                          moves: list[str]) -> Reply | None:
        """An order for a SKU the retailer called fully stocked in this call (E58): confirm the quantity first.

        Args:
            sess: The call.
            sku: The SKU being ordered.
            qty: The quantity heard.
            action: ``set`` or ``add``.
            source: The order-line source.
            text: The retailer's words.
            moves: Moves taken so far this turn.

        Returns:
            The question ("you said the shelf is full; shall I still send N?") with a pending ``intent_confirm``; None
            when the SKU was not called full, or the retailer already said "phir bhi" (the line is then taken).
        """
        if sku not in sess.stock_full:
            return None
        if U.still_wants(text):
            sess.stock_full.discard(sku)
            return None
        return self._ask(sess, "intent_confirm", "stock_full_check", {**self._names(sess, sku), "qty": qty},
                         moves + ["resolve_contradiction"],
                         data={"kind": "stock_full", "sku": sku, "qty": qty, "action": action, "source": source,
                               "text": text})

    def _on_intent_confirm(self, sess: Session, text: str, moves: list[str]) -> Reply | None:
        """The answer to an intent question (E58): after a refusal, or for a SKU called fully stocked.

        Args:
            sess: The call; ``sess.pending`` is the ``intent_confirm`` question.
            text: The retailer's answer.
            moves: Moves taken so far this turn.

        Returns:
            After a refusal: the order taken (from this answer if it names a product, else from the earlier words),
            or a polite close on a no. For a fully stocked SKU: the line at the confirmed or newly stated quantity, or
            "no problem" and the next question on a no. None when the answer is about another product; a repeat of
            the question otherwise.
        """
        p = sess.pending
        assert p is not None
        d = p.data
        q = parse_quantity(text)
        named = self._has_order_line(sess, text)
        declined = (U.is_negative(text) and not U.is_affirmative(text)) or U.is_refusal(text)
        moves = moves + ["resolve_contradiction"]
        if d["kind"] == "refusal":
            if declined and not named:
                sess.pending = None
                return self._end(sess, sess.outcome or "NOT_INTERESTED", "closing", moves + ["back_off", "close"])
            if U.is_affirmative(text) or named or q.value is not None or U.asks_for_this_call(text):
                sess.pending = None
                # The retailer changed their mind: the call is an order call again, still with no suggestions (C-8).
                sess.outcome = "COMPLAINT_LOGGED" if sess.complaint_logged else None
                sess.phase = "ORDER_CAPTURE"
                if named or U.wants_repeat_all(text):
                    return self._phase_rules(sess, text, moves) or self._order_line(sess, text, moves=moves)
                if q.value is not None and d.get("sku"):
                    return self._order_line(sess, text, sku=d["sku"], moves=moves)
                if U.wants_repeat_all(d["text"]) and not self._has_order_line(sess, d["text"]):
                    return self._propose_repeat_all(sess, moves)
                return self._order_line(sess, d["text"], moves=moves)
            return self._clarify_again(sess, "intent", moves)
        sku = d["sku"]
        other = resolve_sku(self.repo, text, sess.retailer_id)
        if other.status == "RESOLVED" and other.sku != sku:
            sess.pending = None
            return None
        if declined and q.value is None:
            sess.pending = None
            nxt = self._ask(sess, "more", "anything_else", {}, moves) if sess.cart.lines \
                else self._ask(sess, "order", "ask_order", {}, moves)
            return Reply(f"{self._say(sess, 'decline_ack')} {nxt.text}", sess.phase, sess.language,
                         nxt.moves + ["back_off"])
        if q.value is not None and q.value != d["qty"]:
            sess.pending = None
            sess.stock_full.discard(sku)
            return self._apply(sess, sku, q.value, d["action"], d["source"], text, moves)
        if U.is_affirmative(text) or U.still_wants(text) or q.value == d["qty"]:
            sess.pending = None
            sess.stock_full.discard(sku)
            return self._apply(sess, sku, d["qty"], d["action"], d["source"], d["text"], moves)
        return self._clarify_again(sess, "intent", moves)

    # ================================================================== helpers
    def _ask(self, sess: Session, kind: str, key: str, values: dict[str, Any], moves: list[str],
             data: dict[str, Any] | None = None, events: list[dict[str, Any]] | None = None,
             then_key: str | None = None) -> Reply:
        """Say a template and remember the question so the next turn can answer it.

        Args:
            sess: The call.
            kind: Pending-question kind that ``_on_pending`` dispatches on (identity, quantity, offer, readback ...).
            key: Template key of the line to say.
            values: Template values computed by code.
            moves: Moves for this turn.
            data: Facts the answer handler needs (SKU, candidates, quantities ...).
            events: Tool-style events for logs and the console.
            then_key: A follow-up question said after ``key``; it becomes the re-prompt instead of ``key``.

        Returns:
            The reply; ``sess.pending`` holds the question so it can be re-asked, also in a new language.
        """
        sess.pending = Pending(kind, data or {}, then_key or key, {} if then_key else values)
        if kind == "offer" and data and data.get("sku") and data.get("qty"):
            sess.proposed[data["sku"]] = data["qty"]  # "12 box" after this is read as these pieces (CS07)
        text = self._say(sess, key, **values)
        if then_key:
            text = f"{text} {self._say(sess, then_key)}"
        return Reply(text, sess.phase, sess.language, moves, events or [])

    def _reprompt(self, sess: Session, moves: list[str], prefix: str | None = None,
                  prefix_values: dict[str, Any] | None = None) -> Reply:
        """Say an optional prefix line, then repeat the pending question (in the current language).

        Args:
            sess: The call.
            moves: Moves for this turn.
            prefix: Template key of a line said first (e.g. ``robot_answer``, ``price_answer``), or None.
            prefix_values: Values for the prefix template.

        Returns:
            The prefix and the re-rendered pending question (the full read-back when that is pending). While taking
            the order with no question pending, "anything else?" (or "what should I send today?" before the first
            line) is asked, so a turn answered by a rule never leaves the retailer without a prompt.
        """
        parts = [self._say(sess, prefix, **(prefix_values or {}))] if prefix else []
        if sess.pending is None and sess.phase in ("ORDER_CAPTURE", "REPLENISH", "CROSS_SELL"):
            sess.pending = Pending("more", prompt_key="anything_else") if sess.cart.lines \
                else Pending("order", prompt_key="ask_order")
        p = sess.pending
        if p and p.prompt_key == "readback_raw":
            return self._read_back(sess, moves) if not parts else \
                Reply(f"{parts[0]} {self._read_back(sess, moves).text}", sess.phase, sess.language, moves)
        if p and p.prompt_key:
            try:
                values = dict(p.prompt_values)
                sku = p.data.get("sku") if isinstance(p.data, dict) else None
                if sku and "unit" in values:
                    # The unit word was rendered in the language of the first asking; after a switch ("Let's talk
                    # in English") it is re-rendered, so "11 पीस" becomes "11 pieces".
                    values["unit"] = unit_word(sess.language, self.repo.product(sku).selling_unit)
                line = self._say(sess, p.prompt_key, **values)
                if parts and p.prompt_key in ("purpose", "purpose_generic") and "!" in line[:20]:
                    # The purpose line opens with "Thank you!" for the identity answer; repeated after another answer
                    # ("who is this?", "what's the margin?") that opening is out of place, so it is dropped.
                    line = line.split("!", 1)[1].strip()
                parts.append(line)
            except KeyError:
                pass
        return Reply(" ".join(parts), sess.phase, sess.language, moves)

    def _unclear(self, sess: Session, blocked: str | None = None) -> Reply:
        """The understanding ladder (E53, CS18): an apology plus the open question again, then escalate.

        Decision: repeat the pending question after a short apology ("sorry, the line was unclear. Is this {shop}?"),
        over a bare "please repeat", because the retailer may not remember what was asked, and the question already
        tells them what kind of answer is needed.

        Args:
            sess: The call.
            blocked: Name of the output rail that blocked an LLM reply, logged as a move (None otherwise).

        Returns:
            The apology and the re-asked question; at the configured unclear-turn limit, a ``low_understanding``
            escalation and a polite close.
        """
        sess.unclear_streak += 1
        if sess.unclear_streak >= self.s.understanding.max_unclear_streak:
            self._escalate(sess, "low_understanding", "normal", ["Three unclear turns in a row."])
            return self._end(sess, "ESCALATED", "low_understanding", ["escalate"])
        moves = ["ask_repeat"] + ([f"rail_blocked:{blocked}"] if blocked else [])
        p = sess.pending
        if p is None and sess.phase not in ("ORDER_CAPTURE", "REPLENISH", "CROSS_SELL"):
            return Reply(self._say(sess, "repeat" if sess.unclear_streak == 1 else "repeat_2"), sess.phase,
                         sess.language, moves)
        head = self._say(sess, "repeat_short" if sess.unclear_streak == 1 else "repeat_short_2")
        if p is not None and p.kind == "identity":
            question = self._say(sess, "identity_retry", shop=self.repo.retailer(sess.retailer_id).retailer_name)
        elif p is not None and p.kind == "readback":
            question = self._say(sess, "readback_repeat", total=p.data.get("total", ""))
        elif p is not None and p.kind == "purpose" and has_template(sess.language, "purpose_retry"):
            question = self._say(sess, "purpose_retry")
        else:
            question = self._reprompt(sess, []).text
        return Reply(f"{head} {question}".strip(), sess.phase, sess.language, moves)

    def _clarify_again(self, sess: Session, slot: str, moves: list[str]) -> Reply:
        """A clarification that failed again: re-ask once, then settle it without looping (2 failures per slot).

        At the limit: a callback time is booked at the default; an item that cannot be understood while other lines
        are already in the order is skipped (a person follows it up) and the call goes on; otherwise the call is
        escalated as ``low_understanding`` and closed politely.

        Args:
            sess: The call.
            slot: The slot being clarified (quantity, sku, measure, complaint_sku, complaint_qty, intent ...).
            moves: Moves taken so far this turn.

        Returns:
            The re-asked question, the skip line and "anything else?", or the escalation and close.
        """
        n = sess.clarify_counts.get(slot, 0) + 1
        sess.clarify_counts[slot] = n
        if n >= self.s.understanding.max_clarifications_per_slot:
            if sess.cart.lines and slot in ("quantity", "sku", "measure", "intent", "repeat_all"):
                # Decision: skip the one unclear item over ending the call, because the lines already agreed are
                # worth keeping; the item goes to a person as a low-urgency follow-up.
                self._escalate(sess, "low_understanding", "low", [f"Two failed clarifications on {slot}; item "
                                                                  "skipped and the order continued."])
                sess.clarify_counts[slot] = 0
                ask = self._ask(sess, "more", "anything_else", {}, moves + ["back_off"])
                return Reply(f"{self._say(sess, 'skip_item')} {ask.text}", ask.phase, ask.language, ask.moves)
            self._escalate(sess, "low_understanding", "normal", [f"Two failed clarifications on {slot}."])
            return self._end(sess, "ESCALATED", "low_understanding", moves + ["escalate"])
        return self._reprompt(sess, moves + ["clarify"])

    def _end(self, sess: Session, outcome: str, key: str, moves: list[str],
             values: dict[str, Any] | None = None) -> Reply:
        """Close the call with an outcome.

        Args:
            sess: The call.
            outcome: The call outcome (ORDER_PLACED, NO_ORDER, DNC, WRONG_PARTY, ESCALATED, CALLBACK_SCHEDULED ...).
            key: Template key of the final line; a line that is not itself a closing gets the closing line appended.
            moves: Moves for this turn.
            values: Template values for ``key``.

        Returns:
            The final reply (``end=True``); ``handle`` then writes the call log and the channel hangs up.
        """
        sess.outcome, sess.phase, sess.pending, sess.ended = outcome, "CLOSE", None, True
        text = self._say(sess, key, **(values or {}))
        if key not in ("closing", "dnc_ack", "wrong_party", "callback_booked", "confirmed", "low_understanding",
                       "silence_end", "confirm_later", "callback_default", "abuse_close", "abuse_handoff",
                       "order_dropped"):
            text = f"{text} {self._say(sess, 'closing')}"
        return Reply(text, "CLOSE", sess.language, moves, end=True)

    def _escalate(self, sess: Session, reason: str, urgency: str, summary: list[str],
                  callback_owner: str | None = None, complaint_ref: int | None = None) -> int:
        """Create the escalation packet from the call state (E60); never from free LLM text.

        Args:
            sess: The call.
            reason: Escalation reason (human_requested, complaint, abuse, low_understanding, system_failure ...).
            urgency: ``high``, ``normal`` or ``low``; sets ``due_at`` from ``escalation.sla_hours``.
            summary: Facts for the person who handles it, written by code (phase and cart appended; at most 5 lines).
            callback_owner: ``human`` to also book a callback owned by a person.
            complaint_ref: Record ID of a linked complaint ticket.

        Returns:
            The stored escalation's record ID.
        """
        now = self.clock()
        cart = ", ".join(f"{k} x{ln.quantity}" for k, ln in sess.cart.lines.items()) or "empty"
        packet = Escalation(escalation_id=f"esc-{uuid.uuid4().hex[:8]}", call_id=sess.call_id,
                            retailer_id=sess.retailer_id, created_at=now.isoformat(), language=sess.language,
                            reason=reason, urgency=urgency,
                            summary=(summary + [f"Phase {sess.phase}; cart {cart} (status {sess.cart.status})."])[:5],
                            last_turns=sess.turns[-6:], complaint_ref=complaint_ref,
                            due_at=escalation_due_at(now, urgency, self.s.escalation.get("sla_hours", {})))
        if callback_owner:
            due = (now + timedelta(hours=self.s.escalation.get("sla_hours", {}).get(urgency, 24))).isoformat()
            packet.callback_task_ref = self._record("CallbackTask", sess, CallbackTask(
                retailer_id=sess.retailer_id, call_id=sess.call_id, due_at=due, reason=reason,
                requested_text="", owner="human"))
        return self._record("Escalation", sess, packet)

    def _order_reviews(self, sess: Session, order: dict[str, Any]) -> None:
        """Post-confirmation review item (low urgency) for an order above the order-total limit (D19).

        Args:
            sess: The call.
            order: The confirmed order record (its ``review_flags`` decide).
        """
        if "order_total_above_limit" in order.get("review_flags", []):
            self._escalate(sess, "review_flag", "low", [f"Confirmed order {order['order_id']} is above the order "
                                                        f"limit (Rs {order['order_value_inr']})."])

    def _offer_outcome(self, sess: Session, sku: str, kind: str, outcome: str) -> None:
        """Record an offer's outcome for the KPI panel.

        Args:
            sess: The call.
            sku: The offered SKU.
            kind: The offer kind (purpose, stock_limit, alternative, replenishment, cross_sell, upsell).
            outcome: ``accepted`` or ``declined``.
        """
        # The opening "purpose" offer is the most overdue SKU from the retailer's own history: a repeat order, so its
        # answer belongs with the replenishment offers (it was counted as an upsell before, which hid every accepted
        # repeat order from the suggestion funnel).
        k = {"stock_limit": "alternative", "alternative": "alternative", "replenishment": "replenishment",
             "purpose": "replenishment", "cross_sell": "cross_sell"}.get(kind, "upsell")
        self._record("RecommendationEvent", sess, RecommendationEvent(
            retailer_id=sess.retailer_id, call_id=sess.call_id, sku_id=sku, kind=k, reason_code=kind,
            outcome=outcome))

    def _record(self, kind: str, sess: Session, model: Any) -> int:
        """Store a validated record for this call.

        Args:
            kind: Record type (CallbackTask, Escalation, ComplaintTicket ...).
            sess: The call (its retailer and call IDs are indexed with the record).
            model: The Pydantic record (validated when it was built).

        Returns:
            The stored record's ID.
        """
        return self.repo.add_record(kind, model.model_dump(), retailer_id=sess.retailer_id, call_id=sess.call_id)

    def _log(self, sess: Session, role: str, text: str, moves: list[str]) -> None:
        """Append a turn to the transcript.

        Args:
            sess: The call.
            role: ``agent`` or ``retailer``.
            text: What was said.
            moves: The agent's moves this turn (empty for retailer turns).
        """
        sess.turns.append({"role": role, "text": text, "phase": sess.phase, "language": sess.language,
                           "moves": moves, "at": self.clock().isoformat()})

    def _finish(self, sess: Session) -> None:
        """Write the call log and release stock holds.

        An open cart with lines is kept as an ``OrderDraft`` (NOT_PLACED) and never reaches the OMS.

        Args:
            sess: The call that just ended.
        """
        if sess.cart.status == "OPEN" and sess.cart.lines:
            self.repo.add_record("OrderDraft", sess.cart.draft("NOT_PLACED"), retailer_id=sess.retailer_id,
                                 call_id=sess.call_id)
        self.repo.release_holds(sess.call_id)
        lang0 = sess.turns[0]["language"] if sess.turns else sess.language
        log = CallLog(call_id=sess.call_id, retailer_id=sess.retailer_id, channel=sess.channel,
                      language_start=lang0, language_end=sess.language, outcome=sess.outcome or "NO_ORDER",
                      started_at=sess.started_at, ended_at=self.clock().isoformat(), turns=sess.turns,
                      audit_flags=sess.audit_flags, review_flags=list(sess.cart.review_flags))
        brief = self.call_brief(sess)
        # The advisory pre-call brief is kept with the call log for review (the model has no field for it yet).
        self.repo.add_record("CallLog", {**log.model_dump(), "brief": brief.as_dict() if brief else None},
                             retailer_id=sess.retailer_id, call_id=sess.call_id)

    def _say(self, sess: Session, key: str, lang: str | None = None, **values: Any) -> str:
        """Render a template in the call's language with the active voice's name and grammatical gender.

        Decision: every spoken line goes through this one helper instead of calling ``say`` directly, so a voice
        switch (Sanchita/Aditya) can never leave a feminine verb in a male voice's line, or the reverse.

        Args:
            sess: The call (language, agent name and gender).
            key: Template key.
            lang: Language override (defaults to the call's current language).
            **values: Values computed by code.

        Returns:
            The spoken line.
        """
        lang = lang or sess.language
        typed = (sess.text_channel and key in VOICE_ONLY_KEYS) or (sess.channel == "text_msg"
                                                                   and key in CALL_WORDING_KEYS)
        if typed and (has_template(lang, f"{key}_text") or not has_template(lang, key)):
            # Decision: typed channels get their own wording for lines about hearing or the line ("type it again"),
            # over the voice line, because "the line is unclear" makes no sense in a chat.
            key = f"{key}_text"
        return say(lang, key, gender=sess.gender, agent=sess.agent_name, **values)

    def _names(self, sess: Session, sku: str) -> dict[str, Any]:
        """Template values for a SKU: full name and unit word in the current language.

        Args:
            sess: The call (its language).
            sku: The SKU.

        Returns:
            ``{"name": display name, "unit": selling-unit word}``.
        """
        p = self.repo.product(sku)
        return {"name": p.display_name, "unit": unit_word(sess.language, p.selling_unit)}

    def _last_qty(self, sess: Session, sku: str) -> int | None:
        """The retailer's last-order quantity for a SKU (None if never bought).

        Args:
            sess: The call.
            sku: The SKU.

        Returns:
            The quantity of the retailer's most recent order of that SKU, or None.
        """
        h = next((h for h in self.repo.history(sess.retailer_id) if h.sku_id == sku), None)
        return h.last_qty if h else None

    def _last_price(self, sess: Session) -> int | str:
        """Billing price of the product in focus, for the discount refusal.

        Args:
            sess: The call.

        Returns:
            The billing price in rupees, or "-" when no product is in focus.
        """
        return self.repo.product(sess.context_sku).billing_price_inr if sess.context_sku else "-"

    def _window_start(self, sess: Session) -> Any:
        """The retailer's preferred window start (default time for "kal" with no hour).

        Args:
            sess: The call.

        Returns:
            The start of the retailer's preferred calling window as a ``datetime.time``.
        """
        return self._window(sess)[0]

    def _window(self, sess: Session) -> tuple[time, time]:
        """The retailer's preferred calling window as two times (for retries inside it, C-2).

        Args:
            sess: The call.

        Returns:
            (start, end) of the window.
        """
        a, b = self.repo.preference(sess.retailer_id).window_bounds
        return datetime.strptime(a, "%H:%M").time(), datetime.strptime(b, "%H:%M").time()

    def _join_options(self, sess: Session, opts: list[str]) -> str:
        """Join 2-3 options with the language's "or".

        Args:
            sess: The call (its language).
            opts: Spoken option names.

        Returns:
            The options joined for speech ("A या B", "A or B", and the phrasebook's "or" in the other languages).
        """
        word = {"hi-IN": " या ", "ta-IN": " அல்லது ", "en-IN": " or "}.get(sess.language)
        if word is None:
            word = f" {OR_WORDS[sess.language].strip()} " if sess.language in OR_WORDS else " / "
        return word.join(opts)

    def _resolve_when(self, sess: Session, text: str) -> CallbackTime:
        """Resolve the retailer's callback words, keeping the hour they asked for (any hour: docs/adr/0024).

        Decision: a retailer-requested time is kept as said, even before 09:00 or after 21:00 (flagged
        ``outside_hours``), over moving it into calling hours and asking again, because the retailer chose the hour
        and an AI agent can call then; times the agent picks itself (default slot, retries) stay inside the hours.

        Args:
            sess: The call (its preferred window start is the default time of day).
            text: The retailer's words.

        Returns:
            The resolved time (``when`` None when no time was given).
        """
        return resolve_callback_time(text, self.clock(), self.s.calling_hours, self._window_start(sess),
                                     keep_requested_hour=True)

    def _spoken_when(self, sess: Session, when: datetime) -> str:
        """Speak a callback time relative to the demo clock ("kal shaam 6 baje", "tomorrow at 6 PM").

        Args:
            sess: The call (Hindi and Tamil have their own phrasing; other languages use the English form).
            when: The resolved callback time.

        Returns:
            The time phrase for the confirmation line.
        """
        days = (when.date() - self.clock().date()).days
        native = time_phrase(sess.language, days, when.hour, when.minute, when.strftime("%-d %B"))
        if native is not None:
            return native  # the phrasebook languages have their own day and part-of-day words
        h12 = when.hour % 12 or 12
        mins = f":{when.minute:02d}" if when.minute else ""
        if sess.language == "hi-IN":
            day = {0: "आज", 1: "कल", 2: "परसों"}.get(days, when.strftime("%-d %B"))
            part = "रात" if when.hour < 4 else "सुबह" if when.hour < 12 else "दोपहर" if when.hour < 16 \
                else "शाम" if when.hour < 20 else "रात"
            return f"{day} {part} {h12}{mins} बजे"
        if sess.language == "ta-IN":
            day = {0: "இன்று", 1: "நாளை"}.get(days, when.strftime("%-d %B"))
            return f"{day} {h12}{mins} மணிக்கு"
        day = {0: "today", 1: "tomorrow"}.get(days, when.strftime("on %-d %B"))
        return f"{day} at {h12}{mins} {'AM' if when.hour < 12 else 'PM'}"

    @staticmethod
    def _other_intent(text: str) -> bool:
        """True when a turn carries an intent the phase rules handle (so a number in it is not a quantity).

        Args:
            text: The retailer's words.

        Returns:
            Whether a discount, credit, competitor, complaint, busy, refusal, price, stock-statement,
            order-summary, other-shop, delivery, repeat-the-last-order, callback, cancel or total rule matches.
        """
        return (U.wants_discount(text) or U.wants_credit(text) or U.mentions_competitor(text) or U.is_complaint(text)
                or U.is_busy(text) or U.is_refusal(text) or U.asks_price(text) or U.stock_statement(text) is not None
                or U.wants_order_summary(text) or U.mentions_other_shop(text) or U.asks_delivery(text)
                or U.wants_repeat_all(text) or U.mentions_call(text) or U.wants_cancel_order(text)
                or U.asks_total(text))

    @staticmethod
    def _only_language_request(text: str) -> bool:
        """True when the utterance is just a language request (no product or quantity).

        Args:
            text: The retailer's words (already known to contain an explicit language request).

        Returns:
            Whether the turn has no quantity and at most eight words.
        """
        return parse_quantity(text).value is None and len(text.split()) <= 8
