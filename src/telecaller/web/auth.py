"""Marico console sign-in: a shared passcode, a signed session cookie and a failed-attempt rate limit.

What this module owns:
* whether sign-in is required at all: only when ``CONSOLE_PASSCODE`` is set. It is read from the environment on
  every request (not at import), so an operator or a test can switch it without a restart;
* the session cookie ``mtc_session`` = ``<role>.<expiry>.<signature>``: HMAC-SHA256 over the role, the expiry and
  a fingerprint of the current passcode, keyed by ``SESSION_SECRET`` (or a random per-process key when unset);
* the login rate limit: 10 failed attempts per client IP per 10 minutes, then HTTP 429;
* the guards: ``require_marico`` (a FastAPI dependency, HTTP 401) and ``websocket_allowed`` (the console socket
  closes with 4401).

What it must never do: log or echo the passcode, the secret or a cookie value; keep user accounts (the demo has one
shared role, ``marico``); or guard the retailer phone pages, which show synthetic data only.

Decision: a stateless HMAC-signed cookie over server-side sessions, because the demo runs one Cloud Run instance with
no session store, the cookie needs no extra dependency, and rotating the passcode or the secret invalidates every
session at once (both are inside the signature). Rejected: HTTP Basic auth (the browser's native prompt cannot be
styled or signed out of, and some browsers re-prompt on WebSocket upgrades) and an identity provider such as Google
IAP or OAuth (real accounts and set-up time for a shared demo login).
REQ: DL-A (the hosted working prototype); the console shows call records, so it is access-controlled even though
every record is synthetic.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import threading
import time
from collections import deque
from collections.abc import Callable
from urllib.parse import urlsplit

from fastapi import HTTPException, Request
from starlette.requests import HTTPConnection
from starlette.responses import Response

#: Cookie that carries the signed session.
COOKIE_NAME = "mtc_session"
#: The only role: the Marico team. Retailers never sign in (their pages are public and synthetic).
ROLE = "marico"
#: Environment variable that enables sign-in when it holds a non-empty passcode.
PASSCODE_ENV = "CONSOLE_PASSCODE"
#: Environment variable with the cookie-signing secret.
SECRET_ENV = "SESSION_SECRET"
#: Failed sign-ins allowed per client IP inside the window before HTTP 429.
MAX_FAILED_LOGINS = 10
#: Length of the failed-attempt window in seconds (10 minutes).
FAILED_LOGIN_WINDOW_S = 600

# Decision: a random per-process key when SESSION_SECRET is unset, over a fixed fallback key, because a key that is
# written in the code would let anyone forge a session. The cost: a restart signs everybody out, so the deployment
# should set SESSION_SECRET (Secret Manager) to keep sessions across restarts.
_PROCESS_KEY = secrets.token_bytes(32)


def auth_required() -> bool:
    """Whether the Marico console requires sign-in (``CONSOLE_PASSCODE`` holds a non-empty value).

    Returns:
        True when a passcode is configured.
    """
    return bool(os.environ.get(PASSCODE_ENV, "").strip())


def signing_key() -> bytes:
    """The HMAC key: ``SESSION_SECRET`` when set, else the random per-process key.

    Returns:
        Key bytes (never logged).
    """
    secret = os.environ.get(SECRET_ENV, "")
    return secret.encode("utf-8") if secret else _PROCESS_KEY


def sign(message: str) -> str:
    """HMAC-SHA256 of a message with the signing key, as hex (session cookies and ring tokens).

    Callers prefix the message with its purpose ("session|", "ring|") so a value signed for one use can never be
    replayed as the other (domain separation).

    Args:
        message: Text to sign.

    Returns:
        64 hex characters.
    """
    return hmac.new(signing_key(), message.encode("utf-8"), hashlib.sha256).hexdigest()


def _passcode_fingerprint() -> str:
    """SHA-256 of the configured passcode, mixed into every session signature.

    Decision: binding sessions to the passcode over a separate session-version counter, because changing the
    passcode is the natural "sign everybody out" action for a shared login and needs no extra state.

    Returns:
        Hex digest (empty passcode hashes to a constant; that case never signs sessions).
    """
    return hashlib.sha256(os.environ.get(PASSCODE_ENV, "").strip().encode("utf-8")).hexdigest()


def check_passcode(given: str) -> bool:
    """Compare a typed passcode with the configured one in constant time.

    Decision: compare SHA-256 digests with ``hmac.compare_digest`` over comparing the raw strings, because the digests
    have a fixed length, so neither the content nor the length of the passcode leaks through timing.

    Args:
        given: What the user typed (surrounding spaces are ignored).

    Returns:
        True on a match; always False when no passcode is configured.
    """
    expected = os.environ.get(PASSCODE_ENV, "").strip()
    if not expected:
        return False
    a = hashlib.sha256(given.strip().encode("utf-8")).digest()
    b = hashlib.sha256(expected.encode("utf-8")).digest()
    return hmac.compare_digest(a, b)


def _session_message(role: str, expiry: int) -> str:
    """The exact text a session signature covers.

    Args:
        role: Session role.
        expiry: Unix time (seconds) after which the session is invalid.

    Returns:
        The message to sign.
    """
    return f"session|{role}|{expiry}|{_passcode_fingerprint()}"


def issue_session(hours: float, role: str = ROLE, now: float | None = None) -> str:
    """Create a signed session value.

    Args:
        hours: Lifetime (``web.session_hours``).
        role: Session role.
        now: Unix time to start from (tests); defaults to the current time.

    Returns:
        ``"<role>.<expiry>.<hex signature>"``.
    """
    expiry = int((time.time() if now is None else now) + hours * 3600)
    return f"{role}.{expiry}.{sign(_session_message(role, expiry))}"


def verify_session(value: str | None, now: float | None = None) -> str | None:
    """Check a session value: format, signature (constant time) and expiry.

    Args:
        value: The cookie value, or None.
        now: Unix time to check against (tests); defaults to the current time.

    Returns:
        The role when valid, else None (tampered, expired, signed under another secret or passcode, or malformed).
    """
    if not value:
        return None
    parts = value.split(".")
    if len(parts) != 3:
        return None
    role, expiry_text, signature = parts
    # ASCII digits only: str.isdigit() also accepts characters such as "²" that int() rejects, and the cookie is
    # attacker-controlled text, so a raw client could otherwise turn a 401 into an unhandled ValueError (HTTP 500).
    if role != ROLE or not (expiry_text.isascii() and expiry_text.isdigit()):
        return None
    expiry = int(expiry_text)
    expected = sign(_session_message(role, expiry))
    # Bytes, not str: compare_digest refuses non-ASCII str, and a cookie is attacker-controlled text.
    if not hmac.compare_digest(signature.encode("utf-8"), expected.encode("utf-8")):
        return None
    if expiry < (time.time() if now is None else now):
        return None
    return role


def is_secure_request(conn: HTTPConnection) -> bool:
    """Whether the browser reached us over TLS (directly, or through Cloud Run's front end).

    Cloud Run terminates TLS and forwards plain HTTP with ``X-Forwarded-Proto: https``; uvicorn only rewrites the
    scheme when started with ``--proxy-headers``, so the header is checked here as well.

    Args:
        conn: The HTTP request or WebSocket.

    Returns:
        True for https/wss.
    """
    forwarded = conn.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower()
    return conn.url.scheme in ("https", "wss") or forwarded in ("https", "wss")


def client_ip(conn: HTTPConnection) -> str:
    """The client address used to key the login rate limit.

    Decision: the right-most ``X-Forwarded-For`` entry over the left-most, because the right-most hop is the one
    appended by the proxy in front of us (Cloud Run's front end) and cannot be forged by the client, while the
    left-most is whatever the client chose to send, which would let an attacker dodge the limit with a fresh value
    per attempt. Revisit if a load balancer is added in front of Cloud Run: it appends its own address, so the
    second-from-right entry would be the client.

    Args:
        conn: The HTTP request or WebSocket.

    Returns:
        An IP address string ("unknown" when none is available).
    """
    hops = [h.strip() for h in conn.headers.get("x-forwarded-for", "").split(",") if h.strip()]
    if hops:
        return hops[-1]
    return conn.client.host if conn.client else "unknown"


class LoginRateLimiter:
    """Failed sign-in attempts per client IP in a sliding window (brute-force guard for the shared passcode).

    Decision: count failures only (a successful sign-in clears the IP's count) and block every attempt, right or
    wrong, once the limit is reached, because otherwise the limiter would still confirm a correct guess.
    """

    def __init__(self, max_failures: int = MAX_FAILED_LOGINS, window_s: float = FAILED_LOGIN_WINDOW_S,
                 max_tracked: int = 10_000, clock: Callable[[], float] = time.monotonic) -> None:
        """Configure the limiter.

        Args:
            max_failures: Failures allowed inside the window.
            window_s: Window length in seconds.
            max_tracked: Most IPs kept in memory (the oldest is dropped first), so a flood of addresses cannot
                exhaust memory.
            clock: Monotonic clock (tests can inject one).
        """
        self.max_failures, self.window_s, self.max_tracked, self.clock = max_failures, window_s, max_tracked, clock
        self._failures: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    def _recent(self, ip: str, now: float) -> deque[float]:
        """Drop failures older than the window and return what is left (caller holds the lock).

        Args:
            ip: Client address.
            now: Current clock value.

        Returns:
            The IP's failure times inside the window.
        """
        times = self._failures.get(ip, deque())
        while times and now - times[0] >= self.window_s:
            times.popleft()
        if not times:
            self._failures.pop(ip, None)
        return times

    def retry_after(self, ip: str) -> int:
        """Seconds until the IP may try again (0 = allowed now).

        Args:
            ip: Client address.

        Returns:
            Whole seconds, at least 1 when blocked.
        """
        with self._lock:
            now = self.clock()
            times = self._recent(ip, now)
            if len(times) < self.max_failures:
                return 0
            return max(1, int(self.window_s - (now - times[0])) + 1)

    def record_failure(self, ip: str) -> None:
        """Count one failed attempt.

        Args:
            ip: Client address.
        """
        with self._lock:
            now = self.clock()
            times = self._recent(ip, now)
            times.append(now)
            self._failures[ip] = times
            while len(self._failures) > self.max_tracked:
                self._failures.pop(next(iter(self._failures)))

    def reset(self, ip: str) -> None:
        """Forget an IP's failures (after a successful sign-in).

        Args:
            ip: Client address.
        """
        with self._lock:
            self._failures.pop(ip, None)

    def clear(self) -> None:
        """Forget every IP (tests)."""
        with self._lock:
            self._failures.clear()


#: The process-wide limiter (one Cloud Run instance; a multi-instance deployment would keep it in Redis).
LIMITER = LoginRateLimiter()


def session_role(conn: HTTPConnection) -> str | None:
    """The caller's role: ``marico`` when signed in or when sign-in is disabled, else None.

    Args:
        conn: The HTTP request or WebSocket.

    Returns:
        The role or None.
    """
    if not auth_required():
        return ROLE
    return verify_session(conn.cookies.get(COOKIE_NAME))


async def require_marico(request: Request) -> str:
    """FastAPI dependency for console and OMS routes: 401 unless signed in (open when sign-in is disabled).

    Decision: ``async`` over a plain function, because the check is pure CPU (an HMAC) and would otherwise take a
    thread-pool hop on every console request.

    Args:
        request: The request.

    Returns:
        The role.

    Raises:
        HTTPException: 401 when sign-in is required and the cookie is missing, tampered or expired.
    """
    role = session_role(request)
    if role is None:
        raise HTTPException(status_code=401, detail="sign in required")
    return role


def same_origin(conn: HTTPConnection) -> bool:
    """Whether a browser's ``Origin`` header names this host (no header = not a browser page = allowed).

    Decision: check the Origin on the console socket in addition to the SameSite cookie, because browsers enforce
    the same-origin policy for fetches but not for WebSocket handshakes; the check is a cheap second guard against
    another site opening the console feed with the user's cookie.

    Args:
        conn: The WebSocket (or request).

    Returns:
        True when there is no Origin, or its host equals ``Host`` or ``X-Forwarded-Host``.
    """
    origin = conn.headers.get("origin")
    if not origin:
        return True
    netloc = urlsplit(origin).netloc.lower()
    forwarded_host = conn.headers.get("x-forwarded-host", "").split(",")[0].strip().lower()
    hosts = {conn.headers.get("host", "").lower(), forwarded_host} - {""}
    return netloc in hosts


def websocket_allowed(conn: HTTPConnection) -> bool:
    """Guard for the console WebSocket: open when sign-in is disabled, else a valid cookie from this origin.

    Args:
        conn: The WebSocket.

    Returns:
        True when the socket may stay open.
    """
    if not auth_required():
        return True
    return session_role(conn) is not None and same_origin(conn)


def set_session_cookie(response: Response, conn: HTTPConnection, hours: float) -> None:
    """Attach a fresh signed session cookie.

    HttpOnly (page scripts cannot read it), SameSite=Lax (other sites' forms and fetches do not carry it) and Secure
    whenever the browser came over https.

    Args:
        response: The response to modify.
        conn: The request (decides the Secure flag).
        hours: Session lifetime.
    """
    response.set_cookie(COOKIE_NAME, issue_session(hours), max_age=int(hours * 3600), path="/", httponly=True,
                        samesite="lax", secure=is_secure_request(conn))


def clear_session_cookie(response: Response, conn: HTTPConnection) -> None:
    """Remove the session cookie (sign out).

    Args:
        response: The response to modify.
        conn: The request (decides the Secure flag, which must match the one used when setting it).
    """
    response.delete_cookie(COOKIE_NAME, path="/", httponly=True, samesite="lax", secure=is_secure_request(conn))
