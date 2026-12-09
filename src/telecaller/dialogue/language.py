"""Language detection and the switch policy (decision D14, scenario S1).

Rule: start in the retailer's Preferred_Language and mirror the retailer. An explicit request switches at
once. Otherwise switch on the first final transcript that is clearly a full sentence in another language:
confidence >= 0.8 and at least 3 words that are not brand, SKU, number or unit words. Short English answers
("That's all", "Only five") switch on the second such turn in a row (2-turn hysteresis). Single English words
("order confirm karo") never flip Hindi, and Hinglish stays Hindi. Only the 11 supported languages are ever
switched to: an STT label such as "sd-IN", "ur-IN" or "pa-IN" is ignored.

``LanguageDetector`` is an interface: voice mode feeds Sarvam's ``language`` and ``language_confidence`` through
``resolve_detection``; text mode and the offline tests use ``LocalLanguageDetector`` (native-script share,
Hindi/Marathi hint words, English vs romanised-Hindi function words), so the same switch rule runs on both paths.
Decision: never detect language from script alone, because an STT set to Hindi may write English in Devanagari,
Devanagari serves both Hindi and Marathi, and Latin serves both English and romanised Hindi; the script check is a
tie-breaker between script families only.
"""

from __future__ import annotations

import unicodedata
from dataclasses import dataclass
from functools import lru_cache
from typing import Protocol

from telecaller.domain.catalog import BRAND_ALIASES, LINE_KEYWORDS
from telecaller.domain.quantity import MEASURE_UNITS, MULTI_UNIT_WORDS, NUMBER_WORDS, SINGLE_UNIT_WORDS, normalise

#: The languages the agent can speak (templates and voices exist for all 11).
SUPPORTED_LANGUAGES = frozenset({"hi-IN", "en-IN", "ta-IN", "te-IN", "kn-IN", "ml-IN", "mr-IN", "gu-IN", "bn-IN",
                                 "od-IN", "as-IN"})
SCRIPT_RANGES = {"hi-IN": (0x0900, 0x097F), "bn-IN": (0x0980, 0x09FF), "gu-IN": (0x0A80, 0x0AFF),
                 "od-IN": (0x0B00, 0x0B7F), "ta-IN": (0x0B80, 0x0BFF), "te-IN": (0x0C00, 0x0C7F),
                 "kn-IN": (0x0C80, 0x0CFF), "ml-IN": (0x0D00, 0x0D7F)}
#: Writing system of each supported language: Hindi and Marathi share Devanagari, Bengali and Assamese share the
#: Bengali script, and English shares Latin with romanised Hindi.
_SCRIPT_OF = {"hi-IN": "deva", "mr-IN": "deva", "bn-IN": "beng", "as-IN": "beng", "gu-IN": "gujr", "od-IN": "orya",
              "ta-IN": "taml", "te-IN": "telu", "kn-IN": "knda", "ml-IN": "mlym", "en-IN": "latn"}
#: Codes some STT engines use for a supported language ("or-IN" is Odia; the templates use "od-IN").
_CODE_ALIASES = {"or-IN": "od-IN"}

#: Romanised Hindi words that are not English (counted for Hindi). Ambiguous spellings are left out on purpose:
#: "me" (English "me" / Hinglish "in"), "do" (English "do" / Hindi "give, 2"), "to" (English "to" / Hindi "then"),
#: "he" (English "he" / romanised "hai"), "us" and "hi".
HINGLISH = frozenset({
    "hai", "hain", "ho", "hoon", "hun", "hu", "tha", "thi", "thay", "hoga", "hogi", "hoge", "raha", "rahi", "rahe",
    "ka", "ki", "ke", "ko", "se", "mein", "mai", "main", "tak", "pe", "par", "liye", "wala", "wali", "wale", "waala",
    "nahi", "nahin", "nai", "mat", "na", "haan", "han", "haa", "ji", "jee", "accha", "acha", "achha", "theek", "thik",
    "sahi", "bas", "abhi", "kal", "aaj", "parson", "baad", "pehle", "phir", "fir", "aur", "bhi", "kya", "kyun",
    "kyon", "kaise", "kab", "kahan", "kitna", "kitne", "kitni", "kaun", "kuch", "sab", "bahut", "zyada", "jyada",
    "thoda", "thodi", "yeh", "ye", "woh", "wo", "vo", "aap", "aapka", "aapki", "aapke", "hum", "hamara", "hamare",
    "mera", "meri", "mere", "mujhe", "humein", "tum", "kar", "karo", "karna", "kariye", "kijiye", "karenge",
    "karunga", "bhej", "bhejo", "bhejna", "bhejiye", "bhejdo", "dena", "de", "dijiye", "dedo", "lo", "le", "lena",
    "lijiye", "chahiye", "chaiye", "chahie", "chalega", "batao", "bataiye", "bolo", "boliye", "suno", "suniye",
    "dekho", "dekhiye", "rakh", "rakho", "maal", "dukaan", "dukan", "bhai", "bhaiya", "yaar", "sahab", "saab", "sirf",
    "bilkul", "zaroor", "jaroor", "pichhli", "pichli", "baar", "wahi", "vahi", "yahi", "hua", "hui", "hue", "diya",
    "liya", "kiya", "lekin", "magar", "agar", "jab", "tab", "isliye", "matlab"})
#: English function words and verbs that Hinglish speakers do not use as loanwords (counted for English).
ENGLISH = frozenset({
    "i", "i'm", "im", "i'll", "i've", "i'd", "you", "you're", "your", "yours", "we", "we're", "our", "they", "them",
    "their", "she", "him", "her", "his", "it", "it's", "its", "my", "mine", "the", "a", "an", "this", "that",
    "that's", "these", "those", "some", "any", "every", "each", "another", "other", "all", "is", "isn't", "am",
    "are", "aren't", "was", "wasn't", "were", "be", "been", "does", "doesn't", "did", "didn't", "don't", "dont",
    "have", "haven't", "has", "had", "will", "won't", "would", "shall", "should", "can", "can't", "cannot", "could",
    "may", "might", "must", "of", "in", "on", "at", "for", "from", "with", "without", "about", "into", "after",
    "before", "and", "or", "but", "because", "if", "so", "than", "then", "also", "too", "very", "just", "only",
    "not", "what", "what's", "which", "who", "who's", "whom", "whose", "where", "when", "why", "how", "many", "much",
    "more", "less", "few", "else", "anything", "nothing", "something", "everything", "want", "need", "like", "know",
    "think", "speak", "talk", "tell", "say", "give", "take", "get", "got", "come", "go", "going", "let", "let's",
    "lets", "make", "sell", "buy", "bought", "sent", "sending", "here", "there", "now", "again", "still", "instead"})
#: English words that Hindi speakers also drop into Hindi calls ("yes ji", "fifteen bhej do"): counted for English
#: only next to at least one word from ``ENGLISH``.
#: Decision: weak words over full English words, because two bare "yes" or "fifteen" answers in a Hindi call must
#: not flip the call to English through the short-turn hysteresis.
WEAK_ENGLISH = frozenset({"yes", "yeah", "yep", "no", "nope", "one", "two", "three", "four", "five", "six", "seven",
                          "eight", "nine", "ten", "eleven", "twelve", "thirteen", "fourteen", "fifteen", "sixteen",
                          "seventeen", "eighteen", "nineteen", "twenty", "thirty", "forty", "fifty", "sixty",
                          "seventy", "eighty", "ninety", "hundred", "thousand", "dozen"})
#: Loanwords common in both English and Hinglish: counted for neither language ("ok", "please", "send", "call",
#: "tomorrow", "order", "stock", "price"). Listed so the word sets above stay disjoint from them.
LOANWORDS = frozenset({"ok", "okay", "please", "send", "call", "tomorrow", "today", "later", "stock", "price",
                       "order", "sir", "madam", "thanks", "thank", "sorry", "hello", "hi", "me", "do", "to", "he",
                       "us", "wait", "change", "cancel", "confirm", "check", "add", "remove", "time", "rate",
                       "scheme", "discount", "delivery", "payment", "busy", "fine", "good", "right", "sure", "done"})


def _fold(word: str) -> str:
    """NFC with Devanagari spelling variants folded (nukta dropped, chandrabindu -> anusvara).

    Args:
        word: A word.

    Returns:
        The folded word ("नहीं" and "नहीं" typed either way compare equal).
    """
    return unicodedata.normalize("NFC", word).replace("ँ", "ं").replace("़", "")


#: Devanagari words that are Marathi and not Hindi ("आहे" = is, "नको" = don't want, "दोन" = two). "का" is NOT here:
#: it is the common Hindi possessive and question word and used to flip Hindi sentences to Marathi.
MARATHI_HINTS = frozenset(_fold(w) for w in (
    "आहे", "आहेत", "नाही", "नाहीत", "पाठवा", "पाठव", "पाठवून", "हवे", "हवं", "हवेत", "आणि", "मला", "आम्हाला",
    "तुम्हाला", "पाहिजे", "पाहिजेत", "नको", "उद्या", "आत्ता", "काय", "किती", "तुम्ही", "आम्ही", "माझा", "माझे", "माझी",
    "माझं", "तुमचा", "तुमची", "तुमचे", "होय", "नंतर", "सांगा", "द्या", "घ्या", "चालेल", "झालं", "पण", "सुद्धा", "मध्ये",
    "साठी", "चा", "ची", "चे", "चं", "दोन", "पाच", "सहा", "दहा", "अकरा", "पंधरा", "सोळा", "एकोणीस", "वीस", "चाळीस",
    "पन्नास", "शंभर", "दोनशे", "पाचशे"))
#: Devanagari words that are Hindi and not Marathi ("है", "नहीं", "चाहिए"). Words both languages use ("जी", "ठीक",
#: "का", "की") are left out.
HINDI_HINTS = frozenset(_fold(w) for w in (
    "है", "हैं", "नहीं", "नही", "चाहिए", "चाहिये", "क्या", "भेजो", "भेजिए", "भेजिये", "भेज", "दीजिए", "दीजिये", "दो",
    "करो", "करिए", "कीजिए", "था", "थे", "थी", "हूँ", "मैं", "मुझे", "हमें", "आप", "तुम", "लेकिन", "और", "भी", "के",
    "को", "में", "से", "हाँ", "अभी", "कल", "बाद", "पहले", "कितने", "कितना", "कितनी", "बोलिए", "बताइए", "रहा", "रही",
    "रहे", "गया", "गई", "गए", "सकते", "सकता", "चलेगा"))
#: Assamese letters absent from Bengali (ৰ ra, ৱ wa).
ASSAMESE_LETTERS = set("ৰৱ")
#: Confidence for Devanagari text with no Hindi or Marathi hint word: below the switch threshold, because the script
#: alone cannot tell Hindi from Marathi.
_UNDECIDED_DEVANAGARI = 0.7
_EDGE_PUNCTUATION = ".'\"-–—‘’“”…/*"


class LanguageDetector(Protocol):
    """Returns (language code, confidence) for a final transcript."""

    def detect(self, text: str) -> tuple[str, float]:
        """Detect the language of a transcript.

        Args:
            text: A final transcript.

        Returns:
            The language code (e.g. ``"hi-IN"``) and a confidence between 0 and 1.
        """


def _words(text: str) -> list[str]:
    """Whitespace words of ``normalise(text)`` with edge punctuation stripped; tokens holding digits are dropped.

    Decision: whitespace tokens over a word-character regex, because Indic vowel signs and viramas (Unicode Mn/Mc)
    are not word characters, so such a regex cuts "नहीं" into "नह" and "வேண்டாம்" into five fragments.

    Args:
        text: Utterance.

    Returns:
        Lower-case NFC words ("that’s" -> "that's"), in order.
    """
    out: list[str] = []
    for tok in normalise(text).replace("’", "'").split():
        tok = tok.strip(_EDGE_PUNCTUATION)
        if tok and not any(ch.isdigit() for ch in tok) and any(ch.isalpha() for ch in tok):
            out.append(tok)
    return out


@lru_cache(maxsize=1)
def _skip_words() -> frozenset[str]:
    """Brand, product-line, number and unit words, which never count as content words (built once).

    Returns:
        The skip list.
    """
    return frozenset(set(BRAND_ALIASES) | set(LINE_KEYWORDS) | set(NUMBER_WORDS) | set(MEASURE_UNITS)
                     | SINGLE_UNIT_WORDS | MULTI_UNIT_WORDS
                     | {"parachute", "saffola", "livon", "nihar", "set", "wet", "oil", "ml", "litre"})


def content_words(text: str) -> list[str]:
    """Words that are not brand, SKU, number or unit words (the S1 rule counts these).

    Indic words stay whole: "नहीं चाहिए" is two words, "வேண்டாம் சார்" is two words.

    Args:
        text: Utterance.

    Returns:
        Content words, in order.

    REQ: S1, D14.
    """
    skip = _skip_words()
    return [w for w in _words(text) if w not in skip]


def _confidence(win: int, lose: int) -> float:
    """Confidence for a romanised verdict: one winning word with nothing against is exactly the switch threshold.

    Each further winning word adds 0.05 and each word of the other language takes 0.10 away; the result is rounded
    to 2 decimals so the threshold comparison never fails on a float such as 0.7999999999999999.

    Args:
        win: Words counted for the detected language.
        lose: Words counted for the other language.

    Returns:
        A confidence in [0.3, 1.0].
    """
    return round(max(0.3, min(1.0, 0.75 + 0.05 * win - 0.1 * lose)), 2)


class LocalLanguageDetector:
    """Deterministic detector for text mode and tests: script share, hint words, then function words."""

    def detect(self, text: str) -> tuple[str, float]:
        """Detect language and a confidence in [0, 1].

        Native script (at least 30% of letters) gives its language: Devanagari is Hindi or Marathi by hint words
        (confidence 0.7 when neither kind appears), Bengali script is Assamese when ৰ/ৱ appear. Latin text compares
        English function words with romanised Hindi words; loanwords count for neither side and "yes"/"no"/number
        words count for English only next to a real English function word.

        Args:
            text: Utterance.

        Returns:
            (code, confidence); ("und", 0.3) when there is no evidence either way.

        REQ: S1, D14.
        """
        letters = [ch for ch in text if ch.isalpha()]
        if not letters:
            return "und", 0.0
        counts: dict[str, int] = {}
        for ch in letters:
            cp = ord(ch)
            for code, (lo, hi) in SCRIPT_RANGES.items():
                if lo <= cp <= hi:
                    counts[code] = counts.get(code, 0) + 1
        native = sum(counts.values())
        words = _words(text)
        if native / len(letters) >= 0.3 and counts:
            code = max(counts, key=lambda k: counts[k])
            confidence = round(min(1.0, 0.6 + native / len(letters) * 0.4), 2)
            if code == "bn-IN" and ASSAMESE_LETTERS & set(text):
                code = "as-IN"
            if code == "hi-IN":
                folded = {_fold(w) for w in words}
                marathi, hindi = len(folded & MARATHI_HINTS), len(folded & HINDI_HINTS)
                if marathi > hindi:
                    code = "mr-IN"
                elif marathi == hindi:
                    confidence = min(confidence, _UNDECIDED_DEVANAGARI)
            return code, confidence
        latin = [w for w in words if w.isascii()]
        en = sum(w in ENGLISH for w in latin)
        hi = sum(w in HINGLISH for w in latin)
        if en:
            en += sum(w in WEAK_ENGLISH for w in latin)
        if hi == en == 0 and is_plain_english_turn(text):
            return "en-IN", 0.8  # "Send ten Livon serum fifty ml": number and loan words only, no Hindi word
        if hi == en == 0:
            return "und", 0.3
        if en > hi:
            return "en-IN", _confidence(en, hi)
        return "hi-IN", _confidence(hi, en)


def is_plain_english_turn(text: str) -> bool:
    """True for a short romanised turn that is plainly English and has no Hindi word at all.

    "I want 5 Parachute 200 ml" (two English function words) and "Send ten Livon serum fifty ml" (three English,
    number or loan words, at least one of them not a loanword) qualify; "fifteen bhej do", "yes two", "ok please
    send" and "haan ji boliye" do not.
    Decision: a narrow all-English test over lowering ``min_content_words``, because short Hinglish turns full of
    loanwords ("order send kar do") must never flip a Hindi call, while a retailer who answers in short English
    sentences should hear English at once (S1).

    Args:
        text: A final transcript.

    Returns:
        Whether the turn may switch the call to English without the two-turn hysteresis.

    REQ: S1, D14.
    """
    latin = [w for w in _words(text) if w.isascii()]
    if not latin or any(w in HINGLISH for w in latin):
        return False
    strong = sum(w in ENGLISH for w in latin)
    weak = sum(w in WEAK_ENGLISH for w in latin)
    loan = sum(w in LOANWORDS for w in latin)
    # Two-word stock phrases ("That's all", "That's it") stay short turns: they are common inside Hindi calls.
    return (strong >= 2 and len(latin) >= 3) or (strong + weak + loan >= 3 and strong + weak >= 1
                                                 and strong + loan >= 1)


def _canonical(code: str | None) -> str | None:
    """A language code in the form the templates use ("hi-in" -> "hi-IN", "or-IN" -> "od-IN", "en" -> "en-IN").

    Args:
        code: A code from the STT, or None.

    Returns:
        The canonical code, or None.
    """
    if not code:
        return None
    lang, _, region = code.strip().replace("_", "-").partition("-")
    full = f"{lang.lower()}-{(region or 'IN').upper()}"
    return _CODE_ALIASES.get(full, full)


def native_share(text: str) -> float:
    """Share of letters written in one of the supported Indic scripts.

    Args:
        text: Utterance.

    Returns:
        A number in [0, 1]; 0 for text without letters.
    """
    letters = [ch for ch in text if ch.isalpha()]
    if not letters:
        return 0.0
    native = sum(1 for ch in letters if any(lo <= ord(ch) <= hi for lo, hi in SCRIPT_RANGES.values()))
    return native / len(letters)


def resolve_detection(text: str, stt_language: str | None, stt_confidence: float | None,
                      detector: LanguageDetector) -> tuple[str, float]:
    """The language of one turn for ``LanguagePolicy.update``, from the STT label and the text itself.

    Rules: no STT label (text mode) -> the local detector; a label outside the 11 supported languages ("sd-IN",
    "ur-IN", "pa-IN") -> ("und", 0.0), so it can never switch the call; a label WITH a confidence -> the label and
    that confidence; a label WITHOUT a confidence (most real Sarvam finals) -> the local detector on the text: when
    it agrees, the label with the local confidence; when it disagrees and the text's script decides (at least 30%
    of letters in a native script whose family differs from the label's, e.g. Tamil text labelled hi-IN), the
    local verdict; otherwise ("und", 0.0).
    Decision: the script decides only across script families, because Devanagari cannot tell Hindi from Marathi
    (nor Bengali script Bengali from Assamese, nor Latin English from romanised Hindi); returning the local "hi-IN"
    for a Marathi-labelled sentence would flip a Marathi call to Hindi.

    Args:
        text: The final transcript.
        stt_language: The STT language code (None in text mode).
        stt_confidence: The STT language confidence (None when the STT did not send one).
        detector: The local detector (``LocalLanguageDetector`` in production).

    Returns:
        (language code, confidence); ("und", 0.0) when undecided.

    REQ: S1, D14.
    """
    if stt_language is None:
        return detector.detect(text)
    label = _canonical(stt_language)
    if label not in SUPPORTED_LANGUAGES:
        return "und", 0.0
    if stt_confidence is not None:
        return label, max(0.0, min(1.0, float(stt_confidence)))
    local, local_conf = detector.detect(text)
    if local == label:
        return label, local_conf
    if local in SUPPORTED_LANGUAGES and native_share(text) >= 0.3 and _SCRIPT_OF[local] != _SCRIPT_OF[label]:
        return local, local_conf
    return "und", 0.0


@dataclass
class LanguagePolicy:
    """Tracks the current language and applies the switch rule.

    Attributes:
        current: Current language code.
        min_confidence: Confidence needed to switch without an explicit request.
        min_content_words: Content words needed to switch without an explicit request.
        short_streak: The language of the previous turn when it was a short, confident English turn (the first
            half of the 2-turn hysteresis); None otherwise.
    """

    current: str
    min_confidence: float = 0.8
    min_content_words: int = 3
    short_streak: str | None = None

    def update(self, text: str, detected: str, confidence: float, explicit: str | None = None) -> bool:
        """Apply the switch rule to one final transcript.

        Rules: an explicit request for a supported language switches at once; a detected language outside the
        supported set never switches; a confident full sentence (>= ``min_content_words`` content words) switches
        at once; a confident short English turn switches only when the previous turn was one too (hysteresis).
        Any other turn resets the hysteresis.
        Decision: short-turn hysteresis for English only, because S1 moves Hindi calls to English and short English
        answers carry no script signal, while short native-script turns are where STT language labels are least
        reliable ("हाँ जी" labelled mr-IN).

        Args:
            text: The transcript.
            detected: Detected language.
            confidence: Detector confidence.
            explicit: A language explicitly requested in this turn, if any.

        Returns:
            True when the language changed.

        REQ: S1, D14.
        """
        if explicit in SUPPORTED_LANGUAGES and explicit != self.current:
            self.current, self.short_streak = explicit, None
            return True
        if detected not in SUPPORTED_LANGUAGES or detected == self.current or confidence < self.min_confidence:
            self.short_streak = None
            return False
        if len(content_words(text)) >= self.min_content_words or (detected == "en-IN" and is_plain_english_turn(text)):
            self.current, self.short_streak = detected, None
            return True
        if detected == "en-IN" and self.short_streak == detected:
            self.current, self.short_streak = detected, None
            return True
        self.short_streak = detected if detected == "en-IN" else None
        return False
