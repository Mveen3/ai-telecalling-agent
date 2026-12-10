"""Mock OMS and console API: schema validation, idempotency, escalation-queue actions.

REQ: FR-11, FC-09, DL-A, I6, E26, E60, E62; the pre-call check for calls started by hand (E03).
"""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from telecaller.config import Settings
from telecaller.data.repository import SQLiteRepository
from telecaller.domain.planner import override_flags, precall_check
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
    """Run a short text call through the API and return the confirmed order (10 x Livon Serum 50 ml = Rs 840).

    The retailer orders one line, then says "bas" to every suggestion until the agent reads the order back, and
    confirms the read-back.

    Decision: answer by phase over a fixed list of replies, because the number of turns between the order line and
    the read-back (a cross-sell offer, an "anything else?") belongs to the dialogue policy, not to the OMS contract
    these tests check.

    Args:
        client: Test client of the standalone console app.

    Returns:
        The confirmed order record (the call's last API response carries it).
    """
    c = client.post("/api/text-call/R059").json()
    for line in ["haan ji", "haan", "Livon serum 50 ml ke 10"]:
        r = client.post(f"/api/text-call/R059/{c['call_id']}", json={"text": line}).json()
    for _ in range(4):  # a few turns at most: decline every suggestion, then confirm the read-back
        line = "haan" if r["phase"] == "READ_BACK" else "bas"
        r = client.post(f"/api/text-call/R059/{c['call_id']}", json={"text": line}).json()
        if r.get("order"):
            break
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


def test_D15_kpis_after_one_order(client: TestClient) -> None:
    """KPIs count the call, the order and its value."""
    _confirmed_order(client)
    k = client.get("/api/kpis").json()
    assert k["calls"] == 1 and k["orders"] == 1 and k["avg_order_value_inr"] == 840.0


# ------------------------------------------------------------------------------------------ pre-call check (E03)
def test_E03_precall_check_blocks_dnc_and_closed_hours_and_warns_outside_the_window(repo: SQLiteRepository,
                                                                                     settings: Settings) -> None:
    """Do-not-call and closed hours block; outside the preferred window only warns, and the override is audited.

    At the demo clock (17:30) R059's window (17:00-19:00) is open, R064's (10:00-12:00) is not.
    REQ: E03, C-2, E02.
    """
    clock = settings.demo_clock
    assert precall_check(repo, settings, "R059", clock) == {
        "retailer_id": "R059", "allowed": True, "blocked": [], "warnings": [], "callback_due": False,
        "audit_flags": []}
    r064 = precall_check(repo, settings, "R064", clock)
    assert r064["allowed"] and [w["code"] for w in r064["warnings"]] == ["outside_window"]
    assert override_flags(r064) == ["precall_override:outside_window"]
    dnc = precall_check(repo, settings, "R001", clock)
    assert not dnc["allowed"] and dnc["blocked"][0]["code"] == "do_not_call"
    late = precall_check(repo, settings, "R059", clock.replace(hour=21, minute=30))
    assert not late["allowed"] and late["blocked"][0]["code"] == "outside_calling_hours"


def test_E03_recent_completed_call_warns_but_a_dropped_call_or_a_due_callback_does_not(
        repo: SQLiteRepository, settings: Settings) -> None:
    """A completed call within two days warns; a dropped or unanswered call does not count; a due callback waives.

    REQ: E03, E44, C-2.
    """
    clock = settings.demo_clock
    yesterday = (clock - timedelta(days=1)).isoformat()
    repo.add_record("CallLog", {"retailer_id": "R059", "outcome": "DROPPED", "ended_at": yesterday},
                    retailer_id="R059")
    assert precall_check(repo, settings, "R059", clock)["warnings"] == []
    repo.add_record("CallLog", {"retailer_id": "R059", "outcome": "ORDER_PLACED", "ended_at": yesterday},
                    retailer_id="R059")
    check = precall_check(repo, settings, "R059", clock)
    assert [w["code"] for w in check["warnings"]] == ["recent_call"]
    repo.add_record("CallbackTask", {"retailer_id": "R059", "status": "OPEN",
                                     "due_at": (clock - timedelta(minutes=30)).isoformat()}, retailer_id="R059")
    waived = precall_check(repo, settings, "R059", clock)
    assert waived["callback_due"] and waived["warnings"] == []


def test_E03_console_text_call_warns_first_then_starts_with_an_audit_flag(client: TestClient) -> None:
    """The console's text call to a retailer outside its window gets 409; "Call anyway" starts it, flagged.

    REQ: E03.
    """
    warned = client.post("/api/text-call/R064")
    assert warned.status_code == 409
    assert warned.json()["detail"]["reason"] == "precall_warning"
    assert [w["code"] for w in warned.json()["detail"]["warnings"]] == ["outside_window"]
    started = client.post("/api/text-call/R064", json={"override": True})
    assert started.status_code == 200
    assert started.json()["audit_flags"] == ["precall_override:outside_window"]
