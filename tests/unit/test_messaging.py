"""The text message channel (``telecaller.messaging`` + ``telecaller.web.messages``): threads, replies, outreach.

Covered (requirement IDs of docs/design/MESSAGING.md): MSG-01 proactive first message stored and listed; MSG-02 a reply
hours later is answered at once with the thread's context (and after a restart the thread continues); MSG-03 an
order confirmed by text is stored with the text channel; MSG-04 do-not-call blocks sending and the STOP keyword opts
out and ends outreach; MSG-05 outreach respects the per-round cap, planner priority, cooldown, do-not-call and the
calling hours, and the scheduler starts, stops and can be switched off; MSG-06 retailer-initiated threads, idle
closing and the demo reset; MSG-07 a phone reads and writes only its own shop's messages (plus input limits); MSG-08
console endpoints need the Marico sign-in; MSG-09 every message is pushed to the consoles and the retailer's phone.

The tests pass with both engine versions: one that has the text-message opening (``start(..., opening=...)``, first
message with the personalised reason) and the older one (first message asks the identity question). Helpers answer
"haan bhej do" until the cart has a line, which covers identity, the go-ahead and the proactive offer either way.
Everything runs offline (LLM off, see tests/conftest.py); the outreach scheduler is off unless a test turns it on.
REQ: MSG-01..MSG-09, FR-07, FR-09, CS16, E02, E03.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Iterator
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import anyio
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.testclient import WebSocketTestSession

from telecaller.data.repository import SQLiteRepository
from telecaller.messaging import MessagingConfig, MessagingService, OutreachScheduler, is_stop_keyword
from telecaller.messaging.outreach import rank_candidates
from telecaller.messaging.service import FALLBACK_CHANNEL, TEXT_CHANNEL, engine_capabilities
from telecaller.messaging.store import MESSAGE_KIND
from tests.conftest import WORKBOOK

#: Longest wait for one WebSocket frame before a test fails instead of hanging.
RECV_TIMEOUT_S = 5.0
#: Fields every Thread object must carry (the console's API contract).
THREAD_FIELDS = {"thread_id", "retailer_id", "retailer_name", "city", "language", "status", "started_at", "last_at",
                 "last_from", "last_text", "phase", "cart_total", "outcome", "needs_reply", "origin"}
#: Fields of a Message object.
MESSAGE_FIELDS = {"id", "thread_id", "retailer_id", "from", "text", "at", "language"}


# ------------------------------------------------------------------------------------------ helpers
def make_app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[FastAPI, SQLiteRepository]:
    """The hosted-demo app on a fresh database (console API objects monkeypatched, so nothing leaks between tests).

    Args:
        tmp_path: Temporary directory for the database.
        monkeypatch: pytest monkeypatch.

    Returns:
        The app and its repository.
    """
    import telecaller.api.console_api as api
    from telecaller.web import main

    repo = SQLiteRepository(tmp_path / "msg.db", WORKBOOK)
    monkeypatch.setattr(api, "REPO", repo)
    monkeypatch.setattr(api, "ENGINE", api.ENGINE)
    monkeypatch.setattr(api, "TEXT_CALLS", {})
    return main.create_app(use_llm=False), repo


@pytest.fixture()
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    """A started app (lifespan run: the bus is bound) with the outreach scheduler switched off.

    Args:
        tmp_path: Temporary directory.
        monkeypatch: pytest monkeypatch.

    Yields:
        The test client.
    """
    monkeypatch.setenv("MESSAGING_OUTREACH", "off")
    app, repo = make_app(tmp_path, monkeypatch)
    with TestClient(app) as c:
        yield c
    repo.close()


def service(client: TestClient) -> MessagingService:
    """The app's messaging service.

    Args:
        client: The test client.

    Returns:
        The service.
    """
    return client.app.state.messaging


def repo_of(client: TestClient) -> SQLiteRepository:
    """The repository the app uses.

    Args:
        client: The test client.

    Returns:
        The repository.
    """
    return client.app.state.live.repo()


def send(client: TestClient, retailer_id: str, **body: Any) -> Any:
    """Press "Send message" in the console.

    Args:
        client: The test client.
        retailer_id: Retailer.
        **body: Extra body fields (``override``).

    Returns:
        The HTTP response.
    """
    return client.post("/api/messages/send", json={"retailer_id": retailer_id, **body})


def reply(client: TestClient, thread_id: str, text: str) -> dict[str, Any]:
    """Type as the thread's retailer from the console; the request must succeed.

    Args:
        client: The test client.
        thread_id: Thread.
        text: Message.

    Returns:
        The response JSON.
    """
    r = client.post(f"/api/messages/threads/{thread_id}/reply", json={"text": text})
    assert r.status_code == 200, r.text
    return r.json()


def accept_until_line(client: TestClient, thread_id: str, max_turns: int = 4) -> dict[str, Any]:
    """Answer "haan bhej do" until the agent's proposed line is in the cart (works with both engine versions).

    Args:
        client: The test client.
        thread_id: Thread.
        max_turns: Most answers before failing.

    Returns:
        The response of the turn that added the line.
    """
    for _ in range(max_turns):
        out = reply(client, thread_id, "haan bhej do")
        assert out["thread"]["thread_id"] == thread_id, "the reply must stay in the same thread"
        if out["thread"]["cart_total"] > 0:
            return out
    raise AssertionError("the cart never got a line")


def recv(ws: WebSocketTestSession, timeout: float = RECV_TIMEOUT_S) -> dict[str, Any]:
    """The next JSON frame from a test WebSocket, failing after ``timeout`` instead of blocking.

    Args:
        ws: The test WebSocket session.
        timeout: Seconds to wait.

    Returns:
        The decoded frame.
    """
    async def get() -> dict[str, Any]:
        """Await one ASGI message under a deadline.

        Returns:
            The raw message.
        """
        with anyio.fail_after(timeout):
            return await ws._send_rx.receive()

    message = ws.portal.call(get)
    assert message["type"] != "websocket.close", f"socket closed: {message}"
    return json.loads(message["text"])


def next_frame(ws: WebSocketTestSession, kind: str, pred: Any = None) -> dict[str, Any]:
    """Skip frames until one of the given type (and matching ``pred``) arrives.

    Args:
        ws: The test WebSocket session.
        kind: Wanted ``type``.
        pred: Optional predicate on the frame.

    Returns:
        The frame.
    """
    while True:
        frame = recv(ws)
        if frame.get("type") == kind and (pred is None or pred(frame)):
            return frame


def drain(ws: WebSocketTestSession, timeout: float = 0.3) -> list[dict[str, Any]]:
    """Every frame that arrives until the socket stays quiet for ``timeout`` seconds.

    Args:
        ws: The test WebSocket session.
        timeout: Quiet period that ends the drain.

    Returns:
        The frames received.
    """
    frames: list[dict[str, Any]] = []
    try:
        while True:
            frames.append(recv(ws, timeout))
    except TimeoutError:
        return frames


def join(client: TestClient, retailer_id: str) -> Any:
    """Open a phone's presence socket (context manager).

    Args:
        client: The test client.
        retailer_id: Retailer to join as.

    Returns:
        The WebSocket session context manager.
    """
    return client.websocket_connect(f"/ws/device?retailer_id={retailer_id}&label=test")


def eligible(client: TestClient) -> list[str]:
    """The retailers outreach should message, in planner priority order (do-not-call and no due stock removed).

    Args:
        client: The test client.

    Returns:
        Retailer IDs.
    """
    repo = repo_of(client)
    svc = service(client)
    ranked, _ = rank_candidates(repo, svc.settings, client.app.state.live.engine().clock())
    return [r["retailer"] for r in ranked if not repo.is_do_not_call(r["retailer"])
            and r["facts"]["due_skus"] - r["facts"]["oos_due"] > 0]


class Clock:
    """A movable wall clock for the service (simulates replies hours later without waiting)."""

    def __init__(self) -> None:
        """Start at the real current time."""
        self.t = datetime.now().astimezone()

    def __call__(self) -> datetime:
        """The current simulated time.

        Returns:
            An aware datetime.
        """
        return self.t

    def advance(self, **delta: float) -> None:
        """Move the clock forward.

        Args:
            **delta: ``timedelta`` keyword arguments, e.g. ``hours=2``.
        """
        self.t += timedelta(**delta)


# ------------------------------------------------------------------------------------------ MSG-01
def test_MSG01_send_starts_thread_with_stored_proactive_message(client: TestClient) -> None:
    """The console's "Send" opens a thread with the agent's first message, stored as a TextMessage record."""
    r = send(client, "R059")
    assert r.status_code == 200, r.text
    body = r.json()
    thread, message = body["thread"], body["message"]
    assert THREAD_FIELDS <= set(thread) and MESSAGE_FIELDS <= set(message)
    assert thread["status"] == "active" and thread["origin"] == "console" and thread["retailer_id"] == "R059"
    assert message["from"] == "agent" and message["text"] and message["thread_id"] == thread["thread_id"]
    assert thread["needs_reply"] is True and body["created"] is True
    stored = repo_of(client).records(MESSAGE_KIND, retailer_id="R059")
    assert [m["text"] for m in stored] == [message["text"]]
    listed = client.get("/api/messages/threads").json()["threads"]
    assert [t["thread_id"] for t in listed] == [thread["thread_id"]]
    # A second "Send" returns the active thread instead of messaging again.
    again = send(client, "R059").json()
    assert again["thread"]["thread_id"] == thread["thread_id"] and again["created"] is False
    assert len(repo_of(client).records(MESSAGE_KIND, retailer_id="R059")) == 1


def test_MSG01_thread_detail_has_messages_and_snapshot(client: TestClient) -> None:
    """GET one thread returns its messages oldest first and the engine snapshot (phase, cart, order)."""
    tid = send(client, "R059").json()["thread"]["thread_id"]
    accept_until_line(client, tid)
    detail = client.get(f"/api/messages/threads/{tid}").json()
    assert detail["thread"]["thread_id"] == tid
    assert detail["messages"][0]["from"] == "agent" and len(detail["messages"]) >= 3
    snap = detail["snapshot"]
    assert snap["retailer_id"] == "R059" and snap["cart"]["lines"] and "phase" in snap and "order" in snap
    assert client.get("/api/messages/threads/thr-unknown").status_code == 404


def test_MSG01_config_reads_settings_section_and_environment() -> None:
    """Limits come from the defaults, an optional ``messaging`` settings section and the environment (last wins)."""
    cfg = MessagingConfig.load(None, env={})
    assert cfg.outreach_enabled and cfg.outreach_interval_s == 1800 and cfg.outreach_max_per_round == 3
    section = {"outreach_interval_min": 10, "outreach_cooldown_h": 12, "idle_limit_h": 6}
    cfg = MessagingConfig.load(type("S", (), {"messaging": section})(), env={})
    assert (cfg.outreach_interval_s, cfg.outreach_cooldown_s, cfg.idle_limit_s) == (600, 12 * 3600, 6 * 3600)
    env = {"MESSAGING_OUTREACH": "off", "MESSAGING_OUTREACH_INTERVAL_MIN": "2",
           "MESSAGING_OUTREACH_MAX_PER_ROUND": "5"}
    cfg = MessagingConfig.load(None, env=env)
    assert not cfg.outreach_enabled and cfg.outreach_interval_s == 120 and cfg.outreach_max_per_round == 5
    assert MessagingConfig.load(None, env={"MESSAGING_OUTREACH_INTERVAL_MIN": "soon"}).outreach_interval_s == 1800


# ------------------------------------------------------------------------------------------ MSG-02
def test_MSG02_reply_hours_later_is_answered_at_once_with_context(client: TestClient) -> None:
    """Two hours after the first message, "haan bhej do" (no product named) adds the product the agent proposed."""
    clock = Clock()
    service(client).now = clock
    first = send(client, "R059").json()
    tid = first["thread"]["thread_id"]
    clock.advance(hours=2)
    out = accept_until_line(client, tid)
    assert [m["from"] for m in out["messages"]] == ["retailer", "agent"] and out["messages"][1]["text"]
    assert out["thread"]["status"] == "active"
    line = client.get(f"/api/messages/threads/{tid}").json()["snapshot"]["cart"]["lines"][0]
    agent_texts = [m["text"] for m in client.get(f"/api/messages/threads/{tid}").json()["messages"]
                   if m["from"] == "agent"]
    # The line is the product the agent had proposed in this thread (context kept across messages and hours).
    assert any(line["name"] in t for t in agent_texts[:-1])


def test_MSG02_after_restart_reply_continues_the_thread_with_a_new_session(client: TestClient) -> None:
    """A fresh service on the same database (a restart) continues the active thread instead of opening another."""
    svc = service(client)
    first = svc.send("R059").thread
    restarted = MessagingService(svc.settings, client.app.state.live.repo, client.app.state.live.engine,
                                 config=svc.config)
    out = restarted.reply("R059", "haan")
    assert out.thread["thread_id"] == first["thread_id"] and out.created is False
    assert out.thread["call_id"] != first["call_id"]
    assert [m["from"] for m in out.messages] == ["retailer", "agent"] and out.messages[1]["text"]
    assert out.thread["message_count"] == 3


# ------------------------------------------------------------------------------------------ MSG-03
def test_MSG03_order_confirmed_by_text_is_stored_with_the_text_channel(client: TestClient) -> None:
    """Accept the offer, say "bas", confirm the read-back: the order is stored and the thread closes."""
    tid = send(client, "R059").json()["thread"]["thread_id"]
    accept_until_line(client, tid)
    out: dict[str, Any] = {}
    for text in ("bas", "haan confirm karo", "haan confirm karo"):
        out = reply(client, tid, text)
        if out["thread"]["status"] == "closed":
            break
    assert out["thread"]["status"] == "closed" and out["thread"]["outcome"] == "ORDER_PLACED"
    orders = repo_of(client).orders("R059")
    assert len(orders) == 1 and orders[0]["order_id"] == out["thread"]["order_id"]
    _native, channel = engine_capabilities(client.app.state.live.engine())
    assert orders[0]["channel"] == channel and channel in (TEXT_CHANNEL, FALLBACK_CHANNEL)
    logs = repo_of(client).records("CallLog", retailer_id="R059")
    assert logs and logs[-1]["outcome"] == "ORDER_PLACED" and logs[-1]["channel"] == channel
    # A later message starts a new thread (the finished one stays closed).
    nxt = reply(client, tid, "ek aur cheez")
    assert nxt["thread"]["thread_id"] != tid and nxt["thread"]["origin"] == "retailer"


def test_MSG03_native_text_opening_skips_the_identity_question(client: TestClient,
                                                               monkeypatch: pytest.MonkeyPatch) -> None:
    """The engine's text opening is used once the order schema accepts ``text_msg``.

    No identity question; a thread the retailer starts gets one reply to the retailer's own words.
    """
    import telecaller.messaging.service as service_mod

    monkeypatch.setattr(service_mod, "order_channels",
                        lambda: (*service_mod.typing.get_args(service_mod.Order.model_fields["channel"].annotation),
                                 TEXT_CHANNEL))
    assert engine_capabilities(client.app.state.live.engine()) == (True, TEXT_CHANNEL)
    first = send(client, "R059").json()
    assert first["thread"]["phase"] == "ORDER_CAPTURE", first["thread"]
    assert first["message"]["from"] == "agent" and first["message"]["text"]
    # Retailer-first thread: exactly one agent message, answering the retailer's message.
    with join(client, "R050") as ws:
        device_id = ws.receive_json()["device_id"]
        r = client.post(f"/api/device/messages?device_id={device_id}", json={"text": "namaste"})
        assert r.status_code == 200, r.text
        msgs = r.json()["messages"]
        assert [m["from"] for m in msgs] == ["retailer", "agent"]
        assert r.json()["thread"]["phase"] != "OPENING"


# ------------------------------------------------------------------------------------------ MSG-04
def test_MSG04_do_not_call_retailer_is_never_messaged(client: TestClient) -> None:
    """R001 is on the do-not-call list: "Send" is refused with 409 and its phone cannot start a conversation."""
    r = send(client, "R001")
    assert r.status_code == 409 and r.json()["detail"]["reason"] == "do_not_call"
    assert send(client, "R999").status_code == 404
    with join(client, "R001") as ws:
        device_id = recv(ws)["device_id"]
        r = client.post(f"/api/device/messages?device_id={device_id}", json={"text": "hello"})
        assert r.status_code == 409 and r.json()["detail"]["reason"] == "do_not_call"
        feed = client.get(f"/api/device/messages?device_id={device_id}").json()
        assert feed["do_not_call"] is True and feed["messages"] == [] and feed["thread"] is None
    assert repo_of(client).records(MESSAGE_KIND, retailer_id="R001") == []


def test_MSG04_stop_keyword_opts_out_closes_thread_and_ends_outreach(client: TestClient) -> None:
    """A bare STOP records the opt-out, closes the thread, and the retailer gets no further outreach or sends."""
    top = eligible(client)[0]
    tid = send(client, top).json()["thread"]["thread_id"]
    out = reply(client, tid, "STOP")
    assert out["thread"]["status"] == "closed" and out["thread"]["outcome"] == "DNC"
    assert out["messages"][-1]["from"] == "agent" and out["messages"][-1]["text"]
    assert repo_of(client).is_do_not_call(top)
    assert send(client, top).json()["detail"]["reason"] == "do_not_call"
    result = service(client).outreach_round(limit=5)
    assert top not in [t["retailer_id"] for t in result["sent"]]
    assert {"retailer_id": top, "reason": "do_not_call"} in result["skipped"]
    r = client.post(f"/api/messages/threads/{tid}/reply", json={"text": "hello"})
    assert r.status_code == 409


def test_MSG04_stop_keyword_detection() -> None:
    """Only a whole-message opt-out keyword counts; sentences go to the dialogue rules."""
    for text in ("STOP", "stop", " Stop. ", "STOP ALL", "unsubscribe", "opt out", "Opt-Out!", "स्टॉप"):
        assert is_stop_keyword(text), text
    for text in ("stop karo mat", "don't stop", "Parachute 10", "", "stopwatch"):
        assert not is_stop_keyword(text), text


# ------------------------------------------------------------------------------------------ MSG-05
def test_MSG05_outreach_round_follows_priority_and_the_per_round_cap(client: TestClient) -> None:
    """Round 1 messages the two highest-priority eligible retailers; round 2 skips them and takes the next two."""
    expected = eligible(client)
    svc = service(client)
    first = svc.outreach_round(limit=2)
    assert [t["retailer_id"] for t in first["sent"]] == expected[:2]
    assert all(t["origin"] == "outreach" and t["status"] == "active" for t in first["sent"])
    assert {"retailer_id": expected[2], "reason": "round_limit"} in first["skipped"]
    second = svc.outreach_round(limit=2)
    assert [t["retailer_id"] for t in second["sent"]] == expected[2:4]
    assert {"retailer_id": expected[0], "reason": "active_thread"} in second["skipped"]
    sent_ids = [t["retailer_id"] for t in first["sent"] + second["sent"]]
    assert not any(repo_of(client).is_do_not_call(r) for r in sent_ids)
    # Suppressed by the planner (do-not-call sheet flag) are reported too.
    assert {"retailer_id": "R001", "reason": "do_not_call"} in first["skipped"]


def test_MSG05_outreach_cooldown_and_idle_closing(client: TestClient) -> None:
    """An idle thread closes; its retailer waits out the cooldown, then is messaged again in priority order."""
    svc = service(client)
    clock = Clock()
    svc.now = clock
    svc.config = replace(svc.config, idle_limit_s=3600, outreach_cooldown_s=24 * 3600)
    top = eligible(client)[0]
    assert [t["retailer_id"] for t in svc.outreach_round(limit=1)["sent"]] == [top]
    clock.advance(hours=2)  # idle (1 h limit) but inside the 24 h cooldown
    result = svc.outreach_round(limit=1)
    assert {"retailer_id": top, "reason": "cooldown"} in result["skipped"]
    assert [t["retailer_id"] for t in result["sent"]] != [top]
    logs = repo_of(client).records("CallLog", retailer_id=top)
    assert logs and logs[-1]["outcome"] == "NO_RESPONSE"
    clock.advance(hours=25)  # cooldown over; the unanswered thread was not a completed call
    again = svc.outreach_round(limit=1)
    assert [t["retailer_id"] for t in again["sent"]] == [top]


def test_MSG05_proactive_messages_only_in_calling_hours_replies_any_time(client: TestClient,
                                                                         monkeypatch: pytest.MonkeyPatch) -> None:
    """At 22:00 (outside 09:00-21:00) "Send" is refused and outreach sends nothing, but replies still come at once."""
    tid = send(client, "R059").json()["thread"]["thread_id"]
    engine = client.app.state.live.engine()
    monkeypatch.setattr(engine, "clock", lambda: datetime(2026, 11, 20, 22, 0))
    r = send(client, "R074")
    assert r.status_code == 403 and r.json()["detail"]["reason"] == "outside_calling_hours"
    result = service(client).outreach_round()
    assert result["sent"] == [] and result["blocked"] == "outside_calling_hours"
    out = reply(client, tid, "haan")
    assert out["messages"][-1]["from"] == "agent" and out["messages"][-1]["text"]


def test_MSG05_send_warns_after_a_recent_message_and_override_is_audited(client: TestClient) -> None:
    """A thread closed inside the cooldown makes "Send" warn (409); "Send anyway" records the override flag (E03)."""
    svc = service(client)
    clock = Clock()
    svc.now = clock
    svc.config = replace(svc.config, idle_limit_s=24 * 3600, outreach_cooldown_s=48 * 3600)
    first = svc.send("R074").thread["thread_id"]
    clock.advance(hours=25)  # the thread closed as idle, but it is still inside the 48 h cooldown
    r = send(client, "R074")
    assert r.status_code == 409 and r.json()["detail"]["reason"] == "precall_warning"
    assert "recent_message" in [w["code"] for w in r.json()["detail"]["warnings"]]
    ok = send(client, "R074", override=True)
    assert ok.status_code == 200 and ok.json()["created"] is True
    assert ok.json()["thread"]["thread_id"] != first
    sess = svc._get_live(ok.json()["thread"]["thread_id"]).sess
    assert "precall_override:recent_message" in sess.audit_flags


def test_MSG05_scheduler_runs_rounds_and_stops_cleanly() -> None:
    """The scheduler waits one interval, runs rounds in a worker thread, and leaves no task behind after stop."""
    class FakeService:
        """Counts outreach rounds."""

        def __init__(self) -> None:
            """No rounds yet."""
            self.rounds = 0

        def outreach_round(self) -> dict[str, Any]:
            """Count one round.

            Returns:
                An empty round result.
            """
            self.rounds += 1
            return {"sent": [], "skipped": []}

    async def scenario() -> tuple[int, bool, bool]:
        """Start, let a few intervals pass, stop.

        Returns:
            (rounds, running after stop, start refused when disabled).
        """
        fake = FakeService()
        sched = OutreachScheduler(fake, MessagingConfig(outreach_interval_s=0.02))  # type: ignore[arg-type]
        assert sched.start() and not sched.start()
        await asyncio.sleep(0.15)
        await sched.stop()
        off = OutreachScheduler(fake, MessagingConfig(outreach_enabled=False))  # type: ignore[arg-type]
        return fake.rounds, sched.running, off.start()

    rounds, running, started_off = asyncio.run(scenario())
    assert rounds >= 2 and running is False and started_off is False


def test_MSG05_scheduler_is_off_by_env_and_on_by_default(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """``MESSAGING_OUTREACH=off`` keeps the scheduler off; by default it runs and stops with the app."""
    monkeypatch.setenv("MESSAGING_OUTREACH", "off")
    app, repo = make_app(tmp_path, monkeypatch)
    with TestClient(app):
        assert app.state.outreach.running is False
    repo.close()
    monkeypatch.delenv("MESSAGING_OUTREACH")
    app, repo = make_app(tmp_path / "b", monkeypatch)
    with TestClient(app):
        assert app.state.outreach.running is True
        assert app.state.outreach.rounds == 0  # the first round waits a full interval
    assert app.state.outreach.running is False
    repo.close()


# ------------------------------------------------------------------------------------------ MSG-06
def test_MSG06_retailer_writes_first_then_idle_close_and_new_thread(client: TestClient) -> None:
    """A retailer's first message starts a retailer thread; it closes when idle; a later message opens a new one."""
    svc = service(client)
    clock = Clock()
    svc.now = clock
    with join(client, "R023") as ws:
        device_id = recv(ws)["device_id"]
        r = client.post(f"/api/device/messages?device_id={device_id}", json={"text": "namaste"})
        assert r.status_code == 200, r.text
        out = r.json()
        thread = out["thread"]
        assert thread["origin"] == "retailer" and out["created"] is True
        assert [m["from"] for m in out["messages"]] == ["retailer", "agent"] and out["messages"][1]["text"]
        clock.advance(hours=25)
        listed = client.get("/api/messages/threads").json()["threads"]
        assert listed[0]["status"] == "closed" and listed[0]["outcome"] == "NO_RESPONSE"
        assert svc.sweep_idle() == 1
        assert repo_of(client).records("CallLog", retailer_id="R023")[-1]["outcome"] == "NO_RESPONSE"
        nxt = client.post(f"/api/device/messages?device_id={device_id}", json={"text": "hello"}).json()
        assert nxt["thread"]["thread_id"] != thread["thread_id"] and nxt["created"] is True


def test_MSG06_demo_reset_forgets_every_thread(client: TestClient) -> None:
    """``POST /api/reset`` wipes the messages, so the thread list empties and old threads are unknown."""
    tid = send(client, "R059").json()["thread"]["thread_id"]
    assert client.post("/api/reset").status_code == 200
    assert client.get("/api/messages/threads").json()["threads"] == []
    assert client.post(f"/api/messages/threads/{tid}/reply", json={"text": "haan"}).status_code == 404
    fresh = send(client, "R059").json()
    assert fresh["created"] is True and fresh["thread"]["thread_id"] != tid


# ------------------------------------------------------------------------------------------ MSG-07
def test_MSG07_phone_reads_and_writes_only_its_own_shop(client: TestClient) -> None:
    """Each phone sees only its retailer's messages; an unknown device ID is refused (401)."""
    tid = send(client, "R059").json()["thread"]["thread_id"]
    with join(client, "R059") as ws59, join(client, "R074") as ws74:
        dev59, dev74 = recv(ws59)["device_id"], recv(ws74)["device_id"]
        feed59 = client.get(f"/api/device/messages?device_id={dev59}").json()
        assert feed59["thread"]["thread_id"] == tid and [m["retailer_id"] for m in feed59["messages"]] == ["R059"]
        feed74 = client.get("/api/device/messages", headers={"X-Device-Id": dev74}).json()
        assert feed74["thread"] is None and feed74["messages"] == []
        out = client.post(f"/api/device/messages?device_id={dev74}", json={"text": "namaste"}).json()
        assert out["thread"]["retailer_id"] == "R074" and out["thread"]["thread_id"] != tid
        assert all(m["retailer_id"] == "R074" for m in out["messages"])
        assert len(client.get(f"/api/device/messages?device_id={dev59}").json()["messages"]) == 1
        assert client.get("/api/device/messages?device_id=dev-forged").status_code == 401
        assert client.get("/api/device/messages").status_code == 401
    # The device ID dies with its presence socket.
    assert client.get(f"/api/device/messages?device_id={dev59}").status_code == 401


def test_MSG07_input_limits_and_phone_rate_limit(client: TestClient) -> None:
    """Empty and over-long messages get 422; a phone above its per-minute limit gets 429."""
    svc = service(client)
    svc.config = replace(svc.config, max_text_chars=50, device_messages_per_minute=2)
    tid = send(client, "R059").json()["thread"]["thread_id"]
    assert client.post(f"/api/messages/threads/{tid}/reply", json={"text": "   "}).status_code == 422
    r = client.post(f"/api/messages/threads/{tid}/reply", json={"text": "x" * 51})
    assert r.status_code == 422 and r.json()["detail"]["reason"] == "message_too_long"
    with join(client, "R059") as ws:
        device_id = recv(ws)["device_id"]
        url = f"/api/device/messages?device_id={device_id}"
        assert client.post(url, json={"text": "haan"}).status_code == 200
        assert client.post(url, json={"text": "haan"}).status_code == 200
        limited = client.post(url, json={"text": "haan"})
        assert limited.status_code == 429 and limited.headers.get("retry-after")


# ------------------------------------------------------------------------------------------ MSG-08
def test_MSG08_console_endpoints_need_the_marico_sign_in(client: TestClient,
                                                         monkeypatch: pytest.MonkeyPatch) -> None:
    """With a passcode set, console messaging endpoints are 401 without the cookie; phone endpoints are not.

    The phone endpoints are authenticated by the phone's live presence session instead.
    """
    monkeypatch.setenv("CONSOLE_PASSCODE", "test-passcode-123")
    assert client.get("/api/messages/threads").status_code == 401
    assert client.get("/api/messages/threads/thr-x").status_code == 401
    assert send(client, "R059").status_code == 401
    assert client.post("/api/messages/outreach", json={}).status_code == 401
    assert client.post("/api/messages/threads/thr-x/reply", json={"text": "hi"}).status_code == 401
    with join(client, "R059") as ws:
        device_id = recv(ws)["device_id"]
        assert client.get(f"/api/device/messages?device_id={device_id}").status_code == 200
    assert client.post("/api/auth/login", json={"passcode": "test-passcode-123"}).status_code == 200
    assert client.get("/api/messages/threads").status_code == 200


# ------------------------------------------------------------------------------------------ MSG-09
def test_MSG09_messages_are_pushed_to_consoles_and_the_retailers_phone(client: TestClient) -> None:
    """Every new message reaches the console feed (message.new) and the retailer's phone (message), with typing."""
    with client.websocket_connect("/ws/console") as console, join(client, "R059") as phone, \
            join(client, "R074") as other:
        assert recv(console)["type"] == "hello"
        device_id = recv(phone)["device_id"]
        recv(other)
        first = send(client, "R059").json()
        event = next_frame(console, "message.new")
        assert event["message"] == first["message"] and THREAD_FIELDS <= set(event["thread"])
        frame = next_frame(phone, "message")
        assert frame["message"] == first["message"] and frame["thread"]["thread_id"] == first["thread"]["thread_id"]
        out = client.post(f"/api/device/messages?device_id={device_id}", json={"text": "haan"}).json()
        frames: list[dict[str, Any]] = []
        while sum(f["type"] == "message" for f in frames) < 2:
            frames.append(recv(phone))
        seen = [f for f in frames if f["type"] in ("message", "typing")]
        assert [f["type"] for f in seen] == ["message", "typing", "message"] and seen[1]["on"] is True
        assert [f["message"] for f in seen if f["type"] == "message"] == out["messages"]
        events = [next_frame(console, "message.new"), next_frame(console, "message.new")]
        assert [e["message"]["from"] for e in events] == ["retailer", "agent"]
        assert "snapshot" in events[1] and events[1]["snapshot"]["retailer_id"] == "R059"
        # STOP writes a do-not-call record: the consoles are told to refetch records.
        client.post(f"/api/device/messages?device_id={device_id}", json={"text": "STOP"})
        changed = next_frame(console, "records.changed", lambda f: "DNCUpdate" in f["kinds"])
        assert changed["call_id"]
        # The other shop's phone received none of R059's messages.
        assert [f for f in drain(other) if f.get("type") in ("message", "typing")] == []
