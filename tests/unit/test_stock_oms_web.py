"""Stock correctness under concurrency, the OMS hand-off, the data contract, web hardening and planner history.

Every test runs offline on a fresh SQLite database seeded from the workbook (no network, no LLM).
REQ: I2, I2b, I6, I7, FR-11, FC-09, DL-A, E26, E62, C-2, E03.
"""

from __future__ import annotations

import copy
import sqlite3
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from telecaller.config import Settings
from telecaller.data.repository import SQLiteRepository
from telecaller.domain.oms import ACK_FIELDS, OMSRejected, submit_order
from telecaller.domain.order import Cart
from tests.conftest import WORKBOOK

NOW = datetime(2026, 11, 20, 17, 30)
#: Retailers mapped to distributor D007, which holds 8 units of Saffola Oats 500 g (P009) in the snapshot.
D007_RETAILERS = ["R061", "R062", "R063", "R064", "R065", "R066", "R067", "R068", "R069", "R070"]


def _confirmed(repo: SQLiteRepository, settings: Settings, rid: str = "R059", call: str = "call-1",
               sku: str = "P013", qty: int = 10) -> dict[str, Any]:
    """Confirm a one-line order through the cart and return the full ``CartResult.data``.

    Args:
        repo: Repository.
        settings: Settings.
        rid: Retailer.
        call: Call ID.
        sku: SKU.
        qty: Units (sanity re-confirmation already given).

    Returns:
        ``{"order", "created", "oms"}``.
    """
    c = Cart(repo, settings, rid, call)
    assert c.apply(sku, qty, sanity_confirmed=True).ok
    r = c.confirm(c.summary().data["version"], "haan confirm", 5, NOW)
    assert r.ok, r
    return r.data


def _new_order(template: dict[str, Any], qty: int, *, key: str | None = None) -> dict[str, Any]:
    """A brand-new, internally consistent order built from a stored one (new IDs, new quantity).

    Args:
        template: A confirmed one-line order.
        qty: Units for its single line.
        key: Idempotency key (a fresh one by default).

    Returns:
        The order JSON.
    """
    call = f"ext-{uuid.uuid4().hex[:6]}"
    order = copy.deepcopy(template)
    order.update(order_id=str(uuid.uuid4()), call_id=call, idempotency_key=key or f"{call}:1")
    line = order["lines"][0]
    line.update(quantity_units=qty, line_value_inr=qty * line["unit_price_inr"])
    order.update(total_units=qty, order_value_inr=line["line_value_inr"])
    return order


@pytest.fixture()
def api(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[TestClient, SQLiteRepository]:
    """The standalone console/OMS app bound to a fresh database.

    Args:
        tmp_path: Temporary directory.
        monkeypatch: pytest monkeypatch.

    Returns:
        (test client, the repository behind it).
    """
    import telecaller.api.console_api as console
    repo = SQLiteRepository(tmp_path / "api.db", WORKBOOK)
    monkeypatch.setattr(console, "REPO", repo)
    monkeypatch.setattr(console, "ENGINE", console.DialogueEngine(repo, console.SETTINGS))
    yield TestClient(console.app), repo
    repo.close()


# ------------------------------------------------------------------------------------------ stock under concurrency
def test_I2_ten_concurrent_carts_never_confirm_more_than_the_snapshot(repo: SQLiteRepository, settings: Settings,
                                                                       monkeypatch: pytest.MonkeyPatch) -> None:
    """Ten simultaneous calls ordering 3 x P009 at D007 (8 in stock) confirm at most 8 units in total.

    A 1 ms delay inside every availability query widens any gap between "check" and "hold" (as a networked
    database would); the atomic ``try_hold`` and the confirmation re-check leave no such gap. REQ: I2, I2b.
    """
    real = repo.available_now

    def slow_available_now(*args: Any, **kwargs: Any) -> int:
        """Availability with an added round trip.

        Args:
            *args: Passed through.
            **kwargs: Passed through.

        Returns:
            The real availability.
        """
        time.sleep(0.001)
        return real(*args, **kwargs)

    monkeypatch.setattr(repo, "available_now", slow_available_now)
    start = threading.Barrier(len(D007_RETAILERS))
    errors: list[BaseException] = []

    def call(rid: str) -> None:
        """One call: add 3 units, read back, confirm (if the stock allowed the line).

        Args:
            rid: Retailer mapped to D007.
        """
        try:
            cart = Cart(repo, settings, rid, f"race-{rid}")
            start.wait()
            if cart.apply("P009", 3, sanity_confirmed=True).ok:
                cart.confirm(cart.summary().data["version"], "haan", 4, NOW)
        except BaseException as exc:  # noqa: BLE001 - any failure in a thread must fail the test
            errors.append(exc)

    threads = [threading.Thread(target=call, args=(rid,)) for rid in D007_RETAILERS]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    assert not errors, [repr(e) for e in errors[:3]]
    sold = sum(ln["quantity_units"] for o in repo.orders() for ln in o["lines"] if ln["sku_id"] == "P009")
    assert repo.snapshot_stock("D007", "P009") == 8
    assert 0 < sold <= 8
    assert sold == 6  # two calls fit 3 + 3; the third would need 3 of the 2 left
    assert real("D007", "P009") == 2


def test_I2b_try_hold_checks_and_holds_in_one_step(repo: SQLiteRepository) -> None:
    """A hold is written only when it fits; a refused hold leaves the earlier one unchanged. REQ: I2b."""
    assert repo.try_hold("a", "D006", "P002", 10, 900) == 14
    assert repo.try_hold("b", "D006", "P002", 6, 900) == 4  # refused: only 4 left for call b
    assert repo.available_now("D006", "P002", "b") == 4
    assert repo.try_hold("a", "D006", "P002", 20, 900) == 14  # refused: a keeps its 10
    assert repo.available_now("D006", "P002", "b") == 4
    assert repo.try_hold("a", "D006", "P002", 0, 900) == 14  # release
    assert repo.available_now("D006", "P002", "b") == 14


def test_I2_confirm_rechecks_stock_after_a_hold_expired(repo: SQLiteRepository, settings: Settings) -> None:
    """Call A's hold on 10 x P002 expires, call B takes 6, A's confirmation is refused with STOCK_CHANGED.

    Before the re-check both orders were stored (16 units against 14). Nothing is stored for A, its read-back
    is invalidated, and a corrected line (8) confirms. REQ: I2, I2b, I6.
    """
    a = Cart(repo, settings, "R059", "call-a")
    assert a.apply("P002", 10, sanity_confirmed=True).ok
    va = a.summary().data["version"]
    repo.set_hold("call-a", "D006", "P002", 10, ttl_seconds=-1)  # the hold has expired
    b = _confirmed(repo, settings, "R053", "call-b", "P002", 6)
    assert b["order"]["lines"][0]["stock_checked_units"] == 14
    r = a.confirm(va, "haan", 7, NOW)
    assert (r.ok, r.code, r.data) == (False, "STOCK_CHANGED",
                                      {"lines": [{"sku_id": "P002", "quantity": 10, "available": 8}]})
    assert repo.orders("R059") == []
    assert a.confirm(va, "haan", 8, NOW).code == "STALE_READBACK"
    assert a.apply("P002", 8, sanity_confirmed=True).ok
    done = a.confirm(a.summary().data["version"], "haan", 9, NOW)
    assert done.ok and done.data["order"]["lines"][0]["stock_checked_units"] == 8
    assert repo.available_now("D006", "P002") == 0


def test_I2b_stock_checked_units_is_the_availability_at_confirmation(repo: SQLiteRepository,
                                                                     settings: Settings) -> None:
    """The order records what its confirmation was checked against (at least the quantity). REQ: I2b, FR-11."""
    data = _confirmed(repo, settings, "R059", "call-1", "P013", 10)
    line = data["order"]["lines"][0]
    assert line["stock_checked_units"] == 116 >= line["quantity_units"]


def test_FC11_hot_path_indexes_exist_and_are_added_to_an_older_database(tmp_path: Path) -> None:
    """Stock, order-line, call-record, hold and OMS-ack indexes exist, also after opening an older database.

    REQ: FC-11 (scale: no full scans on per-turn queries).
    """
    db = tmp_path / "old.db"
    SQLiteRepository(db, WORKBOOK).close()
    expected = {"order_lines_stock", "order_lines_order", "records_call", "stock_holds_stock", "records_oms_key"}
    with sqlite3.connect(db) as con:
        for name in expected:
            con.execute(f"DROP INDEX {name}")
    SQLiteRepository(db, WORKBOOK).close()  # re-opening upgrades the schema
    with sqlite3.connect(db) as con:
        names = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type = 'index'")}
        plan = " ".join(str(r) for r in con.execute(
            "EXPLAIN QUERY PLAN SELECT payload FROM records WHERE kind = 'OMSAck' "
            "AND json_extract(payload, '$.idempotency_key') = ? ORDER BY id LIMIT 1", ("k",)))
    assert expected <= names
    assert "records_oms_key" in plan


# ------------------------------------------------------------------------------------------ OMS hand-off
def test_FR11_confirmed_call_order_is_acknowledged_by_the_oms_once(repo: SQLiteRepository,
                                                                   settings: Settings) -> None:
    """``Cart.confirm`` hands the order to the OMS; a repeated "haan" returns the same ack. REQ: FR-11, I6, E26."""
    c = Cart(repo, settings, "R059", "call-1")
    c.apply("P013", 10)
    v = c.summary().data["version"]
    first = c.confirm(v, "haan", 4, NOW).data
    again = c.confirm(v, "haan haan", 5, NOW).data
    assert first["oms"]["status"] == "ACCEPTED" and not first["oms"]["duplicate"]
    assert set(first["oms"]) == {*ACK_FIELDS, "duplicate"}
    assert first["oms"]["received_at"] == NOW.isoformat()
    assert again["oms"]["oms_order_id"] == first["oms"]["oms_order_id"] and again["oms"]["duplicate"]
    assert len(repo.records("OMSAck")) == 1 and not again["created"]


def test_FR11_failed_oms_hand_off_keeps_the_order_and_flags_review(repo: SQLiteRepository, settings: Settings,
                                                                   monkeypatch: pytest.MonkeyPatch) -> None:
    """If the OMS hand-off raises, the order stays confirmed, ``oms`` is None and the call is flagged. REQ: FR-11."""
    import telecaller.domain.order as order_module

    def broken(*_: Any, **__: Any) -> dict[str, Any]:
        """Simulate an OMS outage.

        Args:
            *_: Ignored.
            **__: Ignored.

        Raises:
            OMSRejected: Always.
        """
        raise OMSRejected(503, "unavailable", "OMS down")

    monkeypatch.setattr(order_module, "submit_order", broken)
    c = Cart(repo, settings, "R059", "call-1")
    c.apply("P013", 10)
    r = c.confirm(c.summary().data["version"], "haan", 4, NOW)
    assert r.ok and r.data["created"] and r.data["oms"] is None
    assert c.review_flags == ["oms_submit_failed"] and len(repo.orders("R059")) == 1


def test_I6_oms_replay_returns_the_original_ack_without_internal_fields(api, settings: Settings) -> None:
    """Posting the call's own order replays its first acknowledgement (duplicate true, no ``_id``/``_kind``).

    REQ: I6, E26, FR-11.
    """
    client, repo = api
    data = _confirmed(repo, settings)
    order = data["order"]
    resp = client.post("/oms/v1/orders", json=order, headers={"Idempotency-Key": order["idempotency_key"]})
    assert resp.status_code == 201
    ack = resp.json()
    assert set(ack) == {*ACK_FIELDS, "duplicate"} and ack["duplicate"]
    assert ack["oms_order_id"] == data["oms"]["oms_order_id"]


def test_I6_oms_same_key_with_a_different_body_is_409(api, settings: Settings) -> None:
    """A reused Idempotency-Key with a changed body is a conflict, not a silent replay. REQ: I6."""
    client, repo = api
    order = _confirmed(repo, settings)["order"]
    changed = {**order, "notes": "deliver tomorrow"}
    resp = client.post("/oms/v1/orders", json=changed, headers={"Idempotency-Key": order["idempotency_key"]})
    assert resp.status_code == 409 and resp.json()["detail"]["reason"] == "idempotency_key_reused"


def test_I6_oms_known_order_id_under_a_new_key_is_409_and_the_server_keeps_working(api, settings: Settings) -> None:
    """An order ID already stored under another key is 409 (it was a 500 that reset the connection). REQ: I6."""
    client, repo = api
    order = _confirmed(repo, settings)["order"]
    reused = {**_new_order(order, 2), "order_id": order["order_id"]}
    resp = client.post("/oms/v1/orders", json=reused, headers={"Idempotency-Key": reused["idempotency_key"]})
    assert resp.status_code == 409 and resp.json()["detail"]["reason"] == "order_id_exists"
    assert client.get(f"/oms/v1/orders/{order['order_id']}").status_code == 200


def test_I2_oms_new_order_is_checked_against_available_stock(api, settings: Settings) -> None:
    """A new order above ``available_now`` at the mapped distributor is 409; one within stock is accepted.

    After the call's 10 x P013 at D006 (116 in the snapshot) 106 remain. REQ: I2, I2b.
    """
    client, repo = api
    template = _confirmed(repo, settings)["order"]
    too_many = _new_order(template, 107)
    resp = client.post("/oms/v1/orders", json=too_many, headers={"Idempotency-Key": too_many["idempotency_key"]})
    assert resp.status_code == 409
    assert resp.json()["detail"]["lines"] == [{"sku_id": "P013", "quantity": 107, "available": 106}]
    fits = _new_order(template, 6)
    resp = client.post("/oms/v1/orders", json=fits, headers={"Idempotency-Key": fits["idempotency_key"]})
    assert resp.status_code == 201 and not resp.json()["duplicate"]
    assert repo.available_now("D006", "P013") == 100


def test_I2b_oms_post_naming_a_live_call_cannot_take_or_release_its_holds(api, settings: Settings) -> None:
    """A posted order quoting a live call's ``call_id`` is checked against stock minus that call's hold too.

    A live call holds 100 of the 116 x P013 at D006. A POST for 20 units under the live call's ID is 409 (16 left
    for anyone else), the live call still holds its 100, and its own confirmation then succeeds. REQ: I2, I2b.
    """
    client, repo = api
    live = Cart(repo, settings, "R059", "live-call")
    assert live.apply("P013", 100, sanity_confirmed=True).ok
    template = _new_order(_confirmed(repo, settings, call="other-call", qty=1)["order"], 20)
    posted = {**template, "call_id": "live-call", "idempotency_key": "live-call:99"}
    resp = client.post("/oms/v1/orders", json=posted, headers={"Idempotency-Key": "live-call:99"})
    assert resp.status_code == 409
    assert resp.json()["detail"]["lines"] == [{"sku_id": "P013", "quantity": 20, "available": 15}]
    assert repo.available_now("D006", "P013") == 15  # 116 - 1 sold - 100 still held by the live call
    assert live.confirm(live.summary().data["version"], "haan", 6, NOW).ok


def _break(order: dict[str, Any], how: str) -> dict[str, Any]:
    """Make one semantic error in a valid order.

    Args:
        order: A valid new order.
        how: Which rule to break.

    Returns:
        The broken order.
    """
    bad = copy.deepcopy(order)
    line = bad["lines"][0]
    if how == "price":
        line["unit_price_inr"] += 1
        line["line_value_inr"] = line["quantity_units"] * line["unit_price_inr"]
        bad["order_value_inr"] = line["line_value_inr"]
    elif how == "distributor":
        bad["distributor_id"] = "D001"
    elif how == "unknown_distributor":
        bad["distributor_id"] = "D999"
    elif how == "sku":
        line["sku_id"] = "P999"
    elif how == "totals":
        bad["order_value_inr"] += 1
    elif how == "line_value":
        line["line_value_inr"] += 1
    elif how == "status":
        bad["confirmation_status"] = "NOT_PLACED"
    elif how == "retailer":
        bad["retailer_id"] = "R999"
    return bad


@pytest.mark.parametrize(("how", "reason"), [
    ("price", "price_mismatch"), ("distributor", "wrong_distributor"), ("unknown_distributor", "unknown_distributor"),
    ("sku", "unknown_sku"), ("totals", "totals_mismatch"), ("line_value", "line_value_mismatch"),
    ("status", "not_confirmed"), ("retailer", "unknown_retailer")])
def test_I7_oms_rejects_orders_whose_content_is_wrong_with_422(api, settings: Settings, how: str,
                                                               reason: str) -> None:
    """Shape-valid orders that break a business rule are 422 with a reason, and store nothing. REQ: I2, I7, DL-A.

    Args:
        api: Client and repository.
        settings: Settings.
        how: The broken rule.
        reason: The expected reason code.
    """
    client, repo = api
    bad = _break(_new_order(_confirmed(repo, settings)["order"], 2), how)
    resp = client.post("/oms/v1/orders", json=bad, headers={"Idempotency-Key": bad["idempotency_key"]})
    assert resp.status_code == 422 and resp.json()["detail"]["reason"] == reason
    assert repo.get_order(bad["order_id"]) is None


def test_I6_submit_order_raises_typed_rejections(repo: SQLiteRepository, settings: Settings) -> None:
    """``submit_order`` raises ``OMSRejected`` with the HTTP-like status the route returns. REQ: I6, I7."""
    order = _confirmed(repo, settings)["order"]
    with pytest.raises(OMSRejected) as exc:
        submit_order(repo, {**order, "notes": "changed"})
    assert (exc.value.status, exc.value.reason) == (409, "idempotency_key_reused")
    with pytest.raises(OMSRejected) as exc:
        submit_order(repo, {**order, "retailer_id": "X1"})
    assert (exc.value.status, exc.value.reason) == (422, "invalid_schema")


# ------------------------------------------------------------------------------------------ escalation actions
def _escalation(repo: SQLiteRepository, status: str = "OPEN") -> int:
    """Store one escalation packet and return its record ID.

    Args:
        repo: Repository.
        status: Initial status.

    Returns:
        Record ID.
    """
    return repo.add_record("Escalation", {"retailer_id": "R059", "call_id": "c1", "reason": "human_requested",
                                          "urgency": "normal", "status": status, "due_at": "2026-11-21T10:00:00",
                                          "summary": ["Retailer asked for a person."]}, retailer_id="R059")


def test_E62_escalation_actor_and_note_lengths_are_bounded(api) -> None:
    """An actor above 200 or a note above 2,000 characters is refused (422); normal ones work. REQ: E62."""
    client, repo = api
    rid = _escalation(repo)
    assert client.post(f"/api/escalations/{rid}", json={"action": "assign", "actor": "a" * 201}).status_code == 422
    assert client.post(f"/api/escalations/{rid}", json={"action": "resolve", "actor": "asha",
                                                        "note": "n" * 2001}).status_code == 422
    assert client.post(f"/api/escalations/{rid}", json={"action": "assign", "actor": ""}).status_code == 422
    ok = client.post(f"/api/escalations/{rid}", json={"action": "resolve", "actor": "a" * 200, "note": "n" * 2000})
    assert ok.status_code == 200 and ok.json()["status"] == "RESOLVED"


@pytest.mark.parametrize("status", ["RESOLVED", "CLOSED_NO_ACTION"])
def test_E62_finished_escalation_cannot_be_assigned_again(api, status: str) -> None:
    """"Assign" on a resolved or closed item is 409 and leaves it unchanged. REQ: E62.

    Args:
        api: Client and repository.
        status: A finished state.
    """
    client, repo = api
    rid = _escalation(repo, status)
    resp = client.post(f"/api/escalations/{rid}", json={"action": "assign", "actor": "asha"})
    assert resp.status_code == 409 and resp.json()["detail"]["reason"] == "escalation_finished"
    assert next(e for e in repo.records("Escalation") if e["_id"] == rid)["status"] == status


# ------------------------------------------------------------------------------------------ planner call history
EVENING = "17:00-19:00"


def _row(plan: dict[str, Any], rid: str) -> dict[str, Any] | None:
    """The plan row of one retailer.

    Args:
        plan: A ``plan_window`` result.
        rid: Retailer.

    Returns:
        The row, or None when the retailer is not in the plan.
    """
    return next((p for p in plan["plan"] if p["retailer"] == rid), None)


def _log(repo: SQLiteRepository, rid: str, outcome: str, ended: datetime) -> None:
    """Store a minimal call log.

    Args:
        repo: Repository.
        rid: Retailer.
        outcome: Call outcome.
        ended: End time (demo clock).
    """
    repo.add_record("CallLog", {"retailer_id": rid, "outcome": outcome, "ended_at": ended.isoformat()},
                    retailer_id=rid)


def _callback(repo: SQLiteRepository, rid: str, due: datetime, owner: str = "agent") -> None:
    """Store an open callback task.

    Args:
        repo: Repository.
        rid: Retailer.
        due: Due time (demo clock).
        owner: agent or human.
    """
    repo.add_record("CallbackTask", {"retailer_id": rid, "call_id": "c0", "due_at": due.isoformat(),
                                     "reason": "requested", "requested_text": "shaam ko", "owner": owner,
                                     "status": "OPEN"}, retailer_id=rid)


def test_C2_plan_without_history_equals_the_as_of_plan(repo: SQLiteRepository, settings: Settings) -> None:
    """With no records, planning at the demo clock gives exactly the as-of-date plan. REQ: FR-01, DL-C."""
    from telecaller.domain.planner import plan_window
    for window in ("10:00-12:00", "12:00-14:00", "15:00-17:00", EVENING):
        assert plan_window(repo, window, settings.business, now=settings.demo_clock) == \
            plan_window(repo, window, settings.business)


def test_C2_planner_suppresses_a_retailer_called_today_unless_a_callback_is_due(repo: SQLiteRepository,
                                                                                settings: Settings) -> None:
    """A retailer with a completed call today is suppressed; a dropped call does not count; a callback revives it.

    R074 (first in the evening plan) completed a call: RECENTLY_CALLED. R083 only had a dropped call: still planned.
    A due agent callback brings R074 back with relationship 1. REQ: C-2, E03, FR-01.
    """
    from telecaller.domain.planner import plan_window
    clock = settings.demo_clock
    before = plan_window(repo, EVENING, settings.business, now=clock)
    assert before["plan"][0]["retailer"] == "R074"
    _log(repo, "R083", "DROPPED", clock)
    _log(repo, "R074", "ORDER_PLACED", clock)
    after = plan_window(repo, EVENING, settings.business, now=clock)
    assert _row(after, "R074") is None and _row(after, "R083") is not None
    assert after["eligible"] == before["eligible"] - 1
    sup = next(x for x in after["suppressed"] if x["retailer"] == "R074")
    assert sup["reason"] == "RECENTLY_CALLED" and sup["last_call"] == clock.isoformat()
    _callback(repo, "R074", clock.replace(minute=45))
    back = _row(plan_window(repo, EVENING, settings.business, now=clock), "R074")
    assert back is not None
    assert (back["components"]["relationship"], back["components"]["recency"]) == (1.0, 0.0)
    assert back["reasons"][0] == "callback due 2026-11-20 17:45"


def test_C2_callback_due_brings_a_retailer_from_another_window_into_the_plan(repo: SQLiteRepository,
                                                                             settings: Settings) -> None:
    """R064 (window 10:00-12:00) asked for 17:45: it joins the evening plan; a person's callback does not.

    REQ: C-2, CS02, S6.
    """
    from telecaller.domain.planner import plan_window
    clock = settings.demo_clock
    _callback(repo, "R064", clock.replace(minute=45), owner="human")
    assert _row(plan_window(repo, EVENING, settings.business, now=clock), "R064") is None
    _callback(repo, "R064", clock.replace(minute=45))
    row = _row(plan_window(repo, EVENING, settings.business, now=clock), "R064")
    assert row is not None and row["components"]["relationship"] == 1.0
    assert _row(plan_window(repo, "10:00-12:00", settings.business, now=clock), "R064")["components"][
        "relationship"] == 0.0  # the morning window ended before the callback time


def test_C2_open_complaint_follow_up_makes_a_retailer_eligible_without_due_stock(repo: SQLiteRepository,
                                                                                settings: Settings) -> None:
    """An open complaint follow-up makes a retailer eligible even with no due SKU in stock.

    When another call holds all of R074's due stock it is suppressed (NO_DUE_SKU_IN_STOCK); an open complaint
    escalation makes it eligible again with relationship 1 and a "follow up" reason. REQ: C-2, CS06, S3.
    """
    from telecaller.domain.features import sku_states
    from telecaller.domain.planner import plan_window
    clock = settings.demo_clock
    dist = repo.retailer("R074").distributor_id
    for st in sku_states(repo, "R074"):
        if st.is_due(settings.business) and st.stock > 0:
            repo.try_hold("other-call", dist, st.sku_id, st.stock, 900)
    plan = plan_window(repo, EVENING, settings.business, now=clock)
    assert {"retailer": "R074", "reason": "NO_DUE_SKU_IN_STOCK"} in plan["suppressed"]
    repo.add_record("Escalation", {"retailer_id": "R074", "reason": "complaint", "status": "ASSIGNED",
                                   "urgency": "normal", "due_at": "2026-11-21T10:00:00"}, retailer_id="R074")
    row = _row(plan_window(repo, EVENING, settings.business, now=clock), "R074")
    assert row is not None and row["components"]["relationship"] == 1.0
    assert "open complaint: follow up" in row["reasons"]


def test_C2_recency_counts_days_since_the_last_completed_call(repo: SQLiteRepository, settings: Settings) -> None:
    """A completed call 7 days ago gives recency 7/14 = 0.5 (never called = 1.0). REQ: FR-01, DL-C."""
    from datetime import timedelta

    from telecaller.domain.planner import plan_window
    clock = settings.demo_clock
    _log(repo, "R074", "ORDER_PLACED", clock - timedelta(days=7))
    row = _row(plan_window(repo, EVENING, settings.business, now=clock), "R074")
    assert row["components"]["recency"] == 0.5
    assert "last completed call 2026-11-13" in row["reasons"]


def test_C2_console_plan_applies_todays_calls(api) -> None:
    """``GET /api/plan`` plans at the demo clock: a retailer called today is listed as suppressed. REQ: C-2."""
    client, repo = api
    _log(repo, "R074", "ORDER_PLACED", datetime(2026, 11, 20, 17, 30))
    body = client.get("/api/plan").json()
    evening = body["windows"][EVENING]
    assert body["planned_at"] == "2026-11-20T17:30:00"
    assert "R074" not in {p["retailer"] for p in evening["plan"]}
    assert any(s["retailer"] == "R074" and s["reason"] == "RECENTLY_CALLED" for s in evening["suppressed"])


# ------------------------------------------------------------------------------------------ web hardening
def _web_app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, passcode: str = "") -> tuple[Any, SQLiteRepository]:
    """The hosted-demo app on a fresh database (no LLM, no voice pipeline).

    Args:
        tmp_path: Temporary directory.
        monkeypatch: pytest monkeypatch (restores the console module and the environment).
        passcode: ``CONSOLE_PASSCODE`` at start-up (empty: sign-in off).

    Returns:
        The app and its repository.
    """
    import telecaller.api.console_api as console
    from telecaller.web import main

    async def no_voice(*_: Any, **__: Any) -> None:
        """A voice runner that is never used (no call is answered here).

        Args:
            *_: Ignored.
            **__: Ignored.
        """

    repo = SQLiteRepository(tmp_path / "web.db", WORKBOOK)
    monkeypatch.setattr(console, "REPO", repo)
    monkeypatch.setattr(console, "ENGINE", console.ENGINE)
    monkeypatch.setattr(console, "TEXT_CALLS", {})
    monkeypatch.setenv("CONSOLE_PASSCODE", passcode)
    return main.create_app(voice_runner=no_voice), repo


def test_D26_one_client_address_cannot_hold_every_device_slot(repo: SQLiteRepository) -> None:
    """A client address may join at most ``max_devices_per_ip`` phones; others still join; leaving frees a slot.

    REQ: FR-01, DL-A (the public phone page must stay usable for real phones).
    """
    from telecaller.web.events import EventBus
    from telecaller.web.presence import DeviceRegistry, LiveCallError

    devices = DeviceRegistry(EventBus(), lambda: repo, max_devices=200, max_devices_per_ip=2)
    first = devices.join("R059", client_ip="203.0.113.7")
    devices.join("R064", client_ip="203.0.113.7")
    with pytest.raises(LiveCallError) as exc:
        devices.join("R059", client_ip="203.0.113.7")
    assert (exc.value.status_code, exc.value.reason) == (429, "too_many_devices_from_client")
    assert devices.join("R059", client_ip="198.51.100.9").retailer_id == "R059"
    devices.leave(first.device_id)
    assert devices.join("R059", client_ip="203.0.113.7").retailer_id == "R059"
    assert "client_ip" not in devices.view(first)


def test_D26_device_socket_applies_the_per_client_cap(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                      settings: Settings) -> None:
    """Over ``/ws/device`` the third phone from one address is closed with 1013; another address still joins.

    REQ: FR-01, DL-A.
    """
    from starlette.websockets import WebSocketDisconnect

    assert settings.web.max_devices_per_ip == 20
    app, repo = _web_app(tmp_path, monkeypatch)
    one, other = {"X-Forwarded-For": "203.0.113.7"}, {"X-Forwarded-For": "198.51.100.9"}
    url = "/ws/device?retailer_id=R059"
    with TestClient(app) as c:
        c.app.state.live.devices.max_devices_per_ip = 2
        with c.websocket_connect(url, headers=one) as a, c.websocket_connect(url, headers=one) as b:
            assert a.receive_json()["type"] == "welcome" and b.receive_json()["type"] == "welcome"
            with c.websocket_connect(url, headers=one) as third, pytest.raises(WebSocketDisconnect) as exc:
                third.receive_json()
            assert exc.value.code == 1013
            with c.websocket_connect(url, headers=other) as d:
                assert d.receive_json()["type"] == "welcome"
    repo.close()


def test_D26_api_docs_hidden_when_sign_in_is_on(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """With ``CONSOLE_PASSCODE`` set, /docs, /redoc and /openapi.json do not exist; without it they are served.

    REQ: DL-A (the hosted URL is public).
    """
    app, repo = _web_app(tmp_path / "on", monkeypatch, passcode="a-test-passcode")
    with TestClient(app) as c:
        assert [c.get(p).status_code for p in ("/docs", "/redoc", "/openapi.json")] == [404, 404, 404]
    repo.close()
    app, repo = _web_app(tmp_path / "off", monkeypatch)
    with TestClient(app) as c:
        assert [c.get(p).status_code for p in ("/docs", "/redoc", "/openapi.json")] == [200, 200, 200]
    repo.close()


def test_FC11_record_check_runs_off_the_event_loop_and_keeps_event_order(repo: SQLiteRepository,
                                                                        settings: Settings) -> None:
    """The ``records.changed`` check (SQL) runs in a worker thread; the notice still follows its own event.

    Both entry points are covered: the voice sink's awaited publish and a synchronous publish on the loop
    (``end_voice_call``). REQ: FC-11 (one event loop carries every live call's audio).
    """
    import asyncio

    from telecaller.web.presence import build_hub

    async def scenario() -> tuple[int, list[int], list[dict[str, Any]]]:
        """Publish two call events on a running loop and collect threads and events.

        Returns:
            (loop thread, threads that ran the check, published events).
        """
        hub = build_hub(settings, lambda: repo, lambda: None)
        threads: list[int] = []
        events: list[dict[str, Any]] = []
        real = hub.watcher.changes

        def spy(store: Any, event: dict[str, Any]) -> list[str]:
            """Record the thread that runs the check.

            Args:
                store: Repository.
                event: Event.

            Returns:
                The real result.
            """
            threads.append(threading.get_ident())
            return real(store, event)

        hub.watcher.changes = spy  # type: ignore[method-assign]
        hub.bus.publish = lambda e: events.append(e) or 1  # type: ignore[method-assign]
        repo.add_record("Escalation", {"reason": "human_requested"}, retailer_id="R059", call_id="c1")
        await hub.publish_call_event_async({"type": "call.turn", "call_id": "c1"})
        repo.add_record("CallLog", {"outcome": "ESCALATED"}, retailer_id="R059", call_id="c1")
        hub.publish_call_event({"type": "call.ended", "call_id": "c1"})
        while hub._background:
            await asyncio.sleep(0.01)
        return threading.get_ident(), threads, events

    loop_thread, threads, events = asyncio.run(scenario())
    assert len(threads) == 2 and loop_thread not in threads
    assert [e["type"] for e in events] == ["call.turn", "records.changed", "call.ended", "records.changed"]
    assert events[1]["kinds"] == ["Escalation"] and events[3]["kinds"] == ["CallLog"]
