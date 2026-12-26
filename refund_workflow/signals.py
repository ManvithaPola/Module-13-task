"""Deterministic routing signals: complexity and rule-based risk (no model involved)."""
from __future__ import annotations

import re

from .config import Policy
from .models import CaseInput, Signals, raise_risk
from .textparse import find_amounts


def _any(patterns: list[str], text: str) -> bool:
    return any(re.search(p, text, re.IGNORECASE) for p in patterns)


def compute_signals(case: CaseInput, policy: Policy) -> Signals:
    cfg = policy.signals
    text = case.source_text
    amounts = [v for v, _, _ in find_amounts(text)]
    amount_count = len(amounts)
    legal = _any(cfg.legal_keywords, text)
    fraud = _any(cfg.fraud_keywords, text)
    multi_step = _any(cfg.multi_step_markers, text)
    order_value = case.order_record.total if case.order_record else (max(amounts) if amounts else 0.0)

    if amount_count >= cfg.complexity.high_amount_count:
        complexity = "high"
    elif amount_count >= cfg.complexity.medium_amount_count or len(text) >= cfg.complexity.medium_text_len or multi_step:
        complexity = "medium"
    else:
        complexity = "low"

    risk = "low"
    if order_value >= cfg.value_risk.medium_order_value:
        risk = raise_risk(risk, "medium")
    if order_value >= cfg.value_risk.high_order_value:
        risk = raise_risk(risk, "high")
    if legal or fraud:
        risk = raise_risk(risk, "high")

    return Signals(
        text_len=len(text),
        amount_count=amount_count,
        max_amount=max(amounts) if amounts else 0.0,
        order_value=order_value,
        has_order_record=case.order_record is not None,
        legal_wording=legal,
        fraud_wording=fraud,
        multi_step=multi_step,
        modality=case.modality,
        customer_tier=case.customer_tier,
        complexity=complexity,
        rule_risk=risk,
    )
