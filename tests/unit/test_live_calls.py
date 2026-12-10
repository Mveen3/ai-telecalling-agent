"""Hosted-demo live calls (``telecaller.web``): presence, ringing, voice hand-off, hang-up, reset and pages.

Covered: phone presence, ringing, decline, ring timeout, the do-not-call and capacity guards, the voice-socket
hand-off, console hang-up, public data, text-call snapshots, the demo reset and the pages.

Everything runs offline. Starlette's TestClient drives HTTP and WebSockets on ONE event loop only inside
``with TestClient(app)`` (outside it every socket gets its own loop, which would break the shared registries), and
a fake voice runner stands in for the Pipecat pipeline (injected through ``create_app(voice_runner=...)``, which
lands in ``app.state.live.voice_runner``).
REQ: FR-01, FC-01, FC-11, DL-A, E02, CS16.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import anyio
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.testclient import WebSocketTestSession
from starlette.websockets import WebSocketDisconnect

from telecaller.data.repository import SQLiteRepository
from tests.conftest import WORKBOOK

#: Longest wait for one WebSocket message before a test fails (instead of hanging forever).
RECV_TIMEOUT_S = 5.0
#: Keyword arguments the voice pipeline entry point receives (shared live-demo contract).
RUNNER_KWARGS = {"engine", "settings", "retailer_id", "call_id", "voice", "on_event", "max_seconds", "audit_flags"}


# ------------------------------------------------------------------------------------------ helpers
class FakeRunner:
    """Stand-in for ``telecaller.channels.voice_ws.run_voice_call`` with the same signature and end behaviour.

    It records its keyword arguments, sends the voice hello, publishes ``call.started``, then waits for the phone's
    ``hangup`` message (ends with ``retailer_hung_up``) or for cancellation by a console hang-up (publishes
    ``call.ended``, sends ``end`` with ``console_hung_up`` and re-raises, as the contract requires).
    """

    def __init__(self) -> None:
        """Start with no recorded calls."""
        self.calls: list[dict[str, Any]] = []
        self.cancelled: list[str] = []

    async def __call__(self, websocket: Any, **kwargs: Any) -> dict[str, Any]:
        """Play one call on an already accepted socket.

        Args:
            websocket: The accepted voice WebSocket.
            **kwargs: The contract's keyword arguments (engine, settings, retailer_id, call_id, voice, on_event,
                max_seconds).

        Returns:
            The final summary with its ``reason``.
        """
        self.calls.append(kwargs)
        call_id, on_event = kwargs["call_id"], kwargs["on_event"]
        await websocket.send_json({"type": "hello", "in_rate": 16000, "out_rate": 24000, "agent_name": "Test",
                                   "voice": kwargs["voice"]})
        await on_event({"type": "call.started", "call_id": call_id, "retailer_id": kwargs["retailer_id"],
                        "channel": "voice_ws", "ended": False})
        summary = {"outcome": "NO_ORDER", "order_id": None, "total_inr": None, "duration_s": 0.1}
        try:
            while True:
                message = await websocket.receive()
                if message["type"] == "websocket.disconnect":
                    return {"reason": "retailer_hung_up", **summary}
                if json.loads(message.get("text") or "{}").get("type") == "hangup":
                    break
        except asyncio.CancelledError:
            self.cancelled.append(call_id)
            await on_event({"type": "call.ended", "call_id": call_id, "ended": True, "reason": "console_hung_up",
                            "summary": summary})
            await websocket.send_json({"type": "end", "reason": "console_hung_up", "summary": summary})
            raise
        await on_event({"type": "call.ended", "call_id": call_id, "ended": True, "reason": "retailer_hung_up",
                        "summary": summary})
        await websocket.send_json({"type": "end", "reason": "retailer_hung_up", "summary": summary})
        return {"reason": "retailer_hung_up", **summary}


class SlowEndingRunner(FakeRunner):
    """A fake voice runner whose graceful ending on cancellation takes time, like the real pipeline's.

    ``run_voice_call`` reacts to a console hang-up (task cancellation) by awaiting several steps: the engine lock
    (an LLM turn may still be running), storing the call log, sending ``end`` and stopping the Pipecat worker. This
    runner models those awaits with one ``asyncio.sleep`` and records whether the ending ran to completion.
    """

    def __init__(self, ending_s: float = 0.4) -> None:
        """Start with no finished endings.

        Args:
            ending_s: How long the graceful ending takes.
        """
        super().__init__()
        self.ending_s = ending_s
        self.ended_gracefully: list[str] = []

    async def __call__(self, websocket: Any, **kwargs: Any) -> dict[str, Any]:
        """Run until cancelled, then end gracefully (slowly) and re-raise, as the runner contract requires.

        Args:
            websocket: The accepted voice WebSocket.
            **kwargs: The contract's keyword arguments.

        Returns:
            Never returns normally (the call only ends by cancellation in these tests).
        """
        self.calls.append(kwargs)
        call_id, on_event = kwargs["call_id"], kwargs["on_event"]
        await websocket.send_json({"type": "hello", "in_rate": 16000, "out_rate": 24000, "agent_name": "Test",
                                   "voice": kwargs["voice"]})
        await on_event({"type": "call.started", "call_id": call_id, "retailer_id": kwargs["retailer_id"],
                        "channel": "voice_ws", "ended": False})
        summary = {"outcome": "LOG_STORED", "order_id": None, "total_inr": None, "duration_s": 0.1}
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            self.cancelled.append(call_id)
            await asyncio.sleep(self.ending_s)  # engine lock, call log, end message, pipeline stop
            await on_event({"type": "call.ended", "call_id": call_id, "ended": True, "reason": "console_hung_up",
                            "summary": summary})
            await websocket.send_json({"type": "end", "reason": "console_hung_up", "summary": summary})
            self.ended_gracefully.append(call_id)
            raise
        raise AssertionError("unreachable")


def make_app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
             runner: FakeRunner | None = None) -> tuple[FastAPI, SQLiteRepository]:
    """The hosted-demo app on a fresh database, with a fake voice runner.

    ``console_api.REPO`` / ``ENGINE`` / ``TEXT_CALLS`` are monkeypatched first, so the engine that ``create_app``
    installs is restored after the test.

    Args:
        tmp_path: Temporary directory for the database.
        monkeypatch: pytest monkeypatch.
        runner: Voice runner (default: a new ``FakeRunner``).

    Returns:
        The app and its repository (close the repository after the test).
    """
    import telecaller.api.console_api as api
    from telecaller.web import main

    repo = SQLiteRepository(tmp_path / "web.db", WORKBOOK)
    monkeypatch.setattr(api, "REPO", repo)
    monkeypatch.setattr(api, "ENGINE", api.ENGINE)
    monkeypatch.setattr(api, "TEXT_CALLS", {})
    return main.create_app(voice_runner=runner or FakeRunner()), repo


def recv(ws: WebSocketTestSession, timeout: float = RECV_TIMEOUT_S) -> dict[str, Any]:
    """The next JSON message from a test WebSocket; fails after ``timeout`` instead of blocking forever.

    Decision: read the receive stream through the session's portal with ``anyio.fail_after``, over
    ``ws.receive_json()``, because that has no timeout and a missing event would hang the suite.

    It relies on Starlette's (pinned) TestClient internals ``portal`` and ``_send_rx``.

    Args:
        ws: The test WebSocket session.
        timeout: Seconds to wait.

    Returns:
        The decoded message.

    Raises:
        WebSocketDisconnect: When the server closed the socket (``.code`` holds the close code).
        TimeoutError: When nothing arrived in time.
    """
    async def get() -> dict[str, Any]:
        """Await one message under a deadline.

        Returns:
            The raw ASGI message.
        """
        with anyio.fail_after(timeout):
            return await ws._send_rx.receive()

    message = ws.portal.call(get)
    if message["type"] == "websocket.close":
        raise WebSocketDisconnect(code=message.get("code", 1000), reason=message.get("reason") or "")
    return json.loads(message["text"])


def next_event(ws: WebSocketTestSession, kind: str, timeout: float = RECV_TIMEOUT_S) -> dict[str, Any]:
    """Skip messages (pings, device status, other events) until one of the given type arrives.

    Args:
        ws: The test WebSocket session.
        kind: Wanted ``type``.
        timeout: Seconds to wait for each message.

    Returns:
        The first message of that type.
    """
    while True:
        message = recv(ws, timeout)
        if message.get("type") == kind:
            return message


def join(client: TestClient, retailer_id: str = "R059") -> Any:
    """Open a phone's presence socket (use it as a context manager).

    Args:
        client: The test client.
        retailer_id: Dataset retailer to join as.

    Returns:
        The WebSocket session context manager.
    """
    return client.websocket_connect(f"/ws/device?retailer_id={retailer_id}&label=test")


def place_call(client: TestClient, device_id: str, voice: str | None = None, *, override: bool = False) -> Any:
    """Press "Call" in the console ("Call anyway" when ``override`` is set).

    Args:
        client: The test client.
        device_id: The phone to ring.
        voice: Optional voice preset.
        override: Confirm the call despite pre-call warnings (E03).

    Returns:
        The HTTP response.
    """
    body: dict[str, Any] = {"device_id": device_id}
    if voice is not None:
        body["voice"] = voice
    if override:
        body["override"] = True
    return client.post("/api/live/call", json=body)


@pytest.fixture()
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    """A started hosted-demo app (lifespan run, so the bus is bound to the test loop) on a fresh database.

    Args:
        tmp_path: Temporary directory.
        monkeypatch: pytest monkeypatch.

    Yields:
        The test client; ``client.app.state.live`` is the hub and its ``voice_runner`` the ``FakeRunner``.
    """
    app, repo = make_app(tmp_path, monkeypatch)
    with TestClient(app) as c:
        yield c
    repo.close()


# ------------------------------------------------------------------------------------------ presence
def test_FR01_device_join_welcome_and_console_presence(client: TestClient) -> None:
    """A phone joins as a retailer (ID case-insensitive): welcome card; the console sees it join and leave."""
    with client.websocket_connect("/ws/console") as console:
        hello = recv(console)
        assert hello == {"type": "hello", "devices": [], "calls": {"active": [], "recent": []}}
        with join(client, "r059") as device:
            welcome = recv(device)
            assert welcome["type"] == "welcome" and welcome["device_id"].startswith("dev-")
            assert welcome["retailer"]["retailer_id"] == "R059" and welcome["retailer"]["do_not_call"] is False
            joined = next_event(console, "device.joined")["device"]
            assert joined["device_id"] == welcome["device_id"] and joined["status"] == "idle"
            assert joined["label"] == "test"
            assert [d["device_id"] for d in client.get("/api/live/devices").json()] == [welcome["device_id"]]
        assert next_event(console, "device.left")["device"]["device_id"] == welcome["device_id"]
    assert client.get("/api/live/devices").json() == []


def test_D26_unknown_retailer_device_closes_4404(client: TestClient) -> None:
    """Joining as a retailer that is not in the dataset is refused with close code 4404."""
    with join(client, "R999") as device, pytest.raises(WebSocketDisconnect) as exc:
        recv(device)
    assert exc.value.code == 4404


# ------------------------------------------------------------------------------------------ ringing
def test_FR01_call_rings_phone_and_decline_reaches_console(client: TestClient) -> None:
    """Call -> ring (single-use token, caller line, chosen voice) -> decline -> ``call.declined``; phone idle again."""
    agent = client.app.state.live.settings.tts.preset("aditya").agent_name
    with client.websocket_connect("/ws/console") as console, join(client) as device:
        recv(console)
        device_id = recv(device)["device_id"]
        r = place_call(client, device_id, "aditya")
        assert r.status_code == 200 and r.json()["status"] == "ringing"
        call_id = r.json()["call_id"]
        ring = next_event(device, "ring")
        assert ring["call_id"] == call_id and len(ring["token"]) == 64 and ring["voice"] == "aditya"
        assert ring["agent_name"] == agent and ring["caller"].startswith("Marico") and ring["expires_in"] > 0
        assert next_event(console, "call.ringing")["device_id"] == device_id
        device.send_json({"type": "decline", "call_id": call_id, "reason": "declined"})
        declined = next_event(console, "call.declined")
        assert declined["call_id"] == call_id and declined["reason"] == "declined"
        calls = client.get("/api/live/calls").json()
        assert calls["active"] == [] and calls["recent"][0]["status"] == "declined"
        assert client.get("/api/live/devices").json()[0]["status"] == "idle"


def test_D26_ring_timeout_publishes_no_answer_and_expires_token(client: TestClient) -> None:
    """Nobody answers: the phone gets ``ring_cancelled`` (timeout), the console ``call.no_answer``; token is dead."""
    client.app.state.live.calls.ring_timeout_s = 0.2
    with client.websocket_connect("/ws/console") as console, join(client) as device:
        recv(console)
        call_id = place_call(client, recv(device)["device_id"]).json()["call_id"]
        ring = next_event(device, "ring")
        assert next_event(device, "ring_cancelled") == {"type": "ring_cancelled", "call_id": call_id,
                                                        "reason": "timeout"}
        assert next_event(console, "call.no_answer")["call_id"] == call_id
        assert client.get("/api/live/calls").json()["recent"][0]["status"] == "no_answer"
        with client.websocket_connect(f"/ws/voice/{call_id}?token={ring['token']}") as voice, \
                pytest.raises(WebSocketDisconnect) as exc:
            recv(voice)
        assert exc.value.code == 4401


def test_E02_do_not_call_retailer_is_never_rung(client: TestClient) -> None:
    """A do-not-call retailer's phone may join (flagged) but ringing it is refused with 403. REQ: E02, CS16."""
    with join(client, "R001") as device:
        welcome = recv(device)
        assert welcome["retailer"]["do_not_call"] is True
        r = place_call(client, welcome["device_id"])
        assert r.status_code == 403 and r.json() == {"detail": {"reason": "do_not_call"}}
    assert client.app.state.live.calls.active() == []


def test_D26_busy_capacity_unknown_device_and_voice_are_refused(client: TestClient) -> None:
    """One call per phone and per retailer (409 busy), the concurrent-call cap (409), 404 device, 422 voice."""
    hub = client.app.state.live
    with join(client) as a, join(client) as b, join(client, "R064") as c:
        dev_a, dev_b, dev_c = recv(a)["device_id"], recv(b)["device_id"], recv(c)["device_id"]
        first = place_call(client, dev_a)
        assert first.status_code == 200
        assert place_call(client, dev_a).json() == {"detail": {"reason": "busy"}}
        busy_retailer = place_call(client, dev_b)
        assert busy_retailer.status_code == 409 and busy_retailer.json() == {"detail": {"reason": "busy"}}
        assert place_call(client, dev_c, "no-such-voice").status_code == 422
        hub.calls.max_concurrent_calls = 1
        capped = place_call(client, dev_c)
        assert capped.status_code == 409 and capped.json() == {"detail": {"reason": "too_many_calls"}}
        assert place_call(client, "dev-unknown").status_code == 404
        assert client.post(f"/api/live/hangup/{first.json()['call_id']}").json() == {"ok": True}
        # R064's calling window does not include the demo clock (E03): a warning first, then "Call anyway".
        warned = place_call(client, dev_c)
        assert warned.status_code == 409 and warned.json()["detail"]["reason"] == "precall_warning"
        assert [w["code"] for w in warned.json()["detail"]["warnings"]] == ["outside_window"]
        placed = place_call(client, dev_c, override=True)
        assert placed.status_code == 200 and placed.json()["audit_flags"] == ["precall_override:outside_window"]


# ------------------------------------------------------------------------------------------ voice hand-off
def test_FC01_voice_socket_token_checked_then_runner_gets_contract_kwargs(client: TestClient) -> None:
    """A bad ring token closes 4401; the right one runs the pipeline with the contract's arguments.

    The ring survives the bad token; the call is in_call while the pipeline runs and ended after the phone hangs up;
    the token cannot be reused.
    """
    import telecaller.api.console_api as api

    hub = client.app.state.live
    runner: FakeRunner = hub.voice_runner
    with client.websocket_connect("/ws/console") as console, join(client) as device:
        recv(console)
        device_id = recv(device)["device_id"]
        call_id = place_call(client, device_id, "aditya").json()["call_id"]
        ring = next_event(device, "ring")
        with client.websocket_connect(f"/ws/voice/{call_id}?token=bad") as voice, \
                pytest.raises(WebSocketDisconnect) as exc:
            recv(voice)
        assert exc.value.code == 4401 and hub.calls.get(call_id).status == "ringing"
        with client.websocket_connect(f"/ws/voice/{call_id}?token={ring['token']}") as voice:
            assert recv(voice)["type"] == "hello"
            kwargs = runner.calls[0]
            assert set(kwargs) == RUNNER_KWARGS and kwargs["engine"] is api.ENGINE
            assert (kwargs["retailer_id"], kwargs["call_id"], kwargs["voice"]) == ("R059", call_id, "aditya")
            assert kwargs["max_seconds"] == hub.settings.web.max_call_seconds
            assert next_event(console, "call.started")["device_id"] == device_id
            assert client.get("/api/live/calls").json()["active"][0]["status"] == "in_call"
            assert client.get("/api/live/devices").json()[0]["status"] == "in_call"
            voice.send_json({"type": "hangup"})
            assert recv(voice)["reason"] == "retailer_hung_up"
            with pytest.raises(WebSocketDisconnect) as closed:
                recv(voice)
            assert closed.value.code == 1000
        ended = next_event(console, "call.ended")
        assert ended["reason"] == "retailer_hung_up" and ended["device_id"] == device_id
        assert next_event(device, "call_event")["event"]["type"] == "call.ended"
        recent = client.get("/api/live/calls").json()["recent"][0]
        assert (recent["status"], recent["reason"]) == ("ended", "retailer_hung_up")
        assert client.get("/api/live/devices").json()[0]["status"] == "idle"
        with client.websocket_connect(f"/ws/voice/{call_id}?token={ring['token']}") as again, \
                pytest.raises(WebSocketDisconnect) as reused:
            recv(again)
        assert reused.value.code == 4401


def test_D26_ring_token_of_one_phone_cannot_answer_another_phones_call(client: TestClient) -> None:
    """A ring token opens only its own call: phone A's token on phone B's ringing call closes 4401.

    The token is an HMAC of the call ID and ring expiry, so a token seen on one phone cannot answer a call rung on
    another phone; B's ring survives the attempt and B's own token still answers it.
    """
    hub = client.app.state.live
    with join(client) as phone_a, join(client, "R064") as phone_b:
        dev_a, dev_b = recv(phone_a)["device_id"], recv(phone_b)["device_id"]
        place_call(client, dev_a)
        call_b = place_call(client, dev_b, override=True).json()["call_id"]  # R064: outside its window (E03)
        token_a = next_event(phone_a, "ring")["token"]
        token_b = next_event(phone_b, "ring")["token"]
        with client.websocket_connect(f"/ws/voice/{call_b}?token={token_a}") as voice, \
                pytest.raises(WebSocketDisconnect) as exc:
            recv(voice)
        assert exc.value.code == 4401 and hub.calls.get(call_b).status == "ringing"
        with client.websocket_connect(f"/ws/voice/{call_b}?token={token_b}") as voice:
            assert recv(voice)["type"] == "hello"
            voice.send_json({"type": "hangup"})
            assert recv(voice)["reason"] == "retailer_hung_up"


def test_D26_console_hangup_cancels_running_call(client: TestClient) -> None:
    """Hang-up from the console cancels the pipeline, which ends gracefully (``end`` frame, ``call.ended``)."""
    hub = client.app.state.live
    with client.websocket_connect("/ws/console") as console, join(client) as device:
        recv(console)
        call_id = place_call(client, recv(device)["device_id"]).json()["call_id"]
        token = next_event(device, "ring")["token"]
        with client.websocket_connect(f"/ws/voice/{call_id}?token={token}") as voice:
            recv(voice)
            assert client.post(f"/api/live/hangup/{call_id}").json() == {"ok": True}
            assert recv(voice)["reason"] == "console_hung_up"
            with pytest.raises(WebSocketDisconnect):
                recv(voice)
        assert next_event(console, "call.ended")["reason"] == "console_hung_up"
        assert hub.voice_runner.cancelled == [call_id]
        recent = client.get("/api/live/calls").json()["recent"][0]
        assert (recent["status"], recent["reason"]) == ("ended", "console_hung_up")
        assert client.get("/api/live/devices").json()[0]["status"] == "idle"


@pytest.mark.parametrize("second_action", ["hangup", "reset"])
def test_D26_repeated_hangup_does_not_interrupt_the_graceful_ending(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                                second_action: str) -> None:
    """A repeated hang-up or a demo reset during a call's graceful ending must not cancel the voice task again.

    Triggers: a double click on Hang up, a second console, or Reset right after a hang-up. A second cancellation
    would abort ``run_voice_call``'s graceful ending (call log, ``end`` message to the phone, pipeline stop), because
    ``contextlib.suppress(Exception)`` there does not catch ``CancelledError``; measured with the real function, the
    Pipecat pipeline task then kept running. The phone must still get its ``end`` frame and the console the runner's
    own ``call.ended``.
    """
    runner = SlowEndingRunner()
    app, repo = make_app(tmp_path, monkeypatch, runner)
    try:
        with TestClient(app) as client, client.websocket_connect("/ws/console") as console, join(client) as device:
            recv(console)
            call_id = place_call(client, recv(device)["device_id"]).json()["call_id"]
            token = next_event(device, "ring")["token"]
            with client.websocket_connect(f"/ws/voice/{call_id}?token={token}") as voice:
                assert recv(voice)["type"] == "hello"
                next_event(console, "call.started")
                assert client.post(f"/api/live/hangup/{call_id}").json() == {"ok": True}
                if second_action == "hangup":
                    assert client.post(f"/api/live/hangup/{call_id}").json() == {"ok": True}
                else:
                    assert client.post("/api/reset").json() == {"status": "reseeded"}
                end = recv(voice)
                assert (end["type"], end["reason"]) == ("end", "console_hung_up")
            assert runner.ended_gracefully == [call_id]
            ended = next_event(console, "call.ended")
            assert ended["reason"] == "console_hung_up" and ended["summary"]["outcome"] == "LOG_STORED"
    finally:
        repo.close()


def test_D26_hangup_while_ringing_cancels_the_ring(client: TestClient) -> None:
    """Hang-up before the phone answers: ``ring_cancelled`` (cancelled) and ``call.ended``; unknown call is 404."""
    with client.websocket_connect("/ws/console") as console, join(client) as device:
        recv(console)
        call_id = place_call(client, recv(device)["device_id"]).json()["call_id"]
        next_event(device, "ring")
        assert client.post(f"/api/live/hangup/{call_id}").json() == {"ok": True}
        assert next_event(device, "ring_cancelled")["reason"] == "cancelled"
        assert next_event(console, "call.ended")["reason"] == "console_hung_up"
        assert client.get("/api/live/calls").json()["active"] == []
    assert client.post("/api/live/hangup/call-nope").status_code == 404


# ------------------------------------------------------------------------------------------ public data
def test_D26_public_config_and_retailers_shapes(client: TestClient) -> None:
    """The public endpoints return the contract's shapes; all 100 retailers, with the 3 do-not-call ones flagged."""
    settings = client.app.state.live.settings
    cfg = client.get("/api/public/config").json()
    assert set(cfg) == {"voices", "default_voice", "languages", "demo_clock", "as_of", "ring_timeout_s",
                        "auth_required"}
    assert {v["id"] for v in cfg["voices"]} == set(settings.tts.voices)
    assert all(set(v) == {"id", "label", "gender", "agent_name"} for v in cfg["voices"])
    assert cfg["default_voice"] == settings.tts.default_voice and cfg["auth_required"] is False
    assert cfg["languages"]["Hindi"] == "hi-IN" and cfg["as_of"] == "2026-11-20"
    rows = client.get("/api/public/retailers").json()
    assert len(rows) == 100
    assert set(rows[0]) == {"retailer_id", "name", "city", "state", "language", "language_code", "do_not_call",
                            "segment"}
    assert {r["retailer_id"] for r in rows if r["do_not_call"]} == {"R001", "R025", "R082"}
    assert client.get("/healthz").json() == {"ok": True}


# ------------------------------------------------------------------------------------------ text calls
def test_FC11_text_call_returns_and_publishes_snapshots(client: TestClient) -> None:
    """Console text calls return a ``snapshot`` and publish call.started / call.turn / call.ended to the consoles."""
    with client.websocket_connect("/ws/console") as console:
        recv(console)
        start = client.post("/api/text-call/R059", json={"voice": "aditya"}).json()
        snap = start["snapshot"]
        assert (snap["type"], snap["channel"], snap["voice"]) == ("call.started", "text_sim", "aditya")
        assert snap["agent"]["text"] == start["agent"] and start["voice"] == "aditya"
        assert next_event(console, "call.started")["call_id"] == start["call_id"]
        turn: dict = {}
        script = ["haan ji", "haan", "Livon serum 50 ml ke 10"]
        # After the order line: "bas" to every suggestion until the read-back, then "haan" (the number of turns in
        # between is dialogue policy, not what this test checks).
        for step in range(len(script) + 4):
            if step < len(script):
                line = script[step]
            elif turn.get("order"):
                break
            else:
                line = "haan" if turn["phase"] == "READ_BACK" else "bas"
            turn = client.post(f"/api/text-call/R059/{start['call_id']}", json={"text": line}).json()
            assert turn["snapshot"]["type"] == "call.turn" and turn["snapshot"]["user"]["text"] == line
        assert turn["end"] and turn["order"]
        assert next_event(console, "call.turn")["user"]["text"] == "haan ji"
        ended = next_event(console, "call.ended")
        assert ended["reason"] == "agent_closed" and ended["ended"] is True
        assert ended["summary"]["order_id"] == turn["order"]["order_id"]
    assert client.post("/api/text-call/R059", json={"voice": "nobody"}).status_code == 422
    assert client.post("/api/text-call/R999").status_code == 404
    assert client.post("/api/text-call/R001").status_code == 403


def test_D26_text_call_turn_announces_new_records(client: TestClient) -> None:
    """A text turn that creates records (here an escalation) is followed by ``records.changed`` naming the kind."""
    with client.websocket_connect("/ws/console") as console:
        recv(console)
        cid = client.post("/api/text-call/R059").json()["call_id"]
        for line in ["haan ji", "haan", "mujhe kisi insaan se baat karni hai"]:
            client.post(f"/api/text-call/R059/{cid}", json={"text": line})
        kinds: set[str] = set()
        while "Escalation" not in kinds:
            kinds |= set(next_event(console, "records.changed")["kinds"])


# ------------------------------------------------------------------------------------------ reset and pages
def test_D26_reset_hangs_up_live_calls_and_clears_registry(client: TestClient) -> None:
    """``/api/reset`` cancels a ringing call, forgets recent calls and tells consoles to refetch every record."""
    with client.websocket_connect("/ws/console") as console, join(client) as device:
        recv(console)
        place_call(client, recv(device)["device_id"])
        next_event(device, "ring")
        assert client.post("/api/reset").json() == {"status": "reseeded"}
        assert next_event(device, "ring_cancelled")["reason"] == "cancelled"
        assert "CallLog" in next_event(console, "records.changed")["kinds"]
        assert client.get("/api/live/calls").json() == {"active": [], "recent": []}
        assert client.get("/api/live/devices").json()[0]["status"] == "idle"


def test_D26_pages_served_with_placeholder_when_missing(client: TestClient, tmp_path: Path,
                                                    monkeypatch: pytest.MonkeyPatch) -> None:
    """Pages come from the UI folder (no-cache); a missing page is a 503 placeholder; security headers are set."""
    from telecaller.web import main

    ui = tmp_path / "ui"
    ui.mkdir()
    (ui / "index.html").write_text("<!doctype html><title>landing</title>", encoding="utf-8")
    monkeypatch.setattr(main, "UI_DIR", ui)
    landing = client.get("/")
    assert landing.status_code == 200 and "landing" in landing.text
    assert landing.headers["cache-control"] == "no-cache" and landing.headers["x-content-type-options"] == "nosniff"
    for url, name in (("/console", "console.html"), ("/retailer", "retailer.html")):
        r = client.get(url)
        assert r.status_code == 503 and name in r.text and r.headers["retry-after"] == "30"
    assert client.get("/favicon.ico", follow_redirects=False).headers["location"] == "/assets/favicon.svg"


def test_D26_assets_are_served_from_the_ui_folder(client: TestClient) -> None:
    """Static files under ``ui/assets`` are served at ``/assets`` (any file present proves the mount)."""
    from telecaller.web import main

    files = sorted(p for p in (main.UI_DIR / "assets").glob("*") if p.is_file())
    if not files:
        pytest.skip("no UI assets yet")
    assert client.get(f"/assets/{files[0].name}").status_code == 200


def test_D26_assets_revalidate_so_a_redeploy_reaches_open_browsers(client: TestClient) -> None:
    """Assets are sent with ``Cache-Control: no-cache`` plus an ETag, so a browser revalidates each script and style.

    Without an explicit header a browser caches ES modules heuristically (hours), and a redeployed console could
    run new HTML against stale scripts (seen with the theme switch). A repeat request with the ETag gets a 304.
    """
    first = client.get("/assets/theme-boot.js")
    assert first.status_code == 200 and first.headers["cache-control"] == "no-cache"
    assert first.headers["x-content-type-options"] == "nosniff"
    again = client.get("/assets/theme-boot.js", headers={"If-None-Match": first.headers["etag"]})
    assert again.status_code == 304
    assert client.get("/").headers["cache-control"] == "no-cache"
