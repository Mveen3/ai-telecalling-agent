"""Persona-aware templates: the voice preset decides the agent's name and the grammar of its first-person lines.

The agent can speak as "Sanchita" (female voice) or "Aditya" (male voice). Every spoken template carries the name as
``{agent}`` and marks each word that agrees with the SPEAKER as ``⟪feminine|masculine⟫``; words that agree with
another noun ("यह call ... record हो रही है") must stay unchanged in both voices. These tests render every key in
every language for both genders, so a malformed marker, a leftover hard-coded name or an unfilled placeholder fails
here instead of being spoken on a live call.
REQ: FR-03 (natural, persona-consistent speech), FR-02 (AI disclosure in the opening), S1 (voice kept on a switch).
"""

from __future__ import annotations

import string

import pytest

from telecaller.config import Settings
from telecaller.data.repository import SQLiteRepository
from telecaller.dialogue.engine import DialogueEngine
from telecaller.dialogue.templates import GENDER_MARKER, T, render_gender, say

#: Both personas configured in ``config/settings.yaml`` (voice id -> (gender, agent name)).
PERSONAS = {"sanchita": ("female", "Sanchita"), "aditya": ("male", "Aditya")}


def _placeholders() -> set[str]:
    """Every ``{field}`` used by any template except ``{agent}`` (which ``say`` fills itself).

    Returns:
        The placeholder names.
    """
    names: set[str] = set()
    for table in T.values():
        for text in table.values():
            names |= {f for _, f, _, _ in string.Formatter().parse(text) if f}
    return names - {"agent"}


#: One dummy value per placeholder, so any key renders without a KeyError.
VALUES = {name: f"<{name}>" for name in _placeholders()}
#: Every key that exists in any language (missing keys fall back to English by design).
ALL_KEYS = sorted(set().union(*(set(table) for table in T.values())))


@pytest.mark.parametrize("language", sorted(T))
@pytest.mark.parametrize("voice", sorted(PERSONAS))
def test_FR03_every_key_renders_cleanly_for_both_voices(language: str, voice: str) -> None:
    """Every key in every language renders with no marker, brace or hard-coded old name left over."""
    gender, agent = PERSONAS[voice]
    for key in ALL_KEYS:
        line = say(language, key, gender=gender, agent=agent, **VALUES)
        assert "⟪" not in line and "⟫" not in line, (language, key, line)
        assert "{" not in line and "}" not in line, (language, key, line)
        assert "Priya" not in line, (language, key, line)


@pytest.mark.parametrize("language", sorted(T))
def test_FR02_opening_names_the_active_agent(language: str) -> None:
    """The opening (AI disclosure) speaks the active preset's name, never the other persona's."""
    for gender, agent in PERSONAS.values():
        line = say(language, "opening", gender=gender, agent=agent, shop="Sharma Agency", city="Patna")
        other = "Aditya" if agent == "Sanchita" else "Sanchita"
        assert agent in line and other not in line and "AI" in line


def test_FR03_markers_are_well_formed() -> None:
    """Each template has balanced markers, each with exactly one ``|`` (else the marker would be spoken)."""
    for language, table in T.items():
        for key, text in table.items():
            assert text.count("⟪") == text.count("⟫"), (language, key)
            assert len(GENDER_MARKER.findall(text)) == text.count("⟪"), (language, key)


@pytest.mark.parametrize(("key", "feminine", "masculine"), [
    ("opening", "बोल रही हूँ", "बोल रहा हूँ"),
    ("opening", "बात कर रही हूँ", "बात कर रहा हूँ"),
    ("callback_booked", "करूँगी", "करूँगा"),
    ("dnc_ack", "समझ गई", "समझ गया"),
    ("human_ack", "पहुँचा रही हूँ", "पहुँचा रहा हूँ"),
    ("robot_answer", "Marico की AI assistant", "Marico का AI assistant"),
    ("robot_answer", "करवा सकती हूँ", "करवा सकता हूँ"),
    ("insight_ack", "समझ गई", "समझ गया"),
    ("filler", "कर रही हूँ", "कर रहा हूँ"),
])
def test_FR03_hindi_first_person_forms_follow_the_voice(key: str, feminine: str, masculine: str) -> None:
    """Hindi verbs that agree with the speaker use रही/करूँगी for Sanchita and रहा/करूँगा for Aditya."""
    female = say("hi-IN", key, gender="female", agent="Sanchita", **VALUES)
    male = say("hi-IN", key, gender="male", agent="Aditya", **VALUES)
    assert feminine in female and masculine not in female
    assert masculine in male and feminine not in male


@pytest.mark.parametrize(("language", "key", "feminine", "masculine"), [
    ("mr-IN", "readback_intro", "confirm करते", "confirm करतो"),
    ("gu-IN", "opening", "વાત કરી રહી છું", "વાત કરી રહ્યો છું"),
    ("kn-IN", "opening", "ಒಬ್ಬಳು AI assistant", "ಒಬ್ಬ AI assistant"),
    ("as-IN", "opening", "এজনী AI assistant", "এজন AI assistant"),
])
def test_FR03_other_languages_mark_speaker_gender(language: str, key: str, feminine: str, masculine: str) -> None:
    """Marathi present tense, Gujarati progressive and Kannada/Assamese person classifiers follow the voice."""
    assert feminine in say(language, key, gender="female", agent="Sanchita", **VALUES)
    assert masculine in say(language, key, gender="male", agent="Aditya", **VALUES)


@pytest.mark.parametrize(("language", "key", "phrase"), [
    ("hi-IN", "opening", "record हो रही है"),          # agrees with "call", not with the speaker
    ("hi-IN", "complaint_logged", "हमारी team इसे देखेगी"),  # agrees with "team"
    ("hi-IN", "confirmed", "Order confirm हो गया"),       # agrees with "order"
    ("hi-IN", "purpose", "खत्म होने वाला होगा"),          # agrees with the product
    ("gu-IN", "opening", "record થઈ રહ્યો છે"),          # agrees with "call"
    ("mr-IN", "opening", "बोलत आहे"),                    # gender-neutral progressive
])
def test_FR03_subject_agreeing_phrases_never_change(language: str, key: str, phrase: str) -> None:
    """Phrases that agree with another noun read the same in both voices (only speaker forms change)."""
    for gender, agent in PERSONAS.values():
        assert phrase in say(language, key, gender=gender, agent=agent, **VALUES)


def test_FR03_render_gender_resolves_each_marker() -> None:
    """``render_gender`` picks the left form for female, the right form for male, and leaves plain text alone."""
    text = "मैं बोल ⟪रही|रहा⟫ हूँ, करूँ⟪गी|गा⟫।"
    assert render_gender(text, "female") == "मैं बोल रही हूँ, करूँगी।"
    assert render_gender(text, "male") == "मैं बोल रहा हूँ, करूँगा।"
    assert render_gender("Hello", "male") == "Hello"


@pytest.mark.parametrize("voice", sorted(PERSONAS))
def test_FR02_engine_opening_uses_the_chosen_voice(repo: SQLiteRepository, settings: Settings, voice: str) -> None:
    """The engine's spoken opening for R059 carries the chosen persona's name and verb gender (via ``_say``)."""
    gender, agent = PERSONAS[voice]
    sess, reply = DialogueEngine(repo, settings).start("R059", "voice_ws", voice=voice)
    assert sess.agent_name == agent and sess.gender == gender
    assert agent in reply.text
    assert ("बोल रही हूँ" if gender == "female" else "बोल रहा हूँ") in reply.text
    assert "record हो रही है" in reply.text
