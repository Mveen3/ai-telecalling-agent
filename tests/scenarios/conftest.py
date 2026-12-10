"""Fixtures for scenario tests: a rules-only engine (no LLM) on a fresh database, and a call runner.

Decision: scenario tests run the engine with ``llm=None``. Every S1-S6 and CS01-CS19 path must work on the
deterministic rules alone, which is also the behaviour the live demo falls back to if a provider fails.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime

import pytest

from telecaller.config import Settings
from telecaller.data.repository import SQLiteRepository
from telecaller.dialogue.engine import DialogueEngine, Reply, Session

Runner = Callable[..., tuple[Session, list[Reply]]]


@pytest.fixture()
def call(repo: SQLiteRepository, settings: Settings) -> Runner:
    """Return a function that plays a scripted retailer through one call.

    Args:
        repo: Fresh repository.
        settings: Settings.

    Returns:
        ``call(retailer_id, lines, clock=None, channel="text_sim") -> (session, replies)``; replies[0] is the
        opening.
    """
    def run(retailer_id: str, lines: list[str], clock: datetime | None = None,
            channel: str = "text_sim") -> tuple[Session, list[Reply]]:
        """Play the lines in order until the call ends.

        Args:
            retailer_id: The retailer to call.
            lines: The retailer's turns, in order (lines after the agent ends the call are not played).
            clock: A fixed demo time for the call, or None for the configured demo clock.
            channel: The channel (``voice_ws`` for behaviour that only exists on a call, such as silence).

        Returns:
            The session and every agent reply (replies[0] is the opening).
        """
        engine = DialogueEngine(repo, settings, llm=None, clock=(lambda: clock) if clock else None)
        sess, first = engine.start(retailer_id, channel=channel)
        replies = [first]
        for line in lines:
            if replies[-1].end:
                break
            replies.append(engine.handle(sess, line))
        return sess, replies

    return run


def kinds(repo: SQLiteRepository, sess: Session) -> dict[str, list[dict]]:
    """Records of a call grouped by kind.

    Args:
        repo: Repository.
        sess: The call.

    Returns:
        kind -> records.
    """
    out: dict[str, list[dict]] = {}
    for r in repo.records(call_id=sess.call_id):
        out.setdefault(r["_kind"], []).append(r)
    return out
