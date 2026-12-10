"""Durable storage of text messages through the repository's generic records API.

Every message is one ``TextMessage`` record. Besides the public message fields it carries the state of its thread
right after it was written (status, phase, outcome, cart total, origin, the engine call ID), so the thread list can
be rebuilt from the database alone: after a server restart, and after a demo reset (which deletes every record, so
stale threads disappear by themselves).

Record layout: ``kind="TextMessage"``, ``retailer_id`` = the retailer, ``call_id`` = the thread ID (the records
table indexes ``call_id``, so one thread's messages are a single index lookup; the engine's own records keep the
engine session's call ID, so the console's per-call record watcher never mixes the two).

What this module must never do: decide anything about a conversation (the service and the dialogue engine do), or
write any record kind other than ``TextMessage``.
REQ: MSG-02 (every message persisted), MSG-06 (threads survive in the database).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from telecaller.data.repository import SQLiteRepository

#: Record kind of one stored message.
MESSAGE_KIND = "TextMessage"
#: Public fields of a message (the API contract's Message object).
MESSAGE_FIELDS = ("id", "thread_id", "retailer_id", "from", "text", "at", "language")
#: Longest ``last_text`` preview in a thread view (the full text stays in the messages).
PREVIEW_CHARS = 200


def parse_at(value: Any) -> datetime | None:
    """Parse a message timestamp (ISO text with a UTC offset, written by the service).

    Args:
        value: ISO text.

    Returns:
        An aware datetime, or None when missing or malformed (a bad record must not break a thread list).
    """
    try:
        stamp = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    return stamp if stamp.tzinfo is not None else stamp.astimezone()


def message_view(record: dict[str, Any]) -> dict[str, Any]:
    """The public Message object of a stored record (internal thread-state fields left out).

    Args:
        record: A ``TextMessage`` record payload.

    Returns:
        ``{"id", "thread_id", "retailer_id", "from", "text", "at", "language"}``.
    """
    return {key: record.get(key) for key in MESSAGE_FIELDS}


def preview(text: str) -> str:
    """A one-line preview of a message for thread lists.

    Args:
        text: Message text.

    Returns:
        The text with line breaks folded, cut at ``PREVIEW_CHARS`` with an ellipsis.
    """
    flat = " ".join(str(text or "").split())
    return flat if len(flat) <= PREVIEW_CHARS else flat[: PREVIEW_CHARS - 1].rstrip() + "…"


@dataclass
class StoredThread:
    """One thread as the database knows it: its messages in order (oldest first)."""

    thread_id: str
    retailer_id: str
    messages: list[dict[str, Any]] = field(default_factory=list)

    @property
    def first(self) -> dict[str, Any]:
        """The first message (it fixes the thread's origin and start time)."""
        return self.messages[0]

    @property
    def last(self) -> dict[str, Any]:
        """The latest message (it carries the thread's latest stored state)."""
        return self.messages[-1]


def group_threads(records: list[dict[str, Any]]) -> list[StoredThread]:
    """Group message records into threads, ordered by their latest message (oldest thread first).

    Args:
        records: ``TextMessage`` payloads in insertion order (``repo.records`` returns them by row ID).

    Returns:
        Threads; each keeps its messages in insertion order.
    """
    threads: dict[str, StoredThread] = {}
    order: dict[str, int] = {}
    for i, rec in enumerate(records):
        tid = str(rec.get("thread_id") or "")
        if not tid:
            continue
        thread = threads.get(tid)
        if thread is None:
            thread = threads[tid] = StoredThread(tid, str(rec.get("retailer_id") or ""))
        thread.messages.append(rec)
        order[tid] = i
    return sorted(threads.values(), key=lambda t: order[t.thread_id])


class MessageStore:
    """Reads and writes ``TextMessage`` records on the shared repository.

    Decision: an accessor for the repository over a captured object, because the console's demo reset and the tests
    swap or re-seed the repository, and messages must always land where the console reads.
    """

    def __init__(self, repo: Callable[[], SQLiteRepository]) -> None:
        """Bind the store to a repository accessor.

        Args:
            repo: Returns the repository in use right now.
        """
        self._repo = repo

    def add(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Persist one message.

        Args:
            payload: The message fields plus the thread state after it (see the module docstring).

        Returns:
            The stored payload with its record ``_id``.
        """
        rid = self._repo().add_record(MESSAGE_KIND, payload, retailer_id=payload["retailer_id"],
                                      call_id=payload["thread_id"])
        return {**payload, "_id": rid}

    def thread(self, thread_id: str) -> StoredThread | None:
        """One thread's messages.

        Args:
            thread_id: Thread ID.

        Returns:
            The thread, or None when the database has no message for it (unknown, or wiped by a reset).
        """
        records = self._repo().records(MESSAGE_KIND, call_id=thread_id)
        threads = group_threads(records)
        return threads[0] if threads else None

    def retailer_threads(self, retailer_id: str) -> list[StoredThread]:
        """Every thread of one retailer, oldest first.

        Args:
            retailer_id: Retailer ID.

        Returns:
            Threads.
        """
        return group_threads(self._repo().records(MESSAGE_KIND, retailer_id=retailer_id))

    def all_threads(self) -> list[StoredThread]:
        """Every thread, oldest first (by latest message).

        Returns:
            Threads.
        """
        return group_threads(self._repo().records(MESSAGE_KIND))
