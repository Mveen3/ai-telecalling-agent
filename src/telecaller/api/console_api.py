"""One FastAPI app: the mock OMS and the ops console (milestone M6; decisions D15, D17).

Run::

    uvicorn telecaller.api.console_api:app --port 8000      # then open http://localhost:8000

Mock OMS (the integration contract, ``docs/order.schema.json``):
* ``POST /oms/v1/orders`` validates the order, honours the ``Idempotency-Key`` header (a repeat returns the
  first result, never a second order) and answers ``ACCEPTED`` with its own ``oms_order_id``;
* ``GET /oms/v1/orders/{order_id}``.

Ops console (read-mostly JSON endpoints behind a static page, no build step):
* ``/api/plan`` (call plan per window with "why now" and do-not-call suppression),
* ``/api/records`` (orders, callbacks, complaints, demand gaps, insights, DNC updates),
* ``/api/escalations`` + ``POST /api/escalations/{id}`` (the human review queue: assign, resolve, close),
* ``/api/kpis`` (calls, conversion, average order value, lines per order, cross-sell acceptance).
* ``POST /api/text-call/...`` lets the console drive a text call with the same engine.

Decision: FastAPI + a static HTML/JS page over a React build, because one process serves the API and the page,
evaluators can open it without tooling, and the agent's correctness matters more than UI polish.
REQ: FR-11, FC-09, FC-11, FC-12, DL-A, E60, E62, I6.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Header, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel

from telecaller.config import load_settings
from telecaller.data.repository import SQLiteRepository
from telecaller.dialogue.engine import DialogueEngine, Session
from telecaller.domain.outcomes import Order
from telecaller.domain.planner import plan_window

SETTINGS = load_settings()
REPO = SQLiteRepository(SETTINGS.paths.resolve(SETTINGS.paths.database),
                        SETTINGS.paths.resolve(SETTINGS.paths.workbook))
ENGINE = DialogueEngine(REPO, SETTINGS)
SESSIONS: dict[str, Session] = {}
UI = Path(__file__).resolve().parents[1] / "ui" / "index.html"

app = FastAPI(title="Marico GT telecalling: mock OMS and ops console", version="0.1.0")


# ------------------------------------------------------------------------------------------ mock OMS
@app.post("/oms/v1/orders", status_code=201)
def create_order(order: Order, idempotency_key: str = Header(...)) -> dict[str, Any]:
    """Accept a confirmed order once per idempotency key (I6, D17).

    Args:
        order: The order JSON, validated against the public schema.
        idempotency_key: ``Idempotency-Key`` header; must equal the order's ``idempotency_key``.

    Returns:
        The acknowledgement with ``oms_order_id`` and status ``ACCEPTED`` (the same one for a repeat).

    Raises:
        HTTPException: 422 when the header and body keys differ, or the order is not CONFIRMED.
    """
    if idempotency_key != order.idempotency_key:
        raise HTTPException(422, "Idempotency-Key header must equal order.idempotency_key")
    if order.confirmation_status != "CONFIRMED" or order.confirmation is None:
        raise HTTPException(422, "only CONFIRMED orders with a read-back confirmation are accepted")
    stored, created = REPO.save_confirmed_order(order.model_dump())
    prior = [r for r in REPO.records("OMSAck") if r.get("idempotency_key") == idempotency_key]
    if prior:
        return {**prior[0], "duplicate": True}
    ack = {"oms_order_id": f"OMS-{uuid.uuid4().hex[:8].upper()}", "order_id": stored["order_id"],
           "idempotency_key": idempotency_key, "status": "ACCEPTED", "received_at": datetime.now().isoformat()}
    REPO.add_record("OMSAck", ack, retailer_id=order.retailer_id, call_id=order.call_id)
    return {**ack, "duplicate": not created}


@app.get("/oms/v1/orders/{order_id}")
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
@app.get("/")
def index() -> FileResponse:
    """Serve the static ops console.

    Returns:
        The HTML page.
    """
    return FileResponse(UI)


@app.get("/api/plan")
def plan() -> dict[str, Any]:
    """Call plan for every window on the as-of date, with "why now" reasons and suppressed retailers.

    Returns:
        Plans keyed by window.
    """
    windows = sorted({p.preferred_calling_window for p in (REPO.preference(r.retailer_id) for r in REPO.retailers())})
    out = {}
    for w in windows:
        p = plan_window(REPO, w, SETTINGS.business)
        for row in p["plan"]:
            r = REPO.retailer(row["retailer"])
            row.update({"name": r.retailer_name, "city": r.city, "language": r.preferred_language})
        out[w] = p
    return {"as_of": SETTINGS.as_of_date.isoformat(), "windows": out}


@app.get("/api/records")
def records(kind: str | None = None, retailer_id: str | None = None) -> dict[str, Any]:
    """Runtime records and confirmed orders, newest first.

    Args:
        kind: Optional record kind (CallbackTask, ComplaintTicket, DemandGap, MarketInsight, DNCUpdate, ...).
        retailer_id: Optional filter.

    Returns:
        Orders and records.
    """
    recs = REPO.records(kind, retailer_id=retailer_id)
    return {"orders": REPO.orders(retailer_id), "records": list(reversed([r for r in recs if r["_kind"] != "CallLog"]))}


@app.get("/api/calls")
def calls() -> list[dict[str, Any]]:
    """Call logs, newest first (transcripts included).

    Returns:
        Call logs.
    """
    return list(reversed(REPO.records("CallLog")))


@app.get("/api/escalations")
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


class ReviewAction(BaseModel):
    """A reviewer's action on an escalation (E62)."""

    action: str  # assign | resolve | close
    actor: str
    note: str | None = None


@app.post("/api/escalations/{record_id}")
def act(record_id: int, body: ReviewAction) -> dict[str, Any]:
    """Assign, resolve or close an escalation; every action is recorded with who and when (E62).

    Args:
        record_id: The escalation's record ID.
        body: The action.

    Returns:
        The updated packet.

    Raises:
        HTTPException: 404 for an unknown item, 422 for an unknown action.
    """
    item = next((e for e in REPO.records("Escalation") if e["_id"] == record_id), None)
    if item is None:
        raise HTTPException(404, "escalation not found")
    status = {"assign": "ASSIGNED", "resolve": "RESOLVED", "close": "CLOSED_NO_ACTION"}.get(body.action)
    if status is None:
        raise HTTPException(422, "action must be assign, resolve or close")
    item["status"] = status
    if body.action == "assign":
        item["assigned_to"] = body.actor
    if body.note:
        item["resolution_note"] = body.note
    item.setdefault("history", []).append({"action": body.action, "actor": body.actor, "note": body.note,
                                          "at": datetime.now().isoformat()})
    payload = {k: v for k, v in item.items() if not k.startswith("_") and k != "overdue"}
    REPO.update_record(record_id, payload)
    return payload


@app.get("/api/kpis")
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


class Utterance(BaseModel):
    """One retailer line typed in the console's text call."""

    text: str


@app.post("/api/text-call/{retailer_id}")
def start_text_call(retailer_id: str) -> dict[str, Any]:
    """Start a text call from the console (same engine as voice).

    Args:
        retailer_id: Retailer to call.

    Returns:
        The call ID and the opening line.

    Raises:
        HTTPException: 403 for a do-not-call retailer.
    """
    try:
        sess, reply = ENGINE.start(retailer_id)
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from exc
    SESSIONS[sess.call_id] = sess
    return {"call_id": sess.call_id, "agent": reply.text, "phase": reply.phase, "language": reply.language}


@app.post("/api/text-call/{retailer_id}/{call_id}")
def say(retailer_id: str, call_id: str, body: Utterance) -> dict[str, Any]:
    """Send one retailer line to a console text call.

    Args:
        retailer_id: Retailer (for the URL shape).
        call_id: Call ID from the start endpoint.
        body: The line.

    Returns:
        The agent's reply, phase, cart and whether the call ended.

    Raises:
        HTTPException: 404 for an unknown call.
    """
    sess = SESSIONS.get(call_id)
    if sess is None:
        raise HTTPException(404, "unknown call")
    r = ENGINE.handle(sess, body.text)
    return {"agent": r.text, "phase": r.phase, "language": r.language, "moves": r.moves, "end": r.end,
            "cart": {k: ln.quantity for k, ln in sess.cart.lines.items()}, "order": sess.cart.order}


@app.post("/api/reset")
def reset() -> dict[str, str]:
    """Re-seed the demo database from the workbook (run before each rehearsal).

    Returns:
        Status.
    """
    from telecaller.data.loader import load_workbook
    REPO.reseed(load_workbook(SETTINGS.paths.resolve(SETTINGS.paths.workbook)))
    REPO._cache()
    SESSIONS.clear()
    return {"status": "reseeded"}
