"""Settings loader: ``config/settings.yaml`` into typed, validated models, plus safe key checks.

Why a typed settings model: every business threshold is configuration (docs/design/BUSINESS_LOGIC.md section 9), so
a typo in YAML must fail loudly at start-up, not silently change a threshold mid-demo. Pydantic validates
types and ranges once; the rest of the code reads attributes, never raw dicts.

Secrets: API keys are read from ``.env`` with python-dotenv. This module only ever reports key *names*
(present or missing), never values (project rule: never print, log or commit a key).
"""

from __future__ import annotations

import os
from datetime import date, datetime, time
from functools import lru_cache
from pathlib import Path
from typing import Literal

import yaml
from dotenv import load_dotenv
from pydantic import BaseModel, Field, field_validator

#: Repository root (src/telecaller/config.py -> two levels up from src/).
ROOT = Path(__file__).resolve().parents[2]
DEFAULT_SETTINGS = ROOT / "config" / "settings.yaml"


class Weights(BaseModel):
    """Priority-score weights for the daily planner (they sum to 100)."""

    urgency: int = 35
    value: int = 25
    opportunity: int = 15
    relationship: int = 15
    recency: int = 10


class BusinessSettings(BaseModel):
    """Business-logic thresholds (docs/design/BUSINESS_LOGIC.md section 9)."""

    due_threshold: float = 1.0
    replenish_candidate_threshold: float = 0.8
    safety_days: int = Field(7, ge=0)
    clamp_multiplier: float = Field(1.5, gt=0)
    sanity_multiplier: int = Field(3, ge=1)
    sanity_min_units: int = Field(6, ge=1)
    weights: Weights = Weights()
    stock_block_penalty: int = 20
    recency_norm_days: int = 14
    knn_k: int = 10
    peer_min_adoption: float = 0.6
    peer_min_lift_over_base: float = 0.10
    retry_gap_min: int = 30
    # Automatic retries (dropped call, no answer) per retailer per day before a person takes over (E31, E44).
    max_auto_retries: int = Field(2, ge=0)
    weekly_attempt_cap: int = 6
    min_days_between_calls: int = 2
    stock_hold_ttl_seconds: int = 900
    # Minutes after a retailer-requested callback falls due during which a hand-started call may ring outside the
    # calling hours (the retailer asked for that hour; docs/adr/0024).
    requested_callback_grace_min: int = Field(60, ge=0)


class UnderstandingSettings(BaseModel):
    """Thresholds for the understanding gate and the clarification ladder (ARCHITECTURE.md 2.4)."""

    max_clarifications_per_slot: int = 2
    max_unclear_streak: int = 3
    # Re-prompts after silence before the agent books a retry and ends the call (E31).
    max_silence_reprompts: int = Field(2, ge=0)


class LanguageSwitchSettings(BaseModel):
    """Language-switch rule (decision D14): confidence and content-word minimums."""

    min_confidence: float = 0.8
    min_content_words: int = 3


class EndpointingSettings(BaseModel):
    """Voice turn-taking settings (decision D08)."""

    silence_ms_webrtc: int = 300
    # Decision: the hosted phone call (WebSocket from a mobile browser) waits 450 ms, over 300 ms, because 300 ms split
    # "Haan ji, boliye" at the comma into two turns in a live run; +0.15 s per turn buys fewer cut-off sentences.
    silence_ms_ws: int = 450
    silence_ms_phone: int = 500
    completeness_wait_s: float = 0.7
    # Seconds of silence after the agent's line ends before it re-prompts (E31).
    # Decision: 7 s over Pipecat's 300 s idle timeout, because a silent line must get "hello, can you hear me?"
    # within a natural pause, and three silences (about half a minute) are enough to give up and book a retry.
    no_response_s: float = Field(7.0, gt=0)


class SpeechFailoverSettings(BaseModel):
    """Backup speech providers when Sarvam fails during a call (E45, ADR 0021).

    Decision: Gemini for both directions (segmented speech-to-text over ``generateContent`` with inline audio, and the
    existing Gemini TTS), over a second speech vendor, because the Gemini key already exists for the LLM; a call keeps
    running slower (about 1.6-2.4 s per transcript in the spike) instead of falling silent.
    Decision: ``gemini-3.1-flash-lite`` over the faster ``gemini-3.6-flash`` (p50 ~1.6 s), because 3.6 Flash twice
    prefixed a "00:00" timestamp and once dropped a spoken quantity, while Flash-Lite kept 17/17 order entities in
    both runs (``eval/spikes/results/gemini_stt_backup.json``); it also has its own quota, apart from the main LLM's.
    """

    enabled: bool = True
    stt_model: str = "gemini-3.1-flash-lite"
    stt_thinking_level: str | None = None
    stt_timeout_s: float = Field(8.0, gt=0)
    # No first audio this long after a line was sent to Sarvam TTS: switch to Gemini TTS and say the line again.
    tts_timeout_s: float = Field(4.0, gt=0)


class ModelRef(BaseModel):
    """One LLM provider/model with its per-call timeout.

    ``thinking_level`` applies to Gemini 3.x models only (``minimal`` | ``low`` | ``medium`` | ``high``; None keeps
    the model's default). Gemini 3.7/3.8 Flash reject ``minimal`` (HTTP 400, measured), so the
    lowest level a model accepts must be configured per model.
    """

    provider: Literal["gemini", "sarvam"]
    model: str
    timeout_s: float = 4.0
    thinking_level: str | None = None


class VertexSettings(BaseModel):
    """Where Gemini runs when the backend is Vertex AI (the Google Cloud deployment).

    Decision: default location ``global``, over ``asia-south1`` (Mumbai), because Google lists Mumbai for current
    Gemini Flash models only under Provisioned Throughput; pay-as-you-go runs on ``global`` and ``us``/``eu``.

    ``VERTEX_LOCATION`` overrides it.
    """

    project: str | None = None
    location: str = "global"


class LLMSettings(BaseModel):
    """LLM chain (decisions D24 and D05: Gemini is the main LLM, Sarvam the hedged fallback).

    Order: the Gemini primary; if it has not answered after ``hedge_after_s`` seconds, the Sarvam fallback is
    started in parallel and the first valid answer wins (a hedged request); when both fail the engine speaks a
    scripted safe reply and offers a callback. ``gemini_backend``: ``ai_studio`` (API key), ``vertex`` (Google
    Cloud service-account credentials) or ``auto`` (Vertex when a Google Cloud project is configured).
    """

    primary: ModelRef = ModelRef(provider="gemini", model="gemini-3.6-flash", timeout_s=3.0, thinking_level="minimal")
    retries: int = 0
    hedge_after_s: float | None = 1.2
    fallback: ModelRef | None = ModelRef(provider="sarvam", model="sarvam-105b-conversations", timeout_s=2.5)
    gemini_backend: Literal["auto", "ai_studio", "vertex"] = "auto"
    vertex: VertexSettings = VertexSettings()
    judge: ModelRef | None = ModelRef(provider="gemini", model="gemini-3.6-flash", timeout_s=60.0,
                                      thinking_level="medium")
    max_tokens: int = 300
    temperature: float = 0.2
    # Structured understanding call for high-stakes or ambiguous turns (opt-out candidates, cancels, corrections):
    # acts below this confidence are not acted on; the agent asks a clarifying question instead (docs/adr/0023).
    adjudicate: bool = True
    adjudication_min_confidence: float = Field(0.7, ge=0, le=1)


class SpeechSettings(BaseModel):
    """STT settings (decision D03): Sarvam ``saaras:v4`` realtime, the latest Saaras model."""

    model: str
    mode: str | None = None


class VoicePreset(BaseModel):
    """One selectable agent voice: a Bulbul v4 Flash persona plus the persona it implies.

    The voice decides the grammar: Hindi first-person verbs agree with the speaker's gender ("बोल रही हूँ" vs
    "बोल रहा हूँ"), so templates and the LLM prompt read ``gender`` and ``agent_name`` from the active preset.
    """

    speaker: str
    gender: Literal["female", "male"]
    agent_name: str
    label: str = ""
    gemini_voice: str = "Kore"


class TTSSettings(BaseModel):
    """TTS settings (decision D25: Sarvam Bulbul v4 Flash personas; Gemini TTS for Assamese).

    ``language_overrides`` maps a voice preset to per-language persona ids; it stays empty until a native-speaker
    listen test shows the chosen persona sounds wrong in a language (auditions: ``scripts/tts_audition.py``).
    Languages in ``gemini_tts_languages`` are spoken by Gemini TTS because Sarvam's ``as-IN`` is beta-gated
    (HTTP 400 "Please request beta access to as-IN").
    """

    model: str = "bulbul:v4-flash"
    default_voice: str = "sanchita"
    voices: dict[str, VoicePreset] = Field(default_factory=lambda: {
        "sanchita": VoicePreset(speaker="sanchita_en_market", gender="female", agent_name="Sanchita",
                                label="Sanchita: high-energy, light and bright (customer support)",
                                gemini_voice="Kore"),
        "aditya": VoicePreset(speaker="aditya_hi_conversational", gender="male", agent_name="Aditya",
                              label="Aditya: persuasive, breathy and lively (sales)", gemini_voice="Puck"),
    })
    language_overrides: dict[str, dict[str, str]] = Field(default_factory=dict)
    pace: float = 1.0
    sample_rate: int = 24000
    gemini_tts_model: str = "gemini-3.8-flash-lite-tts"
    gemini_tts_languages: list[str] = Field(default_factory=lambda: ["as-IN"])

    def preset(self, voice_id: str | None = None) -> VoicePreset:
        """Return a voice preset by id, falling back to the default voice for an unknown or missing id.

        Args:
            voice_id: Preset id such as ``"aditya"``; None means the default.

        Returns:
            The preset.
        """
        return self.voices.get(voice_id or self.default_voice) or self.voices[self.default_voice]

    def speaker_for(self, voice_id: str | None, language: str) -> str:
        """The Bulbul persona id to use for a voice preset in one language (override, else the preset's own).

        Args:
            voice_id: Preset id (None = default).
            language: Language code such as ``"ta-IN"``.

        Returns:
            The persona id.
        """
        vid = voice_id if voice_id in self.voices else self.default_voice
        return self.language_overrides.get(vid, {}).get(language) or self.preset(vid).speaker


class WebSettings(BaseModel):
    """The hosted demo (Marico console + retailer phone app): ringing, limits and sessions.

    Secrets are not settings: ``CONSOLE_PASSCODE`` (enables the Marico sign-in) and ``SESSION_SECRET`` (signs the
    session cookie) come from the environment (``.env`` locally, Secret Manager on Google Cloud).
    """

    ring_timeout_s: int = 30
    max_call_seconds: int = 600
    max_concurrent_calls: int = 3
    session_hours: int = 12
    # The phone page is public, so one client address may hold at most this many of the device slots (the rest
    # stay free for other phones); a shop testing on several phones behind one NAT stays far below it.
    max_devices_per_ip: int = 20


class Paths(BaseModel):
    """Filesystem locations, relative to the repository root unless absolute."""

    workbook: Path = Path("data/Marico_Synthetic_Data.xlsx")
    database: Path = Path("outputs/telecaller.db")
    outputs: Path = Path("outputs")

    def resolve(self, p: Path) -> Path:
        """Return ``p`` as an absolute path anchored at the repository root.

        Args:
            p: A path from these settings.

        Returns:
            The absolute path.
        """
        return p if p.is_absolute() else ROOT / p


class Settings(BaseModel):
    """All runtime settings."""

    as_of_date: date
    demo_clock: datetime
    calling_hours: tuple[time, time] = (time(9, 0), time(21, 0))
    paths: Paths = Paths()
    business: BusinessSettings = BusinessSettings()
    understanding: UnderstandingSettings = UnderstandingSettings()
    language_switch: LanguageSwitchSettings = LanguageSwitchSettings()
    endpointing: EndpointingSettings = EndpointingSettings()
    speech_failover: SpeechFailoverSettings = SpeechFailoverSettings()
    llm: LLMSettings = LLMSettings()
    stt: SpeechSettings = SpeechSettings(model="saaras:v4", mode="codemix")
    tts: TTSSettings = TTSSettings()
    web: WebSettings = WebSettings()
    escalation: dict = Field(default_factory=lambda: {"sla_hours": {"high": 2, "normal": 24, "low": 48}})
    persona: dict = Field(default_factory=lambda: {"company": "Marico"})

    @field_validator("calling_hours", mode="before")
    @classmethod
    def _parse_hours(cls, v: object) -> object:
        """Accept ``["09:00", "21:00"]`` from YAML.

        Args:
            v: Raw value.

        Returns:
            A tuple of two ``time`` objects, or ``v`` unchanged when already parsed.
        """
        if isinstance(v, list | tuple) and v and isinstance(v[0], str):
            return tuple(datetime.strptime(s, "%H:%M").time() for s in v)
        return v


@lru_cache(maxsize=4)
def load_settings(path: str | None = None) -> Settings:
    """Load and validate settings, and load ``.env`` into the process environment.

    Args:
        path: Optional settings file; defaults to ``config/settings.yaml``.

    Returns:
        The validated settings (cached per path).
    """
    load_dotenv(ROOT / ".env", override=False)  # values stay in os.environ; never printed
    raw = yaml.safe_load(Path(path or DEFAULT_SETTINGS).read_text(encoding="utf-8")) or {}
    return Settings.model_validate(apply_env_overrides(raw, os.environ))


#: Environment variables that may override a YAML value: name -> path in the settings tree.
#: Decision: a short, explicit allow-list over a generic "SETTINGS__a__b" scheme, so a deployment can change only what
#: differs between a laptop and Google Cloud (paths, LLM backend and model, default voice), never a business threshold.
ENV_OVERRIDES: dict[str, tuple[str, ...]] = {
    "TELECALLER_DB_PATH": ("paths", "database"),
    "TELECALLER_OUTPUTS": ("paths", "outputs"),
    "GEMINI_BACKEND": ("llm", "gemini_backend"),
    "GOOGLE_CLOUD_PROJECT": ("llm", "vertex", "project"),
    "VERTEX_LOCATION": ("llm", "vertex", "location"),
    "LLM_PRIMARY_MODEL": ("llm", "primary", "model"),
    "TTS_DEFAULT_VOICE": ("tts", "default_voice"),
}


def apply_env_overrides(raw: dict, env: os._Environ | dict) -> dict:
    """Apply the allow-listed environment overrides to the raw YAML tree (non-empty values only).

    Args:
        raw: Parsed YAML (modified in place and returned).
        env: The environment mapping (``os.environ`` in production, a dict in tests).

    Returns:
        The updated tree.
    """
    for name, path in ENV_OVERRIDES.items():
        value = env.get(name)
        if not value:
            continue
        node = raw
        for key in path[:-1]:
            node = node.setdefault(key, {})
        node[path[-1]] = value
    return raw


def key_status(names: list[str]) -> dict[str, bool]:
    """Report which API keys are set, by name only (never the value).

    Args:
        names: Environment-variable names, e.g. ``["SARVAM_API_KEY"]``.

    Returns:
        Mapping of name to True when the variable is set and non-empty.
    """
    load_dotenv(ROOT / ".env", override=False)
    return {n: bool(os.environ.get(n)) for n in names}
