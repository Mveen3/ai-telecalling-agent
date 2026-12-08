"""Spoken quantities and units: numbers in 10 Indian languages + English, units, fractions and self-repairs.

The language model never decides a quantity on its own: ``update_order_line`` re-parses the retailer's raw
utterance with this module (decision D10), so "das... nahi nahi, baarah" becomes 12 (I10), "2 box" becomes
a clarification (I4, no conversion data exists), and a homophone such as साथ ("with", heard for सात 7)
becomes a targeted question instead of a guess (E09). Pack sizes ("500 ml", "1 litre") are recognised and
kept apart from quantities, so "Parachute 500 ml ke 15" yields 15, not 500.

Decision: a hand-written, table-driven parser over an ML number extractor. The vocabulary is small and closed
(numbers 1-100, a dozen unit words), every rule is testable in isolation, and behaviour is deterministic in
all 10 languages; an ML extractor would need Indic training data we do not have.
REQ: FC-03, CS07, CS11, S5, E06-E09, E13, I1, I4, I10.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from fractions import Fraction

# ---------------------------------------------------------------------------------------------- vocabulary
#: Digits in Indic scripts -> ASCII (Devanagari, Bengali/Assamese, Gujarati, Odia, Tamil, Telugu, Kannada,
#: Malayalam). STT sometimes writes numbers in native digits.
_DIGITS = {**{chr(base + i): str(i) for base in (0x0966, 0x09E6, 0x0AE6, 0x0B66, 0x0BE6, 0x0C66, 0x0CE6, 0x0D66)
              for i in range(10)}}

#: Number words. Latin entries cover romanised speech; native-script entries cover STT output.
#: Deliberately excluded because they collide with common words: "na" (no), "tin" (a container),
#: "be" (English), "do" only counts when it is not followed by an English verb pattern (see _is_number_token).
NUMBER_WORDS: dict[str, int] = {
    # English
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9,
    "ten": 10, "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14, "fifteen": 15, "sixteen": 16,
    "seventeen": 17, "eighteen": 18, "nineteen": 19, "twenty": 20, "thirty": 30, "forty": 40, "fifty": 50,
    "sixty": 60, "seventy": 70, "eighty": 80, "ninety": 90, "hundred": 100, "dozen": 12,
    # Hindi (Latin)
    "ek": 1, "do": 2, "teen": 3, "char": 4, "chaar": 4, "paanch": 5, "panch": 5, "chhe": 6, "chhah": 6,
    "chheh": 6, "saat": 7, "aath": 8, "nau": 9, "das": 10, "dus": 10, "gyarah": 11, "gyaarah": 11, "barah": 12,
    "baarah": 12, "baara": 12, "terah": 13, "chaudah": 14, "chodah": 14, "pandrah": 15, "pandra": 15,
    "solah": 16, "satrah": 17, "sattrah": 17, "atharah": 18, "athaarah": 18, "unnees": 19, "unnis": 19,
    "bees": 20, "bis": 20, "ikkees": 21, "bais": 22, "baees": 22, "teis": 23, "chaubees": 24, "pachchees": 25,
    "pachees": 25, "chhabbees": 26, "sattaees": 27, "atthaees": 28, "untees": 29, "tees": 30, "chalees": 40,
    "chaalis": 40, "pachaas": 50, "pachas": 50, "sattar": 70, "assi": 80, "nabbe": 90, "sau": 100,
    # Hindi (Devanagari)
    "एक": 1, "दो": 2, "तीन": 3, "चार": 4, "पांच": 5, "पाँच": 5, "छह": 6, "छः": 6, "छे": 6, "सात": 7, "आठ": 8,
    "नौ": 9, "दस": 10, "ग्यारह": 11, "बारह": 12, "तेरह": 13, "चौदह": 14, "पंद्रह": 15, "पन्द्रह": 15,
    "सोलह": 16, "सत्रह": 17, "अठारह": 18, "उन्नीस": 19, "बीस": 20, "पच्चीस": 25, "तीस": 30, "चालीस": 40,
    "पचास": 50, "साठ": 60, "सत्तर": 70, "अस्सी": 80, "नब्बे": 90, "सौ": 100,
    # Marathi
    "don": 2, "paach": 5, "saha": 6, "daha": 10, "vees": 20, "pannas": 50,
    "दोन": 2, "पाच": 5, "सहा": 6, "दहा": 10, "वीस": 20, "पन्नास": 50,
    # Gujarati
    "tran": 3, "chha": 6, "nav": 9, "એક": 1, "બે": 2, "ત્રણ": 3, "ચાર": 4, "પાંચ": 5, "છ": 6, "સાત": 7, "આઠ": 8,
    "નવ": 9, "દસ": 10, "વીસ": 20, "પચાસ": 50,
    # Tamil
    "onnu": 1, "ondru": 1, "rendu": 2, "moonu": 3, "naalu": 4, "anju": 5, "ainthu": 5, "aaru": 6, "ezhu": 7,
    "ettu": 8, "onbadhu": 9, "pathu": 10, "irubadhu": 20, "aimbadhu": 50,
    "ஒன்று": 1, "ஒண்ணு": 1, "இரண்டு": 2, "ரெண்டு": 2, "மூன்று": 3, "மூணு": 3, "நான்கு": 4, "நாலு": 4,
    "ஐந்து": 5, "அஞ்சு": 5, "ஆறு": 6, "ஏழு": 7, "எட்டு": 8, "ஒன்பது": 9, "பத்து": 10, "பதினைந்து": 15,
    "இருபது": 20, "ஐம்பது": 50, "நூறு": 100,
    # Telugu
    "okati": 1, "moodu": 3, "naalugu": 4, "aidu": 5, "edu": 7, "enimidi": 8, "tommidi": 9, "padi": 10,
    "iravai": 20, "yabhai": 50,
    "ఒకటి": 1, "రెండు": 2, "మూడు": 3, "నాలుగు": 4, "ఐదు": 5, "ఆరు": 6, "ఏడు": 7, "ఎనిమిది": 8, "తొమ్మిది": 9,
    "పది": 10, "ఇరవై": 20, "యాభై": 50,
    # Kannada
    "ondu": 1, "eradu": 2, "mooru": 3, "naalku": 4, "elu": 7, "entu": 8, "ombattu": 9, "hattu": 10,
    "ippattu": 20, "aivattu": 50,
    "ಒಂದು": 1, "ಎರಡು": 2, "ಮೂರು": 3, "ನಾಲ್ಕು": 4, "ಐದು": 5, "ಆರು": 6, "ಏಳು": 7, "ಎಂಟು": 8, "ಒಂಬತ್ತು": 9,
    "ಹತ್ತು": 10, "ಇಪ್ಪತ್ತು": 20, "ಐವತ್ತು": 50,
    # Malayalam
    "randu": 2, "moonnu": 3, "anchu": 5, "onpathu": 9, "irupathu": 20, "ambathu": 50,
    "ഒന്ന്": 1, "രണ്ട്": 2, "മൂന്ന്": 3, "നാല്": 4, "അഞ്ച്": 5, "ആറ്": 6, "ഏഴ്": 7, "എട്ട്": 8, "ഒമ്പത്": 9,
    "പത്ത്": 10, "ഇരുപത്": 20, "അമ്പത്": 50,
    # Bengali and Assamese
    "dui": 2, "chhoy": 6, "noy": 9, "dosh": 10, "ponchash": 50,
    "এক": 1, "দুই": 2, "তিন": 3, "চার": 4, "পাঁচ": 5, "ছয়": 6, "সাত": 7, "আট": 8, "নয়": 9, "দশ": 10,
    "বিশ": 20, "কুড়ি": 20, "পঞ্চাশ": 50, "তিনি": 3, "চাৰি": 4, "আঠ": 8, "দহ": 10, "কুৰি": 20,
    # Odia
    "eka": 1, "tini": 3, "chari": 4, "pancha": 5, "sata": 7, "atha": 8, "dasa": 10, "pachasa": 50,
    "ଏକ": 1, "ଦୁଇ": 2, "ତିନି": 3, "ଚାରି": 4, "ପାଞ୍ଚ": 5, "ଛଅ": 6, "ସାତ": 7, "ଆଠ": 8, "ନଅ": 9, "ଦଶ": 10,
    "କୋଡ଼ିଏ": 20, "ପଚାଶ": 50,
}

#: Homophones that STT confuses with a number (E09). A token here in a quantity slot is never taken at face
#: value: the agent asks a two-option question. Evidence: our STT test heard सात (7) as साथ ("with") and
#: बीस (20) as बीज ("seed").
HOMOPHONE_TOKENS: dict[str, tuple[int, ...]] = {
    "साथ": (7, 60), "saath": (7, 60), "sath": (7, 60), "बीज": (20,), "beej": (20,),
}
#: Numbers whose spoken forms are easy to confuse; flagged so the understanding gate can ask when the value
#: is also far from the retailer's history (pandrah/pachaas, fifteen/fifty...).
CONFUSABLE_PAIRS: tuple[tuple[int, int], ...] = ((15, 50), (7, 60), (13, 30), (14, 40), (16, 60), (17, 70),
                                                (18, 80), (19, 90))

FRACTION_WORDS: dict[str, Fraction] = {"aadha": Fraction(1, 2), "adha": Fraction(1, 2), "आधा": Fraction(1, 2),
                                       "half": Fraction(1, 2), "dedh": Fraction(3, 2), "डेढ़": Fraction(3, 2),
                                       "dhai": Fraction(5, 2), "dhaai": Fraction(5, 2), "ढाई": Fraction(5, 2)}
#: "sawa N" = N + 1/4, "saadhe N" = N + 1/2, "paune N" = N - 1/4.
FRACTION_PREFIX: dict[str, Fraction] = {"sawa": Fraction(1, 4), "सवा": Fraction(1, 4), "saadhe": Fraction(1, 2),
                                        "sadhe": Fraction(1, 2), "साढ़े": Fraction(1, 2), "paune": Fraction(-1, 4),
                                        "पौने": Fraction(-1, 4)}
DOZEN_WORDS = {"darjan", "darzan", "dozen", "दर्जन"}

#: Words meaning one selling unit (accepted for the SKU's own unit; decision D21).
SINGLE_UNIT_WORDS = {"piece", "pieces", "pc", "pcs", "peace", "nag", "bottle", "bottles", "botal", "pack", "packs",
                     "packet", "packets", "pouch", "pouches", "jar", "can", "sachet", "sachets", "unit", "units",
                     "पीस", "पैकेट", "बोतल", "पाउच", "नग", "पैक", "பீஸ்", "பாக்கெட்", "ಪೀಸ್", "పీస్", "ପିସ୍"}
#: Words meaning several selling units with NO conversion data anywhere (I4): always clarified.
#: "dabba" is here because it can mean a box of many bottles; never guess (E06).
MULTI_UNIT_WORDS = {"box", "boxes", "case", "cases", "carton", "cartons", "peti", "petis", "crate", "crates",
                    "dabba", "dabbe", "dibba", "bundle", "बॉक्स", "डिब्बा", "डब्बा", "पेटी", "कार्टन", "பெட்டி"}
#: Measure units: a number followed by one of these is a PACK SIZE or a volume, never a count.
MEASURE_UNITS = {"ml": "ml", "मिली": "ml", "l": "litre", "lt": "litre", "ltr": "litre", "litre": "litre",
                 "liter": "litre", "litres": "litre", "liters": "litre", "लीटर": "litre", "g": "g", "gm": "g",
                 "gram": "g", "grams": "g", "ग्राम": "g", "kg": "kg", "kilo": "kg", "किलो": "kg"}
#: Words that mark a self-repair: the value after them wins (I10).
REPAIR_MARKERS = {"nahi", "nahin", "नहीं", "नही", "no", "sorry", "matlab", "मतलब", "galat", "गलत", "actually",
                  "illa", "இல்லை", "kaadu", "కాదు", "alla", "ಅಲ್ಲ", "nako", "नको", "na"}
#: Verb stems before an imperative "do"/"दो" ("bhej do" = send, "kar do" = make it): there "do" is NOT 2.
#: Decision: context rules instead of dropping "do", because "do packet" (2 packets) is very common.
IMPERATIVE_STEMS = {"bhej", "de", "kar", "rakh", "likh", "bata", "daal", "dal", "bhijwa", "mangwa", "bol", "dikha",
                    "le", "chala", "laga", "add", "confirm", "cancel", "hata", "jod", "bana", "bhar",
                    "भेज", "दे", "कर", "रख", "लिख", "बता", "डाल", "भिजवा", "मंगवा", "बोल", "ले", "हटा", "जोड़"}
#: A number followed by one of these is money or a percentage, not a quantity.
MONEY_WORDS = {"percent", "%", "pct", "rupaye", "rupay", "rupees", "rs", "₹", "paise", "takka", "रुपये", "रुपए", "प्रतिशत",
               "टका", "ரூபாய்"}
#: A number followed by one of these is a time ("ek minute", "5 baje"), not a quantity.
TIME_WORDS = {"minute", "minutes", "min", "minit", "second", "seconds", "sec", "ghanta", "ghante", "baje", "bajey",
              "din", "hafta", "hafte", "mahina", "mahine", "pm", "am", "o'clock", "मिनट", "सेकंड", "घंटा", "घंटे",
              "बजे", "दिन", "हफ्ते", "महीने"}
#: Change words: "set" replaces the cart quantity, "add" increases it (I10: set and add are distinct).
SET_WORDS = {"kar", "karo", "kardo", "kijiye", "make", "total", "set", "change", "badal", "कर", "करो", "कीजिए"}
ADD_WORDS = {"aur", "और", "more", "extra", "add", "plus", "jod", "जोड़"}


@dataclass(frozen=True)
class QuantityParse:
    """Result of parsing a spoken quantity.

    Attributes:
        value: The whole-unit quantity when unambiguous (the last value after any self-repair).
        exact: The exact value before rounding checks (a fraction for "dedh").
        mentions: Every count found, in order.
        unit_word: The unit word heard, if any.
        unit_kind: ``"single"``, ``"multi"`` or ``"none"``.
        measures: Pack sizes or volumes heard, e.g. ``[(500, "ml")]``.
        needs_clarification: True when the cart must not take the value as is.
        reason: ``MULTI_UNIT``, ``FRACTION``, ``HOMOPHONE``, ``NO_NUMBER``, ``MEASURE_ONLY`` or None.
        alternatives: Candidate values for a two-option question (homophones).
        self_repair: True when a correction marker preceded the winning value.
        action_hint: ``"add"``, ``"set"`` or None from the change words.
        confusable: True when the value is one of a confusable pair (15/50 ...).
    """

    value: int | None = None
    exact: Fraction | None = None
    mentions: tuple[Fraction, ...] = ()
    unit_word: str | None = None
    unit_kind: str = "none"
    measures: tuple[tuple[Fraction, str], ...] = ()
    needs_clarification: bool = False
    reason: str | None = None
    alternatives: tuple[int, ...] = ()
    self_repair: bool = False
    action_hint: str | None = None
    confusable: bool = False
    extras: dict = field(default_factory=dict)


def normalise(text: str) -> str:
    """Lower-case, NFC-normalise, convert Indic digits to ASCII and split digits from glued units.

    Args:
        text: Raw transcript.

    Returns:
        Normalised text ("500ml" -> "500 ml", "१५" -> "15").
    """
    t = unicodedata.normalize("NFC", text).lower()
    t = "".join(_DIGITS.get(ch, ch) for ch in t)
    t = re.sub(r"(\d)([^\d\s.,/])", r"\1 \2", t)  # 500ml -> 500 ml
    t = re.sub(r"[।॥,;:!?()\"“”]", " ", t)  # danda, punctuation
    t = t.replace("...", " ").replace("…", " ")
    return re.sub(r"\s+", " ", t).strip()


def tokens(text: str) -> list[str]:
    """Split normalised text into tokens, dropping trailing full stops.

    Args:
        text: Normalised text.

    Returns:
        Tokens.
    """
    return [tok.strip(".") for tok in text.split(" ") if tok.strip(".")]


def _num(tok: str) -> Fraction | None:
    """Value of a single token: digits ("15", "2.5") or a number word.

    Args:
        tok: One token.

    Returns:
        The value, or None.
    """
    if re.fullmatch(r"\d+(\.\d+)?", tok):
        return Fraction(tok)
    if tok in NUMBER_WORDS:
        return Fraction(NUMBER_WORDS[tok])
    if tok in FRACTION_WORDS:
        return FRACTION_WORDS[tok]
    return None


def parse_quantity(text: str) -> QuantityParse:
    """Parse the quantity a retailer states in one utterance.

    Rules, in order: pack sizes and volumes (a number followed by ml, litre, g or kg) are measures, not counts;
    "N sau" is N x 100; English tens and units combine ("twenty five"); "sawa/saadhe/paune N" adjust N;
    "darjan" multiplies by 12; after a self-repair marker the last value wins (I10); a homophone token yields a
    clarification with alternatives (E09); a multi-unit word yields a clarification (I4); a non-integer count
    on piece units yields a clarification (E08).

    Args:
        text: The raw utterance.

    Returns:
        The parse.
    """
    toks = tokens(normalise(text))
    counts: list[tuple[int, Fraction]] = []  # (token index, value)
    measures: list[tuple[Fraction, str]] = []
    homophone: tuple[int, ...] = ()
    unit_word, unit_kind = None, "none"
    repair_at = -1
    i = 0
    while i < len(toks):
        tok = toks[i]
        if tok in HOMOPHONE_TOKENS:
            homophone = HOMOPHONE_TOKENS[tok]
            i += 1
            continue
        if tok in REPAIR_MARKERS and counts:
            repair_at = i
        if tok in MULTI_UNIT_WORDS and unit_kind != "multi":
            unit_word, unit_kind = tok, "multi"
        elif tok in SINGLE_UNIT_WORDS and unit_kind == "none":
            unit_word, unit_kind = tok, "single"
        prefix = FRACTION_PREFIX.get(tok)
        if prefix is not None and i + 1 < len(toks) and _num(toks[i + 1]) is not None:
            base = _num(toks[i + 1])
            counts.append((i, base + prefix))
            i += 2
            continue
        val = _num(tok)
        if val is None:
            i += 1
            continue
        if tok in ("do", "दो") and ((i > 0 and toks[i - 1] in IMPERATIVE_STEMS) or i == len(toks) - 1
                                     or (i + 1 < len(toks) and toks[i + 1] in {"you", "we", "not", "they", "na",
                                                                                "ji", "please", "yaar"})):
            i += 1  # imperative "bhej do" / "kar do", not the number 2
            continue
        if i + 1 < len(toks) and toks[i + 1] in TIME_WORDS:
            i += 2  # "ek minute", "5 baje": a time, not a quantity
            continue
        if i + 1 < len(toks) and toks[i + 1] in MONEY_WORDS:
            i += 2  # "5 percent", "100 rupaye": money, never a quantity (CS08)
            continue
        j = i + 1
        # English compounds: "twenty five"
        if val in (20, 30, 40, 50, 60, 70, 80, 90) and j < len(toks) and toks[j] in NUMBER_WORDS \
                and 1 <= NUMBER_WORDS[toks[j]] <= 9 and toks[j].isascii():
            val += NUMBER_WORDS[toks[j]]
            j += 1
        # hundreds: "paanch sau", "do sau", "dedh sau"
        if j < len(toks) and toks[j] in {"sau", "सौ", "hundred", "நூறு"}:
            val *= 100
            j += 1
        # dozens: "ek darjan", "aadha darjan", or a bare "darjan"
        if j < len(toks) and toks[j] in DOZEN_WORDS:
            val *= 12
            j += 1
        # a measure unit right after the number makes it a pack size / volume
        if j < len(toks) and toks[j] in MEASURE_UNITS:
            measures.append((val, MEASURE_UNITS[toks[j]]))
            i = j + 1
            continue
        counts.append((i, val))
        i = j
    if not counts and any(t in DOZEN_WORDS for t in toks):
        counts.append((toks.index(next(t for t in toks if t in DOZEN_WORDS)), Fraction(12)))
    words = set(toks)
    action = "add" if words & ADD_WORDS else "set" if words & SET_WORDS else None
    mentions = tuple(v for _, v in counts)
    self_repair = repair_at >= 0 and any(idx > repair_at for idx, _ in counts)
    exact = mentions[-1] if mentions else None
    base = dict(mentions=mentions, unit_word=unit_word, unit_kind=unit_kind, measures=tuple(measures),
                self_repair=self_repair, action_hint=action)
    if homophone and not mentions:
        return QuantityParse(needs_clarification=True, reason="HOMOPHONE", alternatives=homophone, **base)
    if exact is None:
        reason = "MEASURE_ONLY" if measures and unit_kind == "none" and len(measures) == 1 else "NO_NUMBER"
        return QuantityParse(needs_clarification=True, reason=reason, **base)
    if unit_kind == "multi":
        return QuantityParse(exact=exact, needs_clarification=True, reason="MULTI_UNIT", **base)
    if exact.denominator != 1 or exact <= 0:
        return QuantityParse(exact=exact, needs_clarification=True, reason="FRACTION", **base)
    value = int(exact)
    confusable = any(value in pair for pair in CONFUSABLE_PAIRS)
    return QuantityParse(value=value, exact=exact, confusable=confusable, **base)


def is_vague_quantity(text: str) -> bool:
    """True for vague amounts that must never be turned into a number (CS11): "thoda zyada", "a few more".

    Args:
        text: Utterance.

    Returns:
        Whether the retailer gave a vague amount.
    """
    t = normalise(text)
    return bool(re.search(r"thoda|thode|kuch aur|few more|a few|zyada|jyada|kam|थोड़ा|थोड़े|ज़्यादा|ज्यादा|कुछ और", t))


def is_same_as_last_time(text: str) -> bool:
    """True for "pichhli baar jitna" / "same as last time" (E11): use the last-order quantity, then confirm it.

    Args:
        text: Utterance.

    Returns:
        Whether the retailer asked for the last quantity.
    """
    t = normalise(text)
    return bool(re.search(r"pichhli baar jitna|pichli baar jitna|same as last|last time jitna|पिछली बार जितना", t))
