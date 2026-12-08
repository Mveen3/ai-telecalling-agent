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
