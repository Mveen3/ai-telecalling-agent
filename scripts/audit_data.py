#!/usr/bin/env python3
"""Reproducible data audit of the Marico synthetic workbook.

Purpose
-------
Re-verifies, with code, every data fact and trap the design relies on (docs/evaluation/DATA_AUDIT.md)
and probes for new ones. Each fact is a named, assertion-style ``Check`` with an expected and
an actual value, so anyone can rerun the audit and see exactly which facts hold.
The narrative report built from this output is ``docs/evaluation/DATA_AUDIT.md``.

Requirement tags: G-3 (work with imperfect, interconnected data), FC-02 (retailer
identification by ID), FC-07 (inventory awareness), FR-05/FR-08 (recommendations and
cross-sell grounded in history), CS01-CS19 fixtures.

Usage
-----
    .venv/bin/python scripts/audit_data.py                       # print the report
    .venv/bin/python scripts/audit_data.py --json outputs/audit/data_audit.json

Exit code 0 when every check passes, 1 otherwise (so CI can gate on data drift).

Design decisions (recorded here per the project rule that decisions live next to the code)
----------------------------------------------------------------------------------------
* Standalone pandas script, NOT the runtime loader: an independent re-derivation is a stronger
  audit than re-using the code under test. Alternative rejected: importing ``telecaller.data``
  (circular trust: the loader would audit itself).
* Every sheet is read with ``dtype=str`` and numeric columns are converted explicitly.
  pandas 3 infers its new string dtype and Excel text-typed dates (``'2026-11-11'``) would
  otherwise be silently mis-typed. Alternative rejected: letting ``read_excel`` infer types.
* The as-of date is the constant 2026-11-20 derived from the data itself, never the system
  clock (``Days_Since_Last_Order`` = 2026-11-20 minus ``Order_Date`` for every row).
* "Due" is compared in integers (``Days * Avg >= 30 * Last``) because the literal float
  formula mis-classifies R013/P017 (0.9999999999999999). Alternative rejected: float
  comparison with an epsilon (an arbitrary tolerance a reader would have to trust).
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict, dataclass, field
from datetime import date, datetime
from itertools import combinations
from pathlib import Path
from typing import Any

import pandas as pd
from openpyxl import load_workbook

# --------------------------------------------------------------------------------------
# Constants
# --------------------------------------------------------------------------------------
#: The data's own as-of date. Business logic must never use the system clock.
AS_OF_DATE = date(2026, 11, 20)
DEFAULT_XLSX = Path(__file__).resolve().parents[1] / "data" / "Marico_Synthetic_Data.xlsx"

#: Column groups that must be numeric after explicit conversion (pandas 3 safety).
NUMERIC_COLUMNS: dict[str, list[str]] = {
    "Retailer_Master": ["Estimated_Monthly_Sales_INR"],
    "Product_Master": ["MRP_INR", "Distributor_Billing_Price_INR", "MOQ_Units"],
    "Purchase_History": [
        "Last_Order_Quantity_Units",
        "Previous_Order_Quantity_Units",
        "Average_Monthly_Quantity_Units",
        "Days_Since_Last_Order",
    ],
    "Distributor_Inventory": ["Available_Stock_Units"],
    "Retailer_Preferences": ["Purchase_Frequency_Days", "Typical_Order_Value_INR"],
}


# --------------------------------------------------------------------------------------
# Check bookkeeping
# --------------------------------------------------------------------------------------
@dataclass
class Check:
    """One audited fact: what we expect, what the data says, and whether they agree.

    Attributes:
        check_id: Stable identifier, e.g. ``"A02.as_of_date"``; referenced by DATA_AUDIT.md.
        description: Plain-language statement of the fact being verified.
        expected: The value the design assumes (from docs/evaluation/DATA_AUDIT.md or the workbook README).
        actual: The value recomputed from the workbook.
        passed: True when ``expected == actual`` (or the custom predicate held).
        note: Optional context, e.g. why a README claim is known to be wrong.
    """

    check_id: str
    description: str
    expected: Any
    actual: Any
    passed: bool
    note: str = ""


@dataclass
class AuditReport:
    """Collects checks and free-form findings for printing and JSON export.

    Attributes:
        checks: Ordered list of assertion-style checks.
        findings: Informational facts (no expected value), e.g. distributions, lists.
    """

    checks: list[Check] = field(default_factory=list)
    findings: dict[str, Any] = field(default_factory=dict)

    def expect(self, check_id: str, description: str, expected: Any, actual: Any, note: str = "") -> None:
        """Record an equality check between an expected and an actual value.

        Args:
            check_id: Stable identifier of the check.
            description: What the check verifies.
            expected: Value the design assumes.
            actual: Value computed from the data.
            note: Optional explanation shown next to the result.
        """
        # Decision: coerce with bool(): comparing against numpy scalars yields numpy.bool_, which json.dumps
        # (default=str) would write as the string "True" instead of a JSON boolean.
        self.checks.append(
            Check(check_id, description, _jsonable(expected), _jsonable(actual), bool(expected == actual), note)
        )

    def predicate(self, check_id: str, description: str, expected: Any, actual: Any, ok: bool, note: str = "") -> None:
        """Record a check whose pass/fail is decided by a caller-supplied predicate.

        Used for range and rounding checks where strict equality is the wrong test
        (e.g. a mean that must round to 0.42).

        Args:
            check_id: Stable identifier of the check.
            description: What the check verifies.
            expected: Human-readable expectation (e.g. ``"0.42 (2 dp)"``).
            actual: Value computed from the data.
            ok: Result of the caller's predicate.
            note: Optional explanation.
        """
        self.checks.append(Check(check_id, description, _jsonable(expected), _jsonable(actual), bool(ok), note))

    def find(self, key: str, value: Any) -> None:
        """Store an informational finding (no pass/fail).

        Args:
            key: Name of the finding.
            value: Any JSON-serialisable value (converted if needed).
        """
        self.findings[key] = _jsonable(value)


def _jsonable(value: Any) -> Any:
    """Convert numpy/pandas scalars and containers into plain JSON-serialisable Python.

    Args:
        value: Any value produced by pandas/numpy computations.

    Returns:
        The same value using only built-in types (int, float, str, list, dict, None).
    """
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        items = [_jsonable(v) for v in value]
        return sorted(items) if isinstance(value, set) else items
    if hasattr(value, "item") and callable(value.item):  # numpy scalar
        try:
            return value.item()
        except (ValueError, TypeError):
            pass
    if isinstance(value, float):
        return round(value, 6)
    return value


# --------------------------------------------------------------------------------------
# Loading
# --------------------------------------------------------------------------------------
def load_workbook_frames(xlsx: Path) -> dict[str, pd.DataFrame]:
    """Load every sheet as strings, then convert the known numeric columns explicitly.

    Args:
        xlsx: Path to ``Marico_Synthetic_Data.xlsx`` (opened read-only; never modified).

    Returns:
        Mapping of sheet name to DataFrame. Numeric columns are ``int64``; dates stay text
        here and are parsed where needed with an explicit ``%Y-%m-%d`` format.
    """
    frames = {name: pd.read_excel(xlsx, sheet_name=name, dtype=str) for name in pd.ExcelFile(xlsx).sheet_names}
    for sheet, cols in NUMERIC_COLUMNS.items():
        for col in cols:
            frames[sheet][col] = pd.to_numeric(frames[sheet][col], errors="raise").astype("int64")
    return frames


def excel_cell_types(xlsx: Path, sheet: str, header: str) -> set[str]:
    """Return the set of openpyxl cell data types used in one column (below the header).

    Args:
        xlsx: Workbook path.
        sheet: Sheet name.
        header: Header text of the column to inspect.

    Returns:
        A set such as ``{"s"}`` (all text) or ``{"d"}`` (all Excel dates).
    """
    ws = load_workbook(xlsx, read_only=True)[sheet]
    rows = ws.iter_rows()
    headers = [c.value for c in next(rows)]
    idx = headers.index(header)
    return {row[idx].data_type for row in rows if row[idx].value is not None}


# --------------------------------------------------------------------------------------
# Derived features (pure functions, reused by several checks)
# --------------------------------------------------------------------------------------
def add_replenishment_features(ph: pd.DataFrame) -> pd.DataFrame:
    """Add daily rate, cover days, due ratio and integer due flags to Purchase_History.

    Formulas (docs/design/BUSINESS_LOGIC.md section 2):
        daily_rate = Avg_Monthly / 30
        cover_days = Last / daily_rate
        due_ratio  = Days_Since / cover_days = Days_Since * Avg_Monthly / (30 * Last)

    Args:
        ph: Purchase_History with numeric quantity columns.

    Returns:
        A copy with ``daily_rate``, ``cover_days``, ``due_ratio``, ``is_due`` (integer
        test ``D*A >= 30*L``), ``is_due_float`` (literal float formula, for the R013/P017
        trap) and ``is_candidate`` (integer test for ``due_ratio >= 0.8``).
    """
    out = ph.copy()
    d, a, last = out["Days_Since_Last_Order"], out["Average_Monthly_Quantity_Units"], out["Last_Order_Quantity_Units"]
    out["daily_rate"] = a / 30
    out["cover_days"] = last / out["daily_rate"]
    out["due_ratio"] = d * a / (30 * last)
    # Decision: integer comparisons define "due" (see module docstring); 0.8 => 10*D*A >= 240*L.
    out["is_due"] = d * a >= 30 * last
    out["is_due_float"] = (d / (last / (a / 30))) >= 1.0
    out["is_candidate"] = 10 * d * a >= 240 * last
    return out


def bought_matrix(ph: pd.DataFrame, skus: list[str], retailers: list[str]) -> pd.DataFrame:
    """Build the 0/1 retailer x SKU "has ever bought" matrix from Purchase_History.

    Args:
        ph: Purchase_History.
        skus: All SKU IDs (columns, in catalogue order).
        retailers: All retailer IDs (rows).

    Returns:
        DataFrame of 0/1 integers indexed by Retailer_ID with one column per SKU.
    """
    m = pd.crosstab(ph["Retailer_ID"], ph["SKU_ID"]).clip(upper=1)
    return m.reindex(index=retailers, columns=skus, fill_value=0).astype(int)


def buys(bm: pd.DataFrame, *skus: str) -> set[str]:
    """Return the retailers that have bought every one of the given SKUs.

    Args:
        bm: Bought matrix from :func:`bought_matrix`.
        *skus: One or more SKU IDs.

    Returns:
        Set of Retailer_IDs.
    """
    mask = pd.Series(True, index=bm.index)
    for s in skus:
        mask &= bm[s] == 1
    return set(bm.index[mask])


# --------------------------------------------------------------------------------------
# Audit sections (each appends checks to the report)
# --------------------------------------------------------------------------------------
def audit_counts(r: AuditReport, f: dict[str, pd.DataFrame]) -> None:
    """A01: real record counts, nulls and key uniqueness versus the README/brief claims.

    The README claims 100 inventory rows and 20 scenarios; the workbook has 200 and 19.
    The design follows the data (the workbook wins on data facts).

    Args:
        r: Report to append to.
        f: Sheet frames.
    """
    r.expect(
        "A01.sheets",
        "Workbook sheet names",
        [
            "README",
            "Retailer_Master",
            "Product_Master",
            "Purchase_History",
            "Distributor_Inventory",
            "Retailer_Preferences",
            "Call_Scenarios",
        ],
        list(f),
    )
    for sheet, n in {
        "Retailer_Master": 100,
        "Product_Master": 20,
        "Purchase_History": 1000,
        "Distributor_Inventory": 200,
        "Retailer_Preferences": 100,
        "Call_Scenarios": 19,
    }.items():
        note = {
            "Distributor_Inventory": "README says 100 (wrong: 10 distributors x 20 SKUs)",
            "Call_Scenarios": "brief and README say 20 (wrong: CS01-CS19)",
        }.get(sheet, "")
        r.expect(f"A01.rows.{sheet}", f"{sheet} row count", n, len(f[sheet]), note)
    nulls = {s: int(df.isna().sum().sum()) for s, df in f.items() if s != "README"}
    r.expect("A01.nulls", "No null cells in data sheets", 0, sum(nulls.values()))
    ph = f["Purchase_History"]
    r.expect(
        "A01.ph_unique_pair",
        "One Purchase_History row per retailer x SKU",
        0,
        int(ph.duplicated(["Retailer_ID", "SKU_ID"]).sum()),
    )
    r.expect(
        "A01.ph_10_per_retailer",
        "Exactly 10 SKUs per retailer",
        {10: 100},
        ph.groupby("Retailer_ID").size().value_counts().to_dict(),
    )
    r.expect(
        "A01.txn_ids",
        "Transaction_ID unique T00001-T01000",
        True,
        ph["Transaction_ID"].is_unique and set(ph["Transaction_ID"]) == {f"T{i:05d}" for i in range(1, 1001)},
    )
    inv = f["Distributor_Inventory"]
    r.expect(
        "A01.inv_grid",
        "Inventory is a full 10 distributors x 20 SKUs grid",
        (10, 20, 0),
        (
            inv["Distributor_ID"].nunique(),
            inv["SKU_ID"].nunique(),
            int(inv.duplicated(["Distributor_ID", "SKU_ID"]).sum()),
        ),
    )
    r.expect(
        "A01.keys_unique",
        "Retailer and SKU keys unique",
        (True, True, True),
        (
            f["Retailer_Master"]["Retailer_ID"].is_unique,
            f["Product_Master"]["SKU_ID"].is_unique,
            f["Retailer_Preferences"]["Retailer_ID"].is_unique,
        ),
    )
    pm = f["Product_Master"]
    r.expect(
        "A01.catalogue",
        "20 SKUs, 5 brands, 4 categories",
        (20, 5, 4),
        (pm["SKU_ID"].nunique(), pm["Brand"].nunique(), pm["Category"].nunique()),
    )
    rm = f["Retailer_Master"]
    contact_ok = all(
        c == f"TEST-{rid[1:].zfill(4)}" for rid, c in zip(rm["Retailer_ID"], rm["Synthetic_Contact_ID"], strict=True)
    )
    r.expect("A01.contact_ids", "Synthetic_Contact_ID is TEST-<4-digit id> for every retailer", True, contact_ok)


def audit_dates(r: AuditReport, f: dict[str, pd.DataFrame], xlsx: Path) -> None:
    """A02: the as-of date is 2026-11-20 and dates are stored as text.

    Args:
        r: Report to append to.
        f: Sheet frames.
        xlsx: Workbook path (to inspect raw Excel cell types).
    """
    ph, inv = f["Purchase_History"], f["Distributor_Inventory"]
    od = pd.to_datetime(ph["Order_Date"], format="%Y-%m-%d")
    implied = (pd.Timestamp(AS_OF_DATE) - od).dt.days
    r.expect(
        "A02.days_since_matches",
        "Days_Since_Last_Order == 2026-11-20 - Order_Date (share of rows)",
        1.0,
        float((implied == ph["Days_Since_Last_Order"]).mean()),
    )
    r.expect(
        "A02.inv_last_updated", "Every inventory Last_Updated is 2026-11-20", {"2026-11-20"}, set(inv["Last_Updated"])
    )
    r.expect(
        "A02.order_date_range",
        "Order dates span",
        ("2026-10-06", "2026-11-13"),
        (od.min().strftime("%Y-%m-%d"), od.max().strftime("%Y-%m-%d")),
    )
    r.expect(
        "A02.order_date_text",
        "Order_Date cells are Excel text, not dates",
        {"s"},
        excel_cell_types(xlsx, "Purchase_History", "Order_Date"),
    )
    r.expect(
        "A02.last_updated_text",
        "Last_Updated cells are Excel text, not dates",
        {"s"},
        excel_cell_types(xlsx, "Distributor_Inventory", "Last_Updated"),
    )


def audit_identity(r: AuditReport, f: dict[str, pd.DataFrame]) -> None:
    """A03/A04: names are not identifiers; DNC retailers; the 'Sharma' shops.

    Args:
        r: Report to append to.
        f: Sheet frames.
    """
    rm, rp = f["Retailer_Master"], f["Retailer_Preferences"]
    r.expect("A03.unique_names", "Unique retailer names (100 IDs share 78 names)", 78, rm["Retailer_Name"].nunique())
    dup = rm[rm.duplicated("Retailer_Name", keep=False)].groupby("Retailer_Name")["Retailer_ID"].apply(list)
    r.find("A03.shared_names", dup.to_dict())
    nc = rm[rm.duplicated(["Retailer_Name", "City"], keep=False)]
    pairs = nc.groupby(["Retailer_Name", "City"])["Retailer_ID"].apply(lambda s: sorted(s)).to_dict()
    r.expect(
        "A03.name_city_collisions",
        "Name+city pairs that still collide",
        {("City Traders", "Hyderabad"): ["R053", "R073"], ("Friends Kirana Store", "Bhubaneswar"): ["R038", "R058"]},
        pairs,
    )
    examples = {"Sai Kirana Store": ["R043", "R089"], "Sharma Kirana Store": ["R068", "R097"]}
    r.expect(
        "A03.examples",
        "Shared-name examples cited in the prompt",
        examples,
        {k: sorted(rm.loc[rm["Retailer_Name"] == k, "Retailer_ID"]) for k in examples},
    )
    sharma = rm[rm["Retailer_Name"].str.contains("Sharma")]
    r.expect("A03.sharma_shops", "Four 'Sharma' shops", ["R001", "R059", "R068", "R097"], sorted(sharma["Retailer_ID"]))
    dnc = sorted(rp.loc[rp["Do_Not_Call_Flag"] == "Yes", "Retailer_ID"])
    r.expect("A04.dnc", "Do-not-call retailers", ["R001", "R025", "R082"], dnc)
    r.expect("A04.dnc_values", "Do_Not_Call_Flag uses only Yes/No", {"Yes", "No"}, set(rp["Do_Not_Call_Flag"]))
    r001 = rm.set_index("Retailer_ID").loc["R001"]
    r.expect(
        "A04.r001_profile",
        "R001 Sharma Traders (Jaipur, Hindi) is DNC",
        ("Sharma Traders", "Jaipur", "Hindi", "Yes"),
        (
            r001["Retailer_Name"],
            r001["City"],
            r001["Preferred_Language"],
            rp.set_index("Retailer_ID").loc["R001", "Do_Not_Call_Flag"],
        ),
    )
    r.find(
        "A04.dnc_profiles",
        rm[rm["Retailer_ID"].isin(dnc)][["Retailer_ID", "Retailer_Name", "City", "Preferred_Language"]].to_dict(
            orient="records"
        ),
    )


def audit_r059_fixture(r: AuditReport, f: dict[str, pd.DataFrame], ph: pd.DataFrame) -> None:
    """A05: R059 Sharma Agency, the callable 'Sharma' shop used to replay the brief's dialogue.

    Args:
        r: Report to append to.
        f: Sheet frames.
        ph: Purchase_History with replenishment features.
    """
    rm = f["Retailer_Master"].set_index("Retailer_ID")
    rp = f["Retailer_Preferences"].set_index("Retailer_ID")
    inv = f["Distributor_Inventory"].set_index(["Distributor_ID", "SKU_ID"])["Available_Stock_Units"]
    p = rm.loc["R059"]
    r.expect(
        "A05.profile",
        "R059 profile",
        ("Sharma Agency", "Patna", "Hindi", "General Store", "Low", "D006", "17:00-19:00"),
        (
            p["Retailer_Name"],
            p["City"],
            p["Preferred_Language"],
            p["Outlet_Type"],
            p["Retailer_Segment"],
            p["Distributor_ID"],
            rp.loc["R059", "Preferred_Calling_Window"],
        ),
    )
    r.expect(
        "A05.stock_d006",
        "D006 stock: P001 OOS, P002 14 (low), P003 52, P004 145, P005 59, P006 77, P017 50, P018 7",
        {"P001": 0, "P002": 14, "P003": 52, "P004": 145, "P005": 59, "P006": 77, "P017": 50, "P018": 7},
        {s: int(inv.loc[("D006", s)]) for s in ["P001", "P002", "P003", "P004", "P005", "P006", "P017", "P018"]},
    )
    h = ph[ph["Retailer_ID"] == "R059"].set_index("SKU_ID")
    hist = {
        s: (
            int(h.loc[s, "Last_Order_Quantity_Units"]),
            int(h.loc[s, "Previous_Order_Quantity_Units"]),
            int(h.loc[s, "Average_Monthly_Quantity_Units"]),
        )
        for s in ["P001", "P002", "P005"]
        if s in h.index
    }
    r.expect(
        "A05.history",
        "R059 last/prev/avg: P001 3/4/4, P002 5/4/6, P005 last 4",
        {"P001": (3, 4, 4), "P002": (5, 4, 6), "P005_last": 4},
        {"P001": hist.get("P001"), "P002": hist.get("P002"), "P005_last": hist.get("P005", (None,))[0]},
    )
    r.expect(
        "A05.never_saffola_gold",
        "R059 has never bought Saffola Gold (P006/P007)",
        True,
        not ({"P006", "P007"} & set(h.index)),
    )
    t = ph[(ph["Retailer_ID"] == "R059") & (ph["SKU_ID"] == "P002")].iloc[0]
    r.expect(
        "A05.t00582",
        "R059's P002 order is T00582 on 2026-11-08 for 5 pieces (complaint grounding)",
        ("T00582", "2026-11-08", 5),
        (t["Transaction_ID"], t["Order_Date"], int(t["Last_Order_Quantity_Units"])),
    )
    r.expect("A05.i5_trip", "'500 ml ke 15' trips I5 for R059 (15 > 3 x max(3,4,4) = 12)", True, 15 > 3 * max(3, 4, 4))
    r.find(
        "A05.r059_skus",
        h[
            [
                "Transaction_ID",
                "Last_Order_Quantity_Units",
                "Previous_Order_Quantity_Units",
                "Average_Monthly_Quantity_Units",
                "Days_Since_Last_Order",
                "due_ratio",
            ]
        ]
        .round(3)
        .reset_index()
        .to_dict(orient="records"),
    )


def audit_units_and_ambiguity(r: AuditReport, f: dict[str, pd.DataFrame], bm: pd.DataFrame) -> None:
    """A06/A07: selling units, MOQ, the Saffola Gold 1 L vs 5 L trap and SKU ambiguity sets.

    Args:
        r: Report to append to.
        f: Sheet frames.
        bm: Bought matrix.
    """
    pm = f["Product_Master"].set_index("SKU_ID")
    r.expect(
        "A06.selling_units",
        "Selling units",
        {"piece": 16, "1-litre pack": 2, "5-litre pack": 1, "sachet": 1},
        pm["Selling_Unit"].value_counts().to_dict(),
    )
    r.expect(
        "A06.unit_skus",
        "Non-piece SKUs",
        {"P006": "1-litre pack", "P008": "1-litre pack", "P007": "5-litre pack", "P011": "sachet"},
        pm.loc[pm["Selling_Unit"] != "piece", "Selling_Unit"].to_dict(),
    )
    r.expect("A06.moq", "MOQ_Units is 1 for every SKU", {1}, set(pm["MOQ_Units"]))
    readme = f["README"].astype(str).apply(" ".join, axis=1).str.cat(sep=" ").lower()
    r.expect(
        "A06.no_case_conversion",
        "No box/case/carton/peti conversion anywhere in the workbook",
        False,
        any(w in readme for w in ["box", "carton", "case pack", "peti"])
        or any(
            c.lower() in {"case_size", "units_per_case", "pack_conversion"} for df in f.values() for c in df.columns
        ),
    )
    rm, rp = f["Retailer_Master"].set_index("Retailer_ID"), f["Retailer_Preferences"].set_index("Retailer_ID")
    both_gold = buys(bm, "P006", "P007")
    hindi_nondnc = {
        x for x in both_gold if rm.loc[x, "Preferred_Language"] == "Hindi" and rp.loc[x, "Do_Not_Call_Flag"] == "No"
    }
    r.expect(
        "A06.both_gold_hindi",
        "Hindi non-DNC retailers buying both Saffola Gold packs (P006+P007)",
        ["R007", "R019", "R021", "R023", "R043", "R063", "R067", "R079"],
        sorted(hindi_nondnc),
    )
    r.find("A06.both_gold_all", sorted(both_gold))
    r.expect(
        "A07.p006_p008",
        "Retailers buying both Saffola Gold 1 L and Saffola Active 1 L",
        26,
        len(buys(bm, "P006", "P008")),
    )
    r.expect(
        "A07.p009_p019",
        "Retailers buying both Saffola Oats 500 g and Saffola Honey 500 g",
        19,
        len(buys(bm, "P009", "P019")),
    )
    r.expect(
        "A07.p014_p015",
        "Retailers buying both Set Wet Hair Gel and Set Wet Deodorant",
        21,
        len(buys(bm, "P014", "P015")),
    )
    r.find(
        "A07.pack_families",
        {
            "Parachute 200 ml": ["P002", "P004", "P005"],
            "Parachute Coconut Oil": ["P002", "P001", "P003"],
            "Saffola Gold": ["P006", "P007"],
            "Saffola 1 litre": ["P006", "P008"],
            "Saffola Oats": ["P009", "P010", "P011"],
            "Saffola 500 g": ["P009", "P019"],
            "Livon Serum": ["P012", "P013"],
            "Nihar": ["P017", "P018"],
            "Set Wet": ["P014", "P015"],
            "Parachute (incl. hair cream)": ["P001", "P002", "P003", "P004", "P005", "P016"],
            "coconut oil 200 ml": ["P002", "P004", "P005", "P017"],
            "coconut oil 500 ml": ["P001", "P018"],
            "1 litre": ["P003", "P006", "P008"],
        },
    )


def audit_pricing_inventory(r: AuditReport, f: dict[str, pd.DataFrame], ph: pd.DataFrame) -> None:
    """A08/A09: billing = 0.8 x MRP; stock status bands; how common stock constraints are.

    Args:
        r: Report to append to.
        f: Sheet frames.
        ph: Purchase_History with features.
    """
    pm, inv, rm = f["Product_Master"], f["Distributor_Inventory"], f["Retailer_Master"]
    r.expect(
        "A08.billing_is_80pct",
        "Distributor_Billing_Price_INR == 0.8 x MRP for every SKU",
        True,
        bool((pm["Distributor_Billing_Price_INR"] * 5 == pm["MRP_INR"] * 4).all()),
    )
    bands = inv.groupby("Stock_Status")["Available_Stock_Units"].agg(["min", "max", "count"])
    r.expect(
        "A09.status_bands",
        "Stock_Status bands: Available 16-180, Low 1-15, OOS 0 (16 OOS, 43 low rows)",
        {
            "Available": (16, 180),
            "Low stock": (1, 15),
            "Out of stock": (0, 0),
            "counts": {"Out of stock": 16, "Low stock": 43},
        },
        {
            "Available": tuple(bands.loc["Available", ["min", "max"]]),
            "Low stock": tuple(bands.loc["Low stock", ["min", "max"]]),
            "Out of stock": tuple(bands.loc["Out of stock", ["min", "max"]]),
            "counts": {
                "Out of stock": int(bands.loc["Out of stock", "count"]),
                "Low stock": int(bands.loc["Low stock", "count"]),
            },
        },
    )
    stock = inv.set_index(["Distributor_ID", "SKU_ID"])["Available_Stock_Units"]
    j = ph.merge(rm[["Retailer_ID", "Distributor_ID"]], on="Retailer_ID")
    j["stock"] = [int(stock.loc[(d, s)]) for d, s in zip(j["Distributor_ID"], j["SKU_ID"], strict=True)]
    r.expect(
        "A09.oos_own_distributor",
        "Purchased retailer x SKU pairs OOS at the retailer's own distributor",
        80,
        int((j["stock"] == 0).sum()),
    )
    r.expect(
        "A09.last_gt_stock",
        "Pairs whose last-order qty exceeds current stock (incl. the OOS ones)",
        174,
        int((j["Last_Order_Quantity_Units"] > j["stock"]).sum()),
    )
    oos_by_dist = inv[inv["Available_Stock_Units"] == 0].groupby("Distributor_ID")["SKU_ID"].apply(list).to_dict()
    r.find("A09.oos_by_distributor", oos_by_dist)
    r.expect(
        "A09.d003_no_oos",
        "D003 (R023's distributor) has no OOS SKU, so R023 cannot demo S2",
        False,
        "D003" in oos_by_dist,
    )
    cities = rm.groupby("Distributor_ID")["City"].nunique().to_dict()
    r.expect(
        "A09.distributor_cities",
        "Each distributor serves 10 distinct cities (synthetic coverage)",
        {f"D{i:03d}": 10 for i in range(1, 11)},
        cities,
    )


def audit_cross_sell_labels(r: AuditReport, f: dict[str, pd.DataFrame], bm: pd.DataFrame) -> None:
    """A10/A11: Cross_Sell_Opportunity labels checked against their own premise; preferred brands.

    A label is a *conflict* only when its premise is false (e.g. "Saffola Gold replenishment"
    for a store that never bought Saffola Gold). Already buying the product is not a conflict:
    the brief's own Part D suggests Saffola Gold because the store "regularly" orders it.

    Args:
        r: Report to append to.
        f: Sheet frames.
        bm: Bought matrix.
    """
    rp = f["Retailer_Preferences"].set_index("Retailer_ID")
    lab = rp["Cross_Sell_Opportunity"]
    r.expect(
        "A10.label_counts",
        "Cross_Sell_Opportunity label counts",
        {
            "Saffola Gold replenishment": 22,
            "Parachute 200 ml to 500 ml trade-up": 23,
            "Saffola Oats cross-sell": 13,
            "Livon / Set Wet personal care cross-sell": 19,
            "No clear opportunity": 23,
        },
        lab.value_counts().to_dict(),
    )
    gold = lab.index[lab == "Saffola Gold replenishment"]
    r.expect(
        "A10.gold_conflicts",
        "'Saffola Gold replenishment' retailers that never bought P006/P007",
        ["R018", "R038", "R039", "R040"],
        sorted(x for x in gold if bm.loc[x, ["P006", "P007"]].sum() == 0),
    )
    tu = lab.index[lab == "Parachute 200 ml to 500 ml trade-up"]
    valid = sorted(x for x in tu if bm.loc[x, "P002"] == 1 and bm.loc[x, "P001"] == 0)
    no_p002 = [x for x in tu if bm.loc[x, "P002"] == 0]
    only_adv = [x for x in no_p002 if bm.loc[x, ["P004", "P005"]].sum() > 0]
    already_500 = [x for x in tu if bm.loc[x, "P002"] == 1 and bm.loc[x, "P001"] == 1]
    r.expect(
        "A10.tradeup_valid",
        "Trade-up label valid (buys P002, not P001)",
        ["R011", "R033", "R045", "R062", "R069", "R071"],
        valid,
    )
    r.expect(
        "A10.tradeup_breakdown",
        "Trade-up: no P002 history / of which Advansed-200-ml-only / already buy P001",
        (11, 8, 6),
        (len(no_p002), len(only_adv), len(already_500)),
    )
    oats = lab.index[lab == "Saffola Oats cross-sell"]
    r.expect(
        "A10.oats_all_buy",
        "All 13 'Saffola Oats cross-sell' retailers already buy an oats SKU",
        13,
        sum(bm.loc[x, ["P009", "P010", "P011"]].sum() > 0 for x in oats),
    )
    r.expect(
        "A10.oats_masala_only",
        "Oats-label retailers buying only Masala Oats (P011)",
        ["R012", "R057", "R063"],
        sorted(x for x in oats if bm.loc[x, "P011"] == 1 and bm.loc[x, ["P009", "P010"]].sum() == 0),
    )
    pc = lab.index[lab == "Livon / Set Wet personal care cross-sell"]
    r.expect(
        "A10.personal_care_backed",
        "Personal-care-label retailers already buying >=2 of P012-P015",
        14,
        sum(bm.loc[x, ["P012", "P013", "P014", "P015"]].sum() >= 2 for x in pc),
    )
    pm = f["Product_Master"].set_index("SKU_ID")
    brand_of = pm["Brand"].to_dict()
    bought_brands = {x: {brand_of[s] for s in bm.columns if bm.loc[x, s] == 1} for x in bm.index}
    pref = rp["Preferred_Brands"].str.split(",").apply(lambda xs: {b.strip() for b in xs})
    never = {x: sorted(pref[x] - bought_brands[x]) for x in pref.index if pref[x] - bought_brands[x]}
    r.expect(
        "A11.pref_brand_never_bought",
        "Retailers whose Preferred_Brands include a never-purchased brand",
        32,
        len(never),
    )
    r.find("A11.pref_brand_never_bought_detail", never)


def audit_copurchase(r: AuditReport, bm: pd.DataFrame) -> None:
    """A12: there is no co-purchase structure (pairwise lift is noise around 1.0).

    Lift(a, b) = P(a and b) / (P(a) * P(b)) over the 100 x 20 bought matrix.

    Args:
        r: Report to append to.
        bm: Bought matrix.
    """
    n = len(bm)
    p = bm.mean()
    lifts, cobuy = [], []
    for a, b in combinations(bm.columns, 2):
        both = int(((bm[a] == 1) & (bm[b] == 1)).sum())
        cobuy.append(both)
        lifts.append((both / n) / (p[a] * p[b]))
    s = pd.Series(lifts)
    r.predicate(
        "A12.lift_range",
        "Pairwise lift range ~0.60-1.29",
        "0.60-1.29 (2 dp)",
        (round(s.min(), 2), round(s.max(), 2)),
        round(s.min(), 2) == 0.60 and round(s.max(), 2) == 1.29,
    )
    r.predicate(
        "A12.lift_p5_p95",
        "Lift 5th-95th percentile ~0.80-1.10",
        "about 0.80-1.10",
        (round(s.quantile(0.05), 2), round(s.quantile(0.95), 2)),
        abs(s.quantile(0.05) - 0.80) <= 0.03 and abs(s.quantile(0.95) - 1.10) <= 0.03,
    )
    r.expect("A12.cobuyers", "Co-buyers per SKU pair (min, max)", (13, 35), (min(cobuy), max(cobuy)))
    r.expect(
        "A12.sku_penetration",
        "Share of retailers buying each SKU (min, max)",
        (0.43, 0.57),
        (round(float(p.min()), 2), round(float(p.max()), 2)),
    )


def audit_languages_segments(r: AuditReport, f: dict[str, pd.DataFrame], ph: pd.DataFrame) -> None:
    """A13/A14: languages, segments, windows, purchase-frequency and typical-order-value facts.

    Args:
        r: Report to append to.
        f: Sheet frames.
        ph: Purchase_History with features.
    """
    rm, rp, pm = f["Retailer_Master"], f["Retailer_Preferences"], f["Product_Master"]
    r.expect(
        "A13.languages",
        "Preferred languages",
        {
            "Hindi": 30,
            "Tamil": 15,
            "Gujarati": 10,
            "Marathi": 10,
            "Telugu": 10,
            "Kannada": 5,
            "Malayalam": 5,
            "Bengali": 5,
            "Odia": 5,
            "Assamese": 5,
        },
        rm["Preferred_Language"].value_counts().to_dict(),
    )
    m = rm.merge(rp, on="Retailer_ID", suffixes=("_rm", "_rp"))
    r.expect(
        "A13.lang_sheets_agree",
        "Retailer_Master and Retailer_Preferences languages agree",
        True,
        bool((m["Preferred_Language_rm"] == m["Preferred_Language_rp"]).all()),
    )
    r.expect(
        "A13.one_lang_per_city",
        "Each city has exactly one language",
        True,
        bool((rm.groupby("City")["Preferred_Language"].nunique() == 1).all()),
    )
    r.expect(
        "A13.mumbai_hindi",
        "Mumbai retailers are Hindi",
        {"Hindi"},
        set(rm.loc[rm["City"] == "Mumbai", "Preferred_Language"]) or {"(no Mumbai rows)"},
    )
    nondnc = m[m["Do_Not_Call_Flag"] == "No"]
    r.find("A13.nondnc_by_language", nondnc["Preferred_Language_rm"].value_counts().to_dict())
    r.expect(
        "A14.segments",
        "Segments",
        {"Medium": 49, "Low": 23, "High": 16, "Rural / Semi-urban": 12},
        rm["Retailer_Segment"].value_counts().to_dict(),
    )
    r.expect(
        "A14.outlet_types",
        "Outlet types",
        {"Kirana": 27, "General Store": 26, "Mini-mart": 25, "Provision Store": 22},
        rm["Outlet_Type"].value_counts().to_dict(),
    )
    r.expect(
        "A14.windows",
        "Calling windows (ASCII hyphen 'HH:MM-HH:MM')",
        {"17:00-19:00": 40, "12:00-14:00": 29, "15:00-17:00": 19, "10:00-12:00": 12},
        rp["Preferred_Calling_Window"].value_counts().to_dict(),
    )
    r.expect(
        "A14.window_format",
        "No en-dash in windows; all match HH:MM-HH:MM",
        True,
        bool(rp["Preferred_Calling_Window"].str.fullmatch(r"\d{2}:\d{2}-\d{2}:\d{2}").all()),
    )
    pfd = rp["Purchase_Frequency_Days"]
    r.predicate(
        "A14.pfd_range_mean",
        "Purchase_Frequency_Days 4-33, mean 17.8",
        "4-33, mean 17.8",
        (int(pfd.min()), int(pfd.max()), round(float(pfd.mean()), 1)),
        (pfd.min(), pfd.max(), round(float(pfd.mean()), 1)) == (4, 33, 17.8),
    )
    seg = m.groupby("Retailer_Segment")["Purchase_Frequency_Days"].agg(["min", "max"])
    r.expect(
        "A14.pfd_by_segment",
        "Purchase_Frequency_Days is assigned by segment",
        {"High": (4, 11), "Medium": (11, 18), "Low": (22, 29), "Rural / Semi-urban": (27, 33)},
        {k: (int(v["min"]), int(v["max"])) for k, v in seg.iterrows()},
    )
    cov = (
        ph.merge(rm[["Retailer_ID", "Retailer_Segment"]], on="Retailer_ID")
        .groupby("Retailer_Segment")["cover_days"]
        .median()
    )
    r.predicate(
        "A14.cover_days_by_segment",
        "Median SKU cover days ~22-30 in every segment (so PFD does not track history)",
        "each median within 22-30",
        cov.round(1).to_dict(),
        bool(((cov >= 22) & (cov <= 30)).all()),
    )
    tov = rp.set_index("Retailer_ID")["Typical_Order_Value_INR"]
    r.expect("A14.tov_range", "Typical_Order_Value_INR range", (1212, 17615), (int(tov.min()), int(tov.max())))
    price = pm.set_index("SKU_ID")["Distributor_Billing_Price_INR"]
    basket = (ph["Last_Order_Quantity_Units"] * ph["SKU_ID"].map(price)).groupby(ph["Retailer_ID"]).sum()
    ratio = tov / basket
    r.predicate(
        "A14.tov_ratio",
        "Mean (median) of TOV / sum(last qty x billing price) = 0.42 (0.39)",
        (0.42, 0.39),
        (round(float(ratio.mean()), 2), round(float(ratio.median()), 2)),
        (round(float(ratio.mean()), 2), round(float(ratio.median()), 2)) == (0.42, 0.39),
    )
    ems = rm.set_index("Retailer_ID")["Estimated_Monthly_Sales_INR"]
    # Decision: Spearman = Pearson on average ranks, computed directly, over pandas' method="spearman",
    # because that imports scipy, a heavy dependency for one coefficient.
    pearson = round(float(tov.corr(ems)), 2)
    spearman = round(float(tov.rank().corr(ems.rank())), 2)
    r.predicate(
        "A14.tov_vs_sales_corr",
        "TOV correlates with Estimated_Monthly_Sales: Pearson 0.90, Spearman 0.87",
        (0.90, 0.87),
        (pearson, spearman),
        (pearson, spearman) == (0.90, 0.87),
    )


def audit_replenishment(r: AuditReport, ph: pd.DataFrame, f: dict[str, pd.DataFrame], bm: pd.DataFrame) -> None:
    """A15: the replenishment (due) signal and the thresholds built on it; I5 fallback support.

    Args:
        r: Report to append to.
        ph: Purchase_History with features.
        f: Sheet frames.
        bm: Bought matrix.
    """
    # The prompt quotes the median as "1.0". With 1,000 rows the median is the mean of the
    # 500th and 501st sorted values (1.0 and 1.00909), i.e. 1.0045; "1.0" is that value
    # rounded to 1 dp. We assert the rounded claim and record the exact value (honesty rule).
    med = float(ph["due_ratio"].median())
    r.predicate(
        "A15.due_median",
        "Median due_ratio = 1.0 (1 dp); exact value 1.0045 (mean of the two middle rows)",
        "1.0 at 1 dp",
        round(med, 4),
        round(med, 1) == 1.0,
    )
    r.expect("A15.due_count_int", "Rows with due_ratio >= 1.0 (integer comparison)", 509, int(ph["is_due"].sum()))
    r.expect(
        "A15.due_count_float",
        "Rows with due_ratio >= 1.0 (literal float formula; R013/P017 trap)",
        508,
        int(ph["is_due_float"].sum()),
    )
    trap = ph[ph["is_due"] != ph["is_due_float"]][["Retailer_ID", "SKU_ID"]].apply(tuple, axis=1).tolist()
    r.expect("A15.float_trap_row", "The only int/float disagreement", [("R013", "P017")], trap)
    r.expect(
        "A15.candidates_0_8",
        "Rows with due_ratio >= 0.8 (replenish_candidate_threshold)",
        646,
        int(ph["is_candidate"].sum()),
    )
    per = ph.groupby("Retailer_ID")["is_due"].sum()
    r.expect("A15.every_retailer_has_due", "Every retailer has at least one due SKU", 0, int((per == 0).sum()))
    r.find("A15.due_skus_per_retailer_distribution", per.value_counts().sort_index().to_dict())
    rm = f["Retailer_Master"]
    seg_of = rm.set_index("Retailer_ID")["Retailer_Segment"]
    min_buyers = bm.groupby(seg_of).sum().min().min()
    r.predicate(
        "A15.i5_segment_support",
        "Every segment has >=3 buyers of every SKU (I5 white-space fallback)",
        ">= 3",
        int(min_buyers),
        min_buyers >= 3,
    )


def audit_fixtures(r: AuditReport, f: dict[str, pd.DataFrame], ph: pd.DataFrame, bm: pd.DataFrame) -> None:
    """A16: demo fixtures R023, R064 and R043 used by CS13, CS14, S2 and E14.

    Args:
        r: Report to append to.
        f: Sheet frames.
        ph: Purchase_History with features.
        bm: Bought matrix.
    """
    rm = f["Retailer_Master"].set_index("Retailer_ID")
    rp = f["Retailer_Preferences"].set_index("Retailer_ID")
    stock = f["Distributor_Inventory"].set_index(["Distributor_ID", "SKU_ID"])["Available_Stock_Units"]
    row = lambda rid, sku: ph[(ph["Retailer_ID"] == rid) & (ph["SKU_ID"] == sku)].iloc[0]  # noqa: E731 - tiny local helper
    p = rm.loc["R023"]
    r.expect(
        "A16.r023",
        "R023 Patel Agency: Delhi, Hindi, D003, 12-14; P001 stock 11; buys P006+P007",
        ("Patel Agency", "Delhi", "Hindi", "D003", "12:00-14:00", 11, True),
        (
            p["Retailer_Name"],
            p["City"],
            p["Preferred_Language"],
            p["Distributor_ID"],
            rp.loc["R023", "Preferred_Calling_Window"],
            int(stock.loc[("D003", "P001")]),
            "R023" in buys(bm, "P006", "P007"),
        ),
    )
    p = rm.loc["R064"]
    r64 = row("R064", "P006")
    r.expect(
        "A16.r064",
        "R064 Mahalaxmi Agency: Indore, Hindi, D007, 10-12; P002 OOS; buys P001-P003+P006; "
        "P006 due 1.6, 19 in stock; label valid",
        ("Mahalaxmi Agency", "Indore", "Hindi", "D007", "10:00-12:00", 0, True, 1.6, 19, "Saffola Gold replenishment"),
        (
            p["Retailer_Name"],
            p["City"],
            p["Preferred_Language"],
            p["Distributor_ID"],
            rp.loc["R064", "Preferred_Calling_Window"],
            int(stock.loc[("D007", "P002")]),
            "R064" in buys(bm, "P001", "P002", "P003", "P006"),
            round(float(r64["due_ratio"]), 1),
            int(stock.loc[("D007", "P006")]),
            rp.loc["R064", "Cross_Sell_Opportunity"],
        ),
    )
    p = rm.loc["R043"]
    r43 = row("R043", "P003")
    r.expect(
        "A16.r043",
        "R043 Sai Kirana Store: Delhi, Hindi, High, D005; P006/P007/P010 OOS; P003 last 40 vs 13 stock",
        ("Sai Kirana Store", "Delhi", "Hindi", "High", "D005", (0, 0, 0), 40, 13),
        (
            p["Retailer_Name"],
            p["City"],
            p["Preferred_Language"],
            p["Retailer_Segment"],
            p["Distributor_ID"],
            tuple(int(stock.loc[("D005", s)]) for s in ["P006", "P007", "P010"]),
            int(r43["Last_Order_Quantity_Units"]),
            int(stock.loc[("D005", "P003")]),
        ),
    )


def audit_new_probes(r: AuditReport, f: dict[str, pd.DataFrame], ph: pd.DataFrame) -> None:
    """A17: additional probes, useful for the planner and the demo.

    * Retailers whose every due SKU is OOS at their own distributor (the planner's
      "due SKU in stock" hard filter would skip them unless a callback is due).
    * Eligible retailers per calling window on the as-of date (DNC excluded, >=1 due SKU in stock).
    * Due-and-OOS pairs (each is a natural S2/CS03 trigger and a DemandGap source).

    Args:
        r: Report to append to.
        f: Sheet frames.
        ph: Purchase_History with features.
    """
    rm, rp = f["Retailer_Master"], f["Retailer_Preferences"]
    stock = f["Distributor_Inventory"].set_index(["Distributor_ID", "SKU_ID"])["Available_Stock_Units"]
    j = ph.merge(rm[["Retailer_ID", "Distributor_ID"]], on="Retailer_ID").merge(
        rp[["Retailer_ID", "Preferred_Calling_Window", "Do_Not_Call_Flag"]], on="Retailer_ID"
    )
    j["stock"] = [int(stock.loc[(d, s)]) for d, s in zip(j["Distributor_ID"], j["SKU_ID"], strict=True)]
    due_in_stock = j[j["is_due"] & (j["stock"] > 0)].groupby("Retailer_ID").size()
    blocked = sorted(set(j["Retailer_ID"]) - set(due_in_stock.index))
    r.find("A17.all_due_skus_oos", blocked)
    eligible = (
        j[(j["Do_Not_Call_Flag"] == "No")]
        .groupby(["Preferred_Calling_Window", "Retailer_ID"])
        .apply(lambda g: bool((g["is_due"] & (g["stock"] > 0)).any()), include_groups=False)
    )
    r.find("A17.eligible_per_window_asof", eligible.groupby(level=0).sum().astype(int).to_dict())
    due_oos = j[j["is_due"] & (j["stock"] == 0)][["Retailer_ID", "SKU_ID", "Distributor_ID"]]
    r.find("A17.due_and_oos_pairs_count", len(due_oos))
    r.find(
        "A17.due_and_oos_hindi_nondnc_examples",
        due_oos.merge(rm[["Retailer_ID", "Preferred_Language"]], on="Retailer_ID")
        .query("Preferred_Language == 'Hindi'")
        .merge(rp[["Retailer_ID", "Do_Not_Call_Flag"]], on="Retailer_ID")
        .query("Do_Not_Call_Flag == 'No'")[["Retailer_ID", "SKU_ID", "Distributor_ID"]]
        .head(15)
        .to_dict(orient="records"),
    )


# --------------------------------------------------------------------------------------
# Output
# --------------------------------------------------------------------------------------
def print_report(report: AuditReport) -> None:
    """Print a compact PASS/FAIL table followed by the informational findings.

    Args:
        report: The completed audit report.
    """
    width = max(len(c.check_id) for c in report.checks)
    for c in report.checks:
        status = "PASS" if c.passed else "FAIL"
        print(f"[{status}] {c.check_id:<{width}}  {c.description}")
        if not c.passed:
            print(f"        expected: {c.expected}\n        actual:   {c.actual}")
        if c.note:
            print(f"        note: {c.note}")
    print("\n--- Findings (informational) ---")
    for k, v in report.findings.items():
        print(f"{k}: {json.dumps(v, ensure_ascii=False)}")
    n_fail = sum(not c.passed for c in report.checks)
    print(f"\nSUMMARY: {len(report.checks) - n_fail}/{len(report.checks)} checks passed; {n_fail} failed.")


def run_audit(xlsx: Path) -> AuditReport:
    """Run every audit section against the workbook.

    Args:
        xlsx: Workbook path.

    Returns:
        The populated :class:`AuditReport`.
    """
    f = load_workbook_frames(xlsx)
    ph = add_replenishment_features(f["Purchase_History"])
    bm = bought_matrix(ph, list(f["Product_Master"]["SKU_ID"]), list(f["Retailer_Master"]["Retailer_ID"]))
    report = AuditReport()
    audit_counts(report, f)
    audit_dates(report, f, xlsx)
    audit_identity(report, f)
    audit_r059_fixture(report, f, ph)
    audit_units_and_ambiguity(report, f, bm)
    audit_pricing_inventory(report, f, ph)
    audit_cross_sell_labels(report, f, bm)
    audit_copurchase(report, bm)
    audit_languages_segments(report, f, ph)
    audit_replenishment(report, ph, f, bm)
    audit_fixtures(report, f, ph, bm)
    audit_new_probes(report, f, ph)
    return report


def main(argv: list[str] | None = None) -> int:
    """CLI entry point.

    Args:
        argv: Optional argument list (defaults to ``sys.argv[1:]``).

    Returns:
        Process exit code: 0 if every check passed, 1 otherwise.
    """
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--xlsx", type=Path, default=DEFAULT_XLSX, help="workbook path (read-only)")
    ap.add_argument("--json", type=Path, default=None, help="optional path for a JSON copy of the report")
    args = ap.parse_args(argv)
    report = run_audit(args.xlsx)
    print_report(report)
    if args.json:
        args.json.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "generated_at": datetime.now().isoformat(timespec="seconds"),
            "as_of_date": AS_OF_DATE.isoformat(),
            "checks": [asdict(c) for c in report.checks],
            "findings": report.findings,
        }
        args.json.write_text(json.dumps(payload, indent=2, ensure_ascii=False, default=str), encoding="utf-8")
        print(f"JSON written to {args.json}")
    return 0 if all(c.passed for c in report.checks) else 1


if __name__ == "__main__":
    sys.exit(main())
