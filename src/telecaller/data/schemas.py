"""Validated models for the seven workbook sheets.

Why Pydantic models instead of passing DataFrames around: the domain engine and the dialogue engine need
typed, immutable records with validated IDs and integers (pandas 3 infers a string dtype for text columns,
and an untyped quantity would silently break the integer due test). Every model is frozen, so a retailer's
history cannot be mutated by accident during a call.

Column names in the workbook are mapped with aliases; Python code uses snake_case names.
Requirement tags: FC-02 (retailer identification), FC-07 (inventory), DL-A.
"""

from __future__ import annotations

import re
from datetime import date, datetime

from pydantic import BaseModel, ConfigDict, Field, field_validator

_FROZEN = ConfigDict(frozen=True, populate_by_name=True, str_strip_whitespace=True)


class Retailer(BaseModel):
    """One row of ``Retailer_Master``: identity and routing of an outlet.

    Retailers are identified by ``retailer_id`` only: 100 retailers share 78 names (audit A03).
    """

    model_config = _FROZEN
    # Decision: IDs accept three or more digits (R, D, P, T prefixes) over exactly three, so master data for a
    # national rollout (lakhs of outlets, thousands of distributors) loads without a schema change.
    retailer_id: str = Field(alias="Retailer_ID", pattern=r"^R\d{3,}$")
    retailer_name: str = Field(alias="Retailer_Name")
    city: str = Field(alias="City")
    state: str = Field(alias="State")
    preferred_language: str = Field(alias="Preferred_Language")
    outlet_type: str = Field(alias="Outlet_Type")
    retailer_segment: str = Field(alias="Retailer_Segment")
    distributor_id: str = Field(alias="Distributor_ID", pattern=r"^D\d{3,}$")
    synthetic_contact_id: str = Field(alias="Synthetic_Contact_ID", pattern=r"^TEST-\d{4}$")
    estimated_monthly_sales_inr: int = Field(alias="Estimated_Monthly_Sales_INR", ge=0)


class Product(BaseModel):
    """One row of ``Product_Master``: a SKU with its prices and selling unit."""

    model_config = _FROZEN
    sku_id: str = Field(alias="SKU_ID", pattern=r"^P\d{3,}$")
    brand: str = Field(alias="Brand")
    product_name: str = Field(alias="Product_Name")
    pack_size: str = Field(alias="Pack_Size")
    category: str = Field(alias="Category")
    mrp_inr: int = Field(alias="MRP_INR", gt=0)
    billing_price_inr: int = Field(alias="Distributor_Billing_Price_INR", gt=0)
    selling_unit: str = Field(alias="Selling_Unit")
    moq_units: int = Field(alias="MOQ_Units", ge=1)

    @property
    def display_name(self) -> str:
        """Full spoken name: product + pack size (decision D21: always say both).

        Returns:
            For example ``"Parachute Coconut Oil 500 ml"``.
        """
        return f"{self.product_name} {self.pack_size}"

    @property
    def margin_inr(self) -> int:
        """Retailer margin per unit: MRP minus billing price (a data fact the agent may quote).

        Returns:
            Margin in rupees.
        """
        return self.mrp_inr - self.billing_price_inr


class PurchaseRecord(BaseModel):
    """One row of ``Purchase_History``: a retailer's history for ONE SKU.

    History is per SKU, not per visit (decision D22): each retailer has exactly 10 such rows, each with its
    own last order date.
    """

    model_config = _FROZEN
    transaction_id: str = Field(alias="Transaction_ID", pattern=r"^T\d{5,}$")
    retailer_id: str = Field(alias="Retailer_ID", pattern=r"^R\d{3,}$")
    sku_id: str = Field(alias="SKU_ID", pattern=r"^P\d{3,}$")
    order_date: date = Field(alias="Order_Date")
    last_qty: int = Field(alias="Last_Order_Quantity_Units", ge=1)
    previous_qty: int = Field(alias="Previous_Order_Quantity_Units", ge=0)
    avg_monthly_qty: int = Field(alias="Average_Monthly_Quantity_Units", ge=1)
    days_since_last_order: int = Field(alias="Days_Since_Last_Order", ge=0)

    @field_validator("order_date", mode="before")
    @classmethod
    def _date(cls, v: object) -> object:
        """Parse ``YYYY-MM-DD`` text (the workbook is read as strings).

        Args:
            v: Raw cell value.

        Returns:
            A ``date`` or the original value for Pydantic to validate.
        """
        if isinstance(v, str):
            return datetime.strptime(v[:10], "%Y-%m-%d").date()
        return v


class InventoryRow(BaseModel):
    """One row of ``Distributor_Inventory``: the stock snapshot of one SKU at one distributor."""

    model_config = _FROZEN
    distributor_id: str = Field(alias="Distributor_ID", pattern=r"^D\d{3,}$")
    sku_id: str = Field(alias="SKU_ID", pattern=r"^P\d{3,}$")
    available_stock_units: int = Field(alias="Available_Stock_Units", ge=0)
    stock_status: str = Field(alias="Stock_Status")
    last_updated: date = Field(alias="Last_Updated")

    @field_validator("last_updated", mode="before")
    @classmethod
    def _date(cls, v: object) -> object:
        """Parse ``YYYY-MM-DD`` text.

        Args:
            v: Raw cell value.

        Returns:
            A ``date`` or the original value.
        """
        if isinstance(v, str):
            return datetime.strptime(v[:10], "%Y-%m-%d").date()
        return v


class RetailerPreference(BaseModel):
    """One row of ``Retailer_Preferences``: window, language, brands, value and do-not-call flag."""

    model_config = _FROZEN
    retailer_id: str = Field(alias="Retailer_ID", pattern=r"^R\d{3,}$")
    preferred_calling_window: str = Field(alias="Preferred_Calling_Window")
    preferred_language: str = Field(alias="Preferred_Language")
    preferred_brands: tuple[str, ...] = Field(alias="Preferred_Brands")
    purchase_frequency_days: int = Field(alias="Purchase_Frequency_Days", ge=1)
    typical_order_value_inr: int = Field(alias="Typical_Order_Value_INR", gt=0)
    cross_sell_opportunity: str = Field(alias="Cross_Sell_Opportunity")
    do_not_call: bool = Field(alias="Do_Not_Call_Flag")

    @field_validator("preferred_calling_window")
    @classmethod
    def _window(cls, v: str) -> str:
        """Require ``HH:MM-HH:MM`` with an ASCII hyphen.

        Args:
            v: Window text.

        Returns:
            The validated window.
        """
        if not re.fullmatch(r"\d{2}:\d{2}-\d{2}:\d{2}", v):
            raise ValueError(f"bad calling window {v!r}")
        return v

    @field_validator("preferred_brands", mode="before")
    @classmethod
    def _brands(cls, v: object) -> object:
        """Split the comma-separated brand list.

        Args:
            v: Raw cell value such as ``"Livon, Saffola"``.

        Returns:
            A tuple of brand names.
        """
        if isinstance(v, str):
            return tuple(b.strip() for b in v.split(",") if b.strip())
        return v

    @field_validator("do_not_call", mode="before")
    @classmethod
    def _dnc(cls, v: object) -> object:
        """Map the sheet's ``Yes``/``No`` to a boolean.

        Args:
            v: Raw cell value.

        Returns:
            True for "Yes", False for "No".
        """
        if isinstance(v, str):
            if v.strip().lower() not in ("yes", "no"):
                raise ValueError(f"bad Do_Not_Call_Flag {v!r}")
            return v.strip().lower() == "yes"
        return v

    @property
    def window_bounds(self) -> tuple[str, str]:
        """Window start and end as ``HH:MM`` strings.

        Returns:
            (start, end).
        """
        a, b = self.preferred_calling_window.split("-")
        return a, b


class CallScenario(BaseModel):
    """One row of ``Call_Scenarios`` (CS01-CS19); every row becomes an automated test."""

    model_config = _FROZEN
    scenario_id: str = Field(alias="Scenario_ID", pattern=r"^CS\d{2}$")
    scenario_name: str = Field(alias="Scenario_Name")
    setup: str = Field(alias="Retailer_Statement_or_Setup")
    expected_behaviour: str = Field(alias="Expected_Agent_Behaviour")
    pass_criteria: str = Field(alias="Pass_Criteria")


class Dataset(BaseModel):
    """The whole validated workbook plus the data-quality report produced while loading it."""

    model_config = ConfigDict(frozen=True)
    retailers: tuple[Retailer, ...]
    products: tuple[Product, ...]
    purchases: tuple[PurchaseRecord, ...]
    inventory: tuple[InventoryRow, ...]
    preferences: tuple[RetailerPreference, ...]
    scenarios: tuple[CallScenario, ...]
    data_quality: tuple[str, ...] = ()
