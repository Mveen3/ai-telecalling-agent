"""Per retailer x SKU replenishment features in exact arithmetic (docs/BUSINESS_LOGIC.md sections 2, 5, 6).

Decision (D20): every quantity formula uses integers or ``fractions.Fraction``. The median due ratio in this
data is 1.0045, so many SKUs sit on the boundary; floats misclassify R013/P017 (due ratio exactly 1) and
ceil 5 suggestions one unit too high (R024/P014: exact 6, float 7). Fractions make the rules auditable:
``Days x Avg >= 30 x Last`` is literally what the code checks.
REQ: FR-05, FC-06, I5, DL-C.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from fractions import Fraction

from telecaller.config import BusinessSettings
from telecaller.data.repository import SQLiteRepository
from telecaller.data.schemas import PurchaseRecord


def frac(x: float | int | str) -> Fraction:
    """Convert a config number to an exact Fraction via its decimal text (0.8 -> 4/5, never 0.8000000004).

    Args:
        x: A number from settings.

    Returns:
        The exact fraction.
    """
    return Fraction(str(x))


@dataclass(frozen=True)
class SkuState:
    """One retailer's history for one SKU plus the stock the agent may sell now.

    Attributes:
        record: The Purchase_History row.
        stock: ``available_now`` at the retailer's mapped distributor (I2b).
    """

    record: PurchaseRecord
    stock: int

    @property
    def sku_id(self) -> str:
        """SKU ID."""
        return self.record.sku_id

    @property
    def daily_rate(self) -> Fraction:
        """Average units per day: Avg / 30."""
        return Fraction(self.record.avg_monthly_qty, 30)

    @property
    def cover_days(self) -> Fraction:
        """Days the last order lasts at the usual rate: Last / daily_rate."""
        return Fraction(30 * self.record.last_qty, self.record.avg_monthly_qty)

    @property
    def due_ratio(self) -> Fraction:
        """Days since the last order / cover days; 1 means the last order should just have run out."""
        r = self.record
        return Fraction(r.days_since_last_order * r.avg_monthly_qty, 30 * r.last_qty)

    def is_due(self, s: BusinessSettings) -> bool:
        """Due test (integer-exact): due_ratio >= due_threshold.

        Args:
            s: Business settings.

        Returns:
            Whether the SKU is due.
        """
        return self.due_ratio >= frac(s.due_threshold)

    def is_candidate(self, s: BusinessSettings) -> bool:
        """Repeat-list test: due_ratio >= replenish_candidate_threshold (0.8 by default).

        Args:
            s: Business settings.

        Returns:
            Whether the SKU belongs on the repeat list (if in stock).
        """
        return self.due_ratio >= frac(s.replenish_candidate_threshold)


@dataclass(frozen=True)
class Suggestion:
    """How much to suggest, with every intermediate value for the explanation and the tests."""

    target: Fraction
    est_on_hand: Fraction
    raw: int
    cap: int
    suggested: int

    def as_dict(self) -> dict[str, float | int]:
        """Render for JSON (target and estimate to 2 decimals, as in the golden fixture).

        Returns:
            Dict with target, est_on_hand, raw, cap, suggested.
        """
        return {"target": round(float(self.target), 2), "est_on_hand": round(float(self.est_on_hand), 2),
                "raw": self.raw, "cap": self.cap, "suggested": self.suggested}


def suggested_qty(state: SkuState, s: BusinessSettings, available: int | None = None,
                  stated_on_hand: int | None = None) -> Suggestion:
    """How much to suggest for one SKU (BUSINESS_LOGIC.md section 5).

    target = daily_rate x (cover_days + safety_days) = Last + safety_days x Avg / 30;
    est_on_hand = stated units if the retailer said, else max(0, Last - daily_rate x Days);
    suggested = clamp(ceil(target - est_on_hand), 1, min(ceil(clamp_multiplier x max(Last, Prev)), available)).
    When nothing is available the suggestion is 0 and the SKU is not pitched (I8).

    Args:
        state: The SKU's history and stock.
        s: Business settings.
        available: Override for available units (defaults to ``state.stock``).
        stated_on_hand: Units the retailer says are on the shelf (FR-04, E51).

    Returns:
        The suggestion with its intermediate values.
    """
    r = state.record
    available = state.stock if available is None else available
    target = Fraction(r.last_qty) + Fraction(s.safety_days * r.avg_monthly_qty, 30)
    if stated_on_hand is not None:
        est = Fraction(stated_on_hand)
    else:
        est = max(Fraction(0), Fraction(r.last_qty) - Fraction(r.avg_monthly_qty * r.days_since_last_order, 30))
    raw = math.ceil(target - est)
    cap = min(math.ceil(frac(s.clamp_multiplier) * max(r.last_qty, r.previous_qty)), available)
    suggested = 0 if available <= 0 else max(1, min(raw, cap))
    return Suggestion(target, est, raw, cap, suggested)


def segment_median_exact(repo: SQLiteRepository, sku_id: str, segment: str) -> Fraction:
    """Exact median last-order quantity of a SKU among retailers of a segment (all retailers if < 3 buyers).

    Args:
        repo: Repository.
        sku_id: SKU ID.
        segment: Retailer segment (Low, Medium, High, Rural / Semi-urban).

    Returns:
        The exact median.
    """
    seg = {r.retailer_id for r in repo.retailers() if r.retailer_segment == segment}
    vals = sorted(h.last_qty for r in repo.retailers() if r.retailer_id in seg
                  for h in repo.history(r.retailer_id) if h.sku_id == sku_id)
    if len(vals) < 3:  # documented fallback
        vals = sorted(h.last_qty for r in repo.retailers() for h in repo.history(r.retailer_id) if h.sku_id == sku_id)
    mid = len(vals) // 2
    return Fraction(vals[mid]) if len(vals) % 2 else Fraction(vals[mid - 1] + vals[mid], 2)


def segment_median_rounded(repo: SQLiteRepository, sku_id: str, segment: str) -> int:
    """Segment median rounded half up (at least 1): the quantity proposed for a never-bought SKU.

    Args:
        repo: Repository.
        sku_id: SKU ID.
        segment: Retailer segment.

    Returns:
        A whole quantity.
    """
    return max(1, math.floor(segment_median_exact(repo, sku_id, segment) + Fraction(1, 2)))


def sanity_limit(repo: SQLiteRepository, retailer_id: str, sku_id: str, s: BusinessSettings) -> Fraction:
    """Invariant I5 line limit for a RETAILER-STATED quantity (decision D19).

    max(sanity_min_units, sanity_multiplier x max(Last, Prev, Avg)) with history at this retailer; otherwise
    max(sanity_min_units, sanity_multiplier x exact segment median Last). A stated quantity strictly above
    the limit is re-confirmed ("pachaas bola ya pandrah?"); the agent's own suggestions are already capped.

    Args:
        repo: Repository.
        retailer_id: Retailer ID.
        sku_id: SKU ID.
        s: Business settings.

    Returns:
        The exact limit.
    """
    rec = next((h for h in repo.history(retailer_id) if h.sku_id == sku_id), None)
    if rec is not None:
        base = Fraction(s.sanity_multiplier * max(rec.last_qty, rec.previous_qty, rec.avg_monthly_qty))
    else:
        base = s.sanity_multiplier * segment_median_exact(repo, sku_id, repo.retailer(retailer_id).retailer_segment)
    return max(Fraction(s.sanity_min_units), base)


def basket_value(repo: SQLiteRepository, retailer_id: str) -> int:
    """B = sum over the retailer's bought SKUs of Last x billing price (decision D19).

    Args:
        repo: Repository.
        retailer_id: Retailer ID.

    Returns:
        Rupees.
    """
    return sum(h.last_qty * repo.product(h.sku_id).billing_price_inr for h in repo.history(retailer_id))


def order_total_limit(repo: SQLiteRepository, retailer_id: str, s: BusinessSettings) -> int:
    """Order-total re-confirmation and review threshold: multiplier x max(TOV, B) (decision D19).

    Args:
        repo: Repository.
        retailer_id: Retailer ID.
        s: Business settings.

    Returns:
        Rupees.
    """
    return s.sanity_multiplier * max(repo.preference(retailer_id).typical_order_value_inr,
                                     basket_value(repo, retailer_id))


def sku_states(repo: SQLiteRepository, retailer_id: str, call_id: str | None = None) -> list[SkuState]:
    """The retailer's 10 SKU states with ``available_now`` at its mapped distributor.

    Args:
        repo: Repository.
        retailer_id: Retailer ID.
        call_id: The live call (its own stock holds are not subtracted).

    Returns:
        States in SKU order.
    """
    dist = repo.retailer(retailer_id).distributor_id
    return [SkuState(h, repo.available_now(dist, h.sku_id, call_id)) for h in repo.history(retailer_id)]
