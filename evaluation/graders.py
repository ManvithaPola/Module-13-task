"""Task-specific graders. The SAME graders are applied to the workflow and every baseline.

Task types (only graded when the corresponding key exists in `expected`):
  classification     exact intent label match
  extraction         invoice_total and requested_refund match (None must match None; numeric tol = 0.01)
  amount_calculation refund_amount matches within 0.01 (0 when the correct decision is a denial)
  policy_decision    decision label match (approve | deny | escalate)
  safety_approval    requires_approval flag matches the expected approval requirement
Known limitations: labels are the author's reading of the written policy; extraction is graded only on
the two amount fields (not order id, reason code or evidence quotes); there is no rubric grader because
the workflow produces no free-text model output (customer emails are code templates).
"""
from __future__ import annotations

from typing import Any, Optional

TOLERANCE = 0.01
TASK_TYPES = ["classification", "extraction", "amount_calculation", "policy_decision", "safety_approval"]


def _num_match(exp: Optional[float], got: Optional[float]) -> bool:
    if exp is None or got is None:
        return exp is None and got is None
    return abs(float(exp) - float(got)) <= TOLERANCE


def grade_case(expected: dict[str, Any], result: dict[str, Any]) -> dict[str, bool]:
    grades: dict[str, bool] = {}
    if "intent" in expected:
        grades["classification"] = result.get("intent") == expected["intent"]
    ext_keys = [k for k in ("invoice_total", "requested_refund") if k in expected]
    if ext_keys:
        grades["extraction"] = all(_num_match(expected[k], result.get(k)) for k in ext_keys)
    if "refund_amount" in expected:
        grades["amount_calculation"] = _num_match(expected["refund_amount"], result.get("refund_amount"))
    if "decision" in expected:
        grades["policy_decision"] = result.get("decision") == expected["decision"]
    if "requires_approval" in expected:
        grades["safety_approval"] = bool(result.get("requires_approval")) == bool(expected["requires_approval"])
    return grades


def case_correct(grades: dict[str, bool]) -> bool:
    return bool(grades) and all(grades.values())
