"""Excel and CSV exports for the Marico console: confirmed orders and the complete insights.

What this module owns: flattening confirmed orders into sales-friendly tables, and writing any list of named tables
(the shape ``insights.build_insights`` returns) to an ``.xlsx`` workbook (one formatted sheet per table) or to one
CSV file (one titled block per table).
What it must never do: compute business numbers (insights and orders arrive ready) or read the network.

Decision: server-side files (openpyxl, already a pinned dependency for the workbook loader) over building them in the
browser, because a real ``.xlsx`` needs a zip writer and styles the static console does not have, and the same
endpoint serves any tool that wants the file (a scheduler, a BI import).
Decision: CSV is written as UTF-8 with a byte-order mark, because Excel otherwise opens UTF-8 CSV as ANSI and garbles
shop names and retailer quotes in Indian scripts.
REQ: FR-11, FC-11, FC-12, DL-A.
"""

from __future__ import annotations

import csv
import io
from datetime import datetime
from typing import Any

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

#: The KPI tiles in export order: (key, label, kind).
KPI_FIELDS = [
    ("calls", "Calls", "int"),
    ("orders", "Orders placed", "int"),
    ("conversion", "Calls that ended in an order", "pct"),
    ("order_value_inr", "Order value (Rs, billing price)", "inr"),
    ("avg_order_value_inr", "Average order value (Rs)", "inr"),
    ("units", "Units ordered", "int"),
    ("lines_per_order", "Lines per order", "num"),
    ("retailer_margin_inr", "Retailer margin on these orders (Rs, MRP - billing)", "inr"),
    ("agent_influenced_value_inr", "Value from agent suggestions (Rs)", "inr"),
    ("agent_influenced_share", "Share of value from agent suggestions", "pct"),
    ("recommendations_offered", "Suggestions offered", "int"),
    ("recommendations_accepted", "Suggestions accepted", "int"),
    ("recommendation_acceptance", "Suggestion acceptance", "pct"),
    ("callbacks_open", "Open callbacks", "int"),
    ("escalations_open", "Open escalations", "int"),
    ("complaints", "Complaints", "int"),
    ("dnc_requests", "Do-not-call requests", "int"),
    ("lost_demand_inr", "Lost demand (Rs)", "inr"),
    ("language_switch_calls", "Calls with a language switch", "int"),
    ("avg_turns_per_call", "Average turns per call", "num"),
    ("pipeline_value_inr", "Due demand in stock across retailers (Rs)", "inr"),
    ("retailers_due", "Retailers with due SKUs", "int"),
    ("callable_retailers", "Callable retailers", "int"),
]
#: Excel number formats per column kind.
NUMBER_FORMATS = {"inr": '"Rs "#,##0', "int": "#,##0", "pct": "0%", "num": "0.00", "datetime": "dd-mmm-yyyy hh:mm"}
#: Header style (Marico teal, white bold text).
HEADER_FILL = PatternFill("solid", fgColor="0B7368")
HEADER_FONT = Font(bold=True, color="FFFFFF")
#: Widest a column is sized to, in characters.
MAX_COL_WIDTH = 60
#: Characters Excel forbids in sheet names.
SHEET_NAME_BAD = set("[]:*?/\\")


def order_tables(orders: list[dict[str, Any]], cities: dict[str, str] | None = None) -> list[dict[str, Any]]:
    """Confirmed orders as two sales-friendly tables: one row per order, and one row per order line.

    Args:
        orders: Order JSON dicts (as stored after confirmation).
        cities: Optional retailer ID -> city, shown next to the shop name.

    Returns:
        ``[orders_table, lines_table]`` in the ``insights`` table shape.
    """
    cities = cities or {}
    srt = sorted(orders, key=lambda o: str(o.get("created_at")), reverse=True)
    order_rows, line_rows = [], []
    for o in srt:
        conf = o.get("confirmation") or {}
        base = {
            "order_id": o["order_id"],
            "created_at": o["created_at"],
            "retailer": o["retailer_id"],
            "name": o.get("retailer_name", ""),
            "city": cities.get(o["retailer_id"], ""),
            "distributor": o.get("distributor_id", ""),
        }
        order_rows.append(
            {
                **base,
                "items": "; ".join(
                    f"{ln['product_name']} {ln['pack_size']} x {ln['quantity_units']}" for ln in o["lines"]
                ),
                "lines": len(o["lines"]),
                "units": o["total_units"],
                "value_inr": o["order_value_inr"],
                "status": str(o.get("confirmation_status", "")).title(),
                "language": o.get("language", ""),
                "channel": "Text" if o.get("channel") == "text_sim" else "Voice",
                "confirmed_by": conf.get("utterance", ""),
            }
        )
        for ln in o["lines"]:
            line_rows.append(
                {
                    **base,
                    "sku": ln["sku_id"],
                    "brand": ln["brand"],
                    "product": f"{ln['product_name']} {ln['pack_size']}",
                    "unit": ln.get("selling_unit", ""),
                    "qty": ln["quantity_units"],
                    "rate_inr": ln["unit_price_inr"],
                    "mrp_inr": ln["mrp_inr"],
                    "margin_inr": (ln["mrp_inr"] - ln["unit_price_inr"]) * ln["quantity_units"],
                    "value_inr": ln["line_value_inr"],
                    "source": {
                        "retailer": "Retailer asked",
                        "recommendation": "Agent suggestion",
                        "cross_sell": "Agent cross-sell",
                    }.get(ln["source"], ln["source"]),
                }
            )
    head = [
        ("created_at", "Time", "datetime"),
        ("order_id", "Order ID", "text"),
        ("retailer", "Retailer ID", "text"),
        ("name", "Retailer", "text"),
        ("city", "City", "text"),
        ("distributor", "Distributor", "text"),
    ]
    return [
        {
            "id": "orders",
            "title": "Orders",
            "note": "Confirmed after the read-back; values at distributor billing price.",
            "columns": [
                {"key": k, "label": lbl, "kind": kd}
                for k, lbl, kd in head
                + [
                    ("items", "Items", "text"),
                    ("lines", "Lines", "int"),
                    ("units", "Units", "int"),
                    ("value_inr", "Value (Rs)", "inr"),
                    ("status", "Status", "text"),
                    ("language", "Language", "text"),
                    ("channel", "Channel", "text"),
                    ("confirmed_by", "Retailer confirmed with", "text"),
                ]
            ],
            "rows": order_rows,
        },
        {
            "id": "order_lines",
            "title": "Order lines",
            "note": "One row per product line (filter or pivot by brand, SKU).",
            "columns": [
                {"key": k, "label": lbl, "kind": kd}
                for k, lbl, kd in head
                + [
                    ("sku", "SKU", "text"),
                    ("brand", "Brand", "text"),
                    ("product", "Product", "text"),
                    ("unit", "Selling unit", "text"),
                    ("qty", "Qty", "int"),
                    ("rate_inr", "Rate (Rs)", "inr"),
                    ("mrp_inr", "MRP (Rs)", "inr"),
                    ("margin_inr", "Retailer margin (Rs)", "inr"),
                    ("value_inr", "Value (Rs)", "inr"),
                    ("source", "Added by", "text"),
                ]
            ],
            "rows": line_rows,
        },
    ]


def kpi_table(kpis: dict[str, Any], highlights: list[dict[str, str]]) -> list[dict[str, Any]]:
    """The insights summary as two tables: KPIs (metric, value) and the actionable highlights.

    Args:
        kpis: ``build_insights(...)["kpis"]``.
        highlights: ``build_insights(...)["highlights"]``.

    Returns:
        ``[kpi_table, highlights_table]``.
    """
    kpi_rows = [{"metric": label, "value": kpis.get(key), "_kind": kind} for key, label, kind in KPI_FIELDS]
    return [
        {
            "id": "summary",
            "title": "Summary",
            "note": "Headline numbers from every call recorded so far.",
            "columns": [
                {"key": "metric", "label": "Metric", "kind": "text"},
                {"key": "value", "label": "Value", "kind": "auto"},
            ],
            "rows": kpi_rows,
        },
        {
            "id": "highlights",
            "title": "Actions",
            "note": "What to do next, from the numbers below.",
            "columns": [
                {"key": "title", "label": "Action", "kind": "text"},
                {"key": "body", "label": "Why", "kind": "text"},
            ],
            "rows": highlights,
        },
    ]


def _cell_value(value: Any, kind: str) -> Any:
    """Convert a table value to what an Excel cell should hold (ISO timestamps become datetimes).

    Args:
        value: Raw value.
        kind: Column kind.

    Returns:
        The cell value.
    """
    if kind == "datetime" and isinstance(value, str) and value:
        try:
            return datetime.fromisoformat(value)
        except ValueError:
            return value
    return value


def _sheet_name(title: str, used: set[str]) -> str:
    """A valid, unique Excel sheet name (31 characters, no forbidden characters).

    Args:
        title: Wanted name.
        used: Names already taken (updated).

    Returns:
        The name.
    """
    clean = "".join("-" if ch in SHEET_NAME_BAD else ch for ch in title).strip()
    # Decision: drop a trailing "(...)" aside and cut at a word boundary over a hard 31-character cut,
    # because tab names like "Biggest due baskets (retailers " read as broken; the full title stays in row 1.
    if len(clean) > 31 and "(" in clean:
        clean = clean.split("(", 1)[0].strip()
    if len(clean) > 31:
        cut = clean[:31]
        clean = cut.rsplit(" ", 1)[0] if " " in cut else cut
    base = clean.rstrip(" -,·") or "Sheet"
    name, n = base, 2
    while name.lower() in used:
        suffix = f" ({n})"
        name = base[: 31 - len(suffix)] + suffix
        n += 1
    used.add(name.lower())
    return name


def to_xlsx(tables: list[dict[str, Any]], heading: str, subheading: str = "") -> bytes:
    """Write tables to an Excel workbook: one sheet per table with a title, a note, a styled header and filters.

    Args:
        tables: Tables in the ``insights`` shape (a row may carry ``_kind`` to format an "auto" column per row).
        heading: Line written above the first sheet's title (e.g. "Marico GT telecalling: insights").
        subheading: Second line on the first sheet (e.g. data date and export time).

    Returns:
        The ``.xlsx`` file bytes.
    """
    wb = Workbook()
    wb.remove(wb.active)
    used: set[str] = set()
    for i, t in enumerate(tables):
        ws = wb.create_sheet(_sheet_name(t["title"], used))
        row = 1
        if i == 0 and heading:
            ws.cell(row=row, column=1, value=heading).font = Font(bold=True, size=14)
            row += 1
            if subheading:
                ws.cell(row=row, column=1, value=subheading).font = Font(italic=True, color="666666")
                row += 1
        ws.cell(row=row, column=1, value=t["title"]).font = Font(bold=True, size=12)
        row += 1
        if t.get("note"):
            ws.cell(row=row, column=1, value=t["note"]).font = Font(italic=True, color="666666")
            row += 1
        row += 1
        header_row = row
        cols = t["columns"]
        widths = [len(c["label"]) for c in cols]
        for j, c in enumerate(cols, start=1):
            cell = ws.cell(row=header_row, column=j, value=c["label"])
            cell.fill, cell.font = HEADER_FILL, HEADER_FONT
            cell.alignment = Alignment(vertical="center")
        for r in t["rows"]:
            row += 1
            for j, c in enumerate(cols, start=1):
                kind = r.get("_kind", "text") if c["kind"] == "auto" else c["kind"]
                cell = ws.cell(row=row, column=j, value=_cell_value(r.get(c["key"]), kind))
                if kind in NUMBER_FORMATS and cell.value is not None:
                    cell.number_format = NUMBER_FORMATS[kind]
                widths[j - 1] = max(widths[j - 1], len(str(r.get(c["key"]) if r.get(c["key"]) is not None else "")))
        if not t["rows"]:
            ws.cell(row=header_row + 1, column=1, value="No records yet.").font = Font(italic=True, color="666666")
        else:
            ws.auto_filter.ref = f"A{header_row}:{get_column_letter(len(cols))}{row}"
        ws.freeze_panes = ws.cell(row=header_row + 1, column=1)
        for j, w in enumerate(widths, start=1):
            ws.column_dimensions[get_column_letter(j)].width = min(MAX_COL_WIDTH, max(10, w + 2))
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


def _csv_value(value: Any, kind: str) -> Any:
    """Format a value for CSV: shares as percentages, missing values as empty cells.

    Args:
        value: Raw value.
        kind: Column kind.

    Returns:
        The CSV cell.
    """
    if value is None:
        return ""
    if kind == "pct" and isinstance(value, (int, float)):
        return f"{round(100 * value)}%"
    if kind == "datetime" and isinstance(value, str):
        return value.replace("T", " ")[:16]
    return value


def to_csv(tables: list[dict[str, Any]], heading: str = "", subheading: str = "") -> str:
    """Write tables to one CSV text: a heading, then per table a title line, a header row and the rows.

    Args:
        tables: Tables in the ``insights`` shape.
        heading: First line (optional).
        subheading: Second line (optional).

    Returns:
        CSV text starting with a UTF-8 byte-order mark (see the module decision).
    """
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\r\n")
    if heading:
        w.writerow([heading])
    if subheading:
        w.writerow([subheading])
    multi = len(tables) > 1
    for i, t in enumerate(tables):
        if multi or heading:
            if i or heading:
                w.writerow([])
            w.writerow([t["title"]] + ([t["note"]] if t.get("note") else []))
        w.writerow([c["label"] for c in t["columns"]])
        for r in t["rows"]:
            w.writerow(
                [
                    _csv_value(r.get(c["key"]), r.get("_kind", "text") if c["kind"] == "auto" else c["kind"])
                    for c in t["columns"]
                ]
            )
    return "﻿" + buf.getvalue()
