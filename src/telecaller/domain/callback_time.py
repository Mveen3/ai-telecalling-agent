"""Resolve a spoken callback time against the demo clock and permitted calling hours (CS02, S6, E38).

The LLM never computes dates or times: ``schedule_callback(time_text)`` passes the retailer's words here.
Supports Hindi and English phrases: "kal subah", "kal shaam 6 baje", "shaam ko", "after 5 PM", "5 baje ke
baad", "parson 11 baje", "ek ghante baad", weekday names; "saadhe/sawa/paune" before an hour.
A time outside 09:00-21:00 is moved into permitted hours and flagged, so the agent says so explicitly.

Decision: deterministic rules over a date-parsing library, because generic parsers miss Hindi day words ("kal",
"parson") and parts of day ("shaam" = evening), which must be tested phrase by phrase.
REQ: FC-10, CS02, S6, E31, E38, E44, C-2.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, time, timedelta

from telecaller.domain.quantity import NUMBER_WORDS, normalise

DAY_OFFSETS = {"aaj": 0, "today": 0, "आज": 0, "kal": 1, "tomorrow": 1, "कल": 1, "parson": 2, "parso": 2,
               "परसों": 2, "naale": 1, "repu": 1, "udya": 1, "nale": 1}
PART_OF_DAY = {"subah": time(10, 0), "morning": time(10, 0), "सुबह": time(10, 0), "dopahar": time(13, 0),
               "afternoon": time(13, 0), "दोपहर": time(13, 0), "shaam": time(18, 0), "evening": time(18, 0),
               "शाम": time(18, 0), "raat": time(20, 0), "night": time(20, 0), "रात": time(20, 0)}
WEEKDAYS = {"monday": 0, "somvar": 0, "सोमवार": 0, "tuesday": 1, "mangalvar": 1, "मंगलवार": 1, "wednesday": 2,
            "budhvar": 2, "बुधवार": 2, "thursday": 3, "guruvar": 3, "गुरुवार": 3, "friday": 4, "shukravar": 4,
            "शुक्रवार": 4, "saturday": 5, "shanivar": 5, "शनिवार": 5, "sunday": 6, "ravivar": 6, "रविवार": 6}
HALF_PREFIX = {"saadhe": 30, "sadhe": 30, "साढ़े": 30, "sawa": 15, "सवा": 15, "paune": -15, "पौने": -15}


@dataclass(frozen=True)
class CallbackTime:
    """A resolved callback time.

    Attributes:
        when: Resolved demo-clock datetime (None when the words give no usable time: ask the retailer).
        adjusted: True when the time was moved into permitted hours.
        note: Why it was adjusted, for the agent's confirmation.
    """

    when: datetime | None
    adjusted: bool = False
    note: str = ""


def _hour_minute(toks: list[str]) -> tuple[int, int] | None:
    """Find an hour (and minutes) such as "6 baje", "5:30", "5 pm", "saadhe 5".

    Args:
        toks: Normalised tokens.

    Returns:
        (hour, minute) on a 12- or 24-hour reading, or None.
    """
    text = " ".join(toks)
    m = re.search(r"\b(\d{1,2})[:.](\d{2})\b", text)
    if m:
        return int(m.group(1)), int(m.group(2))
    for i, t in enumerate(toks):
        val = int(t) if t.isdigit() else NUMBER_WORDS.get(t)
        if val is None or not 1 <= val <= 23:
            continue
        nxt = toks[i + 1] if i + 1 < len(toks) else ""
        prev = toks[i - 1] if i > 0 else ""
        if nxt in {"baje", "bajey", "बजे", "pm", "am", "o'clock", "baj"} or prev in HALF_PREFIX \
                or prev in {"at", "after", "by"} or nxt in {"ke"}:
            minute = HALF_PREFIX.get(prev, 0)
            hour = val
            if minute < 0:
                hour, minute = hour - 1, 60 + minute
            if nxt == "pm" and hour < 12:
                hour += 12
            return hour, minute
    return None


def resolve_callback_time(text: str, now: datetime, calling_hours: tuple[time, time] = (time(9), time(21)),
                          default_time: time = time(10, 0)) -> CallbackTime:
    """Resolve the retailer's callback words to a demo-clock datetime inside permitted hours.

    Args:
        text: The retailer's words ("kal shaam 6 baje").
        now: Demo-clock now.
        calling_hours: Permitted hours (09:00-21:00).
        default_time: Time used when only a day is given (the retailer's window start).

    Returns:
        The resolved time; ``when`` is None for "baad mein" with no time, so the agent asks for one.
    """
    toks = normalise(text).split()
    words = set(toks)
    # relative durations: "ek ghante baad", "2 ghante baad", "30 minute baad", "in 1 hour"
    m = re.search(r"(\S+) (ghante|ghanta|hour|hours|घंटे|घंटा|minute|minutes|मिनट)", " ".join(toks))
    if m and ({"baad", "बाद", "in", "after"} & words):
        n = int(m.group(1)) if m.group(1).isdigit() else NUMBER_WORDS.get(m.group(1), 1)
        delta = timedelta(hours=n) if m.group(2) in {"ghante", "ghanta", "hour", "hours", "घंटे", "घंटा"} \
            else timedelta(minutes=n)
        return _into_hours(now + delta, now, calling_hours)
    day = now.date()
    for t in toks:
        if t in DAY_OFFSETS:
            day = now.date() + timedelta(days=DAY_OFFSETS[t])
        if t in WEEKDAYS:
            ahead = (WEEKDAYS[t] - now.weekday()) % 7 or 7
            day = now.date() + timedelta(days=ahead)
    part = next((PART_OF_DAY[t] for t in toks if t in PART_OF_DAY), None)
    hm = _hour_minute(toks)
    if hm is None and part is None and day == now.date():
        return CallbackTime(None, note="no time given; ask for a time")
    if hm is not None:
        hour, minute = hm
        if part is not None and part.hour >= 12 and hour < 12:
            hour += 12  # "shaam 6" = 18:00
        elif part is None and hour < calling_hours[0].hour and hour + 12 < 24:
            hour += 12  # "6 baje" with no part of day: the permitted reading is 18:00
        when = datetime.combine(day, time(hour, minute))
    else:
        when = datetime.combine(day, part or default_time)
    if when <= now and day == now.date():
        if hm is not None and {"after", "baad", "बाद"} & words and when.date() == now.date():
            when = now  # "after 5 PM" said at 17:30 means any time from now
        else:
            when += timedelta(days=1)
    return _into_hours(when, now, calling_hours)


def _into_hours(when: datetime, now: datetime, hours: tuple[time, time]) -> CallbackTime:
    """Move a time into permitted hours (C-2): before 09:00 -> 09:00; at or after 21:00 -> next day 10:00.

    Args:
        when: Candidate time.
        now: Demo-clock now.
        hours: (start, end).

    Returns:
        The adjusted callback time.
    """
    start, end = hours
    if when.time() < start:
        return CallbackTime(datetime.combine(when.date(), start), True, "moved to the start of calling hours")
    if when.time() >= end:
        nxt = datetime.combine(when.date() + timedelta(days=1), time(10, 0))
        return CallbackTime(nxt, True, "outside calling hours; moved to the next morning")
    return CallbackTime(when)


def next_retry_time(now: datetime, gap_min: int, window: tuple[time, time],
                    calling_hours: tuple[time, time] = (time(9), time(21))) -> CallbackTime:
    """When to retry a call that dropped or got no answer: ``gap_min`` later, inside the retailer's window (E31, E44).

    Rules (C-2): retries fall inside the retailer's preferred calling window; a retry that would land before the
    window opens waits for it, and one that would land after it closes moves to the next day's window start; the
    result is then kept inside the permitted calling hours.

    Decision: the next slot in the retailer's own window over a fixed "+30 minutes", because a retry outside the
    window reaches a shop that told us when it can talk, and the planner's retry rule (two retries at least 30 minutes
    apart, inside the window) already describes this behaviour.

    Args:
        now: Demo-clock now.
        gap_min: Minimum minutes between attempts (``business.retry_gap_min``).
        window: The retailer's preferred window (start, end).
        calling_hours: Permitted hours.

    Returns:
        The retry time; ``adjusted`` is True when it had to leave the window's remaining time today.
    """
    start, end = window
    when = now + timedelta(minutes=gap_min)
    adjusted = False
    if when.time() < start and when.date() == now.date():
        when = datetime.combine(now.date(), start)
    elif when.time() >= end or when.date() > now.date():
        when, adjusted = datetime.combine(now.date() + timedelta(days=1), start), True
    fitted = _into_hours(when, now, calling_hours)
    return CallbackTime(fitted.when, adjusted or fitted.adjusted, fitted.note or ("moved to the next calling window"
                                                                                    if adjusted else ""))
