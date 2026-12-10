"""Regression tests for ordinary retailer replies that the rules once misread.

Each test replays a short, realistic exchange that used to end wrongly: an order placed without a real "yes", a
declined product in the confirmed order, history spoken before identity was clear, a complaint taken as an order, a
box count booked as pieces, "nothing else" ending the call with no order, an opt-out or a go-ahead not understood.
They complement the scenario suites with phrasings other than the ones the rules were first written for.

REQ: FR-02, FR-05, FR-09, FR-10, FR-11, CS09, CS13, CS15, CS16, CS17, S3, S5, S6; D10, D21, D23.
"""

from __future__ import annotations

import pytest

from tests.scenarios.conftest import kinds

OPEN = ["haan ji", "haan boliye"]  # identity confirmed, agrees to talk
#: R059 orders one line and declines the single suggestion: the next agent line is the read-back.
TO_READBACK = OPEN + ["Livon serum 50 ml ke 10", "nahi"]


def lines(sess) -> dict[str, int]:
    """The cart as {sku_id: quantity}.

    Args:
        sess: The call session.

    Returns:
        Quantity per SKU in the cart.
    """
    return {k: v.quantity for k, v in sess.cart.lines.items()}


# ------------------------------------------------------------------------------- confirmation needs a real yes
@pytest.mark.parametrize("reply", [
    "ठीक है, कल बताता हूँ", "theek hai par kal batata hoon", "haan par rate kya lagaya?", "हाँ हाँ पर rate क्या लगाया?",
    "ठीक है पर total कितना हुआ?", "सही है?", "जी, एक सेकंड", "ji ek second", "होल्ड करो एक मिनट",
    "एक मिनट होल्ड कीजिए", "हो सकता है, कल बताता हूँ", "कल हो पाएगा क्या?", "kya?",
])
def test_CS17_hedge_question_or_hold_at_read_back_never_confirms(call, repo, reply: str) -> None:
    """A hedge, a question, a deferral or "hold on" at the read-back places no order.

    The read-back accepts only a clear yes ("haan", "confirm kar do", "ठीक है भेज दो"): anything with a question,
    a contrast ("par", "lekin"), a time word ("kal") or a hold word is answered or re-asked instead.
    REQ: FR-10, CS17, I6.
    """
    sess, rs = call("R059", TO_READBACK + [reply])
    assert rs[-2].phase == "READ_BACK"
    assert repo.orders("R059") == [] and sess.outcome != "ORDER_PLACED"


def test_CS17_what_then_yes_confirms_only_after_the_repeat(call, repo) -> None:
    """"kya?" at the read-back repeats it; the "haan" that follows confirms the repeated version."""
    sess, rs = call("R059", TO_READBACK + ["kya?", "haan"])
    assert "Total" in rs[-2].text and sess.outcome == "ORDER_PLACED"
    assert repo.orders("R059")[0]["lines"][0]["quantity_units"] == 10


@pytest.mark.parametrize("reply", ["haan", "haan ji confirm kar do", "ठीक है, भेज दो", "हाँ जी", "yes, confirm",
                                   "haan bhej do na"])
def test_CS17_clear_yes_at_read_back_confirms(call, repo, reply: str) -> None:
    """A clear yes, including the softening tag "na" ("haan bhej do na"), confirms the order."""
    sess, _ = call("R059", TO_READBACK + [reply])
    assert sess.outcome == "ORDER_PLACED" and len(repo.orders("R059")) == 1


# ------------------------------------------------------------------------- a declined product stays declined
@pytest.mark.parametrize("reply", ["एक और चीज़ चाहिए था", "ek baat batao", "हाँ रुको", "hold karo ek minute"])
def test_FR08_declined_suggestion_never_enters_the_order(call, repo, reply: str) -> None:
    """After "nahi" to the suggestion, an idiom with "ek" ("one more thing") never adds the declined SKU.

    REQ: FR-08, CS14, I1.
    """
    sess, _ = call("R059", TO_READBACK + [reply, "haan"])
    declined = {"P008"}  # Saffola Active 1 L, R059's single suggestion
    assert not declined & set(lines(sess))
    for order in repo.orders("R059"):
        assert not declined & {ln["sku_id"] for ln in order["lines"]}


# ----------------------------------------------------------------------------- identity before any history
@pytest.mark.parametrize("reply", ["हो सकता है, आप कौन?", "ho sakta hai, kaun?", "जी बोलिए, आप कौन?"])
def test_CS15_hedged_identity_answer_discloses_no_history(call, repo, reply: str) -> None:
    """"Maybe, who's this?" is not a yes: the agent introduces itself and asks again; no history is spoken.

    REQ: CS15, FR-02.
    """
    sess, rs = call("R059", [reply])
    names = [p.display_name for p in repo.products()]
    assert not any(n in rs[-1].text for n in names) and "पिछली बार" not in rs[-1].text
    assert sess.phase == "OPENING" and not rs[-1].end


@pytest.mark.parametrize("reply", ["wrong number", "kaun Sharma? galat number", "गलत नंबर है",
                                   "yahan koi Sharma nahi hai"])
def test_CS15_wrong_number_closes_politely(call, repo, reply: str) -> None:
    """"Wrong number" ends the call as WRONG_PARTY with an apology and no product or history named."""
    sess, rs = call("R059", [reply])
    names = [p.display_name for p in repo.products()]
    assert sess.outcome == "WRONG_PARTY" and rs[-1].end
    assert not any(n in r.text for r in rs for n in names)


# ------------------------------------------------------------------------------- go-ahead replies are a yes
@pytest.mark.parametrize("reply", ["boliye", "बोलिए", "bataiye", "haan bataiye", "batao", "ji boliye"])
def test_FR04_go_ahead_reply_moves_to_the_offer(call, reply: str) -> None:
    """"Boliye" ("go ahead") at the purpose question is consent to talk: the agent makes its offer, no repeat request.

    REQ: FR-04, FR-06.
    """
    sess, rs = call("R059", ["haan ji", reply])
    assert "ask_repeat" not in rs[-1].moves and sess.phase in ("ORDER_CAPTURE", "PURPOSE")
    assert "आवाज़ साफ़ नहीं" not in rs[-1].text


# --------------------------------------------------------------------------- complaints are never orders
@pytest.mark.parametrize("reply", ["pichhli baar Livon 50 ml 5 ki jagah 3 hi aaye", "last time 8 ki jagah 5 aaye the"])
def test_S3_short_delivery_complaint_logged_not_ordered(call, repo, reply: str) -> None:
    """"3 came instead of 5" is a complaint about a past order: a ticket is logged and nothing enters the cart.

    REQ: S3, FR-11, CS06.
    """
    sess, _ = call("R059", OPEN + [reply])
    assert lines(sess) == {}
    assert kinds(repo, sess).get("ComplaintTicket") or (sess.pending and sess.pending.kind.startswith("complaint"))


# ----------------------------------------------------------------------------------- boxes are never pieces
@pytest.mark.parametrize("reply", ["Parachute hair cream ke दस डिब्बे", "hair cream ke 10 dabbe bhej do",
                                   "Livon serum 50 ml ki 2 peti"])
def test_S5_box_words_are_clarified_not_booked(call, reply: str) -> None:
    """A box, carton or peti count has no conversion in the data: the agent asks in pieces and books nothing.

    REQ: S5, CS07, I4; D21.
    """
    sess, rs = call("R059", OPEN + [reply])
    assert lines(sess) == {} and "clarify" in rs[-1].moves


# ------------------------------------------------------------------------- "nothing else" ends the list only
@pytest.mark.parametrize("done", ["aur kuch nahi chahiye", "bas itna hi", "aur kuch nahi", "that's all"])
def test_CS14_nothing_else_goes_to_read_back_not_refusal(call, repo, done: str) -> None:
    """"Aur kuch nahi chahiye" after a captured line is the end of the list: read-back, then the order is placed.

    REQ: FR-10, CS14, CS09.
    """
    sess, rs = call("R059", OPEN + ["Parachute hair cream ke 10", done, "haan"])
    assert rs[-2].phase == "READ_BACK" and sess.outcome == "ORDER_PLACED"
    assert {ln["sku_id"] for ln in repo.orders("R059")[0]["lines"]} == {"P016"}


# -------------------------------------------------------------------------------------- opt-out phrasings
@pytest.mark.parametrize("reply", ["फ़ोन मत करना", "फोन मत करना", "dobara phone mat karna", "please don't call again",
                                   "mujhe aise calls nahi chahiye", "humein call mat kiya karo"])
def test_CS16_opt_out_phrasings_record_do_not_call(call, repo, reply: str) -> None:
    """Every common way of saying "don't call me" records DNC (or asks to confirm it once), never an order turn.

    REQ: CS16, C-1.
    """
    sess, rs = call("R059", OPEN + [reply])
    assert repo.is_do_not_call("R059") or (sess.pending and sess.pending.kind == "dnc_confirm")


# ---------------------------------------------------------------------- volumes of a litre pack = packs
def test_FR05_ten_litre_of_a_one_litre_pack_is_ten_packs(call) -> None:
    """Workbook rule: "10 litre" of a 1-litre pack is 10 packs, never the agent's own suggested quantity.

    R064's purpose offer is Parachute Coconut Oil 1 litre (P003); "10 litre bhej do" books 10 of P003.
    REQ: FR-05, D21.
    """
    sess, _ = call("R064", OPEN + ["10 litre bhej do"])
    assert lines(sess).get("P003") == 10


# ------------------------------------------------------------------------- refusal, then a callback time
@pytest.mark.parametrize("reply,hour", [("abhi nahi, kal subah 11 baje call karna", 11),
                                        ("interested nahi abhi, shaam 6 baje phone karo", 18),
                                        ("abhi time nahi hai, kal 5 baje", 17)])
def test_S6_refusal_with_a_time_books_the_callback(call, repo, reply: str, hour: int) -> None:
    """A refusal that names a time books the callback at that time, with no order and no re-pitch.

    REQ: S6, FR-11, CS02.
    """
    sess, _ = call("R059", OPEN + [reply])
    tasks = kinds(repo, sess).get("CallbackTask", [])
    pending_time = sess.pending is not None and sess.pending.kind in ("callback_confirm", "callback_time")
    assert lines(sess) == {} and repo.orders("R059") == []
    assert (tasks and int(tasks[0]["due_at"][11:13]) == hour) or pending_time


# ------------------------------------------------------------------------------ the brief's example dialogue
@pytest.mark.parametrize("turns", [
    ["Haan, bataiye", "Haan, Parachute ka stock thoda kam hai", "200 ml ke 10 aur 500 ml ke 15 bhej do",
     "Haan, theek hai", "10", "bas", "Haan, bhej do"],
    ["हाँ, बताइए", "हाँ, पैराशूट का स्टॉक थोड़ा कम है", "200 ml के 10 और 500 ml के 15 भेज दो", "हाँ ठीक है", "10", "बस",
     "हाँ, भेज दो"],
], ids=["romanised", "devanagari"])
def test_FR07_brief_example_dialogue_replayed_on_R064(call, repo, turns: list[str]) -> None:
    """The brief's example call, replayed word for word on R064, ends with a confirmed order.

    "Haan, bataiye" is consent to talk (not a question); "Parachute ka stock thoda kam hai" gets the last quantities
    of the Parachute packs bought on the same date; the 200 ml is out of stock at D007 on the as-of date, so the agent
    offers an in-stock pack and asks its quantity (never carrying the 10 over, D22); the 500 ml x 15 from the same
    sentence is kept and taken next (E10); the single suggestion is declined; the read-back is confirmed.
    REQ: FR-03, FR-04, FR-05, FR-06, FR-07, FR-10, E10; D21, D22.
    """
    sess, rs = call("R064", turns)
    assert "ask_repeat" not in rs[1].moves and sess.pending is None
    assert "पिछली बार 9" in rs[2].text  # last quantities of the packs just named, spoken from history
    assert "stock में नहीं" in rs[3].text and "offer_alternative" in rs[3].moves
    order = repo.orders("R064")
    assert sess.outcome == "ORDER_PLACED" and len(order) == 1
    assert {ln["sku_id"]: ln["quantity_units"] for ln in order[0]["lines"]} == {"P001": 15, "P003": 10}
    assert not kinds(repo, sess).get("Escalation")


# ----------------------------------------------------------------- quantity change while a suggestion is open
@pytest.mark.parametrize("change,want", [("15 kar do", 15), ("make it twenty", 20), ("total 15 kar do", 15),
                                         ("पंद्रह कर दीजिए", 15), ("उसको बीस कर दो", 20), ("5 aur bhej do", 15)])
def test_S4_change_words_at_the_suggestion_change_the_retailers_line(call, repo, change: str, want: int) -> None:
    """"Livon 10" -> the agent's suggestion -> "15 kar do": the Livon line becomes 15; the suggestion is not ordered.

    REQ: S4, CS04, I10.
    """
    sess, _ = call("R059", OPEN + ["Livon 50 ml ke 10", change, "bas", "haan"])
    order = repo.orders("R059")
    assert sess.outcome == "ORDER_PLACED"
    assert {ln["sku_id"]: ln["quantity_units"] for ln in order[0]["lines"]} == {"P013": want}


@pytest.mark.parametrize("change", ["actually 15 bhejna", "sorry, 15", "nahi nahi, 15 chahiye"])
def test_S4_new_value_without_set_words_asks_total_or_more_first(call, repo, change: str) -> None:
    """"Actually 15" changes the retailer's line, but replace-or-add is asked first (E56); "total" makes it 15."""
    sess, rs = call("R059", OPEN + ["Livon 50 ml ke 10", change])
    assert sess.pending.kind == "new_value" and "resolve_contradiction" in rs[-1].moves and lines(sess) == {"P013": 10}
    sess, _ = call("R059", OPEN + ["Livon 50 ml ke 10", change, "total", "bas", "haan"])
    assert {ln["sku_id"]: ln["quantity_units"] for ln in repo.orders("R059")[0]["lines"]} == {"P013": 15}


def test_S4_plain_counter_quantity_still_answers_the_suggestion(call, repo) -> None:
    """"5 bhej do" (no change word) to "Saffola Active 1 litre ... 2 bhej doon?" is 5 of the suggested product."""
    sess, _ = call("R059", OPEN + ["Livon 50 ml ke 10", "5 bhej do", "haan"])
    lines_ = {ln["sku_id"]: ln["quantity_units"] for ln in repo.orders("R059")[0]["lines"]}
    assert sess.outcome == "ORDER_PLACED" and lines_ == {"P013": 10, "P008": 5}


@pytest.mark.parametrize("prefix", [["bas", "nahi"], ["nahi"]])
def test_S4_ruko_with_a_number_is_a_change_not_a_hold(call, prefix: list[str]) -> None:
    """"Ruko, 15 karo" carries a value: it changes the line instead of being taken as "hold on"."""
    sess, rs = call("R059", OPEN + ["Livon 50 ml ke 10"] + prefix + ["ruko, 15 karo"])
    assert lines(sess) == {"P013": 15} and "back_off" not in rs[-1].moves


# ------------------------------------------------------------------------------- English complaints
@pytest.mark.parametrize("reply", ["Your last delivery was short by two pieces",
                                   "The last order was wrong, I got the wrong quantity"])
def test_S3_english_complaint_is_recognised(call, repo, reply: str) -> None:
    """A complaint in English is handled as a complaint (product asked or ticket logged), never as an order."""
    sess, _ = call("R059", OPEN + [reply])
    assert lines(sess) == {}
    assert kinds(repo, sess).get("ComplaintTicket") or (sess.pending and sess.pending.kind.startswith("complaint"))


# ----------------------------------------------------------------------- callback times already given
def test_S6_stock_full_with_a_time_books_that_time(call, repo) -> None:
    """"Stock bhara hai, 10 din baad call karna": the callback is booked 10 days out without asking "when?"."""
    sess, rs = call("R059", ["haan ji", "nahi, stock bhara hai, 10 din baad call karna"])
    task = kinds(repo, sess)["CallbackTask"][0]
    assert task["due_at"].startswith("2026-11-30") and sess.outcome == "CALLBACK_SCHEDULED" and rs[-1].end


def test_S6_refusal_with_a_day_at_the_suggestion_keeps_a_draft(call, repo) -> None:
    """"Nahi, kuch nahi chahiye, Monday ko phone karna" after a line: no order; a Monday callback offers it back."""
    sess, _ = call("R059", OPEN + ["Livon 50 ml ke 10", "nahi, kuch nahi chahiye, Monday ko phone karna"])
    task = kinds(repo, sess)["CallbackTask"][0]
    assert repo.orders("R059") == [] and task["due_at"].startswith("2026-11-23")
    assert task["reason"] == "confirm_later" and task["resume_call_id"] == sess.call_id


# ------------------------------------------------------------------------------- cancel and loops
def test_FR10_whole_order_cancel_after_two_lines_places_nothing(call, repo) -> None:
    """"Poora order cancel karo" with two lines in the cart cancels the draft; later yeses never place it."""
    sess, _ = call("R059", OPEN + ["Livon 50 ml ke 10", "Parachute coconut oil 200 ml ke 5",
                                   "poora order cancel karo", "haan", "haan", "haan"])
    assert repo.orders("R059") == [] and sess.outcome != "ORDER_PLACED"
    assert kinds(repo, sess)["OrderDraft"][0]["status"] == "CANCELLED"


def test_E60_bare_yes_after_what_to_change_goes_back_to_the_read_back(call) -> None:
    """At the read-back "nahi", then "haan" twice: asks what to change (reworded), then reads back again."""
    sess, rs = call("R059", TO_READBACK + ["nahi", "haan", "haan"])
    asked = ("क्या बदलना है?", "क्या ठीक करूँ?")  # the second ask is a varied wording, never the same line twice
    assert rs[-2].text.endswith(asked[1]) and rs[-1].phase == "READ_BACK"
    assert len([r for r in rs if r.text.endswith(asked)]) == 2


# ----------------------------------------------------------------- short English answers switch at once
@pytest.mark.parametrize("reply", ["I want 5 Parachute hair cream", "Send ten Livon serum fifty ml",
                                   "Wait, change Livon to fifteen"])
def test_S1_short_plain_english_turn_switches_to_english(call, reply: str) -> None:
    """A short turn with no Hindi word that is plainly English moves the call to English at once."""
    _, rs = call("R059", OPEN + ["Livon 50 ml ke 10", reply])
    assert rs[-1].language == "en-IN"


# ----------------------------------------------------------------------- questions the agent can place
@pytest.mark.parametrize("reply,reason", [("kal tak aa jayega?", "unanswerable_query"),
                                          ("payment kaise karna hai?", None)])
def test_E22_delivery_and_payment_questions_are_answered_not_misheard(call, repo, reply: str,
                                                                     reason: str | None) -> None:
    """Delivery and payment questions get the hand-off answer, never "voice not clear"; nothing is promised (I7)."""
    sess, rs = call("R059", OPEN + ["Livon 50 ml ke 10", "Parachute hair cream ke 5", reply])
    assert "ask_repeat" not in rs[-1].moves and "आवाज़ साफ़ नहीं" not in rs[-1].text
    if reason:
        assert any(e["reason"] == reason for e in kinds(repo, sess).get("Escalation", []))


# ------------------------------------------------------------ a bare number while a suggestion is open
def test_S4_bare_number_at_the_suggestion_asks_which_line(call, repo) -> None:
    """"Livon 10" -> suggestion -> "15": one two-option question; "Livon" then sets the Livon line to 15.

    REQ: S4, CS04; D10 (ask when a number could belong to two lines).
    """
    sess, rs = call("R059", OPEN + ["Livon 50 ml ke 10", "15"])
    assert sess.pending.kind == "choose_sku" and "15" in rs[-1].text and lines(sess) == {"P013": 10}
    sess, rs = call("R059", OPEN + ["Livon 50 ml ke 10", "15", "Livon", "bas", "haan"])
    assert {ln["sku_id"]: ln["quantity_units"] for ln in repo.orders("R059")[0]["lines"]} == {"P013": 15}


def test_I5_counter_quantity_to_a_suggestion_is_sanity_checked(call) -> None:
    """A retailer's number for a suggested product gets the same sanity check as any number they state.

    15 Saffola Active (usually 1) is re-confirmed before it counts.

    REQ: I5; D19.
    """
    sess, rs = call("R059", OPEN + ["Livon 50 ml ke 10", "15", "Saffola wala"])
    assert sess.pending.kind == "sanity" and "15" in rs[-1].text
    assert sess.cart.lines["P008"].state == "PENDING"


def test_S1_open_offer_is_asked_again_in_the_new_language(call) -> None:
    """After "Please continue in English" the open offer is repeated with English units ("11 pieces")."""
    _, rs = call("R059", OPEN + ["Please continue in English"])
    assert rs[-1].language == "en-IN" and "pieces" in rs[-1].text and "पीस" not in rs[-1].text


# ------------------------------------------------------------------- everyday replies that once got "voice not clear"
@pytest.mark.parametrize("reply", ["bhej do", "likh lo", "baaki kal", "baaki baad mein"])
def test_E27_send_it_or_rest_later_at_anything_else_goes_to_the_read_back(call, reply: str) -> None:
    """"Bhej do" / "likh lo" / "baaki kal" to "aur kuch?" finish the list: the next line is the read-back.

    REQ: FR-10, E-27; D23 (an everyday reply is never "voice not clear").
    """
    sess, rs = call("R059", OPEN + ["Livon 50 ml ke 10", "Parachute hair cream 100 g 5", reply])
    assert sess.pending.kind == "readback" and "ask_repeat" not in rs[-1].moves
    assert lines(sess) == {"P013": 10, "P016": 5}


@pytest.mark.parametrize("reply", ["likh lo", "theek hai likh lo", "note kar lo"])
def test_CS17_write_it_down_at_the_read_back_confirms(call, repo, reply: str) -> None:
    """"Likh lo" (write it down) at the read-back is a clear instruction to place the order. REQ: FR-10, I6."""
    sess, _ = call("R059", TO_READBACK + [reply])
    assert sess.outcome == "ORDER_PLACED" and repo.orders("R059")[0]["lines"][0]["quantity_units"] == 10


def test_CS17_write_it_down_with_a_time_word_never_confirms(call, repo) -> None:
    """"Likh lo, kal bhejna" carries a time word: re-asked, no order (the strict read-back gate still applies)."""
    sess, _ = call("R059", TO_READBACK + ["likh lo, kal bataunga"])
    assert repo.orders("R059") == [] and sess.outcome != "ORDER_PLACED"


@pytest.mark.parametrize("reply", ["Livon do", "Livon chahiye", "Livon de do"])
def test_FR05_offered_product_named_with_a_request_word_accepts_the_offer(call, reply: str) -> None:
    """"Livon do" to "Livon Serum 50 ml ke 11 bhej doon?" is a yes to the offer as made (11 pieces).

    REQ: FR-05, FR-07; D10.
    """
    sess, rs = call("R059", OPEN + [reply])
    assert lines(sess) == {"P013": 11} and "ask_repeat" not in rs[-1].moves


@pytest.mark.parametrize("reply", ["kya fayda?", "isme kitna munafa hai?", "what's the benefit?"])
def test_FR07_benefit_question_at_a_suggestion_gets_the_margin(call, reply: str) -> None:
    """"Kya fayda?" to the suggestion is answered with MRP, rate and margin from the product master, then re-asked.

    REQ: FR-07, I7 (never an invented scheme or discount).
    """
    sess, rs = call("R059", OPEN + ["Livon 50 ml ke 10", reply])
    assert "answer_question" in rs[-1].moves and "39" in rs[-1].text and sess.pending.kind == "offer"
    assert "P008" not in sess.cart.lines


def test_FR07_no_benefit_is_a_decline_not_a_question(call) -> None:
    """"Koi fayda nahi" (no point) declines the suggestion; it is never answered with the margin (no re-pitch)."""
    sess, rs = call("R059", OPEN + ["Livon 50 ml ke 10", "koi fayda nahi"])
    assert "P008" not in sess.cart.lines and sess.pending.kind == "readback" and "39" not in rs[-1].text


def test_FR04_stock_question_without_a_product_is_answered_for_the_product_in_focus(call) -> None:
    """"Kitna bacha hai stock mein?" after two lines: the last product's availability, never a unit count (I2)."""
    sess, rs = call("R059", OPEN + ["Livon 50 ml ke 10", "Parachute hair cream 100 g 5", "kitna bacha hai stock mein?"])
    assert "Parachute Hair Cream 100 g" in rs[-1].text and "answer_question" in rs[-1].moves
    assert sess.pending.kind == "quantity"


@pytest.mark.parametrize("reply", ["kya chahiye aapko", "kya kaam hai?", "aap kis liye call kar rahe ho?"])
def test_E02_why_are_you_calling_at_the_purpose_question_is_answered(call, reply: str) -> None:
    """"Kya chahiye aapko?" gets who is calling and why, then the purpose line again without a second "thank you"."""
    _, rs = call("R059", ["haan ji", reply])
    assert "answer_question" in rs[-1].moves and "Marico" in rs[-1].text and "धन्यवाद" not in rs[-1].text


def test_CS15_why_are_you_calling_before_identity_discloses_no_history(call) -> None:
    """Asked before the identity answer, the why-answer names Marico and the identity question, never history."""
    _, rs = call("R059", ["kya kaam hai?"])
    assert "Marico" in rs[-1].text and "Livon" not in rs[-1].text and "पिछली बार" not in rs[-1].text


@pytest.mark.parametrize("reply", ["dobara bolo", "phir se bata do", "repeat karo", "samjha nahi"])
def test_E53_retailer_asks_to_repeat_the_read_back(call, repo, reply: str) -> None:
    """"Dobara bolo" at the read-back repeats the whole order; it is not logged as an unclear turn, places nothing."""
    sess, rs = call("R059", TO_READBACK + [reply])
    assert "Livon Serum 50 ml" in rs[-1].text and "Total" in rs[-1].text and "ask_repeat" not in rs[-1].moves
    assert sess.pending.kind == "readback" and repo.orders("R059") == []


# ------------------------------------------------------------------------ "one more thing" reopens the list
@pytest.mark.parametrize("reply", ["kuch aur", "aur kuch add karo", "ek aur cheez", "aur add karna hai",
                                   "one more thing", "kuch aur bhi chahiye"])
def test_E57_add_more_at_the_read_back_reopens_the_list_and_places_nothing(call, repo, reply: str) -> None:
    """"Aur kuch add karo" at the read-back asks what to add; it is never the yes that places the order.

    "Add karo" contains a request verb, which once confirmed the order and ended the call. REQ: FR-09, FR-10, I6.
    """
    sess, rs = call("R059", TO_READBACK + [reply])
    assert sess.pending.kind == "order" and repo.orders("R059") == [] and sess.outcome != "ORDER_PLACED"
    assert "ask_repeat" not in rs[-1].moves


def test_E57_item_added_after_reopening_is_in_the_new_read_back(call, repo) -> None:
    """Reopen, add a line, "bas", "haan": the confirmed order has both lines (a new read-back version)."""
    sess, _ = call("R059", TO_READBACK + ["aur kuch add karo", "Parachute hair cream ke 5", "bas", "haan"])
    got = {ln["sku_id"]: ln["quantity_units"] for ln in repo.orders("R059")[0]["lines"]}
    assert sess.outcome == "ORDER_PLACED" and got == {"P013": 10, "P016": 5}


@pytest.mark.parametrize("reply", ["kuch aur", "aur add karo"])
def test_E27_add_more_at_anything_else_asks_what_to_add(call, reply: str) -> None:
    """"Kuch aur" / "aur add karo" to "aur kuch?" asks what to add (not the read-back: "karo" is not "send it")."""
    sess, _ = call("R059", OPEN + ["Livon 50 ml ke 10", "Parachute hair cream 100 g 5", reply])
    assert sess.pending.kind == "order" and lines(sess) == {"P013": 10, "P016": 5}


def test_FR07_add_more_at_a_suggestion_leaves_the_suggestion_out(call) -> None:
    """"Aur kuch add karna hai" at the suggestion goes to the retailer's own list; the suggestion is not added."""
    sess, _ = call("R059", OPEN + ["Livon 50 ml ke 10", "aur kuch add karna hai"])
    assert sess.pending.kind == "order" and "P008" not in sess.cart.lines


@pytest.mark.parametrize("reply", ["aur kuch nahi", "nothing else"])
def test_CS17_nothing_else_at_the_read_back_asks_yes_or_no_again(call, repo, reply: str) -> None:
    """"Aur kuch nahi" at the read-back is not the explicit yes and not a change: "confirm, yes or no?" again."""
    sess, rs = call("R059", TO_READBACK + [reply])
    assert sess.pending.kind == "readback" and repo.orders("R059") == [] and "Total" in rs[-1].text
    sess, _ = call("R059", TO_READBACK + [reply, "haan"])
    assert sess.outcome == "ORDER_PLACED"
