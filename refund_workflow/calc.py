"""Deterministic business arithmetic and policy facts. Models never do this maths."""
from __future__ import annotations

from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import Optional

from .config import Policy


class CalcError(ValueError):
    """Missing or out-of-range inputs for an exact calculation (=> human review, never a guess)."""


def money(x: float) -> float:
    return float(Decimal(str(x)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def days_between(received: date, purchased: date) -> int:
    d = (received - purchased).days
    if d < 0:
        raise CalcError(f"purchase date {purchased} is after the request date {received}")
    return d


def window_status(policy: Policy, reason: str, customer_tier: str, days: int) -> tuple[str, int]:
    """Return ('within' | 'grace' | 'outside', window_days)."""
    br = policy.business_rules
    window = br.windows_days.get(reason, br.windows_days["other"])
    if days <= window:
        return "within", window
    if customer_tier == "gold" and reason != "changed_mind" and days <= window + br.gold_grace_days:
        return "grace", window
    return "outside", window


def refundable_max(total: float, refunded_so_far: float) -> float:
    return max(0.0, money(total - refunded_so_far))


def prorated_refund(fee: Optional[float], period_days: Optional[int], days_used: Optional[int]) -> float:
    if fee is None or period_days is None or days_used is None:
        raise CalcError("prorated refund needs plan fee, billing period days and days used")
    if period_days <= 0 or days_used < 0 or days_used > period_days:
        raise CalcError(f"days_used={days_used} is outside the billing period of {period_days} days")
    return money(fee * (period_days - days_used) / period_days)
