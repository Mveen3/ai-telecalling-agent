"""System prompt and tool declarations for the LLM path (open-ended turns only).

No business logic lives here (prices, stock and quantities come from code); the prompt only tells the model
how to sound, which tool expresses which intent, and which facts it may use.
Decision: a compact context pack built ONCE at the start of the call (profile, per-SKU history, due SKUs with the
inputs of their suggested quantity, the in-stock catalogue with prices and margins, open callbacks and complaints)
and rendered with the live call state each turn, over "you know only the call state", because live calls showed
the model refusing questions the database answers ("what did I order last time?", "what do you have?"). The pack is
a few hundred tokens, so the latency cost is small (docs/adr/0023).
Decision: the strongest model writes an advisory pre-call brief once per call (``dialogue/brief.py``, appended
when ready); live turns stay on the fast model for latency, and the brief never changes the cart or the flow.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

from telecaller.domain import recommender
from telecaller.domain.features import sku_states, suggested_qty

if TYPE_CHECKING:  # pragma: no cover
    from telecaller.dialogue.engine import DialogueEngine, Session

LANGUAGE_NAMES = {"hi-IN": "Hindi (Devanagari script, English product names in Latin script)", "en-IN": "English",
                  "ta-IN": "Tamil (Tamil script)", "te-IN": "Telugu", "kn-IN": "Kannada", "ml-IN": "Malayalam",
                  "mr-IN": "Marathi", "gu-IN": "Gujarati", "bn-IN": "Bengali", "od-IN": "Odia", "as-IN": "Assamese"}

TOOLS: list[dict[str, Any]] = [
    {"name": "update_order_line", "description": "The retailer asked to order, change or remove a product.",
     "parameters": {"type": "object", "properties": {"product_words": {"type": "string"}, "qty": {"type": "integer"},
                                                     "action": {"type": "string", "enum": ["add", "set", "remove"]}},
                    "required": ["product_words"]}},
    {"name": "schedule_callback", "description": "The retailer wants a call later.",
     "parameters": {"type": "object", "properties": {"time_text": {"type": "string"}}, "required": ["time_text"]}},
    {"name": "log_complaint", "description": "The retailer complains about a previous order.",
     "parameters": {"type": "object", "properties": {"description": {"type": "string"}}, "required": ["description"]}},
    {"name": "escalate_to_human", "description": "The retailer wants to speak to a person.",
     "parameters": {"type": "object", "properties": {"reason": {"type": "string"}}, "required": ["reason"]}},
    {"name": "set_do_not_call", "description": "The retailer asks never to be called again.",
     "parameters": {"type": "object", "properties": {"reason": {"type": "string"}}, "required": ["reason"]}},
    {"name": "end_call", "description": "The conversation is over.",
     "parameters": {"type": "object", "properties": {"summary": {"type": "string"}}, "required": ["summary"]}},
]


#: Most catalogue items per category in the context pack (the full in-stock list is about 20 SKUs).
PACK_MAX_PER_CATEGORY = 6
#: Most history rows and suggestion candidates in the pack (each retailer buys 10 SKUs).
PACK_MAX_ROWS = 10


def build_context(engine: DialogueEngine, retailer_id: str, call_id: str | None = None) -> dict[str, Any]:
    """Gather the call's facts once at start: profile, history, due SKUs, candidates, catalogue, open items.

    Every number comes from the repository and the recommender (the same functions the offers use), so the model
    and the templates quote the same values; nothing here is computed by the model.

    Args:
        engine: The engine (repository and settings).
        retailer_id: The retailer.
        call_id: The call (its own stock holds count as available).

    Returns:
        A JSON-ready dict with ``retailer``, ``history``, ``due``, ``candidates``, ``catalog``, ``open_callbacks`` and
        ``open_complaints``.
    """
    repo, b = engine.repo, engine.s.business
    r = repo.retailer(retailer_id)
    pref = repo.preference(retailer_id)
    states = sku_states(repo, retailer_id, call_id)
    history = sorted(({"sku": st.sku_id, "product": repo.product(st.sku_id).display_name,
                       "last_qty": st.record.last_qty, "last_date": st.record.order_date.isoformat(),
                       "previous_qty": st.record.previous_qty, "avg_monthly_qty": st.record.avg_monthly_qty,
                       "days_since": st.record.days_since_last_order} for st in states),
                     key=lambda h: (h["last_date"], h["sku"]), reverse=True)[:PACK_MAX_ROWS]
    due = []
    for c in recommender.replenishment_candidates(repo, retailer_id, b, call_id=call_id)[:5]:
        st = next(x for x in states if x.sku_id == c["sku"])
        sug = suggested_qty(st, b)
        due.append({"sku": st.sku_id, "product": repo.product(st.sku_id).display_name, "suggested_qty": sug.suggested,
                    "last_qty": st.record.last_qty, "previous_qty": st.record.previous_qty,
                    "days_since": st.record.days_since_last_order, "avg_monthly_qty": st.record.avg_monthly_qty,
                    "est_on_hand": round(float(sug.est_on_hand)), "cap": sug.cap, "stock": st.stock,
                    "due_ratio": round(float(st.due_ratio), 2)})
    candidates = []
    for c in recommender.cross_sell_candidates(repo, retailer_id, b, call_id=call_id)[:5]:
        p = repo.product(c["sku"])
        candidates.append({"sku_id": c["sku"], "product": p.display_name, "suggested_qty": c["qty"],
                           "reason": c["reason"], "note": c["note"], "margin_inr": p.mrp_inr - p.billing_price_inr})
    catalog: dict[str, list[dict[str, Any]]] = {}
    for p in repo.products():
        stock = repo.available_now(r.distributor_id, p.sku_id, call_id)
        if stock <= 0:
            continue
        rows = catalog.setdefault(p.category, [])
        if len(rows) < PACK_MAX_PER_CATEGORY:
            rows.append({"sku": p.sku_id, "product": p.display_name, "unit": p.selling_unit, "mrp": p.mrp_inr,
                         "price": p.billing_price_inr, "margin": p.mrp_inr - p.billing_price_inr, "stock": stock})
    callbacks = [{"due_at": t["due_at"], "reason": t.get("reason")} for t in repo.records("CallbackTask",
                 retailer_id=retailer_id) if t.get("status", "OPEN") == "OPEN"][:3]
    complaints = [{"type": t.get("type"), "sku": t.get("sku_id"), "status": t.get("status")}
                  for t in repo.records("ComplaintTicket", retailer_id=retailer_id)
                  if t.get("status", "OPEN") == "OPEN"][:3]
    return {"retailer": {"id": r.retailer_id, "name": r.retailer_name, "city": r.city, "segment": r.retailer_segment,
                         "outlet_type": r.outlet_type, "language": r.preferred_language,
                         "distributor_id": r.distributor_id, "typical_order_value_inr": pref.typical_order_value_inr,
                         "preferred_brands": list(pref.preferred_brands),
                         "calling_window": pref.preferred_calling_window},
            "history": history, "due": due, "candidates": candidates, "catalog": catalog,
            "open_callbacks": callbacks, "open_complaints": complaints}


def brief_facts(ctx: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """The facts and allowed lead SKUs sent to the pre-call brief (``BriefService.request``).

    Args:
        ctx: The context pack from ``build_context``.

    Returns:
        ``(facts, allowed_skus)``: the profile, due SKUs with their why-inputs, suggestion candidates with reason
        codes and margins, recent history and an in-stock catalogue summary; the allowed SKUs are the replenishment
        and cross-sell candidates.
    """
    facts = {"retailer": ctx["retailer"],
             "due": ctx["due"],
             "candidates": ctx["candidates"] + [{"sku_id": d["sku"], "product": d["product"],
                                                 "suggested_qty": d["suggested_qty"], "reason": "DUE",
                                                 "last_qty": d["last_qty"], "days_since": d["days_since"]}
                                                for d in ctx["due"]],
             "history": ctx["history"][:6],
             "catalog_summary": {cat: [row["product"] for row in rows] for cat, rows in ctx["catalog"].items()}}
    skus = [d["sku"] for d in ctx["due"]] + [c["sku_id"] for c in ctx["candidates"]]
    return facts, list(dict.fromkeys(skus))


def render_context(ctx: dict[str, Any], verified: bool) -> str:
    """Render the context pack for the system prompt (history only after identity is verified, CS15).

    Args:
        ctx: The context pack.
        verified: Whether the shop's identity has been confirmed.

    Returns:
        Compact JSON lines; empty when there is no pack.
    """
    if not ctx:
        return ""
    shown = {"retailer": {k: v for k, v in ctx["retailer"].items() if k in ("name", "city", "language")},
             "catalog_in_stock": ctx["catalog"]}
    if verified:
        shown = {**ctx, "catalog_in_stock": ctx["catalog"]}
        shown.pop("catalog", None)
    return json.dumps(shown, ensure_ascii=False, separators=(",", ":"), default=str)


def system_prompt(engine: DialogueEngine, sess: Session) -> str:
    """Build the per-turn system prompt from the call state and the context pack.

    Args:
        engine: The engine (repository access, brief service).
        sess: The call.

    Returns:
        The prompt.
    """
    r = engine.repo.retailer(sess.retailer_id)
    cart = ", ".join(f"{engine.repo.product(k).display_name} x{ln.quantity}" for k, ln in sess.cart.lines.items())
    offered = ", ".join(engine.repo.product(k).display_name for k in sess.offered)
    # The persona follows the active voice preset: the name the retailer hears and the grammatical gender of
    # first-person verbs (Hindi "कर रही हूँ" for a female voice, "कर रहा हूँ" for a male voice) must match the voice.
    grammar = "feminine" if sess.gender == "female" else "masculine"
    verified = sess.phase != "OPENING"
    medium = "a text chat" if sess.text_channel else "a phone call"
    prompt = (
        f"You are {sess.agent_name}, a warm, concise Marico sales assistant in {medium} with a kirana retailer. "
        f"You speak with a {sess.gender} voice: use {grammar} first-person verb forms wherever the language marks "
        "gender (for example Hindi). You are an AI "
        "and say so if asked. Reply in " + LANGUAGE_NAMES.get(sess.language, "the retailer's language") + ". "
        "Mirror the retailer: answer Hinglish in Hinglish. At most two short sentences and one question. "
        "Never state a number, price, stock level or product that is not in the facts below or said by the retailer. "
        "Never promise discounts, schemes, free goods, credit or delivery dates. Never claim you noted, added or "
        "booked anything: call a tool instead. If unsure what the retailer meant, ask them to repeat. "
        "Answer from the facts below (history, due products and why, the in-stock catalogue with MRP, rate and "
        "margin, open callbacks and complaints); if something is not below, say you do not have it and offer to "
        "have a sales representative call. A personal remark gets one kind line, then return to the order. "
        f"Call phase: {sess.phase}. Shop: {r.retailer_name}, {r.city} (identity verified: {verified}). "
        f"Cart: {cart or 'empty'}. Offered this call: {offered or 'nothing'}."
    )
    facts = render_context(sess.context, verified)
    if facts:
        prompt += f"\nFacts (JSON): {facts}"
    brief = engine.call_brief(sess)
    if brief is not None and verified:
        block = brief.prompt_block()
        if block:
            prompt += "\n" + block
    return prompt


#: Acts the structured understanding call may return (docs/adr/0023).
UNDERSTANDING_ACTS = ("set_qty", "accept_offer", "decline_offer", "ask_why_qty", "ask_why_product", "ask_catalog",
                      "ask_last_orders", "ask_price", "ask_stock", "callback", "not_now", "do_not_call",
                      "cancel_order", "confirm_order", "complaint", "frustration", "off_topic", "smalltalk", "abuse",
                      "human", "other")


def understanding_prompt(engine: DialogueEngine, sess: Session, question: str) -> str:
    """System prompt of the structured understanding call: classify the retailer's turn into acts, as JSON.

    Args:
        engine: The engine.
        sess: The call.
        question: What the agent asked last (the turn is an answer to it).

    Returns:
        The prompt; the model must answer with one JSON object and nothing else.
    """
    cart = ", ".join(f"{k} {engine.repo.product(k).display_name} x{ln.quantity}" for k, ln in sess.cart.lines.items())
    pending = sess.pending
    offer = ""
    if pending is not None and pending.kind == "offer":
        sku = pending.data.get("sku")
        offer = f"{sku} {engine.repo.product(sku).display_name} x{pending.data.get('qty')}" if sku else ""
    return (
        "You classify what a kirana retailer meant on a sales call with Marico's AI assistant. Answer ONLY with one "
        'JSON object: {"acts":[{"type":"<act>","sku":null,"qty":null,"target":"offer|cart|named",'
        '"time_text":null}],"confidence":0.0}. Acts: ' + ", ".join(UNDERSTANDING_ACTS) + ". "
        "do_not_call only for a clear request never to be called again; a request to call later or at a time is "
        "callback (time_text = the retailer's time words), \"not now\" without a time is not_now. A question is never "
        "accept_offer or set_qty. qty only if the retailer said that number. target: offer = the product the agent "
        "just offered, cart = a product already in the order, named = another product the retailer named. "
        f"Agent's last line: {question!r}. Open offer: {offer or 'none'}. Cart: {cart or 'empty'}."
    )
