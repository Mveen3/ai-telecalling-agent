"""Resolve a spoken callback time against the demo clock and permitted calling hours (CS02, S6, E38).

The LLM never computes dates or times: ``schedule_callback(time_text)`` passes the retailer's words here.
Phrases understood (Hindi, English and Tamil; romanised and native script):

- days: "aaj", "kal", "parson", "நாளைக்கு", "நாளன்னைக்கு"; weekdays in common spellings ("somvaar", "somwar",
  "Monday ko", "सोमवार", "திங்கக்கிழமை"); "agle hafte" / "next week" (+7 days); "N din baad" / "in N days";
  "15 tarikh" / "15th" (the next date with that day of the month);
- parts of the day: "subah", "dopahar", "shaam", "raat", "lunch ke baad" (14:00), "காலை", "சாயங்காலம்";
- clock times: "6 baje", "5:30", "5 pm", "saadhe 4", "dedh baje" (1:30), "5 மணிக்கு", "அஞ்சரை மணிக்கு" (5:30);
- durations: "ek ghante baad", "aadhe ghante baad" (+30 min), "dedh ghante" (+90 min), "அரை மணி நேரம் கழித்து";
- "any time" ("kabhi bhi", "jab marzi", "anytime", "aap dekh lo", "कभी भी"): the next day at the default time with
  the note ``"any_time"``, so the agent books it instead of asking the same question again.

A time outside 09:00-21:00 is moved into permitted hours and flagged, so the agent says so explicitly.

Decision: deterministic rules over a date-parsing library, because generic parsers miss Hindi and Tamil day words
("kal", "parson", "நாளைக்கு") and parts of day ("shaam" = evening), which must be tested phrase by phrase.
REQ: FC-10, CS02, S6, E31, E38, E44, C-2.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from fractions import Fraction

from telecaller.domain.quantity import FRACTION_PREFIX, normalise, read_number, tokens

#: ``CallbackTime.note`` for a time booked from an "any time" answer ("kabhi bhi", "jab marzi").
ANY_TIME_NOTE = "any_time"


def _key(word: str) -> str:
    """NFC form with Devanagari spelling variants folded (nukta dropped, chandrabindu -> anusvara).

    Transcripts and table keys both pass through this, so "हफ़्ते" / "हफ्ते" and "परसों" typed either way match.

    Args:
        word: A word or token.

    Returns:
        The folded NFC spelling; words in other scripts only get NFC.
    """
    return unicodedata.normalize("NFC", word).replace("ँ", "ं").replace("़", "")


DAY_OFFSETS: dict[str, int] = {_key(word): days for word, days in {
    "aaj": 0, "today": 0, "आज": 0, "kal": 1, "tomorrow": 1, "कल": 1, "parson": 2, "parso": 2, "parsoon": 2,
    "परसों": 2, "परसो": 2, "naale": 1, "repu": 1, "udya": 1, "nale": 1,
    # Tamil, script and romanised ("நாளைக்கு" = tomorrow, "நாளன்னைக்கு" = the day after tomorrow)
    "இன்று": 0, "இன்னைக்கு": 0, "இன்னிக்கு": 0, "இன்றைக்கு": 0, "நாளை": 1, "நாளைக்கு": 1, "நாளைக்கே": 1,
    "நாளன்னைக்கு": 2, "நாளன்றைக்கு": 2, "நாளைமறுநாள்": 2, "innaikku": 0, "inniki": 0, "inniku": 0,
    "naalai": 1, "naalaikku": 1, "nalaikku": 1, "naalaiku": 1}.items()}
PART_OF_DAY: dict[str, time] = {_key(word): at for word, at in {
    "subah": time(10, 0), "subeh": time(10, 0), "savere": time(10, 0), "sawere": time(10, 0), "morning": time(10, 0),
    "सुबह": time(10, 0), "सवेरे": time(10, 0), "dopahar": time(13, 0), "dupahar": time(13, 0),
    "dopehar": time(13, 0), "afternoon": time(13, 0), "दोपहर": time(13, 0), "noon": time(12, 0),
    "lunch": time(13, 0), "लंच": time(13, 0), "shaam": time(18, 0), "sham": time(18, 0), "evening": time(18, 0),
    "शाम": time(18, 0), "raat": time(20, 0), "night": time(20, 0), "tonight": time(20, 0), "रात": time(20, 0),
    # Romanised Tamil
    "kaalai": time(10, 0), "madhiyam": time(13, 0), "mathiyam": time(13, 0), "saayangaalam": time(18, 0),
    "sayangalam": time(18, 0), "maalai": time(18, 0), "iravu": time(20, 0), "raathiri": time(20, 0)}.items()}
#: Tamil parts of the day are inflected ("காலையில", "ராத்திரிக்கு"), so they are matched as stems.
_TAMIL_PART_STEMS: tuple[tuple[str, time], ...] = (
    ("காலை", time(10, 0)), ("மதிய", time(13, 0)), ("மத்தியான", time(13, 0)), ("சாயங்கால", time(18, 0)),
    ("சாயந்திர", time(18, 0)), ("சாயந்தர", time(18, 0)), ("மாலை", time(18, 0)), ("இரவு", time(20, 0)),
    ("ராத்திரி", time(20, 0)), ("ராத்ரி", time(20, 0)), ("நைட்", time(20, 0)))
_LUNCH_WORDS = {"lunch", _key("लंच")}
#: "din mein" (in the daytime): a marker time; a clock hour of 7 or less with it is read as afternoon.
_DAYTIME = time(12, 0, 1)
_DAY_WORDS = {"din", _key("दिन")}
_IN_WORDS = {"mein", "me", "main", _key("में"), _key("मे")}


def _build_weekdays() -> dict[str, int]:
    """Weekday names (Monday = 0): English, Devanagari and every common romanised Hindi spelling.

    Romanised names are generated as stem x suffix ("som" + "var/vaar/war/waar" -> "somvar", "somvaar", "somwar",
    "somwaar"), because STT and typists use all four endings. Short English forms ("mon", "sun", "sat") are left out
    on purpose: "sun" is the Hindi verb "listen" and "sat" collides with other words.

    Returns:
        Mapping of spelling -> weekday number.

    REQ: S6, E38.
    """
    out = {name: day for day, name in enumerate(("monday", "tuesday", "wednesday", "thursday", "friday",
                                                 "saturday", "sunday"))}
    stems = {0: ("som",), 1: ("mangal",), 2: ("budh",), 3: ("guru", "brihaspati", "veer", "vir"),
             4: ("shukra", "shukr", "sukra"), 5: ("shani", "sani"), 6: ("ravi", "it", "et")}
    for day, names in stems.items():
        for stem in names:
            for suffix in ("var", "vaar", "war", "waar"):
                out[stem + suffix] = day
    native = {"सोमवार": 0, "मंगलवार": 1, "बुधवार": 2, "गुरुवार": 3, "गुरूवार": 3, "बृहस्पतिवार": 3, "वीरवार": 3,
              "शुक्रवार": 4, "शनिवार": 5, "रविवार": 6, "इतवार": 6}
    out.update({_key(word): day for word, day in native.items()})
    return out


WEEKDAYS: dict[str, int] = _build_weekdays()
#: Tamil weekdays take the suffix கிழமை ("திங்கக்கிழமை", "வெள்ளிக்கிழமை"), so they are matched as stems.
_TAMIL_WEEKDAY_STEMS: tuple[tuple[str, int], ...] = (
    ("திங்க", 0), ("செவ்வாய்", 1), ("புதன்", 2), ("வியாழ", 3), ("வெள்ளி", 4), ("சனி", 5), ("ஞாயிற", 6))
#: Minutes added by a prefix before a clock hour ("saadhe 4" = 4:30, "paune 5" = 4:45).
HALF_PREFIX: dict[str, int] = {_key(word): minutes for word, minutes in {
    "saadhe": 30, "sadhe": 30, "saade": 30, "साढ़े": 30, "sawa": 15, "sava": 15, "सवा": 15, "paune": -15,
    "pone": -15, "पौने": -15}.items()}

#: Words after a number that make it a clock hour ("6 baje", "5 pm", "5 மணிக்கு").
_HOUR_MARKERS = {_key(word) for word in ("baje", "bajey", "baj", "बजे", "pm", "am", "p.m", "a.m", "o'clock",
                                         "மணிக்கு", "மணி", "manikku", "mani")}
_MERIDIEM = {"pm": "pm", "p.m": "pm", "am": "am", "a.m": "am"}
#: Words that turn a clock hour into "from then on" ("5 baje ke baad", "after 5", "5 மணிக்கு மேல").
_AFTER_WORDS = {_key(word) for word in ("after", "baad", "बाद", "மேல", "மேலே", "அப்புறம்", "பிறகு", "கழித்து",
                                        "கழிச்சு")}
#: Duration units. "மணி நேரம்" (hours) is joined into one token by ``_time_tokens``.
_MINUTE_UNITS = {_key(word) for word in ("minute", "minutes", "min", "mins", "minit", "minat", "मिनट", "मिनिट",
                                         "நிமிடம்", "நிமிஷம்")}
_HOUR_UNITS = {_key(word) for word in ("ghante", "ghanta", "ghanton", "ghantey", "hour", "hours", "hr", "hrs",
                                       "घंटे", "घंटा", "घण्टे", "घण्टा", "घंटों", "மணிநேரம்")}
_DAY_UNITS = {_key(word) for word in ("din", "dino", "dinon", "day", "days", "दिन", "दिनों", "நாள்", "நாட்கள்",
                                      "நாள்கள்")}
_WEEK_UNITS = {_key(word) for word in ("hafte", "hafta", "hafton", "week", "weeks", "हफ्ते", "हफ्ता", "हफ्तों",
                                       "सप्ताह", "வாரம்")}
#: Tamil unit words with the locative "in" built in ("நாள்ல" = in N days, "நிமிஷத்துல" = in N minutes).
_LOCATIVE_UNITS = {"நாள்ல": "day", "நாளில்": "day", "நிமிடத்தில்": "minute", "நிமிஷத்துல": "minute",
                   "நிமிஷத்தில்": "minute", "வாரத்தில்": "week", "வாரத்துல": "week"}
#: Words that make a duration relative to now ("2 ghante baad", "in 2 hours", "2 மணி நேரம் கழித்து").
_RELATIVE_MARKERS = {_key(word) for word in ("baad", "बाद", "in", "after", "later", "mein", "में", "me", "within",
                                             "கழித்து", "கழிச்சு", "கழிச்சி", "அப்புறம்", "பிறகு", "பின்னர்", "பின்",
                                             "kazhichu", "apram")}
#: "agle hafte" / "next week" / "அடுத்த வாரம்"; "agle din" / "next day".
_NEXT_WORDS = {_key(word) for word in ("agle", "agla", "agli", "next", "coming", "अगले", "अगला", "अगली", "அடுத்த",
                                       "adutha", "aduththa")}
#: "15 tarikh", "15 तारीख़", "15 ஆம் தேதி"; English ordinals arrive split ("15th" -> "15 th").
_DATE_WORDS = {_key(word) for word in ("tarikh", "tareekh", "tarik", "tareek", "तारीख", "तारिख", "date", "தேதி",
                                       "thethi", "thedhi")}
_ORDINAL_SUFFIXES = {"st", "nd", "rd", "th"}
_TAMIL_ORDINALS = {"ஆம்", "ம்"}
_ORDINAL_WORDS = {_key(word): day for word, day in {"pehli": 1, "pahli": 1, "पहली": 1}.items()}
#: Minimum length of a duration said WITHOUT "baad"/"in" before it counts as a callback time: "ek minute" alone
#: means "hold on", not "call me in a minute".
_BARE_DURATION_MIN = timedelta(minutes=10)

#: "Any time" answers. Latin phrases use word boundaries; Indic phrases cannot (vowel signs are not ``\w``).
_ANY_TIME = re.compile(
    r"\b(kabhi|kabi|kbhi) bhi\b|\bjab (bhi )?(aap(ko|ki|ka)? )?(marzi|marji|chahe|chahen|chahein|theek lage|"
    r"thik lage)\b|\b(koi|kisi) bhi (time|samay|waqt|vakt|din)\b|\bany ?time\b|\bwhenever\b|\bany day\b"
    r"|\baap (hi )?dekh (lo|lijiye|lijie|lena)\b|\b(you|u) decide\b|\bup to you\b|\baapki marzi\b"
    r"|\bas you (like|wish)\b"
    + "|" + _key("कभी भी") + "|" + _key("जब (भी )?(आप(को|की)? )?(मर्ज़ी|चाहे|चाहें|ठीक लगे)")
    + "|" + _key("(कोई|किसी) भी (समय|टाइम|वक़्त|वक्त)") + "|" + _key("आप देख (लो|लीजिए|लीजिये|लेना)")
    + "|எப்ப(ோ|ோது|வும்)? வேண|எந்த நேர(மும்|த்திலும்)")
#: A negation turns "kabhi bhi" into "never" ("kabhi bhi call mat karna"): that is not an "any time" answer.
_NEGATED = re.compile(r"\b(mat|never|don'?t|do not)\b|\b(call|phone|fon) (mat|nahi|nahin)\b|"
                      + _key("मत") + "|" + _key("(कॉल|फोन|फ़ोन) (नहीं|मत)") + "|வேண்டாம்|பண்ணாதீங்க|பண்ணாதே")


@dataclass(frozen=True)
class CallbackTime:
    """A resolved callback time.

    Attributes:
        when: Resolved demo-clock datetime (None when the words give no usable time: ask the retailer).
        adjusted: True when the time was moved into permitted hours.
        note: Why it was adjusted, for the agent's confirmation; ``"any_time"`` when the retailer left the time to
            the agent ("kabhi bhi") and the default slot was booked.
    """

    when: datetime | None
    adjusted: bool = False
    note: str = ""
    # True when the retailer asked for a time outside the planner's calling hours and it was kept as asked
    # (``keep_requested_hour``); the callback task carries the audit flag ``requested_outside_calling_hours``.
    outside_hours: bool = False


@dataclass(frozen=True)
class _Duration:
    """One spoken duration ("aadhe ghante", "do din", "ek hafte").

    Attributes:
        kind: ``"minute"``, ``"hour"``, ``"day"`` or ``"week"``.
        amount: How many units (a fraction for "aadhe" or "dedh").
        start: Index of the first token of the number phrase.
        unit: Index of the unit token.
        marked: True when the unit word itself carries "in" (Tamil "நாள்ல").
    """

    kind: str
    amount: Fraction
    start: int
    unit: int
    marked: bool


def _time_tokens(text: str) -> list[str]:
    """Tokens for time parsing: ``tokens(normalise(text))`` with clock times and Tamil hour words kept whole.

    "5:30" becomes "5.30" first, because ``normalise`` turns ":" into a space and would leave "5" and "30";
    hyphens become spaces ("ek-do din"); "மணி நேரம்" (hours, a duration) is joined into one token so it is not read
    as "மணி" (o'clock). Every token is folded with ``_key``.

    Args:
        text: Raw utterance.

    Returns:
        Tokens.
    """
    raw = re.sub(r"(\d{1,2}):(\d{2})", r"\1.\2", text).replace("-", " ")
    out: list[str] = []
    for tok in tokens(normalise(raw)):
        tok = _key(tok)
        if out and out[-1] == "மணி" and tok.startswith("நேர"):
            out[-1] = "மணி" + tok  # "மணி நேரம்" / "மணி நேரத்தில்": hours, not o'clock
            continue
        out.append(tok)
    return out


def _number_ending_at(toks: list[str], end: int) -> tuple[Fraction, int] | None:
    """The longest spoken number phrase that ends right before ``toks[end]`` ("saadhe teen", "dedh", "15").

    Args:
        toks: Tokens.
        end: Index of the word after the number (a unit or "tarikh").

    Returns:
        (value, index of the phrase's first token), or None.
    """
    for start in range(max(0, end - 3), end):
        read = read_number(toks, start)
        if read is not None and read[1] == end and read[0] > 0:
            return read[0], start
    return None


def _amount_before(toks: list[str], unit: int) -> tuple[Fraction, int] | None:
    """How many units a duration word carries: "aadhe ghante" = 1/2, "an hour" = 1, "paune ghante" = 3/4.

    Args:
        toks: Tokens.
        unit: Index of the unit token.

    Returns:
        (amount, index of the phrase's first token), or None when no number precedes the unit.
    """
    end = unit
    # Decision: Tamil "ஒரு" ("a/one") is an article here only, not a quantity word, because as a count it would turn
    # "ஒரு கேள்வி" ("a question") into one piece.
    article = end > 0 and toks[end - 1] in {"a", "an", "ஒரு", "oru"}
    if article:
        end -= 1  # "half an hour", "in an hour", "ஒரு மணி நேரம்"
    if end > 0 and toks[end - 1] in FRACTION_PREFIX:
        return 1 + FRACTION_PREFIX[toks[end - 1]], end - 1  # "sawa ghanta" = 1 1/4 h, "paune ghante" = 3/4 h
    found = _number_ending_at(toks, end)
    if found is not None:
        return found
    return (Fraction(1), end) if article else None


def _unit_kind(tok: str) -> tuple[str, bool] | None:
    """The duration unit a token names, and whether the word carries its own "in" ("நாள்ல").

    Args:
        tok: One token.

    Returns:
        (kind, marked), or None for a token that is not a duration unit.
    """
    for kind, units in (("minute", _MINUTE_UNITS), ("hour", _HOUR_UNITS), ("day", _DAY_UNITS),
                        ("week", _WEEK_UNITS)):
        if tok in units:
            return kind, False
    if tok in _LOCATIVE_UNITS:
        return _LOCATIVE_UNITS[tok], True
    if tok.startswith("மணிநேர"):
        return "hour", tok != "மணிநேரம்"  # "மணிநேரத்தில்" = within N hours
    return None


def _durations(toks: list[str]) -> list[_Duration]:
    """Every "number + unit" duration in the tokens ("aadhe ghante", "2 din", "ஒரு மணி நேரம்").

    Args:
        toks: Tokens from ``_time_tokens``.

    Returns:
        The durations, in order.

    REQ: S6, E38.
    """
    found: list[_Duration] = []
    for k, tok in enumerate(toks):
        kind = _unit_kind(tok)
        if kind is None:
            continue
        amount = _amount_before(toks, k)
        if amount is not None:
            found.append(_Duration(kind[0], amount[0], amount[1], k, kind[1]))
    return found


def _day_of_month(toks: list[str]) -> tuple[int, int, int] | None:
    """A day of the month: "15 tarikh", "1 तारीख", "15 ஆம் தேதி", "15th", "pehli tarikh".

    Args:
        toks: Tokens.

    Returns:
        (day, first token index, index after the date words), or None.
    """
    for k, tok in enumerate(toks):
        found: tuple[Fraction, int] | None = None
        if tok in _DATE_WORDS:
            end = k - 1 if k > 0 and toks[k - 1] in _TAMIL_ORDINALS else k
            if end > 0 and toks[end - 1] in _ORDINAL_WORDS:
                found = Fraction(_ORDINAL_WORDS[toks[end - 1]]), end - 1
            else:
                found = _number_ending_at(toks, end)
        elif tok in _ORDINAL_SUFFIXES and k > 0 and toks[k - 1].isdigit():
            found = Fraction(int(toks[k - 1])), k - 1
        if found is not None and found[0].denominator == 1 and 1 <= found[0] <= 31:
            return int(found[0]), found[1], k + 1
    return None


def _next_day_of_month(today: date, day: int) -> date | None:
    """The next date after today that falls on ``day`` of a month ("15 tarikh" said on 20 Nov -> 15 Dec).

    Today itself is never returned (a retailer naming today's date would say "aaj"); a month without that day
    (31 November) is skipped.

    Args:
        today: Demo-clock date.
        day: Day of the month, 1-31.

    Returns:
        The date, or None for an impossible day.
    """
    year, month = today.year, today.month
    for _ in range(13):
        if (year, month) != (today.year, today.month) or day > today.day:
            try:
                return date(year, month, day)
            except ValueError:
                pass  # this month has no such day: try the next one
        year, month = (year + 1, 1) if month == 12 else (year, month + 1)
    return None


def _weekday(tok: str) -> int | None:
    """Weekday number of a token (Monday = 0), including Tamil names with the கிழமை suffix.

    Args:
        tok: One token.

    Returns:
        0-6, or None.
    """
    if tok in WEEKDAYS:
        return WEEKDAYS[tok]
    return next((day for stem, day in _TAMIL_WEEKDAY_STEMS if tok.startswith(stem)), None)


def _says_next(toks: list[str], units: set[str]) -> bool:
    """True for "agle hafte" / "next week" / "அடுத்த வாரம்" (with week units) or "agle din" (with day units).

    Args:
        toks: Tokens.
        units: The unit words to look for after "agle"/"next".

    Returns:
        Whether "next <unit>" was said.
    """
    return any(tok in _NEXT_WORDS and toks[i + 1] in units for i, tok in enumerate(toks[:-1]))


def _resolve_day(toks: list[str], today: date, day_of_month: int | None) -> tuple[date, bool]:
    """The day the retailer named, and whether one was named at all.

    Precedence: a date of the month, then a weekday ("agle hafte budhwar" = Wednesday of next week; a bare
    weekday = its next occurrence), then day words ("kal", "parson", "நாளை மறுநாள்"), then "agle hafte" alone
    (+7 days) and "agle din" (+1).

    Args:
        toks: Tokens.
        today: Demo-clock date.
        day_of_month: Day of the month from ``_day_of_month``, if any.

    Returns:
        (date, named); ``named`` is False when nothing in the words picks a day.
    """
    if day_of_month is not None:
        dated = _next_day_of_month(today, day_of_month)
        if dated is not None:
            return dated, True
    next_week = _says_next(toks, _WEEK_UNITS)
    weekday = next((w for w in map(_weekday, toks) if w is not None), None)
    if weekday is not None:
        if next_week:
            return today + timedelta(days=7 - today.weekday() + weekday), True
        return today + timedelta(days=(weekday - today.weekday()) % 7 or 7), True
    offset: int | None = None
    for i, tok in enumerate(toks):
        if tok in DAY_OFFSETS:
            offset = DAY_OFFSETS[tok]
        elif tok == "மறுநாள்":
            offset = 2 if i > 0 and toks[i - 1] in {"நாளை", "நாளைக்கு"} else 1  # "நாளை மறுநாள்" = day after
    if offset is not None:
        return today + timedelta(days=offset), True
    if next_week:
        return today + timedelta(days=7), True
    if _says_next(toks, _DAY_UNITS):
        return today + timedelta(days=1), True
    return today, False


def _is_count(toks: list[str], i: int) -> bool:
    """True when token ``i`` is a number ("3", "teen", "do"), so "3 din mein" is a duration, not "in the daytime".

    Args:
        toks: Tokens.
        i: Index.

    Returns:
        Whether a number reading ends at ``i``.
    """
    return any((r := read_number(toks, j)) is not None and r[1] == i + 1 for j in range(max(0, i - 2), i + 1))


def _part_of_day(toks: list[str]) -> time | None:
    """The part of the day named ("shaam" = 18:00, "சாயங்காலம்" = 18:00, "lunch ke baad" = 14:00).

    Args:
        toks: Tokens.

    Returns:
        A representative time, or None.
    """
    # Decision: the LAST part of the day named wins ("raat... kal din mein 2 baje" = 14:00), over the first,
    # because a retailer who names two parts is correcting the first one (self-repair: last value wins, I10).
    found: time | None = None
    for i, tok in enumerate(toks):
        if tok in _DAY_WORDS and i + 1 < len(toks) and toks[i + 1] in _IN_WORDS \
                and not (i > 0 and _is_count(toks, i - 1)):
            found = _DAYTIME  # "din mein" / "दिन में" = in the daytime (never "do din" = two days)
            continue
        part = PART_OF_DAY.get(tok)
        if part is None:
            part = next((at for stem, at in _TAMIL_PART_STEMS if tok.startswith(stem)), None)
        if part is None:
            continue
        if tok in _LUNCH_WORDS and ({"baad", _key("बाद")} & set(toks[i + 1:i + 3])
                                    or "after" in toks[max(0, i - 2):i]):
            found = time(14, 0)  # "lunch ke baad" / "after lunch": shops reopen after the lunch break
            continue
        found = part
    return found


def _hour_minute(toks: list[str], skip: set[int]) -> tuple[int, int, str | None] | None:
    """Find a clock time: "6 baje", "5.30", "5 pm", "saadhe 4", "dedh baje" (1:30), "5 மணிக்கு".

    A number counts as an hour when a time word follows it ("baje", "pm", "மணிக்கு", "ke" as in "5 ke baad"),
    when "at"/"after"/"by" precedes it, or when it starts with "saadhe"/"sawa"/"paune". Fractions give minutes
    ("dhai" = 2:30, "paune paanch" = 4:45, "அஞ்சரை" = 5:30).

    Args:
        toks: Tokens from ``_time_tokens``.
        skip: Token indices already used by a duration or a date ("2 din", "15 tarikh").

    Returns:
        (hour, minute, "am" | "pm" | None) as spoken (12-hour or 24-hour), or None.
    """
    n = len(toks)
    for i, tok in enumerate(toks):
        clock = re.fullmatch(r"(\d{1,2})\.(\d{2})", tok)
        if clock and i not in skip and int(clock.group(1)) <= 23 and int(clock.group(2)) <= 59:
            return int(clock.group(1)), int(clock.group(2)), _MERIDIEM.get(toks[i + 1] if i + 1 < n else "")
    for i, tok in enumerate(toks):
        if i in skip or re.fullmatch(r"\d{1,2}\.\d{2}", tok):
            continue
        read = read_number(toks, i)
        if read is None:
            continue
        value, j = read
        nxt = toks[j] if j < n else ""
        prev = toks[i - 1] if i > 0 else ""
        if not 0 < value < 24 or (value * 4).denominator != 1:
            continue
        if nxt in _HOUR_MARKERS or nxt == "ke" or prev in {"at", "after", "by"} or tok in HALF_PREFIX:
            hour = int(value)
            return hour, int((value - hour) * 60), _MERIDIEM.get(nxt)
    return None


def _is_any_time(toks: list[str]) -> bool:
    """True when the retailer leaves the time to the agent ("kabhi bhi", "jab marzi", "any time", "कभी भी").

    "kabhi bhi call mat karna" (never call) is NOT an any-time answer.

    Args:
        toks: Tokens from ``_time_tokens``.

    Returns:
        Whether to book the default slot.

    REQ: S6, E38.
    """
    text = " ".join(toks)
    return bool(_ANY_TIME.search(text)) and not _NEGATED.search(text)


def resolve_callback_time(text: str, now: datetime, calling_hours: tuple[time, time] = (time(9), time(21)),
                          default_time: time = time(10, 0), *, keep_requested_hour: bool = False) -> CallbackTime:
    """Resolve the retailer's callback words to a demo-clock datetime inside permitted hours.

    Rules, in order: a duration in minutes or hours ("aadhe ghante baad", "in 2 hours") is counted from now; a
    duration in days or weeks ("do din baad", "ek hafte baad") picks the day; otherwise the day comes from a date,
    a weekday or a day word. The time of day comes from a clock time, else a part of the day, else
    ``default_time``. A bare duration (no "baad"/"in") counts only when nothing else names a time and it is at
    least 10 minutes long ("ek minute" alone means "hold on"). "Any time" answers book the next day at
    ``default_time`` with the note ``"any_time"``.

    Args:
        text: The retailer's words ("kal shaam 6 baje").
        now: Demo-clock now.
        calling_hours: Permitted hours (09:00-21:00).
        default_time: Time used when only a day is given (the retailer's window start).
        keep_requested_hour: True for a time the retailer asked for: it is kept as said, even outside calling
            hours ("subah 5 baje" stays 05:00, flagged ``outside_hours``). Decision: an AI agent can call at any
            hour the retailer chooses, so a retailer-requested time is never moved or refused; only times the agent
            picks itself (the default slot, automatic retries) stay inside the TRAI promotional calling hours.

    Returns:
        The resolved time; ``when`` is None for "baad mein" with no time, so the agent asks for one.

    REQ: CS02, S6, E38, C-2.
    """
    toks = _time_tokens(text)
    words = set(toks)
    today = now.date()
    spans = _durations(toks)
    used = {i for span in spans for i in range(span.start, span.unit + 1)}
    dated = _day_of_month(toks)
    if dated is not None:
        used |= set(range(dated[1], dated[2]))
    day, day_named = _resolve_day(toks, today, dated[0] if dated else None)
    part = _part_of_day(toks)
    hm = _hour_minute(toks, used)
    relative = bool(words & _RELATIVE_MARKERS) or any(span.marked for span in spans)

    clock = [span for span in spans if span.kind in ("minute", "hour")]
    if clock:
        seconds = sum(span.amount * (3600 if span.kind == "hour" else 60) for span in clock)
        delta = timedelta(seconds=int(seconds))
        bare_ok = hm is None and part is None and not day_named and delta >= _BARE_DURATION_MIN
        if relative or bare_ok:
            return _fit(now + delta, now, calling_hours, keep_requested_hour)
    days = [span for span in spans if span.kind in ("day", "week")]
    if days and (relative or not day_named):
        total = sum(span.amount * (7 if span.kind == "week" else 1) for span in days)
        if total.denominator == 1:
            day, day_named = today + timedelta(days=int(total)), True

    if hm is None and part is None:
        if _is_any_time(toks):
            # Decision: book the default slot over asking again, because the retailer has just said any time
            # suits; asking "kab?" a second time is the loop seen in the S6 refusal-then-callback calls.
            when = now + timedelta(hours=1) if day_named and day == today else datetime.combine(
                day if day_named else today + timedelta(days=1), default_time)
            fitted = _into_hours(when, now, calling_hours)
            return CallbackTime(fitted.when, fitted.adjusted, ANY_TIME_NOTE)
        if not day_named or day == today:
            return CallbackTime(None, note="no time given; ask for a time")
    if hm is not None:
        hour, minute, meridiem = hm
        if meridiem == "pm" and hour < 12:
            hour += 12
        elif meridiem == "am":
            hour %= 12  # "8 am" stays morning (moved to 09:00 below), never 20:00
        elif part == _DAYTIME and hour < 12:
            hour += 12 if hour <= 7 else 0  # "din mein 2 baje" = 14:00, "din mein 11 baje" = 11:00
        elif part is not None and part >= time(20) and hour <= 4:
            pass  # "raat 2 baje" = 02:00 (after midnight), never 14:00
        elif part is not None and part.hour >= 12 and hour < 12:
            hour += 12  # "shaam 6" = 18:00
        elif part is None and meridiem is None and hour < calling_hours[0].hour and hour + 12 < 24:
            hour += 12  # "6 baje" with no part of day: the permitted reading is 18:00
        when = datetime.combine(day, time(hour, minute))
    else:
        when = datetime.combine(day, time(13, 0) if part == _DAYTIME else (part or default_time))
    if when <= now and day == today:
        if hm is not None and words & _AFTER_WORDS:
            when = now  # "after 5 PM" said at 17:30 means any time from now
        else:
            when += timedelta(days=1)
    return _fit(when, now, calling_hours, keep_requested_hour)


def _fit(when: datetime, now: datetime, hours: tuple[time, time], keep: bool) -> CallbackTime:
    """Keep a retailer-requested time as said (flagged when outside hours), or move it into calling hours.

    Args:
        when: Candidate time.
        now: Demo-clock now.
        hours: (start, end) calling hours.
        keep: True to keep the requested hour (see ``resolve_callback_time``).

    Returns:
        The callback time.
    """
    if keep:
        return CallbackTime(when, outside_hours=not hours[0] <= when.time() < hours[1])
    return _into_hours(when, now, hours)


def _into_hours(when: datetime, now: datetime, hours: tuple[time, time]) -> CallbackTime:
    """Move a time into permitted hours (C-2): before 09:00 -> 09:00; at or after 21:00 -> next day 10:00.

    Args:
        when: Candidate time.
        now: Demo-clock now.
        hours: (start, end).

    Returns:
        The adjusted callback time.
    """
    start, end = hours
    if when.time() < start:
        return CallbackTime(datetime.combine(when.date(), start), True, "moved to the start of calling hours")
    if when.time() >= end:
        nxt = datetime.combine(when.date() + timedelta(days=1), time(10, 0))
        return CallbackTime(nxt, True, "outside calling hours; moved to the next morning")
    return CallbackTime(when)


def next_retry_time(now: datetime, gap_min: int, window: tuple[time, time],
                    calling_hours: tuple[time, time] = (time(9), time(21))) -> CallbackTime:
    """When to retry a call that dropped or got no answer: ``gap_min`` later, inside the retailer's window (E31, E44).

    Rules (C-2): retries fall inside the retailer's preferred calling window; a retry that would land before the
    window opens waits for it, and one that would land after it closes moves to the next day's window start; the
    result is then kept inside the permitted calling hours.

    Decision: the next slot in the retailer's own window over a fixed "+30 minutes", because a retry outside the
    window reaches a shop that told us when it can talk, and the planner's retry rule (two retries at least 30 minutes
    apart, inside the window) already describes this behaviour.

    Args:
        now: Demo-clock now.
        gap_min: Minimum minutes between attempts (``business.retry_gap_min``).
        window: The retailer's preferred window (start, end).
        calling_hours: Permitted hours.

    Returns:
        The retry time; ``adjusted`` is True when it had to leave the window's remaining time today.
    """
    start, end = window
    when = now + timedelta(minutes=gap_min)
    adjusted = False
    if when.time() < start and when.date() == now.date():
        when = datetime.combine(now.date(), start)
    elif when.time() >= end or when.date() > now.date():
        when, adjusted = datetime.combine(now.date() + timedelta(days=1), start), True
    fitted = _into_hours(when, now, calling_hours)
    return CallbackTime(fitted.when, adjusted or fitted.adjusted, fitted.note or ("moved to the next calling window"
                                                                                    if adjusted else ""))
