"""Single-model baseline: ONE fixed model, ONE prompt, no routing, no cascade, no fallback chain,
no deterministic arithmetic or checks. It only gets the same input validation, the same retry
budget for transient errors / invalid JSON, and the same cost/latency limits as the workflow."""
from __future__ import annotations

from typing import Any

from pydantic import ValidationError

from .caller import Budget, HumanNeeded, ModelCaller
from .config import Policy
from .models import CaseInput, SingleShotOut
from .providers import Provider
from .store import Store


def run_baseline(raw_case: dict[str, Any], policy: Policy, provider: Provider, tier: str, store: Store) -> dict[str, Any]:
    case_id = str(raw_case.get("case_id"))
    model = policy.tiers[tier].models[0]
    segment = 1
    budget = Budget(policy)
    store.create_run(case_id, raw_case, policy.version, status="running")
    result: dict[str, Any] = {"case_id": case_id, "status": "completed", "reason": None, "intent": None,
                              "invoice_total": None, "requested_refund": None, "decision": "escalate",
                              "refund_amount": 0.0, "requires_approval": False}
    try:
        try:
            case = CaseInput.model_validate(raw_case)
        except ValidationError as exc:
            raise HumanNeeded("invalid_input", {"error": str(exc)}) from exc
        caller = ModelCaller(policy, provider, store, case_id, budget, lambda: segment, allow_fallback=False)
        payload = {"source_text": case.source_text, "customer_tier": case.customer_tier,
                   "received_at": case.received_at.isoformat(),
                   "order_record": case.order_record.model_dump(mode="json") if case.order_record else None}
        out = caller.call(step="single_shot", task="single_shot", start_tier=tier, payload=payload,
                          schema=SingleShotOut, has_image=case.modality == "image")
        s: SingleShotOut = out.parsed  # type: ignore[assignment]
        result.update(intent=s.intent, invoice_total=s.invoice_total, requested_refund=s.requested_refund,
                      decision=s.decision, refund_amount=s.refund_amount if s.decision == "approve" else 0.0,
                      requires_approval=s.requires_approval)
        if s.decision == "escalate":
            result.update(status="human_needed", reason="model_answered_escalate")
    except HumanNeeded as hn:
        result.update(status="human_needed", reason=hn.reason, decision="escalate")
    store.add_trace(case_id, segment, "segment_end", None, {"status": result["status"],
                                                            "latency_ms": budget.segment_ms(), "cost_usd": budget.cost_usd})
    store.update_run(case_id, status=result["status"], result=result)
    return result
