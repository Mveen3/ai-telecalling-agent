"""Settings loader: ``config/settings.yaml`` into typed, validated models, plus safe key checks.

Why a typed settings model: every business threshold is configuration (docs/BUSINESS_LOGIC.md section 9), so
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
    """Business-logic thresholds (docs/BUSINESS_LOGIC.md section 9)."""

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
    weekly_attempt_cap: int = 6
    min_days_between_calls: int = 2
    stock_hold_ttl_seconds: int = 900


class UnderstandingSettings(BaseModel):
    """Thresholds for the understanding gate and the clarification ladder (ARCHITECTURE.md 2.4)."""

    max_clarifications_per_slot: int = 2
    max_unclear_streak: int = 3
    low_language_confidence: float = 0.8
    weak_sku_match_score: int = 80


class LanguageSwitchSettings(BaseModel):
    """Language-switch rule (decision D14): confidence and content-word minimums."""

    min_confidence: float = 0.8
    min_content_words: int = 3


class EndpointingSettings(BaseModel):
    """Voice turn-taking settings (decision D08)."""

    silence_ms_webrtc: int = 300
    silence_ms_phone: int = 500
    completeness_wait_s: float = 0.7


class ModelRef(BaseModel):
    """One LLM provider/model with its per-call timeout."""

    provider: str
    model: str
    timeout_s: float = 4.0


class LLMSettings(BaseModel):
    """LLM chain (decisions D04, D05): primary, retries, then fallback."""

    primary: ModelRef = ModelRef(provider="sarvam", model="sarvam-105b-conversations", timeout_s=4.0)
    retries: int = 1
    fallback: ModelRef | None = ModelRef(provider="gemini", model="gemini-3.1-flash-lite", timeout_s=6.0)
    max_tokens: int = 300
    temperature: float = 0.2


class SpeechSettings(BaseModel):
    """STT and TTS model settings (decisions D03, D06)."""

    model: str
    mode: str | None = None
    voice: str | None = None
    voice_gender: str | None = None
    pace: float = 1.0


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
    llm: LLMSettings = LLMSettings()
    stt: SpeechSettings = SpeechSettings(model="saaras:v4", mode="codemix")
    tts: SpeechSettings = SpeechSettings(model="bulbul:v3", voice="priya", voice_gender="female")
    escalation: dict = Field(default_factory=lambda: {"sla_hours": {"high": 2, "normal": 24, "low": 48}})
    persona: dict = Field(default_factory=lambda: {"agent_name": "Priya", "company": "Marico"})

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
    return Settings.model_validate(raw)


def key_status(names: list[str]) -> dict[str, bool]:
    """Report which API keys are set, by name only (never the value).

    Args:
        names: Environment-variable names, e.g. ``["SARVAM_API_KEY"]``.

    Returns:
        Mapping of name to True when the variable is set and non-empty.
    """
    load_dotenv(ROOT / ".env", override=False)
    return {n: bool(os.environ.get(n)) for n in names}
