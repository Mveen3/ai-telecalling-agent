"""Proactive outreach for the text message channel: who to message next, and the background scheduler.

What this module owns:
* ``rank_candidates``: the call planner's priority list (``domain.planner.plan_window``) merged over every calling
  window, so the text channel messages the retailers the planner rates most urgent (due SKUs in stock, value,
  opportunity, relationship, recency, minus the share of due SKUs out of stock);
* ``OutreachScheduler``: an asyncio task that runs ``MessagingService.outreach_round`` every interval in a worker
  thread (the first round one interval after start-up, never at boot), until the web app shuts down.

What it must never do: re-implement the planner's scoring (it only merges the planner's own output), run the
engine on the event loop, or keep running after the app stops (``stop`` cancels and awaits the task).

Decision: reuse the call planner's ranking, over a separate "messaging score", because one explainable priority
for every channel keeps the console's "why now" true for calls and messages alike (BUSINESS_LOGIC.md section 3).
Decision: an in-process asyncio task, over Cloud Scheduler or cron hitting an endpoint, because the hosted demo is
one always-on instance; production would trigger ``POST /api/messages/outreach`` from a scheduler instead.
REQ: MSG-05 (proactive outreach), FR-01, FC-02.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from datetime import datetime
from typing import TYPE_CHECKING, Any

from telecaller.domain.planner import plan_window

if TYPE_CHECKING:
    from telecaller.config import Settings
    from telecaller.data.repository import SQLiteRepository
    from telecaller.messaging.config import MessagingConfig
    from telecaller.messaging.service import MessagingService

log = logging.getLogger("telecaller.messaging.outreach")


def rank_candidates(repo: SQLiteRepository, settings: Settings,
                    now: datetime) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """The planner's eligible retailers over all windows, highest priority first, plus the suppressed ones.

    A retailer appears in its own window and, when an agent callback falls due elsewhere, in that window too; the
    higher-scoring row is kept. Suppressed retailers (do-not-call, recently called, no due SKU in stock) are listed
    once, unless they are eligible in another window.

    Decision: messages are not limited to the retailer's preferred calling window, over the call rule, because a
    text waits in the phone until the shopkeeper is free; the window is a rule about interrupting with a call.

    Args:
        repo: Repository.
        settings: Settings (``business`` thresholds and weights).
        now: Demo-clock time of the round (the planner applies call history at this time).

    Returns:
        ``(ranked plan rows, suppressed rows)``; plan rows carry ``retailer``, ``score``, ``reasons``, ``facts``.
    """
    windows = sorted({repo.preference(r.retailer_id).preferred_calling_window for r in repo.retailers()})
    best: dict[str, dict[str, Any]] = {}
    suppressed: dict[str, dict[str, Any]] = {}
    for window in windows:
        plan = plan_window(repo, window, settings.business, now=now)
        for row in plan["plan"]:
            rid = row["retailer"]
            if rid not in best or row["score"] > best[rid]["score"]:
                best[rid] = row
        for row in plan["suppressed"]:
            suppressed.setdefault(row["retailer"], row)
    ranked = sorted(best.values(), key=lambda r: (-r["score"], r["retailer"]))
    return ranked, [row for rid, row in sorted(suppressed.items()) if rid not in best]


class OutreachScheduler:
    """Runs an outreach round every ``config.outreach_interval_s`` seconds on the app's event loop."""

    def __init__(self, service: MessagingService, config: MessagingConfig) -> None:
        """Create a stopped scheduler.

        Args:
            service: The messaging service (its ``outreach_round`` runs in a worker thread).
            config: Interval and the on/off switch.
        """
        self.service, self.config = service, config
        self._task: asyncio.Task[None] | None = None
        self.rounds = 0
        self.last_result: dict[str, Any] | None = None

    @property
    def running(self) -> bool:
        """True while the background task is alive."""
        return self._task is not None and not self._task.done()

    def start(self) -> bool:
        """Start the background task on the running loop (no-op when disabled or already running).

        Returns:
            True when a task was started.
        """
        if not self.config.outreach_enabled or self.running:
            return False
        self._task = asyncio.get_running_loop().create_task(self._run(), name="messaging-outreach")
        log.info("outreach scheduler on: every %.0f s, at most %d retailers per round",
                 self.config.outreach_interval_s, self.config.outreach_max_per_round)
        return True

    async def stop(self) -> None:
        """Cancel the background task and wait for it (a round already running in a thread finishes on its own)."""
        task, self._task = self._task, None
        if task is None:
            return
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await task

    async def _run(self) -> None:
        """Sleep one interval, run a round in a worker thread, repeat; a failed round is logged and retried."""
        while True:
            await asyncio.sleep(self.config.outreach_interval_s)
            try:
                self.last_result = await asyncio.to_thread(self.service.outreach_round)
                self.rounds += 1
            except Exception:  # noqa: BLE001 - one failed round must not stop the scheduler
                log.exception("outreach round failed")
