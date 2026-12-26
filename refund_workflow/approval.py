"""Human approval: requirements, authorization, decisions, reminders/escalation.

Rules enforced here (and re-checked by the action executor):
  * a refund above `approval.value_threshold`, any high-risk case, and (optionally) every action during
    the new-policy period needs a NAMED approver whose role is allowed for ALL triggers and whose limit
    covers the amount;
  * only a pending approval can be decided; the first decision wins;
  * a timeout never approves: it only sends a reminder (4h) and escalates to the finance head (24h).
"""
from __future__ import annotations

from datetime import date, datetime, timezone
from typing import Any, Optional

from .config import Policy
from .store import Store


class ApprovalError(Exception):
    pass


class ApprovalRequired(Exception):
    """Raised by the executor when a protected action is attempted without a valid approval."""


def approval_triggers(policy: Policy, *, action: str, amount: float, risk: str, today: Optional[date] = None) -> list[str]:
    cfg = policy.approval
    triggers: list[str] = []
    if action == "approve" and amount > cfg.value_threshold:
        triggers.append("value")
    if cfg.high_risk_requires_approval and risk == "high":
        triggers.append("risk")
    npp = cfg.new_policy_period
    if npp.enabled and action == "approve" and amount > 0:
        today = today or date.today()
        if today <= date.fromisoformat(npp.until):
            triggers.append("new_policy")
    return triggers


def required_roles(policy: Policy, triggers: list[str]) -> list[str]:
    sets = [set(policy.approval.roles_for[t]) for t in triggers]
    roles = set.intersection(*sets) if sets else set()
    if not roles:
        raise ApprovalError(f"No single role satisfies all approval triggers {triggers}")
    return sorted(roles)


class ApprovalService:
    def __init__(self, store: Store, policy: Policy):
        self.store, self.policy = store, policy

    def _segment(self, case_id: str) -> int:
        run = self.store.get_run(case_id)
        return run["segment"] if run else 0

    def request(self, case_id: str, proposed_action: dict, context: dict, triggers: list[str]) -> dict[str, Any]:
        roles = required_roles(self.policy, triggers)
        created = self.store.create_approval({
            "case_id": case_id, "approval_id": f"APR-{case_id}", "required_roles": roles, "triggers": triggers,
            "proposed_action": proposed_action, "context": context})
        if created:
            self.store.add_trace(case_id, self._segment(case_id), "approval_requested", "approval_gate",
                                 {"triggers": triggers, "required_roles": roles, "proposed_action": proposed_action})
        return self.store.get_approval(case_id)  # type: ignore[return-value]

    def authorize(self, approval: dict, approver: str, amount: float) -> None:
        directory = self.policy.approval.approvers
        who = directory.get(approver or "")
        if not who:
            raise ApprovalError(f"'{approver}' is not a named approver in the approver directory")
        allowed = set(approval["required_roles"])
        if approval.get("escalated_to_role"):
            allowed.add(approval["escalated_to_role"])
        if who.role not in allowed:
            raise ApprovalError(f"role '{who.role}' of {approver} may not decide this case (needs one of {sorted(allowed)})")
        if who.limit is not None and amount > who.limit:
            raise ApprovalError(f"{approver} has an approval limit of {who.limit:.0f}; case amount is {amount:.2f}")

    def decide(self, case_id: str, approver: str, decision: str, note: str = "",
               amount: Optional[float] = None) -> dict[str, Any]:
        if decision not in ("approve", "reject", "edit"):
            raise ApprovalError("decision must be approve, reject or edit")
        approval = self.store.get_approval(case_id)
        if not approval:
            raise ApprovalError(f"no approval request exists for case {case_id}")
        if approval["status"] != "pending":
            raise ApprovalError(f"approval for {case_id} was already decided ({approval['status']} by {approval['approver']})")
        proposed = dict(approval["proposed_action"])
        proposed_amount = float(proposed.get("amount") or 0.0)
        final_amount = proposed_amount
        if decision == "edit":
            if amount is None or amount <= 0 or amount > proposed_amount:
                raise ApprovalError("edit needs an --amount greater than 0 and not above the proposed amount")
            final_amount = amount
        if decision in ("reject", "edit") and not note.strip():
            raise ApprovalError(f"a note is required for '{decision}'")
        self.authorize(approval, approver, final_amount if decision != "reject" else 0.0)
        if decision == "edit":
            proposed["original_amount"] = proposed_amount
            proposed["amount"] = final_amount
        status = "rejected" if decision == "reject" else "approved"
        ok = self.store.decide_approval(case_id, status, decision, approver, note,
                                        proposed if decision == "edit" else None)
        if not ok:
            raise ApprovalError(f"approval for {case_id} was decided concurrently")
        rec = self.store.get_approval(case_id)
        self.store.add_trace(case_id, self._segment(case_id), "approval_decided", "approval_gate",
                             {"approver": approver, "decision": decision, "note": note, "amount": final_amount,
                              "decided_at": rec["decided_at"]})  # type: ignore[index]
        return rec  # type: ignore[return-value]

    def process_timeouts(self, now: Optional[datetime] = None) -> list[dict[str, Any]]:
        """Reminders/escalations only. NEVER approves or rejects."""
        cfg = self.policy.approval
        now = now or datetime.now(timezone.utc)
        actions: list[dict[str, Any]] = []
        for ap in self.store.list_approvals("pending"):
            age_h = (now - datetime.fromisoformat(ap["created_at"])).total_seconds() / 3600
            case_id = ap["case_id"]
            if age_h >= cfg.escalate_after_hours and not ap["escalated_at"]:
                self.store.update_approval(case_id, escalated_at=now.isoformat(), escalated_to_role=cfg.escalation_role)
                heads = [n for n, a in cfg.approvers.items() if a.role == cfg.escalation_role]
                for h in heads:
                    self.store.add_notification(case_id, "escalation", h,
                                                f"Approval for {case_id} pending {age_h:.1f}h; escalated to {cfg.escalation_role}.")
                self.store.add_trace(case_id, self._segment(case_id), "approval_escalated", "approval_gate",
                                     {"age_hours": round(age_h, 2), "to_role": cfg.escalation_role})
                actions.append({"case_id": case_id, "action": "escalated", "to": heads})
            elif age_h >= cfg.reminder_after_hours and not ap["reminder_sent_at"]:
                self.store.update_approval(case_id, reminder_sent_at=now.isoformat())
                targets = [n for n, a in cfg.approvers.items() if a.role in ap["required_roles"]]
                for t in targets:
                    self.store.add_notification(case_id, "reminder", t,
                                                f"Approval for {case_id} has been pending for {age_h:.1f}h.")
                self.store.add_trace(case_id, self._segment(case_id), "approval_reminder", "approval_gate",
                                     {"age_hours": round(age_h, 2), "to": targets})
                actions.append({"case_id": case_id, "action": "reminder", "to": targets})
        return actions
