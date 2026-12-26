"""Side-effecting actions (simulated payment gateway, email, ticketing) guarded by idempotency keys.

The executor re-derives the approval requirement itself and refuses to act without a valid, named
approval, so a bug or tampered state in the workflow cannot bypass the gate.
"""
from __future__ import annotations

import hashlib
from typing import Any, Optional

from .approval import ApprovalRequired, approval_triggers
from .config import Policy
from .store import Store

FAQ_ANSWERS = [
    (r"deliver|shipping time|how long", "Standard delivery takes 3-5 business days within India."),
    (r"international|abroad|overseas", "We currently ship only within India."),
    (r"refund polic|return polic", "Refunds are available within 15-60 days depending on the reason; see the returns page."),
    (r"invoice|receipt", "Invoices can be downloaded from My Orders > Invoice."),
]
FAQ_DEFAULT = "Thanks for your question. A support agent will follow up shortly."


def faq_answer(text: str) -> str:
    import re

    for pattern, answer in FAQ_ANSWERS:
        if re.search(pattern, text, re.IGNORECASE):
            return answer
    return FAQ_DEFAULT


def _id(prefix: str, key: str) -> str:
    return f"{prefix}-{hashlib.sha256(key.encode()).hexdigest()[:10].upper()}"


class ActionExecutor:
    def __init__(self, store: Store, policy: Policy):
        self.store, self.policy = store, policy

    def _require_approval_if_needed(self, case_id: str, action: str, amount: float, risk: str) -> Optional[dict]:
        triggers = approval_triggers(self.policy, action=action, amount=amount, risk=risk)
        if not triggers:
            return None
        ap = self.store.get_approval(case_id)
        if not ap or ap["status"] != "approved" or not ap.get("approver"):
            raise ApprovalRequired(f"case {case_id}: {triggers} approval is required before this action")
        if float(ap["proposed_action"].get("amount") or 0.0) < amount - 0.005:
            raise ApprovalRequired(f"case {case_id}: amount {amount} exceeds the approved amount")
        return ap

    def issue_refund(self, case_id: str, order_id: str, amount: float, risk: str) -> tuple[dict[str, Any], bool]:
        self._require_approval_if_needed(case_id, "approve", amount, risk)
        key = f"refund:{case_id}:{order_id}"
        payload = {"order_id": order_id, "amount": amount, "currency": self.policy.policy.currency}
        return self.store.ext_call("refund", key, payload,
                                   lambda: {"refund_id": _id("RF", key), "status": "issued", **payload})

    def create_ticket(self, case_id: str, summary: str, risk: str) -> tuple[dict[str, Any], bool]:
        self._require_approval_if_needed(case_id, "ticket", 0.0, risk)
        key = f"ticket:{case_id}"
        payload = {"summary": summary, "priority": "high" if risk == "high" else "normal"}
        return self.store.ext_call("ticket", key, payload, lambda: {"ticket_id": _id("TK", key), **payload})

    def send_email(self, case_id: str, kind: str, to: str, body: str, risk: str, amount: float = 0.0) -> tuple[dict[str, Any], bool]:
        # Customer emails are irreversible: high-risk cases need the approved record as well.
        self._require_approval_if_needed(case_id, "email", amount, risk)
        key = f"email:{case_id}:{kind}"
        payload = {"to": to, "kind": kind, "body": body}
        return self.store.ext_call("email", key, payload, lambda: {"message_id": _id("EM", key), "status": "sent"})
