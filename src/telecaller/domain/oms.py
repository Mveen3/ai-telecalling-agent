"""The order-management (OMS) hand-off: validate a confirmed order's meaning, store it once, acknowledge it once.

One function, :func:`submit_order`, serves both producers of orders:

* the cart (``Cart.confirm``) hands over every order right after storing it, so each confirmed call order gets an
  ``OMSAck`` (``oms_order_id``) at once;
* the mock OMS route ``POST /oms/v1/orders`` (``telecaller.api.console_api``) accepts orders from outside.

Rules (each with a test in ``tests/unit/test_stock_oms_web.py``):

* meaning, not just shape: CONFIRMED with a read-back confirmation; known retailer, distributor and SKUs; the
  distributor is the retailer's mapped one (I2); prices and product facts from the product master (I7); line values
  and totals add up; each SKU at most once. Violations raise :class:`OMSRejected` with status 422;
* idempotency (I6, D17): the same key with the same body returns the original acknowledgement (``duplicate``
  True); the same key with a different body, or a known ``order_id`` under a new key, is a 409 conflict;
* stock (I2, I2b): a NEW order (not yet stored) is checked against ``available_now`` at the mapped distributor in
  the same transaction that stores it (409 when short), so a bad POST cannot corrupt the stock ledger that live
  calls sell from.

What this module must never do: talk to the network (the OMS is a local mock behind this interface), or return
internal storage fields (``_id``, ``_kind``) in an acknowledgement.

Decision: one in-process function shared by the cart and the HTTP route, over the cart POSTing to its own server,
because both then apply identical rules with no network hop, and a real OMS client can later replace the body of
this function without touching the dialogue. REQ: FR-11, FC-09, DL-A, I2, I6, I7, E26.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from typing import Any

from pydantic import ValidationError

from telecaller.data.repository import SQLiteRepository
from telecaller.domain.outcomes import Order

#: The fields an acknowledgement carries (and nothing else), in a stable order.
ACK_FIELDS = ("oms_order_id", "order_id", "idempotency_key", "status", "received_at")


class OMSRejected(Exception):  # noqa: N818 - "Rejected" reads as the OMS verdict, like an HTTP status
    """The OMS refused an order; carries an HTTP-like status, a machine-readable reason and details.

    Attributes:
        status: 422 for an order whose content is wrong, 409 for a conflict with stored state (key reuse, order ID
            reuse, not enough stock).
        reason: Short code, e.g. ``price_mismatch``, ``idempotency_key_reused``, ``insufficient_stock``.
        message: One readable sentence.
        details: Extra facts for the caller (e.g. the short lines).
    """

    def __init__(self, status: int, reason: str, message: str, details: dict[str, Any] | None = None) -> None:
        """Create the rejection.

        Args:
            status: HTTP-like status (409 or 422).
            reason: Machine-readable reason code.
            message: Human-readable sentence.
            details: Optional extra facts.
        """
        super().__init__(f"{status} {reason}: {message}")
        self.status, self.reason, self.message = status, reason, message
        self.details = details or {}

    def as_detail(self) -> dict[str, Any]:
        """The rejection as an HTTP error body.

        Returns:
            ``{"reason", "message", **details}``.
        """
        return {"reason": self.reason, "message": self.message, **self.details}


def submit_order(repo: SQLiteRepository, order: dict[str, Any], *, now: datetime | None = None) -> dict[str, Any]:
    """Accept a confirmed order into the OMS once per idempotency key and return the acknowledgement.

    Args:
        repo: The repository (product master, stock ledger, orders, acknowledgements).
        order: Order JSON (``docs/order.schema.json``); from the cart it is already stored, from HTTP it may be new.
        now: Receipt time for a new acknowledgement (the cart passes its demo clock, so the ack matches the
            order's ``created_at``); defaults to the wall clock in UTC.

    Returns:
        ``{oms_order_id, order_id, idempotency_key, status: "ACCEPTED", received_at, duplicate}``; ``duplicate`` is
        True when this key was acknowledged before (the original ack is returned unchanged otherwise).

    Raises:
        OMSRejected: 422 for an invalid order; 409 for a reused key with another body, a reused order ID, or a new
            order above ``available_now``.
    """
    data = _normalise(order)
    _check_meaning(repo, data)
    key = data["idempotency_key"]
    stored = repo.order_by_key(key)
    if stored is None:
        # Only an order from outside gets here (the cart stores its orders before handing them over).
        # Decision: check it against stock minus EVERY call's holds (call_id None) over excusing the holds of the
        # call_id named in the body, because that ID is client input: quoting a live call's ID must neither take
        # the units that call holds nor release its holds.
        written = repo.place_order(data, call_id=None, check_stock=True)
        if written.conflict:
            raise OMSRejected(409, "order_id_exists", "this order_id is already stored under another idempotency key",
                              {"order_id": data["order_id"]})
        if written.short_lines:
            raise OMSRejected(409, "insufficient_stock", "a line exceeds the stock available at the distributor",
                              {"lines": written.short_lines})
        stored = written.order
    if stored is None or _canonical(stored) != _canonical(data):
        # Decision: reject a reused key with a different body (409) over silently returning the first result,
        # because a client that changed the order under the same key has a bug the OMS must not hide.
        raise OMSRejected(409, "idempotency_key_reused", "this Idempotency-Key was used for a different order",
                          {"idempotency_key": key})
    received = (now or datetime.now(UTC)).isoformat()
    fresh = {"oms_order_id": f"OMS-{uuid.uuid4().hex[:8].upper()}", "order_id": stored["order_id"],
             "idempotency_key": key, "status": "ACCEPTED", "received_at": received}
    ack, created = repo.add_oms_ack(fresh, retailer_id=stored["retailer_id"], call_id=stored.get("call_id"))
    return {**{k: ack.get(k) for k in ACK_FIELDS}, "duplicate": not created}


def _normalise(order: dict[str, Any]) -> dict[str, Any]:
    """Validate the order's shape against the public contract and return it in canonical dict form.

    Args:
        order: Order JSON.

    Returns:
        ``Order.model_validate(order).model_dump()`` (defaults filled, types coerced).

    Raises:
        OMSRejected: 422 ``invalid_schema`` with the validation errors.
    """
    try:
        return Order.model_validate(order).model_dump()
    except ValidationError as exc:
        errors = [{"loc": list(e["loc"]), "msg": e["msg"]} for e in exc.errors()]
        raise OMSRejected(422, "invalid_schema", "the order does not match docs/order.schema.json",
                          {"errors": errors}) from exc


def _canonical(order: dict[str, Any]) -> str:
    """A stable text form of an order, used to tell a replay (same body) from key reuse (different body).

    Args:
        order: Order JSON (stored or received).

    Returns:
        Sorted-key JSON of the contract-normalised order (raw JSON when it does not fit the contract).
    """
    try:
        normalised: Any = Order.model_validate(order).model_dump(mode="json")
    except ValidationError:
        normalised = order
    return json.dumps(normalised, sort_keys=True, ensure_ascii=False, default=str)


def _reject(reason: str, message: str, **details: Any) -> OMSRejected:
    """Build a 422 rejection (the order's content is wrong).

    Args:
        reason: Machine-readable reason.
        message: Readable sentence.
        **details: Extra facts.

    Returns:
        The exception, for the caller to raise.
    """
    return OMSRejected(422, reason, message, details)


def _check_meaning(repo: SQLiteRepository, order: dict[str, Any]) -> None:
    """Check what the JSON Schema cannot: confirmation, master data, mapping, prices, arithmetic (I2, I6, I7).

    Args:
        repo: The repository (master data).
        order: A shape-valid, normalised order.

    Raises:
        OMSRejected: 422 with the first violated rule as ``reason``.
    """
    if order["confirmation_status"] != "CONFIRMED" or order["confirmation"] is None:
        raise _reject("not_confirmed", "only CONFIRMED orders with a read-back confirmation are accepted")
    if not order["lines"]:
        raise _reject("no_lines", "a confirmed order needs at least one line")
    try:
        retailer = repo.retailer(order["retailer_id"])
    except KeyError:
        raise _reject("unknown_retailer", "the retailer is not in the master data",
                      retailer_id=order["retailer_id"]) from None
    if order["distributor_id"] not in repo.distributor_ids():
        raise _reject("unknown_distributor", "the distributor is not in the master data",
                      distributor_id=order["distributor_id"])
    if order["distributor_id"] != retailer.distributor_id:
        raise _reject("wrong_distributor", "stock is sold only from the retailer's mapped distributor",
                      expected=retailer.distributor_id)
    if order["retailer_name"] != retailer.retailer_name:
        raise _reject("retailer_mismatch", "retailer_name does not match the retailer ID",
                      expected=retailer.retailer_name)
    seen: set[str] = set()
    for ln in order["lines"]:
        _check_line(repo, ln, seen)
    if order["total_units"] != sum(ln["quantity_units"] for ln in order["lines"]):
        raise _reject("totals_mismatch", "total_units is not the sum of the line quantities")
    if order["order_value_inr"] != sum(ln["line_value_inr"] for ln in order["lines"]):
        raise _reject("totals_mismatch", "order_value_inr is not the sum of the line values")


def _check_line(repo: SQLiteRepository, ln: dict[str, Any], seen: set[str]) -> None:
    """Check one line against the product master (I1, I7) and reject a repeated SKU.

    Args:
        repo: The repository (product master).
        ln: The line.
        seen: SKUs of earlier lines (updated in place).

    Raises:
        OMSRejected: 422 ``unknown_sku``, ``duplicate_line``, ``invalid_quantity``, ``product_mismatch``,
            ``price_mismatch`` or ``line_value_mismatch``.
    """
    sku = ln["sku_id"]
    try:
        product = repo.product(sku)
    except KeyError:
        raise _reject("unknown_sku", "the SKU is not in the product master", sku_id=sku) from None
    if sku in seen:
        raise _reject("duplicate_line", "each SKU may appear on one line only", sku_id=sku)
    seen.add(sku)
    if ln["quantity_units"] <= 0 or ln["quantity_units"] < product.moq_units:
        raise _reject("invalid_quantity", "quantities are whole selling units at or above the MOQ", sku_id=sku)
    facts = {"brand": product.brand, "product_name": product.product_name, "pack_size": product.pack_size,
             "selling_unit": product.selling_unit}
    if any(ln[k] != v for k, v in facts.items()):
        raise _reject("product_mismatch", "the line's product details differ from the product master", sku_id=sku)
    if ln["unit_price_inr"] != product.billing_price_inr or ln["mrp_inr"] != product.mrp_inr:
        raise _reject("price_mismatch", "prices must be the product master's billing price and MRP", sku_id=sku,
                      unit_price_inr=product.billing_price_inr, mrp_inr=product.mrp_inr)
    if ln["line_value_inr"] != ln["quantity_units"] * ln["unit_price_inr"]:
        raise _reject("line_value_mismatch", "line_value_inr must equal quantity_units x unit_price_inr", sku_id=sku)
