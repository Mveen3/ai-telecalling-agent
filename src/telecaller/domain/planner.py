"""When to call: the daily call plan per calling window (BUSINESS_LOGIC.md section 3).

Priority (0-100) = 35 urgency + 25 value + 15 opportunity + 15 relationship + 10 recency - 20 x share of due
SKUs out of stock ("stock-aware calling"). Decision (D12a): opportunity is the value of the single best
cross-sell relative to the retailer's typical order, not the candidate count, which saturates for ~95% of
retailers (most have 5-8 candidates) and so ranks nothing; only one offer is made per call anyway.
REQ: FR-01, FC-02, DL-C, E02, E03.
"""

from __future__ import annotations

from datetime import datetime, time
from typing import Any

from telecaller.config import BusinessSettings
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
