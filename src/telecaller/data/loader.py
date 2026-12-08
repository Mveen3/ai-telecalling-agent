"""Load the challenge workbook into validated models and a data-quality report.

Decision: read every sheet with ``dtype=str`` and let the Pydantic models convert and validate, instead of
trusting pandas' type inference. pandas 3 uses a new string dtype, and inference can turn an ID column into
numbers or a quantity into a float; explicit conversion keeps the integer business rules exact (D20).

The workbook is opened read-only and never written (the source file is evidence, not state).
"""

from __future__ import annotations

from collections import Counter
from pathlib import Path

import pandas as pd

from telecaller.data.schemas import (
    CallScenario,
    Dataset,
    InventoryRow,
    Product,
    PurchaseRecord,
    Retailer,
    RetailerPreference,
)

SHEETS = ("Retailer_Master", "Product_Master", "Purchase_History", "Distributor_Inventory",
          "Retailer_Preferences", "Call_Scenarios")


def _records(xl: pd.ExcelFile, sheet: str) -> list[dict[str, str]]:
    """Read one sheet as a list of string-valued dicts with surrounding whitespace removed.

    Args:
        xl: Open workbook.
        sheet: Sheet name.

    Returns:
        One dict per row, keyed by the original column names.
    """
    df = pd.read_excel(xl, sheet, dtype=str).fillna("")
    return [{k: str(v).strip() for k, v in row.items()} for row in df.to_dict("records")]


def data_quality_report(ds: Dataset) -> list[str]:
    """Check keys and references across sheets; describe any problem in plain language.

    Checks: unique keys per sheet; every retailer's distributor and every purchase's SKU exist; every
    (distributor, SKU) pair has a stock row; each retailer has a preference row; known README discrepancies
    are noted (not errors: the workbook wins on data facts).

    Args:
        ds: The loaded dataset (without a report yet).

    Returns:
        A list of findings; an empty list means no integrity problem.
    """
    issues: list[str] = []
    skus = {p.sku_id for p in ds.products}
    dists = {r.distributor_id for r in ds.retailers}
    for name, keys in (("Retailer_Master", [r.retailer_id for r in ds.retailers]),
                       ("Product_Master", [p.sku_id for p in ds.products]),
                       ("Purchase_History", [(p.retailer_id, p.sku_id) for p in ds.purchases]),
                       ("Distributor_Inventory", [(i.distributor_id, i.sku_id) for i in ds.inventory]),
                       ("Retailer_Preferences", [p.retailer_id for p in ds.preferences])):
        dup = [k for k, n in Counter(keys).items() if n > 1]
        if dup:
            issues.append(f"{name}: duplicate keys {dup[:5]}")
    unknown_sku = {p.sku_id for p in ds.purchases} - skus
    if unknown_sku:
        issues.append(f"Purchase_History: unknown SKUs {sorted(unknown_sku)}")
    stock_pairs = {(i.distributor_id, i.sku_id) for i in ds.inventory}
    missing = [(d, s) for d in dists for s in skus if (d, s) not in stock_pairs]
    if missing:
        issues.append(f"Distributor_Inventory: {len(missing)} (distributor, SKU) pairs have no stock row")
    pref_ids = {p.retailer_id for p in ds.preferences}
    if {r.retailer_id for r in ds.retailers} - pref_ids:
        issues.append("Retailer_Preferences: some retailers have no preference row")
    # Known README discrepancies: recorded as notes so they appear in every data-quality report.
    if len(ds.inventory) != 100:
        issues.append(f"note: README says 100 inventory rows; the sheet has {len(ds.inventory)} (workbook wins)")
    if len(ds.scenarios) != 20:
        issues.append(f"note: README and brief say 20 scenarios; the sheet has {len(ds.scenarios)} (workbook wins)")
    return issues


def load_workbook(path: Path | str) -> Dataset:
    """Load and validate all six data sheets of the workbook.

    Args:
        path: Path to ``Marico_Synthetic_Data.xlsx``.

    Returns:
        A frozen ``Dataset`` with its data-quality report.

    Raises:
        pydantic.ValidationError: When a row violates a schema rule (an ID pattern, a negative quantity...).
    """
    with pd.ExcelFile(Path(path)) as xl:
        ds = Dataset(
            retailers=tuple(Retailer.model_validate(r) for r in _records(xl, "Retailer_Master")),
            products=tuple(Product.model_validate(r) for r in _records(xl, "Product_Master")),
            purchases=tuple(PurchaseRecord.model_validate(r) for r in _records(xl, "Purchase_History")),
            inventory=tuple(InventoryRow.model_validate(r) for r in _records(xl, "Distributor_Inventory")),
            preferences=tuple(RetailerPreference.model_validate(r) for r in _records(xl, "Retailer_Preferences")),
            scenarios=tuple(CallScenario.model_validate(r) for r in _records(xl, "Call_Scenarios")),
        )
    return ds.model_copy(update={"data_quality": tuple(data_quality_report(ds))})
