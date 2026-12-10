"""The six published surprise scenarios (S1-S6), each tested on the ability it names, offline.

Fixtures follow docs/design/EDGE_CASES.md section 2 (R059 main flow). REQ: S1-S6, CS03-CS07, CS09, CS02.
"""

from __future__ import annotations

from tests.scenarios.conftest import kinds

OPEN = ["haan ji", "haan boliye"]  # identity confirmed, agrees to talk


def test_S1_switches_to_english_on_first_full_sentence(call, repo) -> None:
    """S1: a full English sentence switches the language at once; the cart and the voice continue."""
    sess, rs = call("R059", OPEN + ["Livon serum 50 ml ke 10 bhej do",
                                    "Let's talk in English. Add twelve Parachute hair cream please."])
    assert sess.language == "en-IN"
    assert rs[-1].language == "en-IN" and "Parachute Hair Cream 100 g" in rs[-1].text and "pieces" in rs[-1].text
    assert {k: v.quantity for k, v in sess.cart.lines.items()} == {"P013": 10, "P016": 12}


def test_S1_implicit_switch_without_request(call) -> None:
    """S1 variant: no explicit request, just a full English sentence."""
    sess, rs = call("R059", OPEN + ["I need ten pieces of Livon serum fifty ml please"])
    assert sess.language == "en-IN" and "noted" in rs[-1].text


def test_S1_hinglish_with_english_words_stays_hindi(call) -> None:
    """Single English words ("order confirm karo") never flip Hindi."""
    sess, _ = call("R059", OPEN + ["Livon serum 50 ml ke 10 order karo"])
    assert sess.language == "hi-IN"


def test_S2_out_of_stock_request_gets_alternative_and_demand_gap(call, repo) -> None:
    """S2: Parachute 500 ml is out of stock at D006: never in the cart; one close alternative; a DemandGap."""
    sess, rs = call("R059", OPEN + ["Parachute 500 ml ke 10 bhej do"])
    assert "P001" not in sess.cart.lines
    assert "Parachute Coconut Oil 200 ml" in rs[-1].text  # tier-1, bought before
    k = kinds(repo, sess)
    assert k["DemandGap"][0]["sku_id"] == "P001" and k["DemandGap"][0]["reason"] == "OUT_OF_STOCK"


def test_S2_quantity_not_carried_to_alternative(call) -> None:
    """Accepting the alternative pack asks for a quantity instead of reusing "10" (D22)."""
    sess, rs = call("R059", OPEN + ["Parachute 500 ml ke 10 bhej do", "haan 200 ml wala"])
    assert "कितने" in rs[-1].text and "P002" not in sess.cart.lines


def test_S3_complaint_grounded_in_transaction_and_escalated(call, repo) -> None:
    """S3: the complaint is resolved to a SKU, quoted from T00582, ticketed and escalated."""
    sess, rs = call("R059", OPEN + ["pichhli baar ka order galat aaya, 200 ml kam aaya",
                                    "nariyal tel wala", "sirf 3 mile"])
    assert any("8 November" in r.text and "5" in r.text for r in rs)
    k = kinds(repo, sess)
    t = k["ComplaintTicket"][0]
    assert (t["order_ref"], t["expected_qty"], t["reported_qty"]) == ("T00582", 5, 3)
    assert k["Escalation"][0]["reason"] == "complaint"


def test_S4_midway_quantity_change_reflected_in_final_order(call, repo) -> None:
    """S4: 10 then "10 nahi, 15 kar do": the confirmed order shows 15 (I10)."""
    sess, _ = call("R059", OPEN + ["Livon serum 50 ml ke 10", "10 nahi, 15 kar do", "bas", "haan"])
    order = repo.orders("R059")[0]
    assert [(ln["sku_id"], ln["quantity_units"]) for ln in order["lines"]] == [("P013", 15)]
    assert sess.outcome == "ORDER_PLACED"


def test_S5_ten_boxes_clarified_before_any_line(call) -> None:
    """S5: "10 box" is never converted: the agent asks for pieces, then captures the stated pieces (I4)."""
    sess, rs = call("R059", OPEN + ["Livon serum 50 ml ke 10 box bhej do"])
    assert "पीस में होता है" in rs[-1].text and "box" not in rs[-1].text.lower() and not sess.cart.lines
    sess, rs = call("R059", OPEN + ["Livon serum 50 ml ke 10 box bhej do", "12 pieces"])
    assert sess.cart.lines["P013"].quantity == 12


def test_S6_refusal_then_callback_task_created_no_order(call, repo) -> None:
    """S6: a refusal is accepted once, one callback is offered, the time is resolved in code."""
    sess, rs = call("R059", OPEN + ["aaj order nahi karna", "haan, kal shaam 6 baje call karna"])
    k = kinds(repo, sess)
    assert k["CallbackTask"][0]["due_at"] == "2026-11-21T18:00:00"
    assert repo.orders("R059") == [] and sess.outcome == "CALLBACK_SCHEDULED" and rs[-1].end
