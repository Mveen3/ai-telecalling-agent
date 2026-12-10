"""The production ASGI app of the hosted demo: pages, console and OMS API, sign-in, phone presence and live calls.

Run::

    uvicorn telecaller.web.main:app --port 8000          # laptop: open http://localhost:8000
    # container (see Dockerfile): uvicorn telecaller.web.main:app --host 0.0.0.0 --port $PORT --proxy-headers ...

What this module owns:
* ``create_app()``: one FastAPI app that serves the console and mock-OMS API (``telecaller.api.console_api.router``),
  the live-demo endpoints (``telecaller.web.routes.router``), the three pages (``/``, ``/console``, ``/retailer``)
  and the static assets (``/assets``);
* the wiring: the dialogue engine is built WITH the LLM chain (``providers.llm.build_chain``) unless
  ``TELECALLER_DISABLE_LLM=1``, and it is the one engine that console text calls and live voice calls share (the
  hub reads ``console_api.REPO`` / ``console_api.ENGINE`` through accessors);
* the life cycle: the event bus is bound to the server's event loop at start-up (text calls publish from worker
  threads), the text-message outreach scheduler runs while the server runs (``telecaller.web.messages``), and
  running voice calls are ended gracefully at shutdown (each stores its call log).

What it must never do: hold business logic, log secrets, or reach the network at import or construction time
(``build_chain`` makes no network call; the database is local SQLite).
REQ: DL-A (hosted working prototype), FR-01, FC-01, FC-11.
"""

from __future__ import annotations

import asyncio
import html
import logging
import os
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from telecaller import __version__
from telecaller.api import console_api
from telecaller.config import Settings
from telecaller.data.repository import SQLiteRepository
from telecaller.dialogue.engine import DialogueEngine
from telecaller.providers.llm import build_chain
from telecaller.web import auth
from telecaller.web import messages as text_messages
from telecaller.web.presence import LiveHub, VoiceRunner, build_hub
from telecaller.web.routes import RUNNER_CANCEL_WAIT_S
from telecaller.web.routes import router as live_router

log = logging.getLogger("telecaller.web.main")

#: The static UI (plain HTML/CSS/ES modules, no build step; written and owned by the UI layer).
UI_DIR = Path(__file__).resolve().parents[1] / "ui"
#: Page URL -> HTML file inside ``UI_DIR``.
PAGES = {"/": "index.html", "/console": "console.html", "/retailer": "retailer.html"}
#: Environment variable that switches the LLM off (tests, offline rehearsals): "1", "true", "yes" or "on".
DISABLE_LLM_ENV = "TELECALLER_DISABLE_LLM"
#: Response headers for the HTML pages.
#: Decision: ``no-cache`` (revalidate every time) over long-lived caching for the pages, because a redeploy must
#: reach phones and consoles that are already open at once; ETag revalidation keeps the repeat cost tiny.
PAGE_HEADERS = {"Cache-Control": "no-cache"}
#: URL prefix of the static UI assets (scripts, styles, icons).
ASSETS_PREFIX = "/assets/"
#: Cache policy for the static assets.
#: Decision: ``no-cache`` (ETag revalidation) for the assets too, over fingerprinted file names with long-lived
#: caching, because the UI has no build step to fingerprint files; without an explicit header browsers cache the
#: ES modules heuristically for hours, so a redeploy could pair new HTML with stale scripts and styles.
ASSET_CACHE_CONTROL = "no-cache"
#: Security headers added to every HTTP response (WebSocket upgrades are left alone).
SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "same-origin",
    # The console shows call records: no other site may frame it (click-jacking); same-origin framing stays allowed.
    "X-Frame-Options": "SAMEORIGIN",
    # Only our own pages may ask for the microphone (the retailer phone page needs it); nothing needs the camera.
    "Permissions-Policy": "microphone=(self), camera=()",
}
#: Shown when a page file is missing (HTTP 503, so monitors and browsers retry instead of caching it).
PLACEHOLDER_HTML = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Marico telecalling demo</title></head>
<body style="font-family: system-ui, sans-serif; max-width: 34rem; margin: 4rem auto; padding: 0 1rem">
<h1>Almost ready</h1><p>The page <code>{name}</code> is not available yet. Please try again in a minute.</p>
<p><a href="/">Back to the start page</a></p></body></html>
"""


class SecurityHeadersMiddleware:
    """Pure ASGI middleware that adds ``SECURITY_HEADERS`` to every HTTP response (and the asset cache policy).

    Decision: a pure ASGI middleware over ``@app.middleware("http")`` (``BaseHTTPMiddleware``), because that wraps
    every response body in an extra task and stream; this one edits only the response start and skips WebSockets.
    """

    def __init__(self, app: ASGIApp) -> None:
        """Wrap an ASGI app.

        Args:
            app: The inner application.
        """
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Serve one connection, adding the headers to HTTP responses.

        Args:
            scope: ASGI connection scope.
            receive: ASGI receive callable.
            send: ASGI send callable.
        """
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_with_headers(message: Message) -> None:
            """Add the headers to the response-start message, then forward every message.

            Args:
                message: An ASGI message from the inner app.
            """
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                for name, value in SECURITY_HEADERS.items():
                    headers.setdefault(name, value)
                if scope.get("path", "").startswith(ASSETS_PREFIX):
                    headers.setdefault("Cache-Control", ASSET_CACHE_CONTROL)
            await send(message)

        await self.app(scope, receive, send_with_headers)


def configure_logging() -> None:
    """Show the app's own INFO logs (ringing, answered, ended, failed sign-ins) next to uvicorn's on stderr.

    uvicorn configures only its own loggers, so without this the ``telecaller.*`` INFO lines would be dropped and
    Cloud Run's log viewer would show only warnings.

    Decision: one stderr handler on the ``telecaller`` logger, only when it and the root logger have none, over
    ``logging.basicConfig``, so a server ``--log-config`` or the test runner keeps its own logging set-up.
    """
    logger = logging.getLogger("telecaller")
    if logger.handlers or logging.getLogger().handlers:
        return
    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter("%(levelname)s:     %(name)s: %(message)s"))
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)


def llm_disabled() -> bool:
    """Whether the LLM is switched off by ``TELECALLER_DISABLE_LLM`` (tests set it; see ``tests/conftest.py``).

    Returns:
        True for "1", "true", "yes" or "on" (any case).
    """
    return os.environ.get(DISABLE_LLM_ENV, "").strip().lower() in {"1", "true", "yes", "on"}


def build_engine(repo: SQLiteRepository, settings: Settings, *, use_llm: bool | None = None) -> DialogueEngine:
    """The dialogue engine for console text calls and live voice calls.

    Without the LLM the engine still runs every deterministic rule (identity, orders, read-back, compliance) and
    speaks its scripted safe reply where an open-ended answer would need the model.

    Args:
        repo: The shared repository.
        settings: Settings (``settings.llm`` describes the chain: Gemini primary, Sarvam hedged fallback).
        use_llm: Force the LLM on or off; None = on unless ``TELECALLER_DISABLE_LLM`` is set.

    Returns:
        The engine.
    """
    if use_llm is None:
        use_llm = not llm_disabled()
    # build_chain only reads settings and key names: it makes no network call, and a provider without credentials
    # is skipped with a logged warning (the chain then degrades to the scripted safe reply).
    return DialogueEngine(repo, settings, llm=build_chain(settings.llm) if use_llm else None)


def current_repo() -> SQLiteRepository:
    """The repository the console API uses right now (tests swap it; ``/api/reset`` re-seeds it in place).

    Returns:
        ``telecaller.api.console_api.REPO``.
    """
    return console_api.REPO


def current_engine() -> DialogueEngine:
    """The engine the console API uses right now (set by ``create_app``; tests may swap it).

    Returns:
        ``telecaller.api.console_api.ENGINE``.
    """
    return console_api.ENGINE


def page_response(name: str, ui_dir: Path | None = None) -> Response:
    """One HTML page from the UI folder, or a small 503 placeholder when the file is missing.

    Args:
        name: File name inside the UI folder, e.g. ``"console.html"``.
        ui_dir: UI folder (default ``UI_DIR``, read at call time so tests can point it elsewhere).

    Returns:
        A ``FileResponse`` (200, revalidated on every load) or an ``HTMLResponse`` (503 with ``Retry-After``).
    """
    path = (ui_dir or UI_DIR) / name
    if not path.is_file():
        log.warning("page %s is missing; serving the placeholder", name)
        return HTMLResponse(PLACEHOLDER_HTML.format(name=html.escape(name)), status_code=503,
                            headers={"Retry-After": "30", **PAGE_HEADERS})
    return FileResponse(path, media_type="text/html; charset=utf-8", headers=PAGE_HEADERS)


def page_endpoint(name: str) -> Callable[[], Awaitable[Response]]:
    """A GET handler that serves one page.

    Args:
        name: File name inside the UI folder.

    Returns:
        An async endpoint without parameters.
    """
    async def page() -> Response:
        """Serve the page (looked up on every request, so a page added after start-up appears without a restart).

        Returns:
            The page or the placeholder.
        """
        return page_response(name)

    page.__name__ = f"page_{name.removesuffix('.html')}"
    return page


async def favicon() -> RedirectResponse:
    """Browsers ask for ``/favicon.ico`` on their own; point them at the SVG icon in the assets.

    Returns:
        A temporary redirect (the icon may move with the UI).
    """
    return RedirectResponse("/assets/favicon.svg", status_code=307)


def ensure_database(repo: SQLiteRepository) -> int:
    """Make sure the demo database holds the seeded master data (re-seed if it was emptied).

    The repository already creates and seeds a new database file when ``console_api`` is imported (the file may sit
    on ``/tmp`` on Cloud Run via ``TELECALLER_DB_PATH``); this is the start-up check that it really did.

    Args:
        repo: The shared repository.

    Returns:
        The number of retailers available.
    """
    count = len(repo.retailers())
    if count == 0:
        log.warning("database has no retailers; re-seeding from the workbook")
        console_api._reseed()
        count = len(current_repo().retailers())
    return count


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Start-up and shutdown of the web app.

    Start-up: check the database, bind the event bus to this event loop, start the text-message outreach scheduler.
    Shutdown: stop the scheduler, cancel running voice calls (each ends gracefully and stores its call log), wait
    briefly, unbind the bus.

    Args:
        app: The app (``app.state.live`` holds the hub).

    Yields:
        Nothing; the server runs while suspended here.
    """
    hub: LiveHub = app.state.live
    retailers = await asyncio.to_thread(ensure_database, hub.repo())
    hub.bus.bind_loop(asyncio.get_running_loop())
    # The text message channel's outreach scheduler: first round one interval after start-up, never at boot.
    outreach = text_messages.start_outreach(app)
    log.info("web app ready: %d retailers, LLM %s, console sign-in %s, message outreach %s", retailers,
             "on" if hub.engine().llm is not None else "off", "on" if auth.auth_required() else "off",
             "on" if outreach else "off")
    try:
        yield
    finally:
        await text_messages.stop_outreach(app)
        tasks = hub.calls.shutdown()
        if tasks:
            await asyncio.wait(tasks, timeout=RUNNER_CANCEL_WAIT_S)
        hub.bus.unbind_loop()


def create_app(*, voice_runner: VoiceRunner | None = None, use_llm: bool | None = None) -> FastAPI:
    """Build the hosted-demo app.

    Side effect: ``console_api.ENGINE`` is replaced by an engine built here (with the LLM chain unless disabled), so
    console text calls and live voice calls use the same engine.

    Args:
        voice_runner: The voice pipeline entry point (tests inject a fake); None = import
            ``telecaller.channels.voice_ws.run_voice_call`` lazily when the first call is answered.
        use_llm: Force the LLM on or off; None = on unless ``TELECALLER_DISABLE_LLM`` is set.

    Returns:
        The FastAPI app.
    """
    configure_logging()
    settings = console_api.SETTINGS
    console_api.ENGINE = build_engine(console_api.REPO, settings, use_llm=use_llm)
    # Decision: no /docs, /redoc or /openapi.json while sign-in is on, over FastAPI's defaults, because they list
    # every route (reset, OMS, live calls) to anyone with the public URL; local runs without a passcode keep them.
    docs: dict[str, Any] = {"docs_url": None, "redoc_url": None, "openapi_url": None} if auth.auth_required() else {}
    app = FastAPI(title="Marico GT telecalling: hosted demo", version=__version__, lifespan=lifespan, **docs)
    # Decision: accessors over the objects themselves, because console_api owns them and tests (and the reset)
    # swap or re-seed them; voice calls must always see what text calls see.
    app.state.live = build_hub(settings, current_repo, current_engine, voice_runner)
    app.add_middleware(SecurityHeadersMiddleware)
    app.include_router(console_api.router)
    app.include_router(live_router)
    # Text messages: same repository and engine as calls; events go through the same hub (consoles and phones).
    text_messages.build_messaging(app, settings, current_repo, current_engine, app.state.live)
    app.include_router(text_messages.router)
    assets = UI_DIR / "assets"
    if assets.is_dir():
        app.mount("/assets", StaticFiles(directory=assets), name="assets")
    else:  # the pages still load (unstyled) and the API works
        log.warning("UI assets folder %s is missing; /assets is not served", assets)
    for url, name in PAGES.items():
        app.add_api_route(url, page_endpoint(name), methods=["GET"], include_in_schema=False,
                          response_class=HTMLResponse)
    app.add_api_route("/favicon.ico", favicon, methods=["GET"], include_in_schema=False)
    return app


_APP: FastAPI | None = None


def __getattr__(name: str) -> Any:
    """Build the module-level ``app`` on first access (``uvicorn telecaller.web.main:app`` reads it).

    Decision: a lazy module attribute (PEP 562) over ``app = create_app()`` at import, because importing this module
    (tests, tooling) must not build an LLM chain or replace the console engine; only the server asks for ``app``.

    Args:
        name: Attribute name.

    Returns:
        The app for ``"app"``.

    Raises:
        AttributeError: For any other missing attribute.
    """
    global _APP
    if name == "app":
        if _APP is None:
            _APP = create_app()
        return _APP
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
