"""What to recommend: the repeat list, one cross-sell, and out-of-stock alternatives (BUSINESS_LOGIC.md 4, 7).

The LLM never chooses products: it phrases the candidate the code ranks first (SKU-mention rail, D10).
Decision (D12): explainable rules with reason codes, over a learned recommender, because 100 retailers with no
co-purchase signal (SKU-pair lift 0.60-1.29) would make association rules or collaborative filtering fit noise.
REQ: FR-05, FR-06, FR-08, FC-06, FC-07, CS03, CS14, S2, I8, I9.
"""

from __future__ import annotations

import math
from fractions import Fraction
from typing import Any

from telecaller.config import BusinessSettings
from telecaller.data.repository import SQLiteRepository
from telecaller.domain.features import SkuState, frac, segment_median_rounded, sku_states, suggested_qty

#: Pack trade-ups within a product line (smaller -> larger pack); also an upsell (FR-08).
TRADE_UPS: dict[str, str] = {"P002": "P001", "P001": "P003", "P017": "P018", "P013": "P012", "P009": "P010",
                             "P006": "P007"}

#: Cross-sell reason codes, strongest first (D12c). Decision: rank by tier, then value, over value x relevance
#: weights, because weights let R064's Rs 7,380 5 L trade-up outrank the due 1 L that CS14 intends (history wins).
REASON_TIERS: tuple[str, ...] = ("HISTORY_DUE_OTHER_CATEGORY", "PACK_TRADE_UP", "PREFERRED_BRAND_NEVER_BOUGHT",
                                 "PEER_WHITE_SPACE", "LABEL_PREMISE_HOLDS")
TIER: dict[str, int] = {reason: i + 1 for i, reason in enumerate(REASON_TIERS)}

#: Substitute group and sub-line per SKU (D12e); singleton groups have no close alternative (back-in-stock callback).
#: Decision: explicit groups over the sheet's Category, which is too coarse (it offers Oats for Honey, Gel for Deo).
SUBSTITUTES: dict[str, tuple[str, str]] = {
    "P001": ("coconut_oil", "plain"), "P002": ("coconut_oil", "plain"), "P003": ("coconut_oil", "plain"),
    "P017": ("coconut_oil", "plain"), "P018": ("coconut_oil", "plain"),
    "P004": ("coconut_oil", "advansed"), "P005": ("coconut_oil", "advansed"),
    "P006": ("edible_oil", "gold"), "P007": ("edible_oil", "gold"), "P008": ("edible_oil", "active"),
    "P009": ("oats", "plain"), "P010": ("oats", "plain"), "P011": ("oats", "masala"),
    "P012": ("serum", "serum"), "P013": ("serum", "serum"),
    "P014": ("hair_gel", "gel"), "P015": ("deodorant", "deodorant"), "P016": ("hair_cream", "cream"),
    "P019": ("honey", "honey"), "P020": ("peanut_butter", "spread"),
}


def pack_volume(pack_size: str) -> Fraction:
    """Litres (or kilograms) in a pack: '500 ml' -> 1/2, '1 litre' -> 1, '500 g' -> 1/2, '1 kg' -> 1.

    Args:
        pack_size: Pack_Size text.

    Returns:
        Exact volume or mass.
    """
    qty, unit = pack_size.split()
    return Fraction(qty) / 1000 if unit.lower() in ("ml", "g") else Fraction(qty)


def replenishment_candidates(repo: SQLiteRepository, retailer_id: str, s: BusinessSettings,
                             call_id: str | None = None) -> list[dict[str, Any]]:
    """The repeat list: bought SKUs with due_ratio >= 0.8 and stock, ranked by due_ratio x line value.

    Args:
        repo: Repository.
        retailer_id: Retailer ID.
        s: Business settings.
        call_id: Live call (for ``available_now``).

    Returns:
        Ranked candidates with the numbers needed to explain them.
    """
    out = []
    for st in sku_states(repo, retailer_id, call_id):
        if not st.is_candidate(s) or st.stock <= 0:
            continue  # out of stock: never pitched (I8)
        q = suggested_qty(st, s)
        p = repo.product(st.sku_id)
        value = q.suggested * p.billing_price_inr
        out.append({"sku": st.sku_id, "name": p.display_name, "due_ratio": round(float(st.due_ratio), 3),
                    "is_due": st.is_due(s), "stock": st.stock, "last": st.record.last_qty,
                    "days_since": st.record.days_since_last_order, "cover_days": round(float(st.cover_days), 1),
                    **q.as_dict(), "line_value_inr": value, "rank_key": round(float(st.due_ratio) * value, 1),
                    "reason": "DUE_REPLENISH" if st.is_due(s) else "NEARLY_DUE_REPLENISH"})
    return sorted(out, key=lambda c: (-c["rank_key"], c["sku"]))


def oos_alternatives(repo: SQLiteRepository, retailer_id: str, sku_id: str,
                     call_id: str | None = None) -> list[dict[str, Any]]:
    """In-stock alternatives for an out-of-stock SKU at the retailer's own distributor, best first (D12e).

    Tiers: 1 same product, other pack; 2 same brand, other product in the substitute group; 3 other Marico
    brand in the group. Within a tier: same sub-line, same pack size, bought before, then stock.
    An empty list means "no close alternative" (offer a back-in-stock callback).

    Args:
        repo: Repository.
        retailer_id: Retailer ID.
        sku_id: The requested SKU.
        call_id: Live call.

    Returns:
        Ordered alternatives.
    """
    dist = repo.retailer(retailer_id).distributor_id
    me = repo.product(sku_id)
    group, subline = SUBSTITUTES[sku_id]
    bought = {h.sku_id for h in repo.history(retailer_id)}
    out = []
    for p in repo.products():
        if p.sku_id == sku_id or SUBSTITUTES[p.sku_id][0] != group:
            continue
        stock = repo.available_now(dist, p.sku_id, call_id)
        if stock <= 0:
            continue
        tier = 1 if p.product_name == me.product_name else 2 if p.brand == me.brand else 3
        out.append({"sku": p.sku_id, "name": p.display_name, "tier": tier, "stock": stock,
                    "bought_before": p.sku_id in bought, "same_subline": SUBSTITUTES[p.sku_id][1] == subline,
                    "same_pack_size": p.pack_size == me.pack_size})
    return sorted(out, key=lambda a: (a["tier"], not a["same_subline"], not a["same_pack_size"],
                                      not a["bought_before"], -a["stock"], a["sku"]))


def _penetration(repo: SQLiteRepository) -> dict[str, float]:
    """Share of all retailers who have bought each SKU.

    Args:
        repo: Repository.

    Returns:
        SKU -> share.
    """
    n = len(repo.retailers())
    counts: dict[str, int] = {}
    for r in repo.retailers():
        for h in repo.history(r.retailer_id):
            counts[h.sku_id] = counts.get(h.sku_id, 0) + 1
    return {p.sku_id: counts.get(p.sku_id, 0) / n for p in repo.products()}


def peer_white_space(repo: SQLiteRepository, retailer_id: str, s: BusinessSettings) -> list[dict[str, Any]]:
    """Never-bought SKUs clearly more adopted among similar outlets (TIFU-KNN style, tier 4).

    Peers share the outlet type or the segment; similarity is the Jaccard index of bought-SKU sets; the top-k
    neighbours vote. A SKU qualifies when neighbour adoption >= peer_min_adoption and exceeds its base
    penetration by peer_min_lift_over_base. Often empty on this synthetic data, which is honest.

    Args:
        repo: Repository.
        retailer_id: Retailer ID.
        s: Business settings.

    Returns:
        Qualifying SKUs with adoption figures.
    """
    me_r = repo.retailer(retailer_id)
    bought = {r.retailer_id: {h.sku_id for h in repo.history(r.retailer_id)} for r in repo.retailers()}
    me = bought[retailer_id]
    pool = [r.retailer_id for r in repo.retailers() if r.retailer_id != retailer_id
            and (r.outlet_type == me_r.outlet_type or r.retailer_segment == me_r.retailer_segment)]
    sims = sorted(((len(me & bought[r]) / len(me | bought[r]), r) for r in pool), reverse=True)[: s.knn_k]
    pen = _penetration(repo)
    out = []
    for p in repo.products():
        if p.sku_id in me:
            continue
        adoption = sum(p.sku_id in bought[r] for _, r in sims) / max(1, len(sims))
        if adoption >= s.peer_min_adoption and adoption >= pen[p.sku_id] + s.peer_min_lift_over_base:
            out.append({"sku": p.sku_id, "adoption_among_peers": round(adoption, 2),
                        "base_penetration": round(pen[p.sku_id], 2)})
    return out


def label_premise(repo: SQLiteRepository, retailer_id: str) -> tuple[bool, str]:
    """Check whether the sheet's Cross_Sell_Opportunity label's own premise holds (labels are weak priors).

    Args:
        repo: Repository.
        retailer_id: Retailer ID.

    Returns:
        (premise holds, explanation).
    """
    lab = repo.preference(retailer_id).cross_sell_opportunity
    b = {h.sku_id for h in repo.history(retailer_id)}
    if lab == "Saffola Gold replenishment":
        ok = bool(b & {"P006", "P007"})
        return ok, "buys Saffola Gold" if ok else "never bought Saffola Gold (conflict)"
    if lab == "Parachute 200 ml to 500 ml trade-up":
        ok = "P002" in b and "P001" not in b
        return ok, "buys P002 and not P001" if ok else "premise false (no P002, or already buys P001)"
    if lab == "Saffola Oats cross-sell":
        ok = not (b & {"P009", "P010"})
        return ok, "no plain oats yet" if ok else "already buys plain oats"
    if lab == "Livon / Set Wet personal care cross-sell":
        missing = {"P012", "P013", "P014", "P015"} - b
        return bool(missing), f"missing {sorted(missing)}" if missing else "already buys all four"
    return False, "no label opportunity"


def cross_sell_candidates(repo: SQLiteRepository, retailer_id: str, s: BusinessSettings,
                          todays_brands: set[str] | frozenset[str] = frozenset(),
                          todays_categories: set[str] | frozenset[str] = frozenset(),
                          exclude: set[str] | frozenset[str] = frozenset(),
                          call_id: str | None = None) -> list[dict[str, Any]]:
    """Explore-item candidates with reason codes, ranked by reason tier, then value (BUSINESS_LOGIC.md 7).

    Args:
        repo: Repository.
        retailer_id: Retailer ID.
        s: Business settings.
        todays_brands: Brands in today's cart (history-backed offers must come from other brands).
        todays_categories: Categories in today's cart.
        exclude: SKUs in the cart or already offered this call (alternatives, repeat suggestions, declined).
        call_id: Live call.

    Returns:
        Ranked candidates, each SKU once with its strongest reason.
    """
    dist = repo.retailer(retailer_id).distributor_id
    segment = repo.retailer(retailer_id).retailer_segment
    states = {st.sku_id: st for st in sku_states(repo, retailer_id, call_id)}
    bought = set(states)
    cands: dict[str, dict[str, Any]] = {}

    def add(sku: str, reason: str, qty: int, note: str) -> None:
        """Insert or upgrade a candidate when in stock and not excluded (keeps the strongest tier).

        Args:
            sku: Candidate SKU.
            reason: Reason code from ``REASON_TIERS``.
            qty: Suggested quantity (capped to the available stock, at least 1).
            note: Plain-language reason for logs and the console.
        """
        stock = repo.available_now(dist, sku, call_id)
        if stock <= 0 or sku in exclude:
            return
        qty = max(1, min(qty, stock))
        p = repo.product(sku)
        if sku not in cands or TIER[reason] < cands[sku]["tier"]:
            cands[sku] = {"sku": sku, "name": p.display_name, "reason": reason, "tier": TIER[reason], "qty": qty,
                          "stock": stock, "value_inr": qty * p.billing_price_inr, "note": note,
                          "margin_per_unit_inr": p.margin_inr}

    history_due: set[str] = set()
    for sku, st in states.items():  # tier 1: history-backed, due, other brand and category
        p = repo.product(sku)
        if st.is_due(s) and p.brand not in todays_brands and p.category not in todays_categories:
            history_due.add(sku)
            add(sku, "HISTORY_DUE_OTHER_CATEGORY", suggested_qty(st, s).suggested,
                f"last {st.record.last_qty}, {st.record.days_since_last_order} days ago, "
                f"due {float(st.due_ratio):.2f}")
    for small, big in TRADE_UPS.items():  # tier 2: pack trade-up (D12b, D12d)
        if small in bought and big not in bought and states[small].is_candidate(s) and small not in history_due:
            last_small = states[small].record.last_qty
            vol = last_small * pack_volume(repo.product(small).pack_size) / pack_volume(repo.product(big).pack_size)
            qty = max(1, math.floor(vol + Fraction(1, 2)))
            add(big, "PACK_TRADE_UP", qty, f"buys {repo.product(small).display_name} (last {last_small}); "
                                           f"{qty} x {repo.product(big).display_name} is about the same volume")
    pref = repo.preference(retailer_id)
    bought_brands = {repo.product(k).brand for k in bought}
    pen = _penetration(repo)
    for brand in sorted(set(pref.preferred_brands) - bought_brands):  # tier 3
        best = max((p.sku_id for p in repo.products() if p.brand == brand), key=lambda k: (pen[k], k))
        add(best, "PREFERRED_BRAND_NEVER_BOUGHT", segment_median_rounded(repo, best, segment),
            f"prefers {brand}, never ordered it")
    for w in peer_white_space(repo, retailer_id, s):  # tier 4
        add(w["sku"], "PEER_WHITE_SPACE", segment_median_rounded(repo, w["sku"], segment),
            f"{w['adoption_among_peers']:.0%} of similar outlets vs {w['base_penetration']:.0%} overall")
    ok, why = label_premise(repo, retailer_id)  # tier 5
    if ok and pref.cross_sell_opportunity == "Saffola Oats cross-sell":
        add("P009", "LABEL_PREMISE_HOLDS", segment_median_rounded(repo, "P009", segment), why)
    return sorted(cands.values(), key=lambda c: (c["tier"], -c["value_inr"], c["sku"]))


def due_states(repo: SQLiteRepository, retailer_id: str, s: BusinessSettings,
               call_id: str | None = None) -> list[SkuState]:
    """The retailer's due SKUs (due_ratio >= due_threshold), most overdue first.

    Args:
        repo: Repository.
        retailer_id: Retailer ID.
        s: Business settings.
        call_id: Live call.

    Returns:
        Due SKU states.
    """
    return sorted((st for st in sku_states(repo, retailer_id, call_id) if st.is_due(s)),
                  key=lambda st: (-st.due_ratio, st.sku_id))


__all__ = ["REASON_TIERS", "SUBSTITUTES", "TIER", "TRADE_UPS", "cross_sell_candidates", "due_states", "frac",
           "label_premise", "oos_alternatives", "pack_volume", "peer_white_space", "replenishment_candidates"]


def explain_quantity(repo: SQLiteRepository, retailer_id: str, sku_id: str, s: BusinessSettings,
                     call_id: str | None = None) -> dict[str, Any] | None:
    """The inputs and steps behind the suggested quantity of one SKU, for "why this many?" (never changes it).

    Reads the same ``suggested_qty`` the offer used, so the explanation and the offer cannot disagree:
    target = Last + safety_days x Avg / 30; est_on_hand = max(0, Last - Avg / 30 x Days);
    suggested = clamp(ceil(target - est_on_hand), 1, min(ceil(clamp_multiplier x max(Last, Prev)), stock)).

    Args:
        repo: Repository.
        retailer_id: Retailer.
        sku_id: The SKU asked about.
        s: Business settings.
        call_id: The call (its own stock holds count as available).

    Returns:
        ``{"sku", "last", "previous", "avg", "days", "daily_rate", "cover_days", "horizon_days", "target",
        "est_on_hand", "raw", "cap", "stock", "suggested", "capped"}`` (numbers rounded for speech), or None for a
        SKU the retailer never bought (no history to explain).
    """
    state = next((st for st in sku_states(repo, retailer_id, call_id) if st.sku_id == sku_id), None)
    if state is None:
        return None
    r = state.record
    sug = suggested_qty(state, s)
    return {"sku": sku_id, "last": r.last_qty, "previous": r.previous_qty, "avg": r.avg_monthly_qty,
            "days": r.days_since_last_order, "daily_rate": round(float(state.daily_rate), 2),
            "cover_days": round(float(state.cover_days), 1),
            "horizon_days": round(float(state.cover_days) + s.safety_days),
            "target": round(float(sug.target), 2), "est_on_hand": round(float(sug.est_on_hand)),
            "raw": sug.raw, "cap": sug.cap, "stock": state.stock, "suggested": sug.suggested,
            "capped": sug.raw > sug.cap}


def explain_product(repo: SQLiteRepository, retailer_id: str, sku_id: str, s: BusinessSettings,
                    call_id: str | None = None) -> dict[str, Any] | None:
    """Why a SKU is suggested to this retailer, for "why this product?": its reason code and short evidence.

    Order: a cross-sell candidate's reason tier (HISTORY_DUE_OTHER_CATEGORY, PACK_TRADE_UP,
    PREFERRED_BRAND_NEVER_BOUGHT, PEER_WHITE_SPACE, LABEL_PREMISE_HOLDS); else ``DUE`` for a bought SKU whose
    due ratio reaches the repeat-list threshold; else None.

    Args:
        repo: Repository.
        retailer_id: Retailer.
        sku_id: The SKU asked about.
        s: Business settings.
        call_id: The call.

    Returns:
        ``{"sku", "reason", "note", "days"}`` or None.
    """
    for c in cross_sell_candidates(repo, retailer_id, s, call_id=call_id):
        if c["sku"] == sku_id:
            return {"sku": sku_id, "reason": c["reason"], "note": c["note"], "days": None}
    state = next((st for st in sku_states(repo, retailer_id, call_id) if st.sku_id == sku_id), None)
    if state is not None and state.is_candidate(s):
        return {"sku": sku_id, "reason": "DUE", "note": "", "days": state.record.days_since_last_order}
    return None
