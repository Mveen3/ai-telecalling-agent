"""The phrasebook: every spoken line in Telugu, Kannada, Malayalam, Marathi, Gujarati, Bengali, Odia and Assamese.

``templates.T`` writes Hindi, English and Tamil by hand; the other eight call languages read
``phrasebook.PHRASES`` first (drafted by ``scripts/build_phrasebook.py``, then reviewed). These tests make sure a
call in any of those languages never drops into English: every template key renders natively for both agent
voices, keeps exactly the English source's placeholders, resolves every ``⟪feminine|masculine⟫`` marker, and the
opening carries the opt-out sentence ("if you don't want such calls, just tell me any time").
They also pin the drafting script's validator, so a rerun cannot write a broken line.
REQ: FR-03 (the retailer's language), FR-01, C-1 (how to opt out, said in the opening).
"""

from __future__ import annotations

import functools
import importlib.util
import re
import string
import sys
from types import ModuleType

import pytest

from telecaller.config import ROOT
from telecaller.dialogue import phrasebook
from telecaller.dialogue.phrasebook import OR_WORDS, PENDING_KEYS, PHRASES, SOURCE_EN, UNIT_WORDS, time_phrase
from telecaller.dialogue.templates import HAND_WRITTEN, UNITS, T, has_template, say, unit_word

#: The eight languages served from the phrasebook, with the letters of their script.
SCRIPTS = {"te-IN": r"[ఀ-౿]", "kn-IN": r"[ಀ-೿]", "ml-IN": r"[ഀ-ൿ]",
           "mr-IN": r"[ऀ-ॿ]", "gu-IN": r"[઀-૿]", "bn-IN": r"[ঀ-৿]",
           "od-IN": r"[଀-୿]", "as-IN": r"[ঀ-৿]"}
LANGS = sorted(SCRIPTS)

#: Languages whose first-person words agree with the speaker's gender (the only ones allowed ``⟪|⟫`` markers).
GENDERED = {"kn-IN", "mr-IN", "gu-IN", "as-IN"}

#: Both production voices: (gender, agent name).
VOICES = [("female", "Sanchita"), ("male", "Aditya")]

#: The opening's opt-out sentence per language, word for word ("if you don't want such calls, just tell me any
#: time"; Hindi reference: "ऐसी calls नहीं चाहिए तो कभी भी बता दीजिए").
OPT_OUT = {
    "te-IN": "ఇలాంటి calls వద్దనుకుంటే ఎప్పుడైనా చెప్పండి",
    "kn-IN": "ಇಂತಹ calls ಬೇಡವಾದರೆ ಯಾವಾಗ ಬೇಕಾದರೂ ಹೇಳಿ",
    "ml-IN": "ഇത്തരം calls വേണ്ടെങ്കിൽ എപ്പോൾ വേണമെങ്കിലും പറഞ്ഞാൽ മതി",
    "mr-IN": "असे calls नको असतील तर कधीही सांगा",
    "gu-IN": "આવા calls ન જોઈતા હોય તો ગમે ત્યારે જણાવી દેજો",
    "bn-IN": "এমন call না চাইলে যেকোনো সময় বলে দেবেন",
    "od-IN": "ଏପରି call ନ ଚାହିଁଲେ ଯେକୌଣସି ସମୟରେ କହିଦିଅନ୍ତୁ",
    "as-IN": "এনেকুৱা call নালাগিলে যিকোনো সময়ত কৈ দিব",
}

#: Sample values for placeholders (what the engine fills in at call time); unknown names get "7".
SAMPLE = {"name": "Parachute Coconut Oil 500 ml", "alt_name": "Parachute Coconut Oil 1 litre", "pack": "500 ml",
          "shop": "Sharma Traders", "city": "Jaipur", "brand": "Saffola", "date": "8 November",
          "when": "tomorrow at 6 PM", "options": "Parachute 500 ml / Parachute 1 litre", "text": "Dove soap",
          "lines": "Parachute Coconut Oil 500 ml, 10", "items": "Parachute Coconut Oil 500 ml, Saffola Gold 1 litre"}

FORMATTER = string.Formatter()


def _fields(text: str) -> set[str]:
    """The ``{placeholder}`` names in a template.

    Args:
        text: Template text.

    Returns:
        The set of placeholder names.
    """
    return {f for _, f, _, _ in FORMATTER.parse(text) if f}


def _render(lang: str, key: str, gender: str, agent: str) -> str:
    """Render a key the way the engine does, with sample values for exactly the English source's placeholders.

    Args:
        lang: Language code.
        key: Template key.
        gender: The voice's gender.
        agent: The voice's agent name.

    Returns:
        The spoken line.
    """
    values = {f: SAMPLE.get(f, "7") for f in _fields(T["en-IN"][key]) if f != "agent"}
    for unit_field in ("unit", "alt_unit"):
        if unit_field in values:
            values[unit_field] = unit_word(lang, "piece")
    return say(lang, key, gender=gender, agent=agent, **values)


@functools.cache
def _builder() -> ModuleType:
    """Import ``scripts/build_phrasebook.py`` once as a module (``scripts`` is not a package).

    The module is registered in ``sys.modules`` before it runs because its dataclass resolves annotations through
    its own module entry.

    Returns:
        The loaded module.
    """
    spec = importlib.util.spec_from_file_location("build_phrasebook", ROOT / "scripts" / "build_phrasebook.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.mark.parametrize("lang", LANGS)
def test_FR03_every_line_has_a_native_version_in_eight_languages(lang: str) -> None:
    """Every key of ``T["en-IN"]`` renders in the language's own script for both voices; none falls back to English.

    Keys still listed in ``phrasebook.PENDING_KEYS`` (drafts that failed validation) are the only tolerated gaps;
    a rerun of ``scripts/build_phrasebook.py`` drafts them and empties the list.
    """
    pending = set(PENDING_KEYS.get(lang, ()))
    missing = [k for k in T["en-IN"] if not has_template(lang, k) and k not in pending]
    assert not missing, f"{lang}: no native line for {missing}; run scripts/build_phrasebook.py"
    for key in T["en-IN"]:
        if key in pending:
            continue
        for gender, agent in VOICES:
            line = _render(lang, key, gender, agent)
            assert re.search(SCRIPTS[lang], line), (lang, key, line)
            assert line != _render("en-IN", key, gender, agent), (lang, key)


def test_FR03_phrasebook_never_holds_hand_written_languages() -> None:
    """Hindi, English and Tamil are written by hand in ``templates.T``; the phrasebook holds only the other eight."""
    assert set(PHRASES) == set(LANGS) and not set(PHRASES) & HAND_WRITTEN
    assert set(UNIT_WORDS) == set(LANGS)


@pytest.mark.parametrize("lang", LANGS)
def test_FR03_phrasebook_placeholders_match_the_english_source(lang: str) -> None:
    """Each phrasebook line uses exactly the placeholders of its English source (else formatting fails mid-call)."""
    for key, line in PHRASES[lang].items():
        assert key in T["en-IN"], f"{lang}: {key} is no longer a template key; rerun scripts/build_phrasebook.py"
        assert _fields(line) == _fields(T["en-IN"][key]), (lang, key)


def test_FR03_phrasebook_lines_follow_the_current_english_wording() -> None:
    """Every drafted key's English source is unchanged since drafting (``SOURCE_EN``), so no line says old meaning.

    When the dialogue changes an English line, rerun ``scripts/build_phrasebook.py``: it redrafts the key (a
    hand-reviewed key is reported for a manual check instead).
    """
    changed = sorted(k for k, en in SOURCE_EN.items() if T["en-IN"].get(k, en) != en)
    assert not changed, f"English wording changed for {changed}; rerun scripts/build_phrasebook.py"


@pytest.mark.parametrize("lang", LANGS)
def test_FR03_gender_markers_resolve_for_both_voices(lang: str) -> None:
    """No ``⟪|⟫`` marker survives rendering; markers sit only where words agree with the speaker.

    Markers are allowed only in Kannada, Marathi, Gujarati and Assamese, and each has two different, non-empty forms.
    """
    for key, line in PHRASES[lang].items():
        markers = re.findall(r"⟪([^|⟫]*)\|([^⟫]*)⟫", line)
        assert line.count("⟪") == line.count("⟫") == len(markers), (lang, key)
        assert not markers or lang in GENDERED, (lang, key)
        assert all(f.strip() and m.strip() and f != m for f, m in markers), (lang, key)
        for gender, agent in VOICES:
            rendered = _render(lang, key, gender, agent)
            assert "⟪" not in rendered and "⟫" not in rendered, (lang, key, gender)


@pytest.mark.parametrize("lang", LANGS)
def test_C1_opening_carries_the_opt_out_sentence_in_eight_languages(lang: str) -> None:
    """The opening says "if you don't want such calls, just tell me any time" in the retailer's language.

    It also keeps the AI disclosure, Marico, the recording notice, the agent's name and the shop, in both voices.
    """
    for gender, agent in VOICES:
        line = say(lang, "opening", gender=gender, agent=agent, shop="Sharma Traders", city="Jaipur")
        assert OPT_OUT[lang] in line, (lang, gender, line)
        assert all(word in line for word in ("AI assistant", "Marico", "record", agent, "Sharma Traders"))


@pytest.mark.parametrize("lang", LANGS)
def test_FR03_unit_words_cover_every_selling_unit(lang: str) -> None:
    """Each Product_Master selling unit has a spoken unit word in the language's script."""
    assert set(UNIT_WORDS[lang]) == set(UNITS["en-IN"])
    for unit in UNITS["en-IN"]:
        assert re.search(SCRIPTS[lang], unit_word(lang, unit)), (lang, unit)


@pytest.mark.parametrize(("lang", "days", "hour", "minute", "expected"), [
    ("te-IN", 1, 18, 0, "రేపు సాయంత్రం 6 గంటలకు"),
    ("mr-IN", 0, 10, 30, "आज सकाळी 10:30 वाजता"),
    ("bn-IN", 2, 14, 0, "পরশু দুপুর 2টায়"),
    ("as-IN", 1, 20, 0, "কাইলৈ ৰাতি 8 বজাত"),
    ("gu-IN", 5, 17, 0, "12 December સાંજે 5 વાગ્યે"),
])
def test_FR03_time_phrase_speaks_callback_times_natively(lang: str, days: int, hour: int, minute: int,
                                                         expected: str) -> None:
    """Callback times read like the Hindi "कल शाम 6 बजे": day word (or the date), part of the day, 12-hour clock."""
    assert time_phrase(lang, days, hour, minute, "12 December") == expected


def test_FR03_time_phrase_and_or_words_cover_exactly_the_eight_languages() -> None:
    """Hindi, English and Tamil time phrases are built by the engine itself; the phrasebook covers the other eight."""
    assert time_phrase("hi-IN", 1, 18, 0, "x") is None
    assert set(OR_WORDS) == set(phrasebook.TIME_WORDS) == set(LANGS)
    for lang in LANGS:
        assert re.search(SCRIPTS[lang], OR_WORDS[lang]) and OR_WORDS[lang].startswith(" ")


def test_FR03_reviewed_keys_exist_in_the_phrasebook() -> None:
    """Every hand-reviewed key names a phrasebook line of that language (so the script can protect it)."""
    for lang, keys in phrasebook.REVIEWED.items():
        assert set(keys) <= set(PHRASES[lang]), lang


@pytest.mark.parametrize(("lang", "key", "line", "problem"), [
    ("bn-IN", "ask_quantity", "{name} কত চাই?", "placeholders must be exactly"),
    ("te-IN", "filler", "ఒక్క క్షణం, stock చూస్తు⟪న్నాను|న్నాను⟫.", "carry no gender"),
    ("as-IN", "anything_else", "আর কিছু?", "never the Bengali র"),
    ("bn-IN", "anything_else", "Anything else?", "not in Bengali"),
    ("mr-IN", "anything_else", "अजून काही? Sure", "English words left untranslated"),
    ("bn-IN", "callback_adjusted", "রাত ৯টার পর call করতে পারি না। {when} call করব?", "digits 0-9"),
    ("as-IN", "last_orders", "আপোনাৰ যোৱা orders: {items}。", "punctuation"),
])
def test_FR03_validator_rejects_broken_drafts(lang: str, key: str, line: str, problem: str) -> None:
    """The drafting script's validator refuses broken drafts, so a rerun never writes such a line.

    Covered: wrong placeholders, a gender marker in a language without speaker gender, the Bengali র in Assamese,
    an English line, a stray English word, native-script digits and CJK punctuation.
    """
    problems = _builder().validate(lang, key, line)
    assert any(problem in p for p in problems), problems


@pytest.mark.parametrize("lang", LANGS)
def test_FR03_validator_accepts_every_drafted_line(lang: str) -> None:
    """Every line in the phrasebook passes the drafting script's validator.

    Exception: a placeholder-only line such as Telugu ``brand_line_same`` "{pack} {qty} {unit}", which is native once
    the unit word is filled in.
    """
    validate = _builder().validate
    placeholder_only = {k for k, v in PHRASES[lang].items() if not re.sub(r"\{[^{}]*\}|[\s,.:;?!]", "", v)}
    bad = {k: validate(lang, k, v) for k, v in PHRASES[lang].items() if k not in placeholder_only}
    assert not {k: p for k, p in bad.items() if p}
