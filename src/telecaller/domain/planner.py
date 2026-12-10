"""When to call: the daily call plan per calling window (BUSINESS_LOGIC.md section 3).

Priority (0-100) = 35 urgency + 25 value + 15 opportunity + 15 relationship + 10 recency - 20 x share of due
SKUs out of stock ("stock-aware calling").
Decision (D12a): opportunity = best cross-sell value / typical order, over the candidate count, which saturates for
~95% of retailers (most have 5-8 candidates); only one offer is made per call anyway.
The pre-call check (``precall_check``) applies the same rules to a call started by hand from the console or the text
simulator: do-not-call and permitted hours block; the preferred window and the two-day gap warn, and the operator may
override a warning, which is then recorded on the call log as an audit flag (E03).
Call history (``call_history``) feeds the plan when a plan time is given: a completed call within
``business.min_days_between_calls`` days suppresses the retailer (``RECENTLY_CALLED``) unless an agent callback is
due; a due agent callback or an open complaint follow-up makes the retailer eligible and sets relationship = 1;
recency counts days since the last completed call.
REQ: FR-01, FC-02, DL-C, E02, E03, C-2.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, time, timedelta
from typing import Any

from telecaller.config import BusinessSettings, Settings
from telecaller.data.repository import SQLiteRepository
from telecaller.domain.features import sku_states
from telecaller.domain.recommender import cross_sell_candidates

#: Callback reasons the engine books by itself (automatic retries): they never lift the calling-hours block.
AUTO_RETRY_REASONS = ("call_dropped", "no_response")


def _pct_rank(values: dict[str, int], key: str) -> float:
    """Percentile rank with average ranks for ties (equals pandas ``rank(pct=True)``).

    Args:
        values: ID -> value.
        key: The ID to rank.

    Returns:
        Average 1-based rank of the value divided by the number of values.
    """
    v = values[key]
    below = sum(1 for x in values.values() if x < v)
    equal = sum(1 for x in values.values() if x == v)
    return (below + (equal + 1) / 2) / len(values)


def priority(repo: SQLiteRepository, retailer_id: str, window: str, s: BusinessSettings,
             days_since_last_call: int | None = None, relationship: float = 0.0) -> dict[str, Any]:
    """Priority score with components and "why now" reasons.

    urgency = 0.5 x min(mean due_ratio of the top-3 due SKUs, 2)/2 + 0.5 x due SKUs / 10;
    value = 0.5 x percentile of TOV among callable retailers + 0.5 x percentile within the segment;
    opportunity = min(best cross-sell value / TOV, 1); recency = min(days since last call / 14, 1), never
    called = 1; penalty = stock_block_penalty x share of due SKUs out of stock.

    Args:
        repo: Repository.
        retailer_id: Retailer ID.
        window: The window being planned, e.g. ``"17:00-19:00"``.
        s: Business settings.
        days_since_last_call: Days since the last completed call (None = never called).
        relationship: 1.0 when a callback is due or a complaint needs follow-up.

    Returns:
        Dict with retailer, window, score, components, reasons (sentences) and facts (the same numbers, structured:
        due_skus, skus, top_due, oos_due, typical_order_inr, segment, cross_sell_options).
    """
    states = sku_states(repo, retailer_id)
    due = [st for st in states if st.is_due(s)]
    top3 = sorted((float(st.due_ratio) for st in due), reverse=True)[:3]
    urgency = 0.5 * min(sum(top3) / len(top3) if top3 else 0.0, 2.0) / 2 + 0.5 * len(due) / len(states)
    callable_ids = [r.retailer_id for r in repo.retailers() if not repo.is_do_not_call(r.retailer_id)]
    tov = {r: repo.preference(r).typical_order_value_inr for r in callable_ids}
    seg = repo.retailer(retailer_id).retailer_segment
    tov_seg = {r: v for r, v in tov.items() if repo.retailer(r).retailer_segment == seg}
    value = 0.5 * _pct_rank(tov, retailer_id) + 0.5 * _pct_rank(tov_seg, retailer_id)
    cs = cross_sell_candidates(repo, retailer_id, s)
    my_tov = repo.preference(retailer_id).typical_order_value_inr
    opportunity = min(cs[0]["value_inr"] / my_tov, 1.0) if cs else 0.0
    recency = 1.0 if days_since_last_call is None else min(days_since_last_call / s.recency_norm_days, 1.0)
    oos_share = sum(st.stock == 0 for st in due) / len(due) if due else 0.0
    w = s.weights
    score = (w.urgency * urgency + w.value * value + w.opportunity * opportunity + w.relationship * relationship
             + w.recency * recency - s.stock_block_penalty * oos_share)
    top = sorted(due, key=lambda st: -st.due_ratio)[:3]
    reasons = [f"{len(due)} of 10 SKUs due; top: " + ", ".join(
        f"{repo.product(st.sku_id).display_name} ({float(st.due_ratio):.2f})" for st in top)]
    if oos_share:
        reasons.append(f"{sum(st.stock == 0 for st in due)} due SKU(s) out of stock at "
                       f"{repo.retailer(retailer_id).distributor_id} (penalty)")
    reasons.append(f"typical order Rs {my_tov:,} ({seg} segment)")
    if cs:
        reasons.append(f"{len(cs)} in-stock cross-sell candidate(s)")
    # Decision: structured ``facts`` next to the sentence ``reasons``, over parsing the sentences in the console,
    # because the planner view shows a short "why now" (counts, top products, no due ratios) and the sentences stay
    # the full explanation (tooltip, golden fixture, docs).
    facts = {"due_skus": len(due), "skus": len(states), "top_due": [repo.product(st.sku_id).display_name for st in top],
             "oos_due": sum(st.stock == 0 for st in due), "typical_order_inr": my_tov, "segment": seg,
             "cross_sell_options": len(cs)}
    return {"retailer": retailer_id, "window": window, "score": round(score, 2),
            "components": {"urgency": round(urgency, 3), "value": round(value, 3), "opportunity": round(opportunity, 3),
                           "relationship": relationship, "recency": recency, "oos_penalty_share": round(oos_share, 3)},
            "reasons": reasons, "facts": facts}


def in_window(window: str, clock: time) -> bool:
    """True when a demo-clock time is inside an ``HH:MM-HH:MM`` window (end exclusive).

    Args:
        window: Window text.
        clock: Time of day.

    Returns:
        Whether the clock is inside the window.
    """
    start, end = (datetime.strptime(t, "%H:%M").time() for t in window.split("-"))
    return start <= clock < end


def window_bounds(window: str, day: datetime) -> tuple[datetime, datetime]:
    """The start and end of an ``HH:MM-HH:MM`` window on a given day.

    Args:
        window: Window text.
        day: Any time on the day.

    Returns:
        (start, end) as naive demo-clock datetimes.
    """
    start, end = (datetime.strptime(t, "%H:%M").time() for t in window.split("-"))
    return datetime.combine(day.date(), start), datetime.combine(day.date(), end)


#: Outcomes of calls that never really reached the retailer; they do not count as a recent completed call (E03).
NOT_COMPLETED_OUTCOMES = frozenset({"DROPPED", "NO_RESPONSE"})
#: Escalation states in which a complaint still needs a follow-up.
OPEN_ESCALATION_STATES = frozenset({"OPEN", "ASSIGNED"})


@dataclass(frozen=True)
class CallHistory:
    """What the planner needs from the runtime records, read once per plan.

    Attributes:
        last_completed: Retailer -> end of its latest completed call (dropped and unanswered calls excluded).
        callbacks: Retailer -> due times of its OPEN agent-owned callback tasks (retailer requests and retries).
        open_complaints: Retailers with a complaint escalation still OPEN or ASSIGNED.
    """

    last_completed: dict[str, datetime] = field(default_factory=dict)
    callbacks: dict[str, list[datetime]] = field(default_factory=dict)
    open_complaints: frozenset[str] = frozenset()


def _stamp(value: Any) -> datetime | None:
    """Parse a record timestamp (records are written on the naive demo clock).

    Args:
        value: ISO text from a record.

    Returns:
        A naive datetime, or None when missing or malformed (a bad record must not break the plan).
    """
    try:
        stamp = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    return stamp.replace(tzinfo=None)


def call_history(repo: SQLiteRepository) -> CallHistory:
    """Collect completed calls, open agent callbacks and open complaint follow-ups for the planner.

    Decision: only agent-owned callbacks bring a retailer into the agent's plan, over every open callback, because
    an escalation's callback (``owner="human"``) is a person's task; the agent dialling the same retailer for it
    would duplicate the follow-up.

    Args:
        repo: Repository (``CallLog``, ``CallbackTask`` and ``Escalation`` records).

    Returns:
        The history.
    """
    last: dict[str, datetime] = {}
    for log in repo.records("CallLog"):
        ended, rid = _stamp(log.get("ended_at")), log.get("retailer_id")
        if log.get("outcome") in NOT_COMPLETED_OUTCOMES or ended is None or not rid:
            continue
        if rid not in last or ended > last[rid]:
            last[rid] = ended
    callbacks: dict[str, list[datetime]] = {}
    for task in repo.records("CallbackTask"):
        due, rid = _stamp(task.get("due_at")), task.get("retailer_id")
        if task.get("status", "OPEN") == "OPEN" and task.get("owner", "agent") == "agent" and due and rid:
            callbacks.setdefault(rid, []).append(due)
    complaints = frozenset(e["retailer_id"] for e in repo.records("Escalation")
                           if e.get("reason") == "complaint" and e.get("status") in OPEN_ESCALATION_STATES
                           and e.get("retailer_id"))
    return CallHistory(last, callbacks, complaints)


def _callback_due(history: CallHistory, retailer_id: str, own_window: bool, start: datetime,
                  end: datetime) -> datetime | None:
    """The earliest open agent callback that this window should serve.

    A callback is served by the window it falls due in (whatever the retailer's preferred window: a requested
    time overrides the preferred window, C-2) and, once overdue, by the retailer's own window.

    Args:
        history: Call history.
        retailer_id: Retailer.
        own_window: Whether the planned window is the retailer's preferred window.
        start: Window start on the plan day.
        end: Window end on the plan day.

    Returns:
        The due time, or None.
    """
    dues = [d for d in history.callbacks.get(retailer_id, []) if d < end and (d >= start or own_window)]
    return min(dues) if dues else None


def plan_window(repo: SQLiteRepository, window: str, s: BusinessSettings,
                now: datetime | None = None) -> dict[str, Any]:
    """The ordered call plan for one calling window.

    Hard filters: not do-not-call (sheet or runtime); the retailer's window matches (or an agent callback falls
    due in it); no completed call within ``s.min_days_between_calls`` days of ``now`` unless an agent callback is
    due (``RECENTLY_CALLED``); at least one due SKU in stock at its own distributor, or a due agent callback or an
    open complaint follow-up. Suppressed retailers are listed with the reason (E02: never silently dropped).

    Decision: history is applied only when a plan time is given, over guessing "now" from the wall clock, because
    the demo runs on a fixed demo clock; with no records the plan equals the as-of-date plan either way.

    Args:
        repo: Repository.
        window: e.g. ``"17:00-19:00"``.
        s: Business settings.
        now: The demo-clock time the plan is made at (the console passes the engine clock); None plans the as-of
            date without call history (the golden fixture).

    Returns:
        Dict with eligible count, the ranked plan and the suppressed retailers.
    """
    history = call_history(repo) if now is not None else CallHistory()
    # Without a plan time there is no history, so the window bounds are never compared with anything.
    start, end = window_bounds(window, now) if now is not None else (datetime.min, datetime.min)
    windows = {r.retailer_id: repo.preference(r.retailer_id).preferred_calling_window for r in repo.retailers()}
    members = [r for r, w in windows.items() if w == window]
    members += sorted(r for r in history.callbacks if windows.get(r) not in (None, window)
                      and _callback_due(history, r, False, start, end) is not None)
    dnc = {r for r in members if repo.is_do_not_call(r)}
    suppressed: list[dict[str, Any]] = [{"retailer": r, "reason": "DO_NOT_CALL"} for r in sorted(dnc)]
    gap = timedelta(days=s.min_days_between_calls)
    ranked = []
    for r in members:
        if r in dnc:
            continue
        callback = _callback_due(history, r, windows[r] == window, start, end)
        complaint = r in history.open_complaints
        last = history.last_completed.get(r)
        if now is not None and last is not None and now - last < gap and callback is None:
            suppressed.append({"retailer": r, "reason": "RECENTLY_CALLED", "last_call": last.isoformat(),
                               "detail": f"completed call within {s.min_days_between_calls} days and no callback due"})
            continue
        if callback is None and not complaint and not any(st.is_due(s) and st.stock > 0 for st in sku_states(repo, r)):
            suppressed.append({"retailer": r, "reason": "NO_DUE_SKU_IN_STOCK"})
            continue
        days = None if now is None or last is None else max((now.date() - last.date()).days, 0)
        row = priority(repo, r, window, s, days_since_last_call=days,
                       relationship=1.0 if callback is not None or complaint else 0.0)
        why = []
        if callback is not None:
            why.append(f"callback due {callback:%Y-%m-%d %H:%M}")
        if complaint:
            why.append("open complaint: follow up")
        if last is not None:
            why.append(f"last completed call {last:%Y-%m-%d}")
        row["reasons"] = why + row["reasons"]
        row["facts"].update({"callback_due": callback.isoformat() if callback is not None else None,
                             "open_complaint": complaint, "last_call": last.date().isoformat() if last else None})
        ranked.append(row)
    ranked.sort(key=lambda p: (-p["score"], p["retailer"]))
    return {"window": window, "eligible": len(ranked), "plan": ranked, "suppressed": suppressed}


def precall_check(repo: SQLiteRepository, settings: Settings, retailer_id: str, now: datetime) -> dict[str, Any]:
    """The pre-call rules for a call started by hand (console ring, console text call, text simulator) (E03).

    Blocking (never overridable): the retailer is on the do-not-call list (E02, CS16); the demo clock is outside the
    permitted calling hours (C-2). Warnings (the operator may override; each override becomes the audit flag
    ``precall_override:<code>`` on the call log): ``outside_window`` (the demo clock is outside the retailer's
    preferred calling window) and ``recent_call`` (a completed call within ``business.min_days_between_calls``
    days). Both warnings are waived when a callback for the retailer is due, because a requested callback overrides
    the preferred window (C-2).

    Decision: warn and allow an audited override, over refusing, because a demo must be able to call the same retailer
    twice, while a production planner applies the same rules as hard filters.

    Args:
        repo: Repository (do-not-call list, preferences, call logs, callback tasks).
        settings: Settings (calling hours, ``business.min_days_between_calls``).
        retailer_id: The retailer to call.
        now: Demo-clock time of the call.

    Returns:
        ``{"retailer_id", "allowed", "blocked": [{"code", "message"}], "warnings": [{"code", "message"}],
        "callback_due", "audit_flags"}``; ``allowed`` is False only when something blocks. A retailer-requested
        callback that fell due within ``business.requested_callback_grace_min`` minutes lifts the calling-hours
        block (audit flag ``requested_callback_outside_hours``).
    """
    blocked: list[dict[str, str]] = []
    warnings: list[dict[str, str]] = []
    audit: list[str] = []
    start, end = settings.calling_hours
    if repo.is_do_not_call(retailer_id):
        blocked.append({"code": "do_not_call", "message": "The retailer is on the do-not-call list."})
    due_tasks = [t for t in repo.records("CallbackTask", retailer_id=retailer_id)
                 if t.get("status", "OPEN") == "OPEN" and datetime.fromisoformat(t["due_at"]) <= now]
    callback_due = bool(due_tasks)
    grace = timedelta(minutes=settings.business.requested_callback_grace_min)
    # A callback the retailer asked for (owner agent, not an automatic retry) that fell due within the grace period.
    requested_due = [t for t in due_tasks if t.get("reason") not in AUTO_RETRY_REASONS
                     and t.get("owner", "agent") == "agent" and now - datetime.fromisoformat(t["due_at"]) <= grace]
    if not start <= now.time() < end:
        if requested_due:
            # Decision: the retailer chose this hour, so the call goes ahead outside the calling hours, with an
            # audit flag; calls the planner starts on its own keep the calling hours (TRAI promotional-call hours),
            # because nobody asked for them (docs/adr/0024).
            audit.append("requested_callback_outside_hours")
        else:
            blocked.append({"code": "outside_calling_hours",
                            "message": f"{now:%H:%M} is outside the permitted calling hours "
                                       f"({start:%H:%M}-{end:%H:%M})."})
    if not callback_due:
        window = repo.preference(retailer_id).preferred_calling_window
        if not in_window(window, now.time()):
            warnings.append({"code": "outside_window",
                             "message": f"{now:%H:%M} is outside the retailer's preferred window {window}."})
        gap = timedelta(days=settings.business.min_days_between_calls)
        recent = [c for c in repo.records("CallLog", retailer_id=retailer_id)
                  if c.get("outcome") not in NOT_COMPLETED_OUTCOMES
                  and now - datetime.fromisoformat(c["ended_at"]) < gap]
        if recent:
            last = recent[-1]
            warnings.append({"code": "recent_call",
                             "message": f"Already called on {last['ended_at'][:16].replace('T', ' ')} (outcome "
                                        f"{last.get('outcome')}); the rule is one completed call every "
                                        f"{settings.business.min_days_between_calls} days."})
    return {"retailer_id": retailer_id, "allowed": not blocked, "blocked": blocked, "warnings": warnings,
            "callback_due": callback_due, "audit_flags": audit}


def override_flags(check: dict[str, Any]) -> list[str]:
    """The audit flags recorded when the operator calls despite the pre-call warnings (E03).

    Args:
        check: A ``precall_check`` result.

    Returns:
        ``["precall_override:<code>", ...]`` plus the check's informational audit flags (for example
        ``requested_callback_outside_hours``); empty when there were neither.
    """
    return [f"precall_override:{w['code']}" for w in check["warnings"]] + list(check.get("audit_flags", []))
