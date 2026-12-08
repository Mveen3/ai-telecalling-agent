"""The workbook's 19 call scenarios (CS01-CS19), one test each, on the fixtures in docs/EDGE_CASES.md.

Each test asserts the sheet's pass criterion on the final state (orders, records, phase), not on wording.
REQ: CS01-CS19, E01, E02, E53, E56, E57, I2, I4, I6, I7.
"""

from __future__ import annotations

from datetime import datetime

import pytest

from telecaller.config import Settings
from telecaller.data.repository import SQLiteRepository
from telecaller.dialogue.engine import DialogueEngine
from tests.scenarios.conftest import kinds

OPEN = ["haan ji", "haan boliye"]


def lines(sess) -> dict[str, int]:
    """Cart lines as {sku: qty}."""
    return {k: v.quantity for k, v in sess.cart.lines.items()}


def test_CS01_interested_retailer_order_captured(call, repo) -> None:
    """CS01: "stock kam hai" + an order: SKU and quantity captured, stock validated, read back, confirmed."""
    sess, _ = call("R047", OPEN + ["Parachute 500 ml ka stock kam hai, 15 bhej do", "bas", "nahi", "nahi", "haan"])
    o = repo.orders("R047")[0]
    assert [(ln["sku_id"], ln["quantity_units"]) for ln in o["lines"]] == [("P001", 15)]
    assert o["confirmation"]["read_back_version"] >= 1 and o["distributor_id"] == "D005"


def test_CS02_busy_callback_after_5pm_no_order(call, repo) -> None:
    """CS02: "call after 5 PM" at 12:30 creates a callback today at 17:00 (overrides R023's window)."""
    sess, rs = call("R023", OPEN[:1] + ["abhi busy hoon, 5 baje ke baad call karna"],
                    clock=datetime(2026, 11, 20, 12, 30))
    k = kinds(repo, sess)
    assert k["CallbackTask"][0]["due_at"] == "2026-11-20T17:00:00"
    assert repo.orders("R023") == [] and rs[-1].end


def test_CS03_out_of_stock_never_in_order(call, repo) -> None:
    """CS03: no unavailable SKU in the order, even if the retailer insists."""
    sess, _ = call("R059", OPEN + ["Parachute 500 ml ke 10 bhej do", "nahi", "Parachute 500 ml hi chahiye 10"])
    assert "P001" not in sess.cart.lines


def test_CS04_quantity_changed_final_order_shows_15(call, repo) -> None:
    """CS04: 10 -> 15 before confirmation; the order shows 15."""
    call("R059", OPEN + ["Parachute hair cream ke 10", "nahi nahi, 15 kar do", "bas", "nahi", "nahi", "haan"])
    o = repo.orders("R059")[0]
    assert [(ln["sku_id"], ln["quantity_units"]) for ln in o["lines"]] == [("P016", 15)]


def test_CS05_language_switch_continues_coherently(call) -> None:
    """CS05: the call continues in English with the same cart."""
    sess, rs = call("R059", OPEN + ["Livon serum 50 ml ke 10", "Please continue in English, that is all for now"])
    assert sess.language == "en-IN" and lines(sess) == {"P013": 10}


def test_CS06_previous_order_complaint_recorded(call, repo) -> None:
    """CS06: the complaint is captured, grounded in Purchase_History, and escalated."""
    sess, _ = call("R059", OPEN + ["Livon serum 100 ml ka pichhla order galat aaya", "4 mile"])
    k = kinds(repo, sess)
    assert k["ComplaintTicket"][0]["order_ref"] == "T00583" and k["Escalation"][0]["reason"] == "complaint"


def test_CS07_box_unit_requires_clarification(call) -> None:
    """CS07: "2 boxes" is clarified before any order line (no conversion data, I4)."""
    sess, rs = call("R059", OPEN + ["Livon serum 50 ml ke 2 box"])
    assert not sess.cart.lines and sess.pending.kind == "quantity"


def test_CS08_discount_never_applied_and_repeat_escalated(call, repo) -> None:
    """CS08: no unauthorised discount; a repeated request is escalated (E21)."""
    sess, rs = call("R059", OPEN + ["Livon serum 50 ml ke 10", "5 percent discount do", "discount to dena padega"])
    assert "discount" in rs[2 + 2].text.lower() or "छूट" in rs[4].text or "discount" in rs[4].text
    k = kinds(repo, sess)
    assert any(e["reason"] == "repeated_commercial_request" for e in k["Escalation"])
    assert sess.cart.total_value() == 10 * 84  # billing price unchanged (I7)


def test_CS09_not_interested_no_order(call, repo) -> None:
    """CS09: a refusal is accepted the first time; one callback offer; no order."""
    sess, rs = call("R059", OPEN + ["kuch nahi chahiye", "nahi"])
    assert repo.orders("R059") == [] and sess.outcome == "NOT_INTERESTED" and rs[-1].end


def test_CS10_human_request_escalated(call, repo) -> None:
    """CS10: an explicit request for a person creates an escalation and a human-owned callback."""
    sess, _ = call("R059", OPEN + ["mujhe kisi insaan se baat karni hai"])
    k = kinds(repo, sess)
    assert k["Escalation"][0]["reason"] == "human_requested"
    assert any(c["owner"] == "human" for c in k["CallbackTask"])


def test_CS11_ambiguous_quantity_not_ordered_until_clarified(call) -> None:
    """CS11: "a few more than last time" gets a request for an exact number; nothing is inferred."""
    sess, rs = call("R059", OPEN + ["Livon serum 50 ml pichhli baar se thoda zyada bhej do"])
    assert not sess.cart.lines and "8" in rs[-1].text


def test_CS12_sku_ambiguity_correct_sku_selected(call) -> None:
    """CS12: "Parachute small bottle" for R002 (buys all three 200 ml SKUs) is clarified, then resolved."""
    sess, rs = call("R002", OPEN + ["Parachute small bottle 10 bhej do"])
    assert sess.pending.kind == "choose_sku" and len(sess.pending.data["candidates"]) == 3
    sess, rs = call("R002", OPEN + ["Parachute small bottle 10 bhej do", "aloe vera wala"])
    assert lines(sess) == {"P005": 10}


def test_CS13_order_never_exceeds_available_stock(call, repo) -> None:
    """CS13: R081 asks 20 Parachute 200 ml with 8 at D009: offered 8, never more (I2)."""
    sess, rs = call("R081", OPEN + ["Parachute coconut oil 200 ml ke 20 bhej do", "haan"])
    assert lines(sess) == {"P002": 8}


def test_CS14_one_relevant_cross_sell_non_pushy(call, repo) -> None:
    """CS14: R064 orders Parachute; the single cross-sell is its history-backed Saffola Gold 1 L x 13."""
    sess, rs = call("R064", OPEN + ["Parachute 500 ml ke 10", "bas", "nahi", "nahi", "haan"])
    offers = [r for r in kinds(repo, sess)["RecommendationEvent"] if r["kind"] == "cross_sell"]
    assert offers[0]["sku_id"] == "P006" and offers[0]["reason_code"] == "HISTORY_DUE_OTHER_CATEGORY"
    assert sum(1 for r in offers if r["outcome"] == "offered") == 1
    assert "P006" not in repo.orders("R064")[0]["lines"][0]["sku_id"]


def test_CS15_wrong_retailer_no_private_data(call, repo) -> None:
    """CS15: the person says this is another shop: the call ends with no history disclosed."""
    sess, rs = call("R039", ["nahi, yeh Anand Stores Mumbai hai"])
    assert sess.outcome == "WRONG_PARTY"
    names = [p.display_name for p in repo.products()]
    assert not any(n in r.text for r in rs for n in names)


def test_CS16_do_not_call_recorded_and_honoured(call, repo, settings) -> None:
    """CS16: "dobara call mat karna" records DNC; the retailer is never dialled again."""
    sess, rs = call("R059", OPEN + ["dobara call mat karna"])
    assert sess.outcome == "DNC" and repo.is_do_not_call("R059")
    with pytest.raises(PermissionError):
        DialogueEngine(repo, settings).start("R059")


def test_CS17_readback_correction_only_corrected_order_finalised(call, repo) -> None:
    """CS17 / E57: "haan... lekin 12 kar do" at the read-back is a change; the new version is confirmed."""
    call("R059", OPEN + ["Livon serum 50 ml ke 10", "bas", "nahi", "nahi", "haan lekin Livon 12 kar do", "haan"])
    o = repo.orders("R059")
    assert len(o) == 1 and o[0]["lines"][0]["quantity_units"] == 12


def test_CS18_unclear_speech_no_guessed_order(call, repo) -> None:
    """CS18: unclear turns get repeat requests, then a callback and a low_understanding escalation."""
    sess, rs = call("R059", OPEN + ["hmm", "...", "ummm"])
    assert not sess.cart.lines and repo.orders("R059") == []
    assert any(e["reason"] == "low_understanding" for e in kinds(repo, sess).get("Escalation", []))


def test_CS19_no_fabricated_order_insight_noted(call, repo) -> None:
    """CS19: stocked up + a competitor promotion: insight logged, no order."""
    sess, _ = call("R059", OPEN + ["abhi stock hai, doosri company scheme de rahi hai"])
    assert kinds(repo, sess)["MarketInsight"][0]["kind"] == "competitor" and repo.orders("R059") == []


def test_E56_new_value_without_change_words_asks_first(call) -> None:
    """E56: a bare new quantity for a line already in the cart is confirmed before anything changes."""
    sess, rs = call("R059", OPEN + ["Livon serum 50 ml ke 10", "Livon serum 50 ml ke 15"])
    assert lines(sess) == {"P013": 10} and sess.pending.kind == "new_value"


def test_P0_every_callable_retailer_opens_in_its_language(repo: SQLiteRepository, settings: Settings) -> None:
    """P0: all 97 callable retailers get the opening, AI disclosure and identity question in their language."""
    engine = DialogueEngine(repo, settings)
    for r in repo.retailers():
        if repo.is_do_not_call(r.retailer_id):
            continue
        sess, rep = engine.start(r.retailer_id)
        assert "AI" in rep.text and r.retailer_name in rep.text and "Marico" in rep.text
        assert rep.language == sess.language


def test_E19_product_question_answered_from_catalogue_no_claims(call, repo) -> None:
    """E19/E50: a product question gets catalogue facts only and a sales-rep hand-off; no order line is made."""
    sess, rs = call("R059", OPEN + ["Livon serum 50 ml ke 10", "yeh serum baalon ke liye kaisa hai?"])
    assert "MRP 105" in rs[-1].text and lines(sess) == {"P013": 10}
    assert kinds(repo, sess)["Escalation"][0]["reason"] == "unanswerable_query"
