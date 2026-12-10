"""The order cart: invariants I1-I10, versioned read-back and idempotent confirmation (decision D17).

This is the only code path that can create an order. Rules enforced here, each with a unit test:
I1 positive whole units >= MOQ; I2/I2b never above ``available_now`` at the mapped distributor; I3 a resolved
SKU only; I4 multi-unit words are clarified before they reach the cart; I5 a retailer-stated quantity above
the sanity limit is held as ``PENDING`` until re-confirmed; I6 an order is created only by ``confirm`` with
the read-back version just played, no pending line and at least one line, under an idempotency key
(call_id + version) so a repeated "haan, confirm" never duplicates it; I7 prices only from the product master;
I8 out-of-stock SKUs never enter the cart; I10 ``set`` and ``add`` are distinct and the last value wins.

Stock is enforced twice, each time as one atomic check-and-write in the repository: when a line changes
(``try_hold`` checks and holds together) and at confirmation (``place_order`` re-checks every line and stores the
order together; ``STOCK_CHANGED`` when a hold expired and the units went to another call). A stored order is then
handed to the OMS (``telecaller.domain.oms.submit_order``) and its acknowledgement returned with the order.

Decision: an explicit state machine over letting the LLM "remember" the order, because order state is the
one thing that must be exactly right; the LLM only ever sees the cart through tool results.
REQ: FR-09, FR-10, FR-11, FC-08, FC-09, CS04, CS13, CS17, E23-E30, I1-I10.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, get_args

from telecaller import __version__
from telecaller.config import Settings
from telecaller.data.repository import SQLiteRepository
from telecaller.domain.features import order_total_limit, sanity_limit
from telecaller.domain.oms import submit_order
from telecaller.domain.outcomes import Order, OrderConfirmation, OrderLine

#: Version stamped on every order record (``agent_version``); defined once in ``telecaller.__version__``.
AGENT_VERSION = __version__
#: Review flag added to the call when a stored order could not be handed to the OMS (never expected for orders the
#: cart builds; the order itself stays stored and confirmed).
OMS_SUBMIT_FAILED = "oms_submit_failed"

log = logging.getLogger("telecaller.domain.order")


@dataclass
class CartLine:
    """One line in the cart.

    Attributes:
        sku_id: Resolved SKU.
        quantity: Whole selling units.
        source: retailer, recommendation or cross_sell.
        state: ``OK`` or ``PENDING`` (a retailer-stated quantity awaiting re-confirmation, I5).
        utterance: The words the quantity came from.
    """

    sku_id: str
    quantity: int
    source: str = "retailer"
    state: str = "OK"
    utterance: str = ""


@dataclass
class CartResult:
    """What a cart operation did, in a form a tool can return to the dialogue engine.

    Attributes:
        ok: Whether the cart changed as asked.
        code: ``OK``, ``OUT_OF_STOCK``, ``STOCK_LIMIT``, ``SANITY_CONFIRM``, ``INVALID_QTY``, ``NOT_IN_CART``;
            from ``summary`` also ``PENDING_LINES`` and ``EMPTY``; from ``confirm`` also ``STALE_READBACK`` and
            ``STOCK_CHANGED`` (``data["lines"]``: the short lines as ``{"sku_id", "quantity", "available"}``).
        data: Numbers the reply may quote (all from code, never from the LLM).
    """

    ok: bool
    code: str
    data: dict[str, Any] = field(default_factory=dict)


class Cart:
    """The order cart of one call."""

    def __init__(self, repo: SQLiteRepository, settings: Settings, retailer_id: str, call_id: str,
                 channel: str = "text_sim", language: str = "hi-IN") -> None:
        """Create an empty cart.

        Args:
            repo: Repository (stock, prices, idempotent order storage).
            settings: Settings (thresholds, clocks).
            retailer_id: Retailer called.
            call_id: Call ID (part of the idempotency key).
            channel: voice_ws, voice_webrtc, text_sim, text_msg or pstn.
            language: Current language code (copied into the order).
        """
        self.repo, self.settings = repo, settings
        self.retailer = repo.retailer(retailer_id)
        self.call_id, self.channel, self.language = call_id, channel, language
        self.lines: dict[str, CartLine] = {}
        self.version = 0
        self.readback_version: int | None = None
        self.status = "OPEN"
        self.order: dict[str, Any] | None = None
        self.oms_ack: dict[str, Any] | None = None
        self.review_flags: list[str] = []

    # ------------------------------------------------------------------ helpers
    @property
    def distributor_id(self) -> str:
        """The retailer's mapped distributor (stock is checked only there: I2)."""
        return self.retailer.distributor_id

    def available(self, sku_id: str) -> int:
        """Units available now for this call (its own holds not subtracted).

        Args:
            sku_id: SKU ID.

        Returns:
            Units.
        """
        return self.repo.available_now(self.distributor_id, sku_id, self.call_id)

    def _order_channel(self) -> str:
        """The channel value written on the order (``text_msg`` maps to ``text_sim`` until the model lists it).

        Decision: fall back to the closest allowed label (with the review flag ``channel:text_msg``), over failing
        validation at the moment of confirmation, because a confirmed order must never be lost to a label.

        Returns:
            A value the ``Order`` model accepts.
        """
        allowed = get_args(Order.model_fields["channel"].annotation)
        if not allowed or self.channel in allowed:
            return self.channel
        flag = f"channel:{self.channel}"
        if flag not in self.review_flags:
            self.review_flags.append(flag)
        return "text_sim" if self.channel.startswith("text") else allowed[0]

    def _hold(self, sku_id: str, quantity: int) -> int:
        """Check stock and hold ``quantity`` units of one SKU for this call, atomically (I2, I2b).

        Args:
            sku_id: SKU ID.
            quantity: The line's whole new quantity (0 releases the hold).

        Returns:
            Units available to this call; the hold was written only when ``quantity`` fits.
        """
        return self.repo.try_hold(self.call_id, self.distributor_id, sku_id, quantity,
                                  self.settings.business.stock_hold_ttl_seconds)

    def _changed(self, sku_id: str, *, hold_written: bool = False) -> None:
        """Bump the version, invalidate any read-back (CS17, E25) and keep the stock hold in step with the line.

        Args:
            sku_id: The SKU whose line changed.
            hold_written: True when ``apply`` already wrote the hold together with its stock check.
        """
        self.version += 1
        self.readback_version = None
        if not hold_written:
            # A removal releases the hold; a refresh re-checks, and when the units have gone meanwhile the old hold
            # stays as it was and ``confirm`` reports STOCK_CHANGED instead of over-holding here.
            line = self.lines.get(sku_id)
            self._hold(sku_id, line.quantity if line else 0)

    # ------------------------------------------------------------------ operations
    def apply(self, sku_id: str, qty: int, action: str = "set", source: str = "retailer", utterance: str = "",
              sanity_confirmed: bool = False, stated: bool | None = None) -> CartResult:
        """Add to, set or remove a line, enforcing I1, I2, I5, I8 and I10.

        Args:
            sku_id: A RESOLVED SKU (I3 is enforced by the resolver before this call).
            qty: Units the retailer stated (or the agent proposed and the retailer accepted).
            action: ``set`` (replace), ``add`` (increase) or ``remove``.
            source: retailer, recommendation or cross_sell.
            utterance: The retailer's words (kept with the line).
            sanity_confirmed: True when the retailer has just re-confirmed a high quantity.
            stated: True when the number came from the retailer's own words, whatever the line's origin (a counter
                quantity to a suggestion: "nahi, 15 bhejo"); None means "the retailer stated it" only for
                ``source == "retailer"``.

        Returns:
            The result; on ``SANITY_CONFIRM`` the line is held as PENDING with the stated quantity.
        """
        if action == "remove":
            if sku_id not in self.lines:
                return CartResult(False, "NOT_IN_CART", {"sku_id": sku_id})
            del self.lines[sku_id]
            self._changed(sku_id)
            return CartResult(True, "OK", {"sku_id": sku_id, "removed": True})
        product = self.repo.product(sku_id)
        if not isinstance(qty, int) or qty <= 0 or qty < product.moq_units:
            return CartResult(False, "INVALID_QTY", {"sku_id": sku_id, "moq": product.moq_units})  # I1
        current = self.lines[sku_id].quantity if sku_id in self.lines else 0
        new_qty = current + qty if action == "add" else qty  # I10: set and add are distinct
        # Decision: one atomic check-and-hold (try_hold) over available() followed by a separate hold write, because
        # concurrent calls could all pass the check before any of them held the units (oversell under load).
        avail = self._hold(sku_id, new_qty)
        if avail <= 0:
            return CartResult(False, "OUT_OF_STOCK", {"sku_id": sku_id, "available": 0})  # I8
        limit = sanity_limit(self.repo, self.retailer.retailer_id, sku_id, self.settings.business)
        # Decision: the sanity check follows who said the number, over the line's origin, because a counter quantity
        # to a cross-sell is the retailer's number and can be misheard like any other (I5); the origin stays on the
        # line for attribution.
        retailer_stated = (source == "retailer") if stated is None else stated
        # Decision: the sanity check (I5) runs BEFORE the stock cap (I2), over capping first, because "15000" for a
        # product usually bought 3 at a time is almost always a mishearing ("15"); offering the whole remaining stock
        # for it ("only 65 left, send 65?") was heard in a live call. The cap applies once the number is confirmed.
        if retailer_stated and new_qty > limit and not sanity_confirmed:
            # I5 (D19): hold the stated number until the retailer confirms it ("pachaas bola ya pandrah?"). When it
            # exceeds the stock no hold was written (try_hold holds only what fits).
            self.lines[sku_id] = CartLine(sku_id, new_qty, source, "PENDING", utterance)
            self._changed(sku_id, hold_written=True)
            return CartResult(False, "SANITY_CONFIRM", {"sku_id": sku_id, "quantity": new_qty,
                                                        "limit": float(limit), "available": avail})
        if new_qty > avail:
            if sku_id in self.lines and self.lines[sku_id].state == "PENDING":
                del self.lines[sku_id]  # a confirmed-but-too-large pending line never stays in the cart
                self._changed(sku_id)
            return CartResult(False, "STOCK_LIMIT", {"sku_id": sku_id, "available": avail, "requested": new_qty})  # I2
        self.lines[sku_id] = CartLine(sku_id, new_qty, source, "OK", utterance)
        self._changed(sku_id, hold_written=True)
        return CartResult(True, "OK", {"sku_id": sku_id, "quantity": new_qty, "previous": current,
                                       "available": avail, "line_value_inr": new_qty * product.billing_price_inr})

    def confirm_pending(self, sku_id: str) -> CartResult:
        """The retailer re-confirmed a high quantity: the pending line becomes a normal line (I5).

        Args:
            sku_id: SKU of the pending line.

        Returns:
            The result.
        """
        line = self.lines.get(sku_id)
        if not line or line.state != "PENDING":
            return CartResult(False, "NOT_IN_CART", {"sku_id": sku_id})
        line.state = "OK"
        self._changed(sku_id)
        return CartResult(True, "OK", {"sku_id": sku_id, "quantity": line.quantity})

    # ------------------------------------------------------------------ read-back and confirmation (I6)
    def total_value(self) -> int:
        """Order value in rupees at billing prices (I7).

        Returns:
            Rupees.
        """
        return sum(ln.quantity * self.repo.product(ln.sku_id).billing_price_inr for ln in self.lines.values())

    def summary(self) -> CartResult:
        """Produce the read-back and issue its version; refused while a line is pending (I6).

        Returns:
            ``OK`` with ``version``, ``lines`` (full names, quantities, values) and ``total``; or ``PENDING_LINES``
            or ``EMPTY``.
        """
        pending = [k for k, ln in self.lines.items() if ln.state != "OK"]
        if pending:
            return CartResult(False, "PENDING_LINES", {"pending": pending})
        if not self.lines:
            return CartResult(False, "EMPTY", {})
        lines = [{"sku_id": k, "name": self.repo.product(k).display_name, "quantity": ln.quantity,
                  "selling_unit": self.repo.product(k).selling_unit,
                  "line_value_inr": ln.quantity * self.repo.product(k).billing_price_inr}
                 for k, ln in sorted(self.lines.items())]
        total = self.total_value()
        over = total > order_total_limit(self.repo, self.retailer.retailer_id, self.settings.business)
        self.readback_version = self.version
        return CartResult(True, "OK", {"version": self.version, "lines": lines, "total_units":
                                       sum(ln["quantity"] for ln in lines), "total_inr": total,
                                       "order_total_check": over})

    def confirm(self, version: int, utterance: str, turn_index: int, now: datetime) -> CartResult:
        """Create the order from the read-back just played (I6, D17).

        Args:
            version: The read-back version the retailer said yes to.
            utterance: The retailer's confirmation, in its own turn.
            turn_index: Turn number of the confirmation.
            now: Demo-clock time.

        Returns:
            ``OK`` with ``order``, ``created`` (False for a duplicate) and ``oms`` (the OMS acknowledgement, or None
            with the review flag ``oms_submit_failed``); ``STOCK_CHANGED`` with ``lines`` (each short line's
            ``sku_id``, ``quantity`` and ``available``) when stock went to another call after the read-back, in
            which case nothing is stored and the read-back is invalidated; or ``STALE_READBACK`` / ``EMPTY``.
        """
        if self.status == "CONFIRMED" and self.order is not None:
            stored, _ = self.repo.save_confirmed_order(self.order)
            return CartResult(True, "OK", {"order": stored, "created": False, "oms": self._submit(stored, now)})
        if not self.lines:
            return CartResult(False, "EMPTY", {})
        if self.readback_version is None or version != self.readback_version or version != self.version:
            return CartResult(False, "STALE_READBACK", {"current_version": self.version})
        snapshot_date = self.settings.as_of_date.isoformat()
        lines = []
        for k, ln in sorted(self.lines.items()):
            p = self.repo.product(k)
            # stock_checked_units is a placeholder: place_order writes the availability it measures in the same
            # transaction that stores the order, so the record shows what the confirmation was checked against.
            lines.append(OrderLine(sku_id=k, brand=p.brand, product_name=p.product_name, pack_size=p.pack_size,
                                   selling_unit=p.selling_unit, quantity_units=ln.quantity,
                                   unit_price_inr=p.billing_price_inr, mrp_inr=p.mrp_inr,
                                   line_value_inr=ln.quantity * p.billing_price_inr,
                                   stock_checked_units=0, stock_snapshot_date=snapshot_date,
                                   source=ln.source))
        order = Order(order_id=str(uuid.uuid4()), idempotency_key=f"{self.call_id}:{version}", call_id=self.call_id,
                      retailer_id=self.retailer.retailer_id, retailer_name=self.retailer.retailer_name,
                      distributor_id=self.distributor_id, created_at=now.isoformat(), data_as_of=snapshot_date,
                      lines=lines, total_units=sum(x.quantity_units for x in lines),
                      order_value_inr=sum(x.line_value_inr for x in lines), confirmation_status="CONFIRMED",
                      confirmation=OrderConfirmation(utterance=utterance, turn_index=turn_index,
                                                     timestamp=now.isoformat(), read_back_version=version),
                      language=self.language, channel=self._order_channel(), agent_version=AGENT_VERSION,
                      review_flags=list(self.review_flags))
        # Decision: re-check every line inside the insert transaction over trusting the holds, because a hold can
        # expire in a long call and the units go to another call; the retailer must then hear a corrected read-back.
        written = self.repo.place_order(order.model_dump(), call_id=self.call_id, check_stock=True, stamp_stock=True)
        if written.short_lines:
            self.readback_version = None
            return CartResult(False, "STOCK_CHANGED", {"lines": written.short_lines})
        if written.order is None:
            raise RuntimeError(f"order {order.order_id} collides with a stored order ID")  # a fresh UUID4 never does
        stored, created = written.order, written.created  # place_order released this call's holds with the insert
        self.status, self.order = "CONFIRMED", stored
        return CartResult(True, "OK", {"order": stored, "created": created, "oms": self._submit(stored, now)})

    def _submit(self, order: dict[str, Any], now: datetime) -> dict[str, Any] | None:
        """Hand a stored order to the OMS and keep its acknowledgement (a repeat returns the same ack).

        Decision: a failed hand-off flags the call for review and still confirms the order, over failing the
        confirmation, because the order is already stored and the retailer was told it is placed; a person
        re-submits it from the review queue.

        Args:
            order: The stored order.
            now: Demo-clock time (the acknowledgement's ``received_at`` for a new ack).

        Returns:
            The acknowledgement (``oms_order_id``, ``order_id``, ``idempotency_key``, ``status``, ``received_at``,
            ``duplicate``), or None when the OMS refused or failed.
        """
        try:
            self.oms_ack = submit_order(self.repo, order, now=now)
        except Exception:  # noqa: BLE001 - any OMS failure must leave the confirmed order intact
            log.exception("OMS hand-off failed for order %s", order.get("order_id"))
            if OMS_SUBMIT_FAILED not in self.review_flags:
                self.review_flags.append(OMS_SUBMIT_FAILED)
            return None
        return self.oms_ack

    def cancel(self) -> CartResult:
        """Cancel before confirmation: nothing is sent to the OMS (E24).

        Returns:
            ``OK`` with the cancelled draft.
        """
        self.status = "CANCELLED"
        self.repo.release_holds(self.call_id)
        return CartResult(True, "OK", {"draft": self.draft("CANCELLED")})

    def draft(self, status: str = "NOT_PLACED") -> dict[str, Any]:
        """The unconfirmed cart as a draft record (never sent to the OMS).

        Args:
            status: NOT_PLACED or CANCELLED.

        Returns:
            Draft dict.
        """
        return {"call_id": self.call_id, "retailer_id": self.retailer.retailer_id, "status": status,
                "lines": [{"sku_id": k, "quantity": ln.quantity, "state": ln.state} for k, ln in self.lines.items()]}
