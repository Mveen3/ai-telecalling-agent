"""Sales and operations insights for the Marico console (``/api/insights``) and its Excel/CSV export.

What this module owns: turning the runtime records (call logs, confirmed orders, recommendation events, demand gaps,
callbacks, complaints, escalations, market notes, clarifications, do-not-call requests) and the workbook data
(purchase history, distributor stock, preferences) into
- ``kpis``: headline numbers for the tiles,
- ``highlights``: short, actionable sentences ("push X", "restock Y at D003", "2 escalations open"),
- ``tables``: named tables (columns + rows) that the console renders as charts or tables and that the export
  writes one sheet (or one CSV block) each.
What it must never do: change any record, call a network service, or invent a number: every value is counted from
the records or computed with the same domain functions the agent uses (``sku_states``, ``suggested_qty``).

Decision: one pure function over the repository, over computing charts in the browser, because the Excel/CSV export
and the screen must show exactly the same numbers, the domain maths (due tests, stock-capped suggestions) lives in
Python, and the function is unit-testable offline.
Decision: generic tables (id, title, columns with a kind, rows) over one bespoke payload per chart, so a new insight
needs no export code: the exporter writes every table it is given.
REQ: FR-11, FC-11, FC-12, DL-A.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from datetime import datetime
from typing import Any

from telecaller.config import Settings
from telecaller.data.repository import DNC_REMOVED, SQLiteRepository, dnc_action
from telecaller.domain.features import sku_states, suggested_qty

#: Plain-words call outcomes (the same labels the console shows).
OUTCOME_LABELS = {
    "ORDER_PLACED": "Order placed",
    "CALLBACK_SCHEDULED": "Callback booked",
    "NOT_INTERESTED": "Not interested today",
    "NO_ORDER": "No order",
    "COMPLAINT_LOGGED": "Complaint logged",
    "ESCALATED": "Passed to a person",
    "DNC": "Do not call",
    "WRONG_PARTY": "Wrong number",
    "DROPPED": "Call dropped",
    "NO_RESPONSE": "No response",
    "SYSTEM_FAILURE": "Technical problem",
}
#: Plain-words order-line sources (who put the line in the cart).
SOURCE_LABELS = {
    "retailer": "Retailer asked",
    "recommendation": "Agent suggestion (repeat order)",
    "cross_sell": "Agent cross-sell",
}
#: Plain-words recommendation kinds.
REC_LABELS = {
    "replenishment": "Repeat order (due SKU)",
    "cross_sell": "Cross-sell",
    "alternative": "In-stock alternative",
    "upsell": "Bigger pack / upsell",
}
#: Plain-words demand-gap reasons.
GAP_LABELS = {
    "OUT_OF_STOCK": "Out of stock",
    "NOT_IN_CATALOGUE": "Not a Marico product",
    "STOCK_LIMIT": "More than in stock",
}
#: Plain-words language names for the BCP-47 codes the engine logs.
LANGUAGE_NAMES = {
    "hi-IN": "Hindi",
    "en-IN": "English",
    "ta-IN": "Tamil",
    "te-IN": "Telugu",
    "kn-IN": "Kannada",
    "ml-IN": "Malayalam",
    "mr-IN": "Marathi",
    "gu-IN": "Gujarati",
    "bn-IN": "Bengali",
    "od-IN": "Odia",
    "or-IN": "Odia",
    "pa-IN": "Punjabi",
    "as-IN": "Assamese",
}
#: Rows kept in the ranked "what to do next" tables (the full lists are in the export).
TOP_N = 15
#: Stock large enough that ``suggested_qty`` is limited only by the sales rules, not by stock (true demand).
UNLIMITED_STOCK = 10**9


def _table(
    tid: str, title: str, columns: list[tuple[str, str, str]], rows: list[dict[str, Any]], note: str = ""
) -> dict[str, Any]:
    """Build one named table.

    Args:
        tid: Stable table ID (used by the console and as the sheet name key).
        title: Human title (sheet name / CSV block title).
        columns: ``(key, label, kind)`` triples; kind is text | int | inr | pct | datetime.
        rows: Row dicts keyed by column key.
        note: One line explaining where the numbers come from.

    Returns:
        ``{id, title, note, columns: [{key, label, kind}], rows}``.
    """
    return {
        "id": tid,
        "title": title,
        "note": note,
        "columns": [{"key": k, "label": lbl, "kind": kind} for k, lbl, kind in columns],
        "rows": rows,
    }


def _share(part: float, whole: float) -> float | None:
    """A share rounded to 3 decimals, or None when the whole is zero.

    Args:
        part: Numerator.
        whole: Denominator.

    Returns:
        part / whole, or None.
    """
    return round(part / whole, 3) if whole else None


def _lang(code: str | None) -> str:
    """Language name for a code (the code itself when unknown).

    Args:
        code: BCP-47 code such as ``"hi-IN"``, or a language name.

    Returns:
        Display name.
    """
    return LANGUAGE_NAMES.get(code or "", code or "Unknown")


def build_insights(repo: SQLiteRepository, settings: Settings, now: datetime | None = None) -> dict[str, Any]:
    """Compute every console insight from the records and the workbook data.

    Args:
        repo: Repository (records + workbook data).
        settings: App settings (business rules for the due test and suggestions).
        now: Demo-clock time (for "callbacks due today"); None leaves the time-based highlight out.

    Returns:
        ``{generated_at, as_of, kpis, highlights, tables}`` (tables keyed by ID, in display order).
    """
    s = settings.business
    logs = repo.records("CallLog")
    orders = [o for o in repo.orders() if o.get("confirmation_status") == "CONFIRMED"]
    recs = repo.records("RecommendationEvent")
    gaps = repo.records("DemandGap")
    callbacks = repo.records("CallbackTask")
    complaints = repo.records("ComplaintTicket")
    escalations = repo.records("Escalation")
    insights_notes = repo.records("MarketInsight")
    clarifications = repo.records("ClarificationEvent")
    dnc = repo.records("DNCUpdate")
    products = {p.sku_id: p for p in repo.products()}
    retailers = {r.retailer_id: r for r in repo.retailers()}

    def rname(rid: str) -> str:
        """Retailer display name (the ID when unknown)."""
        r = retailers.get(rid)
        return r.retailer_name if r else rid

    lines = [(o, ln) for o in orders for ln in o["lines"]]
    order_value = sum(o["order_value_inr"] for o in orders)
    calls = len(logs)

    # ---------------------------------------------------------------- calls and outcomes
    outcome_counts = Counter(c["outcome"] for c in logs)
    outcomes = [
        {
            "outcome": OUTCOME_LABELS.get(k, k.replace("_", " ").title()),
            "code": k,
            "calls": n,
            "share": _share(n, calls),
        }
        for k, n in outcome_counts.most_common()
    ]

    # ---------------------------------------------------------------- sales by brand, category, SKU, source
    by_brand: dict[str, dict[str, Any]] = defaultdict(lambda: {"orders": set(), "units": 0, "value_inr": 0})
    by_cat: dict[str, dict[str, Any]] = defaultdict(lambda: {"units": 0, "value_inr": 0})
    by_sku: dict[str, dict[str, Any]] = defaultdict(lambda: {"orders": set(), "units": 0, "value_inr": 0})
    by_source: dict[str, dict[str, Any]] = defaultdict(lambda: {"lines": 0, "units": 0, "value_inr": 0})
    margin_inr = 0
    for o, ln in lines:
        for bucket, key in ((by_brand, ln["brand"]), (by_sku, ln["sku_id"])):
            bucket[key]["orders"].add(o["order_id"])
            bucket[key]["units"] += ln["quantity_units"]
            bucket[key]["value_inr"] += ln["line_value_inr"]
        cat = products[ln["sku_id"]].category if ln["sku_id"] in products else "Other"
        by_cat[cat]["units"] += ln["quantity_units"]
        by_cat[cat]["value_inr"] += ln["line_value_inr"]
        by_source[ln["source"]]["lines"] += 1
        by_source[ln["source"]]["units"] += ln["quantity_units"]
        by_source[ln["source"]]["value_inr"] += ln["line_value_inr"]
        margin_inr += (ln["mrp_inr"] - ln["unit_price_inr"]) * ln["quantity_units"]
    brand_rows = sorted(
        (
            {
                "brand": b,
                "orders": len(v["orders"]),
                "units": v["units"],
                "value_inr": v["value_inr"],
                "share": _share(v["value_inr"], order_value),
            }
            for b, v in by_brand.items()
        ),
        key=lambda r: -r["value_inr"],
    )
    cat_rows = sorted(
        (
            {
                "category": c,
                "units": v["units"],
                "value_inr": v["value_inr"],
                "share": _share(v["value_inr"], order_value),
            }
            for c, v in by_cat.items()
        ),
        key=lambda r: -r["value_inr"],
    )
    sku_rows = sorted(
        (
            {
                "sku": k,
                "product": products[k].display_name if k in products else k,
                "brand": products[k].brand if k in products else "",
                "orders": len(v["orders"]),
                "units": v["units"],
                "value_inr": v["value_inr"],
            }
            for k, v in by_sku.items()
        ),
        key=lambda r: (-r["value_inr"], r["sku"]),
    )
    source_rows = [
        {"source": SOURCE_LABELS.get(k, k), "code": k, **v, "share": _share(v["value_inr"], order_value)}
        for k, v in sorted(by_source.items(), key=lambda kv: -kv[1]["value_inr"])
    ]
    agent_value = sum(v["value_inr"] for k, v in by_source.items() if k != "retailer")

    # ---------------------------------------------------------------- languages
    lang_calls: dict[str, dict[str, Any]] = defaultdict(
        lambda: {"calls": 0, "switched": 0, "orders": 0, "value_inr": 0}
    )
    for c in logs:
        row = lang_calls[_lang(c.get("language_start"))]
        row["calls"] += 1
        row["switched"] += int(c.get("language_end") not in (None, c.get("language_start")))
    for o in orders:
        row = lang_calls[_lang(o.get("language"))]
        row["orders"] += 1
        row["value_inr"] += o["order_value_inr"]
    lang_rows = sorted(
        ({"language": k, **v} for k, v in lang_calls.items()), key=lambda r: (-r["calls"], -r["value_inr"])
    )
    switched_calls = sum(r["switched"] for r in lang_rows)

    # ---------------------------------------------------------------- recommendation funnel
    rec_counts: dict[str, Counter[str]] = defaultdict(Counter)
    for r in recs:
        rec_counts[r["kind"]][r["outcome"]] += 1
    rec_rows = []
    for kind in ("replenishment", "cross_sell", "alternative", "upsell"):
        c = rec_counts.get(kind)
        if not c:
            continue
        # Offered events are logged when the agent makes the offer; accepted/declined when the retailer answers.
        offered = c["offered"] or (c["accepted"] + c["declined"])
        rec_rows.append(
            {
                "kind": REC_LABELS[kind],
                "code": kind,
                "offered": offered,
                "accepted": c["accepted"],
                "declined": c["declined"],
                "acceptance": _share(c["accepted"], offered),
            }
        )
    offered_all = sum(r["offered"] for r in rec_rows)
    accepted_all = sum(r["accepted"] for r in rec_rows)

    # ---------------------------------------------------------------- lost demand (demand gaps)
    gap_agg: dict[tuple[str, str], dict[str, Any]] = {}
    for g in gaps:
        key = (g.get("sku_id") or "-", g["reason"])
        row = gap_agg.setdefault(key, {"requests": 0, "units": 0, "distributors": set(), "retailers": set()})
        row["requests"] += 1
        row["units"] += int(g.get("requested_qty") or 0)
        row["distributors"].add(g.get("distributor_id") or "-")
        row["retailers"].add(g["retailer_id"])
    gap_rows = []
    for (sku, reason), v in gap_agg.items():
        p = products.get(sku)
        gap_rows.append(
            {
                "sku": sku,
                "product": p.display_name if p else "Not in the catalogue",
                "reason": GAP_LABELS.get(reason, reason),
                "requests": v["requests"],
                "units": v["units"],
                "value_inr": v["units"] * p.billing_price_inr if p else 0,
                "distributors": ", ".join(sorted(v["distributors"])),
                "retailers": len(v["retailers"]),
            }
        )
    gap_rows.sort(key=lambda r: (-r["value_inr"], -r["requests"], r["sku"]))
    lost_value = sum(r["value_inr"] for r in gap_rows)

    # ---------------------------------------------------------------- pipeline from the data (who/what is due)
    # Decision: the pipeline uses the same due test and stock-capped suggestion the agent pitches on a call, so the
    # "push list" is exactly what the calls would ask for; out-of-stock demand uses the rule-capped quantity.
    push: dict[str, dict[str, Any]] = defaultdict(
        lambda: {"retailers": 0, "in_stock": 0, "oos": 0, "units": 0, "value_inr": 0}
    )
    need: dict[tuple[str, str], dict[str, Any]] = defaultdict(lambda: {"retailers": 0, "units": 0, "available": 0})
    baskets = []
    callable_ids = [rid for rid in retailers if not repo.is_do_not_call(rid)]
    for rid in callable_ids:
        r = retailers[rid]
        due_n, basket_value, basket_units = 0, 0, 0
        for st in sku_states(repo, rid):
            if not st.is_due(s):
                continue
            due_n += 1
            price = products[st.sku_id].billing_price_inr
            row = push[st.sku_id]
            row["retailers"] += 1
            demand = suggested_qty(st, s, available=UNLIMITED_STOCK).suggested
            cell = need[(r.distributor_id, st.sku_id)]
            cell["retailers"] += 1
            cell["units"] += demand
            cell["available"] = st.stock
            if st.stock > 0:
                q = suggested_qty(st, s).suggested
                row["in_stock"] += 1
                row["units"] += q
                row["value_inr"] += q * price
                basket_value += q * price
                basket_units += q
            else:
                row["oos"] += 1
        if due_n:
            pref = repo.preference(rid)
            baskets.append(
                {
                    "retailer": rid,
                    "name": r.retailer_name,
                    "city": r.city,
                    "language": r.preferred_language,
                    "window": pref.preferred_calling_window,
                    "due_skus": due_n,
                    "units": basket_units,
                    "value_inr": basket_value,
                    "typical_order_inr": pref.typical_order_value_inr,
                }
            )
    push_rows = sorted(
        ({"sku": k, "product": products[k].display_name, "brand": products[k].brand, **v} for k, v in push.items()),
        key=lambda r: (-r["value_inr"], r["sku"]),
    )
    baskets.sort(key=lambda r: (-r["value_inr"], r["retailer"]))
    risk_rows = []
    for (dist, sku), v in need.items():
        short = max(0, v["units"] - v["available"])
        if short:
            risk_rows.append(
                {
                    "distributor": dist,
                    "sku": sku,
                    "product": products[sku].display_name,
                    "retailers": v["retailers"],
                    "units_due": v["units"],
                    "available": v["available"],
                    "shortfall": short,
                    "value_inr": short * products[sku].billing_price_inr,
                }
            )
    risk_rows.sort(key=lambda r: (-r["value_inr"], r["distributor"], r["sku"]))
    pipeline_value = sum(b["value_inr"] for b in baskets)

    # ---------------------------------------------------------------- service queue
    open_cbs = sorted((c for c in callbacks if c.get("status", "OPEN") == "OPEN"), key=lambda c: c["due_at"])
    cb_rows = [
        {
            "due_at": c["due_at"],
            "retailer": c["retailer_id"],
            "name": rname(c["retailer_id"]),
            "owner": "Person" if c.get("owner") == "human" else "Agent",
            "reason": str(c.get("reason", "")).replace("_", " "),
            "requested": c.get("requested_text", ""),
        }
        for c in open_cbs
    ]
    esc_rows = [
        {
            "created_at": e["created_at"],
            "retailer": e["retailer_id"],
            "name": rname(e["retailer_id"]),
            "reason": e["reason"].replace("_", " "),
            "urgency": e["urgency"],
            "status": e["status"].replace("_", " ").capitalize(),
            "due_at": e["due_at"],
        }
        for e in sorted(escalations, key=lambda e: e["created_at"], reverse=True)
    ]
    open_esc = [e for e in escalations if e["status"] in ("OPEN", "ASSIGNED")]
    complaint_rows = [
        {
            "retailer": c["retailer_id"],
            "name": rname(c["retailer_id"]),
            "type": c["type"].replace("_", " "),
            "sku": c.get("sku_id") or "",
            "order_ref": c.get("order_ref") or "",
            "expected": c.get("expected_qty"),
            "reported": c.get("reported_qty"),
            "severity": c["severity"],
        }
        for c in complaints
    ]
    market_rows = [
        {
            "retailer": m["retailer_id"],
            "name": rname(m["retailer_id"]),
            "kind": m["kind"].replace("_", " "),
            "details": m["details"],
        }
        for m in insights_notes
    ]
    clar = Counter(c["reason"] for c in clarifications)
    clar_rows = [{"reason": k.replace("_", " "), "count": n} for k, n in clar.most_common()]
    # Decision: list every do-not-call decision with its action (opt-out or "allowed again" by a console user) over
    # counting every record as an opt-out, because the console can now reverse a decision and the history must show it.
    dnc_rows = [
        {
            "created_at": d.get("created_at"),
            "retailer": d.get("retailer_id"),
            "name": rname(d.get("retailer_id") or ""),
            "action": "Allowed again" if dnc_action(d) == DNC_REMOVED else "Do not call",
            "reason": str(d.get("reason") or "").replace("_", " "),
            "by": d.get("actor") or ("retailer" if d.get("utterance") else ""),
            "utterance": d.get("utterance") or "",
        }
        for d in dnc
    ]
    dnc_optouts = [r for r in dnc_rows if r["action"] == "Do not call"]
    turns = [len(c.get("turns") or []) for c in logs]

    kpis = {
        "calls": calls,
        "orders": len(orders),
        "conversion": _share(len(orders), calls),
        "order_value_inr": order_value,
        "avg_order_value_inr": round(order_value / len(orders)) if orders else None,
        "units": sum(o["total_units"] for o in orders),
        "lines_per_order": round(len(lines) / len(orders), 2) if orders else None,
        "retailer_margin_inr": margin_inr,
        "agent_influenced_value_inr": agent_value,
        "agent_influenced_share": _share(agent_value, order_value),
        "recommendations_offered": offered_all,
        "recommendations_accepted": accepted_all,
        "recommendation_acceptance": _share(accepted_all, offered_all),
        "callbacks_open": len(open_cbs),
        "escalations_open": len(open_esc),
        "complaints": len(complaints),
        "dnc_requests": len(dnc_optouts),
        "lost_demand_inr": lost_value,
        "language_switch_calls": switched_calls,
        "avg_turns_per_call": round(sum(turns) / len(turns), 1) if turns else None,
        "pipeline_value_inr": pipeline_value,
        "retailers_due": len(baskets),
        "callable_retailers": len(callable_ids),
    }

    # ---------------------------------------------------------------- actionable highlights
    # Decision: highlights are fixed sentence templates filled with counted numbers (never generated text), so a
    # sales rep can trust them and the export repeats them word for word.
    highlights: list[dict[str, str]] = []
    if push_rows:
        p = push_rows[0]
        highlights.append(
            {
                "tone": "accent",
                "title": f"Push {p['product']}",
                "body": f"Due at {p['retailers']} retailers; {p['in_stock']} can be served from stock today "
                f"(about Rs {p['value_inr']:,} at billing price).",
            }
        )
    if risk_rows:
        r0 = risk_rows[0]
        highlights.append(
            {
                "tone": "saffron",
                "title": f"Restock {r0['product']} at {r0['distributor']}",
                "body": f"{r0['retailers']} retailers are due for {r0['units_due']} units; "
                f"{r0['available']} in stock (short by {r0['shortfall']}).",
            }
        )
    if baskets:
        b = baskets[0]
        highlights.append(
            {
                "tone": "accent",
                "title": f"Biggest due basket: {b['name']} ({b['retailer']})",
                "body": f"{b['due_skus']} SKUs due, about Rs {b['value_inr']:,} in stock to order; "
                f"calling window {b['window']}.",
            }
        )
    if open_esc:
        highlights.append(
            {
                "tone": "saffron",
                "title": f"{len(open_esc)} escalation(s) waiting for a person",
                "body": "Oldest first in the Escalations view; each has the call summary and next step.",
            }
        )
    if open_cbs:
        due_today = [c for c in open_cbs if now is not None and c["due_at"][:10] == now.date().isoformat()]
        highlights.append(
            {
                "tone": "accent",
                "title": f"{len(open_cbs)} callback(s) booked",
                "body": (f"{len(due_today)} due today; " if now is not None else "")
                + f"next at {open_cbs[0]['due_at'].replace('T', ' ')[:16]}.",
            }
        )
    if gap_rows:
        g = gap_rows[0]
        highlights.append(
            {
                "tone": "saffron",
                "title": f"Lost demand: {g['product']}",
                "body": f"{g['requests']} request(s), {g['units']} units ({g['reason'].lower()}).",
            }
        )
    if dnc_optouts:
        highlights.append(
            {
                "tone": "dnc",
                "title": f"{len(dnc_optouts)} do-not-call request(s)",
                "body": "Honoured at once; a console user can allow calls again if the shop asks.",
            }
        )
    # Results come after the actions: what to do next first, then how the calls went.
    if orders:
        highlights.append(
            {
                "tone": "live",
                "title": f"Rs {order_value:,} ordered on {len(orders)} call(s)",
                "body": (
                    f"Agent suggestions added Rs {agent_value:,} "
                    f"({round(100 * agent_value / order_value)}% of the value)."
                    if order_value
                    else "No order value yet."
                ),
            }
        )
    if offered_all:
        highlights.append(
            {
                "tone": "accent",
                "title": f"{accepted_all} of {offered_all} suggestions accepted",
                "body": "Repeat orders, cross-sells and alternatives offered on calls, with the answers.",
            }
        )

    tables = [
        _table(
            "outcomes",
            "Call outcomes",
            [("outcome", "Outcome", "text"), ("calls", "Calls", "int"), ("share", "Share", "pct")],
            outcomes,
            "Every finished call, by how it ended.",
        ),
        _table(
            "sales_by_brand",
            "Sales by brand",
            [
                ("brand", "Brand", "text"),
                ("orders", "Orders", "int"),
                ("units", "Units", "int"),
                ("value_inr", "Value (Rs)", "inr"),
                ("share", "Share of value", "pct"),
            ],
            brand_rows,
            "Confirmed orders at distributor billing price.",
        ),
        _table(
            "sales_by_category",
            "Sales by category",
            [
                ("category", "Category", "text"),
                ("units", "Units", "int"),
                ("value_inr", "Value (Rs)", "inr"),
                ("share", "Share of value", "pct"),
            ],
            cat_rows,
        ),
        _table(
            "top_skus",
            "Top SKUs ordered",
            [
                ("sku", "SKU", "text"),
                ("product", "Product", "text"),
                ("brand", "Brand", "text"),
                ("orders", "Orders", "int"),
                ("units", "Units", "int"),
                ("value_inr", "Value (Rs)", "inr"),
            ],
            sku_rows,
        ),
        _table(
            "order_source",
            "Who added the order value",
            [
                ("source", "Source", "text"),
                ("lines", "Lines", "int"),
                ("units", "Units", "int"),
                ("value_inr", "Value (Rs)", "inr"),
                ("share", "Share of value", "pct"),
            ],
            source_rows,
            "Lines the retailer asked for versus lines the agent suggested.",
        ),
        _table(
            "recommendations",
            "Suggestion funnel",
            [
                ("kind", "Suggestion", "text"),
                ("offered", "Offered", "int"),
                ("accepted", "Accepted", "int"),
                ("declined", "Declined", "int"),
                ("acceptance", "Acceptance", "pct"),
            ],
            rec_rows,
            "What the agent offered on calls and what the retailer said.",
        ),
        _table(
            "languages",
            "Calls by language",
            [
                ("language", "Language", "text"),
                ("calls", "Calls", "int"),
                ("switched", "Switched language", "int"),
                ("orders", "Orders", "int"),
                ("value_inr", "Order value (Rs)", "inr"),
            ],
            lang_rows,
            "Language at the start of the call; switches are mid-call changes the agent followed.",
        ),
        _table(
            "push_list",
            "What to push next (due SKUs)",
            [
                ("sku", "SKU", "text"),
                ("product", "Product", "text"),
                ("brand", "Brand", "text"),
                ("retailers", "Retailers due", "int"),
                ("in_stock", "Due and in stock", "int"),
                ("oos", "Due but out of stock", "int"),
                ("units", "Suggested units", "int"),
                ("value_inr", "Value (Rs)", "inr"),
            ],
            push_rows,
            "From purchase history and distributor stock: the quantities the agent would suggest.",
        ),
        _table(
            "due_baskets",
            "Biggest due baskets (retailers to call)",
            [
                ("retailer", "ID", "text"),
                ("name", "Retailer", "text"),
                ("city", "City", "text"),
                ("language", "Language", "text"),
                ("window", "Calling window", "text"),
                ("due_skus", "Due SKUs", "int"),
                ("units", "Suggested units", "int"),
                ("value_inr", "Basket value (Rs)", "inr"),
                ("typical_order_inr", "Typical order (Rs)", "inr"),
            ],
            baskets,
            "Callable retailers only (do-not-call excluded).",
        ),
        _table(
            "stock_risk",
            "Distributor stock risk",
            [
                ("distributor", "Distributor", "text"),
                ("sku", "SKU", "text"),
                ("product", "Product", "text"),
                ("retailers", "Retailers due", "int"),
                ("units_due", "Units due", "int"),
                ("available", "Available now", "int"),
                ("shortfall", "Shortfall", "int"),
                ("value_inr", "Shortfall value (Rs)", "inr"),
            ],
            risk_rows,
            "Due demand of the distributor's own retailers versus the stock it can sell now.",
        ),
        _table(
            "lost_demand",
            "Lost demand on calls",
            [
                ("sku", "SKU", "text"),
                ("product", "Product", "text"),
                ("reason", "Why", "text"),
                ("requests", "Requests", "int"),
                ("units", "Units asked", "int"),
                ("value_inr", "Value (Rs)", "inr"),
                ("distributors", "Distributors", "text"),
            ],
            gap_rows,
            "Requests the agent could not fill (no stock, not enough stock, not a Marico product).",
        ),
        _table(
            "callbacks",
            "Open callbacks",
            [
                ("due_at", "Due", "datetime"),
                ("retailer", "ID", "text"),
                ("name", "Retailer", "text"),
                ("owner", "Owner", "text"),
                ("reason", "Reason", "text"),
                ("requested", "Retailer said", "text"),
            ],
            cb_rows,
        ),
        _table(
            "escalations",
            "Escalations",
            [
                ("created_at", "Created", "datetime"),
                ("retailer", "ID", "text"),
                ("name", "Retailer", "text"),
                ("reason", "Reason", "text"),
                ("urgency", "Urgency", "text"),
                ("status", "Status", "text"),
                ("due_at", "Due by", "datetime"),
            ],
            esc_rows,
        ),
        _table(
            "complaints",
            "Complaints",
            [
                ("retailer", "ID", "text"),
                ("name", "Retailer", "text"),
                ("type", "Type", "text"),
                ("sku", "SKU", "text"),
                ("order_ref", "Order ref", "text"),
                ("expected", "Expected qty", "int"),
                ("reported", "Reported qty", "int"),
                ("severity", "Severity", "text"),
            ],
            complaint_rows,
        ),
        _table(
            "market",
            "Market and competitor notes",
            [
                ("retailer", "ID", "text"),
                ("name", "Retailer", "text"),
                ("kind", "Kind", "text"),
                ("details", "Details", "text"),
            ],
            market_rows,
        ),
        _table(
            "understanding",
            "Where the agent asked again",
            [("reason", "Reason", "text"), ("count", "Times", "int")],
            clar_rows,
            "Clarifying questions by cause (unclear audio, missing quantity, ambiguous pack ...).",
        ),
        _table(
            "do_not_call",
            "Do-not-call requests",
            [
                ("created_at", "When", "datetime"),
                ("retailer", "ID", "text"),
                ("name", "Retailer", "text"),
                ("action", "Decision", "text"),
                ("reason", "Reason", "text"),
                ("by", "By", "text"),
                ("utterance", "Retailer said", "text"),
            ],
            dnc_rows,
        ),
    ]
    return {
        "generated_at": now.isoformat() if now is not None else None,
        "as_of": settings.as_of_date.isoformat(),
        "kpis": kpis,
        "highlights": highlights,
        "tables": {t["id"]: t for t in tables},
    }
