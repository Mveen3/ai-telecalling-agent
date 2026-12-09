"""The dialogue engine: one brain for the text simulator, the browser voice call and tests (decision D02).

Per retailer turn, in order:
1. language policy (D14): explicit request or a full sentence in another language switches;
2. global interrupts, decided by code (D23): do-not-call, abuse, request for a person, "are you a robot?";
3. the pending question, if the agent asked one (identity, quantity, which SKU, a re-confirmation, an offer,
   the read-back, a callback time, a complaint quantity);
4. phase rules: complaint, busy, refusal, discount, competitor, stated stock, price, "bas", and the
   deterministic order-line fast path (resolver + quantity parser + cart);
5. only then the LLM, for open-ended turns, under output rails; on failure a scripted safe reply.

Decision: rules first, LLM last. The common, high-stakes turns (order lines, confirmations, opt-outs) are
handled by tested code with zero LLM latency; the LLM adds coverage for what rules do not catch. Every
state-changing reply is a template filled with numbers from code. The engine is plain Python with no
framework imports, so the Pipecat processor and the text simulator wrap the same object.
REQ: FR-02, FR-03, FR-07, FR-09, FR-10, FC-04, FC-08, FC-12, CS01-CS19, S1-S6.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from telecaller.config import Settings
from telecaller.data.repository import SQLiteRepository
from telecaller.dialogue import understanding as U
from telecaller.dialogue.language import LanguagePolicy, LocalLanguageDetector
from telecaller.dialogue.rails import check_reply
from telecaller.dialogue.templates import LANGUAGE_CODES, has_template, say, unit_word
from telecaller.domain import recommender
from telecaller.domain.callback_time import resolve_callback_time
from telecaller.domain.catalog import _measure_volumes as _measures
from telecaller.domain.catalog import _pack, clarification_options, resolve_sku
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
    complaint_logged: bool = False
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
            repo: Repository.
            settings: Settings.
            llm: LLM chain for open-ended turns (None = rules only, e.g. offline tests).
            clock: Demo clock (defaults to the configured demo time).
        """
        self.repo, self.s, self.llm = repo, settings, llm
        self.clock = clock or (lambda: settings.demo_clock)
        self.detector = LocalLanguageDetector()

    # ================================================================== call lifecycle
    def start(self, retailer_id: str, channel: str = "text_sim", voice: str | None = None,
              call_id: str | None = None) -> tuple[Session, Reply]:
        """Open a call: eligibility, then greeting, AI disclosure, recording notice and identity question.

        Args:
            retailer_id: Retailer to call (by ID only).
            channel: text_sim, voice_webrtc, voice_ws or pstn.
            voice: Voice preset id from ``tts.voices`` (None = the configured default); it sets the agent's name
                and the grammatical gender of its lines.
            call_id: An ID created before the call was answered (the console's ring flow), else a new one.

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
                       voice_id=voice_id, agent_name=preset.agent_name, gender=preset.gender)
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
        self._log(sess, "retailer", text, [])
        reply = self._handle(sess, text.strip(), language, confidence)
        if reply.text:
            self._log(sess, "agent", reply.text, reply.moves)
        if reply.end:
            self._finish(sess)
        return reply

    # ================================================================== the turn pipeline
    def _handle(self, sess: Session, text: str, language: str | None, confidence: float | None) -> Reply:
        """Run the five stages described in the module docstring."""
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
        """Answer the agent's outstanding question; None when the turn is about something else."""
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
            if self._has_order_line(sess, text):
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
            sess.pending = None
            return self._ask(sess, "continue_order", "continue_order", {}, moves)
        return None

    # ================================================================== phase rules
    def _phase_rules(self, sess: Session, text: str, moves: list[str]) -> Reply | None:
        """Deterministic handling of the common intents after identity verification."""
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
        if U.wants_discount(text):
            sess.discount_requests += 1
            if sess.discount_requests >= 2:
                self._escalate(sess, "repeated_commercial_request", "normal",
                               ["Retailer repeated a discount/credit request after one refusal."])
            price = self._last_price(sess)
            key = "discount_refuse" if price != "-" else "discount_refuse_generic"
            return self._reprompt(sess, moves + ["handle_objection"], prefix=key, prefix_values={"price": price})
        level = U.stock_statement(text)
        if level is not None and not parse_quantity(text).value:
            res = resolve_sku(self.repo, text, sess.retailer_id, sess.context_sku)
            if res.sku:
                self._record("RetailerStockNote", sess, RetailerStockNote(
                    retailer_id=sess.retailer_id, call_id=sess.call_id, sku_id=res.sku, level=level, utterance=text))
                if level == "enough":
                    return self._ask(sess, "callback_offer", "stock_noted", {}, moves + ["acknowledge"],
                                     data={"reason": "stocked up"}, then_key="callback_offer")
        if U.asks_price(text):
            res = resolve_sku(self.repo, text, sess.retailer_id, sess.context_sku)
            if res.sku:
                p = self.repo.product(res.sku)
                return self._reprompt(sess, moves + ["answer_question"], prefix="price_answer",
                                      prefix_values={"name": p.display_name, "mrp": p.mrp_inr,
                                                     "price": p.billing_price_inr, "margin": p.margin_inr})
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
        """True when the words name a catalogue product (resolved, ambiguous or a measure)."""
        return resolve_sku(self.repo, text, sess.retailer_id).status in ("RESOLVED", "AMBIGUOUS", "MEASURE")

    def _mentions_other_sku(self, sess: Session, text: str, sku: str) -> bool:
        """True when the turn names a different product than the one being asked about."""
        res = resolve_sku(self.repo, text, sess.retailer_id)
        return res.status == "RESOLVED" and res.sku != sku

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
            res = resolve_sku(self.repo, text, sess.retailer_id, sess.context_sku)
            in_cart = [k for k in res.candidates if k in sess.cart.lines]
            if res.status == "AMBIGUOUS" and len(in_cart) == 1:
                # A family name while correcting refers to the one matching line already in the order.
                return self._order_line(sess, text, sku=in_cart[0], moves=moves + ["resolved_by_cart"], source=source)
            if res.status == "AMBIGUOUS":
                opts = clarification_options(self.repo, res)
                return self._ask(sess, "choose_sku", "clarify_sku", {"options": self._join_options(sess, opts)},
                                 moves + ["clarify"], data={"candidates": list(res.candidates[:3]), "qty_text": text})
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
                    return self._apply(sess, sku, last, "set", source, text, moves)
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
        return self._apply(sess, sku, q.value, q.action_hint or "set", source, text, moves)

    def _apply(self, sess: Session, sku: str, qty: int, action: str, source: str, text: str,
               moves: list[str]) -> Reply:
        """Apply one cart change and say the outcome (stock limit, sanity re-confirmation or confirmation)."""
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
        """Implicit confirmation of a captured line, then "anything else?"."""
        sess.unclear_streak = 0
        key = "line_changed" if changed else "line_added"
        line = self._say(sess, key, **self._names(sess, sku), qty=qty)
        sess.pending = Pending("more", prompt_key="anything_else")
        text = f"{line} {self._say(sess, 'anything_else')}"
        return Reply(text, sess.phase, sess.language, moves + ["acknowledge"],
                     [{"tool": "update_order_line", "sku_id": sku, "qty": qty}])

    def _out_of_stock(self, sess: Session, sku: str, text: str, moves: list[str]) -> Reply:
        """Out of stock (S2, CS03): never in the cart (I8); offer one close alternative or a callback."""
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

        Decision: not routed to the LLM, because a free-text answer about a hair serum or an edible oil could
        make an efficacy or health claim that no rail can verify; the data holds names, packs and prices only,
        so the agent says those and hands the rest to a sales representative (unanswerable_query).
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
        """Answer to an offer (alternative, stock-limited quantity, repeat suggestion, cross-sell)."""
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
                # Decision: a declined closing suggestion goes straight to the read-back, over chaining a second
                # suggestion (the earlier replenishment -> cross-sell chain), because both are offered only after
                # the retailer said "bas": a second pitch after a "no" reads as pushy (the offline judge flagged it
                # in 3 of 10 sample calls). Accept "no" the first time.
                nxt = self._read_back(sess, moves)
            else:
                nxt = self._ask(sess, "more", "anything_else", {}, moves)
            return Reply(f"{ack} {nxt.text}", sess.phase, sess.language, nxt.moves + ["back_off"], nxt.events, nxt.end)
        return None

    def _continue_after_offer(self, sess: Session, reply: Reply, kind: str) -> Reply:
        """After an accepted repeat suggestion or cross-sell, move on instead of asking "anything else?"."""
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
        if sess.done_offer_made:
            return self._read_back(sess, moves)
        sess.done_offer_made = True
        # Decision: cross-sell first, replenishment only as the fallback, over the earlier "one repeat suggestion,
        # then one cross-sell" chain, because the retailer has just said they are done: one suggestion is the most a
        # sales rep should add, and the cross-sell is the ranked, history-backed one (its tier 1 is a due SKU from
        # another category), while the top due SKU of today's categories was usually the purpose line's SKU already.
        return self._offer_cross_sell(sess, moves) or self._offer_replenishment(sess, moves) \
            or self._read_back(sess, moves)

    def _today(self, sess: Session) -> tuple[set[str], set[str]]:
        """Brands and categories in today's cart."""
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
            if c["sku"] in sess.cart.lines or c["sku"] in sess.offered or c["suggested"] <= 0:
                continue
            if c["sku"] == sess.purpose_sku:
                # Decision: skip the purpose line's SKU here, over re-pitching it, because the "recommend" template
                # says almost the same sentence as the purpose line ("... may be running low, last time N, D days
                # ago"); the retailer heard it once and chose not to order it.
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
        """One cross-sell per call (a second only if the first was accepted), never after a refusal."""
        if sess.cross_sell_offers >= 1 + sess.cross_sell_accepted or sess.cross_sell_offers >= 2:
            return None
        if not sess.cart.lines and sess.phase not in ("ORDER_CAPTURE", "CROSS_SELL"):
            return None
        sess.phase = "CROSS_SELL"
        brands, cats = self._today(sess)
        cands = recommender.cross_sell_candidates(self.repo, sess.retailer_id, self.s.business, brands, cats,
                                                  exclude=set(sess.cart.lines) | sess.offered, call_id=sess.call_id)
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
        """The versioned read-back: every line with full name and quantity, then the total (I6)."""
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
        sess.pending = Pending("readback", {"version": r.data["version"]}, "readback_raw", {"text": text})
        return Reply(text, sess.phase, lang, moves + ["read_back"],
                     [{"tool": "get_order_summary", "version": r.data["version"], "total": r.data["total_inr"]}])

    def _on_readback(self, sess: Session, text: str, moves: list[str]) -> Reply | None:
        """A clear yes in its own turn confirms; a yes with a change is a change, then a new read-back (CS17, E57)."""
        p = sess.pending
        assert p is not None
        if U.has_change_words(text) or self._has_order_line(sess, text) or parse_quantity(text).value is not None:
            sess.pending = None
            sess.phase = "ORDER_CAPTURE"
            res = resolve_sku(self.repo, text, sess.retailer_id, sess.context_sku)
            if res.sku and any(w in text.lower() for w in ("hata", "remove", "हटा", "nikal", "cancel")):
                sess.cart.apply(res.sku, 0, "remove")
                return self._read_back(sess, moves + ["acknowledge"])
            reply = self._order_line(sess, text, moves=moves) if res.status != "NOT_FOUND" else None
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
        """Accept the first "no" (CS09); offer one callback, never re-pitch (S6)."""
        # A call whose main event was a logged complaint keeps that outcome (end_call enum: COMPLAINT_LOGGED).
        sess.outcome = "COMPLAINT_LOGGED" if sess.complaint_logged else "NOT_INTERESTED"
        sess.phase = "NOT_INTERESTED"
        if sess.callback_offered:
            return self._end(sess, sess.outcome, "closing", moves + ["close"])
        sess.callback_offered = True
        return self._ask(sess, "callback_offer", "callback_offer", {}, moves + ["back_off", "schedule_callback"],
                         data={"reason": "declined today"})

    def _book_callback(self, sess: Session, text: str, when: Any, reason: str, moves: list[str]) -> Reply:
        """Create the callback task from the resolved time and close (CS02, S6, E38)."""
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
        """Complaint about a previous order (S3, CS06): resolve the SKU first, then quote the record."""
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
        """Quote the last order of that SKU (get_last_order) and ask what arrived."""
        h = next(h for h in self.repo.history(sess.retailer_id) if h.sku_id == sku)
        names = self._names(sess, sku)
        date = h.order_date.strftime("%-d %B")
        return self._ask(sess, "complaint_qty", "complaint_ack", {**names, "date": date, "qty": h.last_qty},
                         moves + ["handle_complaint"],
                         data={"sku": sku, "order_ref": h.transaction_id, "expected": h.last_qty},
                         events=[{"tool": "get_last_order", "sku_id": sku, "transaction_id": h.transaction_id}])

    def _log_complaint(self, sess: Session, data: dict[str, Any], reported: int, text: str,
                       moves: list[str]) -> Reply:
        """ComplaintTicket + Escalation (high if nothing arrived), then offer to continue the order."""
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
        """Identity confirmed: record consent, then state the personalised purpose (history now allowed)."""
        sess.phase = "PURPOSE"
        self._record("ConsentRecord", sess, ConsentRecord(retailer_id=sess.retailer_id, call_id=sess.call_id,
                                                           purpose="recording_and_order_call", granted=True,
                                                           language=sess.language,
                                                           created_at=self.clock().isoformat()))
        if self._has_order_line(sess, text):
            sess.phase = "ORDER_CAPTURE"
            return self._order_line(sess, text, moves=moves)
        top = recommender.replenishment_candidates(self.repo, sess.retailer_id, self.s.business, sess.call_id)
        if top and has_template(sess.language, "purpose"):
            c = top[0]
            sess.purpose_sku = c["sku"]  # never re-pitched with the same sentence (see _offer_replenishment)
            return self._ask(sess, "purpose", "purpose", {**self._names(sess, c["sku"]), "last": c["last"],
                                                          "days": c["days_since"]}, moves + ["acknowledge"])
        key = "purpose_generic" if has_template(sess.language, "purpose_generic") else "ask_order"
        return self._ask(sess, "purpose", key, {}, moves + ["acknowledge"])

    def _llm_turn(self, sess: Session, text: str, moves: list[str]) -> Reply:
        """Open-ended turn: ask the LLM, map tool calls to engine actions, check the reply with the rails."""
        if self.llm is None:
            return self._unclear(sess)
        from telecaller.dialogue.prompts import TOOLS, system_prompt
        history = [{"role": "assistant" if t["role"] == "agent" else "user", "content": t["text"]}
                   for t in sess.turns[-8:]]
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
        """Numbers and brands an LLM reply may mention (grounding and SKU-mention rails)."""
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
        """Brands the retailer named this turn."""
        res = resolve_sku(self.repo, text)
        return {res.brand} if res.brand else set()

    # ================================================================== helpers
    def _ask(self, sess: Session, kind: str, key: str, values: dict[str, Any], moves: list[str],
             data: dict[str, Any] | None = None, events: list[dict[str, Any]] | None = None,
             then_key: str | None = None) -> Reply:
        """Say a template and remember the question so the next turn can answer it."""
        sess.pending = Pending(kind, data or {}, then_key or key, {} if then_key else values)
        text = self._say(sess, key, **values)
        if then_key:
            text = f"{text} {self._say(sess, then_key)}"
        return Reply(text, sess.phase, sess.language, moves, events or [])

    def _reprompt(self, sess: Session, moves: list[str], prefix: str | None = None,
                  prefix_values: dict[str, Any] | None = None) -> Reply:
        """Say an optional prefix line, then repeat the pending question (in the current language)."""
        parts = [self._say(sess, prefix, **(prefix_values or {}))] if prefix else []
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
        """The understanding ladder (E53, CS18): repeat requests, then escalate low_understanding."""
        sess.unclear_streak += 1
        if sess.unclear_streak >= self.s.understanding.max_unclear_streak:
            self._escalate(sess, "low_understanding", "normal", ["Three unclear turns in a row."])
            return self._end(sess, "ESCALATED", "low_understanding", ["escalate"])
        key = "repeat" if sess.unclear_streak == 1 else "repeat_2"
        moves = ["ask_repeat"] + ([f"rail_blocked:{blocked}"] if blocked else [])
        return Reply(self._say(sess, key), sess.phase, sess.language, moves)

    def _clarify_again(self, sess: Session, slot: str, moves: list[str]) -> Reply:
        """A clarification that failed again: re-ask once, then escalate (2 failures per slot)."""
        n = sess.clarify_counts.get(slot, 0) + 1
        sess.clarify_counts[slot] = n
        if n >= self.s.understanding.max_clarifications_per_slot:
            self._escalate(sess, "low_understanding", "normal", [f"Two failed clarifications on {slot}."])
            return self._end(sess, "ESCALATED", "low_understanding", moves + ["escalate"])
        return self._reprompt(sess, moves + ["clarify"])

    def _end(self, sess: Session, outcome: str, key: str, moves: list[str],
             values: dict[str, Any] | None = None) -> Reply:
        """Close the call with an outcome."""
        sess.outcome, sess.phase, sess.pending, sess.ended = outcome, "CLOSE", None, True
        text = self._say(sess, key, **(values or {}))
        if key not in ("closing", "dnc_ack", "wrong_party", "callback_booked", "confirmed", "low_understanding"):
            text = f"{text} {self._say(sess, 'closing')}"
        return Reply(text, "CLOSE", sess.language, moves, end=True)

    def _escalate(self, sess: Session, reason: str, urgency: str, summary: list[str],
                  callback_owner: str | None = None, complaint_ref: int | None = None) -> int:
        """Create the escalation packet from the call state (E60); never from free LLM text."""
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
        """Post-confirmation review items (low urgency): big orders, late-resolved lines (BUSINESS_LOGIC.md 8)."""
        if "order_total_above_limit" in order.get("review_flags", []):
            self._escalate(sess, "review_flag", "low", [f"Confirmed order {order['order_id']} is above the order "
                                                        f"limit (Rs {order['order_value_inr']})."])

    def _offer_outcome(self, sess: Session, sku: str, kind: str, outcome: str) -> None:
        """Record an offer's outcome for KPIs."""
        k = {"stock_limit": "alternative", "alternative": "alternative", "replenishment": "replenishment",
             "cross_sell": "cross_sell"}.get(kind, "upsell")
        self._record("RecommendationEvent", sess, RecommendationEvent(
            retailer_id=sess.retailer_id, call_id=sess.call_id, sku_id=sku, kind=k, reason_code=kind,
            outcome=outcome))

    def _record(self, kind: str, sess: Session, model: Any) -> int:
        """Validate and store a record."""
        return self.repo.add_record(kind, model.model_dump(), retailer_id=sess.retailer_id, call_id=sess.call_id)

    def _log(self, sess: Session, role: str, text: str, moves: list[str]) -> None:
        """Append a turn to the transcript."""
        sess.turns.append({"role": role, "text": text, "phase": sess.phase, "language": sess.language,
                           "moves": moves, "at": self.clock().isoformat()})

    def _finish(self, sess: Session) -> None:
        """Write the call log and release stock holds."""
        if sess.cart.status == "OPEN" and sess.cart.lines:
            self.repo.add_record("OrderDraft", sess.cart.draft("NOT_PLACED"), retailer_id=sess.retailer_id,
                                 call_id=sess.call_id)
        self.repo.release_holds(sess.call_id)
        lang0 = sess.turns[0]["language"] if sess.turns else sess.language
        self._record("CallLog", sess, CallLog(call_id=sess.call_id, retailer_id=sess.retailer_id, channel=sess.channel,
                                              language_start=lang0, language_end=sess.language,
                                              outcome=sess.outcome or "NO_ORDER", started_at=sess.started_at,
                                              ended_at=self.clock().isoformat(), turns=sess.turns))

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
        """Template values for a SKU: full name and unit word in the current language."""
        p = self.repo.product(sku)
        return {"name": p.display_name, "unit": unit_word(sess.language, p.selling_unit)}

    def _last_qty(self, sess: Session, sku: str) -> int | None:
        """The retailer's last-order quantity for a SKU (None if never bought)."""
        h = next((h for h in self.repo.history(sess.retailer_id) if h.sku_id == sku), None)
        return h.last_qty if h else None

    def _last_price(self, sess: Session) -> int | str:
        """Billing price of the product in focus, for the discount refusal."""
        return self.repo.product(sess.context_sku).billing_price_inr if sess.context_sku else "-"

    def _window_start(self, sess: Session) -> Any:
        """The retailer's preferred window start (default time for "kal" with no hour)."""
        from datetime import time as _t
        a, _ = self.repo.preference(sess.retailer_id).window_bounds
        h, m = (int(x) for x in a.split(":"))
        return _t(h, m)

    def _join_options(self, sess: Session, opts: list[str]) -> str:
        """Join 2-3 options with the language's "or"."""
        word = {"hi-IN": " या ", "ta-IN": " அல்லது ", "en-IN": " or "}.get(sess.language, " / ")
        return word.join(opts)

    def _spoken_when(self, sess: Session, when: datetime) -> str:
        """Speak a callback time relative to the demo clock ("kal shaam 6 baje", "tomorrow at 6 PM")."""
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
        """True when a turn carries an intent the phase rules handle (so a number in it is not a quantity)."""
        return (U.wants_discount(text) or U.mentions_competitor(text) or U.is_complaint(text) or U.is_busy(text)
                or U.is_refusal(text) or U.asks_price(text) or U.stock_statement(text) is not None)

    @staticmethod
    def _only_language_request(text: str) -> bool:
        """True when the utterance is just a language request (no product or quantity)."""
        return parse_quantity(text).value is None and len(text.split()) <= 8
