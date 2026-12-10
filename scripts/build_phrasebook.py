#!/usr/bin/env python3
"""Draft the phrasebook: native spoken lines for the eight languages that ``templates.T`` covers only in part.

What it does
------------
``templates.T`` holds every spoken line by hand in Hindi, English and Tamil, but only the opening and a few fixed
lines in Telugu, Kannada, Malayalam, Marathi, Gujarati, Bengali, Odia and Assamese. For each of those eight
languages this script takes every key of ``T["en-IN"]`` that has no native line yet, asks a Gemini model to draft
the spoken line (meaning from the English line, register from the Hindi line), validates every draft, re-asks the
model for the drafts that fail, and writes the result into the generated block of
``src/telecaller/dialogue/phrasebook.py`` (``PHRASES`` and ``UNIT_WORDS``). ``templates.say()`` reads that block
first for those languages.

Validation per line: the placeholder set equals the English source's; ``⟪feminine|masculine⟫`` markers are
well-formed and appear only in languages whose first-person words agree with the speaker's gender; the line is in
the target script (no English sentence left, no Hindi or Bengali letters leaking into another script); its length
is at most ~1.6x the longer of the English and Hindi lines. Drafts still failing after the re-asks are listed in
``PENDING_KEYS`` (the offline test tolerates exactly those) and are retried on the next run.

Why it exists
-------------
* Decision: model drafts plus code validation plus a hand spot-check, over hand-writing ~800 lines or shipping
  English fallbacks, because a call must not drop into English mid-conversation and the lines need the everyday
  register a shopkeeper hears from a sales rep; code checks catch the mechanical errors (placeholders, markers,
  script) and the native-speaker listen test stays the final gate.
* Decision: rerunnable and additive (``--only-missing`` is the default): existing entries, including lines corrected
  by hand, are kept; keys listed in ``phrasebook.REVIEWED`` are never redrafted unless asked explicitly.
* Stale lines: a line whose English source changed is redrafted on the next run. A placeholder change always forces
  the redraft (the old line could not be formatted); a wording change is detected against ``phrasebook.SOURCE_EN``
  (the English line each key was drafted from) and redrafts the key unless it is hand-reviewed, in which case the
  run prints a note to check it by hand. Keys removed from ``templates.T`` are dropped.

Usage
-----
    .venv/bin/python scripts/build_phrasebook.py                         # draft every missing key, all 8 languages
    .venv/bin/python scripts/build_phrasebook.py --dry-run               # show what would be drafted, no API call
    .venv/bin/python scripts/build_phrasebook.py --languages bn-IN as-IN --keys filler busy
    .venv/bin/python scripts/build_phrasebook.py --keys filler --no-only-missing   # redraft keys that exist

``GEMINI_API_KEY`` is read from ``.env`` with python-dotenv and sent only in the ``x-goog-api-key`` header; it is
never printed or logged. Raw drafts and validation notes go to ``outputs/phrasebook/last_run.json`` (git-ignored).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import string
import sys
import time
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from telecaller.dialogue import phrasebook  # noqa: E402  (path set up above)
from telecaller.dialogue.templates import GENDER_MARKER, HAND_WRITTEN, UNITS, T  # noqa: E402

PHRASEBOOK_PATH = ROOT / "src" / "telecaller" / "dialogue" / "phrasebook.py"
RUN_LOG = ROOT / "outputs" / "phrasebook" / "last_run.json"
API_BASE = "https://generativelanguage.googleapis.com/v1beta"

#: Used when the key lists no "pro"-class model.
FALLBACK_MODEL = "gemini-3.6-flash"

#: The block of ``phrasebook.py`` this script owns; everything outside it is hand-maintained and kept verbatim.
BEGIN_MARK = "# --- BEGIN GENERATED BLOCK (scripts/build_phrasebook.py) ---"
END_MARK = "# --- END GENERATED BLOCK ---"

#: Prefix for the unit-word pseudo keys drafted with the lines (``unit:piece`` -> ``UNIT_WORDS[lang]["piece"]``).
UNIT_PREFIX = "unit:"

#: Keys whose English line is placeholders and punctuation only, so the native line is legitimately identical.
PLACEHOLDER_ONLY_KEYS = frozenset({"readback_line"})


@dataclass(frozen=True)
class LanguageSpec:
    """What the model and the validator need to know about one target language.

    Attributes:
        name: English name of the language.
        native: The language's own name in its script (used by ``language_switched``).
        script: Name of the script.
        letters: Regex character class of the script's letters.
        gendered: Whether speaker-gender markers may appear (first-person words agree with the speaker).
        rupee: The everyday word for rupees in this language (as in the existing read-back line).
        guide: Language-specific instructions (gender, register, orthography).
    """

    name: str
    native: str
    script: str
    letters: str
    gendered: bool
    rupee: str
    guide: str


NO_GENDER = ("First-person verbs in {name} do not change with the speaker's gender: never write a ⟪...|...⟫ "
             "marker in {name}.")

LANGUAGES: dict[str, LanguageSpec] = {
    "te-IN": LanguageSpec(
        "Telugu", "తెలుగు", "Telugu", r"[\u0C00-\u0C7F]", False, "రూపాయలు",
        NO_GENDER.format(name="Telugu") + " Address the shopkeeper as మీరు with polite -అండి forms; spoken "
        "Telugu (వ్యావహారిక), not bookish (గ్రాంథిక)."),
    "kn-IN": LanguageSpec(
        "Kannada", "ಕನ್ನಡ", "Kannada", r"[\u0C80-\u0CFF]", True, "ರೂಪಾಯಿ",
        "Kannada first-person verbs are gender-neutral. Only a word that describes the speaker as a person "
        "changes: '⟪ಒಬ್ಬಳು|ಒಬ್ಬ⟫ AI assistant'. Most lines need no marker. Address the shopkeeper as ನೀವು with "
        "polite forms (ಹೇಳಿ, ಕಳುಹಿಸಲೇ?); everyday spoken Kannada (ಇವತ್ತು, not ಈ ದಿನ)."),
    "ml-IN": LanguageSpec(
        "Malayalam", "മലയാളം", "Malayalam", r"[\u0D00-\u0D7F]", False, "രൂപ",
        NO_GENDER.format(name="Malayalam") + " Polite spoken Malayalam (നിങ്ങൾ / polite request forms such as "
        "പറഞ്ഞോളൂ, അയയ്ക്കട്ടെ?), not formal written style."),
    "mr-IN": LanguageSpec(
        "Marathi", "मराठी", "Devanagari", r"[\u0900-\u097F]", True, "रुपये",
        "Marathi first-person forms that change with the speaker's gender carry a marker: present habitual "
        "'कर⟪ते|तो⟫', 'शक⟪ते|तो⟫' ('पाठवू शक⟪ते|तो⟫'), an inflected progressive participle ('बोल⟪ते|तो⟫ आहे'; "
        "prefer the neutral 'बोलत आहे'), intransitive past 'मी समज⟪ले|लो⟫' (prefer the neutral 'समजलं'), and a "
        "genitive before a noun meaning the speaker ('Marico ⟪ची|चा⟫ AI assistant'). Future 'करेन', 'पाठवेन' and "
        "'करू का?', 'पाठवू?' are neutral: no marker. Address the shopkeeper as तुम्ही/आपण; Marathi words, never Hindi "
        "ones (हो/नाही, आज, पाठवू, सांगा)."),
    "gu-IN": LanguageSpec(
        "Gujarati", "ગુજરાતી", "Gujarati", r"[\u0A80-\u0AFF]", True, "રૂપિયા",
        "Gujarati first-person forms that change with the speaker's gender carry a marker: progressive "
        "'કરી ⟪રહી|રહ્યો⟫ છું', 'તપાસી ⟪રહી|રહ્યો⟫ છું'; intransitive past 'હું સમજી ⟪ગઈ|ગયો⟫' (or the neutral "
        "'સમજાઈ ગયું'); a genitive before a noun meaning the speaker ('Marico ⟪ની|નો⟫ AI assistant'). Future "
        "'કરીશ', 'મોકલું?', 'કરી શકું છું' are neutral: no marker. Words that agree with another noun (call, order, "
        "team) never take a marker. Address the shopkeeper as તમે/આપ."),
    "bn-IN": LanguageSpec(
        "Bengali", "বাংলা", "Bengali", r"[\u0980-\u09FF]", False, "টাকা",
        NO_GENDER.format(name="Bengali") + " Colloquial standard Bengali (চলিত ভাষা), never সাধু ভাষা; address the "
        "shopkeeper as আপনি. Use Bengali letters (র, ব), never the Assamese ৰ or ৱ."),
    "od-IN": LanguageSpec(
        "Odia", "ଓଡ଼ିଆ", "Odia", r"[\u0B00-\u0B7F]", False, "ଟଙ୍କା",
        NO_GENDER.format(name="Odia") + " Everyday spoken Odia; address the shopkeeper as ଆପଣ (ଆପଣଙ୍କ, -ନ୍ତୁ forms)."),
    "as-IN": LanguageSpec(
        "Assamese", "অসমীয়া", "Assamese (Bengali-Assamese script)", r"[\u0980-\u09FF]", True, "টকা",
        "Assamese verbs are gender-neutral. Only the person classifier for the speaker changes: "
        "'⟪এজনী|এজন⟫ AI assistant'. Most lines need no marker. Write Assamese, not Bengali: the letters ৰ and ৱ "
        "(never the Bengali র), Assamese words (মই, আপুনি/আপোনাৰ, নেকি, কৰিম, পঠিয়াম); address the shopkeeper as "
        "আপুনি."),
}

#: What code puts into each placeholder at call time (the model must keep the placeholder and fit it naturally).
PLACEHOLDERS: dict[str, str] = {
    "name": "product name with pack size, Latin script, e.g. 'Parachute Coconut Oil 500 ml'",
    "alt_name": "another product name with pack size (the in-stock alternative), Latin script",
    "pack": "a pack size such as '500 ml', or a product name, Latin script",
    "unit": "the selling-unit word already in this language (the piece/pack word); never add another unit word",
    "alt_unit": "the selling-unit word of the alternative, already in this language",
    "qty": "a quantity in digits", "available": "units in stock, digits", "alt_stock": "units in stock, digits",
    "last": "the last order's quantity, digits only (no unit)", "usual": "the usual quantity, digits",
    "days": "a number of days, digits", "n": "a number of items, digits", "volume": "litres, digits",
    "n_small": "number of 1-litre packs, digits", "n_big": "number of 5-litre packs, digits",
    "old": "the earlier quantity, digits", "new": "the new quantity, digits",
    "a": "a number the agent heard, digits", "b": "a similar-sounding number, digits",
    "total": "an amount in rupees, digits (write the rupee word after it where English says 'rupees')",
    "price": "the shopkeeper's buying rate in rupees, digits", "mrp": "the MRP in rupees, digits",
    "margin": "the shopkeeper's margin in rupees, digits",
    "date": "day and month, e.g. '8 November'",
    "when": "a callback time phrase such as 'tomorrow at 6 PM' (an adverbial of time: '{when} I will call')",
    "options": "two or three product names or numbers already joined, e.g. 'Parachute 500 ml / Parachute 1 litre'",
    "lines": "order items already rendered in this language, e.g. 'Parachute Coconut Oil 500 ml, 10 <unit>'",
    "agent": "the agent's first name (Sanchita or Aditya)",
    "shop": "the shop's name, Latin script, e.g. 'Sharma Traders'", "city": "the city's name, Latin script",
    "text": "the shopkeeper's own words for a product Marico does not sell",
    "items": "a list of products (with quantities or dates) already joined, e.g. 'Parachute Coconut Oil 500 ml, "
             "Saffola Gold 1 litre'",
    "guess": "the quantity the agent thinks was meant, digits", "brand": "a Marico brand name, Latin script",
    "avg": "units sold per month, digits", "horizon": "a number of days, digits",
    "on_hand": "units probably still on the shelf, digits",
}

#: Context for keys whose use is not obvious from the line alone.
KEY_NOTES: dict[str, str] = {
    "suggest_intro": "lead-in said right before a product suggestion; ends with a colon",
    "brand_history_same": "{lines} lists two packs of one brand bought on the same day",
    "brand_history_each": "{lines} lists each pack with its own last order",
    "brand_line_same": "a fragment inside {lines}; no final punctuation",
    "brand_line_each": "a fragment inside {lines}; no final punctuation",
    "who_am_i": "answer to 'who is this?'",
    "hold_ack": "the shopkeeper asked the agent to wait a moment",
    "readback_repeat": "repeats the total and asks for a clear yes or no",
    "homophone_one": "{a} is a number the agent may have misheard",
    "homophone": "{a} and {b} are two numbers that sound alike (e.g. 15 and 50)",
    "number_which": "the shopkeeper said a number; ask which product it is for",
    "which_line": "ask which product's quantity should change",
    "stock_changed": "{lines} holds stock_changed_line / stock_changed_gone fragments joined with '; '",
    "stock_changed_line": "a fragment inside stock_changed's {lines}; no final punctuation",
    "stock_changed_gone": "a fragment inside stock_changed's {lines}; no final punctuation",
    "box_total": "after the boxes the shopkeeper mentioned were counted in single units: 'so {qty} {unit}, send it?'",
    "purpose_retry": "asks again for two minutes of the shopkeeper's time",
    "intent_after_refusal": "the shopkeeper refused earlier but now seems to order; check before taking it",
    "repeat_all": "{lines} = the products of the last orders with their quantities",
    "resume_offer": "the previous call dropped in the middle of the order",
    "dnc_confirm": "yes/no check that the shopkeeper wants no more calls",
    "language_switched": "said right after switching to THIS language: 'Sure, let's continue in <this language>'. "
                         "Name this language (not English)",
    "language_offer": "offered when this language cannot be spoken by voice; keep 'Hindi' and 'English' in Latin "
                      "script",
    "purpose": "{last} is the last order's quantity (number only); {days} days have passed since then",
    "recommend": "another product may be running low too; {qty} is a number",
    "oos": "{alt_stock} {alt_unit} = how many of the alternative are in stock",
    "ask_unit": "the shopkeeper said 'box' or 'carton'; the product is ordered in single units, so the agent asks "
               "how many single units",
    "ask_unit_2": "the shopkeeper said 'box' again; give example counts of single units",
    "measure_clarify": "the shopkeeper asked for {volume} litres of an oil sold in 1-litre and 5-litre packs",
    "new_value_check": "earlier {old}, now {new}: make it {new} in total, or {new} more?",
    "partial": "the product was understood, the quantity is missing",
    "not_found": "{text} = the shopkeeper's words for something Marico does not sell",
    "cross_sell": "a product this shop already sells; the margin is the shopkeeper's earning per unit",
    "cross_sell_new": "a product this shop has never stocked",
    "catalog_answer": "answer to 'what do you have?': {items} lists products in stock",
    "last_orders": "answer to 'what did I order last time?': {items} lists last_order_item fragments",
    "last_order_item": "a fragment inside last_orders' {items}; no final punctuation",
    "kept_line": "the shopkeeper decided to keep the quantity as it was",
    "frustration": "the shopkeeper is annoyed about a mistake; the agent apologises and reads the order back",
    "personal_ack": "the shopkeeper mentioned a personal problem (illness, a death in the family)",
    "off_topic": "the shopkeeper asked for something unrelated to Marico orders",
    "abuse_apology": "the shopkeeper got angry or abusive; the agent apologises and offers a human",
    "abuse_close": "the agent ends the call politely after abuse",
    "cancel_check": "the shopkeeper sounded unsure; place the order or drop it?",
    "order_dropped": "the shopkeeper chose not to place the order",
    "dnc_confirm_yes": "confirms the shopkeeper wants no calls at all (yes/no)",
    "sanity_confirm_guess": "an unusual quantity; {guess} is the likelier number",
    "unit_proposed_check": "a short check of a quantity the agent filled in",
    "why_qty_capped": "explains why the suggested quantity is not higher",
    "readback_intro": "lead-in before the list of order lines; ends with a colon",
    "callback_adjusted": "calls are allowed only until 9 PM, so the agent proposes {when}",
    "human_ack": "passes the request to a human sales representative who will call back; meanwhile offers to take "
                 "today's order",
    "robot_answer": "answer to 'are you a robot / a machine?'",
    "complaint_logged": "the team (not the speaker) will check and call back",
    "insight_ack": "acknowledges market news the shopkeeper shared (e.g. a competitor's scheme)",
    "stock_noted": "acknowledges what the shopkeeper said about their own stock",
    "filler": "said while the agent checks stock",
    "busy": "the shopkeeper is busy right now",
    "repeat_short": "a short 'sorry, did not catch that' (no question)",
    "repeat_short_2": "a short 'sorry, the line is unclear' (no question)",
    "sanity_confirm": "the quantity is unusually large; check it",
    "sanity_confirm_new": "the quantity is unusually large; check it",
    "skip_item": "an item that could not be understood is left for a human sales representative",
}

#: Notes by key pattern, for families of keys (checked when a key has no note of its own).
KEY_PATTERN_NOTES: tuple[tuple[str, str], ...] = (
    (r"(_text$|^text_)", "a WRITTEN chat message in the text channel (not speech): use 'message'/'write' wording "
                         "where the English does; keep 'STOP' in Latin script"),
    (r"^why_", "a short answer to 'why do you suggest this?' giving the data-backed reason"),
)

#: Common English trade words that shopkeepers use as they are; any other Latin word marks an untranslated line.
#: Decision: an allow-list over a "mostly native" ratio, because short lines ("Order confirm ಆಯಿತು") are mostly
#: trade words yet correct, while one stray English word ("Sure", "please") is exactly the leak to catch.
TRADE_WORDS = frozenset("""
ai assistant marico mrp order orders stock stocks pack packs packet packets pcs piece pieces sachet sachets litre
litres liter liters l ml kg g box boxes margin call calls rate rates confirm confirmed cancel cancelled line item
items product products sales representative team system discount credit payment quality record recorded total
suggestion try note noted list ok okay hello hindi english brand brands delivery second minute minutes scheme
schemes offer number pm am size quantity message messages stop parachute saffola livon nihar set wet
""".split())

FORMATTER = string.Formatter()


def placeholders(text: str) -> set[str]:
    """The ``{placeholder}`` names in a template.

    Args:
        text: Template text.

    Returns:
        The set of field names (empty when the text has none).
    """
    return {f for _, f, _, _ in FORMATTER.parse(text) if f}


def strip_placeholders(text: str) -> str:
    """The template text with every ``{placeholder}`` removed (for script and length checks).

    Args:
        text: Template text.

    Returns:
        The literal text only.
    """
    return re.sub(r"\{[^{}]*\}", " ", text)


def validate(lang: str, key: str, line: Any) -> list[str]:
    """Check one drafted line; return the problems (an empty list means the line is accepted).

    Args:
        lang: Target language code.
        key: Template key, or ``unit:<selling unit>`` for a unit word.
        line: The model's draft.

    Returns:
        Human-readable problems, phrased so they can be sent back to the model as fixes.
    """
    spec = LANGUAGES[lang]
    if not isinstance(line, str) or not line.strip():
        return ["empty line"]
    problems: list[str] = []
    if line != line.strip() or "\n" in line:
        problems.append("no leading/trailing spaces or line breaks")
    if key.startswith(UNIT_PREFIX):
        if not re.search(spec.letters, line) and line.lower() not in TRADE_WORDS:
            problems.append(f"write the unit word in {spec.script} script")
        if len(line.split()) > 2 or "{" in line or "⟪" in line:
            problems.append("a unit word is one or two words, with no placeholder or marker")
        return problems
    en = T["en-IN"][key]
    try:
        got = placeholders(line)
    except ValueError:
        return ["unbalanced braces: keep each {placeholder} exactly as in the English line"]
    want = placeholders(en)
    if got != want:
        missing, extra = sorted(want - got), sorted(got - want)
        problems.append(f"placeholders must be exactly {sorted(want)} (missing {missing}, extra {extra}); never "
                        "translate, rename or add a placeholder")
    markers = GENDER_MARKER.findall(line)
    if line.count("⟪") != len(markers) or line.count("⟫") != len(markers):
        problems.append("malformed gender marker: write ⟪feminine form|masculine form⟫")
    if markers and not spec.gendered:
        problems.append(f"{spec.name} first-person words carry no gender: remove every ⟪|⟫ marker")
    if any(not f.strip() or not m.strip() or f == m for f, m in markers):
        problems.append("each gender marker needs two different, non-empty forms ⟪feminine|masculine⟫")
    literal = strip_placeholders(GENDER_MARKER.sub(lambda m: m.group(1), line))
    if key not in PLACEHOLDER_ONLY_KEYS and not re.search(spec.letters, literal):
        problems.append(f"the line is not in {spec.name}: write it in {spec.script} script")
    stray = sorted({w for w in re.findall(r"[A-Za-z]+", literal) if w.lower() not in TRADE_WORDS})
    if stray:
        problems.append(f"English words left untranslated: {stray}; write them in {spec.name} (only trade words "
                        "such as order, stock, pack, margin, call, rate, MRP, confirm stay in Latin script)")
    # The danda (U+0964, U+0965) is shared by Bengali, Odia and Assamese, so only Devanagari letters count as a leak.
    if spec.script != "Devanagari" and re.search(r"[\u0900-\u0963\u0966-\u097F]", literal):
        problems.append("Devanagari (Hindi) letters leaked into the line")
    if re.search(r"[\u0966-\u096F\u09E6-\u09EF\u0AE6-\u0AEF\u0B66-\u0B6F\u0C66-\u0C6F\u0CE6-\u0CEF\u0D66-\u0D6F]",
                 literal):
        problems.append("write numbers with the digits 0-9, as the English line and the placeholders do")
    if re.search(r"[\u3000-\u303F\uFF00-\uFFEF]", literal):
        problems.append("use the language's own punctuation (। or . ? !), not CJK or full-width marks")
    if lang == "as-IN" and "র" in literal:
        problems.append("Assamese uses ৰ, never the Bengali র")
    if lang == "bn-IN" and re.search("[ৰৱ]", literal):
        problems.append("Bengali uses র and ব, never the Assamese ৰ or ৱ")
    hi = T["hi-IN"].get(key, en)
    limit = max(len(en), len(hi)) * 1.6 + 8
    if len(line) > limit:
        problems.append(f"too long ({len(line)} characters, limit {int(limit)}): keep it as short as the English")
    return problems


def stale_reason(lang: str, key: str, line: str | None = None, source: dict[str, str] | None = None) -> str | None:
    """Why a phrasebook line no longer matches its English source, or None when it is current.

    Decision: compare against ``phrasebook.SOURCE_EN`` (the English line each key was drafted from) over hashing or
    timestamps, because the snapshot is readable in review and shows exactly what the draft translated.

    Args:
        lang: Language code.
        key: Template key.
        line: The line to check (default: the current ``PHRASES`` entry).
        source: The English snapshot to compare with (default: ``phrasebook.SOURCE_EN``).

    Returns:
        ``"placeholders"`` when the English line's placeholders changed (the old line would fail to format),
        ``"text"`` when only its wording changed, else None.
    """
    line = phrasebook.PHRASES.get(lang, {}).get(key) if line is None else line
    if line is None or key not in T["en-IN"]:
        return None
    en = T["en-IN"][key]
    if placeholders(line) != placeholders(en):
        return "placeholders"
    seen = (phrasebook.SOURCE_EN if source is None else source).get(key)
    return "text" if seen is not None and seen != en else None


def missing_keys(lang: str, keys: Iterable[str], only_missing: bool,
                 include_reviewed: bool) -> tuple[list[str], list[str]]:
    """The keys to draft for a language, plus notes about stale hand-reviewed lines.

    A key is drafted when it has no native line (in ``PHRASES`` or ``T[lang]``), or when its line is stale: a
    placeholder change always forces a redraft (the old line could not be formatted), a wording change redrafts
    unless the key is hand-reviewed, in which case it is only reported.

    Args:
        lang: Language code.
        keys: Candidate template keys (``unit:`` keys included).
        only_missing: Skip keys that already have a current native line.
        include_reviewed: Also redraft keys listed in ``phrasebook.REVIEWED`` (hand-corrected lines).

    Returns:
        (keys to send to the model in the given order, human-readable notes).
    """
    have = set(phrasebook.PHRASES.get(lang, {})) | set(T.get(lang, {}))
    units = set(phrasebook.UNIT_WORDS.get(lang, {}))
    reviewed = set(phrasebook.REVIEWED.get(lang, ()))
    out: list[str] = []
    notes: list[str] = []
    for k in keys:
        if k.startswith(UNIT_PREFIX):
            if not (only_missing and k[len(UNIT_PREFIX):] in units):
                out.append(k)
            continue
        why = stale_reason(lang, k)
        if why == "placeholders":
            out.append(k)
            notes.append(f"{k}: placeholders changed in the English source; redrafting")
        elif k in reviewed and not include_reviewed:
            if why == "text":
                notes.append(f"{k}: English wording changed; the hand-reviewed line is kept: check it, then set "
                             f"SOURCE_EN[{k!r}] (or rerun with --keys {k} --include-reviewed)")
        elif not (only_missing and k in have and why is None):
            out.append(k)
    return out, notes


def build_prompt(lang: str, keys: list[str], fixes: dict[str, tuple[str, list[str]]] | None) -> tuple[str, str]:
    """System and user prompt for one batch of keys in one language.

    Args:
        lang: Target language code.
        keys: Keys to draft (template keys and ``unit:`` keys).
        fixes: For a re-ask, key -> (previous draft, problems found).

    Returns:
        (system instruction, user message).
    """
    spec = LANGUAGES[lang]
    system = f"""You write the spoken lines of a voice AI sales agent that phones kirana (neighbourhood grocery) shop \
owners in India for Marico, the FMCG company behind Parachute, Saffola, Livon, Nihar and Set Wet. The agent takes \
the shop's order and is open about being an AI assistant. Write each line in {spec.name} ({spec.script} script).

Style: spoken, warm and short, like a friendly sales rep on the phone with a shopkeeper he or she knows; the \
everyday register people really use, not textbook or literary language. Common English trade words that \
shopkeepers use are welcome in Latin script, exactly as the Hindi reference lines do: order, stock, pack, margin, \
call, rate, MRP, confirm, line, item, product, sales representative, team, system, discount, credit, payment, \
quality, record, total, suggestion, try. Everything else is in {spec.script} script. Brand and product names, \
"Marico" and "AI assistant" stay in Latin script.

Rules:
1. Same meaning and speech act as the English line; the Hindi line shows the intended register and tone. A question \
stays a question; a yes/no question stays a yes/no question. Add no facts, promises or extra sentences; keep each \
line about as short as the English.
2. Keep every {{placeholder}} exactly as written (same name, same braces); move it to fit {spec.name} word order, \
add case endings or postpositions after it where the grammar needs them, but never translate, rename, drop or add \
one. Placeholder values (filled in by code at call time):
{chr(10).join(f"   {{{k}}}: {v}" for k, v in PLACEHOLDERS.items())}
3. Numbers arrive as digits through placeholders; never write a number in words and never invent one (keep "9 PM", \
"1 litre", "5 litre", "two minutes" as in the source). Where the English says "rupees", use "{spec.rupee}".
4. {{unit}} already is the unit word; never put a second unit word (piece, pack) next to it.
5. Speaker gender: the agent is a woman or a man depending on the voice. A word that agrees with the SPEAKER's \
gender is written as ⟪feminine form|masculine form⟫ so code can pick the right one. {spec.guide}
6. Address the shopkeeper respectfully, as in the existing lines below. End sentences like the existing lines do.
7. Keys starting with "{UNIT_PREFIX}" ask for the unit word said after a number for that Product_Master selling \
unit (e.g. "10 pieces"): one or two words, the counting form, in {spec.script} script (Hindi uses पीस for piece and \
पैक for the 1-litre and 5-litre packs; Tamil uses பீஸ் and பாக்கெட்).

Return one JSON object that maps every requested key to its line."""
    existing = {**T.get(lang, {}), **phrasebook.PHRASES.get(lang, {})}
    items = []
    for k in keys:
        if k.startswith(UNIT_PREFIX):
            unit = k[len(UNIT_PREFIX):]
            items.append({"key": k, "english": UNITS["en-IN"].get(unit, unit), "hindi": UNITS["hi-IN"].get(unit, "")})
            continue
        item = {"key": k, "english": T["en-IN"][k], "hindi": T["hi-IN"].get(k, "")}
        if lang in ("te-IN", "kn-IN", "ml-IN") and k in T["ta-IN"]:
            item["tamil"] = T["ta-IN"][k]
        note = KEY_NOTES.get(k) or next((n for pat, n in KEY_PATTERN_NOTES if re.search(pat, k)), None)
        if note:
            item["note"] = note
        if fixes and k in fixes:
            item["your_previous_draft"], item["fix_these_problems"] = fixes[k]
        items.append(item)
    user = (f"Existing {spec.name} lines of this agent (keep the same voice and wording style):\n"
            f"{json.dumps(existing, ensure_ascii=False, indent=1)}\n\n"
            f"Write the {spec.name} line for each of these keys:\n{json.dumps(items, ensure_ascii=False, indent=1)}")
    return system, user


class Gemini:
    """Minimal Gemini API client (JSON-mode ``generateContent``) that never exposes the key.

    Decision: plain ``httpx`` REST over an SDK, because the project already talks to Gemini this way
    (``providers/llm.py``) and the script then needs no extra dependency.
    """

    def __init__(self, api_key: str, model: str, temperature: float, timeout_s: float = 600.0) -> None:
        """Create the client.

        Args:
            api_key: Gemini API key (kept in memory, sent only in the ``x-goog-api-key`` header).
            model: Model id such as ``gemini-3.1-pro-preview``.
            temperature: Sampling temperature.
            timeout_s: Per-request timeout in seconds.
        """
        self._client = httpx.Client(headers={"x-goog-api-key": api_key}, timeout=timeout_s)
        self.model = model
        self.temperature = temperature

    def draft(self, system: str, user: str, keys: list[str]) -> dict[str, Any]:
        """Ask for one JSON object with exactly ``keys`` (string values), with retries on 429/5xx.

        Args:
            system: System instruction.
            user: User message.
            keys: Keys the response schema requires.

        Returns:
            The parsed object (may still contain invalid lines; the caller validates).

        Raises:
            RuntimeError: When every attempt fails.
        """
        schema = {"type": "OBJECT", "properties": {k: {"type": "STRING"} for k in keys}, "required": keys,
                  "propertyOrdering": keys}
        body = {"systemInstruction": {"parts": [{"text": system}]},
                "contents": [{"role": "user", "parts": [{"text": user}]}],
                "generationConfig": {"temperature": self.temperature, "responseMimeType": "application/json",
                                     "responseSchema": schema}}
        url = f"{API_BASE}/models/{self.model}:generateContent"
        last = ""
        for attempt in range(4):
            try:
                r = self._client.post(url, json=body)
            except httpx.HTTPError as exc:
                last = type(exc).__name__
            else:
                if r.status_code == 200:
                    parts = r.json().get("candidates", [{}])[0].get("content", {}).get("parts", [])
                    text = "".join(p.get("text", "") for p in parts if not p.get("thought"))
                    try:
                        return json.loads(text)
                    except json.JSONDecodeError:
                        last = "invalid JSON"
                else:
                    last = f"HTTP {r.status_code}"
                    if r.status_code not in (408, 429, 500, 502, 503, 504):
                        break
            time.sleep(5 * (attempt + 1))
        raise RuntimeError(f"{self.model}: {last}")


def pick_model(api_key: str, override: str | None) -> str:
    """The model to draft with: the override, else the newest "pro" model the key can call, else the fallback.

    Decision: the newest pinned ``gemini-<version>-pro[-preview]`` id over the ``gemini-pro-latest`` alias, because
    the alias can move between runs while the phrasebook should record exactly which model drafted it.

    Args:
        api_key: Gemini API key.
        override: A model id given on the command line, or None.

    Returns:
        The model id.
    """
    if override:
        return override
    try:
        r = httpx.get(f"{API_BASE}/models", params={"pageSize": 500}, headers={"x-goog-api-key": api_key}, timeout=30)
        names = [m["name"].removeprefix("models/") for m in r.json().get("models", [])
                 if "generateContent" in m.get("supportedGenerationMethods", [])]
    except (httpx.HTTPError, ValueError, KeyError):
        return FALLBACK_MODEL
    pros = []
    for n in names:
        m = re.fullmatch(r"gemini-(\d+(?:\.\d+)?)-pro(-preview)?", n)
        if m:
            pros.append((float(m.group(1)), m.group(2) is None, n))
    return max(pros)[2] if pros else FALLBACK_MODEL


def draft_language(client: Gemini, lang: str, keys: list[str], batch_size: int, rounds: int) -> dict[str, Any]:
    """Draft, validate and re-ask for one language.

    Args:
        client: The Gemini client.
        lang: Language code.
        keys: Keys to draft.
        batch_size: Keys per request.
        rounds: Re-ask rounds for drafts that fail validation.

    Returns:
        ``{"accepted": {key: line}, "failed": {key: [draft, problems]}, "errors": [...]}``.
    """
    accepted: dict[str, str] = {}
    failed: dict[str, tuple[str, list[str]]] = {}
    errors: list[str] = []
    for i in range(0, len(keys), batch_size):
        batch = keys[i:i + batch_size]
        try:
            got = client.draft(*build_prompt(lang, batch, None), batch)
        except RuntimeError as exc:
            errors.append(str(exc))
            failed.update({k: ("", ["request failed"]) for k in batch})
            continue
        for k in batch:
            line = got.get(k, "")
            problems = validate(lang, k, line)
            if problems:
                failed[k] = (str(line), problems)
            else:
                accepted[k] = line
        print(f"[{lang}] batch {i // batch_size + 1}: {len(batch)} keys, {len(failed)} to fix so far", flush=True)
    for r in range(rounds):
        if not failed:
            break
        retry = dict(failed)
        failed = {}
        keys_r = list(retry)
        try:
            got = client.draft(*build_prompt(lang, keys_r, retry), keys_r)
        except RuntimeError as exc:
            errors.append(str(exc))
            failed = retry
            continue
        for k in keys_r:
            line = got.get(k, "")
            problems = validate(lang, k, line)
            if problems:
                failed[k] = (str(line), problems)
            else:
                accepted[k] = line
        print(f"[{lang}] re-ask {r + 1}: {len(keys_r)} keys, {len(failed)} still failing", flush=True)
    return {"accepted": accepted, "failed": {k: list(v) for k, v in failed.items()}, "errors": errors}


def py_str(text: str, indent: int, width: int = 120) -> str:
    """A Python string literal for ``text``, wrapped at spaces into implicitly concatenated parts.

    Args:
        text: The string.
        indent: Column where the first literal starts (continuation lines align under it).
        width: Maximum physical line length.

    Returns:
        Source text for the literal (no trailing comma).
    """
    def lit(s: str) -> str:
        return json.dumps(s, ensure_ascii=False)

    room = width - indent - 2  # quotes
    if len(lit(text)) <= width - indent - 1:
        return lit(text)
    parts, current = [], ""
    for word in re.split(r"(?<= )", text):
        if current and len(lit(current + word)) > room:
            parts.append(current)
            current = word
        else:
            current += word
    parts.append(current)
    return ("\n" + " " * indent).join(lit(p) for p in parts)


def render_block(phrases: dict[str, dict[str, str]], units: dict[str, dict[str, str]], model: str,
                 pending: dict[str, list[str]], source: dict[str, str]) -> str:
    """Source text of the generated block (between the begin and end markers).

    Args:
        phrases: Language -> key -> line.
        units: Language -> selling unit -> word.
        model: Model id recorded as ``DRAFT_MODEL``.
        pending: Language -> keys that still failed validation.
        source: Key -> the English line the drafts were made from (``SOURCE_EN``).

    Returns:
        The block, markers included, ending with a newline.
    """
    order = [lang for lang in LANGUAGES if lang in phrases or lang in units or lang in pending]
    out = [BEGIN_MARK,
           "# Rewritten by the script: it keeps every existing entry (hand corrections included) and adds the missing",
           "# keys. Edit lines here freely; list hand-corrected keys in REVIEWED (below the block) so they are never",
           "# redrafted.",
           "",
           "#: Gemini model that drafted the lines (scripts/build_phrasebook.py picks the newest pro model available).",
           f"DRAFT_MODEL = {json.dumps(model)}",
           "",
           "#: Language code -> template key -> spoken line (native script, English trade words in Latin script).",
           "PHRASES: dict[str, dict[str, str]] = {"]
    for lang in order:
        out.append(f"    {json.dumps(lang)}: {{")
        for key in sorted(phrases.get(lang, {})):
            head = f"        {json.dumps(key)}: "
            out.append(head + py_str(phrases[lang][key], len(head)) + ",")
        out.append("    },")
    out.append("}")
    out += ["", "#: Language code -> Product_Master Selling_Unit -> unit word spoken after a number.",
            "UNIT_WORDS: dict[str, dict[str, str]] = {"]
    for lang in order:
        if units.get(lang):
            body = ", ".join(f"{json.dumps(u)}: {json.dumps(w, ensure_ascii=False)}"
                             for u, w in sorted(units[lang].items()))
            out.append(f"    {json.dumps(lang)}: {{{body}}},")
    out.append("}")
    out += ["", "#: Keys whose drafts still failed validation on the last run; the next run retries them (it should "
            "leave this empty).", "PENDING_KEYS: dict[str, tuple[str, ...]] = {"]
    for lang in order:
        if pending.get(lang):
            out.append(f"    {json.dumps(lang)}: ({', '.join(json.dumps(k) for k in sorted(pending[lang]))},),")
    out += ["}", "",
            "#: Template key -> the English line the drafts above were made from; a rerun redrafts a key whose English",
            "#: line has changed since (hand-reviewed keys are reported instead).",
            "SOURCE_EN: dict[str, str] = {"]
    for key in sorted(source):
        head = f"    {json.dumps(key)}: "
        out.append(head + py_str(source[key], len(head)) + ",")
    out += ["}", END_MARK, ""]
    return "\n".join(out)


def write_phrasebook(block: str) -> None:
    """Replace the generated block of ``phrasebook.py`` (or append it after the imports if it is missing).

    Args:
        block: The new block text.

    Raises:
        SystemExit: When the file has a begin marker but no end marker.
    """
    src = PHRASEBOOK_PATH.read_text(encoding="utf-8")
    if BEGIN_MARK in src:
        if END_MARK not in src:
            raise SystemExit(f"{PHRASEBOOK_PATH}: begin marker without end marker; fix the file by hand")
        head, rest = src.split(BEGIN_MARK, 1)
        tail = rest.split(END_MARK, 1)[1].lstrip("\n")
        new = head + block + ("\n" + tail if tail else "")
    else:
        new = src.rstrip("\n") + "\n\n" + block
    PHRASEBOOK_PATH.write_text(new, encoding="utf-8")


def _merge(results: dict[str, Any], obsolete: dict[str, list[str]]) -> tuple[dict, dict]:
    """Current phrasebook entries plus this run's accepted drafts, minus keys no longer in ``templates.T``.

    Args:
        results: Language -> ``draft_language`` result.
        obsolete: Language -> keys to drop.

    Returns:
        (phrases, unit words) to write.
    """
    phrases = {lang: dict(v) for lang, v in phrasebook.PHRASES.items()}
    units = {lang: dict(v) for lang, v in phrasebook.UNIT_WORDS.items()}
    for lang, ks in obsolete.items():
        for k in ks:
            phrases[lang].pop(k, None)
    for lang, res in results.items():
        for k, line in res["accepted"].items():
            if k.startswith(UNIT_PREFIX):
                units.setdefault(lang, {})[k[len(UNIT_PREFIX):]] = line
            else:
                phrases.setdefault(lang, {})[k] = line
    return phrases, units


def _snapshot(results: dict[str, Any], phrases: dict[str, dict[str, str]]) -> dict[str, str]:
    """The new ``SOURCE_EN``: a key moves to its current English line once no language still holds a stale line.

    Decision: one shared snapshot over one per language, because the languages are normally drafted together; a
    key redrafted for only some languages keeps its old snapshot, so the others are still detected as stale (the
    redrafted ones are then redrafted once more, which costs a request but never hides a stale line).

    Args:
        results: Language -> ``draft_language`` result for this run.
        phrases: The merged phrases about to be written.

    Returns:
        Key -> English line.
    """
    old = dict(phrasebook.SOURCE_EN)
    source = {k: v for k, v in old.items() if k in T["en-IN"]}
    for key, en in T["en-IN"].items():
        holders = [lang for lang in LANGUAGES if key in phrases.get(lang, {})]
        if not holders:
            continue
        fresh = {lang for lang in holders if key in results.get(lang, {}).get("accepted", {})}
        if all(lang in fresh or stale_reason(lang, key, phrases[lang][key], old) is None for lang in holders):
            source[key] = en
    return source


def main(argv: list[str] | None = None) -> int:
    """Command-line entry point.

    Args:
        argv: Arguments (defaults to ``sys.argv[1:]``).

    Returns:
        Process exit code: 0 when every requested key is covered, 1 when some keys are still pending.
    """
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--languages", nargs="+", default=list(LANGUAGES), choices=list(LANGUAGES), metavar="LANG",
                    help="language codes to draft (default: all eight)")
    ap.add_argument("--keys", nargs="+", help="template keys to draft (default: every key of T['en-IN'] plus the "
                    "unit words)")
    ap.add_argument("--only-missing", action=argparse.BooleanOptionalAction, default=True,
                    help="skip keys that already have a native line (default); --no-only-missing redrafts them")
    ap.add_argument("--include-reviewed", action="store_true",
                    help="also redraft keys listed in phrasebook.REVIEWED (hand-corrected lines)")
    ap.add_argument("--dry-run", action="store_true", help="list the keys that would be drafted; no API call")
    ap.add_argument("--model", help="model id (default: newest pro model the key can use, else gemini-3.6-flash)")
    # Decision: a low temperature over the model default, because these are fixed lines that should come out the
    # same way on a rerun; the validator and re-ask loop catch the rare malformed draft.
    ap.add_argument("--temperature", type=float, default=0.3)
    ap.add_argument("--batch-size", type=int, default=40)
    ap.add_argument("--rounds", type=int, default=2, help="re-ask rounds for drafts that fail validation")
    args = ap.parse_args(argv)

    for lang in args.languages:
        if lang in HAND_WRITTEN:
            raise SystemExit(f"{lang} is written by hand in templates.T")
    unknown = [k for k in args.keys or [] if k not in T["en-IN"] and not k.startswith(UNIT_PREFIX)]
    if unknown:
        raise SystemExit(f"unknown template keys: {unknown}")
    keys = args.keys or [*T["en-IN"], *(UNIT_PREFIX + u for u in UNITS["en-IN"])]
    plan: dict[str, list[str]] = {}
    for lang in args.languages:
        todo, notes = missing_keys(lang, keys, args.only_missing, args.include_reviewed)
        for note in notes:
            print(f"[{lang}] {note}", flush=True)
        if todo:
            plan[lang] = todo
            print(f"{lang}: {len(todo)} keys to draft", flush=True)
    obsolete = {lang: sorted(set(v) - set(T["en-IN"])) for lang, v in phrasebook.PHRASES.items()}
    obsolete = {lang: ks for lang, ks in obsolete.items() if ks}
    if obsolete:
        print(f"keys no longer in templates.T (removed on write): {obsolete}", flush=True)
    if args.dry_run or not (plan or obsolete):
        print("nothing to draft" if not (plan or obsolete) else "dry run: no request sent")
        return 0
    if not plan:
        write_phrasebook(render_block(*_merge({}, obsolete), getattr(phrasebook, "DRAFT_MODEL", "") or "-",
                                      {lang: list(v) for lang, v in phrasebook.PENDING_KEYS.items()},
                                      _snapshot({}, {})))
        print(f"wrote {PHRASEBOOK_PATH.relative_to(ROOT)} (obsolete keys removed)")
        return 0

    load_dotenv(ROOT / ".env")
    api_key = os.environ.get("GEMINI_API_KEY", "")
    if not api_key:
        raise SystemExit("GEMINI_API_KEY is not set in .env")
    model = pick_model(api_key, args.model)
    print(f"model: {model}", flush=True)
    client = Gemini(api_key, model, args.temperature)
    # Decision: one thread per language over a single sequential loop, because the languages are independent and
    # each request spends most of its time in the model; eight concurrent requests stay far below the rate limit.
    with ThreadPoolExecutor(max_workers=len(plan)) as pool:
        futures = {lang: pool.submit(draft_language, client, lang, ks, args.batch_size, args.rounds)
                   for lang, ks in plan.items()}
        results = {lang: f.result() for lang, f in futures.items()}

    phrases, units = _merge(results, obsolete)
    pending = {lang: list(v) for lang, v in phrasebook.PENDING_KEYS.items()}
    for lang, res in results.items():
        still = {k for k in res["failed"] if not k.startswith(UNIT_PREFIX)}
        pending[lang] = sorted((set(pending.get(lang, [])) - set(res["accepted"])) | still)
        for k in still:  # a stale line that failed to redraft would break formatting: drop it, English is safer
            if stale_reason(lang, k) == "placeholders":
                phrases.get(lang, {}).pop(k, None)
    pending = {lang: ks for lang, ks in pending.items() if ks and set(ks) & set(T["en-IN"])}
    models = [m for m in getattr(phrasebook, "DRAFT_MODEL", "").split(", ") if m]
    recorded = ", ".join(models if model in models else [*models, model])
    write_phrasebook(render_block(phrases, units, recorded, pending, _snapshot(results, phrases)))
    RUN_LOG.parent.mkdir(parents=True, exist_ok=True)
    RUN_LOG.write_text(json.dumps({"model": model, "at": datetime.now().isoformat(timespec="seconds"),
                                   "results": results}, ensure_ascii=False, indent=1), encoding="utf-8")
    for lang, res in results.items():
        print(f"{lang}: {len(res['accepted'])} accepted, {len(res['failed'])} failed"
              + (f", errors: {res['errors']}" if res["errors"] else ""))
    print(f"wrote {PHRASEBOOK_PATH.relative_to(ROOT)}; run log {RUN_LOG.relative_to(ROOT)}")
    return 1 if pending else 0


if __name__ == "__main__":
    sys.exit(main())
