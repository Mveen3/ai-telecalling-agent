#!/usr/bin/env python3
"""Reference implementation of the business-logic formulas, used to produce worked examples.

Purpose
-------
``docs/design/BUSINESS_LOGIC.md`` explains *when to call, what to recommend, how much, when to
cross-sell and when to escalate* with worked examples on real retailer IDs. This script
computes those examples from the workbook with the documented formulas, and writes them to
``tests/fixtures/golden_business_logic.json``. The production domain engine
(``src/telecaller/domain/``) must reproduce the same numbers: the golden file doubles as an
acceptance test, so the documentation and the code cannot drift apart.

Requirement tags: DL-C (business logic), FR-05 (recommend from history), FR-08 (cross-sell
and upsell), FC-06 (recommendations), FC-07 (inventory awareness), G-3.

Design decisions (kept next to the code by project rule)
--------------------------------------------------------
* **Rules, not learned models.** Pairwise SKU lift in this data is 0.60-1.29 (noise), so
  association rules or collaborative filtering would fit noise. Explainable rules with
  reason codes are used; learned recommenders are proposed for production data.
  Alternatives rejected: Apriori/FP-growth (no signal), matrix factorisation (100 users).
* **Repeat vs explore are separate lists** (Li et al., TOIS 2023): replenishment candidates
  and cross-sell candidates are ranked and evaluated separately.
* **Per-SKU cycles, not Purchase_Frequency_Days.** The latter is assigned by segment and
  does not track history (DATA_AUDIT.md T13), so urgency uses each SKU's own cover days.
* **Integer "due" test** (``Days * Avg >= 30 * Last``) avoids the R013/P017 float trap.
* **Exact arithmetic everywhere (D20).** Quantities use integers and ``fractions.Fraction``:
  the literal float formula ceils 5 rows one unit too high (R024/P014 gives 7, exact 6).
* **Equal weighting inside composite components** (urgency, value) is a labelled
  assumption to be tuned in a pilot; every weight lives in config.
* **Cross-sell ranked by reason tier, then value (D12c),** not value x relevance: a weighted
  product let R064's 9 x Saffola Gold 5 L trade-up outrank the history-backed, due 1 L that
  CS14 intends. Trade-up quantities are volume-equivalent (D12d).
* **OOS alternatives stay inside substitute groups (D12e):** category-level tiers paired
  Honey with Oats and Deodorant with Hair Gel. Five SKUs have no close alternative.
* **I5 calibrated to the data (D19):** history is per-SKU visits, so Typical_Order_Value is
  ~0.42 of a full basket; the order-total check uses 3 x max(TOV, basket value) and a
  per-line floor of 6 units, so normal orders are not re-confirmed needlessly.

Usage
-----
    .venv/bin/python scripts/business_logic_reference.py            # print worked examples
    .venv/bin/python scripts/business_logic_reference.py --write    # also write the golden JSON
"""

from __future__ import annotations

import argparse
import json
import math
from dataclasses import dataclass
from datetime import date, datetime, time
from fractions import Fraction
from pathlib import Path
from typing import Any

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
XLSX = ROOT / "data" / "Marico_Synthetic_Data.xlsx"
GOLDEN = ROOT / "tests" / "fixtures" / "golden_business_logic.json"
AS_OF_DATE = date(2026, 11, 20)


@dataclass(frozen=True)
class Config:
    """Business-logic parameters (mirrors the planned ``config/settings.yaml`` keys).

    Attributes:
        due_threshold: due_ratio at or above which a SKU is "due" (integer test).
        replenish_candidate_threshold: due_ratio for the replenishment candidate list.
        safety_days: extra cover added to the target stock (days).
        clamp_multiplier: suggested qty is capped at this x max(Last, Previous).
        sanity_multiplier: I5 re-confirmation threshold multiplier.
        sanity_min_units: I5 per-line floor, so one-unit histories (limit 3) do not
            re-confirm every normal order (D19).
        w_urgency, w_value, w_opportunity, w_relationship, w_recency: priority weights (sum 100).
        stock_block_penalty: points subtracted x share of due SKUs that are OOS.
        recency_norm_days: days since last completed call that saturates recency.
        knn_k: number of peer neighbours for white-space.
        peer_min_adoption: minimum neighbour adoption share for a peer white-space SKU.
        peer_min_lift_over_base: neighbour adoption must exceed the SKU's base rate by this.
    """

    due_threshold: float = 1.0
    replenish_candidate_threshold: float = 0.8
    safety_days: int = 7
    clamp_multiplier: float = 1.5
    sanity_multiplier: int = 3
    sanity_min_units: int = 6
    w_urgency: int = 35
    w_value: int = 25
    w_opportunity: int = 15
    w_relationship: int = 15
    w_recency: int = 10
    stock_block_penalty: int = 20
    recency_norm_days: int = 14
    knn_k: int = 10
    peer_min_adoption: float = 0.6
    peer_min_lift_over_base: float = 0.10


CFG = Config()

#: Pack trade-ups within the same product line (smaller -> larger pack); also an upsell (FR-08).
TRADE_UPS: dict[str, str] = {
    "P002": "P001",
    "P001": "P003",
    "P017": "P018",
    "P013": "P012",
    "P009": "P010",
    "P006": "P007",
}

#: Cross-sell reason codes, strongest first (D12c); candidates rank by tier, then by value inside a tier.
#: Decision: tier-first over value x relevance weights, because weights let R064's Rs 7,380 5 L trade-up
#: outrank the history-backed, due 1 L that CS14 intends (the retailer's own history is the clearest reason).
REASON_TIERS: tuple[str, ...] = (
    "HISTORY_DUE_OTHER_CATEGORY",  # bought before, due now, not in today's brands/categories (brief Part D, CS14)
    "PACK_TRADE_UP",  # bigger pack of a product the store already buys (also an upsell, FR-08)
    "PREFERRED_BRAND_NEVER_BOUGHT",  # retailer says it prefers the brand but has never ordered it
    "PEER_WHITE_SPACE",  # clearly higher adoption among similar outlets
    "LABEL_PREMISE_HOLDS",  # the sheet's Cross_Sell_Opportunity label, only if its premise holds
)
TIER: dict[str, int] = {reason: i + 1 for i, reason in enumerate(REASON_TIERS)}

#: Substitute group and sub-line per SKU, for out-of-stock alternatives (D12e). A singleton group means
#: "no close alternative": the agent offers a back-in-stock callback instead.
#: Decision: explicit groups over the sheet's Category, which is too coarse (Oats for Honey, Hair Gel for Deo).
SUBSTITUTES: dict[str, tuple[str, str]] = {
    "P001": ("coconut_oil", "plain"),
    "P002": ("coconut_oil", "plain"),
    "P003": ("coconut_oil", "plain"),
    "P017": ("coconut_oil", "plain"),
    "P018": ("coconut_oil", "plain"),
    "P004": ("coconut_oil", "advansed"),
    "P005": ("coconut_oil", "advansed"),
    "P006": ("edible_oil", "gold"),
    "P007": ("edible_oil", "gold"),
    "P008": ("edible_oil", "active"),
    "P009": ("oats", "plain"),
    "P010": ("oats", "plain"),
    "P011": ("oats", "masala"),
    "P012": ("serum", "serum"),
    "P013": ("serum", "serum"),
    "P014": ("hair_gel", "gel"),
    "P015": ("deodorant", "deodorant"),
    "P016": ("hair_cream", "cream"),
    "P019": ("honey", "honey"),
    "P020": ("peanut_butter", "spread"),
}


def pack_volume(pack_size: str) -> Fraction:
    """Convert a Pack_Size such as '500 ml', '1 litre', '500 g' or '1 kg' to litres or kilograms.

    Used to make pack trade-up quantities volume-equivalent (D12d).

    Args:
        pack_size: Pack_Size text from Product_Master ("<number> <unit>").

    Returns:
        The exact volume (or mass) in litres (or kilograms).
    """
    qty, unit = pack_size.split()
    return Fraction(qty) / 1000 if unit.lower() in ("ml", "g") else Fraction(qty)


def as_number(x: Fraction | int) -> int | float:
    """Render an exact quantity for JSON: an int when whole, else a float.

    Args:
        x: Exact value.

    Returns:
        int or float.
    """
    x = Fraction(x)
    return int(x) if x.denominator == 1 else float(x)


# --------------------------------------------------------------------------------------
# Data
# --------------------------------------------------------------------------------------
def load() -> dict[str, pd.DataFrame]:
    """Load the workbook with explicit typing (text first, numeric columns converted).

    Returns:
        Dict with keys rm, pm, ph, inv, rp (DataFrames).
    """

    def num(df: pd.DataFrame, cols: list[str]) -> pd.DataFrame:
        """Convert the named columns to int64 in place and return the frame.

        Args:
            df: A sheet read with ``dtype=str``.
            cols: Columns that hold whole numbers.

        Returns:
            The same frame, for chaining.
        """
        for c in cols:
            df[c] = pd.to_numeric(df[c]).astype("int64")
        return df

    rm = num(pd.read_excel(XLSX, "Retailer_Master", dtype=str), ["Estimated_Monthly_Sales_INR"])
    pm = num(
        pd.read_excel(XLSX, "Product_Master", dtype=str), ["MRP_INR", "Distributor_Billing_Price_INR", "MOQ_Units"]
    )
    ph = num(
        pd.read_excel(XLSX, "Purchase_History", dtype=str),
        [
            "Last_Order_Quantity_Units",
            "Previous_Order_Quantity_Units",
            "Average_Monthly_Quantity_Units",
            "Days_Since_Last_Order",
        ],
    )
    inv = num(pd.read_excel(XLSX, "Distributor_Inventory", dtype=str), ["Available_Stock_Units"])
    rp = num(
        pd.read_excel(XLSX, "Retailer_Preferences", dtype=str), ["Purchase_Frequency_Days", "Typical_Order_Value_INR"]
    )
    return {"rm": rm, "pm": pm, "ph": ph, "inv": inv, "rp": rp}


class World:
    """In-memory view of the workbook with the derived features the formulas need.

    Attributes:
        d: Raw frames.
        price: SKU -> billing price.
        brand, category, name: SKU -> attribute.
        stock: (distributor, SKU) -> available units (the snapshot; no confirmed orders yet).
        dist: retailer -> distributor.
        ph: Purchase_History with daily_rate, cover_days, due_ratio, is_due, is_candidate.
        bought: retailer -> set of SKUs ever bought.
    """

    def __init__(self, d: dict[str, pd.DataFrame]) -> None:
        """Index the frames and compute per-row replenishment features.

        Args:
            d: Frames from :func:`load`.
        """
        self.d = d
        pm = d["pm"].set_index("SKU_ID")
        self.price = pm["Distributor_Billing_Price_INR"].to_dict()
        self.mrp = pm["MRP_INR"].to_dict()
        self.brand = pm["Brand"].to_dict()
        self.category = pm["Category"].to_dict()
        self.name = (pm["Product_Name"] + " " + pm["Pack_Size"]).to_dict()
        self.product = pm["Product_Name"].to_dict()
        self.pack = pm["Pack_Size"].to_dict()
        self.volume = {s: pack_volume(p) for s, p in self.pack.items()}
        self.unit = pm["Selling_Unit"].to_dict()
        self.stock = d["inv"].set_index(["Distributor_ID", "SKU_ID"])["Available_Stock_Units"].to_dict()
        self.dist = d["rm"].set_index("Retailer_ID")["Distributor_ID"].to_dict()
        self.segment = d["rm"].set_index("Retailer_ID")["Retailer_Segment"].to_dict()
        self.outlet = d["rm"].set_index("Retailer_ID")["Outlet_Type"].to_dict()
        rp = d["rp"].set_index("Retailer_ID")
        self.tov = rp["Typical_Order_Value_INR"].to_dict()
        self.window = rp["Preferred_Calling_Window"].to_dict()
        self.dnc = set(rp.index[rp["Do_Not_Call_Flag"] == "Yes"])
        self.label = rp["Cross_Sell_Opportunity"].to_dict()
        self.pref_brands = {r: {b.strip() for b in s.split(",")} for r, s in rp["Preferred_Brands"].items()}
        ph = d["ph"].copy()
        dd, a, last = ph["Days_Since_Last_Order"], ph["Average_Monthly_Quantity_Units"], ph["Last_Order_Quantity_Units"]
        ph["daily_rate"] = a / 30
        ph["cover_days"] = last / ph["daily_rate"]
        ph["due_ratio"] = dd * a / (30 * last)
        ph["is_due"] = dd * a >= 30 * last
        ph["is_candidate"] = 10 * dd * a >= 240 * last
        ph["stock"] = [self.stock[(self.dist[r], s)] for r, s in zip(ph["Retailer_ID"], ph["SKU_ID"], strict=True)]
        self.ph = ph
        self.bought = ph.groupby("Retailer_ID")["SKU_ID"].apply(set).to_dict()
        self.penetration = (ph.groupby("SKU_ID")["Retailer_ID"].nunique() / d["rm"].shape[0]).to_dict()
        # Basket value B = sum over the retailer's bought SKUs of Last x billing price (D19).
        ph_value = ph["Last_Order_Quantity_Units"] * ph["SKU_ID"].map(self.price)
        self.basket_value = ph_value.groupby(ph["Retailer_ID"]).sum().astype(int).to_dict()

    def rows(self, rid: str) -> pd.DataFrame:
        """Return the retailer's 10 Purchase_History rows with features.

        Args:
            rid: Retailer ID.

        Returns:
            DataFrame indexed by SKU_ID.
        """
        return self.ph[self.ph["Retailer_ID"] == rid].set_index("SKU_ID")

    def segment_median_last(self, sku: str, segment: str) -> int:
        """Median last-order quantity of a SKU among retailers in a segment (I5 / white-space qty).

        Args:
            sku: SKU ID.
            segment: Retailer segment.

        Returns:
            The median, rounded half up to an integer (at least 1).
        """
        return max(1, math.floor(self.segment_median_exact(sku, segment) + Fraction(1, 2)))

    def segment_median_exact(self, sku: str, segment: str) -> Fraction:
        """Exact median last-order quantity of a SKU among retailers in a segment.

        Decision: exact (a Fraction) rather than pandas' float median, because even-count
        medians are halves (P001 High 58.5 after x3) and I5 compares quantities exactly (D20).

        Args:
            sku: SKU ID.
            segment: Retailer segment; falls back to all retailers below 3 buyers.

        Returns:
            The exact median.
        """
        seg_ids = {r for r, s in self.segment.items() if s == segment}
        vals = self.ph[(self.ph["SKU_ID"] == sku) & (self.ph["Retailer_ID"].isin(seg_ids))]["Last_Order_Quantity_Units"]
        if len(vals) < 3:  # documented fallback to all retailers
            vals = self.ph[self.ph["SKU_ID"] == sku]["Last_Order_Quantity_Units"]
        v = sorted(int(x) for x in vals)
        mid = len(v) // 2
        return Fraction(v[mid]) if len(v) % 2 else Fraction(v[mid - 1] + v[mid], 2)


# --------------------------------------------------------------------------------------
# Formulas (explained with worked examples in docs/design/BUSINESS_LOGIC.md)
# --------------------------------------------------------------------------------------
def suggested_qty(row: pd.Series, available_now: int, stated_on_hand: int | None = None) -> dict[str, Any]:
    """BUSINESS_LOGIC.md section 5: how much to suggest for one retailer x SKU.

    target    = daily_rate x (cover_days + safety_days)
    est_on_hand = stated units if given, else max(0, Last - daily_rate x Days_Since)
    suggested = ceil(target - est_on_hand), clamped to [1, min(ceil(1.5 x max(Last, Prev)), available_now)]
    If available_now == 0 the SKU is not pitched (suggested = 0, invariant I8).

    Args:
        row: Purchase_History row with features.
        available_now: Units available at the mapped distributor.
        stated_on_hand: Units the retailer said they hold (overrides the estimate).

    Returns:
        Dict with target, est_on_hand, raw, cap and suggested.
    """
    last, prev = int(row["Last_Order_Quantity_Units"]), int(row["Previous_Order_Quantity_Units"])
    avg, days = int(row["Average_Monthly_Quantity_Units"]), int(row["Days_Since_Last_Order"])
    # Decision (D20): exact Fractions, not floats. daily_rate x (cover_days + safety) simplifies to
    # Last + safety x Avg / 30; the float version ceils 5 rows one unit too high (R024/P014: 7, exact 6).
    target = Fraction(last) + Fraction(CFG.safety_days * avg, 30)
    est = (
        Fraction(stated_on_hand)
        if stated_on_hand is not None
        else max(Fraction(0), Fraction(last) - Fraction(avg * days, 30))
    )
    raw = math.ceil(target - est)
    cap = min(math.ceil(Fraction(str(CFG.clamp_multiplier)) * max(last, prev)), available_now)
    sugg = 0 if available_now == 0 else max(1, min(raw, cap))
    return {
        "target": round(float(target), 2),
        "est_on_hand": round(float(est), 2),
        "raw": raw,
        "cap": cap,
        "suggested": sugg,
    }


def sanity_limit_qty(w: World, rid: str, sku: str) -> Fraction:
    """Invariant I5: a retailer-stated quantity above this is re-confirmed explicitly.

    max(sanity_min_units, 3 x max(Last, Previous, Avg_Monthly)) for a SKU with history at this
    retailer; otherwise max(sanity_min_units, 3 x the exact segment median last-order quantity).
    Applies to quantities the retailer states (mishearing guard), not to the agent's own
    clamped suggestions (D19).

    Args:
        w: World.
        rid: Retailer ID.
        sku: SKU ID.

    Returns:
        The exact threshold (a quantity strictly above it triggers re-confirmation).
    """
    r = w.rows(rid)
    if sku in r.index:
        x = r.loc[sku]
        base = Fraction(
            CFG.sanity_multiplier
            * int(
                max(
                    x["Last_Order_Quantity_Units"],
                    x["Previous_Order_Quantity_Units"],
                    x["Average_Monthly_Quantity_Units"],
                )
            )
        )
    else:
        base = CFG.sanity_multiplier * w.segment_median_exact(sku, w.segment[rid])
    # Decision (D19): a floor of sanity_min_units, because one-unit histories give a limit of 3
    # and would re-confirm almost any normal order (R022/P017, R077), costing naturalness.
    return max(Fraction(CFG.sanity_min_units), base)


def order_total_limit_inr(w: World, rid: str) -> int:
    """Invariant I5 (order total) and the post-confirmation review flag threshold (D19).

    3 x max(Typical_Order_Value_INR, B), where B = sum over the retailer's bought SKUs of
    Last x billing price.
    Decision: max(TOV, B) over TOV alone, because TOV is ~0.42 B here (per-SKU visits), so 3 x TOV fired on the
    agent's own top-3 suggestions for 8 retailers and on "same as last time" for 30.

    Args:
        w: World.
        rid: Retailer ID.

    Returns:
        The order value (Rs) above which the total is re-confirmed and flagged for review.
    """
    return CFG.sanity_multiplier * max(int(w.tov[rid]), int(w.basket_value[rid]))


def replenishment_candidates(w: World, rid: str) -> list[dict[str, Any]]:
    """BUSINESS_LOGIC.md section 4 (repeat list): purchased SKUs with due_ratio >= 0.8 and stock > 0, ranked.

    Rank key: due_ratio x line value, where line value = suggested qty x billing price.

    Args:
        w: World.
        rid: Retailer ID.

    Returns:
        Ranked list of candidate dicts with reason codes.
    """
    out = []
    for sku, x in w.rows(rid).iterrows():
        if not x["is_candidate"] or x["stock"] <= 0:
            continue
        q = suggested_qty(x, int(x["stock"]))
        value = q["suggested"] * w.price[sku]
        out.append(
            {
                "sku": sku,
                "name": w.name[sku],
                "due_ratio": round(float(x["due_ratio"]), 3),
                "is_due": bool(x["is_due"]),
                "stock": int(x["stock"]),
                "last": int(x["Last_Order_Quantity_Units"]),
                "days_since": int(x["Days_Since_Last_Order"]),
                "cover_days": round(float(x["cover_days"]), 1),
                **q,
                "line_value_inr": int(value),
                "rank_key": round(float(x["due_ratio"]) * value, 1),
                "reason": "DUE_REPLENISH" if x["is_due"] else "NEARLY_DUE_REPLENISH",
            }
        )
    return sorted(out, key=lambda c: (-c["rank_key"], c["sku"]))


def oos_alternatives(w: World, rid: str, sku: str) -> list[dict[str, Any]]:
    """BUSINESS_LOGIC.md section 4: in-stock alternatives for an OOS SKU at the retailer's distributor, in order.

    Only SKUs in the same substitute group qualify (D12e). Tiers: (1) same product, other pack;
    (2) same brand, other product in the group; (3) other Marico brand in the group (Parachute
    <-> Nihar coconut oil). Within a tier: same sub-line first, then same pack size, then bought
    before, then larger stock. An empty list means "no close alternative" (back-in-stock callback).
    Decision: similarity before stock, because stock-first offered Parachute 1 L before Advansed Jasmine 200 ml
    for an Aloe Vera 200 ml request; similarity is what the retailer wants.

    Args:
        w: World.
        rid: Retailer ID.
        sku: The requested (OOS) SKU.

    Returns:
        Ordered list of alternatives with their tier and ranking signals.
    """
    dist = w.dist[rid]
    group, subline = SUBSTITUTES[sku]
    out = []
    for other in w.price:
        if other == sku or w.stock[(dist, other)] <= 0 or SUBSTITUTES[other][0] != group:
            continue
        if w.product[other] == w.product[sku]:
            tier = 1
        elif w.brand[other] == w.brand[sku]:
            tier = 2
        else:
            tier = 3
        out.append(
            {
                "sku": other,
                "name": w.name[other],
                "tier": tier,
                "stock": w.stock[(dist, other)],
                "bought_before": other in w.bought[rid],
                "same_subline": SUBSTITUTES[other][1] == subline,
                "same_pack_size": w.pack[other] == w.pack[sku],
            }
        )
    return sorted(
        out,
        key=lambda a: (
            a["tier"],
            not a["same_subline"],
            not a["same_pack_size"],
            not a["bought_before"],
            -a["stock"],
            a["sku"],
        ),
    )


def peer_white_space(w: World, rid: str) -> list[dict[str, Any]]:
    """BUSINESS_LOGIC.md section 7, tier 4: SKUs clearly more adopted among similar outlets (TIFU-KNN style).

    Peers: retailers sharing the outlet type OR the segment; similarity: Jaccard on bought
    SKU sets; top-k neighbours; a never-bought SKU qualifies when neighbour adoption is
    >= peer_min_adoption and exceeds its base penetration by peer_min_lift_over_base.

    Args:
        w: World.
        rid: Retailer ID.

    Returns:
        Qualifying SKUs with adoption figures (often empty on this synthetic data).
    """
    me = w.bought[rid]
    pool = [r for r in w.bought if r != rid and (w.outlet[r] == w.outlet[rid] or w.segment[r] == w.segment[rid])]
    sims = sorted(((len(me & w.bought[r]) / len(me | w.bought[r]), r) for r in pool), reverse=True)[: CFG.knn_k]
    out = []
    for sku in w.price:
        if sku in me:
            continue
        adoption = sum(sku in w.bought[r] for _, r in sims) / max(1, len(sims))
        if adoption >= CFG.peer_min_adoption and adoption >= w.penetration[sku] + CFG.peer_min_lift_over_base:
            out.append(
                {
                    "sku": sku,
                    "adoption_among_peers": round(adoption, 2),
                    "base_penetration": round(w.penetration[sku], 2),
                }
            )
    return out


def label_premise(w: World, rid: str) -> tuple[bool, str]:
    """Check whether the sheet's Cross_Sell_Opportunity label's own premise holds.

    Args:
        w: World.
        rid: Retailer ID.

    Returns:
        (premise_holds, explanation).
    """
    lab, b = w.label[rid], w.bought[rid]
    if lab == "Saffola Gold replenishment":
        return bool(b & {"P006", "P007"}), "buys Saffola Gold" if b & {
            "P006",
            "P007",
        } else "never bought Saffola Gold (conflict)"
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


def cross_sell_candidates(
    w: World,
    rid: str,
    todays_brands: set[str],
    todays_categories: set[str],
    exclude: frozenset[str] | set[str] = frozenset(),
) -> list[dict[str, Any]]:
    """BUSINESS_LOGIC.md section 7: explore-item candidates with reason codes, ranked by reason tier, then value.

    Args:
        w: World.
        rid: Retailer ID.
        todays_brands: Brands already in today's cart (excluded for history-backed offers).
        todays_categories: Categories already in today's cart.
        exclude: SKUs already in the cart or already offered in this call (an OOS alternative,
            a replenishment suggestion, a declined offer); never re-pitched (CS09, CS14).

    Returns:
        Ranked candidates (each SKU once, with its strongest reason).
    """
    dist, rows, b = w.dist[rid], w.rows(rid), w.bought[rid]
    cands: dict[str, dict[str, Any]] = {}

    def add(sku: str, reason: str, qty: int, note: str) -> None:
        """Insert or upgrade a candidate when in stock and not excluded (keeps the strongest tier).

        Args:
            sku: Candidate SKU.
            reason: Reason code from ``REASON_TIERS``.
            qty: Suggested quantity (capped to the available stock, at least 1).
            note: Plain-language reason shown in the worked examples.
        """
        stock = w.stock[(dist, sku)]
        if stock <= 0 or sku in exclude:
            return
        qty = max(1, min(qty, stock))
        if sku not in cands or TIER[reason] < cands[sku]["tier"]:
            cands[sku] = {
                "sku": sku,
                "name": w.name[sku],
                "reason": reason,
                "tier": TIER[reason],
                "qty": qty,
                "stock": stock,
                "value_inr": qty * w.price[sku],
                "note": note,
                "margin_per_unit_inr": w.mrp[sku] - w.price[sku],
            }

    history_due: set[str] = set()
    for sku, x in rows.iterrows():  # 1. history-backed, due, other brand/category than today's order
        if x["is_due"] and w.brand[sku] not in todays_brands and w.category[sku] not in todays_categories:
            history_due.add(sku)
            add(
                sku,
                "HISTORY_DUE_OTHER_CATEGORY",
                suggested_qty(x, w.stock[(dist, sku)])["suggested"],
                f"last {int(x['Last_Order_Quantity_Units'])}, {int(x['Days_Since_Last_Order'])} days ago, "
                f"due {x['due_ratio']:.2f}",
            )
    for small, big in TRADE_UPS.items():  # 2. pack trade-up within a bought product
        # Decision (D12b): only when the smaller pack is itself coming due (due_ratio >= 0.8), because a
        # bigger pack is a natural upsell at reorder time, not while the shelf is still full.
        # Decision (D12d): one offer per product line, sized by volume over a segment median, because the
        # median gave R064 9 x 5 L (45 L) for a habit of 9 x 1 L.
        if small in b and big not in b and bool(rows.loc[small, "is_candidate"]) and small not in history_due:
            last_small = int(rows.loc[small, "Last_Order_Quantity_Units"])
            qty = max(1, math.floor(last_small * w.volume[small] / w.volume[big] + Fraction(1, 2)))
            add(
                big,
                "PACK_TRADE_UP",
                qty,
                f"buys {w.name[small]} (last {last_small}); {qty} x {w.name[big]} is about the same volume",
            )
    for brand in w.pref_brands[rid] - {w.brand[s] for s in b}:  # 3. preferred brand never bought
        best = max((s for s in w.price if w.brand[s] == brand), key=lambda s: (w.penetration[s], s))
        add(
            best,
            "PREFERRED_BRAND_NEVER_BOUGHT",
            w.segment_median_last(best, w.segment[rid]),
            f"prefers {brand}, never ordered it",
        )
    for p in peer_white_space(w, rid):  # 4. peer white-space
        add(
            p["sku"],
            "PEER_WHITE_SPACE",
            w.segment_median_last(p["sku"], w.segment[rid]),
            f"{p['adoption_among_peers']:.0%} of similar outlets vs {p['base_penetration']:.0%} overall",
        )
    ok, why = label_premise(w, rid)  # 5. the sheet label, only if its premise holds
    if ok and w.label[rid] == "Saffola Oats cross-sell":
        add("P009", "LABEL_PREMISE_HOLDS", w.segment_median_last("P009", w.segment[rid]), why)
    # Decision (D12c): rank by reason tier first, then by value inside the tier (see REASON_TIERS).
    return sorted(cands.values(), key=lambda c: (c["tier"], -c["value_inr"], c["sku"]))


def priority(
    w: World, rid: str, todays_window: str, days_since_last_call: int | None = None, relationship: float = 0.0
) -> dict[str, Any]:
    """BUSINESS_LOGIC.md section 3: priority score (0-100) with its components and 'why now' reasons.

    urgency = 0.5 x min(mean due_ratio of top-3 due SKUs, 2)/2 + 0.5 x share of SKUs due
    value   = 0.5 x percentile(TOV among callable retailers) + 0.5 x percentile within segment
    opportunity = min(best cross-sell value / typical order value, 1)
    recency = min(days since last completed call / 14, 1) (never called = 1)
    penalty = 20 x share of due SKUs that are OOS at the mapped distributor

    Args:
        w: World.
        rid: Retailer ID.
        todays_window: The calling window being planned (e.g. "17:00-19:00").
        days_since_last_call: Days since the last completed call (None = never called).
        relationship: 1.0 when a due callback or complaint follow-up exists, else 0.

    Returns:
        Dict with score, components and reasons.
    """
    rows = w.rows(rid)
    due = rows[rows["is_due"]]
    top3 = due["due_ratio"].sort_values(ascending=False).head(3)
    urgency = 0.5 * min(float(top3.mean()) if len(top3) else 0.0, 2.0) / 2 + 0.5 * len(due) / len(rows)
    callable_ids = [r for r in w.tov if r not in w.dnc]
    tov = pd.Series({r: w.tov[r] for r in callable_ids})
    seg_ids = [r for r in callable_ids if w.segment[r] == w.segment[rid]]
    value = 0.5 * float(tov.rank(pct=True)[rid]) + 0.5 * float(tov[seg_ids].rank(pct=True)[rid])
    cs = cross_sell_candidates(w, rid, set(), set())
    # Decision: opportunity = best in-stock cross-sell value / typical order (capped at 1), over the candidate
    # count, which saturates for ~95% of retailers (most have 5-8 candidates); one offer per call, so the best counts.
    opportunity = min(cs[0]["value_inr"] / w.tov[rid], 1.0) if cs else 0.0
    recency = 1.0 if days_since_last_call is None else min(days_since_last_call / CFG.recency_norm_days, 1.0)
    oos_share = float((due["stock"] == 0).mean()) if len(due) else 0.0
    score = (
        CFG.w_urgency * urgency
        + CFG.w_value * value
        + CFG.w_opportunity * opportunity
        + CFG.w_relationship * relationship
        + CFG.w_recency * recency
        - CFG.stock_block_penalty * oos_share
    )
    reasons = [f"{len(due)} of 10 SKUs due; top: " + ", ".join(f"{w.name[s]} ({r:.2f})" for s, r in top3.items())]
    if oos_share:
        reasons.append(f"{int((due['stock'] == 0).sum())} due SKU(s) out of stock at {w.dist[rid]} (penalty)")
    reasons.append(f"typical order Rs {w.tov[rid]:,} ({w.segment[rid]} segment)")
    if cs:
        reasons.append(f"{len(cs)} in-stock cross-sell candidate(s)")
    return {
        "retailer": rid,
        "window": todays_window,
        "score": round(score, 2),
        "components": {
            "urgency": round(urgency, 3),
            "value": round(value, 3),
            "opportunity": round(opportunity, 3),
            "relationship": relationship,
            "recency": recency,
            "oos_penalty_share": round(oos_share, 3),
        },
        "reasons": reasons,
    }


def in_window(window: str, clock: time) -> bool:
    """True when a demo-clock time falls inside an 'HH:MM-HH:MM' window (end exclusive).

    Args:
        window: Window text with an ASCII hyphen.
        clock: Demo-clock time.

    Returns:
        Whether the clock is inside the window.
    """
    start, end = (datetime.strptime(t, "%H:%M").time() for t in window.split("-"))
    return start <= clock < end


def plan_window(w: World, window: str) -> dict[str, Any]:
    """BUSINESS_LOGIC.md section 3: the ordered call plan for one calling window on the as-of date.

    Hard filters: not DNC; preferred window matches; at least one due SKU in stock.

    Args:
        w: World.
        window: e.g. "17:00-19:00".

    Returns:
        Dict with the ranked plan and the suppressed (DNC) retailers.
    """
    members = [r for r, win in w.window.items() if win == window]
    suppressed = [{"retailer": r, "reason": "DO_NOT_CALL"} for r in sorted(members) if r in w.dnc]
    ranked = []
    for r in members:
        if r in w.dnc:
            continue
        rows = w.rows(r)
        if not ((rows["is_due"]) & (rows["stock"] > 0)).any():
            suppressed.append({"retailer": r, "reason": "NO_DUE_SKU_IN_STOCK"})
            continue
        ranked.append(priority(w, r, window))
    ranked.sort(key=lambda p: (-p["score"], p["retailer"]))
    return {
        "window": window,
        "as_of": AS_OF_DATE.isoformat(),
        "eligible": len(ranked),
        "plan": ranked,
        "suppressed": suppressed,
    }


# --------------------------------------------------------------------------------------
# Worked examples
# --------------------------------------------------------------------------------------
def worked_examples(w: World) -> dict[str, Any]:
    """Compute the worked examples used in docs/design/BUSINESS_LOGIC.md and the golden fixture.

    Args:
        w: World.

    Returns:
        JSON-serialisable dict.
    """
    ex: dict[str, Any] = {"as_of": AS_OF_DATE.isoformat(), "config": CFG.__dict__}
    ex["planner"] = {win: plan_window(w, win) for win in ["10:00-12:00", "12:00-14:00", "15:00-17:00", "17:00-19:00"]}
    for win in ex["planner"].values():  # keep the golden file compact: top 5 per window
        win["plan"] = win["plan"][:5]
    ex["retailers"] = {}
    for rid, todays in {
        "R059": ({"Parachute"}, {"Coconut oil"}),
        "R064": ({"Parachute"}, {"Coconut oil"}),
        "R023": ({"Parachute"}, {"Coconut oil"}),
        "R043": (set(), set()),
    }.items():
        ex["retailers"][rid] = {
            "replenishment": replenishment_candidates(w, rid)[:5],
            "cross_sell_given_todays_order": {
                "todays_brands": sorted(todays[0]),
                "candidates": cross_sell_candidates(w, rid, *todays)[:4],
            },
            "label": w.label[rid],
            "label_premise": label_premise(w, rid),
        }
    # After S2 the Parachute 1 L alternative has been offered, so it is never re-pitched as a cross-sell.
    ex["retailers"]["R059"]["cross_sell_after_S2_P003_offered"] = cross_sell_candidates(
        w, "R059", {"Parachute"}, {"Coconut oil"}, exclude={"P003"}
    )[:4]
    ex["oos_alternatives"] = {
        "R059_P001": oos_alternatives(w, "R059", "P001"),
        "R064_P002": oos_alternatives(w, "R064", "P002"),
        "R043_P006": oos_alternatives(w, "R043", "P006"),
        "R019_P009": oos_alternatives(w, "R019", "P009"),  # clean tier-1, bought before (S2 alternative fixture)
        "R016_P005": oos_alternatives(w, "R016", "P005"),  # same sub-line + pack first (Advansed Jasmine 200 ml)
        "R041_P015_no_close_alternative": oos_alternatives(w, "R041", "P015"),  # deodorant: back-in-stock callback
    }
    ex["sanity_limits"] = {
        k: as_number(v)
        for k, v in {
            "R059_P001": sanity_limit_qty(w, "R059", "P001"),
            "R059_P002": sanity_limit_qty(w, "R059", "P002"),
            "R059_P006_no_history": sanity_limit_qty(w, "R059", "P006"),
            "R023_P001": sanity_limit_qty(w, "R023", "P001"),
            "R022_P017_floor": sanity_limit_qty(w, "R022", "P017"),
            "R081_P002": sanity_limit_qty(w, "R081", "P002"),
        }.items()
    }
    ex["order_total_limits"] = {}
    for rid in ["R059", "R022", "R064"]:  # R022: the agent's own first suggestion exceeded the old 3 x TOV
        top3 = replenishment_candidates(w, rid)[:3]
        ex["order_total_limits"][rid] = {
            "typical_order_value_inr": int(w.tov[rid]),
            "basket_value_inr": int(w.basket_value[rid]),
            "old_limit_3x_tov_inr": CFG.sanity_multiplier * int(w.tov[rid]),
            "limit_inr": order_total_limit_inr(w, rid),
            "agent_top3_suggestions_inr": int(sum(c["line_value_inr"] for c in top3)),
        }
    r059 = w.rows("R059")
    ex["suggested_qty_detail"] = {
        "R059_P008": suggested_qty(r059.loc["P008"], w.stock[("D006", "P008")]),
        "R059_P002": suggested_qty(r059.loc["P002"], w.stock[("D006", "P002")]),
        "R059_P002_retailer_says_4_on_shelf": suggested_qty(r059.loc["P002"], w.stock[("D006", "P002")], 4),
        "R064_P006": suggested_qty(w.rows("R064").loc["P006"], w.stock[("D007", "P006")]),
        "R024_P014_exact_ceil": suggested_qty(
            w.rows("R024").loc["P014"], w.stock[(w.dist["R024"], "P014")]
        ),  # float gives 7
        "R081_P002_stock_clamp": suggested_qty(
            w.rows("R081").loc["P002"], w.stock[(w.dist["R081"], "P002")]
        ),  # CS13 fixture
    }
    r013 = w.rows("R013")  # the float due trap: P017 has due_ratio exactly 1 (float 0.9999999999999999)
    ex["due_flags"] = {
        "R013": {
            s: {
                "is_due": bool(x["is_due"]),
                "exact_due_ratio": str(
                    Fraction(
                        int(x["Days_Since_Last_Order"]) * int(x["Average_Monthly_Quantity_Units"]),
                        30 * int(x["Last_Order_Quantity_Units"]),
                    )
                ),
                "stock": int(x["stock"]),
            }
            for s, x in r013.iterrows()
        }
    }
    return ex


def main() -> None:
    """Print the worked examples; with --write also save the golden fixture."""
    ap = argparse.ArgumentParser(description="business-logic reference examples")
    ap.add_argument("--write", action="store_true", help=f"write {GOLDEN.relative_to(ROOT)}")
    args = ap.parse_args()
    ex = worked_examples(World(load()))
    print(json.dumps(ex, indent=1, ensure_ascii=False, default=str))
    if args.write:
        GOLDEN.parent.mkdir(parents=True, exist_ok=True)
        GOLDEN.write_text(json.dumps(ex, indent=2, ensure_ascii=False, default=str), encoding="utf-8")
        print(f"wrote {GOLDEN}")


if __name__ == "__main__":
    main()
