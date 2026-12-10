"""Shared pytest fixtures.

Every test runs offline against a fresh SQLite database seeded from the challenge workbook, so tests never
depend on each other's records (decision: isolation over speed; seeding takes well under a second).
"""

from __future__ import annotations

from pathlib import Path

import pytest

from telecaller.config import ROOT, Settings, load_settings
from telecaller.data.repository import SQLiteRepository

WORKBOOK = ROOT / "data" / "Marico_Synthetic_Data.xlsx"


@pytest.fixture(autouse=True)
def offline_web_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make every test independent of the developer's ``.env``: no network LLM, no console sign-in.

    * ``TELECALLER_DISABLE_LLM=1``: ``telecaller.web.main`` builds its dialogue engine without the LLM chain, so no
      test can reach a network model;
    * ``LLM_BRIEF_MODEL=off``: no pre-call brief request reaches the strongest model during tests;
    * ``CONSOLE_PASSCODE`` and ``SESSION_SECRET`` are pinned to empty values, which ``telecaller.web.auth`` reads as
      "sign-in disabled" and "use the per-process signing key". Sign-in tests set a passcode explicitly.

    Decision: pin the two secrets to empty strings, over ``monkeypatch.delenv``, because ``load_dotenv`` (called by
    ``load_settings`` mid-test) re-inserts a missing variable but never overwrites one that exists, even if empty.

    ``web.auth`` reads the variables at request time and treats an empty value like an unset one; monkeypatch
    restores the original environment after each test.

    Args:
        monkeypatch: pytest's monkeypatch fixture.
    """
    monkeypatch.setenv("TELECALLER_DISABLE_LLM", "1")
    monkeypatch.setenv("LLM_BRIEF_MODEL", "off")
    monkeypatch.setenv("CONSOLE_PASSCODE", "")
    monkeypatch.setenv("SESSION_SECRET", "")


@pytest.fixture()
def repo(tmp_path: Path) -> SQLiteRepository:
    """A repository on a temporary database, freshly seeded from the workbook.

    Args:
        tmp_path: pytest's per-test temporary directory.

    Returns:
        The repository (closed after the test).
    """
    r = SQLiteRepository(tmp_path / "test.db", WORKBOOK)
    yield r
    r.close()


@pytest.fixture(scope="session")
def settings() -> Settings:
    """The project settings from ``config/settings.yaml``.

    Returns:
        Validated settings.
    """
    return load_settings()
