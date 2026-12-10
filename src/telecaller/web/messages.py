"""HTTP endpoints of the text message channel, and its wiring into the hosted-demo app (events, phones, scheduler).

Console endpoints (Marico sign-in required when sign-in is on, like every console route):
* ``GET  /api/messages/threads``: every thread, newest activity first;
* ``GET  /api/messages/threads/{thread_id}``: one thread with its messages and the engine snapshot;
* ``POST /api/messages/send`` ``{"retailer_id", "override"}``: start a thread with the proactive first message, or
  return the active one (409 ``do_not_call``; 409 ``precall_warning`` with ``warnings`` unless ``override``; 403
  ``outside_calling_hours``);
* ``POST /api/messages/outreach`` ``{}``: run one outreach round now;
* ``POST /api/messages/threads/{thread_id}/reply`` ``{"text"}``: type as the thread's retailer (the same path as a
  real retailer reply; a closed thread gets a new one).

Retailer phone endpoints (no sign-in; the credential is the phone's live presence session): the ``device_id`` from
the ``/ws/device`` welcome frame, sent as the ``device_id`` query parameter (or an ``X-Device-Id`` header). It is
valid only while that presence socket is open, and it fixes the retailer, so a phone can only read and write its
own shop's messages:
* ``GET  /api/device/messages?device_id=...``: ``{"thread", "messages", "do_not_call"}``;
* ``POST /api/device/messages?device_id=...`` ``{"text"}``: the retailer's message and the agent's immediate reply.

Push: every new message goes to the consoles as ``{"type": "message.new", "thread", "message", "snapshot"}`` and to
each phone joined as that retailer as ``{"type": "message", "message", "thread"}`` (also on the waiting screen);
phones also get ``{"type": "typing", "thread_id", "on"}`` while a reply is on its way, consoles get
``{"type": "message.thread", "thread"}`` when an idle thread closes, and ``records.changed`` follows a turn that
wrote records (an order, a callback, an opt-out).

What this module must never do: run the dialogue engine on the event loop (every service call goes through
``asyncio.to_thread``), or trust a phone's claim about which retailer it is (the device registry decides).
Decision: the presence session's device ID as the phone's credential, over a new token or a sign-in, because the
phone page is public by design (synthetic shops) and the device ID is already random, server-issued, bound to one
retailer and dies with the socket; the per-phone rate limit bounds what a phone can cost.
REQ: MSG-01..MSG-09, FR-01, FR-11, FC-11, DL-A.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, Depends, FastAPI, Header, HTTPException, Query, Request
from pydantic import BaseModel, Field

from telecaller.messaging.config import MessagingConfig
from telecaller.messaging.outreach import OutreachScheduler
from telecaller.messaging.service import MessagingError, MessagingService, TurnResult
from telecaller.web.auth import require_marico

if TYPE_CHECKING:
    from telecaller.config import Settings
    from telecaller.data.repository import SQLiteRepository
    from telecaller.dialogue.engine import DialogueEngine
    from telecaller.web.presence import Device, LiveHub

log = logging.getLogger("telecaller.web.messages")

#: Hard upper bound of a message body (the service applies the configured, smaller limit with a clear 422 reason).
MAX_BODY_CHARS = 4000
#: Seconds of the per-phone sending window (``MessagingConfig.device_messages_per_minute`` messages per window).
RATE_WINDOW_S = 60.0

router = APIRouter()


# ------------------------------------------------------------------------------------------ wiring
def hub_notifier(hub: LiveHub) -> Callable[[str, dict[str, Any]], None]:
    """The service's ``notify`` callback for one web app: console events, phone frames and record notices.

    It is called from worker threads (the service runs there), so every publish is thread-safe; a failure is logged
    and never breaks the conversation that caused it.

    Args:
        hub: The app's live hub (bus, devices, record watcher, repository accessor).

    Returns:
        ``notify(kind, payload)``.
    """
    def notify(kind: str, payload: dict[str, Any]) -> None:
        """Turn one service notification into console events and phone frames.

        Args:
            kind: ``message``, ``typing``, ``thread`` or ``turn`` (see ``telecaller.messaging.service.Notifier``).
            payload: The notification's data.
        """
        try:
            if kind == "message":
                thread, message = payload["thread"], payload["message"]
                event: dict[str, Any] = {"type": "message.new", "thread": thread, "message": message}
                if payload.get("snapshot") is not None:
                    event["snapshot"] = payload["snapshot"]
                hub.bus.publish_threadsafe(event)
                hub.notify_retailer(thread["retailer_id"], {"type": "message", "message": message, "thread": thread},
                                    threadsafe=True)
            elif kind == "typing":
                hub.notify_retailer(payload["retailer_id"], {"type": "typing", "thread_id": payload["thread_id"],
                                                             "on": bool(payload["on"])}, threadsafe=True)
            elif kind == "thread":
                hub.bus.publish_threadsafe({"type": "message.thread", "thread": payload["thread"]})
            elif kind == "turn":
                event = {"type": "call.ended" if payload.get("ended") else "call.turn",
                         "call_id": payload.get("call_id"), "order": payload.get("order")}
                kinds = hub.watcher.changes(hub.repo(), event)
                if kinds:
                    hub.bus.publish_threadsafe({"type": "records.changed", "kinds": kinds,
                                                "call_id": payload.get("call_id")})
        except Exception:  # noqa: BLE001 - see the docstring
            log.exception("messaging notification %s could not be published", kind)

    return notify


def build_messaging(app: FastAPI, settings: Settings, repo: Callable[[], SQLiteRepository],
                    engine: Callable[[], DialogueEngine], hub: LiveHub) -> MessagingService:
    """Create the messaging service and its outreach scheduler for one app (``app.state.messaging``/``outreach``).

    Args:
        app: The FastAPI app.
        settings: Settings.
        repo: Repository accessor (the one the console API uses).
        engine: Engine accessor (the one text and voice calls use).
        hub: The live hub.

    Returns:
        The service.
    """
    config = MessagingConfig.load(settings)
    service = MessagingService(settings, repo, engine, config=config, notify=hub_notifier(hub),
                               is_busy=hub.retailer_busy)
    app.state.messaging = service
    app.state.outreach = OutreachScheduler(service, config)
    app.state.device_rate = {}
    return service


def start_outreach(app: FastAPI) -> bool:
    """Start the outreach scheduler (call from the app's lifespan, on the running loop).

    Args:
        app: The app.

    Returns:
        True when the scheduler started (False when disabled by ``MESSAGING_OUTREACH=off`` or settings).
    """
    scheduler: OutreachScheduler | None = getattr(app.state, "outreach", None)
    return scheduler.start() if scheduler is not None else False


async def stop_outreach(app: FastAPI) -> None:
    """Stop the outreach scheduler (call from the app's lifespan at shutdown).

    Args:
        app: The app.
    """
    scheduler: OutreachScheduler | None = getattr(app.state, "outreach", None)
    if scheduler is not None:
        await scheduler.stop()


# ------------------------------------------------------------------------------------------ helpers
def _service(request: Request) -> MessagingService:
    """The app's messaging service.

    Args:
        request: The request.

    Returns:
        The service.

    Raises:
        HTTPException: 503 when the app was built without the channel.
    """
    service = getattr(request.app.state, "messaging", None)
    if service is None:
        raise HTTPException(503, detail={"reason": "messaging_unavailable"})
    return service


async def _run[T](fn: Callable[..., T], *args: Any, **kwargs: Any) -> T:
    """Run a blocking service call in a worker thread and map its refusals to HTTP errors.

    Args:
        fn: The service method.
        *args: Positional arguments.
        **kwargs: Keyword arguments.

    Returns:
        Its result.

    Raises:
        HTTPException: With ``{"reason": ...}`` for a ``MessagingError``.
    """
    try:
        return await asyncio.to_thread(fn, *args, **kwargs)
    except MessagingError as exc:
        raise HTTPException(exc.status, detail={"reason": exc.reason, **exc.extra}) from exc


def _device(request: Request, device_id: str, header_id: str | None) -> Device:
    """The phone making the request, from its live presence session.

    Args:
        request: The request (finds the hub).
        device_id: ``device_id`` query parameter.
        header_id: ``X-Device-Id`` header.

    Returns:
        The device (its ``retailer_id`` is the only retailer it may read or write).

    Raises:
        HTTPException: 401 ``unknown_device`` when the ID is missing or its presence socket is closed.
    """
    hub: LiveHub | None = getattr(request.app.state, "live", None)
    did = (device_id or header_id or "").strip()
    device = hub.devices.get(did) if hub is not None and did else None
    if device is None:
        raise HTTPException(401, detail={"reason": "unknown_device"})
    return device


def _rate_check(request: Request, retailer_id: str) -> None:
    """Refuse a phone that sends faster than ``device_messages_per_minute`` (each message can run an LLM turn).

    Decision: a sliding one-minute window per retailer kept in app state, over a global limiter, because one noisy
    phone must not slow other shops; per retailer (not per device) so reconnecting does not reset the count.

    Args:
        request: The request (app state and the service's limit).
        retailer_id: The phone's retailer.

    Raises:
        HTTPException: 429 ``too_many_messages`` with ``Retry-After``.
    """
    limit = _service(request).config.device_messages_per_minute
    windows: dict[str, deque[float]] = request.app.state.device_rate
    now = time.monotonic()
    window = windows.setdefault(retailer_id, deque())
    while window and now - window[0] > RATE_WINDOW_S:
        window.popleft()
    if len(window) >= limit:
        wait = int(RATE_WINDOW_S - (now - window[0])) + 1
        raise HTTPException(429, detail={"reason": "too_many_messages"}, headers={"Retry-After": str(wait)})
    window.append(now)


def _turn(result: TurnResult) -> dict[str, Any]:
    """The response of a message turn.

    Args:
        result: The service result.

    Returns:
        ``{"messages": [Message, ...], "thread": Thread, "created": bool}``.
    """
    return {"messages": result.messages, "thread": result.thread, "created": result.created}


# ------------------------------------------------------------------------------------------ console endpoints
class SendBody(BaseModel):
    """The console's "Send message": which retailer, and whether the operator overrides the warnings."""

    retailer_id: str = Field(min_length=1, max_length=16)
    override: bool = False


class OutreachBody(BaseModel):
    """Optional body of "Run outreach now": a different per-round cap for this round only."""

    limit: int | None = Field(default=None, ge=0, le=50)


class TextBody(BaseModel):
    """One message typed by a retailer (or by the console as the retailer)."""

    text: str = Field(min_length=1, max_length=MAX_BODY_CHARS)


@router.get("/api/messages/threads", dependencies=[Depends(require_marico)])
async def list_threads(request: Request) -> dict[str, Any]:
    """Every text thread, newest activity first.

    Args:
        request: The request.

    Returns:
        ``{"threads": [Thread]}``.
    """
    return {"threads": await _run(_service(request).list_threads)}


@router.get("/api/messages/threads/{thread_id}", dependencies=[Depends(require_marico)])
async def get_thread(request: Request, thread_id: str) -> dict[str, Any]:
    """One thread with its messages and the engine snapshot (phase, cart, events, order).

    Args:
        request: The request.
        thread_id: Thread ID.

    Returns:
        ``{"thread", "messages", "snapshot"}``.

    Raises:
        HTTPException: 404 ``unknown_thread``.
    """
    found = await _run(_service(request).get_thread, thread_id)
    if found is None:
        raise HTTPException(404, detail={"reason": "unknown_thread"})
    return found


@router.post("/api/messages/send", dependencies=[Depends(require_marico)])
async def send_message(request: Request, body: SendBody) -> dict[str, Any]:
    """Start a thread with the proactive first message (or return the retailer's active thread).

    Args:
        request: The request.
        body: Retailer and override.

    Returns:
        ``{"thread": Thread, "message": Message, "created": bool}``.

    Raises:
        HTTPException: 404 unknown retailer, 409 ``do_not_call`` / ``precall_warning`` (with ``warnings``),
            403 ``outside_calling_hours``.
    """
    result = await _run(_service(request).send, body.retailer_id.strip().upper(), override=body.override)
    return {"thread": result.thread, "message": result.messages[-1], "created": result.created}


@router.post("/api/messages/outreach", dependencies=[Depends(require_marico)])
async def run_outreach(request: Request, body: OutreachBody | None = None) -> dict[str, Any]:
    """Run one outreach round now (the scheduler runs the same round every interval).

    Args:
        request: The request.
        body: Optional ``{"limit": n}``.

    Returns:
        ``{"sent": [Thread], "skipped": [{"retailer_id", "reason"}], "planned_at", "blocked"?}``.
    """
    return await _run(_service(request).outreach_round, body.limit if body is not None else None)


@router.post("/api/messages/threads/{thread_id}/reply", dependencies=[Depends(require_marico)])
async def reply_as_retailer(request: Request, thread_id: str, body: TextBody) -> dict[str, Any]:
    """The console types as the thread's retailer (same path as the retailer's phone).

    Args:
        request: The request.
        thread_id: Thread ID.
        body: The message.

    Returns:
        ``{"messages": [retailer message, agent reply], "thread": Thread, "created": bool}``.

    Raises:
        HTTPException: 404 unknown thread, 409 ``do_not_call``, 422 empty or too long.
    """
    return _turn(await _run(_service(request).reply_to_thread, thread_id, body.text))


# ------------------------------------------------------------------------------------------ phone endpoints
@router.get("/api/device/messages")
async def device_messages(request: Request, device_id: str = Query("", max_length=64),
                          x_device_id: str | None = Header(None, max_length=64)) -> dict[str, Any]:
    """The phone's chat with Marico: the latest thread and the message history of its own shop.

    Args:
        request: The request.
        device_id: The phone's device ID (from the presence welcome frame).
        x_device_id: The same ID as a header (alternative).

    Returns:
        ``{"thread": Thread | None, "messages": [Message], "do_not_call": bool}``.

    Raises:
        HTTPException: 401 ``unknown_device``.
    """
    device = _device(request, device_id, x_device_id)
    return await _run(_service(request).device_feed, device.retailer_id)


@router.post("/api/device/messages")
async def device_send(request: Request, body: TextBody, device_id: str = Query("", max_length=64),
                      x_device_id: str | None = Header(None, max_length=64)) -> dict[str, Any]:
    """The retailer writes from the phone; the agent answers at once in the same thread.

    Args:
        request: The request.
        body: The message.
        device_id: The phone's device ID.
        x_device_id: The same ID as a header (alternative).

    Returns:
        ``{"messages": [retailer message, agent reply], "thread": Thread, "created": bool}``.

    Raises:
        HTTPException: 401 unknown device, 409 ``do_not_call``, 422 empty or too long, 429 too many messages.
    """
    device = _device(request, device_id, x_device_id)
    _rate_check(request, device.retailer_id)
    return _turn(await _run(_service(request).reply, device.retailer_id, body.text, via="device"))
