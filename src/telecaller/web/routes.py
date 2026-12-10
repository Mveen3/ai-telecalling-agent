"""HTTP and WebSocket endpoints of the hosted demo: sign-in, public data, phone presence, ringing, voice, live feed.

Endpoints (shapes are fixed by the shared live-demo contract; the pages in ``ui/`` use only these):
* ``/api/auth/me``, ``/api/auth/login``, ``/api/auth/logout``: the Marico sign-in (see ``web.auth``);
* ``/api/public/config``, ``/api/public/retailers``, ``/health`` (and ``/healthz``): no sign-in (synthetic data and
  settings only);
* ``/api/live/devices``, ``/api/live/calls``, ``POST /api/live/call``, ``POST /api/live/hangup/{call_id}``: the
  console's live controls (signed in when sign-in is enabled);
* ``/ws/device``: a phone's presence (welcome, ring, ring_cancelled, call_event, ping);
* ``/ws/voice/{call_id}?token=...``: the answered call's audio, run by the voice pipeline;
* ``/ws/console``: the console's live feed (hello snapshot, then every bus event, ping every ~20 s).

What this module must never do: run conversation logic (the voice pipeline and the dialogue engine do), trust the
console's request for anything compliance-related (the registry re-checks do-not-call), or log ring tokens,
passcodes or cookies.

Decision: custom close codes after accepting the socket (4401 bad ring token or no sign-in, 4404 unknown retailer),
over rejecting the handshake, because a browser sees a custom code only after a completed handshake (else 1006).
REQ: FR-01 (initiate an outbound conversation), FC-01 (two-way voice), FR-11/FC-11 (live order record), DL-A,
E02/CS16 (do-not-call never dialled).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from collections.abc import Awaitable, Callable
from functools import partial
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, WebSocket
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from starlette.requests import HTTPConnection
from starlette.websockets import WebSocketState

from telecaller.dialogue.templates import LANGUAGE_CODES
from telecaller.web import auth
from telecaller.web.presence import Device, LiveCallError, LiveHub, VoiceRunner

log = logging.getLogger("telecaller.web.routes")

#: Seconds between application-level pings on the presence and console sockets.
#: Decision: an app-level ``{"type": "ping"}`` every ~20 s in addition to uvicorn's protocol pings, because browser
#: JavaScript cannot see protocol pings, and the pages need a heartbeat to notice a dead connection and reconnect.
PING_INTERVAL_S = 20.0
#: Extra seconds the voice pipeline gets beyond ``web.max_call_seconds`` before the backstop cancels it.
RUNNER_GRACE_S = 30.0
#: Seconds to wait for a cancelled pipeline to finish its graceful ending.
RUNNER_CANCEL_WAIT_S = 5.0

router = APIRouter()


def _hub(conn: HTTPConnection) -> LiveHub:
    """The app's live hub (set by ``telecaller.web.main.create_app``).

    Args:
        conn: Request or WebSocket.

    Returns:
        The hub.
    """
    return conn.app.state.live


def load_voice_runner() -> VoiceRunner:
    """Import the voice pipeline's entry point on first use.

    Decision: a lazy import, over a module-level one, because the voice pipeline pulls in Pipecat; the console and
    tests start without it, and a broken pipeline import fails one call ("error") instead of the whole service.

    Returns:
        ``telecaller.channels.voice_ws.run_voice_call``.
    """
    from telecaller.channels.voice_ws import run_voice_call

    return run_voice_call


# ------------------------------------------------------------------------------------------ sign-in
class LoginBody(BaseModel):
    """The sign-in form: the shared Marico passcode."""

    passcode: str = Field(max_length=256)


@router.get("/api/auth/me")
async def auth_me(request: Request) -> dict[str, Any]:
    """Who is calling: whether sign-in is required and whether this browser is signed in.

    With sign-in disabled (no ``CONSOLE_PASSCODE``) everybody counts as the Marico team.

    Args:
        request: The request (session cookie).

    Returns:
        ``{"authenticated", "auth_required", "role"}``.
    """
    role = auth.session_role(request)
    return {"authenticated": role is not None, "auth_required": auth.auth_required(), "role": role}


@router.post("/api/auth/login")
async def auth_login(request: Request, body: LoginBody) -> JSONResponse:
    """Check the shared passcode and set the signed session cookie.

    Args:
        request: The request (client IP for the rate limit, scheme for the Secure flag).
        body: The passcode.

    Returns:
        200 ``{"ok": true}`` with the cookie; 401 wrong passcode; 429 after 10 failures in 10 minutes.
    """
    if not auth.auth_required():
        return JSONResponse({"ok": True, "auth_required": False})
    ip = auth.client_ip(request)
    wait = auth.LIMITER.retry_after(ip)
    if wait:
        return JSONResponse({"detail": "too many attempts, try again later"}, status_code=429,
                            headers={"Retry-After": str(wait)})
    if not auth.check_passcode(body.passcode):
        auth.LIMITER.record_failure(ip)
        log.warning("failed console sign-in from %s", ip)
        return JSONResponse({"detail": "wrong passcode"}, status_code=401)
    auth.LIMITER.reset(ip)
    response = JSONResponse({"ok": True})
    auth.set_session_cookie(response, request, _hub(request).settings.web.session_hours)
    return response


@router.post("/api/auth/logout")
async def auth_logout(request: Request) -> JSONResponse:
    """Sign out (clear the cookie).

    Args:
        request: The request.

    Returns:
        ``{"ok": true}``.
    """
    response = JSONResponse({"ok": True})
    auth.clear_session_cookie(response, request)
    return response


# ------------------------------------------------------------------------------------------ public data
@router.get("/api/public/config")
async def public_config(request: Request) -> dict[str, Any]:
    """Settings the pages need: voices, languages, clocks, ring timeout and whether sign-in is required.

    Args:
        request: The request.

    Returns:
        The public configuration (no secrets).
    """
    h = _hub(request)
    s = h.settings
    voices = [{"id": vid, "label": p.label, "gender": p.gender, "agent_name": p.agent_name}
              for vid, p in s.tts.voices.items()]
    return {"voices": voices, "default_voice": s.tts.default_voice, "languages": dict(LANGUAGE_CODES),
            "demo_clock": s.demo_clock.isoformat(), "as_of": s.as_of_date.isoformat(),
            "ring_timeout_s": h.calls.ring_timeout_s, "auth_required": auth.auth_required()}


@router.get("/api/public/retailers")
def public_retailers(request: Request) -> list[dict[str, Any]]:
    """Every dataset retailer for the phone's "join as" picker (do-not-call retailers included and flagged).

    A plain function (run in the thread pool) because it reads the do-not-call list for 100 retailers.

    Args:
        request: The request.

    Returns:
        ``[{"retailer_id", "name", "city", "state", "language", "language_code", "do_not_call", "segment"}]``.
    """
    repo = _hub(request).repo()
    return [{"retailer_id": r.retailer_id, "name": r.retailer_name, "city": r.city, "state": r.state,
             "language": r.preferred_language, "language_code": LANGUAGE_CODES.get(r.preferred_language, "hi-IN"),
             "do_not_call": repo.is_do_not_call(r.retailer_id), "segment": r.retailer_segment}
            for r in repo.retailers()]


@router.get("/health")
@router.get("/healthz")
async def healthz() -> dict[str, bool]:
    """Liveness probe: ``/health`` on Cloud Run, ``/healthz`` locally.

    Decision: serve both paths, because Cloud Run's front end reserves some URL paths that end in "z" and answers
    ``/healthz`` with its own 404 before the request reaches the container (seen on the first deployment).

    Returns:
        ``{"ok": true}``.
    """
    return {"ok": True}


# ------------------------------------------------------------------------------------------ live controls
class CallRequest(BaseModel):
    """The console's "Call" button: which phone to ring, with which agent voice, and whether to override warnings."""

    device_id: str = Field(min_length=1, max_length=64)
    voice: str | None = Field(default=None, max_length=32)
    # True after the operator saw the pre-call warnings and chose "Call anyway" (E03; recorded as audit flags).
    override: bool = False


@router.get("/api/live/devices", dependencies=[Depends(auth.require_marico)])
async def live_devices(request: Request) -> list[dict[str, Any]]:
    """Phones currently joined.

    Args:
        request: The request.

    Returns:
        DeviceViews.
    """
    return _hub(request).devices.views()


@router.get("/api/live/calls", dependencies=[Depends(auth.require_marico)])
async def live_calls(request: Request) -> dict[str, list[dict[str, Any]]]:
    """Calls ringing or in progress, and recent ones.

    Args:
        request: The request.

    Returns:
        ``{"active": [CallView], "recent": [CallView]}``.
    """
    return _hub(request).calls.views()


@router.post("/api/live/call", dependencies=[Depends(auth.require_marico)])
async def live_call(request: Request, body: CallRequest) -> dict[str, Any]:
    """Ring a joined phone.

    Args:
        request: The request.
        body: Device and voice.

    Returns:
        ``{"call_id", "status": "ringing", "voice", "expires_in", "audit_flags"}``.

    Raises:
        HTTPException: 403 do-not-call or outside calling hours, 404 unknown device, 409 busy / too many calls /
            ``precall_warning`` (with ``warnings``: the console asks the operator, then retries with ``override``),
            422 unknown voice; each with ``{"detail": {"reason": ...}}``.
    """
    h = _hub(request)
    try:
        call = h.calls.ring(body.device_id, body.voice, override=body.override)
    except LiveCallError as exc:
        raise HTTPException(exc.status_code, detail={"reason": exc.reason, **exc.extra}) from exc
    return {"call_id": call.call_id, "status": call.status, "voice": call.voice, "expires_in": h.calls.ring_timeout_s,
            "audit_flags": call.audit_flags}


@router.post("/api/live/hangup/{call_id}", dependencies=[Depends(auth.require_marico)])
async def live_hangup(request: Request, call_id: str) -> dict[str, bool]:
    """Hang up from the console: cancels a ringing call, or ends a call in progress gracefully.

    Args:
        request: The request.
        call_id: The call.

    Returns:
        ``{"ok": true}`` (also for a call that is already over).

    Raises:
        HTTPException: 404 for an unknown call.
    """
    if not _hub(request).calls.hangup(call_id):
        raise HTTPException(404, detail={"reason": "unknown_call"})
    return {"ok": True}


# ------------------------------------------------------------------------------------------ socket helpers
async def _send(websocket: WebSocket, message: dict[str, Any]) -> None:
    """Send one JSON text frame (non-JSON values such as dates become strings).

    Args:
        websocket: The socket.
        message: The message.
    """
    await websocket.send_text(json.dumps(message, ensure_ascii=False, default=str))


async def _read_json(websocket: WebSocket, on_message: Callable[[dict[str, Any]], None]) -> None:
    """Read frames until the client disconnects; JSON objects go to ``on_message``, anything else is ignored.

    Args:
        websocket: The socket.
        on_message: Handler for each JSON object.
    """
    while True:
        message = await websocket.receive()
        if message["type"] == "websocket.disconnect":
            return
        text = message.get("text")
        if text is None:
            continue
        try:
            data = json.loads(text)
        except ValueError:
            continue
        if isinstance(data, dict):
            on_message(data)


async def _write_queue(websocket: WebSocket, get: Callable[[], Awaitable[dict[str, Any]]]) -> None:
    """Send queued messages as they come; send ``{"type": "ping"}`` after ``PING_INTERVAL_S`` of silence.

    Args:
        websocket: The socket.
        get: Awaitable getter of the next message (a device outbox or a bus subscription).
    """
    interval = PING_INTERVAL_S
    while True:
        try:
            message = await asyncio.wait_for(get(), timeout=interval)
        except TimeoutError:
            message = {"type": "ping"}
        await _send(websocket, message)


def _consume_result(task: asyncio.Task[Any]) -> None:
    """Done-callback that retrieves a helper task's exception (a closed socket is normal, not an error to report).

    Args:
        task: The finished task.
    """
    if not task.cancelled() and task.exception() is not None:
        log.debug("socket helper ended: %s", type(task.exception()).__name__)


async def _pump(reader: Awaitable[None], writer: Awaitable[None]) -> None:
    """Run a socket's reader and writer together until either ends (disconnect or failed send).

    Decision: two tasks and ``FIRST_COMPLETED``, over one loop polling receive with a timeout, because the reader
    must notice a disconnect at once while the writer blocks on its queue, and a failed send must end it too.

    Args:
        reader: Coroutine reading the socket.
        writer: Coroutine writing to the socket.
    """
    tasks = [asyncio.ensure_future(reader), asyncio.ensure_future(writer)]
    for t in tasks:
        t.add_done_callback(_consume_result)
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for t in tasks:
            t.cancel()


async def _close(websocket: WebSocket, code: int, reason: str = "") -> None:
    """Close a socket if it is still open (ignores a client that already went away).

    Args:
        websocket: The socket.
        code: WebSocket close code.
        reason: Short close reason.
    """
    if websocket.application_state == WebSocketState.CONNECTED and websocket.client_state == WebSocketState.CONNECTED:
        with contextlib.suppress(Exception):
            await websocket.close(code=code, reason=reason)


# ------------------------------------------------------------------------------------------ phone presence
def _on_device_message(h: LiveHub, device: Device, data: dict[str, Any]) -> None:
    """Handle one message from a phone: ``decline`` (while ringing) or ``pong``.

    Args:
        h: The hub.
        device: The phone.
        data: The message.
    """
    device.last_seen = time.monotonic()
    if data.get("type") == "decline":
        h.calls.decline(str(data.get("call_id") or ""), device.device_id, str(data.get("reason") or "declined"))


@router.websocket("/ws/device")
async def device_socket(websocket: WebSocket, retailer_id: str = "", label: str | None = None) -> None:
    """A phone's presence: join as a retailer, wait for rings, decline, receive the call summary.

    No sign-in: the phone page is public and shows synthetic retailer data only. Unknown retailer: close 4404.
    A full registry, or a client address already holding ``web.max_devices_per_ip`` phones: close 1013.

    Args:
        websocket: The socket.
        retailer_id: Dataset retailer ID (query parameter), e.g. ``R059``.
        label: Optional free-text label for the console (query parameter).
    """
    h = _hub(websocket)
    await websocket.accept()
    try:
        device = h.devices.join(retailer_id.strip().upper(), label, client_ip=auth.client_ip(websocket))
    except KeyError:
        await _close(websocket, 4404, "unknown retailer")
        return
    except LiveCallError as exc:
        await _close(websocket, 1013, exc.reason)  # 1013 = try again later
        return
    try:
        await _send(websocket, {"type": "welcome", "device_id": device.device_id,
                                "retailer": h.devices.retailer_card(device.retailer_id)})
        await _pump(_read_json(websocket, partial(_on_device_message, h, device)),
                    _write_queue(websocket, device.outbox.get))
    finally:
        # Synchronous clean-up: it must complete even while this handler is being cancelled.
        h.calls.device_gone(device.device_id)
        h.devices.leave(device.device_id)


# ------------------------------------------------------------------------------------------ voice
@router.websocket("/ws/voice/{call_id}")
async def voice_socket(websocket: WebSocket, call_id: str, token: str = "") -> None:
    """The answered call: validate the ring token, then hand the socket to the voice pipeline.

    The pipeline (``run_voice_call``) publishes the call's events through the hub's ``on_event`` sink; the
    registry tracks the task so the console can hang up; a backstop cancels a pipeline that overruns
    ``web.max_call_seconds`` (plus a grace period) so a stuck call can never hold a call slot forever.

    Args:
        websocket: The socket (no cookie: the single-use ring token is the credential).
        call_id: The ringing call.
        token: Ring token from the ring message (query parameter).
    """
    h = _hub(websocket)
    await websocket.accept()
    call = h.calls.answer(call_id, token)
    if call is None:
        await _close(websocket, 4401, "invalid or expired ring token")
        return
    try:
        runner = h.voice_runner or load_voice_runner()
    except Exception:  # noqa: BLE001 - any import failure of the pipeline ends this one call, not the service
        log.exception("voice pipeline unavailable for call %s", call.call_id)
        h.end_voice_call(call, "error")
        await _close(websocket, 1011, "voice pipeline unavailable")
        return
    task = asyncio.create_task(
        runner(websocket, engine=h.engine(), settings=h.settings, retailer_id=call.retailer_id, call_id=call.call_id,
               voice=call.voice, on_event=h.voice_event_sink(call), max_seconds=h.calls.max_call_seconds,
               audit_flags=list(call.audit_flags)),
        name=f"voice-{call.call_id}")
    h.calls.attach_task(call.call_id, task)
    task.add_done_callback(partial(h.on_runner_done, call))
    try:
        done, _ = await asyncio.wait({task}, timeout=h.calls.max_call_seconds + RUNNER_GRACE_S)
        if not done:
            log.warning("call %s overran its time limit; stopping the pipeline", call.call_id)
            call.cancel_reason = "timeout"
            task.cancel()
            await asyncio.wait({task}, timeout=RUNNER_CANCEL_WAIT_S)
    except asyncio.CancelledError:
        # The server is shutting down (or the test client left): stop the pipeline too; it ends the call itself.
        call.cancel_reason = call.cancel_reason or "error"
        task.cancel()
        raise
    failed = task.done() and not task.cancelled() and task.exception() is not None
    await _close(websocket, 1011 if failed else 1000)


# ------------------------------------------------------------------------------------------ console feed
@router.websocket("/ws/console")
async def console_socket(websocket: WebSocket) -> None:
    """The console's live feed: a hello snapshot (devices and calls), then every bus event.

    Signed-in browsers only when sign-in is enabled (close 4401 otherwise).

    Args:
        websocket: The socket.
    """
    h = _hub(websocket)
    await websocket.accept()
    if not auth.websocket_allowed(websocket):
        await _close(websocket, 4401, "sign in required")
        return
    # Subscribe before taking the snapshot, so no event published in between is lost (a duplicate is harmless:
    # every event carries full state).
    sub = h.bus.subscribe()
    try:
        await _send(websocket, {"type": "hello", "devices": h.devices.views(), "calls": h.calls.views()})
        await _pump(_read_json(websocket, lambda _data: None), _write_queue(websocket, sub.get))
    finally:
        sub.close()
