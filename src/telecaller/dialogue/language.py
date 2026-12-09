"""Language detection and the switch policy (decision D14, scenario S1).

Rule: start in the retailer's Preferred_Language and mirror the retailer. An explicit request switches at
once. Otherwise switch on the first final transcript that is clearly a full sentence in another language:
confidence >= 0.8 and at least 3 words that are not brand, SKU, number or unit words. Single English words
("order confirm karo") never flip Hindi, and Hinglish stays Hindi.

``LanguageDetector`` is an interface: voice mode feeds it Sarvam's ``language`` and ``language_confidence``;
text mode and the offline tests use ``LocalLanguageDetector`` (native-script share plus romanised-Hindi vs
English function words), so the same switch rule runs unchanged on both paths.
Decision: never detect language from script alone, because an STT set to Hindi may write English in
Devanagari; the script check is a tie-breaker.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Protocol

from telecaller.domain.catalog import BRAND_ALIASES, LINE_KEYWORDS
from telecaller.domain.quantity import MEASURE_UNITS, MULTI_UNIT_WORDS, NUMBER_WORDS, SINGLE_UNIT_WORDS, normalise

SCRIPT_RANGES = {"hi-IN": (0x0900, 0x097F), "bn-IN": (0x0980, 0x09FF), "gu-IN": (0x0A80, 0x0AFF),
                 "od-IN": (0x0B00, 0x0B7F), "ta-IN": (0x0B80, 0x0BFF), "te-IN": (0x0C00, 0x0C7F),
                 "kn-IN": (0x0C80, 0x0CFF), "ml-IN": (0x0D00, 0x0D7F)}
HINGLISH = {"hai", "hain", "ka", "ki", "ke", "ko", "nahi", "nahin", "kya", "mein", "me", "aur", "bhej", "bhejo",
            "chahiye", "kar", "karo", "do", "de", "dena", "haan", "ji", "theek", "wala", "wali", "abhi", "kal",
            "aaj", "baad", "liye", "tha", "the", "bhi", "kitne", "kitna", "accha", "achha", "bas", "yeh", "woh"}
ENGLISH = {"the", "is", "are", "please", "send", "i", "me", "can", "will", "of", "to", "and", "want", "need",
           "would", "like", "what", "how", "many", "this", "that", "you", "we", "my", "our", "let's", "lets",
           "talk", "speak", "in", "it", "for", "with", "have", "has", "do", "make", "add", "give", "today"}
MARATHI_HINTS = {"आहे", "नाही", "का", "पाठवा", "हवे", "हवं", "आणि", "मला"}
ASSAMESE_LETTERS = set("ৰৱ")


class LanguageDetector(Protocol):
    """Returns (language code, confidence) for a final transcript."""

    def detect(self, text: str) -> tuple[str, float]:
        """Detect the language of a transcript.

        Args:
            text: A final transcript.

        Returns:
            The language code (e.g. ``"hi-IN"``) and a confidence between 0 and 1.
        """


def content_words(text: str) -> list[str]:
    """Words that are not brand, SKU, number or unit words (the S1 rule counts these).

    Args:
        text: Utterance.

    Returns:
        Content words.
    """
    skip = set(BRAND_ALIASES) | set(LINE_KEYWORDS) | set(NUMBER_WORDS) | set(MEASURE_UNITS) | SINGLE_UNIT_WORDS \
        | MULTI_UNIT_WORDS | {"parachute", "saffola", "livon", "nihar", "set", "wet", "oil", "ml", "litre"}
    toks = re.findall(r"[^\W\d_]+'?[^\W\d_]*", normalise(text))
    return [t for t in toks if t not in skip]


class LocalLanguageDetector:
    """Deterministic detector for text mode and tests: script share, then function words."""

    def detect(self, text: str) -> tuple[str, float]:
        """Detect language and a confidence in [0, 1].

        Args:
            text: Utterance.

        Returns:
            (code, confidence).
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
        if native / len(letters) >= 0.3 and counts:
            code = max(counts, key=lambda k: counts[k])
            if code == "bn-IN" and ASSAMESE_LETTERS & set(text):
                code = "as-IN"
            if code == "hi-IN" and MARATHI_HINTS & set(normalise(text).split()):
                code = "mr-IN"
            return code, min(1.0, 0.6 + native / len(letters) * 0.4)
        words = re.findall(r"[a-z']+", normalise(text))
        hi = sum(w in HINGLISH for w in words)
        en = sum(w in ENGLISH for w in words)
        if hi == en == 0:
            return "und", 0.3
        if en > hi:
            return "en-IN", min(1.0, 0.5 + 0.1 * (en - hi) + 0.05 * en)
        return "hi-IN", min(1.0, 0.5 + 0.1 * (hi - en) + 0.05 * hi)


@dataclass
class LanguagePolicy:
    """Tracks the current language and applies the switch rule.

    Attributes:
        current: Current language code.
        min_confidence: Confidence needed to switch without an explicit request.
        min_content_words: Content words needed to switch without an explicit request.
    """

    current: str
    min_confidence: float = 0.8
    min_content_words: int = 3

    def update(self, text: str, detected: str, confidence: float, explicit: str | None = None) -> bool:
        """Apply the switch rule to one final transcript.

        Args:
            text: The transcript.
            detected: Detected language.
            confidence: Detector confidence.
            explicit: A language explicitly requested in this turn, if any.

        Returns:
            True when the language changed.
        """
        if explicit and explicit != self.current:
            self.current = explicit
            return True
        if detected in ("und", self.current):
            return False
        if confidence >= self.min_confidence and len(content_words(text)) >= self.min_content_words:
            self.current = detected
            return True
        return False
