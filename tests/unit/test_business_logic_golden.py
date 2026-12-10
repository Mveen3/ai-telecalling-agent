"""The domain engine reproduces the golden business-logic fixture exactly.

``tests/fixtures/golden_business_logic.json`` is written by the independent reference implementation
``scripts/business_logic_reference.py``; docs/design/BUSINESS_LOGIC.md quotes its numbers. Matching it keeps the
documentation, the reference and the production code from drifting apart.
REQ: DL-C, FR-05, FR-06, FR-08, FC-06, FC-07, I5, E02.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from telecaller.config import Settings
from telecaller.data.repository import SQLiteRepository
from telecaller.domain import features as F
from telecaller.domain import planner, recommender

GOLDEN = json.loads((Path(__file__).resolve().parents[1] / "fixtures" / "golden_business_logic.json").read_text())


def test_DLC_planner_matches_golden_fixture(repo: SQLiteRepository, settings: Settings) -> None:
    """Top-5 plan, scores, components, eligible counts and DNC suppression per window. REQ: FR-01, E02."""
    for window, expected in GOLDEN["planner"].items():
        got = planner.plan_window(repo, window, settings.business)
        assert got["eligible"] == expected["eligible"], window
        assert [p["retailer"] for p in got["plan"][:5]] == [p["retailer"] for p in expected["plan"]], window
        for g, e in zip(got["plan"][:5], expected["plan"], strict=True):
            assert g["score"] == pytest.approx(e["score"], abs=0.01)
            assert g["components"] == pytest.approx(e["components"], abs=0.001)
        dnc = [x["retailer"] for x in got["suppressed"] if x["reason"] == "DO_NOT_CALL"]
        assert dnc == [x["retailer"] for x in expected["suppressed"] if x["reason"] == "DO_NOT_CALL"]


@pytest.mark.parametrize("rid", ["R059", "R064", "R023", "R043"])
def test_DLC_replenishment_matches_golden_fixture(repo: SQLiteRepository, settings: Settings, rid: str) -> None:
    """Repeat list order, suggestions and values. REQ: FR-05, CS01."""
    got = recommender.replenishment_candidates(repo, rid, settings.business)[:5]
    keys = ("sku", "due_ratio", "suggested", "cap", "raw", "line_value_inr", "stock")
    assert [{k: c[k] for k in keys} for c in got] == \
           [{k: c[k] for k in keys} for c in GOLDEN["retailers"][rid]["replenishment"]]


@pytest.mark.parametrize("rid", ["R059", "R064", "R023", "R043"])
def test_DLC_cross_sell_tier_order_matches_golden_fixture(repo: SQLiteRepository, settings: Settings, rid: str) -> None:
    """Cross-sell candidates given today's order: tier first, then value (D12c). REQ: FR-08, CS14."""
    g = GOLDEN["retailers"][rid]["cross_sell_given_todays_order"]
    cats = {"Coconut oil"} if g["todays_brands"] else set()
    got = recommender.cross_sell_candidates(repo, rid, settings.business, set(g["todays_brands"]), cats)[:4]
    keys = ("sku", "reason", "qty", "value_inr")
    assert [{k: c[k] for k in keys} for c in got] == [{k: c[k] for k in keys} for c in g["candidates"]]


def test_CS14_cross_sell_tier_order_R064_P006(repo: SQLiteRepository, settings: Settings) -> None:
    """CS14: with a Parachute order, R064's offer is its history-backed, due Saffola Gold 1 L x 13."""
    top = recommender.cross_sell_candidates(repo, "R064", settings.business, {"Parachute"}, {"Coconut oil"})[0]
    assert (top["sku"], top["reason"], top["qty"], top["value_inr"]) == ("P006", "HISTORY_DUE_OTHER_CATEGORY", 13, 2184)


def test_FR08_cross_sell_never_repitches_an_offered_sku(repo: SQLiteRepository, settings: Settings) -> None:
    """An SKU already offered (e.g. the S2 alternative) is excluded. REQ: CS09, CS14."""
    got = recommender.cross_sell_candidates(repo, "R059", settings.business, {"Parachute"}, {"Coconut oil"},
                                            exclude={"P003", "P013"})
    assert all(c["sku"] not in {"P003", "P013"} for c in got)


@pytest.mark.parametrize("key", list(GOLDEN["oos_alternatives"]))
def test_CS03_oos_alternatives_substitute_groups(repo: SQLiteRepository, key: str) -> None:
    """Alternatives stay in the substitute group, in the documented order (D12e). REQ: S2, CS03, I8."""
    rid, sku = key.split("_")[:2]
    got = recommender.oos_alternatives(repo, rid, sku)
    exp = GOLDEN["oos_alternatives"][key]
    assert [(a["sku"], a["tier"], a["stock"], a["bought_before"]) for a in got] == \
           [(a["sku"], a["tier"], a["stock"], a["bought_before"]) for a in exp]


def test_I5_limits_match_golden_fixture(repo: SQLiteRepository, settings: Settings) -> None:
    """Line limits (with the floor) and order-total limits (D19). REQ: I5."""
    s = settings.business
    lim = GOLDEN["sanity_limits"]
    for key, val in lim.items():
        rid, sku = key.split("_")[:2]
        assert float(F.sanity_limit(repo, rid, sku, s)) == val, key
    for rid, d in GOLDEN["order_total_limits"].items():
        assert F.basket_value(repo, rid) == d["basket_value_inr"]
        assert F.order_total_limit(repo, rid, s) == d["limit_inr"]


@pytest.mark.parametrize("key", list(GOLDEN["suggested_qty_detail"]))
def test_D20_suggested_qty_exact_arithmetic(repo: SQLiteRepository, settings: Settings, key: str) -> None:
    """Every documented suggestion, incl. R024/P014 = 6 (float would give 7) and R081's stock clamp. REQ: D20."""
    parts = key.split("_")
    rid, sku = parts[0], parts[1]
    stated = 4 if "says_4" in key else None
    st = next(x for x in F.sku_states(repo, rid) if x.sku_id == sku)
    got = F.suggested_qty(st, settings.business, stated_on_hand=stated).as_dict()
    assert got == GOLDEN["suggested_qty_detail"][key]


def test_D20_due_ratio_exactly_one_is_due_R013_P017(repo: SQLiteRepository, settings: Settings) -> None:
    """The float due trap: P017's due ratio is exactly 1, so it is due (golden due_flags)."""
    due = {st.sku_id for st in F.sku_states(repo, "R013") if st.is_due(settings.business)}
    assert due == {s for s, v in GOLDEN["due_flags"]["R013"].items() if v["is_due"]}
    assert "P017" in due
