"""Live presence of retailer phones and the life cycle of console-initiated calls (ring -> answer -> end).

What this module owns:
* ``DeviceRegistry``: phones that opened the retailer page and joined as one dataset retailer ("devices"). Each
  device has an outbox queue that its WebSocket writer drains (ring, ring_cancelled, call_event, ping);
* ``CallRegistry``: calls placed from the Marico console: ringing with a single-use ring token, decline, ring
  timeout, answer, the running voice task, console hang-up and a bounded list of recent calls;
* ``LiveHub``: both registries plus the event bus, the record watcher and the accessors the routes need, and the
  glue that publishes a voice call's events and ends a call cleanly whatever way its pipeline stops.

Rules it must keep:
* never ring a do-not-call retailer (403), whatever the console sends (E02, CS16);
* one call per device and per retailer at a time, and at most ``web.max_concurrent_calls`` calls ringing or in
  progress (capacity and cost guard: every live call holds a speech-to-text stream and a TTS stream);
* a ring token works once, and only until the ring expires;
* every state change is published on the bus, so every open console shows the same truth;
* no business logic: the dialogue engine runs the conversation; this module only routes, times and records.

Decision: in-memory registries over a database or Redis, because the hosted demo runs one Cloud Run instance and
presence lives only as long as a phone's WebSocket (several instances would need Redis / Memorystore).
Decision: synchronous registry methods on the event loop, over ``async`` methods with locks, because code with no
``await`` cannot interleave (check-then-set needs no lock) and still runs inside a cancelled task's ``finally``.
REQ: FR-01 (initiate an outbound conversation), FC-01 (two-way voice), DL-A, E02, CS16.
"""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import logging
import time
import uuid
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Any

from telecaller.dialogue.templates import LANGUAGE_CODES
from telecaller.domain.planner import override_flags, precall_check
from telecaller.web.auth import sign
from telecaller.web.events import RECORD_KINDS, SNAPSHOT_EVENTS, EventBus, RecordWatcher

if TYPE_CHECKING:
    from telecaller.config import Settings
    from telecaller.data.repository import SQLiteRepository
    from telecaller.dialogue.engine import DialogueEngine

log = logging.getLogger("telecaller.web.presence")

#: Caller line shown on the phone's incoming-call screen.
CALLER_LABEL = "Marico · AI sales assistant"
#: Reasons a ring can be declined (the last one is set by the server when the phone's page closes while ringing).
DECLINE_REASONS = ("declined", "busy", "device_left")
#: Bound of each device's outbox (ring messages and pings; a phone that stops reading loses the oldest first).
OUTBOX_SIZE = 64
#: Most phones that may be joined at once (the presence socket is public, so it is capped).
MAX_DEVICES = 200
#: Ended, declined and unanswered calls kept for the console's "recent calls" list.
RECENT_CALLS = 50
#: Longest device label kept (the label is free text from the phone).
MAX_LABEL_CHARS = 40
#: Seconds a demo reset waits for hung-up voice pipelines to store their call logs before wiping the database.
RESET_WAIT_S = 5.0

#: The voice pipeline entry point: ``telecaller.channels.voice_ws.run_voice_call`` or a test fake.
VoiceRunner = Callable[..., Awaitable[dict[str, Any]]]
#: Accessors for the shared repository and engine (owned by ``telecaller.api.console_api``).
RepoAccessor = Callable[[], "SQLiteRepository"]
EngineAccessor = Callable[[], "DialogueEngine"]


def now_iso() -> str:
    """Wall-clock time with its UTC offset (event and registry timestamps; never used for business logic).

    Returns:
        ISO-8601 text such as ``2026-12-09T15:04:05+05:30``.
    """
    return datetime.now().astimezone().isoformat(timespec="seconds")


def clean_label(label: str | None) -> str | None:
    """Sanitise the optional device label typed on the phone: printable characters only, at most 40.

    Args:
        label: Raw query-string value.

    Returns:
        The cleaned label, or None when nothing is left.
    """
    if not label:
        return None
    text = "".join(ch for ch in label if ch.isprintable()).strip()[:MAX_LABEL_CHARS]
    return text or None


def ring_token(call_id: str, expires_at: float) -> str:
    """The token that lets the ringing phone open the voice socket for one call.

    Decision: an HMAC of the call ID and the ring expiry, over a random token, because it is bound to one call and
    one ring and reuses the cookie key under a separate "ring|" prefix; the registry enforces single use.

    Args:
        call_id: The call.
        expires_at: Unix time when the ring expires.

    Returns:
        64 hex characters.
    """
    return sign(f"ring|{call_id}|{expires_at:.3f}")


class LiveCallError(Exception):
    """A refused live-call action; the routes map it to an HTTP status with ``{"reason": ...}``."""

    def __init__(self, status_code: int, reason: str, **extra: Any) -> None:
        """Create the error.

        Args:
            status_code: HTTP status (403, 404, 409, 422, 429 or 503).
            reason: Machine-readable reason, e.g. ``"do_not_call"``, ``"busy"``, ``"precall_warning"``.
            **extra: More detail for the console, e.g. ``warnings`` for ``precall_warning``.
        """
        super().__init__(reason)
        self.status_code, self.reason, self.extra = status_code, reason, extra


@dataclass
class Device:
    """One phone that joined as a dataset retailer (its presence WebSocket is open)."""

    device_id: str
    retailer_id: str
    retailer_name: str
    city: str
    language: str
    language_code: str
    joined_at: str
    label: str | None = None
    status: str = "idle"  # idle | ringing | in_call
    call_id: str | None = None
    last_seen: float = field(default_factory=time.monotonic)
    outbox: asyncio.Queue[dict[str, Any]] = field(default_factory=lambda: asyncio.Queue(maxsize=OUTBOX_SIZE))
    # Client address of the presence socket: counted for the per-client cap, never shown on a console.
    client_ip: str = field(default="", repr=False)

    def push(self, message: dict[str, Any]) -> None:
        """Queue a message for the phone without blocking (drops the oldest when the outbox is full).

        Args:
            message: JSON-serialisable message.
        """
        if self.outbox.full():
            with contextlib.suppress(asyncio.QueueEmpty):
                self.outbox.get_nowait()
        self.outbox.put_nowait(message)


class DeviceRegistry:
    """Phones currently joined, keyed by device ID (each presence socket is its own device)."""

    def __init__(self, bus: EventBus, repo: RepoAccessor, max_devices: int = MAX_DEVICES,
                 max_devices_per_ip: int = MAX_DEVICES) -> None:
        """Create an empty registry.

        Args:
            bus: Event bus for ``device.*`` events.
            repo: Accessor for the shared repository (retailer master data and the do-not-call list).
            max_devices: Most phones joined at once.
            max_devices_per_ip: Most phones joined at once from one client address (``web.max_devices_per_ip``).
        """
        self.bus, self.repo, self.max_devices = bus, repo, max_devices
        self.max_devices_per_ip = max_devices_per_ip
        self._devices: dict[str, Device] = {}

    def retailer_card(self, retailer_id: str) -> dict[str, Any]:
        """The retailer as the phone shows it in its welcome screen.

        Args:
            retailer_id: Dataset retailer ID such as ``"R059"``.

        Returns:
            ``{"retailer_id", "name", "city", "language", "language_code", "do_not_call"}``.

        Raises:
            KeyError: Unknown retailer.
        """
        repo = self.repo()
        r = repo.retailer(retailer_id)
        return {"retailer_id": r.retailer_id, "name": r.retailer_name, "city": r.city,
                "language": r.preferred_language, "language_code": LANGUAGE_CODES.get(r.preferred_language, "hi-IN"),
                "do_not_call": repo.is_do_not_call(r.retailer_id)}

    def join(self, retailer_id: str, label: str | None = None, client_ip: str = "") -> Device:
        """Register a phone as a dataset retailer and announce it (``device.joined``).

        A do-not-call retailer may join (the console shows it flagged); ringing it is refused later.

        Decision: cap joins per client address as well as in total, over the total cap alone, because the phone
        page needs no sign-in and one client could otherwise hold every device slot and lock real phones out.

        Args:
            retailer_id: Retailer ID (identity is by ID only: 100 retailers share 78 names).
            label: Optional free-text label from the phone.
            client_ip: The socket's client address (empty when unknown: then only the total cap applies).

        Returns:
            The new device.

        Raises:
            KeyError: Unknown retailer.
            LiveCallError: 503 ``too_many_devices`` when the registry is full; 429 ``too_many_devices_from_client``
                when this client address already holds ``max_devices_per_ip`` devices.
        """
        if len(self._devices) >= self.max_devices:
            raise LiveCallError(503, "too_many_devices")
        if client_ip and sum(d.client_ip == client_ip for d in self._devices.values()) >= self.max_devices_per_ip:
            raise LiveCallError(429, "too_many_devices_from_client")
        card = self.retailer_card(retailer_id)
        device = Device(device_id=f"dev-{uuid.uuid4().hex[:10]}", retailer_id=card["retailer_id"],
                        retailer_name=card["name"], city=card["city"], language=card["language"],
                        language_code=card["language_code"], joined_at=now_iso(), label=clean_label(label),
                        client_ip=client_ip)
        self._devices[device.device_id] = device
        log.info("device %s joined as %s", device.device_id, device.retailer_id)
        self.bus.publish({"type": "device.joined", "device": self.view(device)})
        return device

    def leave(self, device_id: str) -> Device | None:
        """Remove a phone whose presence socket closed and announce it (``device.left``).

        Args:
            device_id: The device.

        Returns:
            The removed device, or None when it was not registered.
        """
        device = self._devices.pop(device_id, None)
        if device is not None:
            log.info("device %s (%s) left", device_id, device.retailer_id)
            self.bus.publish({"type": "device.left", "device": self.view(device)})
        return device

    def get(self, device_id: str) -> Device | None:
        """Look up a device.

        Args:
            device_id: The device.

        Returns:
            The device or None.
        """
        return self._devices.get(device_id)

    def all(self) -> list[Device]:
        """Every joined device, oldest first.

        Returns:
            Devices.
        """
        return list(self._devices.values())

    def view(self, device: Device) -> dict[str, Any]:
        """The DeviceView of the shared contract (do-not-call is read live: a retailer can opt out mid-call).

        Args:
            device: The device.

        Returns:
            ``{"device_id", "retailer_id", "retailer_name", "city", "language", "language_code", "do_not_call",
            "status", "joined_at", "call_id", "label"}``.
        """
        return {"device_id": device.device_id, "retailer_id": device.retailer_id,
                "retailer_name": device.retailer_name, "city": device.city, "language": device.language,
                "language_code": device.language_code, "do_not_call": self.repo().is_do_not_call(device.retailer_id),
                "status": device.status, "joined_at": device.joined_at, "call_id": device.call_id,
                "label": device.label}

    def views(self) -> list[dict[str, Any]]:
        """DeviceViews of every joined phone.

        Returns:
            Views, oldest join first.
        """
        return [self.view(d) for d in self._devices.values()]

    def send(self, device_id: str, message: dict[str, Any]) -> bool:
        """Queue a message for a phone's presence socket.

        Args:
            device_id: The device.
            message: JSON-serialisable message.

        Returns:
            False when the device has left.
        """
        device = self._devices.get(device_id)
        if device is None:
            return False
        device.push(message)
        return True

    def send_to_retailer(self, retailer_id: str, message: dict[str, Any]) -> int:
        """Queue a message for every phone joined as one retailer (text messages reach each of them).

        Must run on the event loop (the outboxes are ``asyncio.Queue`` objects); from a worker thread use
        :meth:`LiveHub.notify_retailer` with ``threadsafe=True``.

        Args:
            retailer_id: The retailer.
            message: JSON-serialisable message, e.g. ``{"type": "message", "message": ..., "thread": ...}``.

        Returns:
            How many phones received it (0 when none is joined: the message waits in the database).
        """
        devices = [d for d in self._devices.values() if d.retailer_id == retailer_id]
        for device in devices:
            device.push(message)
        return len(devices)

    def set_status(self, device_id: str, status: str, call_id: str | None = None) -> None:
        """Change a phone's status (idle, ringing, in_call) and announce it (``device.status``).

        Args:
            device_id: The device (ignored when it already left).
            status: New status.
            call_id: The call it belongs to, or None when idle.
        """
        device = self._devices.get(device_id)
        if device is None:
            return
        device.status, device.call_id = status, call_id
        self.bus.publish({"type": "device.status", "device": self.view(device)})


@dataclass
class LiveCall:
    """One call placed from the console to a joined phone."""

    call_id: str
    device_id: str
    retailer_id: str
    retailer_name: str
    voice: str
    agent_name: str
    token: str
    expires_at: float  # Unix time when the ring (and its token) expires
    started_at: str  # when the console placed the call
    status: str = "ringing"  # ringing | in_call | ended | declined | no_answer
    # Pre-call warnings the operator overrode ("precall_override:recent_call"), stored on the call log (E03).
    audit_flags: list[str] = field(default_factory=list)
    token_used: bool = False
    answered_at: str | None = None
    ended_at: str | None = None
    reason: str | None = None
    summary: dict[str, Any] | None = None
    last_event: dict[str, Any] | None = None
    ended_published: bool = False
    cancel_reason: str | None = None  # why the voice task was cancelled: console_hung_up | timeout | error
    answered_monotonic: float | None = None
    timer: asyncio.TimerHandle | None = None
    task: asyncio.Task[Any] | None = None

    def duration_s(self) -> float:
        """Seconds since the phone answered (0 when it never did).

        Returns:
            Duration in seconds.
        """
        return time.monotonic() - self.answered_monotonic if self.answered_monotonic is not None else 0.0

    def view(self) -> dict[str, Any]:
        """The CallView of the shared contract, plus agent name, answer time, end reason and summary.

        Returns:
            JSON-serialisable view.
        """
        return {"call_id": self.call_id, "device_id": self.device_id, "retailer_id": self.retailer_id,
                "retailer_name": self.retailer_name, "status": self.status, "voice": self.voice,
                "agent_name": self.agent_name, "started_at": self.started_at, "answered_at": self.answered_at,
                "ended_at": self.ended_at, "reason": self.reason, "summary": self.summary,
                "last_event": self.last_event, "audit_flags": list(self.audit_flags)}


class CallRegistry:
    """Calls ringing or in progress, plus a bounded list of recent ones."""

    def __init__(self, bus: EventBus, devices: DeviceRegistry, repo: RepoAccessor, settings: Settings,
                 *, recent_limit: int = RECENT_CALLS) -> None:
        """Create an empty registry with limits from ``settings.web``.

        The limits are plain attributes, so an operator console or a test can adjust them on a running app.

        Args:
            bus: Event bus.
            devices: The device registry (status changes and messages to phones).
            repo: Accessor for the shared repository (the do-not-call list).
            settings: Settings (``web`` limits, ``tts`` voices).
            recent_limit: How many finished calls to keep.
        """
        self.bus, self.devices, self.repo, self.tts = bus, devices, repo, settings.tts
        self.settings = settings
        self.ring_timeout_s: float = settings.web.ring_timeout_s
        self.max_concurrent_calls: int = settings.web.max_concurrent_calls
        self.max_call_seconds: int = settings.web.max_call_seconds
        self._active: dict[str, LiveCall] = {}
        self._recent: deque[LiveCall] = deque(maxlen=recent_limit)

    # ------------------------------------------------------------------ queries
    def get(self, call_id: str) -> LiveCall | None:
        """Find a call that is active or recent.

        Args:
            call_id: The call.

        Returns:
            The call or None.
        """
        return self._active.get(call_id) or next((c for c in self._recent if c.call_id == call_id), None)

    def active(self) -> list[LiveCall]:
        """Calls ringing or in progress.

        Returns:
            Calls, oldest first.
        """
        return list(self._active.values())

    def views(self) -> dict[str, list[dict[str, Any]]]:
        """Active and recent calls for ``GET /api/live/calls`` and the console's hello message.

        Returns:
            ``{"active": [CallView], "recent": [CallView]}`` (recent: newest first).
        """
        return {"active": [c.view() for c in self._active.values()], "recent": [c.view() for c in self._recent]}

    # ------------------------------------------------------------------ ringing
    def ring(self, device_id: str, voice: str | None = None, *, override: bool = False) -> LiveCall:
        """Ring a joined phone: checks, ring token, ring message, timeout and ``call.ringing``.

        Args:
            device_id: The phone to ring.
            voice: Voice preset (``tts.voices``); None means the configured default.
            override: Ring despite pre-call warnings (outside the preferred window, a call within two days); each
                overridden warning is recorded on the call log as an audit flag (E03).

        Returns:
            The ringing call.

        Raises:
            LiveCallError: 404 unknown device; 403 do-not-call or outside calling hours; 422 unknown voice; 409 busy
                (the phone or its retailer is already ringing or in a call), too many calls in progress, or
                ``precall_warning`` (with ``warnings``) when the operator has not chosen to override.
        """
        device = self.devices.get(device_id)
        if device is None:
            raise LiveCallError(404, "unknown_device")
        # Compliance first: a do-not-call retailer is never dialled, before any other check (E02, CS16).
        if self.repo().is_do_not_call(device.retailer_id):
            raise LiveCallError(403, "do_not_call")
        voice_id = voice or self.tts.default_voice
        if voice_id not in self.tts.voices:
            raise LiveCallError(422, "unknown_voice")
        # Decision: one call per retailer as well as per phone, because a shop has one line and two parallel order
        # captures for the same retailer could double an order; two phones joined as R059 can still be shown.
        if device.status != "idle" or any(c.retailer_id == device.retailer_id for c in self._active.values()):
            raise LiveCallError(409, "busy")
        if len(self._active) >= self.max_concurrent_calls:
            raise LiveCallError(409, "too_many_calls")
        check = precall_check(self.repo(), self.settings, device.retailer_id, self.settings.demo_clock)
        if not check["allowed"]:
            raise LiveCallError(403, check["blocked"][0]["code"], blocked=check["blocked"])
        if check["warnings"] and not override:
            raise LiveCallError(409, "precall_warning", warnings=check["warnings"])
        call_id = f"call-{uuid.uuid4().hex[:10]}"
        expires_at = time.time() + self.ring_timeout_s
        call = LiveCall(call_id=call_id, device_id=device_id, retailer_id=device.retailer_id,
                        retailer_name=device.retailer_name, voice=voice_id,
                        agent_name=self.tts.preset(voice_id).agent_name, token=ring_token(call_id, expires_at),
                        expires_at=expires_at, started_at=now_iso(), audit_flags=override_flags(check))
        # Decision: a loop timer (call_later) over a sleeping task for the ring timeout, because cancelling a timer
        # is synchronous (no await needed in answer/decline) and costs nothing while the phone rings.
        call.timer = asyncio.get_running_loop().call_later(self.ring_timeout_s, self._ring_timeout, call_id)
        self._active[call_id] = call
        self.devices.set_status(device_id, "ringing", call_id)
        self.devices.send(device_id, {"type": "ring", "call_id": call_id, "token": call.token,
                                      "caller": CALLER_LABEL, "agent_name": call.agent_name, "voice": voice_id,
                                      "expires_in": self.ring_timeout_s})
        self.bus.publish({"type": "call.ringing", "call_id": call_id, "device_id": device_id,
                          "retailer_id": call.retailer_id, "retailer_name": call.retailer_name, "voice": voice_id,
                          "expires_in": self.ring_timeout_s})
        log.info("ringing %s (%s) as call %s", device_id, call.retailer_id, call_id)
        return call

    def _ring_timeout(self, call_id: str) -> None:
        """Nobody answered in time: tell the phone, announce ``call.no_answer`` and free the slot.

        Args:
            call_id: The call.
        """
        call = self._active.get(call_id)
        if call is None or call.status != "ringing":
            return
        call.timer = None
        self.devices.send(call.device_id, {"type": "ring_cancelled", "call_id": call_id, "reason": "timeout"})
        self.bus.publish({"type": "call.no_answer", "call_id": call_id, "device_id": call.device_id,
                          "retailer_id": call.retailer_id})
        self._close(call, "no_answer", "no_answer")

    def decline(self, call_id: str, device_id: str, reason: str = "declined") -> bool:
        """The phone declined (or closed its page) while ringing: announce ``call.declined`` and free the slot.

        Args:
            call_id: The call.
            device_id: The phone that sent the decline (must be the one ringing).
            reason: ``declined`` | ``busy`` | ``device_left`` (anything else counts as ``declined``).

        Returns:
            False when the call is not ringing on that phone (ignored).
        """
        call = self._active.get(call_id)
        if call is None or call.status != "ringing" or call.device_id != device_id:
            return False
        reason = reason if reason in DECLINE_REASONS else "declined"
        self.bus.publish({"type": "call.declined", "call_id": call_id, "device_id": device_id,
                          "retailer_id": call.retailer_id, "reason": reason})
        self._close(call, "declined", reason)
        return True

    def device_gone(self, device_id: str) -> None:
        """A phone's presence socket closed: a call still ringing on it is declined (``device_left``).

        A call already in progress keeps running: the voice socket, not the presence socket, carries it.

        Args:
            device_id: The phone.
        """
        for call in list(self._active.values()):
            if call.device_id == device_id and call.status == "ringing":
                self.decline(call.call_id, device_id, "device_left")

    def answer(self, call_id: str, token: str) -> LiveCall | None:
        """Validate the ring token from the voice socket and move the call to ``in_call``.

        Args:
            call_id: The call in the voice socket's path.
            token: The ``token`` query parameter.

        Returns:
            The call, or None when the call is not ringing, the token is wrong, used or expired.
        """
        call = self._active.get(call_id)
        if call is None or call.status != "ringing" or call.token_used or not token:
            return None
        if not hmac.compare_digest(token.encode("utf-8"), call.token.encode("utf-8")):
            return None
        if time.time() > call.expires_at:
            return None
        call.token_used = True
        if call.timer is not None:
            call.timer.cancel()
            call.timer = None
        call.status, call.answered_at, call.answered_monotonic = "in_call", now_iso(), time.monotonic()
        self.devices.set_status(call.device_id, "in_call", call_id)
        log.info("call %s answered by %s", call_id, call.device_id)
        return call

    def attach_task(self, call_id: str, task: asyncio.Task[Any]) -> None:
        """Remember the task running the voice pipeline, so a console hang-up can cancel it.

        Args:
            call_id: The call.
            task: The task running ``run_voice_call``.
        """
        call = self._active.get(call_id)
        if call is not None:
            call.task = task

    # ------------------------------------------------------------------ ending
    def hangup(self, call_id: str) -> bool:
        """Console hang-up: cancel a ringing call now, or cancel the running voice task (it ends gracefully).

        Args:
            call_id: The call.

        Returns:
            True when the call exists (also when it is already over: hang-up is idempotent); False when unknown.
        """
        call = self._active.get(call_id)
        if call is None:
            return self.get(call_id) is not None
        if call.status == "ringing":
            self.devices.send(call.device_id, {"type": "ring_cancelled", "call_id": call_id, "reason": "cancelled"})
            event = self.ended_event(call, "console_hung_up", {"outcome": "CANCELLED_BEFORE_ANSWER",
                                                               "order_id": None, "total_inr": None,
                                                               "duration_s": 0.0})
            self.record_event(call_id, event)
            self.bus.publish(event)
            self._close(call, "ended", "console_hung_up")
        elif call.cancel_reason is None and call.task is not None and not call.task.done():
            # Decision: cancel the voice task once, over on every hang-up request, because a second cancellation
            # aborts the pipeline's graceful ending; a double click, second console or reset is therefore a no-op.
            call.cancel_reason = "console_hung_up"
            call.task.cancel()
        log.info("console hung up call %s", call_id)
        return True

    def record_event(self, call_id: str, event: dict[str, Any]) -> None:
        """Track a call's latest snapshot and its end (reason and summary) from its published events.

        Decision: ``last_event`` keeps the latest snapshot event (started/turn/ended), not captions, so a console
        that connects mid-call can render phase, language, cart and order from one object.

        Args:
            call_id: The call.
            event: The event being published.
        """
        call = self.get(call_id)
        if call is None:
            return
        kind = event.get("type")
        if kind in SNAPSHOT_EVENTS:
            call.last_event = event
        if kind == "call.ended":
            call.ended_published = True
            call.reason = event.get("reason") or call.reason
            if isinstance(event.get("summary"), dict):
                call.summary = event["summary"]

    def ended_event(self, call: LiveCall, reason: str, summary: dict[str, Any] | None = None) -> dict[str, Any]:
        """A ``call.ended`` event built by the server (ring cancelled, or a pipeline that stopped without one).

        It reuses the call's last snapshot when there is one, so the console still sees the final cart and phase.

        Args:
            call: The call.
            reason: ``console_hung_up`` | ``timeout`` | ``error`` | ...
            summary: Summary block; defaults to "no outcome" with the call's duration.

        Returns:
            The event.
        """
        base = dict(call.last_event or {})
        base.update({"type": "call.ended", "call_id": call.call_id, "device_id": call.device_id,
                     "retailer_id": call.retailer_id, "retailer_name": call.retailer_name,
                     "channel": base.get("channel", "voice_ws"), "voice": call.voice, "agent_name": call.agent_name,
                     "user": None, "agent": None, "moves": [], "events": [], "ended": True, "reason": reason,
                     "summary": summary or {"outcome": None, "order_id": None, "total_inr": None,
                                            "duration_s": round(call.duration_s(), 1)},
                     "at": now_iso()})
        return base

    def finish(self, call_id: str, reason: str, summary: dict[str, Any] | None = None) -> LiveCall | None:
        """Mark an in-progress call ended and free its phone and slot (the voice pipeline has stopped).

        Args:
            call_id: The call.
            reason: Fallback end reason when the pipeline did not publish one.
            summary: Fallback summary.

        Returns:
            The call, or None when it was not active.
        """
        call = self._active.get(call_id)
        if call is None:
            return None
        self._close(call, "ended", call.reason or reason, call.summary or summary)
        return call

    def _close(self, call: LiveCall, status: str, reason: str | None, summary: dict[str, Any] | None = None) -> None:
        """Move a call from active to recent and set its phone back to idle.

        Args:
            call: The call.
            status: Final status: ended | declined | no_answer.
            reason: End reason.
            summary: Optional summary block.
        """
        if call.timer is not None:
            call.timer.cancel()
            call.timer = None
        call.status, call.reason, call.ended_at = status, reason, now_iso()
        if summary is not None:
            call.summary = summary
        self._active.pop(call.call_id, None)
        self._recent.appendleft(call)
        device = self.devices.get(call.device_id)
        if device is not None and device.call_id == call.call_id:
            self.devices.set_status(device.device_id, "idle", None)
        log.info("call %s closed: %s (%s)", call.call_id, status, reason)

    def hang_up_all(self) -> list[asyncio.Task[Any]]:
        """Hang up every ringing or running call (demo reset); running pipelines end gracefully on cancellation.

        Returns:
            The voice tasks that were cancelled (the caller may wait for them to store their call logs).
        """
        tasks = [c.task for c in self._active.values() if c.task is not None and not c.task.done()]
        for call in list(self._active.values()):
            self.hangup(call.call_id)
        return tasks

    def clear_recent(self) -> None:
        """Forget finished calls (demo reset)."""
        self._recent.clear()

    def shutdown(self) -> list[asyncio.Task[Any]]:
        """Stop timers and cancel running voice tasks (app shutdown); each task ends its call gracefully.

        Returns:
            The cancelled tasks (the caller may wait for them briefly).
        """
        tasks: list[asyncio.Task[Any]] = []
        for call in list(self._active.values()):
            if call.timer is not None:
                call.timer.cancel()
                call.timer = None
            if call.task is not None and not call.task.done():
                call.cancel_reason = call.cancel_reason or "error"
                call.task.cancel()
                tasks.append(call.task)
        return tasks


@dataclass
class LiveHub:
    """Everything the live routes share: settings, bus, registries, watcher, data accessors and the voice runner.

    Decision: accessors (``repo()``, ``engine()``) over captured objects, because ``console_api`` owns both and
    ``/api/reset`` and tests swap them, so live voice calls always use the same objects as text calls.
    """

    settings: Settings
    bus: EventBus
    devices: DeviceRegistry
    calls: CallRegistry
    watcher: RecordWatcher
    repo: RepoAccessor
    engine: EngineAccessor
    voice_runner: VoiceRunner | None = None
    # Record checks scheduled from synchronous code on the loop (kept referenced until done, so none is collected).
    _background: set[asyncio.Task[None]] = field(default_factory=set, repr=False)

    def notify_retailer(self, retailer_id: str, message: dict[str, Any], *, threadsafe: bool = False) -> None:
        """Push a frame to every phone joined as a retailer (text messages, typing indicator).

        Args:
            retailer_id: The retailer.
            message: The frame.
            threadsafe: True when called from a worker thread (the text message channel answers there).
        """
        if threadsafe:
            self.bus.call_threadsafe(self.devices.send_to_retailer, retailer_id, message)
        else:
            self.devices.send_to_retailer(retailer_id, message)

    def retailer_busy(self, retailer_id: str) -> bool:
        """Whether a retailer has a call ringing or in progress (outreach does not message them meanwhile).

        Returns a best-effort answer from any thread (a read of the registry; no state changes).

        Args:
            retailer_id: The retailer.

        Returns:
            True when a live call for the retailer is ringing or in progress.
        """
        return any(c.retailer_id == retailer_id and c.status in ("ringing", "in_call") for c in self.calls.active())

    def publish_call_event(self, event: dict[str, Any], *, threadsafe: bool = False) -> None:
        """Publish an event, then a ``records.changed`` notice when the call created new records.

        From a worker thread (``threadsafe``, console text calls) the record check runs right here. On the event
        loop it never does: the check is scheduled in a worker thread and its notice follows when it is done
        (voice calls use :meth:`publish_call_event_async`, which awaits it so the notice keeps its place).

        Args:
            event: Any bus event (call events are also checked for new records).
            threadsafe: True when called from a worker thread (console text calls run in the thread pool).
        """
        publish = self.bus.publish_threadsafe if threadsafe else self.bus.publish
        publish(event)
        if event.get("type") not in SNAPSHOT_EVENTS:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        if threadsafe or loop is None:
            self._announce_records(event, self._record_changes(event), publish)
            return
        task = loop.create_task(self._announce_records_async(event))
        self._background.add(task)
        task.add_done_callback(self._background.discard)

    async def publish_call_event_async(self, event: dict[str, Any]) -> None:
        """Publish an event from the event loop, then its ``records.changed`` notice, without blocking the loop.

        Decision: run the record check (an SQL query) in a worker thread and await it, over running it on the loop,
        because every live call's audio shares this loop; awaiting keeps each notice right after its own event.

        Args:
            event: Any bus event.
        """
        self.bus.publish(event)
        if event.get("type") in SNAPSHOT_EVENTS:
            await self._announce_records_async(event)

    async def _announce_records_async(self, event: dict[str, Any]) -> None:
        """Check the event's call for new records in a worker thread, then publish the notice on the loop.

        Args:
            event: A call snapshot event.
        """
        self._announce_records(event, await asyncio.to_thread(self._record_changes, event), self.bus.publish)

    def _record_changes(self, event: dict[str, Any]) -> list[str] | None:
        """The record kinds the event's call created since the last check (blocking: runs SQL).

        Args:
            event: A call event.

        Returns:
            New kinds, or None when the check failed (logged; a notice must never break a call).
        """
        try:
            return self.watcher.changes(self.repo(), event)
        except Exception:  # noqa: BLE001 - a notice must never break a call
            log.exception("could not check new records for %s", event.get("call_id"))
            return None

    @staticmethod
    def _announce_records(event: dict[str, Any], kinds: list[str] | None,
                          publish: Callable[[dict[str, Any]], None]) -> None:
        """Publish ``records.changed`` when the check found new kinds.

        Args:
            event: The call event that was checked.
            kinds: New kinds (None or empty: nothing to announce).
            publish: The bus publisher for the current thread.
        """
        if kinds:
            publish({"type": "records.changed", "kinds": kinds, "call_id": event.get("call_id")})

    def voice_event_sink(self, call: LiveCall) -> Callable[[dict[str, Any]], Awaitable[None]]:
        """The ``on_event`` callback handed to the voice pipeline for one call.

        It stamps the device ID, tracks the call's latest snapshot and end, publishes to the bus (plus
        ``records.changed`` when needed) and forwards ``call.ended`` to the phone for its summary screen.

        Args:
            call: The live call.

        Returns:
            An async callback that never raises (a publishing failure must not end a live call).
        """
        async def on_event(event: dict[str, Any]) -> None:
            """Publish one event of the running voice call.

            Args:
                event: An event from the voice pipeline (``call.started``, ``call.caption``, ``call.turn``, ...).
            """
            try:
                if not isinstance(event, dict) or not event.get("type"):
                    return
                event = {**event}
                event.setdefault("device_id", call.device_id)
                self.calls.record_event(call.call_id, event)
                await self.publish_call_event_async(event)
                if event["type"] == "call.ended":
                    self.devices.send(call.device_id, {"type": "call_event", "event": event})
            except Exception:  # noqa: BLE001 - see the docstring
                log.exception("live event of call %s could not be published", call.call_id)

        return on_event

    def on_runner_done(self, call: LiveCall, task: asyncio.Task[Any]) -> None:
        """Done-callback of the voice task: end the call with the right reason however the pipeline stopped.

        Decision: a done-callback, over clean-up in the socket handler's ``finally``, because it runs once the
        pipeline has truly finished, even if the handler was cancelled first, so the console never sees two endings.

        Args:
            call: The call.
            task: The finished task.
        """
        summary: dict[str, Any] | None = None
        if task.cancelled():
            reason = call.cancel_reason or "console_hung_up"
        elif (exc := task.exception()) is not None:
            log.error("voice call %s failed: %s", call.call_id, type(exc).__name__, exc_info=exc)
            reason = "error"
        else:
            result = task.result()
            summary = result if isinstance(result, dict) else None
            reason = str((summary or {}).get("reason") or "agent_closed")
        self.end_voice_call(call, reason, summary)

    def end_voice_call(self, call: LiveCall, reason: str, summary: dict[str, Any] | None = None) -> None:
        """Close a voice call: publish ``call.ended`` if the pipeline did not, tell the phone, free the slot.

        Args:
            call: The call.
            reason: End reason used when the pipeline published none.
            summary: Summary used when the pipeline published none.
        """
        if self.calls.get(call.call_id) is None or call.status not in ("ringing", "in_call"):
            return
        if not call.ended_published:
            event = self.calls.ended_event(call, reason, summary)
            self.calls.record_event(call.call_id, event)
            self.publish_call_event(event)
            self.devices.send(call.device_id, {"type": "call_event", "event": event})
        self.calls.finish(call.call_id, reason, summary)

    async def reset(self, wipe: Callable[[], None] | None = None) -> None:
        """Demo reset: hang up live calls, let their pipelines finish, wipe the data, forget recent calls.

        Joined phones stay joined (a data reset must not force every phone to rejoin). Afterwards every console is
        told to refetch all records (``records.changed`` with every record kind).

        Decision: hang up and wait (up to ``RESET_WAIT_S``) for the voice pipelines before wiping, over wiping first,
        because a pipeline that ends after the wipe would write its call log into the fresh demo data.

        Args:
            wipe: Blocking function that re-seeds the database (run in a worker thread); None = registries only.
        """
        tasks = self.calls.hang_up_all()
        if tasks:
            await asyncio.wait(tasks, timeout=RESET_WAIT_S)
        if wipe is not None:
            await asyncio.to_thread(wipe)
        self.calls.clear_recent()
        self.watcher.clear()
        self.bus.publish({"type": "records.changed", "kinds": list(RECORD_KINDS)})


def build_hub(settings: Settings, repo: RepoAccessor, engine: EngineAccessor,
              voice_runner: VoiceRunner | None = None) -> LiveHub:
    """Wire a bus, both registries and a record watcher into a hub.

    Args:
        settings: Settings.
        repo: Repository accessor.
        engine: Engine accessor.
        voice_runner: Voice pipeline entry point (None = import ``run_voice_call`` lazily when a call is answered).

    Returns:
        The hub.
    """
    bus = EventBus()
    devices = DeviceRegistry(bus, repo, max_devices_per_ip=settings.web.max_devices_per_ip)
    calls = CallRegistry(bus, devices, repo, settings)
    return LiveHub(settings=settings, bus=bus, devices=devices, calls=calls, watcher=RecordWatcher(), repo=repo,
                   engine=engine, voice_runner=voice_runner)
