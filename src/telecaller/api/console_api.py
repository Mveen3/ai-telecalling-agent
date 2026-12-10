"""The console and mock-OMS API as one router, plus a standalone app (decisions D15, D17).

The hosted demo serves this router inside ``telecaller.web.main`` (pages, sign-in, live phone calls)::

    uvicorn telecaller.web.main:app --port 8000      # then open http://localhost:8000

``app`` below is the same API on its own (no pages, no live calls): tests and scripts import it without the web
layer. Importing this module opens (and, when new, seeds) the SQLite database named by ``paths.database`` (the
``TELECALLER_DB_PATH`` environment variable can move it, e.g. to ``/tmp`` on Cloud Run).

Mock OMS (the integration contract, ``docs/order.schema.json``; rules in ``telecaller.domain.oms``, which the cart
also calls for every confirmed call order):
* ``POST /oms/v1/orders`` validates the order's shape and meaning (422), honours the ``Idempotency-Key`` header (the
  same key and body return the first acknowledgement with ``duplicate`` true, never a second order; the same key
  with another body, or a known ``order_id`` under a new key, is 409), checks a new order against the stock
  available at the mapped distributor (409 when short) and answers ``ACCEPTED`` with its own ``oms_order_id``;
* ``GET /oms/v1/orders/{order_id}``.

Ops console (read-mostly JSON endpoints behind a static page, no build step):
* ``/api/plan`` (call plan per window with "why now" and do-not-call suppression),
* ``/api/records`` (orders, callbacks, complaints, demand gaps, insights, DNC updates),
* ``/api/escalations`` + ``POST /api/escalations/{id}`` (the human review queue: assign, resolve, close),
* ``/api/do-not-call``, ``GET``/``POST /api/retailers/{id}/do-not-call`` (do-not-call admin: who is on the list and
  why; staff allow calls again after a re-consent, or mark a shop do not call, each decision audited with who,
  when and why),
* ``/api/kpis`` (calls, conversion, average order value, lines per order, cross-sell acceptance),
* ``/api/insights`` (sales, suggestion funnel, lost demand, due pipeline, stock risk, service queue, highlights) and
  the downloads ``/api/export/orders.{xlsx,csv}`` and ``/api/export/insights.{xlsx,csv}``,
* ``POST /api/text-call/...`` lets the console drive a text call with the same engine as voice calls; each
  response carries the call ``snapshot`` and, inside the web app, every turn is published to the live consoles,
* ``POST /api/reset`` re-seeds the demo data (and, inside the web app, hangs up live calls first).

Access: when ``CONSOLE_PASSCODE`` is set, every route here requires the Marico sign-in (``web.auth.require_marico``,
HTTP 401 otherwise); with no passcode the routes are open and behave exactly as before sign-in existed.
What this module must never do: hold conversation logic (the dialogue engine decides every step) or reach the
network (the OMS is a local mock).

Decision: FastAPI + a static HTML/JS page over a React build, because one process serves the API and the page, it
opens in any browser without tooling, and a working agent matters more than UI polish.
Decision: an ``APIRouter`` that the web app includes, over mutating this module's ``app``, because a router can be
included into fresh apps (one per test) without duplicate routes, and the standalone ``app`` still serves scripts.
REQ: FR-11, FC-09, FC-11, FC-12, DL-A, E60, E62, I6.
"""

from __future__ import annotations

import asyncio
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, Depends, FastAPI, Header, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from telecaller import __version__
from telecaller.api.exports import kpi_table, order_tables, to_csv, to_xlsx
from telecaller.api.insights import build_insights
from telecaller.config import load_settings
from telecaller.data.repository import SQLiteRepository
from telecaller.dialogue.engine import DialogueEngine, Session
from telecaller.dialogue.snapshot import call_snapshot
from telecaller.domain.oms import OMSRejected, submit_order
from telecaller.domain.outcomes import Order
from telecaller.domain.planner import override_flags, plan_window, precall_check
from telecaller.web.auth import require_marico, same_origin
from telecaller.web.events import call_summary

if TYPE_CHECKING:
    from telecaller.web.presence import LiveHub

SETTINGS = load_settings()
REPO = SQLiteRepository(SETTINGS.paths.resolve(SETTINGS.paths.database),
                        SETTINGS.paths.resolve(SETTINGS.paths.workbook))
#: The engine for console text calls; ``telecaller.web.main.create_app`` replaces it with one that has the LLM chain
#: (live voice calls reach it through the hub's accessor, so both channels share one engine).
ENGINE = DialogueEngine(REPO, SETTINGS)
#: Most console text calls kept in memory; the oldest is dropped first (each holds a session with its cart).
MAX_TEXT_CALLS = 200


@dataclass
class TextCall:
    """One console text call: the engine session plus what the live feed needs (start time, one-time end notice)."""

    sess: Session
    started: float = field(default_factory=time.monotonic)
    # Decision: one lock per call, so two quick submissions from the console are handled one after the other
    # instead of running the engine concurrently on the same session (cart versions could interleave).
    lock: threading.Lock = field(default_factory=threading.Lock)
    ended_published: bool = False


#: Console text calls by call ID.
TEXT_CALLS: dict[str, TextCall] = {}

router = APIRouter(dependencies=[Depends(require_marico)])


def _live(request: Request) -> LiveHub | None:
    """The live hub of the web app serving this request (None for the standalone ``app``).

    Decision: look the hub up on ``request.app.state`` over a module-level event sink, because the app factory may
    build several apps in one process (one per test), and a global sink would leak one app's events into another.

    Args:
        request: The request.

    Returns:
        The hub, or None.
    """
    return getattr(request.app.state, "live", None)


def _publish(request: Request, event: dict[str, Any]) -> None:
    """Publish a text call's event to the live consoles (no-op outside the web app).

    The text-call endpoints are plain functions that FastAPI runs in its thread pool, so the event is handed to the
    event loop thread-safely; the hub also announces ``records.changed`` when the turn created records.

    Args:
        request: The request (finds the hub).
        event: A call snapshot (``call.started`` / ``call.turn`` / ``call.ended``).
    """
    live = _live(request)
    if live is not None:
        live.publish_call_event(event, threadsafe=True)


# ------------------------------------------------------------------------------------------ mock OMS
@router.post("/oms/v1/orders", status_code=201)
def create_order(order: Order, idempotency_key: str = Header(...)) -> dict[str, Any]:
    """Accept a confirmed order once per idempotency key (I2, I6, I7, D17).

    Decision: the route delegates to ``submit_order``, the function the cart already calls, over its own copy of
    the rules, because an order posted from outside must meet exactly the checks a call order meets.

    Args:
        order: The order JSON, validated against the public schema.
        idempotency_key: ``Idempotency-Key`` header; must equal the order's ``idempotency_key``.

    Returns:
        The acknowledgement ``{oms_order_id, order_id, idempotency_key, status: "ACCEPTED", received_at,
        duplicate}``; a replay returns the first acknowledgement with ``duplicate`` true.

    Raises:
        HTTPException: 422 when the header and body keys differ or the order's content is wrong (unknown or
            unmapped distributor, prices not from the master, totals that do not add up, not CONFIRMED); 409 for
            a reused key with a different body, a reused ``order_id`` or a new order above the available stock.
    """
    if idempotency_key != order.idempotency_key:
        raise HTTPException(422, "Idempotency-Key header must equal order.idempotency_key")
    try:
        return submit_order(REPO, order.model_dump())
    except OMSRejected as exc:
        raise HTTPException(exc.status, detail=exc.as_detail()) from exc


@router.get("/oms/v1/orders/{order_id}")
def get_order(order_id: str) -> dict[str, Any]:
    """Return a stored order.

    Args:
        order_id: Order UUID.

    Returns:
        The order JSON.

    Raises:
        HTTPException: 404 when unknown.
    """
    o = REPO.get_order(order_id)
    if o is None:
        raise HTTPException(404, "order not found")
    return o


# ------------------------------------------------------------------------------------------ console API
# The pages themselves (/, /console, /retailer) are served by telecaller.web.main, not by this API.
@router.get("/api/plan")
def plan() -> dict[str, Any]:
    """Call plan for every window on the demo day, with "why now" reasons and suppressed retailers.

    The plan is made at the engine's demo clock, so today's calls count: a retailer with a completed call is
    suppressed (``RECENTLY_CALLED``) unless an agent callback is due, and due callbacks join their window.

    Returns:
        Plans keyed by window, plus ``as_of`` (data date) and ``planned_at`` (demo clock). Each ``DO_NOT_CALL``
        suppressed row also carries ``dnc``, the decision that put the retailer on the list (who, when, why), so
        the console can explain it and offer "Allow calls again".
    """
    windows = sorted({p.preferred_calling_window for p in (REPO.preference(r.retailer_id) for r in REPO.retailers())})
    now = ENGINE.clock()
    dnc = REPO.dnc_states()
    out = {}
    for w in windows:
        p = plan_window(REPO, w, SETTINGS.business, now=now)
        for row in p["plan"]:
            r = REPO.retailer(row["retailer"])
            row.update({"name": r.retailer_name, "city": r.city, "language": r.preferred_language})
        for row in p["suppressed"]:
            if row["reason"] == "DO_NOT_CALL" and row["retailer"] in dnc:
                row["dnc"] = dnc[row["retailer"]]["latest"]
        out[w] = p
    return {"as_of": SETTINGS.as_of_date.isoformat(), "planned_at": now.isoformat(), "windows": out}


@router.get("/api/records")
def records(kind: str | None = None, retailer_id: str | None = None) -> dict[str, Any]:
    """Runtime records and confirmed orders, newest first.

    Args:
        kind: Optional record kind (CallbackTask, ComplaintTicket, DemandGap, MarketInsight, DNCUpdate, ...).
        retailer_id: Optional filter.

    Returns:
        Orders and records.
    """
    recs = REPO.records(kind, retailer_id=retailer_id)
    # Call logs and chat messages have their own views; listing them here would flood Records.
    shown = [r for r in recs if r["_kind"] not in {"CallLog", "TextMessage"}]
    return {"orders": REPO.orders(retailer_id), "records": list(reversed(shown))}


@router.get("/api/calls")
def calls() -> list[dict[str, Any]]:
    """Call logs, newest first (transcripts included).

    Returns:
        Call logs.
    """
    return list(reversed(REPO.records("CallLog")))


@router.get("/api/escalations")
def escalations() -> list[dict[str, Any]]:
    """The review queue: open items first, by urgency then due time (overdue flagged).

    Returns:
        Escalation packets with their record IDs.
    """
    rank = {"high": 0, "normal": 1, "low": 2}
    now = SETTINGS.demo_clock.isoformat()
    items = REPO.records("Escalation")
    for e in items:
        e["overdue"] = e["status"] in ("OPEN", "ASSIGNED") and e["due_at"] < now
    return sorted(items, key=lambda e: (e["status"] not in ("OPEN", "ASSIGNED"), rank[e["urgency"]], e["due_at"]))


#: Longest reviewer name and note an escalation action may carry (longer bodies get 422).
MAX_ACTOR_CHARS = 200
MAX_NOTE_CHARS = 2000
#: Escalation states that are finished: such an item can no longer be assigned (409).
FINISHED_STATES = ("RESOLVED", "CLOSED_NO_ACTION")


class ReviewAction(BaseModel):
    """A sales-ops action on an escalation (E62): assign, resolve or close.

    Decision: bounded lengths over free-size strings, because every action is appended to the packet's history and
    pushed to every console; an unbounded field let one request store a 1 MB "actor".
    """

    action: str  # assign | resolve | close
    actor: str = Field(min_length=1, max_length=MAX_ACTOR_CHARS)
    note: str | None = Field(default=None, max_length=MAX_NOTE_CHARS)


@router.post("/api/escalations/{record_id}")
def act(record_id: int, body: ReviewAction, request: Request) -> dict[str, Any]:
    """Assign, resolve or close an escalation; every action is recorded with who and when (E62).

    Inside the web app, every open console is told to refetch the queue (``records.changed``), so two people
    never work from a stale list.

    Args:
        record_id: The escalation's record ID.
        body: The action.
        request: The request (finds the live hub).

    Returns:
        The updated packet.

    Raises:
        HTTPException: 404 for an unknown item; 422 for an unknown action or an actor/note above
            ``MAX_ACTOR_CHARS``/``MAX_NOTE_CHARS``; 409 for "assign" on a RESOLVED or CLOSED_NO_ACTION item.
    """
    item = next((e for e in REPO.records("Escalation") if e["_id"] == record_id), None)
    if item is None:
        raise HTTPException(404, "escalation not found")
    status = {"assign": "ASSIGNED", "resolve": "RESOLVED", "close": "CLOSED_NO_ACTION"}.get(body.action)
    if status is None:
        raise HTTPException(422, "action must be assign, resolve or close")
    if body.action == "assign" and item["status"] in FINISHED_STATES:
        # Decision: refuse to re-open a finished item by assigning it (409), over a silent re-open, because a
        # resolved packet re-entering the queue would look like a new problem to the next reviewer.
        raise HTTPException(409, detail={"reason": "escalation_finished", "status": item["status"]})
    item["status"] = status
    if body.action == "assign":
        item["assigned_to"] = body.actor
    if body.note:
        item["resolution_note"] = body.note
    item.setdefault("history", []).append({"action": body.action, "actor": body.actor, "note": body.note,
                                          "at": datetime.now().isoformat()})
    payload = {k: v for k, v in item.items() if not k.startswith("_") and k != "overdue"}
    REPO.update_record(record_id, payload)
    live = _live(request)
    if live is not None:
        live.bus.publish_threadsafe({"type": "records.changed", "kinds": ["Escalation"]})
    return payload


# ------------------------------------------------------------------------------------------ do-not-call admin
#: Shortest and longest reason a do-not-call decision may carry (422 outside, after trimming spaces).
MIN_DNC_REASON_CHARS = 3
MAX_DNC_REASON_CHARS = 300


class DNCChange(BaseModel):
    """A staff decision on a retailer's do-not-call state (C-3): allow calls again, or mark the shop do not call.

    Decision: a required reason and actor over a bare on/off switch, because taking a shop off the list overrides
    an opt-out; the audit trail must say who allowed calls again and on what grounds (e.g. "Retailer asked to be
    called by an executive").
    """

    model_config = ConfigDict(str_strip_whitespace=True)

    do_not_call: bool
    reason: str = Field(min_length=MIN_DNC_REASON_CHARS, max_length=MAX_DNC_REASON_CHARS)
    actor: str = Field(min_length=1, max_length=MAX_ACTOR_CHARS)


def _dnc_view(state: dict[str, Any]) -> dict[str, Any]:
    """A do-not-call state with the retailer's display fields (name, city, language).

    Args:
        state: From ``SQLiteRepository.dnc_state``.

    Returns:
        The state plus ``name``, ``city`` and ``language``.
    """
    r = REPO.retailer(state["retailer_id"])
    return {**state, "name": r.retailer_name, "city": r.city, "language": r.preferred_language}


@router.get("/api/do-not-call")
def do_not_call_list() -> dict[str, Any]:
    """Every retailer with a do-not-call decision: those on the list now first, then those allowed again.

    Returns:
        ``{"retailers": [state]}``; each state has ``do_not_call``, ``sheet_flag``, ``latest`` and ``history``
        (see ``SQLiteRepository.dnc_state``) plus the retailer's name, city and language.
    """
    views = [_dnc_view(s) for s in REPO.dnc_states().values()]
    views.sort(key=lambda v: v["retailer_id"])
    views.sort(key=lambda v: not v["do_not_call"])
    return {"retailers": views}


@router.get("/api/retailers/{retailer_id}/do-not-call")
def do_not_call_state(retailer_id: str) -> dict[str, Any]:
    """One retailer's do-not-call state and decision history.

    Args:
        retailer_id: Retailer ID.

    Returns:
        The state (see :func:`do_not_call_list`).

    Raises:
        HTTPException: 404 ``unknown_retailer``.
    """
    try:
        return _dnc_view(REPO.dnc_state(retailer_id))
    except KeyError as exc:
        raise HTTPException(404, detail={"reason": "unknown_retailer"}) from exc


@router.post("/api/retailers/{retailer_id}/do-not-call")
async def set_do_not_call(retailer_id: str, body: DNCChange, request: Request) -> dict[str, Any]:
    """Allow calls to a retailer again (re-consent) or mark it do not call; every change is an audited record.

    The planner, the call buttons, console text calls and live rings all read the same state, so the change takes
    effect at once. Inside the web app, open consoles hear ``dnc.changed``, ``records.changed`` (kind
    ``DNCUpdate``) and a fresh ``device.status`` for any joined phone of that retailer, so cards and lists update
    without a reload. A request that matches the current state changes nothing (``changed`` false).

    Decision: an explicit Origin check on top of the sign-in cookie, over the cookie alone, because this write can
    re-open calls to a shop that opted out; a page from another site must never be able to send it.
    Decision: an ``async`` route that runs the database write in a worker thread, over a plain function, because
    the device registry and the bus must be touched on the event loop while SQLite must not block it.

    Args:
        retailer_id: Retailer ID.
        body: ``{"do_not_call": bool, "reason": str (3-300 chars), "actor": str}``.
        request: The request (Origin check, live hub).

    Returns:
        The retailer's new state (see :func:`do_not_call_list`) plus ``changed``.

    Raises:
        HTTPException: 403 ``cross_origin`` for a browser request from another site; 404 ``unknown_retailer``;
            422 for a missing or too short/long reason or actor.
    """
    if not same_origin(request):
        raise HTTPException(403, detail={"reason": "cross_origin"})
    try:
        REPO.retailer(retailer_id)
    except KeyError as exc:
        raise HTTPException(404, detail={"reason": "unknown_retailer"}) from exc
    repo = REPO
    state, changed = await asyncio.to_thread(repo.set_do_not_call, retailer_id, body.do_not_call,
                                             actor=body.actor, reason=body.reason)
    live = _live(request)
    if changed and live is not None:
        live.bus.publish({"type": "dnc.changed", "retailer_id": retailer_id, "do_not_call": state["do_not_call"],
                          "latest": state["latest"]})
        live.bus.publish({"type": "records.changed", "kinds": ["DNCUpdate"]})
        for device in live.devices.all():
            if device.retailer_id == retailer_id:
                live.bus.publish({"type": "device.status", "device": live.devices.view(device)})
    return {**_dnc_view(state), "changed": changed}


@router.get("/api/kpis")
def kpis() -> dict[str, Any]:
    """Headline KPIs from call logs, orders and recommendation events.

    Returns:
        KPI values.
    """
    logs = REPO.records("CallLog")
    orders = REPO.orders()
    recs = REPO.records("RecommendationEvent")
    xs = [r for r in recs if r["kind"] == "cross_sell"]
    xs_offered = sum(1 for r in xs if r["outcome"] == "offered")
    xs_accepted = sum(1 for r in xs if r["outcome"] == "accepted")
    n = len(logs)
    return {"calls": n, "orders": len(orders),
            "conversion": round(len(orders) / n, 3) if n else None,
            "avg_order_value_inr": (round(sum(o["order_value_inr"] for o in orders) / len(orders), 1)
                                    if orders else None),
            "lines_per_order": round(sum(len(o["lines"]) for o in orders) / len(orders), 2) if orders else None,
            "cross_sell_offered": xs_offered, "cross_sell_accepted": xs_accepted,
            "outcomes": {o: sum(1 for c in logs if c["outcome"] == o) for o in sorted({c["outcome"] for c in logs})}}


# ------------------------------------------------------------------------------------------ insights and exports
#: Media types of the downloads.
XLSX_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
CSV_TYPE = "text/csv; charset=utf-8"


@router.get("/api/insights")
def insights() -> dict[str, Any]:
    """Sales and operations insights for the console's Insights view (see ``telecaller.api.insights``).

    Returns:
        ``{generated_at, as_of, kpis, highlights, tables}``.
    """
    return build_insights(REPO, SETTINGS, now=ENGINE.clock())


def _download(body: bytes | str, media_type: str, filename: str) -> Response:
    """A file download response (attachment, never cached: the records change on every call).

    Args:
        body: File content.
        media_type: Content type.
        filename: Suggested file name.

    Returns:
        The response.
    """
    return Response(content=body, media_type=media_type,
                    headers={"Content-Disposition": f'attachment; filename="{filename}"', "Cache-Control": "no-store"})


def _stamp() -> str:
    """Demo-clock time for export file names and headings, e.g. ``20261120-1730``.

    Returns:
        The stamp.
    """
    return f"{ENGINE.clock():%Y%m%d-%H%M}"


@router.get("/api/export/orders.{fmt}")
def export_orders(fmt: str) -> Response:
    """Download the confirmed orders: Excel (Orders + Order lines sheets) or CSV (one row per order line).

    Decision: the CSV holds the order lines (with the order fields repeated on each line), over one row per order,
    because a sales rep filters and pivots lines by brand and SKU; the Excel file carries both views.

    Args:
        fmt: ``xlsx`` or ``csv``.

    Returns:
        The file.
    """
    if fmt not in ("xlsx", "csv"):
        raise HTTPException(404, "unknown export format")
    cities = {r.retailer_id: r.city for r in REPO.retailers()}
    tables = order_tables([o for o in REPO.orders() if o.get("confirmation_status") == "CONFIRMED"], cities)
    name = f"marico-orders-{_stamp()}.{fmt}"
    if fmt == "csv":
        return _download(to_csv(tables[1:]), CSV_TYPE, name)
    heading = "Marico GT telecalling: confirmed orders"
    sub = f"Data as of {SETTINGS.as_of_date} · exported at demo time {ENGINE.clock():%Y-%m-%d %H:%M}"
    return _download(to_xlsx(tables, heading, sub), XLSX_TYPE, name)


@router.get("/api/export/insights.{fmt}")
def export_insights(fmt: str) -> Response:
    """Download the complete insights: Excel (Summary, Actions, then one sheet per table) or one CSV report.

    Args:
        fmt: ``xlsx`` or ``csv``.

    Returns:
        The file.
    """
    if fmt not in ("xlsx", "csv"):
        raise HTTPException(404, "unknown export format")
    data = build_insights(REPO, SETTINGS, now=ENGINE.clock())
    cities = {r.retailer_id: r.city for r in REPO.retailers()}
    orders = order_tables([o for o in REPO.orders() if o.get("confirmation_status") == "CONFIRMED"], cities)
    tables = kpi_table(data["kpis"], data["highlights"]) + list(data["tables"].values()) + orders
    heading = "Marico GT telecalling: sales and operations insights"
    sub = f"Data as of {data['as_of']} · exported at demo time {ENGINE.clock():%Y-%m-%d %H:%M} · synthetic demo data"
    name = f"marico-insights-{_stamp()}.{fmt}"
    if fmt == "csv":
        return _download(to_csv(tables, heading, sub), CSV_TYPE, name)
    return _download(to_xlsx(tables, heading, sub), XLSX_TYPE, name)


# ------------------------------------------------------------------------------------------ console text calls
class TextCallStart(BaseModel):
    """Optional body of "start a text call": the agent voice preset (name and gender) and the warning override."""

    voice: str | None = Field(default=None, max_length=32)
    # True after the operator saw the pre-call warnings and chose "Call anyway" (E03; recorded as audit flags).
    override: bool = False


class Utterance(BaseModel):
    """One retailer line typed in the console's text call."""

    text: str


@router.post("/api/text-call/{retailer_id}")
def start_text_call(retailer_id: str, request: Request, body: TextCallStart | None = None) -> dict[str, Any]:
    """Start a text call from the console (same engine as voice) and publish ``call.started``.

    Args:
        retailer_id: Retailer to call (by ID only).
        request: The request (finds the live hub).
        body: Optional ``{"voice": "sanchita" | "aditya", "override": bool}``; no body means the default voice and
            no override.

    Returns:
        The call ID, the opening line, phase, language, voice, agent name, ``audit_flags`` and the ``snapshot``
        (``call.started``).

    Raises:
        HTTPException: 403 for a do-not-call retailer (E02, CS16) or outside calling hours, 404 for an unknown
            retailer, 409 ``precall_warning`` with ``warnings`` (outside the preferred window, a call within two days:
            E03) unless ``override`` is set, 422 for an unknown voice (``{"reason": "unknown_voice"}``).
    """
    voice = body.voice if body is not None else None
    override = bool(body.override) if body is not None else False
    # Decision: refuse an unknown voice with 422 over the engine's silent fall-back to the default voice, because
    # the console asked for a specific agent persona and should learn that it does not exist.
    if voice is not None and voice not in SETTINGS.tts.voices:
        raise HTTPException(422, detail={"reason": "unknown_voice"})
    try:
        REPO.retailer(retailer_id)
    except KeyError as exc:
        raise HTTPException(404, detail={"reason": "unknown_retailer"}) from exc
    check = precall_check(REPO, SETTINGS, retailer_id, ENGINE.clock())
    if REPO.is_do_not_call(retailer_id):
        raise HTTPException(403, f"{retailer_id} is on the do-not-call list")
    if not check["allowed"]:
        raise HTTPException(403, detail={"reason": check["blocked"][0]["code"], "blocked": check["blocked"]})
    if check["warnings"] and not override:
        raise HTTPException(409, detail={"reason": "precall_warning", "warnings": check["warnings"]})
    try:
        sess, reply = ENGINE.start(retailer_id, voice=voice, audit_flags=override_flags(check))
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from exc
    TEXT_CALLS[sess.call_id] = TextCall(sess)
    while len(TEXT_CALLS) > MAX_TEXT_CALLS:
        TEXT_CALLS.pop(next(iter(TEXT_CALLS)))
    snapshot = call_snapshot(REPO, sess, reply, kind="call.started")
    _publish(request, snapshot)
    return {"call_id": sess.call_id, "agent": reply.text, "phase": reply.phase, "language": reply.language,
            "voice": sess.voice_id, "agent_name": sess.agent_name, "audit_flags": sess.audit_flags,
            "snapshot": snapshot}


@router.post("/api/text-call/{retailer_id}/{call_id}")
def say(retailer_id: str, call_id: str, body: Utterance, request: Request) -> dict[str, Any]:
    """Send one retailer line to a console text call; publish ``call.turn`` (and ``call.ended`` once at the end).

    Args:
        retailer_id: Retailer (for the URL shape).
        call_id: Call ID from the start endpoint.
        body: The line.
        request: The request (finds the live hub).

    Returns:
        The agent's reply, phase, cart and whether the call ended, plus the ``snapshot`` (``call.turn``).

    Raises:
        HTTPException: 404 for an unknown call.
    """
    call = TEXT_CALLS.get(call_id)
    if call is None:
        raise HTTPException(404, "unknown call")
    sess = call.sess
    with call.lock:
        r = ENGINE.handle(sess, body.text)
        snapshot = call_snapshot(REPO, sess, r, kind="call.turn", user_text=body.text)
        _publish(request, snapshot)
        if (r.end or sess.ended) and not call.ended_published:
            call.ended_published = True
            summary = call_summary(sess, time.monotonic() - call.started)
            _publish(request, call_snapshot(REPO, sess, None, kind="call.ended",
                                            extra={"ended": True, "reason": "agent_closed", "summary": summary}))
    return {"agent": r.text, "phase": r.phase, "language": r.language, "moves": r.moves, "end": r.end,
            "cart": {k: ln.quantity for k, ln in sess.cart.lines.items()}, "order": sess.cart.order,
            "snapshot": snapshot}


# ------------------------------------------------------------------------------------------ demo reset
def _reseed() -> None:
    """Re-seed the database from the workbook and forget console text calls (blocking; runs in a worker thread)."""
    from telecaller.data.loader import load_workbook
    REPO.reseed(load_workbook(SETTINGS.paths.resolve(SETTINGS.paths.workbook)))
    REPO._cache()
    TEXT_CALLS.clear()


@router.post("/api/reset")
async def reset(request: Request) -> dict[str, str]:
    """Re-seed the demo database from the workbook (run before each rehearsal).

    Inside the web app the live hub hangs up ringing and running calls first, lets their pipelines store their
    logs, then wipes, forgets recent calls and tells every console to refetch records.

    Decision: an ``async`` route that runs the blocking re-seed in a worker thread, over a plain function, because
    the live registries must be touched on the event loop while loading the workbook must not block it.

    Args:
        request: The request (finds the live hub).

    Returns:
        Status.
    """
    live = _live(request)
    if live is not None:
        await live.reset(_reseed)
    else:
        await asyncio.to_thread(_reseed)
    return {"status": "reseeded"}


#: The API on its own (no pages, no live calls), for tests and scripts.
app = FastAPI(title="Marico GT telecalling: mock OMS and ops console API", version=__version__)
app.include_router(router)
