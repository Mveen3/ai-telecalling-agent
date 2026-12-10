"""Console insights (``/api/insights``) and the Excel/CSV downloads of orders and insights.

Every number on the Insights view and in the exported files is counted from the records or computed with the same
domain rules the agent uses; these tests pin that down on a real text call through the API.

REQ: FR-11, FC-11, FC-12, DL-A.
"""

from __future__ import annotations

import csv
import io
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from openpyxl import load_workbook

from telecaller.api.exports import _sheet_name, kpi_table, order_tables, to_csv, to_xlsx
from telecaller.api.insights import build_insights
from telecaller.config import Settings
from telecaller.data.repository import SQLiteRepository
from tests.conftest import WORKBOOK
from tests.unit.test_api import _confirmed_order


@pytest.fixture()
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    """The standalone console app bound to a fresh database.

    Args:
        tmp_path: Temporary directory.
        monkeypatch: pytest monkeypatch.

    Returns:
        A test client.
    """
    import telecaller.api.console_api as api

    repo = SQLiteRepository(tmp_path / "insights.db", WORKBOOK)
    monkeypatch.setattr(api, "REPO", repo)
    monkeypatch.setattr(api, "ENGINE", api.DialogueEngine(repo, api.SETTINGS))
    return TestClient(api.app)


def test_FC11_insights_count_the_confirmed_order_and_its_sources(client: TestClient) -> None:
    """After one confirmed Rs 840 order the KPIs, brand table, top SKUs and order-source table agree with it."""
    order = _confirmed_order(client)
    data = client.get("/api/insights").json()
    k = data["kpis"]
    assert k["orders"] == 1 and k["order_value_inr"] == order["order_value_inr"] == 840
    assert k["calls"] >= 1 and k["avg_order_value_inr"] == 840 and k["units"] == order["total_units"]
    # Retailer margin = (MRP - billing) x qty, summed over the lines.
    assert k["retailer_margin_inr"] == sum(
        (ln["mrp_inr"] - ln["unit_price_inr"]) * ln["quantity_units"] for ln in order["lines"]
    )
    t = data["tables"]
    assert sum(r["value_inr"] for r in t["sales_by_brand"]["rows"]) == 840
    assert t["top_skus"]["rows"][0]["sku"] == order["lines"][0]["sku_id"]
    assert sum(r["value_inr"] for r in t["order_source"]["rows"]) == 840
    assert any(r["code"] == "ORDER_PLACED" for r in t["outcomes"]["rows"])
    assert all(set(c) == {"key", "label", "kind"} for tab in t.values() for c in tab["columns"])


def test_FR05_insights_pipeline_uses_the_agents_due_rules(repo: SQLiteRepository, settings: Settings) -> None:
    """The push list, due baskets and stock risk come from the due test and stock-capped suggestions (no records).

    Do-not-call retailers never appear in the due baskets; every stock-risk row really is short.
    """
    data = build_insights(repo, settings)
    t = data["tables"]
    dnc = {r.retailer_id for r in repo.retailers() if repo.is_do_not_call(r.retailer_id)}
    assert dnc and not dnc & {b["retailer"] for b in t["due_baskets"]["rows"]}
    assert data["kpis"]["callable_retailers"] == len(repo.retailers()) - len(dnc)
    assert all(
        r["units_due"] > r["available"] and r["shortfall"] == r["units_due"] - r["available"]
        for r in t["stock_risk"]["rows"]
    )
    push = t["push_list"]["rows"]
    assert push == sorted(push, key=lambda r: (-r["value_inr"], r["sku"]))
    assert all(r["retailers"] == r["in_stock"] + r["oos"] for r in push)
    assert data["kpis"]["pipeline_value_inr"] == sum(b["value_inr"] for b in t["due_baskets"]["rows"])
    titles = [h["title"] for h in data["highlights"]]
    assert titles and titles[0].startswith("Push ")


def test_FC12_orders_export_xlsx_has_orders_and_lines_sheets(client: TestClient) -> None:
    """The orders Excel file opens with openpyxl: Orders and Order lines sheets with the confirmed order's values."""
    order = _confirmed_order(client)
    r = client.get("/api/export/orders.xlsx")
    assert r.status_code == 200 and r.headers["content-type"].startswith("application/vnd.openxmlformats")
    assert "attachment" in r.headers["content-disposition"] and ".xlsx" in r.headers["content-disposition"]
    wb = load_workbook(io.BytesIO(r.content))
    assert wb.sheetnames == ["Orders", "Order lines"]
    values = [c for row in wb["Orders"].iter_rows(values_only=True) for c in row]
    assert order["order_id"] in values and 840 in values
    lines = [c for row in wb["Order lines"].iter_rows(values_only=True) for c in row]
    assert order["lines"][0]["sku_id"] in lines


def test_FC12_orders_export_csv_is_one_row_per_line_with_bom(client: TestClient) -> None:
    """The orders CSV starts with a UTF-8 BOM (Excel) and has one row per order line under a header row."""
    order = _confirmed_order(client)
    r = client.get("/api/export/orders.csv")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/csv")
    text = r.content.decode("utf-8")
    assert text.startswith("﻿")
    rows = list(csv.reader(io.StringIO(text.lstrip("﻿"))))
    assert rows[0][:2] == ["Time", "Order ID"] and "Added by" in rows[0]
    assert len(rows) == 1 + len(order["lines"]) and rows[1][1] == order["order_id"]


def test_FC12_insights_export_has_every_section(client: TestClient) -> None:
    """The insights Excel file has Summary and Actions sheets plus one sheet per insights table and the orders."""
    _confirmed_order(client)
    data = client.get("/api/insights").json()
    wb = load_workbook(io.BytesIO(client.get("/api/export/insights.xlsx").content))
    assert wb.sheetnames[:2] == ["Summary", "Actions"]
    # One sheet per table, named by the same word-boundary rule the writer uses.
    assert {_sheet_name(t["title"], set()) for t in data["tables"].values()} <= set(wb.sheetnames)
    assert {"Orders", "Order lines"} <= set(wb.sheetnames)
    csv_text = client.get("/api/export/insights.csv").content.decode("utf-8")
    for t in data["tables"].values():
        assert t["title"] in csv_text
    assert client.get("/api/export/insights.pdf").status_code == 404


def test_FC12_writers_handle_empty_tables_and_long_sheet_names() -> None:
    """Empty tables still get a header and a "No records yet." line; sheet names are trimmed and unique."""
    long = "A very long sheet title that is far beyond thirty-one characters"
    tables = [
        {"id": "a", "title": long, "note": "", "columns": [{"key": "x", "label": "X", "kind": "int"}], "rows": []},
        {
            "id": "b",
            "title": long,
            "note": "",
            "columns": [{"key": "x", "label": "X", "kind": "pct"}],
            "rows": [{"x": 0.5}],
        },
    ]
    wb = load_workbook(io.BytesIO(to_xlsx(tables, "Heading")))
    assert len(wb.sheetnames) == 2 and all(len(n) <= 31 for n in wb.sheetnames)
    # Names are cut at a word boundary, and a "(...)" aside is dropped first, never cut mid-word.
    assert wb.sheetnames[0] == "A very long sheet title that"
    aside = [{"id": "c", "title": "Biggest due baskets (retailers to call)", "note": "", "columns": [], "rows": []}]
    assert load_workbook(io.BytesIO(to_xlsx(aside, "H"))).sheetnames == ["Biggest due baskets"]
    assert "No records yet." in [c for row in wb.worksheets[0].iter_rows(values_only=True) for c in row]
    assert "50%" in to_csv(tables)
    kpis, actions = kpi_table({"calls": 3}, [{"title": "Push X", "body": "why"}])
    assert (
        kpis["rows"][0] == {"metric": "Calls", "value": 3, "_kind": "int"} and actions["rows"][0]["title"] == "Push X"
    )
    assert order_tables([])[0]["rows"] == []


def test_FR01_plan_rows_carry_structured_why_now_facts(client: TestClient) -> None:
    """Each plan row has ``facts`` (due count, top due products, typical order, cross-sell options) for the console."""
    plan = client.get("/api/plan").json()
    rows = [r for w in plan["windows"].values() for r in w["plan"]]
    assert rows
    for r in rows:
        f = r["facts"]
        assert 0 < f["due_skus"] <= f["skus"] and len(f["top_due"]) == min(3, f["due_skus"])
        assert f["typical_order_inr"] > 0 and f["cross_sell_options"] >= 0
        assert "callback_due" in f and "open_complaint" in f


def test_FR05_accepted_purpose_offer_is_logged_as_an_accepted_repeat_order(client: TestClient) -> None:
    """Saying yes to the opening suggestion (the most overdue SKU) is an accepted replenishment, not an upsell.

    The suggestion funnel on the Insights view reads these events; logging the purpose offer as "upsell" showed every
    accepted repeat order as 0% accepted.
    """
    import telecaller.api.console_api as api

    c = client.post("/api/text-call/R059").json()
    r = c
    for line in ["haan ji", "haan boliye", "haan"]:
        r = client.post(f"/api/text-call/R059/{c['call_id']}", json={"text": line}).json()
    events = [e for e in api.REPO.records("RecommendationEvent") if e["call_id"] == c["call_id"]]
    accepted = [e for e in events if e["outcome"] == "accepted"]
    assert accepted, (r.get("reply"), events)
    assert all(e["kind"] == "replenishment" for e in accepted if e["reason_code"] == "purpose")
    assert not any(e["kind"] == "upsell" for e in events)
