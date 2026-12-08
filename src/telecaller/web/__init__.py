"""The hosted-demo web layer: Marico console sign-in, retailer phone presence, ringing and the live voice socket.

Modules (each owns one concern):
* ``auth``     - shared-passcode sign-in, the signed ``mtc_session`` cookie, the failed-login rate limit and the
  FastAPI / WebSocket guards;
* ``events``   - the in-process event bus that fans call and device events out to every open console;
* ``presence`` - the registries of joined phones ("devices") and console-initiated calls
  (ringing -> in call -> ended), plus the glue that publishes a voice call's events;
* ``routes``   - the HTTP and WebSocket endpoints of the live demo;
* ``main``     - the production ASGI app (``uvicorn telecaller.web.main:app``).

What this package must never do: hold business logic (the dialogue engine decides every conversational step), or
import ``main``/``routes`` here, because ``telecaller.api.console_api`` imports ``web.auth`` and ``web.main`` imports
``console_api`` (an eager import here would create an import cycle).
"""
