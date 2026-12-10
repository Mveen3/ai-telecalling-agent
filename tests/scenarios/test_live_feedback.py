"""Scenario tests from a live Hindi test call: every behaviour that went wrong on the call, plus its general form.

Each test plays retailer R004 (Anand Traders, Indore; the purpose SKU is Livon Serum 50 ml, suggested 23 pieces) or
another dataset retailer through the rules-only engine (``llm=None``). Where the LLM decides (an ambiguous opt-out),
a scripted fake LLM supplies the structured understanding, so no test calls a provider.

Decision: one file for the live-call regressions, over spreading them across the edge-case files, so the call that
found them can be replayed and reviewed in one place.
"""

from __future__ import annotations

import json
from datetime import datetime
from types import SimpleNamespace

from telecaller.config import Settings
from telecaller.data.repository import SQLiteRepository
from telecaller.dialogue.brief import BriefService
from telecaller.dialogue.engine import DialogueEngine
from telecaller.dialogue.prompts import system_prompt
from telecaller.dialogue.snapshot import call_snapshot
from telecaller.domain.planner import override_flags, precall_check
from telecaller.providers.llm import LLMResult, ScriptedLLM

from .conftest import Runner, kinds

OPEN = ["haan ji", "haan boliye"]  # identity yes, then yes to "two minutes?": the agent offers Livon 23
TO_CROSS_SELL = OPEN + ["haan bhej do"]  # Livon 23 in the order; the agent then suggests Nihar 500 ml x 6
DNC_NOT_NOW = "ए सुनो सुनो अभी मत call करो सुनो सुनो अभी रहने दो मैं तुम मुझे रात कल दिन में call करना 2 बजे।"


def cart(sess) -> dict[str, int]:
    """The accepted order lines of a call as ``sku -> quantity`` (a PENDING line awaiting re-confirmation is left out).

    Args:
        sess: The call.

    Returns:
        The cart.
    """
    return {k: v.quantity for k, v in sess.cart.lines.items() if v.state == "OK"}


# ---------------------------------------------------------------------------------------------------------------------
# 1. "Not now" is a callback, never do-not-call
# ---------------------------------------------------------------------------------------------------------------------


def test_C1_not_now_with_a_time_books_a_callback_not_do_not_call(call: Runner, repo: SQLiteRepository) -> None:
    """"abhi mat call karo ... kal din mein 2 baje call karna" books tomorrow 14:00 and never touches the DNC list."""
    sess, rs = call("R004", ["haan ji", DNC_NOT_NOW])
    assert sess.outcome == "CALLBACK_SCHEDULED" and rs[-1].end
    assert "2 बजे" in rs[-1].text
    assert not repo.is_do_not_call("R004")
    task = kinds(repo, sess)["CallbackTask"][0]
    assert task["due_at"].endswith("14:00:00")


def test_C1_ambiguous_opt_out_without_llm_asks_two_options(call: Runner, repo: SQLiteRepository) -> None:
    """"call mat karo" alone is ambiguous: without an LLM the agent asks "never, or another time?"."""
    sess, rs = call("R004", ["haan ji", "call mat karo"])
    assert not rs[-1].end and sess.pending.kind == "dnc_confirm"
    assert "किसी और समय" in rs[-1].text
    assert not repo.is_do_not_call("R004")


def test_C1_two_option_answer_later_books_a_callback(call: Runner, repo: SQLiteRepository) -> None:
    """Answering the two-option question with a time books a callback, not an opt-out."""
    sess, rs = call("R004", ["haan ji", "call mat karo", "kal shaam 5 baje karna"])
    assert sess.outcome == "CALLBACK_SCHEDULED"
    assert not repo.is_do_not_call("R004")


def test_C1_permanent_opt_out_is_recorded_at_once(call: Runner, repo: SQLiteRepository) -> None:
    """"aaj se call mat karna" is unambiguous: recorded straight away."""
    sess, rs = call("R004", ["haan ji", "aaj se call mat karna"])
    assert sess.outcome == "DNC" and repo.is_do_not_call("R004")


def _engine_with_llm(repo: SQLiteRepository, settings: Settings, payload: dict) -> tuple[DialogueEngine, ScriptedLLM]:
    """An engine whose LLM returns one structured understanding answer.

    Args:
        repo: Repository.
        settings: Settings.
        payload: The JSON the fake model returns.

    Returns:
        The engine and its fake LLM.
    """
    llm = ScriptedLLM(results=[LLMResult(text=json.dumps(payload))])
    return DialogueEngine(repo, settings, llm=llm), llm


def test_C1_llm_adjudicates_an_ambiguous_opt_out_as_do_not_call(repo: SQLiteRepository, settings: Settings) -> None:
    """With an LLM, a confident "do_not_call" understanding records the opt-out without a question."""
    engine, llm = _engine_with_llm(repo, settings, {"acts": [{"type": "do_not_call"}], "confidence": 0.9})
    sess, _ = engine.start("R004", channel="text_sim")
    engine.handle(sess, "haan ji")
    rep = engine.handle(sess, "call mat karo")
    assert rep.end and sess.outcome == "DNC" and repo.is_do_not_call("R004")
    assert llm.calls and llm.calls[0]["tools"] == []


def test_C1_llm_adjudicates_an_ambiguous_opt_out_as_callback(repo: SQLiteRepository, settings: Settings) -> None:
    """A confident "callback" understanding goes to the callback flow, never the DNC list."""
    engine, _ = _engine_with_llm(repo, settings, {"acts": [{"type": "callback"}], "confidence": 0.9})
    sess, _ = engine.start("R004", channel="text_sim")
    engine.handle(sess, "haan ji")
    engine.handle(sess, "call mat karo")
    assert not repo.is_do_not_call("R004")
    assert sess.pending is not None and sess.pending.kind.startswith("callback")


def test_C1_low_confidence_adjudication_falls_back_to_the_question(repo: SQLiteRepository,
                                                                    settings: Settings) -> None:
    """Below ``llm.adjudication_min_confidence`` the model's answer is ignored and the two-option question is asked."""
    engine, _ = _engine_with_llm(repo, settings, {"acts": [{"type": "do_not_call"}], "confidence": 0.3})
    sess, _ = engine.start("R004", channel="text_sim")
    engine.handle(sess, "haan ji")
    engine.handle(sess, "call mat karo")
    assert sess.pending.kind == "dnc_confirm" and not repo.is_do_not_call("R004")


# ---------------------------------------------------------------------------------------------------------------------
# 2. Callbacks at the hour the retailer asks for
# ---------------------------------------------------------------------------------------------------------------------


def test_C2_callback_at_5am_is_kept_with_an_audit_flag(call: Runner, repo: SQLiteRepository) -> None:
    """"subah 5 baje call karna" keeps 05:00 (the retailer chose it) and flags it for audit."""
    sess, rs = call("R004", OPEN + ["5:00 बजे सुबह में call करना"])
    assert "सुबह 5 बजे" in rs[-1].text and sess.outcome == "CALLBACK_SCHEDULED"
    task = kinds(repo, sess)["CallbackTask"][0]
    assert task["due_at"].endswith("05:00:00")
    assert task["audit_flags"] == ["requested_outside_calling_hours"]


def test_C2_precall_allows_a_requested_callback_outside_hours(repo: SQLiteRepository, settings: Settings) -> None:
    """A due callback the retailer asked for lifts the calling-hours block, with an audit flag."""
    now = datetime(2026, 11, 21, 5, 10)
    repo.add_record("CallbackTask", {"retailer_id": "R004", "due_at": "2026-11-21T05:00:00", "reason": "busy",
                                     "owner": "agent", "status": "OPEN"}, retailer_id="R004")
    check = precall_check(repo, settings, "R004", now)
    assert check["allowed"] and check["audit_flags"] == ["requested_callback_outside_hours"]
    assert "requested_callback_outside_hours" in override_flags(check)


def test_C2_precall_still_blocks_outside_hours_without_a_request(repo: SQLiteRepository, settings: Settings) -> None:
    """With no requested callback, 05:10 stays blocked; an automatic retry does not lift the block either."""
    now = datetime(2026, 11, 21, 5, 10)
    assert not precall_check(repo, settings, "R004", now)["allowed"]
    repo.add_record("CallbackTask", {"retailer_id": "R004", "due_at": "2026-11-21T05:00:00",
                                     "reason": "call_dropped", "owner": "agent", "status": "OPEN"},
                    retailer_id="R004")
    assert not precall_check(repo, settings, "R004", now)["allowed"]


# ---------------------------------------------------------------------------------------------------------------------
# 3. Numbers while an offer is open
# ---------------------------------------------------------------------------------------------------------------------


def test_S4_replacement_number_corrects_the_open_offer(call: Runner) -> None:
    """"6 mat bhejo, 3 bhejo" at the Nihar x6 suggestion adds Nihar 3; Livon stays 23."""
    sess, rs = call("R004", TO_CROSS_SELL + ["Nahi mat bhejo, 6 mat bhejo, 3 bhejo."])
    assert cart(sess) == {"P013": 23, "P018": 3}


def test_S4_kept_line_and_replacement_in_one_sentence(call: Runner) -> None:
    """The live sentence: "Livon serum 23 theek hai, ... 6 ke jagah 3 bhej do" keeps Livon 23, sets Nihar 3."""
    line = ("नहीं नहीं Livon serum 23 ठीक है but एक छोटा suggestion जो तुमने दिया उसमें मैं कह रहा हूँ "
            "6 के जगह 3 भेज दो।")
    sess, rs = call("R004", TO_CROSS_SELL + [line])
    assert cart(sess) == {"P013": 23, "P018": 3}


def test_S4_keep_only_reply_keeps_the_line_and_repeats_the_offer(call: Runner) -> None:
    """"Livon 23 theek hai" confirms the Livon line and re-asks the suggestion; nothing is added."""
    sess, rs = call("R004", TO_CROSS_SELL + ["Livon 23 theek hai"])
    assert cart(sess) == {"P013": 23}
    assert "23 ही रहेंगे" in rs[-1].text and sess.pending.kind == "offer"


# ---------------------------------------------------------------------------------------------------------------------
# 4. Questions never change the cart; "why" is answered from the recommender
# ---------------------------------------------------------------------------------------------------------------------


def test_FR07_why_this_quantity_explains_and_leaves_the_cart(call: Runner) -> None:
    """"23 hi kyon?" explains last 18, 38 days, horizon -> 23, re-asks, and adds nothing."""
    sess, rs = call("R004", OPEN + ["23 hi kyon bhej rahe ho?"])
    assert cart(sess) == {}
    assert all(n in rs[-1].text for n in ("18", "38", "23"))
    assert sess.pending.kind == "offer"


def test_FR07_why_this_product_gives_the_reason(call: Runner) -> None:
    """"ye kyon?" at the cross-sell gives the recommender's reason and adds nothing."""
    sess, rs = call("R004", TO_CROSS_SELL + ["ye kyon?"])
    assert cart(sess) == {"P013": 23}
    assert "answer_question" in rs[-1].moves


# ---------------------------------------------------------------------------------------------------------------------
# 5. Sanity before the stock cap
# ---------------------------------------------------------------------------------------------------------------------


def test_I5_sanity_check_runs_before_the_stock_cap(call: Runner) -> None:
    """"15000" first gets "did you mean 15?", then the stock limit question, and never the whole stock by itself."""
    sess, rs = call("R004", OPEN + ["23 nahi 15000 bhej do"])
    assert "15000" in rs[-1].text and "15" in rs[-1].text and cart(sess) == {}
    sess, rs = call("R004", OPEN + ["23 nahi 15000 bhej do", "nahi, 15000 hi"])
    assert "49" in rs[-1].text and cart(sess) == {}
    sess, rs = call("R004", OPEN + ["23 nahi 15000 bhej do", "nahi, 15000 hi", "40"])
    assert cart(sess) == {"P013": 40}


# ---------------------------------------------------------------------------------------------------------------------
# 6. Box words
# ---------------------------------------------------------------------------------------------------------------------


def test_CS07_box_after_proposed_pieces_checks_pieces(call: Runner) -> None:
    """"23 box" right after the agent proposed 23 pieces asks "23 pieces, right?" instead of a unit lecture."""
    sess, rs = call("R004", OPEN + ["23 box"])
    assert "23 पीस" in rs[-1].text and cart(sess) == {}
    sess, rs = call("R004", OPEN + ["23 box", "haan"])
    assert cart(sess) == {"P013": 23}


def test_CS07_repeated_box_wording_is_varied(call: Runner) -> None:
    """A second box answer gets a different explanation from the first."""
    sess, rs = call("R004", OPEN + ["Livon serum 50 ml ke 2 box", "2 box hi"])
    assert rs[-1].text != rs[-2].text and cart(sess) == {}


# ---------------------------------------------------------------------------------------------------------------------
# 7-8. Cancel at the read-back; frustration; no identical repeats
# ---------------------------------------------------------------------------------------------------------------------


def test_E30_cancel_at_read_back_places_no_order(call: Runner, repo: SQLiteRepository) -> None:
    """"kuch nahi, mat karo" at the read-back drops the order: no confirmed order and no OMS record."""
    sess, rs = call("R004", TO_CROSS_SELL + ["nahi", "nahi", "कुछ नहीं, मत करो", "haan"])
    assert not [o for o in kinds(repo, sess).get("Order", []) if o.get("confirmation_status") == "CONFIRMED"]


def test_E60_frustration_apologises_and_restates_the_order(call: Runner) -> None:
    """"tum samajh nahi rahe ho" gets an apology and the current order, not the same prompt again."""
    sess, rs = call("R004", TO_CROSS_SELL + ["तुम समझ नहीं रहे हो दोबारा check करो"])
    assert "माफ़" in rs[-1].text and "Livon" in rs[-1].text
    assert rs[-1].text != rs[-2].text


def test_E54_prompts_never_repeat_identically_twice_in_a_row(call: Runner) -> None:
    """Three unclear turns in a row never get the same line twice in a row."""
    sess, rs = call("R004", OPEN + ["hmm", "hmm"])
    assert rs[-1].text != rs[-2].text


# ---------------------------------------------------------------------------------------------------------------------
# 9-10. Data questions, side remarks, abuse
# ---------------------------------------------------------------------------------------------------------------------


def test_FR04_catalogue_question_lists_products_in_stock(call: Runner) -> None:
    """"kya-kya hai?" lists products in stock at the mapped distributor and asks what to send."""
    sess, rs = call("R004", ["haan ji", "क्या-क्या है?"])
    assert "Livon" in rs[-1].text and "answer_question" in rs[-1].moves


def test_FR04_food_question_lists_only_food(call: Runner) -> None:
    """"kuch khane wala item?" lists edible oil and foods only."""
    sess, rs = call("R004", ["haan ji", "क्या-क्या है?", "कुछ खाने वाला item?"])
    assert "Saffola" in rs[-1].text and "Livon" not in rs[-1].text


def test_CS15_last_orders_only_after_identity(call: Runner) -> None:
    """Last orders are told after identity; asked before identity, no history is spoken."""
    sess, rs = call("R004", ["haan ji", "मैंने पिछली बार क्या order किया था?"])
    assert "Livon" in rs[-1].text
    sess, rs = call("R004", ["मैंने पिछली बार क्या order किया था?"])
    assert "18" not in rs[-1].text and sess.phase == "OPENING"


def test_E57_personal_remark_is_acknowledged_then_the_question_returns(call: Runner) -> None:
    """"aaj tabiyat theek nahi" gets a kind word and the open question, never "voice not clear"."""
    sess, rs = call("R004", ["haan ji", "आज तबीयत ठीक नहीं है"])
    assert "आवाज़" not in rs[-1].text and not rs[-1].end


def test_E50_off_topic_question_is_declined_politely(call: Runner) -> None:
    """"cricket score kya hai?" is declined and the call goes on."""
    sess, rs = call("R004", ["haan ji", "cricket score kya hai?"])
    assert not rs[-1].end and "आवाज़" not in rs[-1].text


def test_C6_not_today_then_catalogue_books_no_callback(call: Runner, repo: SQLiteRepository) -> None:
    """"aaj rehne do", then "kya-kya hai?": the catalogue is answered and no callback is booked unasked."""
    sess, rs = call("R004", ["haan ji", "aaj rehne do", "क्या-क्या है?"])
    assert "Livon" in rs[-1].text
    assert "CallbackTask" not in kinds(repo, sess)


def test_E39_abuse_apologises_first_then_closes_on_a_repeat(call: Runner) -> None:
    """The first insult gets an apology and an offer of a person; a second ends the call."""
    sess, rs = call("R004", ["haan ji", "bakwas band kar bewakoof"])
    assert not rs[-1].end and "माफ़" in rs[-1].text
    sess, rs = call("R004", ["haan ji", "bakwas band kar bewakoof", "bewakoof"])
    assert rs[-1].end and sess.outcome == "ESCALATED"


# ---------------------------------------------------------------------------------------------------------------------
# 11. The text_msg channel
# ---------------------------------------------------------------------------------------------------------------------


def test_FR02_text_message_opening_has_purpose_quantity_and_stop(call: Runner) -> None:
    """The first text message greets, offers the due SKU with a quantity, says STOP, and never mentions recording."""
    sess, rs = call("R004", [], channel="text_msg")
    text = rs[0].text
    assert "Livon" in text and "23" in text and "STOP" in text and "record" not in text


def test_C1_stop_on_text_message_is_an_opt_out(call: Runner, repo: SQLiteRepository) -> None:
    """A bare "STOP" on the text channel records the opt-out."""
    sess, rs = call("R004", ["STOP"], channel="text_msg")
    assert sess.outcome == "DNC" and repo.is_do_not_call("R004")


def test_FR02_text_message_has_no_silence_and_no_voice_words(call: Runner, repo: SQLiteRepository,
                                                              settings: Settings) -> None:
    """Silence produces no message, and an unclear reply never blames the voice or the line."""
    engine = DialogueEngine(repo, settings, llm=None)
    sess, _ = engine.start("R004", channel="text_msg")
    assert engine.handle_silence(sess).text == ""
    rep = engine.handle(sess, "xyzzy qwerty")
    assert "आवाज़" not in rep.text and "line" not in rep.text.lower()


def test_FR02_text_thread_started_by_the_retailer(repo: SQLiteRepository, settings: Settings) -> None:
    """``opening=False``: no first message; the retailer's own message is handled normally."""
    engine = DialogueEngine(repo, settings, llm=None)
    sess, first = engine.start("R004", channel="text_msg", opening=False)
    assert first.text == ""
    rep = engine.handle(sess, "Livon serum 50 ml ke 10 bhej do")
    assert {k: v.quantity for k, v in sess.cart.lines.items()} == {"P013": 10} and rep.text


def test_DL_order_schema_lists_the_text_channel() -> None:
    """The published order schema accepts ``text_msg`` as a channel."""
    from telecaller.config import ROOT
    schema = (ROOT / "docs" / "order.schema.json").read_text(encoding="utf-8")
    assert "text_msg" in schema


# ---------------------------------------------------------------------------------------------------------------------
# 12-14. LLM context pack and the pre-call brief
# ---------------------------------------------------------------------------------------------------------------------


def test_FR04_system_prompt_carries_the_context_pack(repo: SQLiteRepository, settings: Settings) -> None:
    """After identity the LLM's system prompt holds the facts pack (history, due SKUs, catalogue)."""
    engine = DialogueEngine(repo, settings, llm=ScriptedLLM())
    sess, _ = engine.start("R004", channel="text_sim")
    engine.handle(sess, "haan ji")
    prompt = system_prompt(engine, sess)
    assert "Facts (JSON)" in prompt and "P013" in prompt


class _FakeBriefClient:
    """A brief model stand-in returning a fixed, grounded brief."""

    def generate_json(self, system: str, prompt: str, response_schema: dict | None = None) -> SimpleNamespace:
        """Return the brief JSON.

        Args:
            system: System prompt (unused).
            prompt: Facts prompt (unused).
            response_schema: Schema (unused).

        Returns:
            An object with ``data`` and ``latency_s``.
        """
        return SimpleNamespace(data={"headline": "Livon is due", "lead_sku_id": "P013",
                                     "lead_reason": "Due and in stock.", "talking_points": [],
                                     "objections": [], "avoid": []}, latency_s=0.1)


def test_FR07_pre_call_brief_reaches_the_prompt_and_the_console(repo: SQLiteRepository, settings: Settings) -> None:
    """A ready brief is added to the live system prompt and shown in the console snapshot with its lead product."""
    briefs = BriefService(client_factory=lambda m: _FakeBriefClient(), model="fake")
    engine = DialogueEngine(repo, settings, llm=ScriptedLLM(), brief_service=briefs)
    sess, _ = engine.start("R004", channel="text_sim")
    assert briefs.wait("R004") is not None
    engine.handle(sess, "haan ji")
    assert "Pre-call brief" in system_prompt(engine, sess)
    snap = call_snapshot(repo, sess, engine=engine)
    assert snap["brief"]["lead_sku_id"] == "P013" and snap["brief"]["lead_name"]


# ---------------------------------------------------------------------------------------------------------------------
# Replayed live calls (R002, R007): not-now at a quantity question, personal remarks, "X nahi Y", history answers
# ---------------------------------------------------------------------------------------------------------------------

R002_TO_BOX = ["Haan, main bol raha hoon, aage bolo.", "Haan, theek hai.",
               "ठीक है, भेज दो। नहीं, 5 में भेज दो, 3 boxes भेज दो।", "3 box भेज दो ना।"]
R007_TO_OFFER = ["हां संचिता बोलो।", "हाँ बोलो।"]  # the agent then offers Saffola Peanut Butter 340 g x 5
WIFE = "मैं कह रहा हूँ मेरी wife से कल लड़ाई हो गया मेरी।"


def test_C1_not_now_at_a_quantity_question_asks_when(call: Runner, repo: SQLiteRepository) -> None:
    """"Abhi mat, main baad mein baat karunga" during the box question asks when to call, then books 05:00."""
    sess, rs = call("R002", R002_TO_BOX + ["एक काम करो अभी मत, मैं बाद में बात करूँगा।"])
    assert "कब call करूँ" in rs[-1].text and "आज क्या भेजना है" not in rs[-1].text
    sess, rs = call("R002", R002_TO_BOX + ["एक काम करो अभी मत, मैं बाद में बात करूँगा।", "5:00 बजे सुबह में call करना।"])
    assert sess.outcome == "CALLBACK_SCHEDULED" and not repo.is_do_not_call("R002")


def test_E57_family_remark_gets_a_kind_word_and_the_offer_again(call: Runner) -> None:
    """"Wife se ladai ho gaya" is personal (not "ho gaya" = done): a kind word, then the open offer again."""
    sess, rs = call("R007", R007_TO_OFFER + [WIFE])
    assert "आज क्या भेजना है" not in rs[-1].text and "Peanut Butter" in rs[-1].text
    assert sess.pending is not None and sess.pending.kind == "offer"


def test_S4_x_nahi_y_is_always_a_quantity_correction(call: Runner) -> None:
    """"5 nahi 15000 bhej do" after a personal remark gets the sanity question, never a refusal."""
    sess, rs = call("R007", R007_TO_OFFER + [WIFE, "5 nahi 15000 bhej do."])
    assert rs[-1].text.startswith("15000?") and "15" in rs[-1].text
    assert sess.pending.kind == "sanity"


def test_S4_x_nahi_y_after_the_offer_was_declined_still_corrects(call: Runner) -> None:
    """With no open offer, "5 nahi 3 bhej do" sets the product last proposed at 5 to 3."""
    sess, rs = call("R007", R007_TO_OFFER + ["nahi", "5 nahi 3 bhej do"])
    assert cart(sess) == {"P016": 3} or 3 in cart(sess).values()


def test_CS15_last_orders_answer_ends_with_a_short_question(call: Runner) -> None:
    """After the catalogue list, the history answer ends with "any of these again?", not the list a second time."""
    sess, rs = call("R007", R007_TO_OFFER + ["कुछ खाने वाला क्या-क्या item है?", "मैंने पिछली बार क्या order किया था?"])
    assert rs[-1].text.endswith("इनमें से कुछ फिर से भेजूँ?") and "stock में हैं" not in rs[-1].text


def test_E39_insult_at_the_company_is_abuse_not_a_complaint(call: Runner) -> None:
    """"Tum log bekaar ho, bakwas service" gets the apology and an offer of a person, not a product question."""
    sess, rs = call("R059", ["haan ji", "haan boliye", "तुम लोग बेकार हो, bakwas service"])
    assert "माफ़" in rs[-1].text and "handle_complaint" not in rs[-1].moves


def test_E19_brand_wide_question_keeps_the_offer_and_quotes_no_price(call: Runner) -> None:
    """"Parachute naya kya la rahe hain?" gets the hand-off and the open offer again, with no guessed pack price."""
    sess, rs = call("R059", ["haan ji", "haan boliye", "Parachute wale log naya kya la rahe hain is saal?"])
    assert "MRP" not in rs[-1].text and "Livon" in rs[-1].text and sess.pending.kind == "offer"


def test_FR04_quantity_question_answers_a_price_question(call: Runner) -> None:
    """A price question while a quantity is asked gets the rate, MRP and margin, then the question again."""
    sess, rs = call("R059", ["haan ji", "haan boliye", "aaj dukaan mein customer bahut kam aa rahe hain",
                             "Livon ka rate badh gaya kya is mahine?"])
    assert "MRP" in rs[-1].text and rs[-1].text.endswith("कितने भेजूँ?")


def test_S4_bare_correction_changes_the_line_just_captured_when_two_lines_tie(call: Runner) -> None:
    """Two lines hold 10; "10 nahi, 15 kar do" right after Livon was captured changes Livon, not the older line.

    REQ: S4, I10 (the latest value wins on the line the retailer is talking about).
    """
    sess, rs = call("R059", ["haan ji", "haan boliye", "Parachute 500 ml ke 10 bhej do", "haan, 200 ml wala", "das",
                             "Livon serum 50 ml ke 10", "10 nahi, 15 kar do"])
    qty = {k: ln.quantity for k, ln in sess.cart.lines.items()}
    assert qty == {"P002": 10, "P013": 15}
    assert "Livon Serum 50 ml" in rs[-1].text and "15" in rs[-1].text
