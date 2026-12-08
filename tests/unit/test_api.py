"""Mock OMS and console API: schema validation, idempotency, review-queue actions (milestone M6).

REQ: FR-11, FC-09, DL-A, I6, E26, E60, E62.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from telecaller.data.repository import SQLiteRepository
from tests.conftest import WORKBOOK


@pytest.fixture()
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    """The FastAPI app bound to a fresh database.

    Args:
        tmp_path: Temporary directory.
        monkeypatch: pytest monkeypatch.

    Returns:
        A test client.
    """
    import telecaller.api.console_api as api
    repo = SQLiteRepository(tmp_path / "api.db", WORKBOOK)
    monkeypatch.setattr(api, "REPO", repo)
    monkeypatch.setattr(api, "ENGINE", api.DialogueEngine(repo, api.SETTINGS))
    return TestClient(api.app)


def _confirmed_order(client: TestClient) -> dict:
    """Run a short text call through the API and return the confirmed order."""
    c = client.post("/api/text-call/R059").json()
    for line in ["haan ji", "haan", "Livon serum 50 ml ke 10", "bas", "nahi", "nahi", "haan"]:
        r = client.post(f"/api/text-call/R059/{c['call_id']}", json={"text": line}).json()
    return r["order"]


def test_FR11_oms_accepts_confirmed_order_once(client: TestClient) -> None:
    """POST with the Idempotency-Key returns ACCEPTED; a repeat returns the same oms_order_id. REQ: E26, I6."""
    order = _confirmed_order(client)
    h = {"Idempotency-Key": order["idempotency_key"]}
    a = client.post("/oms/v1/orders", json=order, headers=h).json()
    b = client.post("/oms/v1/orders", json=order, headers=h).json()
    assert a["status"] == "ACCEPTED" and a["oms_order_id"] == b["oms_order_id"] and b["duplicate"]
    assert client.get(f"/oms/v1/orders/{order['order_id']}").json()["order_value_inr"] == 840


def test_FR11_oms_rejects_mismatched_key_and_invalid_schema(client: TestClient) -> None:
    """A wrong Idempotency-Key or an invalid order body is rejected (422)."""
    order = _confirmed_order(client)
    assert client.post("/oms/v1/orders", json=order, headers={"Idempotency-Key": "other"}).status_code == 422
    bad = {**order, "retailer_id": "X1"}
    h = {"Idempotency-Key": order["idempotency_key"]}
    assert client.post("/oms/v1/orders", json=bad, headers=h).status_code == 422


def test_E62_review_queue_actions_recorded(client: TestClient) -> None:
    """An escalation can be assigned and resolved; each action keeps actor and time. REQ: E60, E62."""
    c = client.post("/api/text-call/R059").json()
    for line in ["haan ji", "haan", "mujhe kisi insaan se baat karni hai"]:
        client.post(f"/api/text-call/R059/{c['call_id']}", json={"text": line})
    item = client.get("/api/escalations").json()[0]
    assert item["reason"] == "human_requested" and item["status"] == "OPEN"
    client.post(f"/api/escalations/{item['_id']}", json={"action": "assign", "actor": "asha"})
    done = client.post(f"/api/escalations/{item['_id']}", json={"action": "resolve", "actor": "asha",
                                                                "note": "called back"}).json()
    assert done["status"] == "RESOLVED" and [h["action"] for h in done["history"]] == ["assign", "resolve"]


def test_E02_console_plan_shows_dnc_suppressed_and_dnc_not_dialled(client: TestClient) -> None:
    """The planner lists DNC retailers as suppressed; starting a call to one is refused (403)."""
    plan = client.get("/api/plan").json()["windows"]
    suppressed = {s["retailer"] for p in plan.values() for s in p["suppressed"] if s["reason"] == "DO_NOT_CALL"}
    assert suppressed == {"R001", "R025", "R082"}
    assert client.post("/api/text-call/R001").status_code == 403


def test_kpis_after_one_order(client: TestClient) -> None:
    """KPIs count the call, the order and its value."""
    _confirmed_order(client)
    k = client.get("/api/kpis").json()
    assert k["calls"] == 1 and k["orders"] == 1 and k["avg_order_value_inr"] == 840.0
