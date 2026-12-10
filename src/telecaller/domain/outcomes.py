"""Runtime records the agent creates: order JSON models, callbacks, complaints, escalations and more.

Every record is a Pydantic model, validated before it is written (``SQLiteRepository.add_record``), so the
console, the evaluation and the OMS receive well-formed data. The order models define the public contract
``docs/order.schema.json`` (exported by ``scripts/export_order_schema.py``).
REQ: FR-11, FC-09, FC-11, FC-12, DL-A, I6, E60.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Literal

from pydantic import BaseModel, Field

SCHEMA_VERSION = "1.0"

# Decision: ID patterns take "three or more digits" (R001 ... R58000001) over exactly three, because the contract
# must outlive the 100-retailer sample: a national rollout has lakhs of outlets and thousands of distributors.


class OrderLine(BaseModel):
    """One order line, priced from the product master (I7)."""

    sku_id: str = Field(pattern=r"^P\d{3,}$")
    brand: str
    product_name: str
    pack_size: str
    selling_unit: str
    quantity_units: int = Field(gt=0, description="Whole selling units (I1)")
    unit_price_inr: int = Field(gt=0, description="Distributor billing price")
    mrp_inr: int = Field(gt=0)
    line_value_inr: int = Field(gt=0)
    stock_checked_units: int = Field(ge=0, description="available_now at confirmation (I2b)")
    stock_snapshot_date: str
    source: Literal["retailer", "recommendation", "cross_sell"]


class OrderConfirmation(BaseModel):
    """Evidence of the explicit confirmation after the read-back (I6)."""

    utterance: str
    turn_index: int
    timestamp: str
    read_back_version: int


class Order(BaseModel):
    """The structured order sent to the order-management system (``docs/order.schema.json``)."""

    schema_version: str = SCHEMA_VERSION
    order_id: str
    idempotency_key: str = Field(description="call_id + ':' + read-back version (D17)")
    call_id: str
    retailer_id: str = Field(pattern=r"^R\d{3,}$")
    retailer_name: str
    distributor_id: str = Field(pattern=r"^D\d{3,}$")
    created_at: str = Field(description="Demo-clock timestamp")
    data_as_of: str
    currency: Literal["INR"] = "INR"
    lines: list[OrderLine]
    total_units: int = Field(ge=0)
    order_value_inr: int = Field(ge=0)
    confirmation_status: Literal["CONFIRMED", "CANCELLED", "NOT_PLACED"]
    confirmation: OrderConfirmation | None = None
    language: str
    # voice_ws = the hosted demo (phone browser rings, audio over WebSocket, D26); voice_webrtc = the local browser
    # call; text_sim = text simulator and console; pstn = a future telephony adapter.
    channel: Literal["voice_ws", "voice_webrtc", "text_sim", "pstn", "text_msg"]
    agent_version: str
    notes: str = ""
    review_flags: list[str] = Field(default_factory=list)


class CallbackTask(BaseModel):
    """A callback: booked in code from the retailer's words (CS02, S6, E38) or as an automatic retry (E31, E44).

    Automatic retries (reason ``call_dropped`` or ``no_response``) carry ``resume_call_id``: the next call to the
    retailer offers to continue that call's unconfirmed order, and marks the task ``DONE`` once it reaches the
    retailer (identity verified).
    """

    retailer_id: str
    call_id: str
    due_at: str
    reason: str
    requested_text: str
    owner: Literal["agent", "human"] = "agent"
    adjusted_into_hours: bool = False
    status: Literal["OPEN", "DONE", "CANCELLED"] = "OPEN"
    resume_call_id: str | None = None
    closed_by_call_id: str | None = None


class ComplaintTicket(BaseModel):
    """A complaint grounded in the purchase history (CS06, S3)."""

    retailer_id: str
    call_id: str
    type: str
    sku_id: str | None = None
    order_ref: str | None = Field(None, description="Transaction_ID from get_last_order")
    expected_qty: int | None = None
    reported_qty: int | None = None
    description: str
    severity: Literal["low", "normal", "high"] = "normal"


EscalationReason = Literal["human_requested", "complaint", "repeated_commercial_request", "low_understanding",
                           "unresolved_contradiction", "abuse", "other_shop", "legal_quality_safety",
                           "system_failure", "unanswerable_query", "review_flag"]


class Escalation(BaseModel):
    """The escalation packet, built by code from the call state so it cannot contain invented facts (E60)."""

    escalation_id: str
    call_id: str
    retailer_id: str
    created_at: str
    language: str
    reason: EscalationReason
    urgency: Literal["high", "normal", "low"]
    summary: list[str] = Field(min_length=1, max_length=5)
    last_turns: list[dict] = Field(default_factory=list)
    audio_ref: str | None = None
    open_questions: list[str] = Field(default_factory=list)
    preferred_callback_time: str | None = None
    callback_task_ref: int | None = None
    complaint_ref: int | None = None
    due_at: str
    status: Literal["OPEN", "ASSIGNED", "RESOLVED", "CLOSED_NO_ACTION"] = "OPEN"
    assigned_to: str | None = None
    resolution_note: str | None = None
    history: list[dict] = Field(default_factory=list)


def escalation_due_at(created: datetime, urgency: str, sla_hours: dict[str, int]) -> str:
    """Due time from the SLA table (assumptions to validate in a pilot).

    Args:
        created: Demo-clock time of the escalation.
        urgency: high, normal or low.
        sla_hours: ``escalation.sla_hours`` from settings.

    Returns:
        ISO timestamp.
    """
    return (created + timedelta(hours=sla_hours.get(urgency, 24))).isoformat()


class ClarificationEvent(BaseModel):
    """One understanding check that fired (for repeat rates and over-asking in the evaluation)."""

    call_id: str
    turn_index: int
    reason: str
    slot: str | None = None
    outcome: str = "asked"


class DNCUpdate(BaseModel):
    """A runtime do-not-call request (CS16): effective at once and in every later plan."""

    retailer_id: str
    call_id: str
    reason: str
    utterance: str
    created_at: str


class MarketInsight(BaseModel):
    """Competitor schemes, products or market remarks (CS19, E17, E48)."""

    retailer_id: str
    call_id: str
    kind: str
    details: str


class DemandGap(BaseModel):
    """Unmet demand: an out-of-stock or uncatalogued request (I8, E16, E27)."""

    retailer_id: str
    call_id: str
    sku_id: str | None
    requested_qty: int | None
    reason: Literal["OUT_OF_STOCK", "NOT_IN_CATALOGUE", "STOCK_LIMIT"]
    distributor_id: str


class RecommendationEvent(BaseModel):
    """An offer and its outcome (for cross-sell acceptance KPIs)."""

    retailer_id: str
    call_id: str
    sku_id: str
    kind: Literal["replenishment", "cross_sell", "alternative", "upsell"]
    reason_code: str
    outcome: Literal["offered", "accepted", "declined"] = "offered"


class RetailerStockNote(BaseModel):
    """Stock the retailer says is on the shelf (FR-04, E51)."""

    retailer_id: str
    call_id: str
    sku_id: str
    level: Literal["units", "low", "enough", "full"]
    units: int | None = None
    utterance: str


class ConsentRecord(BaseModel):
    """Recording notice and consent purposes (compliance item C-5)."""

    retailer_id: str
    call_id: str
    purpose: str
    granted: bool
    language: str
    notice_version: str = "v1"
    created_at: str


class CallLog(BaseModel):
    """One call: outcome, turns, moves, latencies and cost."""

    call_id: str
    retailer_id: str
    channel: str
    language_start: str
    language_end: str
    outcome: str
    started_at: str
    ended_at: str
    turns: list[dict] = Field(default_factory=list)
    summary: str = ""
    cost_inr: float = 0.0
    # Pre-call rules overridden for this call, e.g. "precall_override:recent_call" (E03); empty for a normal call.
    audit_flags: list[str] = Field(default_factory=list)
    # Review flags raised during the call, e.g. "speech_failover:stt" (E45) or "tts_fallback:as-IN->bn-IN" (E36);
    # kept here as well as on the order, because a call without an order must still reach the review queue.
    review_flags: list[str] = Field(default_factory=list)
