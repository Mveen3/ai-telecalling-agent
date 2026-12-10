"""Marico console sign-in (``telecaller.web.auth`` and the auth routes).

Open without a passcode; with one, every console and OMS route needs the signed session cookie, the retailer side
and public data stay open, the cookie is tamper-proof and tied to the passcode, failed sign-ins are rate-limited per
client IP, and the console WebSocket checks the cookie and the page origin.

The autouse fixture in ``tests/conftest.py`` pins ``CONSOLE_PASSCODE`` empty; tests here set it explicitly.
REQ: DL-A (hosted working prototype; call records are access-controlled).
"""

from __future__ import annotations

import time
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from telecaller.web import auth
from tests.unit.test_live_calls import make_app, recv

PASSCODE = "test-passcode-123"
#: Console and OMS routes that must refuse an anonymous caller once sign-in is enabled (method, path).
PROTECTED = [("GET", "/api/plan"), ("GET", "/api/records"), ("GET", "/api/calls"), ("GET", "/api/escalations"),
             ("GET", "/api/kpis"), ("POST", "/api/text-call/R059"), ("POST", "/api/text-call/R059/call-x"),
             ("POST", "/api/reset"), ("POST", "/api/escalations/1"), ("GET", "/oms/v1/orders/x"),
             ("POST", "/oms/v1/orders"), ("GET", "/api/live/devices"), ("GET", "/api/live/calls"),
             ("POST", "/api/live/call"), ("POST", "/api/live/hangup/call-x")]


@pytest.fixture()
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    """A started hosted-demo app with a clean login rate limiter.

    Args:
        tmp_path: Temporary directory.
        monkeypatch: pytest monkeypatch.

    Yields:
        The test client.
    """
    app, repo = make_app(tmp_path, monkeypatch)
    auth.LIMITER.clear()
    with TestClient(app) as c:
        yield c
    auth.LIMITER.clear()
    repo.close()


def _enable(monkeypatch: pytest.MonkeyPatch) -> None:
    """Turn the console sign-in on for this test.

    Args:
        monkeypatch: pytest monkeypatch (restores the environment afterwards).
    """
    monkeypatch.setenv("CONSOLE_PASSCODE", PASSCODE)


def _login(client: TestClient, passcode: str = PASSCODE, **headers: str) -> str:
    """Sign in and return the session cookie value.

    Args:
        client: The test client.
        passcode: Passcode to send.
        **headers: Extra request headers.

    Returns:
        The ``mtc_session`` cookie value.
    """
    r = client.post("/api/auth/login", json={"passcode": passcode}, headers=headers)
    assert r.status_code == 200 and r.json() == {"ok": True}
    return r.cookies[auth.COOKIE_NAME]


def test_D26_auth_off_every_console_route_is_open(client: TestClient) -> None:
    """Without ``CONSOLE_PASSCODE`` nothing needs sign-in and ``/api/auth/me`` says so."""
    assert client.get("/api/auth/me").json() == {"authenticated": True, "auth_required": False, "role": "marico"}
    assert client.get("/api/plan").status_code == 200 and client.get("/api/live/devices").status_code == 200
    assert client.post("/api/auth/login", json={"passcode": "anything"}).json() == {"ok": True,
                                                                                   "auth_required": False}
    with client.websocket_connect("/ws/console") as console:
        assert recv(console)["type"] == "hello"


def test_D26_auth_on_console_and_oms_routes_require_sign_in(client: TestClient,
                                                            monkeypatch: pytest.MonkeyPatch) -> None:
    """With a passcode every console and OMS route answers 401 to anonymous callers; public routes stay open."""
    _enable(monkeypatch)
    assert client.get("/api/auth/me").json() == {"authenticated": False, "auth_required": True, "role": None}
    for method, path in PROTECTED:
        assert client.request(method, path, json={}).status_code == 401, (method, path)
    assert client.get("/healthz").status_code == 200
    assert client.get("/health").json() == {"ok": True}  # the path Cloud Run lets through
    assert client.get("/api/public/config").json()["auth_required"] is True
    assert len(client.get("/api/public/retailers").json()) == 100
    with client.websocket_connect("/ws/device?retailer_id=R059") as device:  # phones never sign in
        assert recv(device)["type"] == "welcome"


def test_D26_login_success_and_failure_then_logout(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Wrong passcode: 401. Right one: HttpOnly SameSite=Lax cookie that opens the console. Logout closes it."""
    _enable(monkeypatch)
    wrong = client.post("/api/auth/login", json={"passcode": "nope"})
    assert wrong.status_code == 401 and wrong.json() == {"detail": "wrong passcode"}
    r = client.post("/api/auth/login", json={"passcode": f"  {PASSCODE} "})  # surrounding spaces are ignored
    set_cookie = r.headers["set-cookie"].lower()
    assert r.status_code == 200 and "mtc_session=" in set_cookie and "httponly" in set_cookie
    assert "samesite=lax" in set_cookie and "secure" not in set_cookie
    assert client.get("/api/plan").status_code == 200
    assert client.get("/api/auth/me").json() == {"authenticated": True, "auth_required": True, "role": "marico"}
    client.post("/api/auth/logout")
    assert client.get("/api/plan").status_code == 401


def test_D26_cookie_is_secure_behind_https_proxy(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Behind Cloud Run's TLS front end (``X-Forwarded-Proto: https``) the cookie carries the Secure flag."""
    _enable(monkeypatch)
    r = client.post("/api/auth/login", json={"passcode": PASSCODE}, headers={"X-Forwarded-Proto": "https"})
    assert "secure" in r.headers["set-cookie"].lower()


def test_D26_tampered_expired_and_rotated_cookies_are_rejected(client: TestClient,
                                                           monkeypatch: pytest.MonkeyPatch) -> None:
    """A changed signature, an expired session or a changed passcode all invalidate the cookie."""
    _enable(monkeypatch)
    good = _login(client)
    client.cookies.clear()
    tampered = good[:-1] + ("0" if good[-1] != "0" else "1")
    expired = auth.issue_session(1, now=time.time() - 7200)
    for value, status in ((good, 200), (tampered, 401), (expired, 401), ("garbage", 401)):
        assert client.get("/api/plan", headers={"Cookie": f"{auth.COOKIE_NAME}={value}"}).status_code == status
    monkeypatch.setenv("CONSOLE_PASSCODE", "a-new-passcode")
    assert client.get("/api/plan", headers={"Cookie": f"{auth.COOKIE_NAME}={good}"}).status_code == 401


@pytest.mark.parametrize("expiry", ["²", "٣٣", "1¹", ""])
def test_D26_malformed_cookie_expiry_is_rejected_without_an_exception(monkeypatch: pytest.MonkeyPatch,
                                                                   expiry: str) -> None:
    """A cookie whose expiry is not ASCII digits is simply invalid (401), never an unhandled exception (HTTP 500).

    ``str.isdigit()`` is True for characters such as "²" that ``int()`` rejects; a raw client can send such bytes
    (obs-text) in its Cookie header, and an unguarded ``int()`` would raise ``ValueError`` on every console route
    and the console socket.
    """
    _enable(monkeypatch)
    assert auth.verify_session(f"{auth.ROLE}.{expiry}.{'0' * 64}") is None


def test_D26_login_rate_limited_per_client_ip(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """After 10 failures from one IP even the right passcode gets 429 (with Retry-After); other IPs still work."""
    _enable(monkeypatch)
    for _ in range(auth.MAX_FAILED_LOGINS):
        assert client.post("/api/auth/login", json={"passcode": "guess"}).status_code == 401
    blocked = client.post("/api/auth/login", json={"passcode": PASSCODE})
    assert blocked.status_code == 429 and int(blocked.headers["retry-after"]) > 0
    assert _login(client, **{"X-Forwarded-For": "203.0.113.7"})


def test_D26_rate_limiter_window_expires() -> None:
    """Failures older than the window stop counting (injected clock); a success clears an IP's count."""
    now = [1000.0]
    limiter = auth.LoginRateLimiter(max_failures=2, window_s=60, clock=lambda: now[0])
    limiter.record_failure("1.1.1.1")
    limiter.record_failure("1.1.1.1")
    assert limiter.retry_after("1.1.1.1") > 0 and limiter.retry_after("2.2.2.2") == 0
    now[0] += 61
    assert limiter.retry_after("1.1.1.1") == 0
    limiter.record_failure("1.1.1.1")
    limiter.reset("1.1.1.1")
    assert limiter.retry_after("1.1.1.1") == 0


def test_D26_console_socket_needs_cookie_and_same_origin(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """With sign-in on, ``/ws/console`` closes 4401 without a cookie or from another site's page; else hello."""
    _enable(monkeypatch)
    cookie = _login(client)
    client.cookies.clear()
    signed = {"Cookie": f"{auth.COOKIE_NAME}={cookie}"}
    cases = [({}, 4401), ({**signed, "Origin": "https://evil.example"}, 4401), (signed, None),
             ({**signed, "Origin": "http://testserver"}, None)]
    for headers, code in cases:
        with client.websocket_connect("/ws/console", headers=headers) as console:
            if code is None:
                assert recv(console)["type"] == "hello"
            else:
                with pytest.raises(WebSocketDisconnect) as exc:
                    recv(console)
                assert exc.value.code == code
