"""Data-layer tests: the loader and repository reproduce the audited workbook facts.

Acceptance: counts exactly, ratios to 2 decimals, the do-not-call set, invariant I2b and
idempotent order storage. REQ: FC-01, FC-07, CS16, E02, E26, E52, I2b, I6.
"""

from __future__ import annotations

import threading
from collections import Counter
from datetime import date

from telecaller.data.repository import SQLiteRepository


def test_A01_sheet_counts_match_audit(repo: SQLiteRepository) -> None:
    """Row counts equal the audited workbook (A01): 100 / 20 / 1,000 / 200 / 100 / 19."""
    assert len(repo.retailers()) == 100
    assert len(repo.products()) == 20
    assert sum(len(repo.history(r.retailer_id)) for r in repo.retailers()) == 1000
    assert all(len(repo.history(r.retailer_id)) == 10 for r in repo.retailers())
    assert len(repo.scenarios()) == 19
    assert repo.snapshot_stock("D006", "P002") == 14


def test_FC02_retailers_identified_by_id_not_name(repo: SQLiteRepository) -> None:
    """100 retailers share only 78 names, so names cannot be keys (audit A03)."""
    names = Counter(r.retailer_name for r in repo.retailers())
    assert len(names) == 78
    assert names["Anand Stores"] >= 2


def test_E02_do_not_call_set_is_R001_R025_R082(repo: SQLiteRepository) -> None:
    """The sheet's Do_Not_Call_Flag flags exactly R001, R025 and R082. REQ: E02, CS16."""
    dnc = {r.retailer_id for r in repo.retailers() if repo.is_do_not_call(r.retailer_id)}
    assert dnc == {"R001", "R025", "R082"}


def test_CS16_runtime_dnc_persists(repo: SQLiteRepository) -> None:
    """A runtime DNC request makes the retailer non-callable from then on. REQ: CS16."""
    assert not repo.is_do_not_call("R059")
    repo.add_record("DNCUpdate", {"retailer_id": "R059", "reason": "retailer asked"}, retailer_id="R059")
    assert repo.is_do_not_call("R059")


def test_A08_billing_price_is_80_percent_of_mrp(repo: SQLiteRepository) -> None:
    """Billing price = 0.8 x MRP for every SKU (audit A08); margins are data facts the agent may quote."""
    for p in repo.products():
        assert p.billing_price_inr * 5 == p.mrp_inr * 4
    assert repo.product("P006").margin_inr == 42


def test_FC04_r059_fixture_history(repo: SQLiteRepository) -> None:
    """R059's P002 last order is T00582 on 2026-11-08 for 5 units (the S3 complaint fixture)."""
    p002 = next(h for h in repo.history("R059") if h.sku_id == "P002")
    assert (p002.transaction_id, p002.order_date, p002.last_qty) == ("T00582", date(2026, 11, 8), 5)
    assert repo.retailer("R059").distributor_id == "D006"
    assert repo.snapshot_stock("D006", "P001") == 0


def test_I2b_second_order_capped_by_available_now(repo: SQLiteRepository) -> None:
    """Two orders of 10 for D006/P002 (14 in stock): after the first, only 4 remain. REQ: I2b, E52."""
    assert repo.available_now("D006", "P002") == 14
    repo.save_confirmed_order({"order_id": "o1", "idempotency_key": "call1:1", "retailer_id": "R059",
                               "distributor_id": "D006", "confirmation_status": "CONFIRMED",
                               "created_at": "2026-11-20T17:40:00",
                               "lines": [{"sku_id": "P002", "quantity_units": 10}]})
    assert repo.available_now("D006", "P002") == 4


def test_I2b_other_calls_holds_reduce_availability(repo: SQLiteRepository) -> None:
    """An in-cart hold by another live call is subtracted; the call's own hold is not. REQ: I2b."""
    repo.set_hold("callA", "D006", "P002", 10, ttl_seconds=900)
    assert repo.available_now("D006", "P002", call_id="callB") == 4
    assert repo.available_now("D006", "P002", call_id="callA") == 14
    repo.release_holds("callA")
    assert repo.available_now("D006", "P002", call_id="callB") == 14


def test_E26_duplicate_confirmation_creates_one_order(repo: SQLiteRepository) -> None:
    """The same idempotency key twice stores one order and decrements stock once. REQ: E26, I6."""
    order = {"order_id": "o1", "idempotency_key": "call1:2", "retailer_id": "R059", "distributor_id": "D006",
             "confirmation_status": "CONFIRMED", "created_at": "2026-11-20T17:40:00",
             "lines": [{"sku_id": "P013", "quantity_units": 11}]}
    _, created1 = repo.save_confirmed_order(order)
    _, created2 = repo.save_confirmed_order({**order, "order_id": "o2"})
    assert (created1, created2) == (True, False)
    assert len(repo.orders("R059")) == 1
    assert repo.available_now("D006", "P013") == 116 - 11


def test_A01_data_quality_report_notes_readme_discrepancies(repo: SQLiteRepository) -> None:
    """The loader reports the README's 100-row and 20-scenario claims as notes, with no integrity errors."""
    dq = repo.data_quality()
    assert any("200" in m for m in dq) and any("19" in m for m in dq)
    assert all(m.startswith("note:") for m in dq)


def test_FC11_repository_safe_under_concurrent_console_reads_and_call_writes(repo: SQLiteRepository) -> None:
    """Console reads running beside live-call writes never fail and lose no rows. REQ: FC-11, FR-09, I6.

    The console page fires several API requests at once (planner, records, escalations) while a voice call
    writes holds, records and its confirmed order. FastAPI runs plain ``def`` endpoints on a thread pool, so
    all of them reach the one shared SQLite connection from different threads. Before reads took the lock,
    ``GET /api/plan`` failed with ``sqlite3.InterfaceError: bad parameter or other API misuse`` when the
    console page loaded. Four reader threads and two writer threads start together on a barrier to force
    the overlap.
    """
    errors: list[BaseException] = []
    start = threading.Barrier(6)

    def reader() -> None:
        """Repeat the console's read pattern: DNC checks, records, orders and the data-quality notes."""
        start.wait()
        try:
            for _ in range(300):
                repo.records("DNCUpdate", retailer_id="R059")
                repo.is_do_not_call("R064")
                repo.orders()
                repo.get_order("no-such-order")
                repo.data_quality()
        except BaseException as exc:  # noqa: BLE001 - any failure in a thread must fail the test
            errors.append(exc)

    def writer(n: int) -> None:
        """Repeat a live call's write pattern, then confirm one order.

        Args:
            n: Writer number, used for a distinct call ID and idempotency key.
        """
        start.wait()
        try:
            for i in range(150):
                repo.add_record("ClarificationEvent", {"i": i}, retailer_id="R059", call_id=f"call{n}")
                repo.set_hold(f"call{n}", "D006", "P013", 1, ttl_seconds=60)
                repo.available_now("D006", "P013", call_id=f"call{n}")
            repo.save_confirmed_order({"order_id": f"o{n}", "idempotency_key": f"call{n}:1", "retailer_id": "R059",
                                       "distributor_id": "D006", "confirmation_status": "CONFIRMED",
                                       "created_at": "2026-11-20T17:40:00",
                                       "lines": [{"sku_id": "P013", "quantity_units": 1}]})
        except BaseException as exc:  # noqa: BLE001 - any failure in a thread must fail the test
            errors.append(exc)

    threads = [threading.Thread(target=reader) for _ in range(4)]
    threads += [threading.Thread(target=writer, args=(n,)) for n in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=120)
    assert not any(t.is_alive() for t in threads), "a thread hung (lock not released?)"
    assert not errors, [repr(e) for e in errors[:3]]
    assert len(repo.records("ClarificationEvent")) == 300
    assert len(repo.orders("R059")) == 2
