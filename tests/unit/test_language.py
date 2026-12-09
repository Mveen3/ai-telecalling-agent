"""Language detection and the switch policy (D14) that the S1 scenario (Hindi -> English) depends on.

Covers whole-word tokenising of Indic text, Hindi vs Marathi hint words, English vs Hinglish scoring on romanised
text, the supported-language guard, the 2-turn hysteresis for short English turns, and ``resolve_detection`` for
STT finals that carry a language label with or without a confidence. REQ: S1, D14, FR-03.
"""

from __future__ import annotations

import pytest

from telecaller.dialogue.language import (
    ENGLISH,
    HINDI_HINTS,
    HINGLISH,
    LOANWORDS,
    MARATHI_HINTS,
    SUPPORTED_LANGUAGES,
    WEAK_ENGLISH,
    LanguagePolicy,
    LocalLanguageDetector,
    content_words,
    is_plain_english_turn,
    resolve_detection,
)

DETECT = LocalLanguageDetector()


def turn(policy: LanguagePolicy, text: str) -> bool:
    """Run one text-mode turn through the local detector and the policy, as the engine does.

    Args:
        policy: The call's language policy.
        text: The retailer's words.

    Returns:
        Whether the language changed.
    """
    code, confidence = DETECT.detect(text)
    return policy.update(text, code, confidence)


# ------------------------------------------------------------------------------------ (a) content words
@pytest.mark.parametrize(("text", "words"), [
    ("नहीं चाहिए", ["नहीं", "चाहिए"]),
    ("வேண்டாம் சார்", ["வேண்டாம்", "சார்"]),
    ("मला दोन पाहिजे", ["मला", "पाहिजे"]),
    ("ಬೇಡ ಸರ್", ["ಬೇಡ", "ಸರ್"]),
])
def test_D14_content_words_keep_indic_words_whole(text: str, words: list[str]) -> None:
    """Vowel signs and viramas no longer split Indic words into fragments ("नहीं" stayed "नह"). REQ: D14, S1."""
    assert content_words(text) == words


def test_D14_content_words_still_skip_brand_number_and_unit_words() -> None:
    """Brands, numbers, pack sizes and unit words never count towards the 3-word rule. REQ: D14."""
    assert content_words("Please send fifteen bottles of Parachute") == ["please", "send", "of"]
    assert content_words("Livon 50 ml ke 10, that’s all.") == ["ke", "that's", "all"]


# ----------------------------------------------------------------------------------- (b) Hindi vs Marathi
@pytest.mark.parametrize("text", ["क्या का भाव है", "इसका रेट क्या है", "पैराशूट का स्टॉक है क्या"])
def test_D14_hindi_ka_does_not_flip_to_marathi(text: str) -> None:
    """"का" is common Hindi; it is no longer a Marathi hint. REQ: D14."""
    assert DETECT.detect(text) == ("hi-IN", 1.0)
    assert "का" not in MARATHI_HINTS


@pytest.mark.parametrize("text", ["मला दोन पाहिजे", "पाचशे एमएल चे पंधरा", "उद्या पाठवा", "नको आत्ता"])
def test_D14_marathi_only_words_detect_marathi(text: str) -> None:
    """Words that are Marathi and not Hindi ("मला", "पाहिजे", "नको", "चे") give mr-IN. REQ: D14, FR-03."""
    code, confidence = DETECT.detect(text)
    assert (code, confidence >= 0.8) == ("mr-IN", True)


def test_D14_devanagari_without_hint_words_cannot_switch() -> None:
    """Devanagari with neither Hindi nor Marathi hint words stays below the switch threshold. REQ: D14."""
    code, confidence = DETECT.detect("पॅराशूट लिवॉन सफोला")
    assert code == "hi-IN" and confidence < 0.8
    policy = LanguagePolicy("mr-IN")
    assert not turn(policy, "पॅराशूट लिवॉन सफोला निहार") and policy.current == "mr-IN"


def test_D14_hint_lists_are_disjoint() -> None:
    """A word cannot be evidence for both Hindi and Marathi. REQ: D14."""
    assert not MARATHI_HINTS & HINDI_HINTS


# ---------------------------------------------------------------------------------- (c) English vs Hinglish
@pytest.mark.parametrize("text", [
    "I want to speak in English", "Please send fifteen bottles of Parachute", "Hello, who is this?",
    "No thanks, not today", "Do you have Livon serum in stock?", "I need ten pieces of Livon serum fifty ml please",
    "What is the price of Saffola Gold?", "No, that's all",
])
def test_S1_plain_english_sentence_switches_on_first_turn(text: str) -> None:
    """A plain English sentence reaches confidence 0.8 with 3 content words and switches at once. REQ: S1, D14."""
    code, confidence = DETECT.detect(text)
    assert code == "en-IN" and confidence >= 0.8 and len(content_words(text)) >= 3, (text, confidence)
    policy = LanguagePolicy("hi-IN")
    assert turn(policy, text) and policy.current == "en-IN"


@pytest.mark.parametrize("text", [
    "haan bhai order kar do kal tak", "Livon serum 50 ml ke 10 order karo", "okay bhej do",
    "kal call karna please", "is baar 20 bhejo", "Parachute ka stock check karo", "please call me tomorrow",
    "send the order kal", "pichhli baar 10 liye the",
])
def test_S1_hinglish_never_switches_to_english(text: str) -> None:
    """Hinglish, and English loanwords inside Hindi, never move a Hindi call to English. REQ: S1, D14."""
    policy = LanguagePolicy("hi-IN")
    assert not turn(policy, text) and policy.current == "hi-IN", (text, DETECT.detect(text))


@pytest.mark.parametrize("text", ["ok", "okay", "Yes", "No", "yes yes", "fifteen", "please call me tomorrow"])
def test_D14_loanwords_and_bare_yes_no_are_no_evidence(text: str) -> None:
    """Loanwords count for neither language; "yes"/"no"/numbers count only next to real English. REQ: D14."""
    assert DETECT.detect(text) == ("und", 0.3)


@pytest.mark.parametrize(("text", "confidence"), [
    ("Hello, who is this?", 0.9), ("I want 5 Parachute 200 ml", 0.85), ("10 pieces of Livon 50 ml", 0.8),
])
def test_D14_confidence_has_no_float_edge(text: str, confidence: float) -> None:
    """Confidences are exact to 2 decimals, so 0.8 compares as 0.8, never 0.7999999999999999. REQ: D14."""
    assert DETECT.detect(text) == ("en-IN", confidence)


def test_D14_word_lists_are_disjoint() -> None:
    """English, weak English, Hinglish and loanword lists never overlap (a word counts for one side at most)."""
    lists = [ENGLISH, WEAK_ENGLISH, HINGLISH, LOANWORDS]
    for i, first in enumerate(lists):
        for second in lists[i + 1:]:
            assert not first & second, first & second


# ---------------------------------------------------------------------------------- (d) the switch policy
@pytest.mark.parametrize("code", ["sd-IN", "ur-IN", "pa-IN", "ne-IN", "und"])
def test_S1_unsupported_language_never_switches(code: str) -> None:
    """An STT code outside the 11 supported languages never switches, even when confident. REQ: S1, D14."""
    policy = LanguagePolicy("gu-IN")
    assert not policy.update("આ એક લાંબું વાક્ય છે ભાઈ", code, 0.99) and policy.current == "gu-IN"
    assert not policy.update("Punjabi vich gal karo ji", "und", 0.3, explicit=code)
    assert policy.current == "gu-IN"


def test_S1_explicit_request_switches_at_once() -> None:
    """An explicit request switches even on a one-word turn. REQ: S1."""
    policy = LanguagePolicy("hi-IN")
    assert policy.update("English", "und", 0.3, explicit="en-IN") and policy.current == "en-IN"


def test_S1_two_short_english_turns_switch_on_the_second() -> None:
    """Short confident English turns (fewer than 3 content words) switch on the second in a row. REQ: S1, D14."""
    policy = LanguagePolicy("hi-IN")
    assert not turn(policy, "That's all") and policy.current == "hi-IN"
    assert turn(policy, "Only this one") and policy.current == "en-IN"


@pytest.mark.parametrize("text", ["I want 5 Parachute 200 ml", "Send ten Livon serum fifty ml",
                                  "Wait, change Livon to fifteen", "ok send it"])
def test_S1_plain_english_short_turn_switches_at_once(text: str) -> None:
    """A short turn with no Hindi word that is plainly English switches on the first turn. REQ: S1, D14."""
    assert is_plain_english_turn(text)
    policy = LanguagePolicy("hi-IN")
    assert turn(policy, text) and policy.current == "en-IN"


@pytest.mark.parametrize("text", ["fifteen bhej do", "yes two", "ok please send", "haan ji boliye", "That's all",
                                  "order send kar do", "Yes", "fifteen"])
def test_S1_hinglish_or_stock_phrases_are_not_plain_english(text: str) -> None:
    """Hinglish with loanwords, bare numbers and two-word stock phrases never switch on their own. REQ: S1, D14."""
    assert not is_plain_english_turn(text)


def test_S1_hysteresis_needs_consecutive_turns() -> None:
    """A Hindi (or undecided) turn between two short English turns resets the hysteresis. REQ: S1, D14."""
    policy = LanguagePolicy("hi-IN")
    assert not turn(policy, "That's all")
    assert not turn(policy, "haan ji")
    assert not turn(policy, "Only five")
    assert not turn(policy, "ok")
    assert not turn(policy, "That's it")
    assert policy.current == "hi-IN"


def test_S1_bare_yes_twice_keeps_hindi() -> None:
    """"Yes", "Yes" in a Hindi call is not a language switch. REQ: S1."""
    policy = LanguagePolicy("hi-IN")
    assert not turn(policy, "Yes") and not turn(policy, "Yes") and policy.current == "hi-IN"


def test_D14_short_native_script_turns_have_no_hysteresis() -> None:
    """Two short Tamil turns do not move a Hindi call: short STT language labels are the least reliable. REQ: D14."""
    policy = LanguagePolicy("hi-IN")
    assert not policy.update("ஆமா", "ta-IN", 1.0) and not policy.update("சரி", "ta-IN", 1.0)
    assert policy.current == "hi-IN"


# ------------------------------------------------------------------------------- (e) resolve_detection
def test_D14_resolve_uses_the_stt_confidence_when_present() -> None:
    """With a confidence, the STT label is used as is (clamped to [0, 1]). REQ: D14."""
    assert resolve_detection("I want ten", "en-IN", 0.93, DETECT) == ("en-IN", 0.93)
    assert resolve_detection("I want ten", "en-IN", 1.7, DETECT) == ("en-IN", 1.0)


def test_S1_resolve_without_confidence_uses_local_confidence_when_it_agrees() -> None:
    """A real Sarvam final with a label and no confidence can still switch: the text's own confidence is used."""
    text = "I want ten bottles of Parachute please"
    code, confidence = resolve_detection(text, "en-IN", None, DETECT)
    assert (code, confidence) == DETECT.detect(text) and code == "en-IN" and confidence >= 0.8
    policy = LanguagePolicy("hi-IN")
    assert policy.update(text, code, confidence) and policy.current == "en-IN"


def test_D14_resolve_hinglish_labelled_english_is_undecided() -> None:
    """Romanised Hinglish labelled en-IN without a confidence never switches (Latin script decides nothing)."""
    assert resolve_detection("haan bhai abhi order de dete hain thoda", "en-IN", None, DETECT) == ("und", 0.0)


@pytest.mark.parametrize(("text", "label", "expected"), [
    ("हाँ बोलिए", "en-IN", "hi-IN"),  # Devanagari decides against a Latin-script label
    ("நாளைக்கு வாங்க", "hi-IN", "ta-IN"),  # Tamil script decides against a Devanagari label
])
def test_D14_resolve_script_decides_across_script_families(text: str, label: str, expected: str) -> None:
    """When the label and the text disagree, a native script from another family decides. REQ: D14."""
    code, confidence = resolve_detection(text, label, None, DETECT)
    assert code == expected and confidence >= 0.8


def test_D14_resolve_same_script_family_is_undecided() -> None:
    """Devanagari cannot tell Hindi from Marathi: a short Hindi turn labelled mr-IN is undecided, not Hindi 1.0."""
    assert resolve_detection("हाँ जी", "mr-IN", None, DETECT) == ("und", 0.0)
    assert resolve_detection("मला दोन पाहिजे", "mr-IN", None, DETECT) == ("mr-IN", 1.0)


@pytest.mark.parametrize(("label", "confidence"), [("pa-IN", 0.95), ("sd-IN", None), ("ur-IN", 0.9)])
def test_S1_resolve_unsupported_label_is_undecided(label: str, confidence: float | None) -> None:
    """Gujarati -> Hindi -> Sindhi drift seen on a real call: an unsupported label resolves to und. REQ: S1."""
    assert resolve_detection("ਮੈਨੂੰ ਪੈਰਾਸ਼ੂਟ ਚਾਹੀਦਾ", label, confidence, DETECT) == ("und", 0.0)


def test_D14_resolve_text_mode_and_code_forms() -> None:
    """No label runs the local detector; "or-IN" and lower/upper-case codes map to the template codes."""
    assert resolve_detection("haan ji bhej do", None, None, DETECT) == DETECT.detect("haan ji bhej do")
    assert resolve_detection("ଦଶଟା ଦିଅ", "or-IN", 0.9, DETECT) == ("od-IN", 0.9)
    assert resolve_detection("I want ten", "EN-in", 0.9, DETECT) == ("en-IN", 0.9)
    assert {"od-IN", "as-IN", "en-IN", "hi-IN"} <= SUPPORTED_LANGUAGES
