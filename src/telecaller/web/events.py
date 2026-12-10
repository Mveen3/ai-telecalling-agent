"""In-process event bus for the live console, plus small helpers for call-event payloads.

What this module owns:
* ``EventBus``: fan-out of JSON events (``call.*``, ``device.*``, ``records.changed``) from the voice pipeline, the
  console text-call endpoints and the call registry to every open console WebSocket;
* ``RecordWatcher``: which record kinds a call has created since the last look, so the console is told to refetch
  records, escalations and KPIs (``records.changed``) only when something changed;
* ``call_summary``: the short ``summary`` block of a ``call.ended`` event.

What it must never do: block a publisher (a slow or stalled console must never slow a live call), or hold business
state (events are notifications; the database and the registries stay the source of truth).

Decision: one bounded ``asyncio.Queue`` per subscriber with drop-oldest, over an unbounded queue (memory) or blocking
the publisher (call latency); every call event carries a full snapshot, so a console that missed events self-heals.
Decision: in-process over Redis pub/sub, because the hosted demo runs exactly one Cloud Run instance. Running more
instances needs a shared broker (Redis / Memorystore pub/sub) behind the same publish/subscribe interface.
REQ: FC-11 (each call's structured record visible as it is built), DL-A.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import threading
from collections import Counter
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:
    from telecaller.dialogue.engine import Session

log = logging.getLogger("telecaller.web.events")

#: Events that carry a full call snapshot (the console can render a call from any one of them).
SNAPSHOT_EVENTS = frozenset({"call.started", "call.turn", "call.ended"})

#: Every kind of runtime record the console lists, for the ``records.changed`` notice after a database reset.
#: ``TextMessage`` is the text message channel's stored message (``telecaller.messaging.store``).
RECORD_KINDS = ("Order", "CallLog", "CallbackTask", "ComplaintTicket", "ConsentRecord", "DemandGap", "DNCUpdate",
                "Escalation", "MarketInsight", "OMSAck", "OrderDraft", "RecommendationEvent", "RetailerStockNote",
                "TextMessage")


class Subscription:
    """One subscriber's bounded queue of events.

    Use it as ``async with bus.subscribe() as sub: async for event in sub: ...``, or call :meth:`get` in a loop and
    :meth:`close` when done. It is registered on the bus as soon as :meth:`EventBus.subscribe` returns, so taking a
    state snapshot right after subscribing cannot miss an event published in between.
    """

    def __init__(self, bus: EventBus, maxsize: int) -> None:
        """Create the queue (the bus registers the subscription).

        Args:
            bus: The owning bus.
            maxsize: Queue bound; the oldest event is dropped when full.
        """
        self._bus = bus
        self.queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=maxsize)
        self.dropped = 0
        self.closed = False

    def offer(self, event: dict[str, Any]) -> None:
        """Enqueue an event without ever blocking; drops the oldest one when the queue is full.

        Args:
            event: The event.
        """
        if self.queue.full():
            with contextlib.suppress(asyncio.QueueEmpty):
                self.queue.get_nowait()
            self.dropped += 1
        self.queue.put_nowait(event)

    async def get(self) -> dict[str, Any]:
        """Wait for the next event.

        Returns:
            The event.
        """
        return await self.queue.get()

    def close(self) -> None:
        """Stop receiving events (idempotent). Synchronous, so it is safe in a ``finally`` of a cancelled task."""
        if not self.closed:
            self.closed = True
            self._bus._remove(self)

    async def __aenter__(self) -> Subscription:
        """Enter the context (the subscription is already registered).

        Returns:
            Itself.
        """
        return self

    async def __aexit__(self, *exc: object) -> None:
        """Unsubscribe on exit.

        Args:
            *exc: Exception details (ignored).
        """
        self.close()

    def __aiter__(self) -> Subscription:
        """Iterate over events until closed.

        Returns:
            Itself.
        """
        return self

    async def __anext__(self) -> dict[str, Any]:
        """Next event.

        Returns:
            The event.

        Raises:
            StopAsyncIteration: After :meth:`close`.
        """
        if self.closed:
            raise StopAsyncIteration
        return await self.get()


class EventBus:
    """Publish/subscribe for live events inside one process (one event loop)."""

    def __init__(self, maxsize: int = 500) -> None:
        """Create an empty bus.

        Args:
            maxsize: Per-subscriber queue bound (about a full call's worth of turn events plus captions).
        """
        self.maxsize = maxsize
        self._subs: list[Subscription] = []
        self._loop: asyncio.AbstractEventLoop | None = None
        self.published = 0

    def bind_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        """Remember the event loop that owns the subscribers (called at app start-up).

        Args:
            loop: The running loop.
        """
        self._loop = loop

    def unbind_loop(self) -> None:
        """Forget the loop (app shutdown); later thread-safe publishes are dropped."""
        self._loop = None

    @property
    def subscriber_count(self) -> int:
        """Number of open subscriptions."""
        return len(self._subs)

    def subscribe(self, maxsize: int | None = None) -> Subscription:
        """Register a new subscriber now.

        Args:
            maxsize: Optional queue bound for this subscriber (default: the bus's).

        Returns:
            The subscription (also an async context manager and an async iterator).
        """
        sub = Subscription(self, maxsize or self.maxsize)
        self._subs.append(sub)
        return sub

    def _remove(self, sub: Subscription) -> None:
        """Unregister a subscription (called by :meth:`Subscription.close`).

        Args:
            sub: The subscription.
        """
        with contextlib.suppress(ValueError):
            self._subs.remove(sub)

    def publish(self, event: dict[str, Any]) -> int:
        """Deliver an event to every subscriber. Must run on the event-loop thread.

        Args:
            event: A JSON-serialisable dict with a ``type``.

        Returns:
            How many subscribers received it.
        """
        self.published += 1
        for sub in list(self._subs):
            sub.offer(event)
        return len(self._subs)

    def publish_threadsafe(self, event: dict[str, Any]) -> bool:
        """Deliver an event from any thread (the console's text-call endpoints run in worker threads).

        Decision: hand the event to the loop with ``call_soon_threadsafe`` over a thread lock around the queues,
        because ``asyncio.Queue`` is not thread-safe and waking a waiting consumer must happen on its own loop.

        Args:
            event: The event.

        Returns:
            False when no loop is bound or the loop is already closed (the event is dropped).
        """
        return self.call_threadsafe(self.publish, event)

    def call_threadsafe(self, fn: Callable[..., Any], *args: Any) -> bool:
        """Run a function on the bus's event loop from any thread (e.g. pushing a frame to a phone's outbox).

        The text message channel answers in worker threads and must queue frames for a retailer's phone, whose
        outbox is an ``asyncio.Queue`` owned by this loop; this is the same hand-off ``publish_threadsafe`` uses.

        Args:
            fn: The function (it runs on the loop thread, so it must not block).
            *args: Its arguments.

        Returns:
            False when no loop is bound or the loop is already closed (the call is dropped).
        """
        loop = self._loop
        if loop is None or loop.is_closed():
            return False
        try:
            loop.call_soon_threadsafe(fn, *args)
        except RuntimeError:  # the loop closed between the check and the call (shutdown)
            return False
        return True


class RecordStore(Protocol):
    """The part of the repository the watcher reads."""

    def records(self, kind: str | None = None, *, retailer_id: str | None = None,
                call_id: str | None = None) -> list[dict[str, Any]]:
        """Return runtime records filtered by kind, retailer or call.

        Args:
            kind: Record type, or None for every type.
            retailer_id: Only records of this retailer.
            call_id: Only records of this call.

        Returns:
            The matching records as dictionaries.
        """


class RecordWatcher:
    """Tells which record kinds a call created since the previous check (drives ``records.changed``).

    Decision: diff the database per call, over asking the engine which records it wrote, because the engine stays
    framework-free and one watcher serves text and voice calls; each check reads one call's few records.
    """

    def __init__(self, max_calls: int = 500) -> None:
        """Create an empty watcher.

        Args:
            max_calls: Most calls remembered (calls that never sent ``call.ended`` are forgotten oldest first).
        """
        self.max_calls = max_calls
        self._seen: dict[str, Counter[str]] = {}
        self._lock = threading.Lock()

    def changes(self, repo: RecordStore, event: dict[str, Any]) -> list[str]:
        """Record kinds that are new for the event's call (empty for non-snapshot events).

        Args:
            repo: The repository.
            event: A call event (``call.started``/``call.turn``/``call.ended`` are checked; others are ignored).

        Returns:
            Sorted kinds whose count grew, e.g. ``["Escalation", "CallbackTask"]``; ``"Order"`` when the event
            carries a confirmed order for the first time.
        """
        call_id = event.get("call_id")
        if not call_id or event.get("type") not in SNAPSHOT_EVENTS:
            return []
        counts: Counter[str] = Counter(r["_kind"] for r in repo.records(call_id=call_id))
        if event.get("order"):
            counts["Order"] = 1
        with self._lock:
            before = self._seen.get(call_id, Counter())
            kinds = sorted(k for k, n in counts.items() if n > before.get(k, 0))
            if event.get("type") == "call.ended":
                self._seen.pop(call_id, None)
            else:
                self._seen[call_id] = counts
                while len(self._seen) > self.max_calls:
                    self._seen.pop(next(iter(self._seen)))
        return kinds

    def clear(self) -> None:
        """Forget every call (after a database reset)."""
        with self._lock:
            self._seen.clear()


def call_summary(sess: Session, duration_s: float) -> dict[str, Any]:
    """The ``summary`` block of a ``call.ended`` event: outcome, order and duration.

    Args:
        sess: The finished call.
        duration_s: Wall-clock duration in seconds.

    Returns:
        ``{"outcome", "order_id", "total_inr", "duration_s"}`` (order fields None when no order was confirmed).
    """
    order = sess.cart.order
    return {"outcome": sess.outcome or "NO_ORDER", "order_id": order["order_id"] if order else None,
            "total_inr": order["order_value_inr"] if order else None, "duration_s": round(max(0.0, duration_s), 1)}
