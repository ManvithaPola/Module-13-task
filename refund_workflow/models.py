"""Typed schemas: case input, model outputs, routing decisions, approval records."""
from __future__ import annotations

from datetime import date
from typing import Any, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

Intent = Literal["refund_request", "subscription_cancellation", "complaint", "faq_question", "unknown"]
Risk = Literal["low", "medium", "high"]
Complexity = Literal["low", "medium", "high"]
ReasonCode = Literal["damaged", "not_as_described", "duplicate_charge", "late_delivery", "changed_mind", "other"]
Action = Literal["approve", "deny", "escalate"]

RISK_ORDER = {"low": 0, "medium": 1, "high": 2}


def raise_risk(*levels: str) -> str:
    """Monotonic risk merge: the result is never lower than any input."""
    return max(levels, key=lambda lv: RISK_ORDER[lv])


class OrderRecord(BaseModel):
    order_id: str
    total: float = Field(gt=0)
    purchase_date: date
    refunded_so_far: float = Field(default=0.0, ge=0)


class CaseInput(BaseModel):
    case_id: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9._-]+$")
    customer_id: str = Field(min_length=1)
    customer_tier: Literal["new", "standard", "gold"] = "standard"
    channel: Literal["email", "chat", "form", "upload"] = "email"
    modality: Literal["text", "image"] = "text"
    received_at: date
    text: str = ""
    image_text: Optional[str] = None  # simulated OCR/vision content of an attached image
    order_record: Optional[OrderRecord] = None

    @model_validator(mode="after")
    def _content_present(self) -> "CaseInput":
        if self.modality == "image" and not (self.image_text or "").strip():
            raise ValueError("modality 'image' requires image_text")
        if not (self.text or "").strip() and not (self.image_text or "").strip():
            raise ValueError("case has no content: text and image_text are both empty")
        return self

    @property
    def source_text(self) -> str:
        return "\n".join(t for t in (self.text, self.image_text) if t)


class Signals(BaseModel):
    text_len: int
    amount_count: int
    max_amount: float
    order_value: float
    has_order_record: bool
    legal_wording: bool
    fraud_wording: bool
    multi_step: bool
    modality: str
    customer_tier: str
    complexity: Complexity
    rule_risk: Risk


class Evidence(BaseModel):
    field: str
    quote: str


class ClassificationOut(BaseModel):
    model_config = ConfigDict(extra="forbid")
    intent: Intent
    confidence: float = Field(ge=0, le=1)
    risk: Risk = "low"
    evidence: str = ""


class ExtractionOut(BaseModel):
    model_config = ConfigDict(extra="forbid")
    order_id: Optional[str] = None
    invoice_total: Optional[float] = Field(default=None, ge=0)
    requested_refund: Optional[float] = Field(default=None, ge=0)
    reason_code: ReasonCode = "other"
    billing_period_days: Optional[int] = Field(default=None, gt=0)
    days_used: Optional[int] = Field(default=None, ge=0)
    evidence: list[Evidence] = Field(default_factory=list)


class DecisionOut(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Action
    amount: float = Field(default=0.0, ge=0)
    rule_id: str
    rationale: str = Field(min_length=1)


class SingleShotOut(BaseModel):
    """Output of the single-model baseline (one call does everything)."""

    model_config = ConfigDict(extra="forbid")
    intent: Intent
    invoice_total: Optional[float] = None
    requested_refund: Optional[float] = None
    decision: Action
    refund_amount: float = Field(default=0.0, ge=0)
    requires_approval: bool = False


class RoutingDecision(BaseModel):
    stage: str
    tier: str
    model: str
    rule_id: str
    reason: str
    policy_version: str
    signals: dict[str, Any] = Field(default_factory=dict)


class ApprovalRecord(BaseModel):
    approval_id: str
    run_id: str
    status: Literal["pending", "approved", "rejected"]
    required_roles: list[str]
    triggers: list[str]
    proposed_action: dict[str, Any]
    context: dict[str, Any]
    approver: Optional[str] = None
    decision: Optional[str] = None
    note: Optional[str] = None
    decided_at: Optional[str] = None
    created_at: str
    reminder_sent_at: Optional[str] = None
    escalated_at: Optional[str] = None
    escalated_to_role: Optional[str] = None
