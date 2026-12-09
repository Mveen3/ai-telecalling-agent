"""When to call: the daily call plan per calling window (BUSINESS_LOGIC.md section 3).

Priority (0-100) = 35 urgency + 25 value + 15 opportunity + 15 relationship + 10 recency - 20 x share of due
SKUs out of stock ("stock-aware calling").
Decision (D12a): opportunity = best cross-sell value / typical order, over the candidate count, which saturates for
~95% of retailers (most have 5-8 candidates); only one offer is made per call anyway.
The pre-call check (``precall_check``) applies the same rules to a call started by hand from the console or the text
simulator: do-not-call and permitted hours block; the preferred window and the two-day gap warn, and the operator may
override a warning, which is then recorded on the call log as an audit flag (E03).
REQ: FR-01, FC-02, DL-C, E02, E03, C-2.
"""

from __future__ import annotations

from datetime import datetime, time, timedelta
from typing import Any

from telecaller.config import BusinessSettings, Settings
from telecaller.data.repository import SQLiteRepository
from telecaller.domain.features import sku_states
from telecaller.domain.recommender import cross_sell_candidates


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
        Dict with retailer, window, score, components and reasons.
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
    return {"retailer": retailer_id, "window": window, "score": round(score, 2),
            "components": {"urgency": round(urgency, 3), "value": round(value, 3), "opportunity": round(opportunity, 3),
                           "relationship": relationship, "recency": recency, "oos_penalty_share": round(oos_share, 3)},
            "reasons": reasons}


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


def plan_window(repo: SQLiteRepository, window: str, s: BusinessSettings) -> dict[str, Any]:
    """The ordered call plan for one calling window on the as-of date.

    Hard filters: not do-not-call (sheet or runtime); the retailer's window matches; at least one due SKU in
    stock at its own distributor. Suppressed retailers are listed with the reason (E02: never silently dropped).

    Args:
        repo: Repository.
        window: e.g. ``"17:00-19:00"``.
        s: Business settings.

    Returns:
        Dict with eligible count, the ranked plan and the suppressed retailers.
    """
    members = [r.retailer_id for r in repo.retailers()
               if repo.preference(r.retailer_id).preferred_calling_window == window]
    suppressed = [{"retailer": r, "reason": "DO_NOT_CALL"} for r in sorted(members) if repo.is_do_not_call(r)]
    ranked = []
    for r in members:
        if repo.is_do_not_call(r):
            continue
        if not any(st.is_due(s) and st.stock > 0 for st in sku_states(repo, r)):
            suppressed.append({"retailer": r, "reason": "NO_DUE_SKU_IN_STOCK"})
            continue
        ranked.append(priority(repo, r, window, s))
    ranked.sort(key=lambda p: (-p["score"], p["retailer"]))
    return {"window": window, "eligible": len(ranked), "plan": ranked, "suppressed": suppressed}


#: Outcomes of calls that never really reached the retailer; they do not count as a recent completed call (E03).
NOT_COMPLETED_OUTCOMES = frozenset({"DROPPED", "NO_RESPONSE"})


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
        "callback_due"}``; ``allowed`` is False only when something blocks.
    """
    blocked: list[dict[str, str]] = []
    warnings: list[dict[str, str]] = []
    start, end = settings.calling_hours
    if repo.is_do_not_call(retailer_id):
        blocked.append({"code": "do_not_call", "message": "The retailer is on the do-not-call list."})
    if not start <= now.time() < end:
        blocked.append({"code": "outside_calling_hours",
                        "message": f"{now:%H:%M} is outside the permitted calling hours "
                                   f"({start:%H:%M}-{end:%H:%M})."})
    callback_due = any(t.get("status", "OPEN") == "OPEN" and datetime.fromisoformat(t["due_at"]) <= now
                       for t in repo.records("CallbackTask", retailer_id=retailer_id))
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
            "callback_due": callback_due}


def override_flags(check: dict[str, Any]) -> list[str]:
    """The audit flags recorded when the operator calls despite the pre-call warnings (E03).

    Args:
        check: A ``precall_check`` result.

    Returns:
        ``["precall_override:<code>", ...]`` (empty when there were no warnings).
    """
    return [f"precall_override:{w['code']}" for w in check["warnings"]]
