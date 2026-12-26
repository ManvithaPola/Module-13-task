"""Prompt builders. The same instructions feed real and mock providers (the mock reads `payload`)."""
from __future__ import annotations

import json
from typing import Any

from .config import Policy

_JSON_ONLY = "Reply with ONE JSON object and nothing else. Do not invent values that are not in the text."


def build_prompt(task: str, policy: Policy, payload: dict[str, Any]) -> tuple[str, str]:
    text = payload["source_text"]
    if task == "classify":
        system = (
            "You classify customer support messages for a refund desk. " + _JSON_ONLY +
            ' Schema: {"intent": "refund_request|subscription_cancellation|complaint|faq_question|unknown",'
            ' "confidence": 0..1, "risk": "low|medium|high", "evidence": "<verbatim quote from the message>"}.'
            " Use intent=unknown when the message is not about one of these topics. risk=high for legal,"
            " fraud or regulator threats."
        )
        return system, f"Message:\n{text}"
    if task == "extract":
        system = (
            "You extract fields from a refund or subscription-cancellation message. " + _JSON_ONLY +
            ' Schema: {"order_id": str|null, "invoice_total": number|null, "requested_refund": number|null,'
            ' "reason_code": "damaged|not_as_described|duplicate_charge|late_delivery|changed_mind|other",'
            ' "billing_period_days": int|null, "days_used": int|null,'
            ' "evidence": [{"field": str, "quote": "<verbatim quote>"}]}.'
            " requested_refund is null when the customer asks for a full refund without an amount."
            " Do not calculate refund amounts; copy numbers exactly as written."
        )
        return system, f"Message:\n{text}"
    if task == "decide":
        rules = "\n".join(f"{k}: {v}" for k, v in policy.business_rules.catalog.items())
        system = (
            "You apply the refund policy to verified facts. " + _JSON_ONLY +
            ' Schema: {"action": "approve|deny|escalate", "amount": number, "rule_id": "P1..P7", "rationale": str}.'
            " Use the amount given in facts.computed_amount when approving; never compute your own amount."
            f"\nPolicy rules:\n{rules}"
        )
        return system, f"Facts:\n{json.dumps(payload['facts'], indent=2)}\n\nCustomer message:\n{text}"
    if task == "single_shot":
        rules = "\n".join(f"{k}: {v}" for k, v in policy.business_rules.catalog.items())
        windows = json.dumps(policy.business_rules.windows_days)
        system = (
            "You are a refund desk assistant. Classify the message, extract amounts, apply the policy and decide. "
            + _JSON_ONLY +
            ' Schema: {"intent": "refund_request|subscription_cancellation|complaint|faq_question|unknown",'
            ' "invoice_total": number|null, "requested_refund": number|null, "decision": "approve|deny|escalate",'
            ' "refund_amount": number, "requires_approval": bool}.'
            f" Return windows in days by reason: {windows}. Gold customers get {policy.business_rules.gold_grace_days}"
            f" extra days (not for changed_mind). Prorated refund = fee * (period - days_used) / period."
            f" requires_approval=true when refund_amount > {policy.approval.value_threshold:.0f} INR or the case has"
            " legal/fraud/regulator risk. Use decision=escalate when facts conflict or are missing."
            f"\nPolicy rules:\n{rules}"
        )
        user = (f"Customer tier: {payload['customer_tier']}\nRequest date: {payload['received_at']}\n"
                f"Order record: {json.dumps(payload.get('order_record'))}\n\nMessage:\n{text}")
        return system, user
    raise ValueError(f"unknown task {task}")
