"""Spoken-number, unit and callback-time variants that retailers really use.

Covers Hindi number words 1-99 in both scripts, Tamil numbers, multipliers ("ek hazaar", "sava sau"), ranges and
alternatives ("das barah", "15 ya 20"), "N kam karo" (reduce by N), idioms that contain "ek"/"one", plural and
oblique box words, spoken pack sizes in Indic scripts, callback-time phrases and "same as last time" phrasings.
REQ: FR-07, CS02, CS07, CS11, S4, S5, S6, E06, E07, E08, E09, E11, E13, E38, D21, I4, I10.
"""

from __future__ import annotations

from datetime import datetime, time

import pytest

from telecaller.domain.callback_time import resolve_callback_time
from telecaller.domain.quantity import NUMBER_WORDS, parse_quantity

# --------------------------------------------------------------------------------------------- number words
HINDI_DEVANAGARI_1_99 = (
    "एक दो तीन चार पाँच छह सात आठ नौ दस ग्यारह बारह तेरह चौदह पंद्रह सोलह सत्रह अठारह उन्नीस बीस इक्कीस बाईस तेईस "
    "चौबीस पच्चीस छब्बीस सत्ताईस अट्ठाईस उनतीस तीस इकतीस बत्तीस तैंतीस चौंतीस पैंतीस छत्तीस सैंतीस अड़तीस उनतालीस "
    "चालीस इकतालीस बयालीस तैंतालीस चवालीस पैंतालीस छियालीस सैंतालीस अड़तालीस उनचास पचास इक्यावन बावन तिरेपन चौवन "
    "पचपन छप्पन सत्तावन अट्ठावन उनसठ साठ इकसठ बासठ तिरसठ चौंसठ पैंसठ छियासठ सड़सठ अड़सठ उनहत्तर सत्तर इकहत्तर "
    "बहत्तर तिहत्तर चौहत्तर पचहत्तर छिहत्तर सतहत्तर अठहत्तर उन्यासी अस्सी इक्यासी बयासी तिरासी चौरासी पचासी छियासी "
    "सत्तासी अट्ठासी नवासी नब्बे इक्यानवे बानवे तिरानवे चौरानवे पचानवे छियानवे सत्तानवे अट्ठानवे निन्यानवे"
).split()

HINDI_ROMAN_1_99 = (
    "ek do teen char paanch chhe saat aath nau das gyarah barah terah chaudah pandrah solah satrah atharah unnis "
    "bees ikkis bais teis chaubis pachis chhabbis sattais atthais untis tees iktees battees taintees chauntees "
    "paintees chhattees saintees adtees untalis chalis iktalis bayalis taintalis chavalis paintalis chhiyalis "
    "saintalis adtalis unchas pachas ikyavan baavan tirepan chauvan pachpan chhappan sattavan atthavan unsath - "
    "iksath baasath tirsath chaunsath painsath chhiyasath sadsath adsath unhattar sattar ikhattar bahattar tihattar "
    "chauhattar pachhattar chhihattar sathattar athhattar unyasi assi ikyasi bayasi tirasi chaurasi pachasi "
    "chhiyasi sattasi atthasi navasi nabbe ikyanve baanve tiranve chauranve pachanve chhiyanve sattanve atthanve "
    "ninyanve"
).split()


@pytest.mark.parametrize(("value", "word"), list(enumerate(HINDI_DEVANAGARI_1_99, start=1)))
def test_FR07_hindi_devanagari_number_words_1_to_99(value: int, word: str) -> None:
    """Every Hindi number word 1-99 in Devanagari parses as an order quantity. REQ: FR-07."""
    q = parse_quantity(f"लिवॉन के {word} भेजना")
    assert q.value == value, (word, q)


@pytest.mark.parametrize(("value", "word"), [(n, w) for n, w in enumerate(HINDI_ROMAN_1_99, start=1) if w != "-"])
def test_FR07_hindi_romanised_number_words_1_to_99(value: int, word: str) -> None:
    """Every Hindi number word 1-99 in its common romanised spelling parses (60 is a homophone, tested apart)."""
    q = parse_quantity(f"Livon ke {word} bhejna")
    assert q.value == value, (word, q)


@pytest.mark.parametrize(("text", "value"), [
    ("Livon ke chaubees", 24), ("Livon ke chobis", 24), ("pachchis packet", 25), ("pachchees packet", 25),
    ("pacchis packet", 25), ("chhabbis bhejo", 26), ("chabbis bhejo", 26), ("iktis bhejo", 31),
    ("battis pieces", 32), ("paintis", 35), ("chhattis", 36), ("chattis", 36), ("chaalis", 40), ("chalees", 40),
    ("chalis", 40), ("iktalis", 41), ("bayalis", 42), ("paintalis", 45), ("pachpan", 55), ("unnees", 19),
    ("अडतीस", 38), ("पांच", 5), ("पैतीस", 35), ("बाइस", 22),
])
def test_FR07_hindi_spelling_variants(text: str, value: int) -> None:
    """Common spelling variants of Hindi numbers (vowel length, doubled consonants, nukta) parse. REQ: FR-07."""
    assert parse_quantity(text).value == value


def test_E09_saath_stays_a_homophone_not_sixty() -> None:
    """"saath"/"sath"/साथ remain the 7-or-60 homophone; only साठ is 60. REQ: E09."""
    for text in ("Livon ke saath", "Livon ke sath", "Livon के साथ"):
        q = parse_quantity(text)
        assert (q.value, q.reason, q.alternatives) == (None, "HOMOPHONE", (7, 60)), text
    assert parse_quantity("Livon के साठ").value == 60


@pytest.mark.parametrize("word", ["tin", "tera", "bara", "chai", "bas", "sat", "no"])
def test_FR07_common_words_are_not_number_words(word: str) -> None:
    """Frequent non-number words never become numbers ("tera" = your, "bara" = big, "chai" = tea). REQ: FR-07."""
    assert word not in NUMBER_WORDS


def test_FR07_padi_as_hindi_verb_is_not_ten() -> None:
    """"5 bottle padi hai" (five bottles are lying there) is 5, not the Telugu 10. REQ: FR-07."""
    assert parse_quantity("Livon ki 5 bottle padi hai").value == 5
    assert parse_quantity("padi packets kavali").value == 10


@pytest.mark.parametrize(("text", "value"), [
    ("பன்னிரண்டு பாக்கெட்", 12), ("பதினாறு வேணும்", 16), ("இருபத்தைந்து பீஸ்", 25), ("முப்பது", 30),
    ("நாற்பது", 40), ("ஐம்பது", 50), ("நூறு", 100), ("பதினொன்று", 11), ("பதிமூணு", 13), ("பதினாலு", 14),
    ("பதினஞ்சு", 15), ("பதினேழு", 17), ("பதினெட்டு", 18), ("பத்தொன்பது", 19), ("இருபத்தொன்று", 21),
    ("இருபத்திரண்டு", 22), ("இருபத்தஞ்சு", 25), ("முப்பத்தாறு", 36), ("நாற்பத்தொன்று", 41), ("நாற்பத்தொன்பது", 49),
    ("அறுபது", 60), ("எழுபது", 70), ("எண்பது", 80), ("தொண்ணூறு", 90), ("இருபத்தி அஞ்சு", 25),
    ("முப்பத்தி ரெண்டு", 32), ("Livon 50 ml பன்னெண்டு", 12),
    ("pannendu packet venum", 12), ("pathinanju venum", 15), ("irupathanju", 25), ("irupathi onnu", 21),
    ("muppathu", 30), ("naarpathu", 40), ("nooru", 100),
])
def test_FR07_tamil_number_words(text: str, value: int) -> None:
    """Tamil numbers to 99 and 100 in Tamil script (formal and spoken) and romanised. REQ: FR-07, FR-03."""
    q = parse_quantity(text)
    assert q.value == value, (text, q)


@pytest.mark.parametrize(("text", "value"), [
    ("Livon 50 ml ek hazaar", 1000), ("ek hazar packet", 1000), ("do hazaar", 2000), ("dedh hazaar", 1500),
    ("एक हज़ार", 1000), ("दो हजार", 2000), ("one thousand", 1000), ("sava sau", 125), ("sawa sau", 125),
    ("paune do sau", 175), ("dhai sau", 250), ("dedh sau", 150), ("saadhe teen sau", 350), ("paanch sau", 500),
    ("twenty-five packets", 25), ("twenty five packets", 25), ("thirty-two", 32), ("half a dozen", 6),
    ("a dozen", 12), ("sawa darjan", 15), ("dedh darjan", 18), ("aadha darjan", 6), ("ek darjan", 12),
    ("1,000 pieces", 1000),
])
def test_E07_E08_multipliers_dozens_and_hyphenated_english(text: str, value: int) -> None:
    """Multipliers, fraction prefixes before a multiplier and dozens give exact whole counts. REQ: E07, E08."""
    q = parse_quantity(text)
    assert (q.value, q.needs_clarification) == (value, False), (text, q)


def test_E08_fraction_before_a_unit_still_clarifies() -> None:
    """"sawa do packet" (2 1/4) and "dedh packet" are not whole pieces: clarify. REQ: E08."""
    assert parse_quantity("sawa do packet").reason == "FRACTION"
    assert parse_quantity("dedh packet").reason == "FRACTION"


def test_CS08_money_after_a_multiplier_is_not_a_count() -> None:
    """"paanch sau rupaye" is money, so no quantity is taken from it. REQ: CS08."""
    assert parse_quantity("paanch sau rupaye ka maal").value is None


# ------------------------------------------------------------------------------------ ranges and alternatives
@pytest.mark.parametrize(("text", "low", "high"), [
    ("Livon 50 ml das barah bhej do", 10, 12), ("Livon 10-12", 10, 12), ("10 - 12 piece", 10, 12),
    ("Livon 10 to 12", 10, 12), ("Livon 15 ya 20", 15, 20), ("15 or 20", 15, 20), ("ten or twelve", 10, 12),
    ("das se barah", 10, 12), ("ek do packet", 1, 2), ("do teen", 2, 3), ("das bees", 10, 20),
    ("15 ya 50", 15, 50), ("10 packet ya 12 packet", 10, 12), ("பத்து பன்னிரண்டு", 10, 12),
])
def test_CS11_ranges_and_alternatives_are_clarified(text: str, low: int, high: int) -> None:
    """A range or two alternatives is never resolved silently: RANGE with (low, high). REQ: CS11, FR-07."""
    q = parse_quantity(text)
    assert (q.value, q.needs_clarification, q.reason, q.alternatives) == (None, True, "RANGE", (low, high)), q


@pytest.mark.parametrize(("text", "value"), [
    ("Livon 50 10", 10), ("Parachute 500 15", 15), ("das nahi barah", 12), ("das barah, nahi pandrah", 15),
    ("15 nahi 20", 20), ("twenty five", 25), ("paanch sau", 500), ("ek darjan", 12), ("ek 10 packet bhej do", 10),
    ("Livon 50 ml ke 10", 10),
])
def test_CS11_single_values_are_not_ranges(text: str, value: int) -> None:
    """A pack size then a count, a self-repair (I10) and one compound number stay single values. REQ: CS11, I10."""
    q = parse_quantity(text)
    assert (q.value, q.reason) == (value, None), q


def test_CS11_range_inside_a_time_phrase_is_not_a_count() -> None:
    """"do teen din mein" is a delivery time (two or three days), not a quantity. REQ: CS11."""
    assert parse_quantity("do teen din mein bhej dena").value is None


# ------------------------------------------------------------------------------------------ reduce by N (S4)
@pytest.mark.parametrize("text", ["5 kam kar do", "5 kam karo", "5 kam kijiye", "Livon 5 kam karna", "5 ghata do",
                                  "5 घटा दो", "पाँच कम कर दो", "reduce by 5", "reduce it by 5", "5 less",
                                  "minus 5", "5 குறைங்க"])
def test_S4_reduce_by_n_is_subtract(text: str) -> None:
    """"N kam karo" reduces the line BY N: value N, action "subtract". REQ: S4, I10."""
    q = parse_quantity(text)
    assert (q.value, q.action_hint) == (5, "subtract"), q


@pytest.mark.parametrize(("text", "action"), [
    ("kam se kam 10", None), ("10 se kam", None), ("aur 5 bhej do", "add"), ("15 kar do", "set"),
    ("Parachute 500 ml ke 15 bhejna", None), ("மொத்தம் 15", "set"), ("இல்லை, 15 ஆக்குங்க", "set"),
    ("இன்னும் 5", "add"),
])
def test_I10_set_add_and_at_least_are_not_subtract(text: str, action: str | None) -> None:
    """"kam se kam" (at least) is not a reduction; existing add/set hints keep working, also in Tamil. REQ: I10."""
    assert parse_quantity(text).action_hint == action


# -------------------------------------------------------------------------------- idioms and the pronoun "one"
@pytest.mark.parametrize("text", ["ek aur cheez", "ek aur chiz", "ek aur चीज़", "एक और चीज", "ek baat batao",
                                  "ek kaam karo", "ek baar", "ek sawal hai", "one thing", "one more thing",
                                  "one sec", "ek saath bhej do", "the big one", "that one"])
def test_FR07_idioms_are_not_quantities(text: str) -> None:
    """"ek baat", "one more thing", "that one" carry no count. REQ: FR-07."""
    assert parse_quantity(text).value is None


@pytest.mark.parametrize(("text", "value"), [
    ("ek aur bhej do", 1), ("5 of the small one", 5), ("ek kaam karo, 10 bhej do", 10), ("one packet", 1),
    ("Livon aur Parachute ek saath 10 bhej do", 10),
])
def test_FR07_counts_next_to_idioms_survive(text: str, value: int) -> None:
    """A real count next to an idiom or the pronoun "one" is still read. REQ: FR-07."""
    assert parse_quantity(text).value == value


# -------------------------------------------------------------------------------------- box and case words (S5)
@pytest.mark.parametrize("text", [
    "लिवॉन 50 ml के दस डिब्बे", "Livon 50 ml ke do dibbe", "Livon 50 ml ki 3 petiyan", "लिवॉन 50 ml के 4 डब्बे",
    "masala oats ki 2 ladi", "masala oats 3 strip", "4 strips", "5 पेटियाँ", "5 पेटियां", "2 cartons", "3 boxes",
    "10 बॉक्स", "5 dibbon", "2 लड़ी", "Livon 10 பெட்டிகள்", "10 அட்டைப்பெட்டி", "2 dabbon", "do crate",
])
def test_S5_E06_box_words_in_any_inflection_need_clarification(text: str) -> None:
    """Plural and oblique box/case words are multi-unit: never taken as pieces. REQ: S5, CS07, E06, I4."""
    q = parse_quantity(text)
    assert (q.value, q.unit_kind, q.reason) == (None, "multi", "MULTI_UNIT"), q


@pytest.mark.parametrize(("text", "value"), [
    ("10 bottles", 10), ("10 packet", 10), ("das pieces", 10), ("5 बोतल", 5), ("பெட்டிக்கடைக்கு 10 அனுப்புங்க", 10),
])
def test_E06_single_unit_words_stay_single(text: str, value: int) -> None:
    """Bottle, packet and piece are single units; "பெட்டிக்கடை" (a small shop) is not a box. REQ: E06, D21."""
    q = parse_quantity(text)
    assert (q.value, q.reason) == (value, None), q
    assert q.unit_kind != "multi"


def test_E06_is_multi_unit_word_helper() -> None:
    """The stem helper is exported for other rules that must recognise box words. REQ: E06, I4."""
    from telecaller.domain.quantity import is_multi_unit_word
    assert is_multi_unit_word("डिब्बे") and is_multi_unit_word("petiyan") and is_multi_unit_word("boxes")
    assert not is_multi_unit_word("packet") and not is_multi_unit_word("bottle") and not is_multi_unit_word("piece")


# -------------------------------------------------------------------------------- pack sizes said in words (D21)
@pytest.mark.parametrize(("text", "size", "unit", "count"), [
    ("पैराशूट पाँच सौ एम एल के पंद्रह", 500, "ml", 15), ("पैराशूट पंद्रह, पांच सौ एमएल वाला", 500, "ml", 15),
    ("Parachute 500 एमएल के 10", 500, "ml", 10), ("पैराशूट 200 मि.ली. के 10", 200, "ml", 10),
    ("पैराशूट 200 मि. ली. के 10", 200, "ml", 10), ("पैराशूट 200 मिलीलीटर के 10", 200, "ml", 10),
    ("सफोला 1 लिटर के 5", 1, "litre", 5), ("oats 500 ग्राम के 4", 500, "g", 4), ("ओट्स 1 केजी के 3", 1, "kg", 3),
    ("பாராசூட் இருநூறு எம் எல் பத்து வேணும்", 200, "ml", 10), ("பாராசூட் 200 மில்லி பத்து", 200, "ml", 10),
    ("சஃபோலா 1 லிட்டர் 5", 1, "litre", 5), ("ஓட்ஸ் 500 கிராம் 4", 500, "g", 4),
    ("পেৰাচুট 200 ml দহটা", 200, "ml", 10),
])
def test_D21_spoken_pack_sizes_are_measures_not_counts(text: str, size: int, unit: str, count: int) -> None:
    """Pack sizes in Indic scripts (incl. the two-word "एम एल") are measures; the count is separate. REQ: D21."""
    q = parse_quantity(text)
    assert q.value == count, q
    assert [(int(v), u) for v, u in q.measures] == [(size, unit)], q


# ------------------------------------------------------------------------------------- callback times (S6, E38)
FRI_1730 = datetime(2026, 11, 20, 17, 30)  # the demo clock: Friday 20 Nov 2026, 17:30
FRI_1230 = datetime(2026, 11, 20, 12, 30)
MON_1000 = datetime(2026, 11, 23, 10, 0)
HOURS = (time(9), time(21))


@pytest.mark.parametrize(("text", "now", "expected"), [
    ("aadhe ghante baad", FRI_1730, datetime(2026, 11, 20, 18, 0)),
    ("आधे घंटे बाद", FRI_1730, datetime(2026, 11, 20, 18, 0)),
    ("half an hour later", FRI_1730, datetime(2026, 11, 20, 18, 0)),
    ("in an hour", FRI_1730, datetime(2026, 11, 20, 18, 30)),
    ("dedh ghante baad", FRI_1730, datetime(2026, 11, 20, 19, 0)),
    ("डेढ़ घंटे बाद", FRI_1730, datetime(2026, 11, 20, 19, 0)),
    ("dedh ghante", FRI_1230, datetime(2026, 11, 20, 14, 0)),
    ("dhai ghante baad", FRI_1730, datetime(2026, 11, 20, 20, 0)),
    ("sawa ghanta baad", FRI_1730, datetime(2026, 11, 20, 18, 45)),
    ("paune ghante baad", FRI_1730, datetime(2026, 11, 20, 18, 15)),
    ("15 minute baad", FRI_1730, datetime(2026, 11, 20, 17, 45)),
    ("do ghante mein", FRI_1730, datetime(2026, 11, 20, 19, 30)),
    ("அரை மணி நேரம் கழித்து", FRI_1730, datetime(2026, 11, 20, 18, 0)),
    ("ஒரு மணி நேரத்துல", FRI_1730, datetime(2026, 11, 20, 18, 30)),
])
def test_E38_durations_with_fractions_count_from_now(text: str, now: datetime, expected: datetime) -> None:
    """"aadhe ghante" is +30 min (it was +60), "dedh" +90, "dhai" +150, also in Tamil. REQ: E38, S6."""
    r = resolve_callback_time(text, now, HOURS)
    assert (r.when, r.adjusted) == (expected, False), (text, r)


def test_E38_one_minute_alone_is_a_filler_not_a_time() -> None:
    """"ek minute" alone means "hold on"; a day said next to it still counts. REQ: E38."""
    assert resolve_callback_time("ek minute", FRI_1730, HOURS).when is None
    assert resolve_callback_time("ek minute ruko, kal call karna", FRI_1730, HOURS).when == \
        datetime(2026, 11, 21, 10, 0)


@pytest.mark.parametrize(("text", "day"), [
    ("somvaar", 23), ("somwar ko", 23), ("somvar", 23), ("Monday ko", 23), ("सोमवार को", 23), ("mangalwar", 24),
    ("mangalvaar", 24), ("budhwar", 25), ("guruwar", 26), ("veervaar", 26), ("shukrawar", 27), ("shaniwar", 21),
    ("raviwar", 22), ("itwaar", 22), ("इतवार", 22), ("திங்கக்கிழமை", 23), ("வெள்ளிக்கிழமை", 27),
])
def test_E38_weekday_spellings_resolve_to_the_next_occurrence(text: str, day: int) -> None:
    """Every common weekday spelling books that weekday at the default time (Friday -> next Friday). REQ: E38, S6."""
    assert resolve_callback_time(text, FRI_1730, HOURS).when == datetime(2026, 11, day, 10, 0)


@pytest.mark.parametrize(("text", "now", "expected"), [
    ("agle hafte", FRI_1730, datetime(2026, 11, 27, 10, 0)),
    ("next week", FRI_1730, datetime(2026, 11, 27, 10, 0)),
    ("अगले हफ़्ते", FRI_1730, datetime(2026, 11, 27, 10, 0)),
    ("அடுத்த வாரம்", FRI_1730, datetime(2026, 11, 27, 10, 0)),
    ("agle hafte budhwar", MON_1000, datetime(2026, 12, 2, 10, 0)),
    ("budhwar", MON_1000, datetime(2026, 11, 25, 10, 0)),
    ("do din baad", FRI_1730, datetime(2026, 11, 22, 10, 0)),
    ("3 din mein", FRI_1730, datetime(2026, 11, 23, 10, 0)),
    ("in 2 days", FRI_1730, datetime(2026, 11, 22, 10, 0)),
    ("after 2 days", FRI_1730, datetime(2026, 11, 22, 10, 0)),
    ("10 din baad", FRI_1730, datetime(2026, 11, 30, 10, 0)),
    ("ek hafte baad", FRI_1730, datetime(2026, 11, 27, 10, 0)),
    ("do din baad shaam ko", FRI_1730, datetime(2026, 11, 22, 18, 0)),
    ("ரெண்டு நாள் கழிச்சு", FRI_1730, datetime(2026, 11, 22, 10, 0)),
    ("somvaar shaam 5 baje", FRI_1730, datetime(2026, 11, 23, 17, 0)),
])
def test_E38_next_week_and_n_days_later(text: str, now: datetime, expected: datetime) -> None:
    """"agle hafte" is +7 days; "N din baad" / "in N days" is +N days, at the default time. REQ: E38, S6."""
    assert resolve_callback_time(text, now, HOURS).when == expected


@pytest.mark.parametrize(("text", "expected"), [
    ("1 tarikh ko", datetime(2026, 12, 1, 10, 0)), ("15 tarikh", datetime(2026, 12, 15, 10, 0)),
    ("25 tarikh ko", datetime(2026, 11, 25, 10, 0)), ("20 tarikh", datetime(2026, 12, 20, 10, 0)),
    ("31 tarikh", datetime(2026, 12, 31, 10, 0)), ("15th", datetime(2026, 12, 15, 10, 0)),
    ("पंद्रह तारीख़ को", datetime(2026, 12, 15, 10, 0)), ("pehli tarikh", datetime(2026, 12, 1, 10, 0)),
    ("15 tarikh ko 5 baje", datetime(2026, 12, 15, 17, 0)), ("25 ஆம் தேதி", datetime(2026, 11, 25, 10, 0)),
])
def test_E38_day_of_month_is_the_next_such_date(text: str, expected: datetime) -> None:
    """"15 tarikh" is the next 15th (never today; a month without the day is skipped). REQ: E38."""
    assert resolve_callback_time(text, FRI_1730, HOURS).when == expected


@pytest.mark.parametrize(("text", "now", "expected"), [
    ("lunch ke baad", FRI_1230, datetime(2026, 11, 20, 14, 0)),
    ("after lunch", FRI_1230, datetime(2026, 11, 20, 14, 0)),
    ("लंच के बाद", FRI_1230, datetime(2026, 11, 20, 14, 0)),
    ("lunch ke baad", FRI_1730, datetime(2026, 11, 21, 14, 0)),
    ("kal 5:30 baje", FRI_1730, datetime(2026, 11, 21, 17, 30)),
    ("dedh baje", FRI_1230, datetime(2026, 11, 20, 13, 30)),
    ("dhai baje", FRI_1230, datetime(2026, 11, 20, 14, 30)),
    ("kal paune 5 baje", FRI_1730, datetime(2026, 11, 21, 16, 45)),
    ("kal saadhe 4", FRI_1730, datetime(2026, 11, 21, 16, 30)),
])
def test_E38_lunch_and_clock_forms(text: str, now: datetime, expected: datetime) -> None:
    """"lunch ke baad" is 14:00; "5:30", "dedh baje" (1:30) and "paune 5" (4:45) read as clock times. REQ: E38."""
    assert resolve_callback_time(text, now, HOURS).when == expected


def test_E38_am_is_morning_not_evening() -> None:
    """"kal 8 am" is morning (moved to 09:00 and flagged), never 20:00. REQ: E38, C-2."""
    r = resolve_callback_time("kal 8 am", FRI_1730, HOURS)
    assert (r.when, r.adjusted) == (datetime(2026, 11, 21, 9, 0), True)


@pytest.mark.parametrize(("text", "now", "expected"), [
    ("நாளைக்கு சாயங்காலம் 5 மணிக்கு", FRI_1730, datetime(2026, 11, 21, 17, 0)),
    ("நாளை காலை", FRI_1730, datetime(2026, 11, 21, 10, 0)),
    ("நாளைக்கு", FRI_1730, datetime(2026, 11, 21, 10, 0)),
    ("இன்னைக்கு ராத்திரி 8 மணிக்கு", FRI_1730, datetime(2026, 11, 20, 20, 0)),
    ("நாளன்னைக்கு மதியம் 2 மணிக்கு", FRI_1730, datetime(2026, 11, 22, 14, 0)),
    ("நாளை மறுநாள்", FRI_1730, datetime(2026, 11, 22, 10, 0)),
    ("இன்று மாலை 6 மணிக்கு", FRI_1230, datetime(2026, 11, 20, 18, 0)),
    ("நாளைக்கு அஞ்சரை மணிக்கு", FRI_1730, datetime(2026, 11, 21, 17, 30)),
    ("naalaikku saayangaalam 5 manikku", FRI_1730, datetime(2026, 11, 21, 17, 0)),
])
def test_E36_tamil_day_part_and_hour_words(text: str, now: datetime, expected: datetime) -> None:
    """Tamil day words, parts of the day and "N மணிக்கு" book a callback by rules (R050 demo). REQ: E36, S6."""
    assert resolve_callback_time(text, now, HOURS).when == expected


@pytest.mark.parametrize("text", ["kabhi bhi", "kabhi bhi call kar lena", "jab marzi", "jab aapki marzi",
                                  "any time", "anytime is fine", "aap dekh lo", "जब मर्ज़ी", "कभी भी कर लेना",
                                  "எப்போ வேணும்னாலும்"])
def test_S6_any_time_books_next_day_default_time(text: str) -> None:
    """"Any time" answers book the next day at the default time with note "any_time" (no second question). REQ: S6."""
    r = resolve_callback_time(text, FRI_1730, HOURS, default_time=time(16, 0))
    assert (r.when, r.note) == (datetime(2026, 11, 21, 16, 0), "any_time"), (text, r)


def test_S6_any_time_keeps_a_named_day_and_never_means_never() -> None:
    """"parson kabhi bhi" keeps the day; "kabhi bhi call mat karna" (never call) is not an any-time answer. REQ: S6."""
    r = resolve_callback_time("parson kabhi bhi", FRI_1730, HOURS)
    assert (r.when, r.note) == (datetime(2026, 11, 22, 10, 0), "any_time")
    assert resolve_callback_time("kabhi bhi call mat karna", FRI_1730, HOURS).when is None


def test_CS02_busy_until_five_still_books_five_today() -> None:
    """The CS02 phrase keeps its meaning: at 12:30 "5 baje ke baad call karna" is 17:00 today. REQ: CS02."""
    r = resolve_callback_time("abhi busy hoon, 5 baje ke baad call karna", FRI_1230, HOURS)
    assert (r.when, r.adjusted, r.note) == (datetime(2026, 11, 20, 17, 0), False, "")
