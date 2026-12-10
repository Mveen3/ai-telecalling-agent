"""Spoken quantities and units: numbers in 10 Indian languages + English, units, fractions, ranges and repairs.

The language model never decides a quantity on its own: ``update_order_line`` re-parses the retailer's raw
utterance with this module (decision D10), so "das... nahi nahi, baarah" becomes 12 (I10), "2 box" becomes
a clarification (I4, no conversion data exists), and a homophone such as साथ ("with", heard for सात 7)
becomes a targeted question instead of a guess (E09). Pack sizes ("500 ml", "1 litre") are recognised and
kept apart from quantities, so "Parachute 500 ml ke 15" yields 15, not 500.

Number coverage: Hindi 1-99 in Devanagari and common romanised spellings ("chaubees", "chaubis"), Tamil 1-99 in
formal and spoken forms, English tens ("twenty five", "twenty-five"), multipliers ("paanch sau", "ek hazaar",
"sava sau" = 125, "paune do sau" = 175) and dozens ("sawa darjan" = 15, "half a dozen" = 6).

Decision: a table-driven parser over an ML number extractor, because the vocabulary is small and closed (numbers
1-100, a dozen unit words), so every rule is testable and deterministic in all 10 languages without training data.
REQ: FR-07, CS07, CS11, S4, S5, E06-E09, E13, I1, I4, I10.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from fractions import Fraction


def _nfc(word: str) -> str:
    """NFC form of a vocabulary word, so table keys match ``normalise()`` output (which is NFC).

    Devanagari letters with a nukta (ड़, ज़) have precomposed code points that NFC decomposes; normalising every
    key once at import time means a key typed either way still matches a transcript.

    Args:
        word: A vocabulary word as typed in this module.

    Returns:
        The NFC-normalised word.
    """
    return unicodedata.normalize("NFC", word)


def _fold_devanagari(word: str) -> str:
    """Fold Devanagari spelling variants that STT engines use interchangeably.

    Chandrabindu becomes anusvara (पाँच -> पांच) and the nukta is dropped (अड़तीस -> अडतीस), so either spelling of a
    number word matches. Words in other scripts pass through unchanged.

    Args:
        word: An NFC word.

    Returns:
        The folded spelling.
    """
    return word.replace("ँ", "ं").replace("़", "")


# ---------------------------------------------------------------------------------------------- vocabulary
#: Digits in Indic scripts -> ASCII (Devanagari, Bengali/Assamese, Gujarati, Odia, Tamil, Telugu, Kannada,
#: Malayalam). STT sometimes writes numbers in native digits.
_DIGITS = {**{chr(base + i): str(i) for base in (0x0966, 0x09E6, 0x0AE6, 0x0B66, 0x0BE6, 0x0C66, 0x0CE6, 0x0D66)
              for i in range(10)}}

#: Number words. Latin entries cover romanised speech; native-script entries cover STT output.
#: Deliberately excluded because they collide with common words: "na" (no), "tin" (a container),
#: "be" (English), "do" only counts when it is not followed by an English verb pattern (see _is_non_number_use).
#: Hindi 1-99 and Tamil 1-99 are added below from the tables in ``_HINDI_NUMBERS`` and ``_build_tamil_numbers``.
NUMBER_WORDS: dict[str, int] = {
    # English
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9,
    "ten": 10, "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14, "fifteen": 15, "sixteen": 16,
    "seventeen": 17, "eighteen": 18, "nineteen": 19, "twenty": 20, "thirty": 30, "forty": 40, "fifty": 50,
    "sixty": 60, "seventy": 70, "eighty": 80, "ninety": 90, "hundred": 100, "dozen": 12, "thousand": 1000,
    # Hindi (Latin)
    "ek": 1, "do": 2, "teen": 3, "char": 4, "chaar": 4, "paanch": 5, "panch": 5, "chhe": 6, "chhah": 6,
    "chheh": 6, "saat": 7, "aath": 8, "nau": 9, "das": 10, "dus": 10, "gyarah": 11, "gyaarah": 11, "barah": 12,
    "baarah": 12, "baara": 12, "terah": 13, "chaudah": 14, "chodah": 14, "pandrah": 15, "pandra": 15,
    "solah": 16, "satrah": 17, "sattrah": 17, "atharah": 18, "athaarah": 18, "unnees": 19, "unnis": 19,
    "bees": 20, "bis": 20, "ikkees": 21, "bais": 22, "baees": 22, "teis": 23, "chaubees": 24, "pachchees": 25,
    "pachees": 25, "chhabbees": 26, "sattaees": 27, "atthaees": 28, "untees": 29, "tees": 30, "chalees": 40,
    "chaalis": 40, "pachaas": 50, "pachas": 50, "sattar": 70, "assi": 80, "nabbe": 90, "sau": 100,
    "hazaar": 1000, "hazar": 1000, "hajar": 1000, "hajaar": 1000,
    # Hindi (Devanagari)
    "एक": 1, "दो": 2, "तीन": 3, "चार": 4, "पांच": 5, "पाँच": 5, "छह": 6, "छः": 6, "छे": 6, "सात": 7, "आठ": 8,
    "नौ": 9, "दस": 10, "ग्यारह": 11, "बारह": 12, "तेरह": 13, "चौदह": 14, "पंद्रह": 15, "पन्द्रह": 15,
    "सोलह": 16, "सत्रह": 17, "अठारह": 18, "उन्नीस": 19, "बीस": 20, "पच्चीस": 25, "तीस": 30, "चालीस": 40,
    "पचास": 50, "साठ": 60, "सत्तर": 70, "अस्सी": 80, "नब्बे": 90, "सौ": 100, "हज़ार": 1000, "हजार": 1000,
    # Marathi
    "don": 2, "paach": 5, "saha": 6, "daha": 10, "vees": 20, "pannas": 50,
    "दोन": 2, "पाच": 5, "सहा": 6, "दहा": 10, "वीस": 20, "पन्नास": 50,
    # Gujarati
    "tran": 3, "chha": 6, "nav": 9, "એક": 1, "બે": 2, "ત્રણ": 3, "ચાર": 4, "પાંચ": 5, "છ": 6, "સાત": 7, "આઠ": 8,
    "નવ": 9, "દસ": 10, "વીસ": 20, "પચાસ": 50,
    # Tamil (romanised; the Tamil script table is built by _build_tamil_numbers)
    "onnu": 1, "ondru": 1, "rendu": 2, "moonu": 3, "naalu": 4, "anju": 5, "ainthu": 5, "aaru": 6, "ezhu": 7,
    "ettu": 8, "onbadhu": 9, "pathu": 10, "irubadhu": 20, "aimbadhu": 50, "ஆயிரம்": 1000,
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

#: Hindi 1-99: value, Devanagari spellings, then romanised spellings after "|". Hindi number names are irregular
#: (no "twenty-five" pattern), so they are tabulated; ``_romanised_variants`` adds the predictable spelling variants
#: on top. 60 has no romanised entry on purpose: "saath"/"sath" are homophone tokens (7 vs 60, see HOMOPHONE_TOKENS).
#: Decision: one table for both scripts over two hand-kept dicts, so a number cannot exist in one script only.
_HINDI_NUMBERS = """
1 एक | ek
2 दो | do
3 तीन | teen
4 चार | char chaar
5 पाँच पांच | paanch panch
6 छह छः छे छै | chhe chhah chheh
7 सात | saat
8 आठ | aath
9 नौ | nau
10 दस | das dus
11 ग्यारह ग्यारा | gyarah gyaarah gyara gyaara igyarah
12 बारह बारा | barah baarah baara
13 तेरह | terah
14 चौदह चौदा | chaudah chodah chauda
15 पंद्रह पन्द्रह पंद्रा | pandrah pandra pandhra
16 सोलह | solah
17 सत्रह सत्रा | satrah sattrah satra
18 अठारह अठारा | atharah athaarah athara attharah
19 उन्नीस उन्निस | unnees unnis unees
20 बीस | bees bis
21 इक्कीस | ikkees ikkis
22 बाईस बाइस | baees bais baais bayees
23 तेईस तेइस | teis teyees taees
24 चौबीस | chaubees chaubis choubees chobis chobees
25 पच्चीस पचीस | pachchees pachchis pachees pachis pacchees pacchis
26 छब्बीस | chhabbees chhabbis chabbis
27 सत्ताईस सत्ताइस | sattaees sattais satais
28 अट्ठाईस अट्ठाइस अठ्ठाईस अठाईस | atthaees atthais athaees athais
29 उनतीस उन्तीस | untees untis
30 तीस | tees
31 इकतीस इकत्तीस | iktees iktis ikattees
32 बत्तीस | battees battis
33 तैंतीस तेंतीस तैतीस | taintees taintis tentees tetees
34 चौंतीस चौतीस | chauntees chauntis chontees chautees
35 पैंतीस पैतीस | paintees paintis pentees pentis
36 छत्तीस | chhattees chhattis
37 सैंतीस सैतीस | saintees saintis sentees
38 अड़तीस | adtees adtis artees artis
39 उनतालीस उन्तालीस | untalees untalis untaalis
40 चालीस | chalees chaalis chalis chaalees
41 इकतालीस | iktalees iktalis iktaalis
42 बयालीस बियालीस | bayalees bayalis byalis biyalis
43 तैंतालीस तैतालीस तेतालीस | taintalees taintalis tetalis
44 चवालीस चौवालीस चौआलीस | chavalees chavalis chauvalis
45 पैंतालीस पैतालीस | paintalees paintalis pentalis
46 छियालीस छयालीस | chhiyalees chhiyalis
47 सैंतालीस सैतालीस | saintalees saintalis
48 अड़तालीस | adtalees adtalis artalis
49 उनचास उनन्चास | unchaas unchas
50 पचास | pachaas pachas
51 इक्यावन | ikyavan ekyavan
52 बावन | baavan bavan
53 तिरेपन तिरपन | tirepan tirpan
54 चौवन चौव्वन | chauvan chowan
55 पचपन | pachpan
56 छप्पन | chhappan
57 सत्तावन | sattavan
58 अट्ठावन अठावन | atthavan
59 उनसठ | unsath unsaath
60 साठ |
61 इकसठ | iksath
62 बासठ | baasath
63 तिरसठ तिरेसठ | tirsath tiresath
64 चौंसठ चौसठ | chaunsath chausath chonsath
65 पैंसठ पैसठ | painsath pensath
66 छियासठ | chhiyasath
67 सड़सठ सरसठ | sadsath sarsath
68 अड़सठ | adsath arsath
69 उनहत्तर | unhattar
70 सत्तर | sattar
71 इकहत्तर | ikhattar ikahattar
72 बहत्तर | bahattar behattar
73 तिहत्तर | tihattar
74 चौहत्तर | chauhattar
75 पचहत्तर | pachhattar pachattar
76 छिहत्तर छियत्तर | chhihattar
77 सतहत्तर सतत्तर | sathattar
78 अठहत्तर अठत्तर | athhattar athattar
79 उन्यासी उनासी | unyasi
80 अस्सी | assi
81 इक्यासी | ikyasi
82 बयासी बियासी | bayasi byasi
83 तिरासी | tirasi
84 चौरासी | chaurasi
85 पचासी | pachasi
86 छियासी | chhiyasi
87 सत्तासी | sattasi
88 अट्ठासी अठासी | atthasi
89 नवासी नव्वासी | navasi
90 नब्बे | nabbe
91 इक्यानवे इक्यानबे | ikyanve
92 बानवे बानबे | baanve
93 तिरानवे तिरानबे | tiranve
94 चौरानवे चौरानबे | chauranve
95 पचानवे पंचानवे पचानबे | pachanve
96 छियानवे छियानबे | chhiyanve
97 सत्तानवे सत्तानबे | sattanve
98 अट्ठानवे अट्ठानबे अठानवे | atthanve
99 निन्यानवे निन्यानबे | ninyanve ninanve
"""

#: Spellings never added as number words: frequent non-number words ("tin" a container, "tera" = your, "bara" =
#: big, "chai" = tea, "bas" = enough, "sat"/"no" English) and the homophone tokens that HOMOPHONE_TOKENS owns.
_NOT_NUMBER_WORDS = frozenset({"tin", "tera", "bara", "chai", "bas", "sat", "no", "na", "be", "sath", "saath",
                               "tis", "asi", "sola", "pent", "patti", "satta", "bata", "batti", "ties"})


def _romanised_variants(word: str) -> set[str]:
    """Common romanised spelling variants of a Hindi number word ("chaubees" -> "chaubis", "pachchees" -> "pachees").

    Rules: long vowels written short (ee -> i, aa -> a), a final "-is" written "-ees", aspirated or doubled consonants
    written single (chh -> ch, chch/cch -> ch, tth -> th, tt/bb/kk/pp/ss/nn -> single) and w/v interchanged. Two
    passes cover combinations ("chhabbees" -> "chabbis").

    Args:
        word: A romanised number word from ``_HINDI_NUMBERS``.

    Returns:
        The word and its variants (unfiltered; ``_build_hindi_numbers`` drops collisions).
    """
    rules = (("ee", "i"), ("aa", "a"), ("chh", "ch"), ("chch", "ch"), ("cch", "ch"), ("tth", "th"), ("tt", "t"),
             ("bb", "b"), ("kk", "k"), ("pp", "p"), ("ss", "s"), ("nn", "n"), ("w", "v"), ("v", "w"))
    out = {word}
    for _ in range(2):
        for w in list(out):
            for old, new in rules:
                if old in w:
                    out.add(w.replace(old, new))
            if w.endswith("is"):
                out.add(w[:-2] + "ees")
    return out


def _build_hindi_numbers() -> dict[str, int]:
    """Hindi number words 1-99 from ``_HINDI_NUMBERS``: both scripts, folded Devanagari and romanised variants.

    Generated variants are added only for 11-99 (1-10 are short words where a variant would collide with common
    Hindi or English words), only when at least 4 letters long, never for a word in ``_NOT_NUMBER_WORDS`` and never
    when the spelling already means another number.

    Returns:
        Mapping of spelling -> value.

    REQ: FR-07.
    """
    out: dict[str, int] = {}
    for line in _HINDI_NUMBERS.strip().splitlines():
        head, _, roman = line.partition("|")
        value_text, *native = head.split()
        value = int(value_text)
        for word in native:
            word = _nfc(word)
            out.setdefault(word, value)
            out.setdefault(_fold_devanagari(word), value)
        for word in roman.split():
            out.setdefault(word, value)
            if value < 11:
                continue
            for variant in sorted(_romanised_variants(word)):
                if len(variant) >= 4 and variant not in _NOT_NUMBER_WORDS:
                    out.setdefault(variant, value)
    return out


#: Tamil number building blocks. Formal and spoken forms are both listed because STT writes what it hears
#: ("ரெண்டு" as well as "இரண்டு").
_TAMIL_SIMPLE: dict[int, tuple[str, ...]] = {
    1: ("ஒன்று", "ஒண்ணு"), 2: ("இரண்டு", "ரெண்டு"), 3: ("மூன்று", "மூணு"), 4: ("நான்கு", "நாலு"),
    5: ("ஐந்து", "அஞ்சு"), 6: ("ஆறு",), 7: ("ஏழு",), 8: ("எட்டு",), 9: ("ஒன்பது", "ஒம்பது"), 10: ("பத்து",),
    11: ("பதினொன்று", "பதினொண்ணு"), 12: ("பன்னிரண்டு", "பன்னிரெண்டு", "பன்னெண்டு"),
    13: ("பதின்மூன்று", "பதிமூன்று", "பதின்மூணு", "பதிமூணு"), 14: ("பதினான்கு", "பதினாலு"),
    15: ("பதினைந்து", "பதினஞ்சு"), 16: ("பதினாறு",), 17: ("பதினேழு",), 18: ("பதினெட்டு",),
    19: ("பத்தொன்பது", "பத்தொம்பது"), 20: ("இருபது", "இருவது"), 30: ("முப்பது",), 40: ("நாற்பது",),
    50: ("ஐம்பது",), 60: ("அறுபது",), 70: ("எழுபது",), 80: ("எண்பது",), 90: ("தொண்ணூறு",), 100: ("நூறு",),
    # Hundreds matter for pack sizes said in words ("இருநூறு எம் எல்" = 200 ml).
    200: ("இருநூறு",), 300: ("முன்னூறு",), 400: ("நானூறு",), 500: ("ஐநூறு", "அஞ்ஞூறு"), 600: ("அறுநூறு",),
    700: ("எழுநூறு",), 800: ("எண்ணூறு",), 900: ("தொள்ளாயிரம்",),
}
#: Tens stems for compounds: the tens word without its final "து" ("இருபது" -> "இருப").
_TAMIL_TENS_STEMS: dict[int, str] = {20: "இருப", 30: "முப்ப", 40: "நாற்ப", 50: "ஐம்ப", 60: "அறுப", 70: "எழுப",
                                     80: "எண்ப"}
#: Sandhi endings joining a tens stem to a unit ("இருப" + "த்தைந்து" = "இருபத்தைந்து" 25), formal then spoken.
_TAMIL_UNIT_ENDINGS: dict[int, tuple[str, ...]] = {
    1: ("த்தொன்று", "த்தொண்ணு"), 2: ("த்திரண்டு", "த்திரெண்டு"), 3: ("த்துமூன்று", "த்திமூணு", "த்துமூணு"),
    4: ("த்துநான்கு", "த்திநாலு", "த்துநாலு"), 5: ("த்தைந்து", "த்தஞ்சு"), 6: ("த்தாறு",), 7: ("த்தேழு",),
    8: ("த்தெட்டு",), 9: ("த்தொன்பது", "த்தொம்பது"),
}
#: Romanised Tamil: plain words, plus tens stems and unit endings for joined forms ("irupathanju" 25).
_TAMIL_ROMAN: dict[str, int] = {
    "ondru": 1, "onnu": 1, "irandu": 2, "rendu": 2, "moondru": 3, "moonu": 3, "naangu": 4, "naalu": 4,
    "ainthu": 5, "anju": 5, "aaru": 6, "ezhu": 7, "yezhu": 7, "ettu": 8, "onbathu": 9, "onbadhu": 9,
    "ombathu": 9, "ombadhu": 9, "pathu": 10, "patthu": 10, "pathinonnu": 11, "padhinonnu": 11, "pannendu": 12,
    "pannirendu": 12, "pannirandu": 12, "pathimoonu": 13, "padhimoonu": 13, "pathinmoonu": 13, "pathinaalu": 14,
    "padhinaalu": 14, "pathinanju": 15, "padhinanju": 15, "pathinainthu": 15, "pathinaaru": 16, "padhinaaru": 16,
    "pathinezhu": 17, "padhinezhu": 17, "pathinettu": 18, "padhinettu": 18, "pathonbathu": 19, "pathombathu": 19,
    "irupathu": 20, "irubathu": 20, "irubadhu": 20, "iruvathu": 20, "muppathu": 30, "muppadhu": 30,
    "naarpathu": 40, "narpathu": 40, "naarpadhu": 40, "narpadhu": 40, "aimbathu": 50, "aimbadhu": 50,
    "arubathu": 60, "arubadhu": 60, "ezhubathu": 70, "ezhubadhu": 70, "enbathu": 80, "enbadhu": 80,
    "thonnooru": 90, "thonnuru": 90, "nooru": 100, "nuru": 100, "irunooru": 200, "munnooru": 300,
    "naanooru": 400, "ainooru": 500, "arunooru": 600, "ezhunooru": 700, "ennooru": 800,
}
_TAMIL_ROMAN_STEMS: dict[int, tuple[str, ...]] = {20: ("irupath", "irubath", "iruvath"), 30: ("muppath",),
                                                  40: ("naarpath", "narpath"), 50: ("aimbath",)}
_TAMIL_ROMAN_ENDINGS: dict[int, tuple[str, ...]] = {
    1: ("onnu",), 2: ("irendu", "irandu"), 3: ("imoonu", "umoonu"), 4: ("inaalu", "unaalu"), 5: ("anju", "ainthu"),
    6: ("aaru",), 7: ("ezhu",), 8: ("ettu",), 9: ("ombathu", "onbathu"),
}

#: Tamil combining tens written as a separate word before the unit ("இருபத்தி அஞ்சு" = 25, "irupathi onnu" = 21).
COMBINING_TENS: dict[str, int] = {
    **{_nfc(stem + ending): tens for tens, stem in _TAMIL_TENS_STEMS.items() for ending in ("த்தி", "த்து")},
    **{stem + "i": tens for tens, stems in _TAMIL_ROMAN_STEMS.items() for stem in stems},
}


def _build_tamil_numbers() -> dict[str, int]:
    """Tamil number words 1-99 and 100 in Tamil script and romanised, formal and spoken forms.

    Compounds are generated from a tens stem plus a sandhi ending, which is how Tamil forms 21-99
    ("இருப" + "த்தைந்து" = இருபத்தைந்து 25; "நாற்ப" + "த்தொன்று" = நாற்பத்தொன்று 41).

    Returns:
        Mapping of spelling -> value.

    REQ: FR-07, FR-03.
    """
    out: dict[str, int] = {}
    for value, words in _TAMIL_SIMPLE.items():
        for word in words:
            out.setdefault(_nfc(word), value)
    for tens, stem in _TAMIL_TENS_STEMS.items():
        for unit, endings in _TAMIL_UNIT_ENDINGS.items():
            for ending in endings:
                out.setdefault(_nfc(stem + ending), tens + unit)
    out.update({word: value for word, value in _TAMIL_ROMAN.items() if word not in out})
    for tens, stems in _TAMIL_ROMAN_STEMS.items():
        for stem in stems:
            for unit, endings in _TAMIL_ROMAN_ENDINGS.items():
                for ending in endings:
                    out.setdefault(stem + ending, tens + unit)
    return out


for _word, _value in {**_build_hindi_numbers(), **_build_tamil_numbers(), **COMBINING_TENS}.items():
    # Decision: the hand-written entries above win on a clash, so a generated spelling can never change an
    # existing meaning (for example the Gujarati and Marathi words that share a spelling with a Hindi one).
    NUMBER_WORDS.setdefault(_word, _value)
NUMBER_WORDS = {_nfc(word): value for word, value in NUMBER_WORDS.items()}

#: English tens and units that combine into one number ("twenty five", "twenty-five").
#: Decision: only English words combine this way, because Hindi has a separate word for every number to 99, so
#: "bees paanch" is two numbers (a range or a pack and a count), never 25.
ENGLISH_TENS: dict[str, int] = {"twenty": 20, "thirty": 30, "forty": 40, "fifty": 50, "sixty": 60, "seventy": 70,
                                "eighty": 80, "ninety": 90}
ENGLISH_UNITS: dict[str, int] = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7,
                                 "eight": 8, "nine": 9}
#: Multipliers: "paanch sau" = 500, "ek hazaar" = 1000, "sava sau" = 125, "paune do sau" = 175.
MULTIPLIER_WORDS: dict[str, int] = {_nfc(word): value for word, value in {
    "sau": 100, "सौ": 100, "hundred": 100, "நூறு": 100, "hazaar": 1000, "hazar": 1000, "hajar": 1000,
    "hajaar": 1000, "हज़ार": 1000, "हजार": 1000, "thousand": 1000, "ஆயிரம்": 1000}.items()}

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

def _with_folded_keys(table: dict[str, Fraction]) -> dict[str, Fraction]:
    """NFC keys plus their folded Devanagari spellings ("डेढ़" and "डेढ"), so either STT spelling matches.

    Args:
        table: Word -> value as typed in this module.

    Returns:
        The table with NFC keys and folded duplicates.
    """
    out = {_nfc(word): value for word, value in table.items()}
    out.update({_fold_devanagari(word): value for word, value in list(out.items())})
    return out


#: Tamil "அரை" (half), "ஒன்றரை" (one and a half) and "இரண்டரை" (two and a half) serve both quantities ("அரை கிலோ")
#: and durations ("அரை மணி நேரம்" = half an hour).
FRACTION_WORDS: dict[str, Fraction] = _with_folded_keys({
    "aadha": Fraction(1, 2), "adha": Fraction(1, 2), "aadhe": Fraction(1, 2), "adhe": Fraction(1, 2),
    "आधा": Fraction(1, 2), "आधे": Fraction(1, 2), "half": Fraction(1, 2), "dedh": Fraction(3, 2),
    "deadh": Fraction(3, 2), "डेढ़": Fraction(3, 2), "dhai": Fraction(5, 2), "dhaai": Fraction(5, 2),
    "ढाई": Fraction(5, 2), "அரை": Fraction(1, 2), "ஒன்றரை": Fraction(3, 2), "ஒண்ணரை": Fraction(3, 2),
    "இரண்டரை": Fraction(5, 2), "ரெண்டரை": Fraction(5, 2)})
#: Tamil fuses "and a half" onto a number: the word minus its final "ு" plus "ரை" ("அஞ்சு" -> "அஞ்சரை" = 5 1/2),
#: which is how half-hours are said ("அஞ்சரை மணிக்கு" = 5:30).
FRACTION_WORDS.update({_nfc(word[:-1] + "ரை"): value + Fraction(1, 2) for value, words in _TAMIL_SIMPLE.items()
                       if value <= 12 for word in words if word.endswith("ு")})
#: "sawa N" = N + 1/4, "saadhe N" = N + 1/2, "paune N" = N - 1/4; before a multiplier the N may be left out
#: ("sava sau" = 1 1/4 x 100 = 125).
FRACTION_PREFIX: dict[str, Fraction] = _with_folded_keys({
    "sawa": Fraction(1, 4), "sava": Fraction(1, 4), "सवा": Fraction(1, 4), "saadhe": Fraction(1, 2),
    "sadhe": Fraction(1, 2), "saade": Fraction(1, 2), "साढ़े": Fraction(1, 2), "paune": Fraction(-1, 4),
    "pone": Fraction(-1, 4), "पौने": Fraction(-1, 4)})
DOZEN_WORDS = {"darjan", "darzan", "dozen", "दर्जन"}

#: Words meaning one selling unit (accepted for the SKU's own unit; decision D21).
SINGLE_UNIT_WORDS = {"piece", "pieces", "pc", "pcs", "peace", "nag", "bottle", "bottles", "botal", "pack", "packs",
                     "packet", "packets", "pouch", "pouches", "jar", "can", "sachet", "sachets", "unit", "units",
                     "पीस", "पैकेट", "बोतल", "पाउच", "नग", "पैक", "பீஸ்", "பாக்கெட்", "ಪೀಸ್", "పీస్", "ପିସ୍"}
#: Words meaning several selling units with NO conversion data anywhere (I4): always clarified.
#: "dabba" is here because it can mean a box of many bottles; never guess (E06).
MULTI_UNIT_WORDS = {_nfc(word) for word in (
    "box", "boxes", "case", "cases", "carton", "cartons", "peti", "petis", "crate", "crates", "dabba", "dabbe", "dibba",
    "bundle", "बॉक्स", "डिब्बा", "डब्बा", "पेटी", "कार्टन", "பெட்டி", "dibbe", "dibbon", "dabbon", "petiyan", "ladi",
    "strip", "strips", "डिब्बे", "डब्बे", "डिब्बों", "पेटियाँ", "पेटियां", "लड़ी", "लड़ियाँ", "पेटियों", "பெட்டிகள்")}
#: Plural and oblique forms are as ambiguous as the base word ("दस डिब्बे", "3 petiyan", "masala oats ki 2 ladi"),
#: so multi-unit words are also matched by stem (``is_multi_unit_word``).
#: Decision: stems over listing every inflection, because Hindi and Tamil inflect these nouns freely and a missed
#: form silently turns ten boxes into ten pieces (I4).
_MULTI_UNIT_LATIN = re.compile(r"box(es|on)?|cartoo?ns?|cases?|crates?|bundles?|outers?|strips?"
                               r"|pett?i(s|ya|yan|yaan|yon|yo)?|dabb(a|e|i|on|iya|iyan|iyon)|dibb(a|e|i|on|iya|iyan|iyon)"
                               r"|lad(i|iya|iyan|iyaan|iyon)|lar(i|iyan|iyon)")
#: Devanagari stems, compared after folding (no nukta, anusvara for chandrabindu).
_MULTI_UNIT_DEVANAGARI = tuple(_fold_devanagari(_nfc(stem)) for stem in (
    "डिब्ब", "डब्ब", "पेटी", "पेटि", "लड़ी", "लड़ि", "बॉक्स", "बोक्स", "कार्टन", "कार्टून", "क्रेट", "स्ट्रिप", "बंडल", "खोका",
    "खोके", "बक्सा", "बक्से"))
#: Stems in the other scripts, matched anywhere in the word ("அட்டைப்பெட்டி" = carton contains "பெட்டி").
_MULTI_UNIT_OTHER = tuple(_nfc(stem) for stem in (
    "பெட்டி", "டப்பா", "கார்டன்", "கார்ட்டன்", "ஸ்ட்ரிப்", "పెట్టె", "డబ్బా", "బాక్స్", "కార్టన్", "ಪೆಟ್ಟಿಗೆ", "ಡಬ್ಬ",
    "ಬಾಕ್ಸ್", "പെട്ടി", "ബോക്സ്", "বাক্স", "বক্স", "কার্টন", "બોક્સ", "ડબ્બ", "પેટી", "ખોખ", "ବାକ୍ସ", "ପେଟି"))
#: Measure units: a number followed by one of these is a PACK SIZE or a volume, never a count. Native-script
#: spellings cover pack sizes said in words ("पाँच सौ एम एल", "இருநூறு மில்லி").
MEASURE_UNITS = {_nfc(word): unit for word, unit in {
    "ml": "ml", "मिली": "ml", "l": "litre", "lt": "litre", "ltr": "litre", "litre": "litre", "liter": "litre",
    "litres": "litre", "liters": "litre", "लीटर": "litre", "g": "g", "gm": "g", "gram": "g", "grams": "g",
    "ग्राम": "g", "kg": "kg", "kilo": "kg", "किलो": "kg",
    # English spellings
    "mls": "ml", "millilitre": "ml", "milliliter": "ml", "millilitres": "ml", "milliliters": "ml", "ltrs": "litre",
    "lts": "litre", "litr": "litre", "gms": "g", "grm": "g", "kgs": "kg", "kilos": "kg", "kilogram": "kg",
    "kilograms": "kg",
    # Hindi and Marathi
    "एमएल": "ml", "मि.ली": "ml", "मिलीलीटर": "ml", "मिलीलिटर": "ml", "लिटर": "litre", "लीटर्स": "litre",
    "ग्रा": "g", "केजी": "kg", "किग्रा": "kg", "किलोग्राम": "kg",
    # Tamil
    "மில்லி": "ml", "மிலி": "ml", "மி.லி": "ml", "எம்எல்": "ml", "மில்லிலிட்டர்": "ml", "லிட்டர்": "litre",
    "லீட்டர்": "litre", "கிராம்": "g", "கிலோ": "kg",
    # Telugu, Kannada, Malayalam
    "మిల్లీ": "ml", "మి.లీ": "ml", "ఎంఎల్": "ml", "లీటర్": "litre", "లీటరు": "litre", "గ్రాము": "g",
    "గ్రాములు": "g", "కిలో": "kg", "ಮಿಲಿ": "ml", "ಎಂಎಲ್": "ml", "ಲೀಟರ್": "litre", "ಗ್ರಾಂ": "g", "ಕೆಜಿ": "kg",
    "ಕಿಲೋ": "kg", "മില്ലി": "ml", "എംഎൽ": "ml", "ലിറ്റർ": "litre", "ഗ്രാം": "g", "കിലോ": "kg",
    # Bengali, Assamese, Gujarati, Odia
    "মিলি": "ml", "এমএল": "ml", "লিটার": "litre", "লিটাৰ": "litre", "গ্রাম": "g", "কেজি": "kg", "কিলো": "kg",
    "મિલી": "ml", "એમએલ": "ml", "લીટર": "litre", "લિટર": "litre", "ગ્રામ": "g", "કિલો": "kg", "ମିଲି": "ml",
    "ଏମଏଲ": "ml", "ଲିଟର": "litre", "ଗ୍ରାମ": "g", "କିଲୋ": "kg"}.items()}
#: Unit abbreviations that STT writes as two words ("पाँच सौ एम एल"); ``_quantity_tokens`` joins them.
_SPLIT_UNITS = {(_nfc(a), _nfc(b)): _nfc(a + b) for a, b in (
    ("एम", "एल"), ("मि", "ली"), ("எம்", "எல்"), ("ఎం", "ఎల్"), ("ಎಂ", "ಎಲ್"), ("എം", "എൽ"), ("এম", "এল"),
    ("એમ", "એલ"), ("ଏମ", "ଏଲ"), ("m", "l"))}
#: Words that mark a self-repair: the value after them wins (I10).
REPAIR_MARKERS = {"nahi", "nahin", "नहीं", "नही", "no", "sorry", "matlab", "मतलब", "galat", "गलत", "actually",
                  "illa", "இல்லை", "kaadu", "కాదు", "alla", "ಅಲ್ಲ", "nako", "नको", "na"}
#: Verb stems before an imperative "do"/"दो" ("bhej do" = send, "kar do" = make it): there "do" is NOT 2.
#: Decision: context rules instead of dropping "do", because "do packet" (2 packets) is very common.
IMPERATIVE_STEMS = {"bhej", "de", "kar", "rakh", "likh", "bata", "daal", "dal", "bhijwa", "mangwa", "bol", "dikha",
                    "le", "chala", "laga", "add", "confirm", "cancel", "hata", "jod", "bana", "bhar",
                    "भेज", "दे", "कर", "रख", "लिख", "बता", "डाल", "भिजवा", "मंगवा", "बोल", "ले", "हटा", "जोड़"}
#: Hindi auxiliaries after "padi"/"pade" ("5 bottle padi hai" = five bottles are lying there): then "padi" is not
#: the Telugu number 10.
_AUXILIARIES = {"hai", "hain", "he", "hui", "huyi", "hue", "thi", "the", "tha", "rahi", "rehti", "hogi", "hoga",
                "है", "हैं", "थी", "हुई"}
#: A number followed by one of these is money or a percentage, not a quantity.
MONEY_WORDS = {"percent", "%", "pct", "rupaye", "rupay", "rupees", "rs", "₹", "paise", "takka", "रुपये", "रुपए", "प्रतिशत",
               "टका", "ரூபாய்"}
#: A number followed by one of these is a time ("ek minute", "5 baje"), not a quantity.
TIME_WORDS = {"minute", "minutes", "min", "minit", "second", "seconds", "sec", "ghanta", "ghante", "baje", "bajey",
              "din", "hafta", "hafte", "mahina", "mahine", "pm", "am", "o'clock", "मिनट", "सेकंड", "घंटा", "घंटे",
              "बजे", "दिन", "हफ्ते", "महीने"}
#: Change words: "set" replaces the cart quantity, "add" increases it (I10: set and add are distinct).
#: Tamil: மொத்தம் ("total") and the stem ஆக்கு- ("make it", see _SET_STEMS) set; இன்னும் / மேலும் ("more") add.
SET_WORDS = {"kar", "karo", "kardo", "kijiye", "make", "total", "set", "change", "badal", "कर", "करो", "कीजिए", "kul",
             "कुल", "மொத்தம்"}
ADD_WORDS = {"aur", "और", "more", "extra", "add", "plus", "jod", "जोड़", "இன்னும்", "மேலும்"}
_SET_STEMS = ("ஆக்", "மொத்த")
#: "N kam karo" / "N ghata do" / "5 less": reduce the line BY N (action "subtract"; the caller computes current - N).
#: "kam se kam" ("at least") is excluded in ``_is_subtract``.
SUBTRACT_AFTER_WORDS = {"kam", "कम", "ghata", "ghatao", "ghatado", "ghataiye", "घटा", "घटाओ", "घटाइए", "less", "fewer"}
_SUBTRACT_STEMS = ("குறை",)  # Tamil: "5 குறைங்க", "5 குறைச்சுடுங்க" (reduce by 5)
_REDUCE_VERBS = {"reduce", "decrease", "cut", "lower", "minus", "ghatao", "ghata", "घटाओ"}
#: Words between two numbers that make them a range ("10 to 12", "das se barah", "10-12").
RANGE_CONNECTORS = {"-", "to", "se", "से", "till"}
#: Words between two numbers that make them alternatives ("15 ya 20", "15 or 20", "பத்து அல்லது பதினைந்து").
ALTERNATIVE_CONNECTORS = {"ya", "yaa", "या", "or", "athva", "athava", "अथवा", "அல்லது", "లేదా", "ಅಥವಾ", "അല്ലെങ്കിൽ", "বা",
                          "অথবা", "କିମ୍ବା"}
#: Nouns that turn a number into an idiom, not a quantity: "ek baat" (one thing), "ek kaam karo" (do one thing),
#: "ek baar" (once), "do cheez" (two things), "one more thing", "ek number" (excellent).
IDIOM_NOUNS = {_nfc(word) for word in (
    "cheez", "chiz", "cheej", "chij", "cheeze", "cheezein", "चीज़", "चीज", "चीज़ें", "चीजें", "baat", "baaten", "baatein",
    "बात", "बातें", "kaam", "काम", "baar", "बार", "times", "sawal", "sawaal", "saval", "savaal", "सवाल", "question",
    "questions", "thing", "things", "moment", "request", "number", "nambar", "नंबर", "dam", "tarah", "तरह")}
#: "one" after one of these is a pronoun ("the small one", "that one", "the 500 ml one"), not the number 1.
_ONE_PRONOUN_PRECEDERS = {"the", "that", "this", "which", "other", "another", "same", "big", "bigger", "biggest",
                          "small", "smaller", "smallest", "large", "larger", "medium", "new", "old", "first", "last",
                          "next", "previous", "each", "every", "any", "no", "some", "plain", "regular", "normal",
                          "usual", "cheaper", "costlier", "jasmine", "masala", "gold", "active"}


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
        reason: ``MULTI_UNIT``, ``RANGE``, ``FRACTION``, ``HOMOPHONE``, ``NO_NUMBER``, ``MEASURE_ONLY`` or None.
        alternatives: Candidate values for a two-option question: the homophone's numbers, or (low, high) for a
            ``RANGE`` ("das barah" -> (10, 12); "15 ya 20" -> (15, 20)).
        self_repair: True when a correction marker preceded the winning value.
        action_hint: ``"add"``, ``"set"``, ``"subtract"`` (reduce the line by ``value``: "5 kam kar do") or None.
        confusable: True when the value is one of a confusable pair (15/50 ...).
        extras: Free-form diagnostics for logs.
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


def _quantity_tokens(text: str) -> list[str]:
    """Tokens for quantity parsing: ``tokens(normalise(text))`` plus splits that only matter for numbers.

    "1,000" keeps its thousands separator out of the way (``normalise`` would split it into 1 and 000);
    "twenty-five" becomes "twenty five"; "10-12" (which ``normalise`` turns into "10 -12") becomes "10 - 12", so a
    hyphen next to digits can act as a range connector.
    Decision: a quantity-only tokeniser over changing ``normalise``, because the whole codebase relies on
    ``normalise`` and ``tokens`` keeping their current output.

    Args:
        text: Raw utterance.

    Returns:
        Tokens.
    """
    raw = re.sub(r"(?<=\d),(?=\d{3}(?!\d))", "", text)
    out: list[str] = []
    for tok in tokens(normalise(raw)):
        if len(tok) > 1 and re.search(r"[-–—]", tok):
            parts = [part.strip(".") for part in re.split(r"([-–—])", tok)]
            for k, part in enumerate(parts):
                if part in {"-", "–", "—"}:
                    before = parts[k - 1] if k else (out[-1] if out else "")
                    after = parts[k + 1] if k + 1 < len(parts) else ""
                    if before[-1:].isdigit() or after[:1].isdigit():
                        out.append("-")  # "10 - 12": a range connector; "twenty-five" just splits
                elif part:
                    out.append(part)
        else:
            out.append(tok)
    joined: list[str] = []
    k = 0
    while k < len(out):
        pair = (out[k], out[k + 1]) if k + 1 < len(out) else None
        if pair in _SPLIT_UNITS:
            joined.append(_SPLIT_UNITS[pair])  # "एम एल" -> "एमएल", a measure unit
            k += 2
        else:
            joined.append(out[k])
            k += 1
    return joined


def is_multi_unit_word(tok: str) -> bool:
    """True for a word meaning several selling units, in any inflection ("डिब्बे", "dibbon", "petiyan", "boxes").

    Single-unit words (bottle, packet, piece, pouch, jar) are never multi-unit. "பெட்டிக்கடை" (a small shop) is not a
    box.

    Args:
        tok: One normalised token.

    Returns:
        Whether the token is a box, case, carton, crate, peti, dabba, ladi or strip word.

    REQ: I4, E06, S5, CS07.
    """
    if tok in MULTI_UNIT_WORDS:
        return True
    if tok in SINGLE_UNIT_WORDS or not tok:
        return False
    if tok.isascii():
        return bool(_MULTI_UNIT_LATIN.fullmatch(tok))
    if "கடை" in tok:
        return False
    folded = _fold_devanagari(tok)
    return folded.startswith(_MULTI_UNIT_DEVANAGARI) or any(stem in tok for stem in _MULTI_UNIT_OTHER)


def _num(tok: str) -> Fraction | None:
    """Value of a single token: digits ("15", "2.5"), a number word or a fraction word.

    Also accepts a folded Devanagari spelling (अडतीस for अड़तीस) and a Bengali/Assamese number with a classifier
    suffix ("দহটা" = 10 pieces, "পাঁচটা" = 5).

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
    folded = _fold_devanagari(tok)
    if folded != tok and folded in NUMBER_WORDS:
        return Fraction(NUMBER_WORDS[folded])
    if len(tok) > 2 and tok[-2:] in ("টা", "টি", "টো") and tok[:-2] in NUMBER_WORDS:
        return Fraction(NUMBER_WORDS[tok[:-2]])
    return None


def _is_non_number_use(toks: list[str], i: int) -> bool:
    """True when the number word at ``toks[i]`` is used as an ordinary word, not as a number.

    Rules: the imperative "do"/"दो" ("bhej do", "kar do", a final "do", "do na"); "padi"/"pade" as the Hindi verb
    ("5 bottle padi hai"), not the Telugu 10; "one" as a pronoun after an article or adjective ("5 of the small
    one", "that one", "the 500 ml one").

    Args:
        toks: Tokens.
        i: Index of the token to check.

    Returns:
        Whether to skip the token as a number.
    """
    tok = toks[i]
    prev = toks[i - 1] if i > 0 else ""
    nxt = toks[i + 1] if i + 1 < len(toks) else ""
    if tok in ("do", "दो"):
        return prev in IMPERATIVE_STEMS or not nxt or nxt in {"you", "we", "not", "they", "na", "ji", "please",
                                                               "yaar"}
    if tok == "padi":
        return nxt in _AUXILIARIES or prev in SINGLE_UNIT_WORDS or _num(prev) is not None
    if tok == "one":
        return prev in _ONE_PRONOUN_PRECEDERS or prev in MEASURE_UNITS
    return False


def _is_idiom(toks: list[str], value: Fraction, j: int) -> bool:
    """True when the number phrase that ends before ``toks[j]`` is part of an idiom, not a quantity.

    "ek baat" / "ek kaam karo" / "ek baar" / "one thing" / "one more thing" / "ek aur cheez" / "ek number" are not
    quantities, while "ek aur bhej do" (one more) still is. "ek saath" ("together") is also an idiom, not the
    homophone of 7 or 60.

    Args:
        toks: Tokens.
        value: The number just read.
        j: Index of the token after the number phrase.

    Returns:
        Whether the number must be ignored.

    REQ: FR-07.
    """
    nxt = toks[j] if j < len(toks) else ""
    after = toks[j + 1] if j + 1 < len(toks) else ""
    if nxt in IDIOM_NOUNS or (nxt in {"aur", "और", "more"} and after in IDIOM_NOUNS):
        return True
    return value == 1 and nxt in {"saath", "sath", "साथ"}


def _range_between(toks: list[str], first: tuple[int, int, Fraction],
                   second: tuple[int, int, Fraction]) -> tuple[int, int] | None:
    """The two-option pair when two counts form a range ("das barah", "10-12") or alternatives ("15 ya 20").

    Ranges (adjacent counts, or joined by "-", "to", "se"): only when low < high <= max(2 x low, low + 10), so a
    pack size followed by a count ("50 10") is not a range. Alternatives (joined by "ya"/"or"): any two different
    whole counts, because the retailer explicitly offered two values.
    Decision: clarify over picking either end, because the workbook rule is never to infer a quantity (CS11).

    Args:
        toks: Tokens.
        first: (start, end, value) of the earlier count.
        second: (start, end, value) of the later count.

    Returns:
        (low, high), or None when the two counts are not a range.

    REQ: CS11, FR-07.
    """
    gap = [t for t in toks[first[1]:second[0]] if t not in SINGLE_UNIT_WORDS]
    low, high = first[2], second[2]
    if low.denominator != 1 or high.denominator != 1 or low <= 0 or high <= 0:
        return None
    if len(gap) == 1 and gap[0] in ALTERNATIVE_CONNECTORS:
        return (int(min(low, high)), int(max(low, high))) if low != high else None
    if not gap or (len(gap) == 1 and gap[0] in RANGE_CONNECTORS):
        if low < high <= max(2 * low, low + 10):
            return int(low), int(high)
    return None


def _is_subtract(toks: list[str], counts: list[tuple[int, int, Fraction]]) -> bool:
    """True when a count is a reduction ("5 kam karo", "5 kam kar do", "5 ghata do", "reduce by 5", "5 less").

    "kam se kam 10" ("at least 10") and "10 se kam" ("less than 10") are not reductions.

    Args:
        toks: Tokens.
        counts: (start, end, value) of every count.

    Returns:
        Whether the action is "subtract".

    REQ: S4, I10.
    """
    for start, end, _ in counts:
        nxt = toks[end] if end < len(toks) else ""
        after = toks[end + 1] if end + 1 < len(toks) else ""
        prev = toks[start - 1] if start > 0 else ""
        if nxt in SUBTRACT_AFTER_WORDS and not (nxt in {"kam", "कम"} and after in {"se", "से"}):
            return True
        if nxt.startswith(_SUBTRACT_STEMS):
            return True
        if prev == "minus" or (prev == "by" and any(t in _REDUCE_VERBS for t in toks[:start])):
            return True
    return False


def _read_number(toks: list[str], i: int) -> tuple[Fraction, int] | None:
    """Read one spoken number phrase starting at ``toks[i]``.

    Handles a plain number ("15", "pachchees", "இருபத்தைந்து"), English tens + unit ("twenty five"), Tamil
    combining tens + unit ("இருபத்தி அஞ்சு"), fraction prefixes ("saadhe teen" = 3 1/2, "sava sau" = 125,
    "paune do sau" = 175), one multiplier ("paanch sau", "ek hazaar", "dedh hazaar" = 1500) and dozens
    ("ek darjan", "sawa darjan" = 15, "half a dozen" = 6, "a dozen" = 12).
    Decision: one multiplier per phrase, no additive chains such as "paanch sau pandrah", because a retailer who
    says that means a 500 ml pack and 15 pieces far more often than 515 pieces.

    Args:
        toks: Tokens.
        i: Start index.

    Returns:
        (value, index after the phrase), or None when no number starts here.

    REQ: FR-07, E07, E08.
    """
    n = len(toks)
    tok = toks[i]
    nxt = toks[i + 1] if i + 1 < n else ""
    prefix = FRACTION_PREFIX.get(tok)
    if prefix is not None:
        if nxt in MULTIPLIER_WORDS or nxt in DOZEN_WORDS:
            value, j = 1 + prefix, i + 1  # "sava sau": the one is implied
        elif nxt and _num(nxt) is not None:
            value, j = _num(nxt) + prefix, i + 2  # "saadhe teen", "paune do (sau)"
        else:
            return None
    elif tok in ("a", "an") and (nxt in DOZEN_WORDS or nxt in MULTIPLIER_WORDS):
        value, j = Fraction(1), i + 1  # "a dozen", "a hundred"
    else:
        base = _num(tok)
        if base is None:
            return None
        value, j = base, i + 1
        if tok in ENGLISH_TENS and j < n and toks[j] in ENGLISH_UNITS:
            value += ENGLISH_UNITS[toks[j]]  # "twenty five"
            j += 1
        elif tok in COMBINING_TENS and j < n:
            unit = _num(toks[j])
            if unit is not None and unit.denominator == 1 and 1 <= unit <= 9:
                value += unit  # "இருபத்தி அஞ்சு", "irupathi onnu"
                j += 1
    if j + 1 < n and toks[j] in ("a", "an") and (toks[j + 1] in DOZEN_WORDS or toks[j + 1] in MULTIPLIER_WORDS):
        j += 1  # "half a dozen"
    if j < n and toks[j] in MULTIPLIER_WORDS and tok not in MULTIPLIER_WORDS:
        value *= MULTIPLIER_WORDS[toks[j]]
        j += 1
    if j < n and toks[j] in DOZEN_WORDS and tok not in DOZEN_WORDS:
        value *= 12
        j += 1
    return value, j


def read_number(toks: list[str], i: int) -> tuple[Fraction, int] | None:
    """Read one spoken number phrase at ``toks[i]`` for other deterministic parsers (callback durations).

    Same rules as the quantity reader: "aadhe" = 1/2, "dedh" = 3/2, "saadhe teen" = 7/2, "paune do" = 7/4,
    "pandrah" = 15, "இருபத்தைந்து" = 25. Context rules (imperative "do", idioms) are NOT applied here, because the
    caller has already found the unit word that follows the phrase ("dedh ghante").
    Decision: share the reader over a second number table in ``callback_time``, so "aadhe ghante" and "aadha
    darjan" can never disagree about what "aadhe" means.

    Args:
        toks: Tokens from ``tokens(normalise(text))``.
        i: Start index.

    Returns:
        (value, index after the phrase), or None when no number starts at ``i``.

    REQ: FR-07, E38.
    """
    return _read_number(toks, i) if 0 <= i < len(toks) else None


def parse_quantity(text: str) -> QuantityParse:
    """Parse the quantity a retailer states in one utterance.

    Rules, in order: pack sizes and volumes (a number followed by ml, litre, g or kg) are measures, not counts;
    a number followed by a time or money word is not a count; idioms ("ek baat", "one more thing") are not counts;
    number phrases are read by ``_read_number`` ("paanch sau", "twenty five", "sava sau", "ek hazaar"); after a
    self-repair marker the last value wins (I10); a homophone token yields a clarification with alternatives
    (E09); a multi-unit word yields a clarification (I4); two counts that form a range or alternatives ("das
    barah", "15 ya 20") yield a two-option clarification (CS11); a non-integer count on piece units yields a
    clarification (E08). "N kam karo" sets ``action_hint`` to "subtract" (S4).

    Args:
        text: The raw utterance.

    Returns:
        The parse.
    """
    toks = _quantity_tokens(text)
    counts: list[tuple[int, int, Fraction]] = []  # (first token, token after the phrase, value)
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
        if unit_kind != "multi" and is_multi_unit_word(tok):
            unit_word, unit_kind = tok, "multi"
        elif tok in SINGLE_UNIT_WORDS and unit_kind == "none":
            unit_word, unit_kind = tok, "single"
        if _is_non_number_use(toks, i):
            i += 1
            continue
        read = _read_number(toks, i)
        if read is None:
            i += 1
            continue
        val, j = read
        nxt = toks[j] if j < len(toks) else ""
        if nxt in TIME_WORDS or nxt in MONEY_WORDS:
            # "ek minute", "5 baje", "100 rupaye": a time or money, never a quantity (CS08). A count just before
            # it that forms a range with it belongs to the same phrase ("do teen din" = in two or three days).
            if counts and _range_between(toks, counts[-1], (i, j, val)) is not None:
                counts.pop()
            i = j + 1
            continue
        if _is_idiom(toks, val, j):
            i = j + 1
            continue
        if nxt in MEASURE_UNITS:
            measures.append((val, MEASURE_UNITS[nxt]))  # a pack size / volume
            i = j + 1
            continue
        if counts and counts[-1][1] == i and counts[-1][2] == 1 and toks[counts[-1][0]] in {"ek", "एक", "one"} \
                and val > 2:
            counts.pop()  # "ek 10 packet": "ek" is the article "a", not a "1 or 10" range
        counts.append((i, j, val))
        i = j
    if not counts and any(t in DOZEN_WORDS for t in toks):
        at = toks.index(next(t for t in toks if t in DOZEN_WORDS))
        counts.append((at, at + 1, Fraction(12)))
    words = set(toks)
    if _is_subtract(toks, counts):
        action: str | None = "subtract"
    elif words & ADD_WORDS:
        action = "add"
    elif words & SET_WORDS or any(w.startswith(_SET_STEMS) for w in words):
        action = "set"
    else:
        action = None
    mentions = tuple(v for _, _, v in counts)
    self_repair = repair_at >= 0 and any(start > repair_at for start, _, _ in counts)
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
    # Only the counts after a self-repair can form a range: "das barah, nahi pandrah" is 15 (I10).
    active = [c for c in counts if c[0] > repair_at] if self_repair else counts
    pairs = [_range_between(toks, a, b) for a, b in zip(active, active[1:], strict=False)]
    ranges = [pair for pair in pairs if pair is not None]
    if ranges:
        return QuantityParse(needs_clarification=True, reason="RANGE", alternatives=ranges[-1], **base)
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


#: "pichhli baar jitna / jaisa / ki tarah", "last time jitna", "same as last time", "wahi jitna", "पिछली बार जैसा",
#: "போன தடவை மாதிரி". A bare statement about the past ("pichhli baar 10 liye the") never matches: an amount word
#: ("jitna", "jaisa", "same") must be present.
_SAME_AS_LAST = re.compile(
    r"\b(pichhli|pichli|pichhle|pichle|last) (baar|bar|time|dafa|order)( ke| ki| wale| wala| wali)?"
    r" (jitna|jitne|jitni|jaisa|jaise|jaisi|ki tarah|ke jaisa|wali quantity|vali quantity)\b"
    r"|\bsame (as|like) (last|before|previous|pichhli|pichli)\b|\bsame (quantity|qty) as\b"
    r"|\b(wahi|vahi|wohi) (jitna|jitne|jitni|quantity|qty)\b"
    + "|" + _nfc("(पिछली|पिछले) (बार|दफा|ऑर्डर) (के |की |वाले |वाली )?(जितना|जितने|जितनी|जैसा|जैसे|जैसी|की तरह)")
    + "|" + _nfc("वही (जितना|जितने|जितनी)") + "|போன (தடவை|முறை) (மாதிரி|அளவு|போல)")


def is_same_as_last_time(text: str) -> bool:
    """True for "pichhli baar jitna" / "same as last time" (E11): use the last-order quantity, then confirm it.

    Also "pichhli baar jaisa", "last time jitna", "पिछली बार जैसा", "wahi jitna" and Tamil "போன தடவை மாதிரி".

    Args:
        text: Utterance.

    Returns:
        Whether the retailer asked for the last quantity.

    REQ: E11, E12.
    """
    return bool(_SAME_AS_LAST.search(normalise(text)))


#: Words between two numbers that mark the first as the value being replaced: "6 ki jagah 3", "6 nahi 3",
#: "6 mat bhejo, 3 bhejo", "6 ke badle 3". Decision: a closed word list over the LLM, because the routing of the new
#: number (the open offer or a cart line) depends only on which number is replaced, which code can then match.
_REPLACED_MARKERS = {_nfc(word) for word in (
    "jagah", "jageh", "jgah", "जगह", "badle", "badley", "बदले", "nahi", "nahin", "nai", "नहीं", "नही", "mat", "मत",
    "na", "ना", "பதிலா", "பதிலாக", "வேண்டாம்", "బదులు", "ಬದಲು", "പകരം", "ऐवजी", "બદલે", "বদলে", "ବଦଳରେ")}
#: English markers whose number AFTER them is the replaced one: "3 instead of 6", "3 rather than 6", "3, not 6".
_REPLACED_AFTER_EN = {"instead", "rather", "not"}


def _count_spans(text: str) -> list[tuple[int, int, Fraction]]:
    """Token spans of the counts ``parse_quantity`` found, in order: ``(first token, token after, value)``.

    Args:
        text: The raw utterance.

    Returns:
        One span per entry of ``parse_quantity(text).mentions`` that could be located in the tokens.
    """
    mentions = list(parse_quantity(text).mentions)
    toks = _quantity_tokens(text)
    spans: list[tuple[int, int, Fraction]] = []
    i = k = 0
    while i < len(toks) and k < len(mentions):
        read = None if _is_non_number_use(toks, i) else _read_number(toks, i)
        if read is not None and read[0] == mentions[k]:
            spans.append((i, read[1], read[0]))
            k += 1
            i = read[1]
            continue
        i += 1
    return spans


def replacement_pair(text: str) -> tuple[int, int] | None:
    """The (old, new) quantities of a replacement: "6 ki jagah 3", "6 mat bhejo, 3 bhejo", "3 instead of 6".

    Rules: the last two counts of the turn are compared ("Livon 23 theek hai, but 6 ke jagah 3" -> (6, 3)). A
    Hindi-style marker between them ("jagah", "nahi", "mat", "badle") makes the FIRST the replaced value; an English
    "instead of" / "rather than" / "not" right before the second makes the SECOND the replaced value ("3, not 6"),
    and "not 6 but 3" (the marker before the first) the first; a marker only after the second ("6 bhejo, 3 mat")
    makes the second the replaced value. No marker, fewer than two counts or a fraction gives None.

    Decision: return both numbers and let the engine match ``old`` against the open offer and the cart lines, over
    deciding the target here, because only the engine knows what was offered and what is in the cart.

    Args:
        text: The raw utterance.

    Returns:
        ``(old, new)`` as whole numbers, or None.

    REQ: S4, E56.
    """
    spans = _count_spans(text)
    if len(spans) < 2:
        return None
    (a0, a1, a), (b0, b1, b) = spans[-2], spans[-1]
    if a.denominator != 1 or b.denominator != 1 or a == b:
        return None
    toks = _quantity_tokens(text)
    between = toks[a1:b0]
    before_a = toks[max(0, a0 - 2):a0]
    after_b = toks[b1:b1 + 3]
    if between and between[-1] in _REPLACED_AFTER_EN or {"instead", "rather"} & set(between):
        return int(b), int(a)
    if "not" in before_a:
        return int(a), int(b)
    if set(between) & _REPLACED_MARKERS:
        return int(a), int(b)
    if set(after_b) & _REPLACED_MARKERS:
        return int(b), int(a)
    return None
