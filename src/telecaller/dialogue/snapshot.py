"""Read-only views of a live call for the ops console and the retailer's phone screen.

The hosted demo shows a call as it happens: transcript, phase, language, the cart being built, and the confirmed
order JSON. This module turns the engine's in-memory state into plain JSON dicts with one fixed shape, the
"call event" contract shared by the voice pipeline (``channels/voice_ws.py``), the text call endpoints and the
console's WebSocket feed.

Rules this module must keep:
* Never mutate the call. ``Cart.summary()`` issues a read-back version (a side effect), so the cart view here is
  built from ``Cart.lines`` directly and never calls it.
* Never expose what the retailer has not been told: purchase history is not included at all (privacy by
  construction, CS15); only the cart, the outcome and the transcript of this call.
REQ: FR-11, FC-11 (visibility of each call), DL-A.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from telecaller.data.repository import SQLiteRepository
from telecaller.dialogue.engine import Reply, Session

#: Event types published on the event bus. Decision: dotted names ("call.turn") so the console can route on the
#: prefix ("call." vs "device.") without a lookup table.
CALL_EVENT_TYPES = ("call.started", "call.turn", "call.caption", "call.agent_speaking", "call.ended")


def cart_view(repo: SQLiteRepository, sess: Session) -> dict[str, Any]:
    """The cart as the console shows it: lines with names, packs, quantities, prices and the running total.

    Args:
        repo: Repository (product master).
        sess: The call.

    Returns:
        ``{"version", "status", "lines": [...], "total_units", "total_inr", "review_flags"}``.
    """
    lines = []
    for sku, ln in sorted(sess.cart.lines.items()):
        p = repo.product(sku)
        lines.append({"sku_id": sku, "name": p.display_name, "brand": p.brand, "pack_size": p.pack_size,
                      "selling_unit": p.selling_unit, "quantity": ln.quantity, "state": ln.state,
                      "source": ln.source, "unit_price_inr": p.billing_price_inr, "mrp_inr": p.mrp_inr,
                      "line_value_inr": ln.quantity * p.billing_price_inr})
    return {"version": sess.cart.version, "status": sess.cart.status, "lines": lines,
            "total_units": sum(x["quantity"] for x in lines), "total_inr": sum(x["line_value_inr"] for x in lines),
            "review_flags": list(sess.cart.review_flags)}


def _brief_view(repo: SQLiteRepository, sess: Session, engine: Any) -> dict[str, Any] | None:
    """The call's pre-call brief for the console (advisory), with the lead product's display name.

    Args:
        repo: Repository (product names).
        sess: The call.
        engine: The dialogue engine (its ``call_brief``), or None.

    Returns:
        ``{**brief.as_dict(), "lead_name": ...}`` when a ready brief exists, else None.
    """
    brief = engine.call_brief(sess) if engine is not None and hasattr(engine, "call_brief") \
        else getattr(sess, "brief", None)
    if brief is None or getattr(brief, "status", "") != "ready":
        return None
    lead = brief.lead_sku_id
    return {**brief.as_dict(), "lead_name": repo.product(lead).display_name if lead else None}


def call_snapshot(repo: SQLiteRepository, sess: Session, reply: Reply | None = None, *, kind: str = "call.turn",
                  user_text: str | None = None, user_language: str | None = None,
                  extra: dict[str, Any] | None = None, engine: Any = None) -> dict[str, Any]:
    """One call event in the shared shape (see the module docstring).

    Args:
        repo: Repository (retailer and product master).
        sess: The call.
        reply: The agent's reply this turn (None for events without one).
        kind: Event type, one of ``CALL_EVENT_TYPES``.
        user_text: The retailer's final transcript this turn, if any.
        user_language: The language the STT (or the text channel) reported for it.
        extra: Channel-specific fields merged in last (e.g. ``device_id``, latency).
        engine: The dialogue engine, for the pre-call brief (``brief`` is None without it).

    Returns:
        A JSON-serialisable dict.
    """
    r = repo.retailer(sess.retailer_id)
    event: dict[str, Any] = {
        "type": kind, "call_id": sess.call_id, "retailer_id": sess.retailer_id, "retailer_name": r.retailer_name,
        "city": r.city, "channel": sess.channel, "voice": sess.voice_id, "agent_name": sess.agent_name,
        "phase": reply.phase if reply else sess.phase, "language": reply.language if reply else sess.language,
        "turn_index": len(sess.turns), "user": ({"text": user_text, "language": user_language or sess.language}
                                                if user_text is not None else None),
        "agent": ({"text": reply.text, "language": reply.language} if reply and reply.text else None),
        "moves": list(reply.moves) if reply else [], "events": list(reply.events) if reply else [],
        "cart": cart_view(repo, sess), "order": sess.cart.order, "outcome": sess.outcome, "ended": sess.ended,
        "at": datetime.now().isoformat(timespec="seconds"),
    }
    event["brief"] = _brief_view(repo, sess, engine)
    if extra:
        event.update(extra)
    return event
