"""Quantity normaliser: 50+ colloquial expressions in 10 Indian languages and English (milestone M2).

REQ: FC-03, CS07, CS11, S5, E06, E07, E08, E09, E11, E13, I1, I4, I10.
"""

from __future__ import annotations

import pytest

from telecaller.domain.quantity import is_same_as_last_time, is_vague_quantity, parse_quantity

# (utterance, expected value, expected clarification reason or None)
CASES = [
    # English
    ("send ten pieces", 10, None),
    ("make it fifteen", 15, None),
    ("twenty five packets please", 25, None),
    ("Send me twenty pieces of Saffola Oats, five hundred gram.", 20, None),
    ("I need 12", 12, None),
    # Hindi, Latin script
    ("Parachute 500 ml ke 15 pieces bhej do", 15, None),
    ("das bhej do", 10, None),
    ("baarah kar do", 12, None),
    ("chaubees packet", 24, None),
    ("pachaas pieces", 50, None),
    ("do packet Saffola Gold", 2, None),
    ("ek darjan chahiye", 12, None),
    ("aadha darjan", 6, None),
    ("do darjan bhejna", 24, None),
    ("Saffola Gold 1 litre ke 10 packs bhej do", 10, None),
    ("ek minute... haan, Parachute ke 8 piece", 8, None),
    ("shaam 5 baje ke baad, 6 packet", 6, None),
    # Hindi, Devanagari (as STT writes it)
    ("Parachute 500ml के 15 pieces भेज दीजिए।", 15, None),
    ("पाँच पैकेट भेज दो", 5, None),
    ("बीस पीस", 20, None),
    ("सत्रह", 17, None),
    ("एक दर्जन", 12, None),
    ("१२ पीस", 12, None),
    ("Safola Gold 1 L के 10 packs भेज दो।", 10, None),
    # Self-repair: the last value wins (I10, E13)
    ("das... nahi nahi, baarah", 12, None),
    ("Parachute एक litre, दस, नहीं नहीं, बारह कर दो।", 12, None),
    ("ten, sorry, twelve", 12, None),
    ("15 nahi 20", 20, None),
    # Marathi
    ("daha packet", 10, None),
    ("दहा पीस पाठवा", 10, None),
    ("vees", 20, None),
    # Gujarati
    ("પાંચ પેકેટ", 5, None),
    ("das packet moklo", 10, None),
    # Tamil
    ("Parachute 500 ml பத்து pieces வேணும்.", 10, None),
    ("இருபது பாக்கெட்", 20, None),
    ("anju packet venum", 5, None),
    # Telugu
    ("పది ప్యాకెట్లు", 10, None),
    ("aidu pieces kavali", 5, None),
    # Kannada
    ("ಹತ್ತು ಪೀಸ್", 10, None),
    ("eradu packet beku", 2, None),
    # Malayalam
    ("പത്ത് പാക്കറ്റ്", 10, None),
    # Bengali / Assamese
    ("দশ পিস", 10, None),
    ("পাঁচ প্যাকেট", 5, None),
    # Odia
    ("ଦଶ ପ୍ୟାକେଟ୍", 10, None),
    # Clarifications (never guess)
    ("2 box bhej do", None, "MULTI_UNIT"),
    ("Saffola Active के दो box भेज दो।", None, "MULTI_UNIT"),
    ("10 boxes of Parachute", None, "MULTI_UNIT"),
    ("ek peti", None, "MULTI_UNIT"),
    ("do dabba", None, "MULTI_UNIT"),
    ("2 carton", None, "MULTI_UNIT"),
    ("dedh packet", None, "FRACTION"),
    ("dhai pieces", None, "FRACTION"),
    ("Set Wet Gel के साथ pieces भेजना।", None, "HOMOPHONE"),
    ("Saffola Gold 10 litre", None, "MEASURE_ONLY"),
    ("Parachute bhej do", None, "NO_NUMBER"),
    ("haan ji", None, "NO_NUMBER"),
]


@pytest.mark.parametrize(("text", "value", "reason"), CASES)
def test_M2_quantity_expressions(text: str, value: int | None, reason: str | None) -> None:
    """Each colloquial expression parses to the expected count or to the expected clarification."""
    q = parse_quantity(text)
    assert q.value == value, (text, q)
    assert q.reason == reason, (text, q)
    assert q.needs_clarification == (reason is not None)


def test_M2_at_least_50_quantity_expressions() -> None:
    """Milestone M2 acceptance: the table holds 50+ colloquial expressions."""
    assert len(CASES) >= 50


def test_E09_homophone_offers_two_options() -> None:
    """साथ (heard for सात, 7) yields a two-option question, never a value. REQ: E09."""
    q = parse_quantity("Set Wet gel के साथ pieces भेजना")
    assert q.alternatives == (7, 60)


def test_E09_confusable_pair_flagged() -> None:
    """15 and 50 are flagged as confusable, so the gate can ask when the value is also far from history."""
    assert parse_quantity("pandrah").confusable and parse_quantity("pachaas").confusable
    assert not parse_quantity("baarah").confusable


def test_E13_self_repair_flag_and_last_value() -> None:
    """The repair is recorded so the agent can confirm the corrected value implicitly. REQ: E13, I10."""
    q = parse_quantity("das... nahi nahi, baarah")
    assert (q.value, q.self_repair) == (12, True)


def test_I10_set_and_add_are_distinct() -> None:
    """'aur 5' adds; '15 kar do' sets. REQ: I10, E56."""
    assert parse_quantity("aur 5 bhej do").action_hint == "add"
    assert parse_quantity("15 kar do").action_hint == "set"
    assert parse_quantity("Parachute 500 ml ke 15 bhejna").action_hint is None


def test_pack_sizes_are_measures_not_counts() -> None:
    """'500 ml' is a pack size, so '500 ml ke 15' is 15, and the 500 ml is recorded as a measure."""
    q = parse_quantity("Parachute 500 ml ke 15")
    assert q.value == 15 and q.measures[0][1] == "ml" and q.measures[0][0] == 500


def test_E07_darjan_values() -> None:
    """Darjan = 12, aadha darjan = 6. REQ: E07."""
    assert parse_quantity("ek darjan").value == 12
    assert parse_quantity("aadha darjan").value == 6


def test_CS11_vague_quantities_are_detected() -> None:
    """'thoda zyada', 'a few more' are vague: the agent asks for a number. REQ: CS11."""
    assert is_vague_quantity("pichhli baar se thoda zyada bhej do")
    assert is_vague_quantity("send a few more than last time")
    assert not is_vague_quantity("das bhej do")


def test_E11_same_as_last_time_detected() -> None:
    """'pichhli baar jitna' uses the last-order quantity, then states it. REQ: E11."""
    assert is_same_as_last_time("pichhli baar jitna bhej do")
    assert is_same_as_last_time("same as last time")


def test_E34_backchannels_are_not_turns() -> None:
    """While the agent speaks, "haan ji"/"hmm"/"seri" are ignored; "nahi ruko" or real content interrupts."""
    from telecaller.dialogue.understanding import is_backchannel
    assert is_backchannel("haan ji") and is_backchannel("hmm") and is_backchannel("theek hai") and is_backchannel("சரி")
    assert not is_backchannel("nahi ruko") and not is_backchannel("Livon 12 kar do") and not is_backchannel("")
