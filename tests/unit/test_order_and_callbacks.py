"""Order cart invariants (one test each), versioned confirmation, and callback-time resolution.

REQ: I1, I2, I2b, I5, I6, I7, I8, I10, CS04, CS13, CS17, E23-E26, E38, CS02, S6.
"""

from __future__ import annotations

from datetime import datetime, time

import pytest

from telecaller.config import Settings
from telecaller.data.repository import SQLiteRepository
from telecaller.domain.callback_time import resolve_callback_time
from telecaller.domain.order import Cart

NOW = datetime(2026, 11, 20, 17, 30)


def cart(repo: SQLiteRepository, settings: Settings, rid: str = "R059", call: str = "call-1") -> Cart:
    """A fresh cart for a retailer.

    Args:
        repo: The test repository.
        settings: Project settings.
        rid: Retailer ID.
        call: Call ID (holds are kept per call).

    Returns:
        An empty cart.
    """
    return Cart(repo, settings, rid, call)


def test_I1_quantity_must_be_positive_whole_units(repo, settings) -> None:
    """Zero or negative quantities are rejected. REQ: I1."""
    c = cart(repo, settings)
    assert c.apply("P013", 0).code == "INVALID_QTY"
    assert c.apply("P013", -3).code == "INVALID_QTY"


def test_I8_out_of_stock_sku_never_enters_cart(repo, settings) -> None:
    """R059's Parachute 500 ml is out of stock at D006: refused. REQ: I8, S2, CS03."""
    r = cart(repo, settings).apply("P001", 10)
    assert (r.ok, r.code, r.data["available"]) == (False, "OUT_OF_STOCK", 0)


def test_I2_CS13_quantity_capped_by_available_stock(repo, settings) -> None:
    """R081 asks 20 of Parachute 200 ml with only 8 at D009: refused with the available count. REQ: I2, CS13."""
    r = cart(repo, settings, "R081").apply("P002", 20)
    assert (r.code, r.data["available"]) == ("STOCK_LIMIT", 8)


def test_I2b_second_call_sees_reduced_stock(repo, settings) -> None:
    """After one confirmed order of 10 Parachute 200 ml at D006, another call can take only 4. REQ: I2b, E52."""
    c1 = cart(repo, settings, "R059", "c1")
    assert c1.apply("P002", 10).ok
    v = c1.summary().data["version"]
    assert c1.confirm(v, "haan confirm", 9, NOW).ok
    c2 = cart(repo, settings, "R053", "c2")
    assert c2.apply("P002", 10).data["available"] == 4


def test_I5_high_retailer_quantity_held_pending_until_confirmed(repo, settings) -> None:
    """R059 says 60 Livon Serum 50 ml (limit 27): held PENDING; no read-back until re-confirmed. REQ: I5, E09."""
    c = cart(repo, settings)
    r = c.apply("P013", 60)
    assert r.code == "SANITY_CONFIRM" and r.data["limit"] == 27
    assert c.summary().code == "PENDING_LINES"
    assert c.confirm_pending("P013").ok
    assert c.summary().ok


def test_I5_agent_recommended_quantity_not_reconfirmed(repo, settings) -> None:
    """A quantity the agent proposed and the retailer accepted is not re-confirmed. REQ: I5 (D19)."""
    assert cart(repo, settings).apply("P013", 11, source="recommendation").ok


def test_I10_set_and_add_are_distinct_CS04(repo, settings) -> None:
    """10 then 'make it 15' sets 15; 'aur 5' adds. REQ: I10, CS04, S4."""
    c = cart(repo, settings)
    c.apply("P013", 10)
    assert c.apply("P013", 15, action="set").data["quantity"] == 15
    assert c.apply("P013", 5, action="add").data["quantity"] == 20


def test_E23_remove_line(repo, settings) -> None:
    """A removed line disappears. REQ: E23."""
    c = cart(repo, settings)
    c.apply("P013", 10)
    assert c.apply("P013", 0, action="remove").ok and not c.lines


def test_I6_E25_CS17_change_after_readback_invalidates_it(repo, settings) -> None:
    """Confirming an old read-back version fails after a change; the new version must be read back. REQ: CS17."""
    c = cart(repo, settings)
    c.apply("P013", 10)
    v1 = c.summary().data["version"]
    c.apply("P013", 12)
    assert c.confirm(v1, "haan", 5, NOW).code == "STALE_READBACK"
    v2 = c.summary().data["version"]
    r = c.confirm(v2, "haan", 6, NOW)
    assert r.ok and r.data["order"]["lines"][0]["quantity_units"] == 12


def test_I6_E26_duplicate_confirmation_one_order(repo, settings) -> None:
    """A second 'haan confirm' returns the same order and creates nothing new. REQ: E26, I6."""
    c = cart(repo, settings)
    c.apply("P013", 10)
    v = c.summary().data["version"]
    first = c.confirm(v, "haan", 4, NOW)
    second = c.confirm(v, "haan haan confirm", 5, NOW)
    assert first.data["created"] and not second.data["created"]
    assert len(repo.orders("R059")) == 1


def test_I6_empty_order_cannot_be_confirmed(repo, settings) -> None:
    """A zero-line order can never be confirmed. REQ: I6, E27."""
    c = cart(repo, settings)
    assert c.summary().code == "EMPTY"
    assert c.confirm(0, "haan", 1, NOW).code == "EMPTY"


def test_I7_order_priced_from_product_master(repo, settings) -> None:
    """Line values use billing prices only; the order JSON carries MRP and billing price. REQ: I7, FR-11."""
    c = cart(repo, settings)
    c.apply("P013", 11)
    o = c.confirm(c.summary().data["version"], "haan", 3, NOW).data["order"]
    ln = o["lines"][0]
    assert (ln["unit_price_inr"], ln["mrp_inr"], ln["line_value_inr"], o["order_value_inr"]) == (84, 105, 924, 924)
    assert o["idempotency_key"] == "call-1:1" and o["distributor_id"] == "D006"


def test_E24_cancel_creates_no_order(repo, settings) -> None:
    """Cancelling before confirmation sends nothing to the OMS. REQ: E24."""
    c = cart(repo, settings)
    c.apply("P013", 10)
    c.cancel()
    assert repo.orders("R059") == [] and c.status == "CANCELLED"


CALLBACKS = [
    ("kal subah", NOW, datetime(2026, 11, 21, 10, 0), False),
    ("kal shaam 6 baje", NOW, datetime(2026, 11, 21, 18, 0), False),
    ("कल शाम 6 बजे", NOW, datetime(2026, 11, 21, 18, 0), False),
    ("shaam ko", datetime(2026, 11, 20, 12, 30), datetime(2026, 11, 20, 18, 0), False),
    ("call after 5 PM", datetime(2026, 11, 20, 12, 30), datetime(2026, 11, 20, 17, 0), False),
    ("5 baje ke baad call karna", datetime(2026, 11, 20, 12, 30), datetime(2026, 11, 20, 17, 0), False),
    ("parson 11 baje", NOW, datetime(2026, 11, 22, 11, 0), False),
    ("ek ghante baad", NOW, datetime(2026, 11, 20, 18, 30), False),
    ("raat 10 baje", NOW, datetime(2026, 11, 21, 10, 0), True),
    ("Monday", NOW, datetime(2026, 11, 23, 10, 0), False),
    ("kal saadhe 4 baje", NOW, datetime(2026, 11, 21, 16, 30), False),
]


@pytest.mark.parametrize(("text", "now", "expected", "adjusted"), CALLBACKS)
def test_E38_callback_phrases_resolved_on_demo_clock(text, now, expected, adjusted) -> None:
    """Hindi and English callback phrases resolve in code; 10 PM moves into hours. REQ: E38, CS02, S6."""
    r = resolve_callback_time(text, now, (time(9), time(21)))
    assert (r.when, r.adjusted) == (expected, adjusted), (text, r)


def test_E38_later_without_time_asks() -> None:
    """'baad mein' gives no time: the agent asks for one instead of guessing."""
    assert resolve_callback_time("baad mein", NOW).when is None


@pytest.mark.parametrize("channel", ["voice_ws", "voice_webrtc", "text_sim"])
def test_FR11_order_confirms_on_every_channel(repo, settings, channel: str) -> None:
    """An order confirmed on any live channel, including the hosted phone call (voice_ws), passes the order schema.

    Guards against an order model that rejects a live channel (confirming a phone order would then fail
    validation). REQ: FR-11, D26.

    Args:
        repo: Fresh repository.
        settings: Project settings.
        channel: The call channel.
    """
    c = Cart(repo, settings, "R059", f"call-{channel}", channel=channel)
    c.apply("P013", 10)
    r = c.confirm(c.summary().data["version"], "haan confirm", 4, NOW)
    assert r.ok and r.data["order"]["channel"] == channel
