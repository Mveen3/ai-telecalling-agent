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
from telecaller.dialogue.language import LanguagePolicy, LocalLanguageDetector
from telecaller.dialogue.rails import check_reply
from telecaller.dialogue.templates import LANGUAGE_CODES, has_template, say, unit_word
from telecaller.domain import recommender
from telecaller.domain.callback_time import next_retry_time, resolve_callback_time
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
from telecaller.domain.quantity import is_same_as_last_time, is_vague_quantity, parse_quantity
from telecaller.providers.llm import LLMChain

# Separators between items in one turn: commas and the word "and" in romanised Hindi, English and the native scripts.
#: Callback reasons booked by the engine itself (not asked for by the retailer); their next call offers to resume.
RETRY_REASONS = ("call_dropped", "no_response")
#: Lines proposed for "same as last time for everything" (E12).
#: Decision: the three most-due SKUs at their last quantities, over all ten bought SKUs, because a spoken proposal of
#: more than three lines is hard to follow on a call, and the retailer can still add any other product.
REPEAT_ALL_MAX_LINES = 3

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
    # True once the retailer has signalled "done" and the single closing suggestion (or the read-back) was given.
    done_offer_made: bool = False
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

    @property
    def language(self) -> str:
        """Current language code."""
        return self.policy.current


class DialogueEngine:
    """Runs calls: ``start`` opens one, ``handle`` processes each retailer turn."""

    def __init__(self, repo: SQLiteRepository, settings: Settings, llm: LLMChain | None = None,
                 clock: Callable[[], datetime] | None = None) -> None:
        """Wire the engine.

        Args:
            repo: Data repository (catalogue, history, stock, holds and records).
            settings: Validated settings (business thresholds, understanding limits, voices).
            llm: LLM chain for open-ended turns (None = rules only, e.g. offline tests).
            clock: Demo clock (defaults to the configured demo time).
        """
        self.repo, self.s, self.llm = repo, settings, llm
        self.clock = clock or (lambda: settings.demo_clock)
        self.detector = LocalLanguageDetector()

    # ================================================================== call lifecycle
    def start(self, retailer_id: str, channel: str = "text_sim", voice: str | None = None,
              call_id: str | None = None, audit_flags: list[str] | None = None) -> tuple[Session, Reply]:
        """Open a call: eligibility, then greeting, AI disclosure, recording notice, opt-out line and identity question.

        Args:
            retailer_id: Retailer to call (by ID only).
            channel: text_sim, voice_webrtc, voice_ws or pstn.
            voice: Voice preset id from ``tts.voices`` (None = the configured default); it sets the agent's name
                and the grammatical gender of its lines.
            call_id: An ID created before the call was answered (the console's ring flow), else a new one.
            audit_flags: Pre-call rules the operator overrode for this call (E03); stored on the call log.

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
        reply = self._ask(sess, "identity", "opening", {"shop": r.retailer_name, "city": r.city}, ["greet_disclose",
                                                                                                    "verify_identity"])
        self._log(sess, "agent", reply.text, reply.moves)
        return sess, reply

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
        self._log(sess, "retailer", text, [])
        reply = self._drain_queue(sess, self._handle(sess, text.strip(), language, confidence))
        if reply.text:
            self._log(sess, "agent", reply.text, reply.moves)
        if reply.end:
            self._finish(sess)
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
        detected, conf = (language, confidence or 0.0) if language else self.detector.detect(text)
        if sess.policy.update(text, detected, conf, explicit):
            sess.cart.language = sess.language
            moves.append("switch_language")
            if explicit and self._only_language_request(text):
                return self._reprompt(sess, ["switch_language"], prefix="language_switched")
        # ---- global interrupts (code-decided, every phase)
        if U.wants_do_not_call(text):
            self._record("DNCUpdate", sess, DNCUpdate(retailer_id=sess.retailer_id, call_id=sess.call_id,
                                                       reason="retailer asked", utterance=text,
                                                       created_at=self.clock().isoformat()))
            return self._end(sess, "DNC", "dnc_ack", moves + ["back_off"])
        if U.maybe_do_not_call(text) and not (sess.pending and sess.pending.kind == "dnc_confirm"):
            # C-1: "call nahi chahiye" may be an opt-out or only "not now"; one question settles it before any record.
            return self._ask(sess, "dnc_confirm", "dnc_confirm", {}, moves + ["clarify"],
                             data={"previous": sess.pending})
        if U.is_abusive(text):
            self._escalate(sess, "abuse", "high", ["Retailer was abusive; call closed politely."])
            return self._end(sess, "ESCALATED", "closing", moves + ["escalate", "close"])
        if U.wants_human(text) and sess.phase != "OPENING":
            self._escalate(sess, "human_requested", "normal", ["Retailer asked to speak to a person."],
                           callback_owner="human")
            sess.phase = "ORDER_CAPTURE"
            return self._ask(sess, "continue_order", "human_ack", {}, moves + ["escalate"])
        if U.asks_if_robot(text):
            return self._reprompt(sess, moves + ["answer_question"], prefix="robot_answer")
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
        if k == "identity":
            if U.is_affirmative(text):
                sess.pending = None
                return self._identity_verified(sess, text, moves)
            sess.identity_attempts += 1
            if U.is_negative(text) or sess.identity_attempts >= 2:
                return self._end(sess, "WRONG_PARTY", "wrong_party", moves + ["close"])
            r = self.repo.retailer(sess.retailer_id)
            return self._ask(sess, "identity", "identity_retry", {"shop": r.retailer_name}, moves + ["verify_identity"])
        if k in ("purpose", "continue_order"):
            if self._has_order_line(sess, text) or U.wants_repeat_all(text):
                sess.pending, sess.phase = None, "ORDER_CAPTURE"
                return None
            if U.is_busy(text):
                return None  # handled by the busy rule
            if U.is_refusal(text) or (U.is_negative(text) and not U.is_affirmative(text)):
                return self._refusal(sess, moves)
            if U.is_affirmative(text):
                sess.pending, sess.phase = None, "ORDER_CAPTURE"
                return self._ask(sess, "order", "ask_order", {}, moves + ["ask_quantity"])
            return None
        if k == "quantity":
            q = parse_quantity(text)
            if self._mentions_other_sku(sess, text, p.data["sku"]):
                sess.pending = None
                return None
            if q.value is not None or q.reason in ("MULTI_UNIT", "HOMOPHONE", "FRACTION") \
                    or is_same_as_last_time(text) or is_vague_quantity(text):
                sess.pending = None
                return self._order_line(sess, text, sku=p.data["sku"], moves=moves,
                                        source=p.data.get("source", "retailer"))
            if U.is_done(text) or U.is_refusal(text) or (U.is_negative(text) and not U.is_affirmative(text)):
                sess.pending = None  # the retailer does not want this one after all
                if sess.cart.lines:
                    return self._next_after_capture(sess, moves)
                return None
            return self._clarify_again(sess, "quantity", moves)
        if k == "more":
            # After "anything else?": a bare quantity changes the line just captured (S4: "10 nahi, 15 kar do"),
            # routed through _order_line so E56 (a new value without change words) is still asked first.
            q = parse_quantity(text)
            if self._has_order_line(sess, text) or self._other_intent(text):
                sess.pending = None
                return None
            if q.value is not None and sess.context_sku in sess.cart.lines:
                sess.pending = None
                return self._order_line(sess, text, sku=sess.context_sku, moves=moves)
            if U.is_done(text) or (U.is_negative(text) and not U.is_affirmative(text)):
                sess.pending = None
                return self._next_after_capture(sess, moves)
            if U.is_affirmative(text):
                return self._ask(sess, "order", "ask_order", {}, moves + ["ask_quantity"])
            return None
        if k == "choose_sku":
            cands = p.data["candidates"]
            idx = U.selection_index(text, len(cands))
            res = resolve_sku(self.repo, text, sess.retailer_id)
            chosen = cands[idx] if idx is not None else (res.sku if res.sku in cands else None)
            if chosen is None and res.status == "AMBIGUOUS":
                narrowed = [c for c in res.candidates if c in cands]
                chosen = narrowed[0] if len(narrowed) == 1 else None
            if chosen is None:
                return self._clarify_again(sess, "sku", moves)
            sess.pending = None
            qty_text = text if parse_quantity(text).value is not None else p.data.get("qty_text", "")
            return self._order_line(sess, qty_text, sku=chosen, moves=moves)
        if k == "measure":
            idx = U.selection_index(text, 2)
            if idx is not None or U.is_affirmative(text):
                sku = p.data["candidates"][idx or 0]
                qty = p.data["n_small"] if sku == p.data["small"] else p.data["n_big"]
                sess.pending = None
                return self._apply(sess, sku, qty, "set", "retailer", text, moves)
            res = resolve_sku(self.repo, text, sess.retailer_id)
            if res.sku:
                sess.pending = None
                return self._order_line(sess, text, sku=res.sku, moves=moves)
            return self._clarify_again(sess, "measure", moves)
        if k == "sanity":
            q = parse_quantity(text)
            sku = p.data["sku"]
            if q.value is not None and q.value != p.data["qty"]:
                sess.pending = None
                return self._apply(sess, sku, q.value, "set", "retailer", text, moves)
            if U.is_affirmative(text) or q.value == p.data["qty"]:
                sess.pending = None
                sess.cart.confirm_pending(sku)
                return self._line_ok(sess, sku, p.data["qty"], moves, changed=False)
            if U.is_negative(text):
                sess.cart.apply(sku, 0, "remove")
                return self._ask(sess, "quantity", "ask_quantity", self._names(sess, sku), moves + ["clarify"],
                                 data={"sku": sku})
            return self._clarify_again(sess, "quantity", moves)
        if k == "homophone":
            q = parse_quantity(text)
            if q.value in p.data["alternatives"] or (q.value is not None and not q.needs_clarification):
                sess.pending = None
                return self._apply(sess, p.data["sku"], q.value, "set", "retailer", text, moves)
            return self._clarify_again(sess, "quantity", moves)
        if k == "new_value":
            sku, new = p.data["sku"], p.data["new"]
            t = text.lower()
            if any(w in t for w in ("aur", "और", "more", "extra", "add", "inn")):
                sess.pending = None
                return self._apply(sess, sku, new, "add", "retailer", text, moves)
            if any(w in t for w in ("total", "kar do", "कर दो", "make it", "set", "replace", "badal")) \
                    or U.is_affirmative(text):
                sess.pending = None
                return self._apply(sess, sku, new, "set", "retailer", text, moves)
            return self._clarify_again(sess, "quantity", moves)
        if k == "offer":
            return self._on_offer(sess, text, moves)
        if k == "readback":
            return self._on_readback(sess, text, moves)
        if k in ("callback_time", "callback_offer"):
            if self._is_order_request(sess, text):
                # An order in reply to a callback offer ("nahi, Livon ke 6 bhej do") is an order, not a "no".
                if sess.refused and sess.phase == "NOT_INTERESTED":
                    return self._confirm_intent_after_refusal(sess, text, moves)
                sess.pending = None
                return None
            when = resolve_callback_time(text, self.clock(), self.s.calling_hours, self._window_start(sess))
            if when.when is not None:
                return self._book_callback(sess, text, when, p.data.get("reason", "retailer request"), moves)
            if k == "callback_offer" and (U.is_negative(text) or U.is_refusal(text)):
                return self._end(sess, sess.outcome or "NOT_INTERESTED", "closing", moves + ["close"])
            if U.is_affirmative(text):
                return self._ask(sess, "callback_time", "callback_ask_time", {}, moves + ["schedule_callback"],
                                 data=p.data)
            return None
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
            return self._complaint_for(sess, sku, moves)
        if k == "complaint_qty":
            q = parse_quantity(text)
            reported = q.value if q.value is not None else (0 if U.is_negative(text) else None)
            if reported is None:
                return self._clarify_again(sess, "complaint_qty", moves)
            sess.pending = None
            return self._log_complaint(sess, p.data, reported, text, moves)
        if k == "dnc_confirm":
            if U.is_affirmative(text):
                self._record("DNCUpdate", sess, DNCUpdate(retailer_id=sess.retailer_id, call_id=sess.call_id,
                                                           reason="confirmed opt-out", utterance=text,
                                                           created_at=self.clock().isoformat()))
                return self._end(sess, "DNC", "dnc_ack", moves + ["back_off"])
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
        if k == "intent_confirm":
            return self._on_intent_confirm(sess, text, moves)
        if k == "repeat_all":
            return self._on_repeat_all(sess, text, moves)
        if k == "resume":
            return self._on_resume(sess, text, moves)
        return None

    # ================================================================== phase rules
    def _phase_rules(self, sess: Session, text: str, moves: list[str]) -> Reply | None:
        """Deterministic handling of the common intents after identity verification.

        Rule order: complaint, busy, refusal, an order after a refusal (asked first: E58), competitor scheme,
        discount, "same as last time for everything" (E12), order-summary request, other shop, delivery question,
        price objection, stated stock, price question, product question, order line, "bas" (done), "aur kya hai?"
        (what else).

        Args:
            sess: The call.
            text: The retailer's words.
            moves: Moves taken so far this turn.

        Returns:
            The reply, or None when no rule applies (the turn then goes to the LLM).
        """
        if sess.phase == "OPENING":
            return None
        if U.is_complaint(text) and (U.refers_to_past_order(text) or not self._has_order_line(sess, text)):
            return self._complaint(sess, text, moves)
        if U.is_busy(text) and not self._has_order_line(sess, text):
            when = resolve_callback_time(text, self.clock(), self.s.calling_hours, self._window_start(sess))
            if when.when is not None:
                return self._book_callback(sess, text, when, "busy", moves)
            return self._ask(sess, "callback_time", "busy", {}, moves + ["schedule_callback"],
                             data={"reason": "busy"})
        if U.is_refusal(text) and not self._has_order_line(sess, text):
            return self._refusal(sess, moves)
        if U.mentions_competitor(text):
            self._record("MarketInsight", sess, MarketInsight(retailer_id=sess.retailer_id, call_id=sess.call_id,
                                                               kind="competitor", details=text))
            return self._reprompt(sess, moves + ["handle_objection"], prefix="insight_ack")
        if sess.refused and sess.phase == "NOT_INTERESTED" and self._is_order_request(sess, text):
            return self._confirm_intent_after_refusal(sess, text, moves)
        if U.wants_discount(text):
            sess.discount_requests += 1
            if sess.discount_requests >= 2:
                self._escalate(sess, "repeated_commercial_request", "normal",
                               ["Retailer repeated a discount/credit request after one refusal."])
            price = self._last_price(sess)
            key = "discount_refuse" if price != "-" else "discount_refuse_generic"
            return self._reprompt(sess, moves + ["handle_objection"], prefix=key, prefix_values={"price": price})
        if U.wants_repeat_all(text) and not self._has_order_line(sess, text):
            sess.phase = "ORDER_CAPTURE"
            return self._propose_repeat_all(sess, moves)
        if U.wants_order_summary(text):
            return self._order_summary(sess, moves)
        if U.mentions_other_shop(text):
            # Decision (E41): another outlet's order goes to a person, over adding it to this retailer's cart,
            # because the order JSON is bound to this Retailer_ID and its mapped distributor.
            self._escalate(sess, "other_shop", "normal", ["Retailer asked to order for another shop or branch."],
                           callback_owner="human")
            return self._ask(sess, "continue_order", "human_ack", {}, moves + ["escalate"])
        if U.asks_delivery(text) and parse_quantity(text).value is None:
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
        if level is not None and not parse_quantity(text).value:
            named = self._has_order_line(sess, text)
            # Decision: a bare "stock kam hai" refers to the product the agent just named (the purpose line or the
            # last line), over a repeat request, because that is the question the retailer is answering (E51).
            sku = resolve_sku(self.repo, text, sess.retailer_id, sess.context_sku).sku if named \
                else (sess.context_sku or sess.purpose_sku)
            if sku:
                self._record("RetailerStockNote", sess, RetailerStockNote(
                    retailer_id=sess.retailer_id, call_id=sess.call_id, sku_id=sku, level=level, utterance=text))
                if level == "enough":
                    sess.stock_full.add(sku)
                else:
                    sess.stock_full.discard(sku)
                if level == "enough":
                    return self._ask(sess, "callback_offer", "stock_noted", {}, moves + ["acknowledge"],
                                     data={"reason": "stocked up"}, then_key="callback_offer")
                if not named:
                    return self._note_then_ask(sess, sku, moves)
        if U.asks_price(text):
            sku = self._focus_sku(sess, text)
            if sku:
                return self._reprompt(sess, moves + ["answer_question"], prefix="price_answer",
                                      prefix_values=self._price_values(sku))
        if self._has_order_line(sess, text) and U.is_question(text) and parse_quantity(text).value is None:
            return self._product_question(sess, text, moves)
        if self._has_order_line(sess, text):
            sess.phase = "ORDER_CAPTURE" if sess.phase in ("PURPOSE", "IDENTITY_VERIFIED") else sess.phase
            return self._order_line(sess, text, moves=moves)
        if U.is_done(text) and sess.phase in ("ORDER_CAPTURE", "REPLENISH", "CROSS_SELL"):
            return self._next_after_capture(sess, moves)
        if U.asks_what_else(text):
            return self._offer_cross_sell(sess, moves) or self._read_back(sess, moves)
        return None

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
        res = resolve_sku(self.repo, text, sess.retailer_id, sess.context_sku)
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
            res = resolve_sku(self.repo, text, sess.retailer_id, sess.context_sku)
            in_cart = [k for k in res.candidates if k in sess.cart.lines]
            if res.status == "AMBIGUOUS" and len(in_cart) == 1:
                # A family name while correcting refers to the one matching line already in the order.
                return self._order_line(sess, text, sku=in_cart[0], moves=moves + ["resolved_by_cart"], source=source)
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
                return self._ask(sess, "quantity", "ask_unit", names, moves + ["clarify"], data={"sku": sku})
            if q.reason == "HOMOPHONE":
                a, b = (list(q.alternatives) + [q.alternatives[0]])[:2]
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
        if current is not None and q.action_hint is None and not q.self_repair and q.value != current:
            # E56: a new value with no change words is confirmed before anything changes.
            return self._ask(sess, "new_value", "new_value_check", {"old": current, "new": q.value},
                             moves + ["resolve_contradiction"], data={"sku": sku, "old": current, "new": q.value})
        action = q.action_hint or "set"
        return self._stock_full_check(sess, sku, q.value, action, source, text, moves) \
            or self._apply(sess, sku, q.value, action, source, text, moves)

    def _apply(self, sess: Session, sku: str, qty: int, action: str, source: str, text: str,
               moves: list[str]) -> Reply:
        """Apply one cart change and say the outcome (stock limit, sanity re-confirmation or confirmation).

        Args:
            sess: The call.
            sku: The resolved SKU.
            qty: Quantity in the SKU's selling unit.
            action: ``add``, ``set`` or ``remove``.
            source: retailer, recommendation or cross_sell (stored on the order line).
            text: The utterance behind the change (audit trail).
            moves: Moves taken so far this turn.

        Returns:
            The implicit confirmation; a stock-limited offer (I2, with a DemandGap record); a sanity re-confirmation
            (I5); the out-of-stock path; or a quantity question.
        """
        existed = sku in sess.cart.lines
        r = sess.cart.apply(sku, qty, action, source, text)
        names = self._names(sess, sku)
        if r.code == "OK":
            return self._line_ok(sess, sku, r.data["quantity"], moves, changed=existed)
        if r.code == "STOCK_LIMIT":
            self._record("DemandGap", sess, DemandGap(retailer_id=sess.retailer_id, call_id=sess.call_id, sku_id=sku,
                                                       requested_qty=r.data["requested"], reason="STOCK_LIMIT",
                                                       distributor_id=sess.cart.distributor_id))
            return self._ask(sess, "offer", "stock_limit", {**names, "available": r.data["available"]},
                             moves + ["offer_alternative"], data={"sku": sku, "qty": r.data["available"],
                                                                  "kind": "stock_limit", "source": source})
        if r.code == "SANITY_CONFIRM":
            usual = self._last_qty(sess, sku) or "-"
            return self._ask(sess, "sanity", "sanity_confirm", {**names, "qty": r.data["quantity"], "usual": usual},
                             moves + ["clarify"], data={"sku": sku, "qty": r.data["quantity"]})
        if r.code == "OUT_OF_STOCK":
            return self._out_of_stock(sess, sku, text, moves)
        return self._ask(sess, "quantity", "ask_quantity", names, moves + ["ask_quantity"], data={"sku": sku})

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
            # "yeh serum" refers to the product just discussed, or the one matching line in the cart.
            in_cart = [k for k in res.candidates if k in sess.cart.lines]
            sku = sess.context_sku if sess.context_sku in res.candidates else \
                (in_cart[0] if len(in_cart) == 1 else res.candidates[0])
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
        """Answer to an offer (alternative, stock-limited quantity, repeat suggestion, cross-sell).

        Args:
            sess: The call; ``sess.pending`` is the ``offer``.
            text: The retailer's words.
            moves: Moves taken so far this turn.

        Returns:
            The captured line (after a yes or a number); the decline acknowledgement plus the next step (after a
            no); or None when the turn names another product or is not an answer.
        """
        p = sess.pending
        assert p is not None
        sku, kind, source = p.data["sku"], p.data["kind"], p.data.get("source", "recommendation")
        q = parse_quantity(text)
        other = resolve_sku(self.repo, text, sess.retailer_id, sku)
        if other.status == "RESOLVED" and other.sku != sku and other.sku not in (None,):
            sess.pending = None
            return None  # the retailer moved on to another product
        accepted = U.is_affirmative(text) or (q.value is not None and not U.is_negative(text))
        if accepted:
            sess.pending = None
            if kind in ("cross_sell", "upsell"):
                sess.cross_sell_accepted += 1
            self._offer_outcome(sess, sku, kind, "accepted")
            qty = q.value if q.value is not None else p.data.get("qty")
            if qty is None:
                return self._ask(sess, "quantity", "ask_quantity", self._names(sess, sku), moves + ["ask_quantity"],
                                 data={"sku": sku, "source": source})
            reply = self._apply(sess, sku, qty, "set", source, text, moves)
            if kind in ("replenishment", "cross_sell") and reply.text and sess.pending and sess.pending.kind == "more":
                return self._continue_after_offer(sess, reply, kind)
            return reply
        if U.is_negative(text) or U.is_refusal(text):
            sess.pending = None
            self._offer_outcome(sess, sku, kind, "declined")
            ack = self._say(sess, "decline_ack")
            if kind in ("replenishment", "cross_sell"):
                # Decision: a declined closing suggestion goes straight to the read-back, over a second suggestion,
                # because both come only after the retailer said "bas" and a second pitch after a "no" is pushy.
                nxt = self._read_back(sess, moves)
            else:
                nxt = self._ask(sess, "more", "anything_else", {}, moves)
            return Reply(f"{ack} {nxt.text}", sess.phase, sess.language, nxt.moves + ["back_off"], nxt.events, nxt.end)
        return None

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
        if sess.phase == "REPLENISH" or not sess.cart.lines:
            return None
        sess.phase = "REPLENISH"
        brands, cats = self._today(sess)
        for c in recommender.replenishment_candidates(self.repo, sess.retailer_id, self.s.business, sess.call_id):
            p = self.repo.product(c["sku"])
            if c["sku"] in sess.cart.lines or c["sku"] in sess.offered or c["sku"] in sess.stock_full \
                    or c["suggested"] <= 0:
                continue
            if c["sku"] == sess.purpose_sku:
                # Decision: never re-pitch the purpose line's SKU, because the "recommend" line repeats the purpose
                # sentence ("may be running low, last time N") that the retailer already heard and passed on.
                continue
            if p.brand not in brands and p.category not in cats:
                continue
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
        sess.phase = "CROSS_SELL"
        brands, cats = self._today(sess)
        cands = recommender.cross_sell_candidates(self.repo, sess.retailer_id, self.s.business, brands, cats,
                                                  exclude=set(sess.cart.lines) | sess.offered | sess.stock_full,
                                                  call_id=sess.call_id)
        if not cands:
            return None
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
            return self._ask(sess, "sanity", "sanity_confirm", {**self._names(sess, sku),
                                                                "qty": sess.cart.lines[sku].quantity,
                                                                "usual": self._last_qty(sess, sku) or "-"},
                             moves + ["clarify"], data={"sku": sku, "qty": sess.cart.lines[sku].quantity})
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
        """A clear yes in its own turn confirms; a yes with a change is a change, then a new read-back (CS17, E57).

        Args:
            sess: The call; ``sess.pending`` is the ``readback`` with its version.
            text: The retailer's answer.
            moves: Moves taken so far this turn.

        Returns:
            The confirmation and close (order placed: I6, D17); the changed line plus a new read-back; a "what
            should change?" question; or None when the turn does not answer the read-back.
        """
        p = sess.pending
        assert p is not None
        if U.has_change_words(text) or self._has_order_line(sess, text) or parse_quantity(text).value is not None:
            sess.pending = None
            sess.phase = "ORDER_CAPTURE"
            res = resolve_sku(self.repo, text, sess.retailer_id, sess.context_sku)
            # A removal ("Saffola hata do") is handled inside _order_line; queued items of a multi-item change are
            # taken before the new read-back, so the read-back always covers the whole change.
            reply = self._order_line(sess, text, moves=moves) if res.status != "NOT_FOUND" else None
            if reply is not None:
                reply = self._drain_queue(sess, reply)
            if reply is not None and sess.pending and sess.pending.kind == "more":
                rb = self._read_back(sess, reply.moves)
                line = reply.text.rsplit(self._say(sess, "anything_else"), 1)[0].strip()
                return Reply(f"{line} {rb.text}", sess.phase, sess.language, rb.moves, reply.events + rb.events)
            return reply or self._ask(sess, "more", "what_to_change", {}, moves + ["clarify"])
        if U.is_affirmative(text):
            r = sess.cart.confirm(p.data["version"], text, len(sess.turns), self.clock())
            if r.code == "OK":
                sess.pending = None
                order = r.data["order"]
                self._order_reviews(sess, order)
                rep = self._end(sess, "ORDER_PLACED", "confirmed", moves + ["confirm"])
                rep.events.append({"tool": "confirm_order", "order_id": order["order_id"],
                                   "created": r.data["created"], "total": order["order_value_inr"]})
                return rep
            return self._read_back(sess, moves)
        if U.is_negative(text):
            sess.pending = None
            sess.phase = "ORDER_CAPTURE"
            return self._ask(sess, "more", "what_to_change", {}, moves + ["clarify"])
        return None

    # ================================================================== callbacks, refusals, complaints
    def _refusal(self, sess: Session, moves: list[str]) -> Reply:
        """Accept the first "no" (CS09); offer one callback, never re-pitch (S6).

        Args:
            sess: The call.
            moves: Moves taken so far this turn.

        Returns:
            A single callback offer, or the closing line when a callback was already offered in this call.
        """
        # A call whose main event was a logged complaint keeps that outcome (end_call enum: COMPLAINT_LOGGED).
        sess.outcome = "COMPLAINT_LOGGED" if sess.complaint_logged else "NOT_INTERESTED"
        sess.phase, sess.refused = "NOT_INTERESTED", True
        if sess.callback_offered:
            return self._end(sess, sess.outcome, "closing", moves + ["close"])
        sess.callback_offered = True
        return self._ask(sess, "callback_offer", "callback_offer", {}, moves + ["back_off", "schedule_callback"],
                         data={"reason": "declined today"})

    def _book_callback(self, sess: Session, text: str, when: Any, reason: str, moves: list[str]) -> Reply:
        """Create the callback task from the resolved time and close (CS02, S6, E38).

        Args:
            sess: The call.
            text: The retailer's words for the time (stored as ``requested_text``).
            when: The resolved time (``resolve_callback_time`` result with ``when`` and ``adjusted``).
            reason: Why the callback is booked (busy, declined today, back in stock ...).
            moves: Moves taken so far this turn.

        Returns:
            The booking confirmation and close; when the time had to move into calling hours, the adjusted time
            is proposed and the call stays open for the retailer's answer.
        """
        task = CallbackTask(retailer_id=sess.retailer_id, call_id=sess.call_id, due_at=when.when.isoformat(),
                            reason=reason, requested_text=text, adjusted_into_hours=when.adjusted)
        self._record("CallbackTask", sess, task)
        key = "callback_adjusted" if when.adjusted else "callback_booked"
        spoken = self._spoken_when(sess, when.when)
        if when.adjusted:
            sess.pending = Pending("callback_time", {"reason": reason}, key, {"when": spoken})
            return Reply(self._say(sess, key, when=spoken), sess.phase, sess.language,
                         moves + ["schedule_callback"], [{"tool": "schedule_callback", "due_at": task.due_at}])
        outcome = "CALLBACK_SCHEDULED" if not sess.cart.lines else sess.outcome or "CALLBACK_SCHEDULED"
        rep = self._end(sess, outcome, key, moves + ["schedule_callback"], values={"when": spoken})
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
            return self._complaint_for(sess, res.sku, moves)
        cands = [k for k in res.candidates if k in bought] if res.status == "AMBIGUOUS" else []
        if not cands:
            heard = _measures(text)
            by_pack = [k for k in bought if heard and _pack(self.repo.product(k).pack_size) in heard]
            cands = sorted(by_pack, key=lambda k: bought[k].order_date, reverse=True)
        if not cands:
            # "200 ml" may match two recent transactions (D22): offer the most recent ones by date.
            cands = [h.sku_id for h in sorted(bought.values(), key=lambda h: h.order_date, reverse=True)[:2]]
        if len(cands) == 1:
            return self._complaint_for(sess, cands[0], moves)
        opts = [self.repo.product(k).display_name for k in cands[:3]]
        return self._ask(sess, "complaint_sku", "complaint_which_sku", {"options": self._join_options(sess, opts)},
                         moves + ["handle_complaint"], data={"candidates": cands[:3]})

    def _complaint_for(self, sess: Session, sku: str, moves: list[str]) -> Reply:
        """Quote the last order of that SKU (get_last_order) and ask what arrived.

        Args:
            sess: The call.
            sku: A SKU the retailer has bought.
            moves: Moves taken so far this turn.

        Returns:
            The acknowledgement with the last order's date and quantity, and a pending ``complaint_qty`` question
            that carries the transaction ID as ``order_ref``.
        """
        h = next(h for h in self.repo.history(sess.retailer_id) if h.sku_id == sku)
        names = self._names(sess, sku)
        date = h.order_date.strftime("%-d %B")
        return self._ask(sess, "complaint_qty", "complaint_ack", {**names, "date": date, "qty": h.last_qty},
                         moves + ["handle_complaint"],
                         data={"sku": sku, "order_ref": h.transaction_id, "expected": h.last_qty},
                         events=[{"tool": "get_last_order", "sku_id": sku, "transaction_id": h.transaction_id}])

    def _log_complaint(self, sess: Session, data: dict[str, Any], reported: int, text: str,
                       moves: list[str]) -> Reply:
        """ComplaintTicket + Escalation (high if nothing arrived), then offer to continue the order.

        Args:
            sess: The call.
            data: The pending question's data: ``sku``, ``order_ref`` (transaction ID) and ``expected`` quantity.
            reported: The quantity the retailer says arrived (0 = nothing).
            text: The retailer's words (stored as the description).
            moves: Moves taken so far this turn.

        Returns:
            The apology line with an offer to continue the order.
        """
        ticket = ComplaintTicket(retailer_id=sess.retailer_id, call_id=sess.call_id, type="wrong_quantity",
                                 sku_id=data["sku"], order_ref=data["order_ref"], expected_qty=data["expected"],
                                 reported_qty=reported, description=text,
                                 severity="high" if reported == 0 else "normal")
        tid = self._record("ComplaintTicket", sess, ticket)
        sess.complaint_logged = True
        p = self.repo.product(data["sku"])
        self._escalate(sess, "complaint", "high" if reported == 0 else "normal",
                       [f"Complaint on {data['order_ref']} ({p.display_name}): expected {data['expected']}, "
                        f"reported {reported}."], complaint_ref=tid)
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
            if name == "schedule_callback":
                when = resolve_callback_time(text, self.clock(), self.s.calling_hours, self._window_start(sess))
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
        nums |= set(__import__("re").findall(r"\d+", text))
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
                 if t.get("status", "OPEN") == "OPEN" and t.get("reason") in RETRY_REASONS and t.get("resume_call_id")]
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
            if t.get("status", "OPEN") == "OPEN" and t.get("reason") in RETRY_REASONS:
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
                parts.append(self._say(sess, p.prompt_key, **p.prompt_values))
            except KeyError:
                pass
        return Reply(" ".join(parts), sess.phase, sess.language, moves)

    def _unclear(self, sess: Session, blocked: str | None = None) -> Reply:
        """The understanding ladder (E53, CS18): repeat requests, then escalate low_understanding.

        Args:
            sess: The call.
            blocked: Name of the output rail that blocked an LLM reply, logged as a move (None otherwise).

        Returns:
            A repeat request with varied wording; at the configured unclear-turn limit, a ``low_understanding``
            escalation and a polite close.
        """
        sess.unclear_streak += 1
        if sess.unclear_streak >= self.s.understanding.max_unclear_streak:
            self._escalate(sess, "low_understanding", "normal", ["Three unclear turns in a row."])
            return self._end(sess, "ESCALATED", "low_understanding", ["escalate"])
        key = "repeat" if sess.unclear_streak == 1 else "repeat_2"
        moves = ["ask_repeat"] + ([f"rail_blocked:{blocked}"] if blocked else [])
        return Reply(self._say(sess, key), sess.phase, sess.language, moves)

    def _clarify_again(self, sess: Session, slot: str, moves: list[str]) -> Reply:
        """A clarification that failed again: re-ask once, then escalate (2 failures per slot).

        Args:
            sess: The call.
            slot: The slot being clarified (quantity, sku, measure, complaint_sku, complaint_qty).
            moves: Moves taken so far this turn.

        Returns:
            The re-asked question, or a ``low_understanding`` escalation and close at the per-slot limit.
        """
        n = sess.clarify_counts.get(slot, 0) + 1
        sess.clarify_counts[slot] = n
        if n >= self.s.understanding.max_clarifications_per_slot:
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
                       "silence_end"):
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
            kind: The offer kind (stock_limit, alternative, replenishment, cross_sell, upsell).
            outcome: ``accepted`` or ``declined``.
        """
        k = {"stock_limit": "alternative", "alternative": "alternative", "replenishment": "replenishment",
             "cross_sell": "cross_sell"}.get(kind, "upsell")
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
        self._record("CallLog", sess, CallLog(call_id=sess.call_id, retailer_id=sess.retailer_id, channel=sess.channel,
                                              language_start=lang0, language_end=sess.language,
                                              outcome=sess.outcome or "NO_ORDER", started_at=sess.started_at,
                                              ended_at=self.clock().isoformat(), turns=sess.turns,
                                              audit_flags=sess.audit_flags,
                                              review_flags=list(sess.cart.review_flags)))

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
        return say(lang or sess.language, key, gender=sess.gender, agent=sess.agent_name, **values)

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
            The options joined for speech ("A या B", "A or B"; " / " in other languages).
        """
        word = {"hi-IN": " या ", "ta-IN": " அல்லது ", "en-IN": " or "}.get(sess.language, " / ")
        return word.join(opts)

    def _spoken_when(self, sess: Session, when: datetime) -> str:
        """Speak a callback time relative to the demo clock ("kal shaam 6 baje", "tomorrow at 6 PM").

        Args:
            sess: The call (Hindi and Tamil have their own phrasing; other languages use the English form).
            when: The resolved callback time.

        Returns:
            The time phrase for the confirmation line.
        """
        days = (when.date() - self.clock().date()).days
        h12 = when.hour % 12 or 12
        mins = f":{when.minute:02d}" if when.minute else ""
        if sess.language == "hi-IN":
            day = {0: "आज", 1: "कल", 2: "परसों"}.get(days, when.strftime("%-d %B"))
            part = "सुबह" if when.hour < 12 else "दोपहर" if when.hour < 16 else "शाम" if when.hour < 20 else "रात"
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
            Whether a discount, competitor, complaint, busy, refusal, price, stock-statement, order-summary,
            other-shop, delivery or repeat-the-last-order rule matches.
        """
        return (U.wants_discount(text) or U.mentions_competitor(text) or U.is_complaint(text) or U.is_busy(text)
                or U.is_refusal(text) or U.asks_price(text) or U.stock_statement(text) is not None
                or U.wants_order_summary(text) or U.mentions_other_shop(text) or U.asks_delivery(text)
                or U.wants_repeat_all(text))

    @staticmethod
    def _only_language_request(text: str) -> bool:
        """True when the utterance is just a language request (no product or quantity).

        Args:
            text: The retailer's words (already known to contain an explicit language request).

        Returns:
            Whether the turn has no quantity and at most eight words.
        """
        return parse_quantity(text).value is None and len(text.split()) <= 8
