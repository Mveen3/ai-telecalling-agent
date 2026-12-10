"""The text message channel: threads of asynchronous messages between Marico's AI assistant and a retailer.

A thread is one conversation, driven by ONE dialogue-engine session (the same engine and the same rules as a call:
identity, order capture, read-back confirmation, do-not-call, complaints, escalation). Unlike a call, nobody waits
on the line: the agent sends a proactive message (outreach, or the console's "Send") and the retailer may answer
minutes or hours later; every retailer message gets the agent's reply at once, with the whole thread's context
(the engine session keeps the cart, the open question and the offers made).

What this module owns:
* ``MessagingService``: start a thread with the proactive first message, take a retailer's message and reply,
  list and read threads, close idle threads, run one outreach round;
* the thread life cycle: active until the engine session ends (order confirmed, refusal, opt-out, escalation) or
  the thread is idle longer than ``MessagingConfig.idle_limit_s``; a later message or outreach starts a new thread;
* the channel-level opt-out keyword (a bare "STOP"), which works in any phase and even without a live session;
* notifications for every new message (``notify("message", ...)``), the typing indicator and record changes, which
  the web layer turns into console events and phone frames.

Rules it must keep:
* never message a do-not-call retailer (sheet flag or a runtime ``DNCUpdate``): sending is refused (409), and a
  retailer who opted out cannot start a new automated conversation either;
* proactive messages only inside the permitted calling hours (demo clock), replies at any hour;
* turns of one retailer never run concurrently (one lock per retailer), and no engine call ever runs on the event
  loop (the web layer calls this service from worker threads);
* every message is persisted before it is announced (``messaging.store``).

Limit (documented in docs/design/MESSAGING.md): the engine session lives in memory. After a server restart the
thread list and the history come back from the database, and a reply to a thread that was still active starts a
fresh engine session (``opening=False``) in the same thread, so the cart and the open question of the old session
are not restored. The hosted demo runs one Cloud Run instance; several instances would need sessions in a shared store.

Decision: one engine session per thread, over a stateless "replay the history through the engine on every message",
because replaying would re-run the history's side effects (orders, callbacks, opt-outs) and its LLM turns.
Decision: the thread list is rebuilt from the stored messages, over an in-memory registry as the source of truth,
because the database survives restarts and a demo reset wipes it, so the list can never show stale threads.
REQ: MSG-01..MSG-09 (see docs/design/MESSAGING.md), FR-02, FR-07, FR-09, CS16, E02.
"""

from __future__ import annotations

import inspect
import logging
import re
import threading
import time
import typing
import uuid
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from telecaller.dialogue.snapshot import call_snapshot, cart_view
from telecaller.dialogue.templates import LANGUAGE_CODES, T, say
from telecaller.domain.outcomes import DNCUpdate, Order
from telecaller.domain.planner import precall_check
from telecaller.messaging.config import MessagingConfig
from telecaller.messaging.outreach import rank_candidates
from telecaller.messaging.store import MessageStore, StoredThread, message_view, parse_at, preview

if TYPE_CHECKING:
    from telecaller.config import Settings
    from telecaller.data.repository import SQLiteRepository
    from telecaller.dialogue.engine import DialogueEngine, Reply, Session

log = logging.getLogger("telecaller.messaging")

#: Channel name of text-message sessions (orders and call logs carry it).
TEXT_CHANNEL = "text_msg"
#: Channel used while the engine or the order schema does not know ``text_msg`` yet (same rules, older label).
FALLBACK_CHANNEL = "text_sim"
#: Messages a retailer phone receives at most in one feed (the oldest are left out of the response).
DEVICE_FEED_LIMIT = 200
#: The channel-level opt-out keywords: the whole message must be one of them (case and trailing "." or "!" ignored).
#: Decision: the channel honours a bare STOP itself, over leaving it to the dialogue rules alone, because STOP is the
#: opt-out convention of SMS and WhatsApp business messaging: it must work in any phase, after a restart (no live
#: session) and whatever the engine version; sentences ("please stop messaging me") still go to the engine's rules.
STOP_KEYWORD = re.compile(r"^\s*(stop|stop all|unsubscribe|opt[\s-]?out|स्टॉप)\s*[.!]*\s*$", re.IGNORECASE)

#: ``notify(kind, payload)``: kind is ``"message"`` (``{"thread", "message", "snapshot"}``), ``"typing"``
#: (``{"retailer_id", "thread_id", "on"}``), ``"thread"`` (``{"thread"}``: a status change without a message) or
#: ``"turn"`` (``{"call_id", "ended", "order"}``: the engine may have written records).
Notifier = Callable[[str, dict[str, Any]], None]


class MessagingError(Exception):
    """A refused messaging action; the routes map it to an HTTP status with ``{"reason": ...}``."""

    def __init__(self, status: int, reason: str, **extra: Any) -> None:
        """Create the error.

        Args:
            status: HTTP status (403, 404, 409, 422 or 429).
            reason: Machine-readable reason, e.g. ``"do_not_call"`` or ``"precall_warning"``.
            **extra: More detail for the client, e.g. ``warnings``.
        """
        super().__init__(reason)
        self.status, self.reason, self.extra = status, reason, extra


@dataclass
class LiveThread:
    """The in-memory side of a thread: its engine session and what the last turn returned."""

    thread_id: str
    retailer_id: str
    origin: str  # outreach | console | retailer
    started_at: str
    count: int = 0
    sess: Session | None = None
    last_reply: Reply | None = None
    # Monotonic time of the last message written (0 = none yet); a reset check only drops threads written before
    # the database read it compares with, so a thread created during a list request is never forgotten.
    written: float = 0.0


@dataclass
class TurnResult:
    """What one action produced: the thread after it and the new messages (oldest first)."""

    thread: dict[str, Any]
    messages: list[dict[str, Any]] = field(default_factory=list)
    created: bool = False


def wall_now() -> datetime:
    """The wall clock with its UTC offset (message times, idle limits and cooldowns use real elapsed time).

    Returns:
        An aware datetime.
    """
    return datetime.now().astimezone()


def order_channels() -> tuple[str, ...]:
    """The channel values the order schema accepts (``Order.channel``).

    Returns:
        The allowed values, e.g. ``("voice_ws", "voice_webrtc", "text_sim", "pstn", "text_msg")``.
    """
    return tuple(str(v) for v in typing.get_args(Order.model_fields["channel"].annotation))


def engine_capabilities(engine: DialogueEngine) -> tuple[bool, str]:
    """Whether the engine has the text-message opening, and the channel name to start sessions with.

    Decision: detect the engine's ``opening`` parameter and the order schema's channel values at run time, over a
    hard dependency, because the engine and the schema are owned elsewhere; with an older engine the channel still
    works (the first message is the call opening, which asks the identity question) and orders stay valid.

    Args:
        engine: The dialogue engine.

    Decision: native needs BOTH the ``opening`` parameter and ``text_msg`` in the order schema, over the parameter
    alone, because the engine honours ``opening=False`` only on ``text_msg``; a ``text_sim`` session would still ask
    the identity question, and an order on a channel the schema rejects could not be stored.

    Returns:
        ``(native, channel)``: ``(True, "text_msg")`` when ``engine.start`` accepts ``opening`` and the order schema
        accepts ``text_msg``, else ``(False, "text_sim")``.
    """
    try:
        params = inspect.signature(engine.start).parameters
    except (TypeError, ValueError):
        params = {}  # type: ignore[assignment]
    native = "opening" in params and TEXT_CHANNEL in order_channels()
    return native, (TEXT_CHANNEL if native else FALLBACK_CHANNEL)


def is_stop_keyword(text: str) -> bool:
    """True when the whole message is an opt-out keyword ("STOP", "unsubscribe", ...).

    Args:
        text: The retailer's message.

    Returns:
        Whether it is a bare opt-out keyword.
    """
    return bool(STOP_KEYWORD.match(text or ""))


class MessagingService:
    """Threads of text messages between the AI assistant and retailers (see the module docstring).

    Every public method is synchronous and thread-safe; the web layer runs them in worker threads.
    """

    def __init__(self, settings: Settings, repo: Callable[[], SQLiteRepository],
                 engine: Callable[[], DialogueEngine], *, config: MessagingConfig | None = None,
                 notify: Notifier | None = None, now: Callable[[], datetime] | None = None,
                 is_busy: Callable[[str], bool] | None = None) -> None:
        """Wire the service.

        Args:
            settings: Project settings (calling hours, business rules, voices).
            repo: Accessor for the shared repository (read at call time: the demo reset and tests swap it).
            engine: Accessor for the shared dialogue engine (``telecaller.api.console_api.ENGINE``).
            config: Channel limits (default: ``MessagingConfig.load(settings)``).
            notify: Receiver of new-message, typing, thread and record notifications (default: none).
            now: Wall clock (tests move it forward to simulate a reply hours later).
            is_busy: True when a retailer is on a live voice call right now (outreach skips them).
        """
        self.settings = settings
        self._repo, self._engine = repo, engine
        self.config = config or MessagingConfig.load(settings)
        self.store = MessageStore(repo)
        self.notify: Notifier = notify or (lambda _kind, _payload: None)
        self.now = now or wall_now
        self.is_busy = is_busy or (lambda _rid: False)
        self._live: OrderedDict[str, LiveThread] = OrderedDict()
        self._registry = threading.Lock()
        self._locks: dict[str, threading.RLock] = {}

    # ================================================================== public API
    def list_threads(self) -> list[dict[str, Any]]:
        """Every thread, newest activity first.

        Returns:
            Thread views (the API contract's Thread objects).
        """
        before = time.monotonic()
        stored = self.store.all_threads()
        self._prune({t.thread_id for t in stored}, before)
        return [self._stored_view(t) for t in reversed(stored)]

    def get_thread(self, thread_id: str) -> dict[str, Any] | None:
        """One thread with all its messages and the engine snapshot (phase, cart, last events, order).

        Args:
            thread_id: Thread ID.

        Returns:
            ``{"thread", "messages", "snapshot"}``, or None for an unknown thread.
        """
        stored = self.store.thread(thread_id)
        if stored is None:
            self._drop(thread_id)
            return None
        # The retailer lock makes the snapshot consistent (never read while a turn changes the cart).
        with self._lock(stored.retailer_id):
            live = self._get_live(thread_id)
            snapshot = self._snapshot(stored, live)
        return {"thread": self._stored_view(stored), "messages": [message_view(m) for m in stored.messages],
                "snapshot": snapshot}

    def device_feed(self, retailer_id: str) -> dict[str, Any]:
        """What a retailer's phone shows: the latest thread and the retailer's whole message history with Marico.

        Decision: the phone shows every thread as one continuous chat (with a divider per conversation), over only
        the latest thread, because that is how a messaging app looks to a shopkeeper; each message carries its
        ``thread_id``, so the page can draw the dividers.

        Args:
            retailer_id: The phone's retailer.

        Returns:
            ``{"thread": Thread | None, "messages": [Message] (oldest first, at most DEVICE_FEED_LIMIT),
            "do_not_call": bool}``.
        """
        before = time.monotonic()
        threads = self.store.retailer_threads(retailer_id)
        self._prune({t.thread_id for t in threads}, before, retailer_id=retailer_id)
        records = sorted((m for t in threads for m in t.messages), key=lambda m: m.get("_id", 0))
        return {"thread": self._stored_view(threads[-1]) if threads else None,
                "messages": [message_view(m) for m in records[-DEVICE_FEED_LIMIT:]],
                "do_not_call": self._repo().is_do_not_call(retailer_id)}

    def send(self, retailer_id: str, *, override: bool = False) -> TurnResult:
        """The console's "Send": start a thread with the proactive first message, or return the active thread.

        Rules: do-not-call is refused (409 ``do_not_call``); outside the permitted calling hours is refused (403
        ``outside_calling_hours``, a proactive message); a completed call within the planner's call gap
        (``recent_call``) or a thread in the outreach cooldown (``recent_message``) is a warning (409
        ``precall_warning`` with ``warnings``) unless ``override`` is set, which is then recorded on the engine
        session's call log as ``precall_override:<code>`` audit flags (E03).

        Decision: the retailer's preferred calling window is not checked for messages, over the call rules as they
        are, because a text does not interrupt the shop: the retailer reads it when free.

        Args:
            retailer_id: Retailer to message (by ID only).
            override: The operator confirmed the warnings ("Send anyway").

        Returns:
            The thread and its newest message (``created`` False when an active thread was returned).

        Raises:
            MessagingError: 404 unknown retailer, 409 do-not-call or warnings, 403 outside calling hours.
        """
        self._known(retailer_id)
        with self._lock(retailer_id):
            repo = self._repo()
            if repo.is_do_not_call(retailer_id):
                raise MessagingError(409, "do_not_call")
            active = self._active(retailer_id)
            if active is not None:
                stored, _live = active
                return TurnResult(self._stored_view(stored), [message_view(stored.last)], created=False)
            now = self._engine().clock()
            if not self._in_calling_hours(now):
                raise MessagingError(403, "outside_calling_hours")
            warnings = self._send_warnings(retailer_id, now)
            if warnings and not override:
                raise MessagingError(409, "precall_warning", warnings=warnings)
            flags = [f"precall_override:{w['code']}" for w in warnings]
            return self._start(retailer_id, "console", flags)

    def reply(self, retailer_id: str, text: str, *, via: str = "device") -> TurnResult:
        """Take one retailer message and answer it at once, in the retailer's active thread (or a new one).

        No active thread: a retailer-initiated thread starts (``origin="retailer"``, engine ``opening=False``).
        An active thread without a live session (after a restart): a fresh session continues the same thread.

        Args:
            retailer_id: The retailer who wrote.
            text: The message.
            via: ``"device"`` (the retailer's phone) or ``"console"`` (the console typing as the retailer).

        Returns:
            The thread after the turn, and the new messages: the retailer's, then the agent's reply.

        Raises:
            MessagingError: 404 unknown retailer, 409 do-not-call, 422 empty or too long.
        """
        text = self._clean(text)
        self._known(retailer_id)
        with self._lock(retailer_id):
            repo, engine = self._repo(), self._engine()
            if repo.is_do_not_call(retailer_id):
                raise MessagingError(409, "do_not_call")
            native, _channel = engine_capabilities(engine)
            stop = is_stop_keyword(text)
            active = self._active(retailer_id)
            created = active is None
            if active is None:
                live = LiveThread(self._new_id("thr"), retailer_id, "retailer", self._stamp())
            else:
                stored, found = active
                # No live state: the server restarted while the thread was active; continue it with a new session.
                live = found or LiveThread(stored.thread_id, retailer_id, stored.first.get("origin") or "retailer",
                                           stored.first.get("started_at") or stored.first.get("at") or self._stamp(),
                                           count=len(stored.messages))
            opening_reply: Reply | None = None
            channel_stop = stop and (live.sess is None or not native)
            if live.sess is None and not channel_stop:
                live.sess, opening, native = self._open(engine, retailer_id, opening=False)
                # With an older engine the session starts in the call opening; its identity question is the reply.
                opening_reply = None if native else opening
            self._register(live)
            messages = [self._write(live, "retailer", text, via=via)]
            self.notify("typing", {"retailer_id": retailer_id, "thread_id": live.thread_id, "on": True})
            try:
                if channel_stop:
                    agent_text, outcome = self._channel_opt_out(live, text), "DNC"
                else:
                    if opening_reply is not None:
                        live.last_reply, agent_text = opening_reply, opening_reply.text
                    else:
                        agent_text = self._turn(live, text)
                    outcome = None
                    if stop and not repo.is_do_not_call(retailer_id):
                        # Safety net: the keyword reached a session whose rules did not record the opt-out.
                        agent_text, outcome = self._channel_opt_out(live, text), "DNC"
                if agent_text:
                    messages.append(self._write(live, "agent", agent_text, via="engine", outcome=outcome,
                                                closed=channel_stop or outcome == "DNC" or None,
                                                user_text=text))
                self._announce_turn(live)
            finally:
                self.notify("typing", {"retailer_id": retailer_id, "thread_id": live.thread_id, "on": False})
            return TurnResult(self._live_view(live, messages[-1]), [message_view(m) for m in messages],
                              created=created)

    def reply_to_thread(self, thread_id: str, text: str) -> TurnResult:
        """The console types as the retailer of a thread (same path as the retailer's own message).

        When the thread is closed, the message starts a new thread, exactly as it would from the phone.

        Args:
            thread_id: Thread ID.
            text: The message.

        Returns:
            As :meth:`reply`.

        Raises:
            MessagingError: 404 unknown thread; otherwise as :meth:`reply`.
        """
        stored = self.store.thread(thread_id)
        if stored is None:
            raise MessagingError(404, "unknown_thread")
        return self.reply(stored.retailer_id, text, via="console")

    def outreach_round(self, limit: int | None = None) -> dict[str, Any]:
        """One proactive round: message the top retailers of the call plan who need restocking now.

        Order: the planner's priority (``domain.planner``: urgency, value, opportunity, relationship, recency, minus
        the share of due SKUs out of stock), merged over every calling window. A retailer is messaged only when not
        on the do-not-call list, at least one due SKU is in stock at its own distributor, no thread was active within
        the cooldown, no completed call within the planner's call gap, and not on a live call; at most ``limit``
        retailers per round. Idle threads are closed first. Outside the permitted calling hours nothing is sent.

        Args:
            limit: Most retailers to message (default ``config.outreach_max_per_round``).

        Returns:
            ``{"sent": [Thread], "skipped": [{"retailer_id", "reason"}], "planned_at", "blocked"?}``; ``blocked``
            is ``"outside_calling_hours"`` when the round sent nothing for that reason.
        """
        self.sweep_idle()
        repo, engine = self._repo(), self._engine()
        now = engine.clock()
        if not self._in_calling_hours(now):
            return {"sent": [], "skipped": [], "planned_at": now.isoformat(), "blocked": "outside_calling_hours"}
        limit = self.config.outreach_max_per_round if limit is None else max(0, limit)
        ranked, suppressed = rank_candidates(repo, self.settings, now)
        recent = self._recent_retailers()
        sent: list[dict[str, Any]] = []
        skipped: list[dict[str, Any]] = []
        for row in ranked:
            rid = row["retailer"]
            facts = row.get("facts", {})
            reason = None
            if repo.is_do_not_call(rid):
                reason = "do_not_call"
            elif rid in recent:
                reason = recent[rid]
            elif int(facts.get("due_skus", 0)) - int(facts.get("oos_due", 0)) <= 0:
                reason = "no_due_sku_in_stock"
            elif self._busy(rid):
                reason = "in_call"
            elif len(sent) >= limit:
                reason = "round_limit"
            if reason is None:
                try:
                    with self._lock(rid):
                        # Re-check under the lock: a retailer may have written or opted out since the plan was made.
                        if repo.is_do_not_call(rid):
                            raise MessagingError(409, "do_not_call")
                        if self._active(rid) is not None:
                            raise MessagingError(409, "active_thread")
                        sent.append(self._start(rid, "outreach", []).thread)
                    continue
                except MessagingError as exc:
                    reason = exc.reason
                except Exception:  # noqa: BLE001 - one failing retailer must not stop the round
                    log.exception("outreach to %s failed", rid)
                    reason = "error"
            skipped.append({"retailer_id": rid, "reason": reason})
        skipped += [{"retailer_id": s["retailer"], "reason": str(s["reason"]).lower()} for s in suppressed]
        log.info("outreach round at %s: %d sent, %d skipped", now.isoformat(), len(sent), len(skipped))
        return {"sent": sent, "skipped": skipped, "planned_at": now.isoformat()}

    def sweep_idle(self) -> int:
        """Close every live thread idle longer than the idle limit (writes its call log, keeps a draft cart).

        The closed session gets the outcome ``NO_RESPONSE`` (unless it already had one), its stock holds are released
        and an open cart is kept as a ``NOT_PLACED`` draft, never confirmed; no automatic retry is booked (the next
        outreach round decides). The thread's status is derived from its last message time, so it already shows as
        closed before the sweep runs; the sweep makes the engine's records match.

        Returns:
            How many threads were closed.
        """
        with self._registry:
            candidates = [t for t in self._live.values() if t.sess is not None and not t.sess.ended]
        closed = 0
        for live in candidates:
            with self._lock(live.retailer_id):
                sess = live.sess
                if sess is None or sess.ended:
                    continue
                stored = self.store.thread(live.thread_id)
                if stored is None:
                    self._drop(live.thread_id)
                    continue
                if not self._idle(stored.last):
                    continue
                sess.outcome = sess.outcome or "NO_RESPONSE"
                try:
                    self._engine().close_dropped(sess, retry=False)
                except Exception:  # noqa: BLE001 - one broken session must not stop the sweep
                    log.exception("could not close idle thread %s", live.thread_id)
                    continue
                closed += 1
                self._announce_turn(live)
                self.notify("thread", {"thread": self._stored_view(stored)})
        return closed

    # ================================================================== thread start and turns
    def _start(self, retailer_id: str, origin: str, audit_flags: list[str]) -> TurnResult:
        """Open a new thread with the proactive first message (caller holds the retailer lock).

        Args:
            retailer_id: Retailer.
            origin: ``outreach`` or ``console``.
            audit_flags: Pre-call warnings the operator overrode.

        Returns:
            The new thread and its first message.

        Raises:
            MessagingError: 409 do-not-call (the engine refuses too), 500-class errors propagate.
        """
        engine = self._engine()
        sess, reply, _native = self._open(engine, retailer_id, opening=True, audit_flags=audit_flags)
        if reply is None or not reply.text:
            raise MessagingError(500, "no_opening")
        live = self._register(LiveThread(self._new_id("thr"), retailer_id, origin, self._stamp(), sess=sess,
                                         last_reply=reply))
        msg = self._write(live, "agent", reply.text, via="engine")
        self._announce_turn(live)
        return TurnResult(self._live_view(live, msg), [message_view(msg)], created=True)

    def _open(self, engine: DialogueEngine, retailer_id: str, *, opening: bool,
              audit_flags: list[str] | None = None) -> tuple[Session, Reply | None, bool]:
        """Start an engine session for the text channel.

        Args:
            engine: The engine.
            retailer_id: Retailer.
            opening: True for a proactive first message; False when the retailer wrote first.
            audit_flags: Overridden pre-call warnings.

        Returns:
            ``(session, opening reply or None, native)``.

        Raises:
            MessagingError: 409 when the engine refuses a do-not-call retailer.
        """
        native, channel = engine_capabilities(engine)
        kwargs: dict[str, Any] = {"channel": channel}
        if audit_flags:
            kwargs["audit_flags"] = list(audit_flags)
        if native:
            kwargs["opening"] = opening
        try:
            sess, reply = engine.start(retailer_id, **kwargs)
        except PermissionError as exc:
            raise MessagingError(409, "do_not_call") from exc
        return sess, reply, native

    def _turn(self, live: LiveThread, text: str) -> str:
        """Run one engine turn for a retailer message.

        On an unexpected engine error the session is closed as a system failure (a person gets an escalation with a
        callback) and the retailer gets the apology line, so a message is never left unanswered.

        Args:
            live: The thread (with a live session).
            text: The message.

        Returns:
            The agent's reply text (may be empty).
        """
        assert live.sess is not None
        try:
            reply = self._engine().handle(live.sess, text)
        except Exception:  # noqa: BLE001 - see the docstring
            log.exception("engine turn failed in thread %s", live.thread_id)
            try:
                self._engine().close_failed(live.sess, "text_turn_error")
            except Exception:  # noqa: BLE001 - the apology must still go out
                log.exception("could not close thread %s after the failure", live.thread_id)
            live.last_reply = None
            return self._template(live, "system_failure")
        live.last_reply = reply
        return reply.text

    def _channel_opt_out(self, live: LiveThread, text: str) -> str:
        """Honour a bare STOP: record the opt-out, close the session, acknowledge (C-1, CS16, E02).

        Args:
            live: The thread (its session may be missing or already ended).
            text: The keyword message.

        Returns:
            The acknowledgement in the thread's language.
        """
        repo, engine = self._repo(), self._engine()
        sess = live.sess
        call_id = sess.call_id if sess is not None else live.thread_id
        if not repo.is_do_not_call(live.retailer_id):
            update = DNCUpdate(retailer_id=live.retailer_id, call_id=call_id, reason="text opt-out keyword",
                               utterance=text, created_at=engine.clock().isoformat())
            repo.add_record("DNCUpdate", update.model_dump(), retailer_id=live.retailer_id, call_id=call_id)
        if sess is not None and not sess.ended:
            sess.outcome = "DNC"
            engine.close_dropped(sess, retry=False)
        return self._template(live, "dnc_ack")

    def _template(self, live: LiveThread, key: str) -> str:
        """A channel line from the engine's templates, in the thread's language and agent persona.

        A text variant (``<key>_text``) is preferred when the templates define one.

        Args:
            live: The thread.
            key: Template key, e.g. ``"dnc_ack"``.

        Returns:
            The line.
        """
        sess = live.sess
        if sess is not None:
            lang, gender, agent = sess.language, sess.gender, sess.agent_name
        else:
            r = self._repo().retailer(live.retailer_id)
            preset = self.settings.tts.preset(None)
            lang, gender, agent = LANGUAGE_CODES.get(r.preferred_language, "hi-IN"), preset.gender, preset.agent_name
        for k in (f"{key}_text", key):
            if k in T.get(lang, {}) or k in T.get("en-IN", {}):
                return say(lang, k, gender=gender, agent=agent)
        return say(lang, key, gender=gender, agent=agent)

    # ================================================================== persistence and views
    def _write(self, live: LiveThread, sender: str, text: str, *, via: str, outcome: str | None = None,
               closed: bool | None = None, user_text: str | None = None) -> dict[str, Any]:
        """Persist one message with the thread state after it, then announce it.

        Args:
            live: The thread.
            sender: ``"agent"`` or ``"retailer"``.
            text: Message text.
            via: Where it came from: ``engine``, ``device`` or ``console``.
            outcome: Outcome to record when the thread has no session to carry it (channel opt-out).
            closed: Force the closed state (None = closed when the session ended).
            user_text: The retailer message this agent message answers (for the call snapshot).

        Returns:
            The stored record payload.
        """
        sess = live.sess
        repo = self._repo()
        ended = bool(closed) if closed is not None else bool(sess is not None and sess.ended)
        order = sess.cart.order if sess is not None else None
        language = sess.language if sess is not None else self._default_language(live.retailer_id)
        payload = {
            "id": self._new_id("msg"), "thread_id": live.thread_id, "retailer_id": live.retailer_id, "from": sender,
            "text": text, "at": self._stamp(), "language": language,
            # Thread state after this message, so the thread list can be rebuilt from the database alone.
            "origin": live.origin, "started_at": live.started_at, "via": via,
            "call_id": sess.call_id if sess is not None else None,
            "channel": sess.channel if sess is not None else None,
            "phase": "CLOSE" if ended else (sess.phase if sess is not None else None),
            "outcome": outcome or (sess.outcome if sess is not None else None),
            "thread_status": "closed" if ended else "active",
            "cart_total": cart_view(repo, sess)["total_inr"] if sess is not None else 0,
            "order_id": order["order_id"] if order else None,
        }
        record = self.store.add(payload)
        live.count += 1
        live.written = time.monotonic()
        view = self._live_view(live, record)
        snapshot = None
        if sender == "agent" and sess is not None:
            snapshot = call_snapshot(repo, sess, live.last_reply, kind="call.turn", user_text=user_text,
                                     extra={"thread_id": live.thread_id})
        self.notify("message", {"thread": view, "message": message_view(record), "snapshot": snapshot})
        return record

    def _announce_turn(self, live: LiveThread) -> None:
        """Tell the web layer that the engine may have written records for this thread's session.

        Args:
            live: The thread.
        """
        sess = live.sess
        if sess is not None:
            self.notify("turn", {"call_id": sess.call_id, "ended": sess.ended, "order": sess.cart.order})

    def _view(self, thread_id: str, retailer_id: str, origin: str, started_at: str, count: int,
              last: dict[str, Any]) -> dict[str, Any]:
        """The API contract's Thread object, from the latest stored message.

        Decision: views come from the stored thread state, over reading the live engine session, because a list
        request must never read a cart while another thread's turn is changing it (no lock needed for lists).

        Args:
            thread_id: Thread ID.
            retailer_id: Retailer.
            origin: How the thread started.
            started_at: First message time.
            count: Number of messages.
            last: The latest message record.

        Returns:
            ``{"thread_id", "retailer_id", "retailer_name", "city", "language", "status", "started_at", "last_at",
            "last_from", "last_text", "phase", "cart_total", "outcome", "needs_reply", "origin"}`` plus the optional
            ``call_id``, ``order_id``, ``message_count``, ``awaiting`` and ``do_not_call``. ``needs_reply`` is True
            while the thread is active and waits for the retailer's answer (the agent wrote last); ``awaiting``
            says who is expected to write next (``"retailer"``, ``"agent"`` or None when closed).
        """
        repo = self._repo()
        r = repo.retailer(retailer_id)
        idle = self._idle(last)
        closed = last.get("thread_status") == "closed" or idle
        outcome = last.get("outcome") or ("NO_RESPONSE" if idle and last.get("thread_status") != "closed" else None)
        sender = last.get("from")
        return {
            "thread_id": thread_id, "retailer_id": retailer_id, "retailer_name": r.retailer_name, "city": r.city,
            "language": last.get("language"), "status": "closed" if closed else "active", "started_at": started_at,
            "last_at": last.get("at"), "last_from": sender, "last_text": preview(last.get("text", "")),
            "phase": "CLOSE" if closed else last.get("phase"), "cart_total": last.get("cart_total") or 0,
            "outcome": outcome, "needs_reply": (not closed) and sender == "agent", "origin": origin,
            "call_id": last.get("call_id"), "order_id": last.get("order_id"), "message_count": count,
            "awaiting": None if closed else ("retailer" if sender == "agent" else "agent"),
            "do_not_call": repo.is_do_not_call(retailer_id),
        }

    def _stored_view(self, stored: StoredThread) -> dict[str, Any]:
        """Thread view of a stored thread.

        Args:
            stored: The thread from the database.

        Returns:
            The Thread object.
        """
        first = stored.first
        return self._view(stored.thread_id, stored.retailer_id, first.get("origin") or "retailer",
                          first.get("started_at") or first.get("at") or "", len(stored.messages), stored.last)

    def _live_view(self, live: LiveThread, last: dict[str, Any]) -> dict[str, Any]:
        """Thread view right after a message was written (no extra database read).

        Args:
            live: The thread.
            last: Its latest message record.

        Returns:
            The Thread object.
        """
        return self._view(live.thread_id, live.retailer_id, live.origin, live.started_at, live.count, last)

    def _snapshot(self, stored: StoredThread, live: LiveThread | None) -> dict[str, Any]:
        """The call-event snapshot of a thread (live session), or its stored outline after a restart.

        Args:
            stored: The thread from the database.
            live: Its live state, if any.

        Returns:
            A dict in the shared call-event shape (``telecaller.dialogue.snapshot``) plus ``thread_id``.
        """
        repo = self._repo()
        if live is not None and live.sess is not None:
            return call_snapshot(repo, live.sess, live.last_reply, kind="call.turn",
                                 extra={"thread_id": stored.thread_id})
        last = stored.last
        r = repo.retailer(stored.retailer_id)
        view = self._stored_view(stored)
        order = repo.get_order(last["order_id"]) if last.get("order_id") else None
        return {"type": "call.turn", "call_id": last.get("call_id"), "thread_id": stored.thread_id,
                "retailer_id": stored.retailer_id, "retailer_name": r.retailer_name, "city": r.city,
                "channel": last.get("channel"), "voice": None, "agent_name": None, "phase": view["phase"],
                "language": last.get("language"), "turn_index": len(stored.messages), "user": None, "agent": None,
                "moves": [], "events": [],
                "cart": {"version": 0, "status": "CONFIRMED" if order else "OPEN", "lines": [], "total_units": 0,
                         "total_inr": view["cart_total"], "review_flags": []},
                "order": order, "outcome": view["outcome"], "ended": view["status"] == "closed",
                "at": last.get("at")}

    # ================================================================== rules and helpers
    def _active(self, retailer_id: str) -> tuple[StoredThread, LiveThread | None] | None:
        """The retailer's active thread, if any (caller holds the retailer lock).

        Args:
            retailer_id: Retailer.

        Returns:
            ``(stored thread, live state or None)``, or None when the latest thread is closed or there is none.
        """
        before = time.monotonic()
        threads = self.store.retailer_threads(retailer_id)
        self._prune({t.thread_id for t in threads}, before, retailer_id=retailer_id)
        if not threads:
            return None
        latest = threads[-1]
        live = self._get_live(latest.thread_id)
        if latest.last.get("thread_status") == "closed" or self._idle(latest.last):
            return None
        if live is not None and live.sess is not None and live.sess.ended:
            return None
        return latest, live

    def _recent_retailers(self) -> dict[str, str]:
        """Retailers outreach must skip: an active thread, or any thread active within the cooldown.

        Returns:
            Retailer ID -> ``"active_thread"`` or ``"cooldown"``.
        """
        out: dict[str, str] = {}
        now = self.now()
        cooldown = timedelta(seconds=self.config.outreach_cooldown_s)
        for t in self.store.all_threads():
            last = t.last
            at = parse_at(last.get("at"))
            if last.get("thread_status") != "closed" and not self._idle(last):
                out[t.retailer_id] = "active_thread"
            elif at is not None and now - at < cooldown:
                out.setdefault(t.retailer_id, "cooldown")
        return out

    def _send_warnings(self, retailer_id: str, now: datetime) -> list[dict[str, str]]:
        """Warnings before the console's manual send: a recent completed call, a recent thread.

        Args:
            retailer_id: Retailer.
            now: Demo-clock time.

        Returns:
            ``[{"code", "message"}]`` (``recent_call`` from the planner's pre-call check, ``recent_message``).
        """
        check = precall_check(self._repo(), self.settings, retailer_id, now)
        warnings = [w for w in check["warnings"] if w["code"] == "recent_call"]
        threads = self.store.retailer_threads(retailer_id)
        if threads:
            at = parse_at(threads[-1].last.get("at"))
            if at is not None and self.now() - at < timedelta(seconds=self.config.outreach_cooldown_s):
                hours = self.config.outreach_cooldown_s / 3600
                warnings.append({"code": "recent_message",
                                 "message": f"Already messaged at {at:%Y-%m-%d %H:%M}; the rule is at most one "
                                            f"proactive message every {hours:g} hours."})
        return warnings

    def _in_calling_hours(self, now: datetime) -> bool:
        """Whether a proactive message may go out now (``settings.calling_hours`` on the demo clock).

        Args:
            now: Demo-clock time.

        Returns:
            True inside the permitted hours.
        """
        start, end = self.settings.calling_hours
        return start <= now.time() < end

    def _idle(self, last: dict[str, Any]) -> bool:
        """Whether a thread's latest message is older than the idle limit.

        Args:
            last: The latest message record.

        Returns:
            True when idle (a malformed time counts as not idle).
        """
        at = parse_at(last.get("at"))
        return at is not None and (self.now() - at).total_seconds() > self.config.idle_limit_s

    def _busy(self, retailer_id: str) -> bool:
        """Whether the retailer is on a live voice call (a failing check counts as not busy).

        Args:
            retailer_id: Retailer.

        Returns:
            True when busy.
        """
        try:
            return bool(self.is_busy(retailer_id))
        except Exception:  # noqa: BLE001 - a presence check must never break outreach
            log.exception("busy check failed for %s", retailer_id)
            return False

    def _clean(self, text: str) -> str:
        """Validate a retailer message.

        Args:
            text: Raw text.

        Returns:
            The text without surrounding whitespace.

        Raises:
            MessagingError: 422 ``empty_message`` or ``message_too_long``.
        """
        text = str(text or "").strip()
        if not text:
            raise MessagingError(422, "empty_message")
        if len(text) > self.config.max_text_chars:
            raise MessagingError(422, "message_too_long", max_chars=self.config.max_text_chars)
        return text

    def _known(self, retailer_id: str) -> None:
        """Check that a retailer exists.

        Args:
            retailer_id: Retailer ID.

        Raises:
            MessagingError: 404 ``unknown_retailer``.
        """
        try:
            self._repo().retailer(retailer_id)
        except KeyError as exc:
            raise MessagingError(404, "unknown_retailer") from exc

    def _default_language(self, retailer_id: str) -> str:
        """The retailer's preferred language code (for messages written without a session).

        Args:
            retailer_id: Retailer.

        Returns:
            A language code such as ``"hi-IN"``.
        """
        return LANGUAGE_CODES.get(self._repo().retailer(retailer_id).preferred_language, "hi-IN")

    def _lock(self, retailer_id: str) -> threading.RLock:
        """The lock that serialises every action of one retailer (re-entrant: send -> start).

        Decision: one lock per retailer, over one per thread, because "find the active thread or start one" must be
        atomic for the retailer (two quick messages must never open two threads), and different retailers still run
        in parallel.

        Args:
            retailer_id: Retailer.

        Returns:
            The lock.
        """
        with self._registry:
            lock = self._locks.get(retailer_id)
            if lock is None:
                lock = self._locks[retailer_id] = threading.RLock()
            return lock

    def _register(self, live: LiveThread) -> LiveThread:
        """Keep a thread's live state, dropping the oldest finished ones above ``config.max_live_threads``.

        Args:
            live: The thread.

        Returns:
            The same thread.
        """
        with self._registry:
            self._live[live.thread_id] = live
            self._live.move_to_end(live.thread_id)
            while len(self._live) > self.config.max_live_threads:
                victim = next((tid for tid, t in self._live.items() if t.sess is None or t.sess.ended),
                              next(iter(self._live)))
                self._live.pop(victim, None)
        return live

    def _get_live(self, thread_id: str) -> LiveThread | None:
        """A thread's live state.

        Args:
            thread_id: Thread ID.

        Returns:
            The live state or None.
        """
        with self._registry:
            return self._live.get(thread_id)

    def _drop(self, thread_id: str) -> None:
        """Forget a thread's live state.

        Args:
            thread_id: Thread ID.
        """
        with self._registry:
            self._live.pop(thread_id, None)

    def _prune(self, valid: set[str], before: float, *, retailer_id: str | None = None) -> None:
        """Forget live threads whose messages are no longer in the database (a demo reset wiped them).

        Args:
            valid: Thread IDs present in the database read (for one retailer, or for all).
            before: Monotonic time taken just before that read; threads written later are kept.
            retailer_id: Limit the check to this retailer's threads.
        """
        with self._registry:
            stale = [tid for tid, t in self._live.items()
                     if tid not in valid and 0 < t.written < before
                     and (retailer_id is None or t.retailer_id == retailer_id)]
            for tid in stale:
                self._live.pop(tid, None)

    def _stamp(self) -> str:
        """The current wall-clock time as ISO text with its offset.

        Returns:
            E.g. ``2026-12-10T15:04:05+05:30``.
        """
        return self.now().isoformat(timespec="seconds")

    @staticmethod
    def _new_id(prefix: str) -> str:
        """A new random ID.

        Args:
            prefix: ``thr`` or ``msg``.

        Returns:
            E.g. ``thr-3f9a1c0b2d``.
        """
        return f"{prefix}-{uuid.uuid4().hex[:12]}"
