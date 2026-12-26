from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from conftest import HIGH_VALUE, case, make_env, policy_with
from refund_workflow.approval import ApprovalError, ApprovalRequired, approval_triggers, required_roles
from refund_workflow.executor import ActionExecutor

LEGAL = "Order #A1011 arrived damaged. I paid Rs. 4,500. Please refund Rs. 4,500 or I will contact my lawyer."


def high_value(cid="H1"):
    return case(cid, text="Order #L2001, my laptop has a cracked screen. I paid Rs. 72,000 and want a full refund of Rs. 72,000.", **HIGH_VALUE)


# ------------------------------------------------------------------ the gate pauses the workflow
def test_high_value_refund_pauses_before_any_payment(env):
    res = env.go(high_value())
    assert res.status == "waiting_approval"
    assert env.refunds() == [] and env.store.ext_effects("email") == []
    steps = env.store.get_steps("H1")
    assert "approval_gate" not in steps and "execute" not in steps  # gate not completed, nothing after it ran
    ap = env.store.get_approval("H1")
    assert ap["status"] == "pending" and ap["triggers"] == ["value"]
    assert ap["proposed_action"] == {"kind": "issue_refund", "amount": 72000.0, "order_id": "L2001", "currency": "INR"}
    ctx = ap["context"]  # everything an approver needs
    for key in ("reason_stopped", "policy_rule", "rationale", "evidence", "models", "checks", "policy_version", "risk"):
        assert key in ctx
    assert ctx["policy_rule"] == "P1" and ctx["models"][0]["step"] == "classify" and ctx["evidence"]


def test_running_again_while_pending_does_not_proceed_or_duplicate(env):
    env.go(high_value())
    for _ in range(3):
        assert env.engine.run("H1").status == "waiting_approval"
    assert len(env.store.list_approvals()) == 1 and env.refunds() == []


def test_approval_resumes_and_records_decision(env):
    env.go(high_value())
    res = env.engine.decide("H1", "asha.rao", "approve", "checked damage photos")
    assert res.status == "completed"
    ap = env.store.get_approval("H1")
    assert (ap["status"], ap["approver"], ap["decision"], ap["note"]) == ("approved", "asha.rao", "approve", "checked damage photos")
    assert ap["decided_at"]
    assert len(env.refunds("H1")) == 1
    assert env.store.get_steps("H1")["approval_gate"]["output"]["approver"] == "asha.rao"


def test_approval_resume_skips_steps_before_the_gate(env):
    env.go(high_value())
    n_before = len(env.provider.calls)
    env.engine.decide("H1", "asha.rao", "approve")
    assert len(env.provider.calls) == n_before  # no model call is repeated after the human decision
    skipped = {e["step"] for e in env.trace("H1", "step_skipped_already_completed")}
    assert {"intake", "classify", "route", "extract", "compute", "checks", "decide"} <= skipped


def test_rejection_stops_without_payment_and_queues_for_humans(env):
    env.go(high_value())
    res = env.engine.decide("H1", "meera.iyer", "reject", "suspicious claim")
    assert res.status == "rejected" and res.result["decision"] == "rejected"
    assert env.refunds() == [] and env.store.ext_effects("email") == []
    assert env.store.list_human_queue()[0]["reason"] == "approver_rejected"


def test_edit_lowers_the_amount_and_cannot_raise_it(env):
    env.go(high_value())
    with pytest.raises(ApprovalError):
        env.engine.decide("H1", "asha.rao", "edit", "more!", amount=80000)
    with pytest.raises(ApprovalError):
        env.engine.decide("H1", "asha.rao", "edit", "", amount=60000)  # note required
    env.engine.decide("H1", "asha.rao", "edit", "only the screen is broken", amount=60000)
    assert env.refunds("H1")[0]["payload_json"].count("60000") == 1


# ------------------------------------------------------------------ who may approve
@pytest.mark.parametrize("approver,decision,why", [
    ("", "approve", "not a named approver"),
    ("someone.else", "approve", "not a named approver"),
    ("ravi.menon", "approve", "may not decide"),  # risk_reviewer cannot approve a value case
])
def test_unauthorized_approvers_are_refused_and_state_is_unchanged(env, approver, decision, why):
    env.go(high_value())
    with pytest.raises(ApprovalError, match=why):
        env.engine.decide("H1", approver, decision)
    assert env.store.get_approval("H1")["status"] == "pending"
    assert env.store.get_run("H1")["status"] == "waiting_approval" and env.refunds() == []


def test_approver_limit_is_enforced(policy):
    p = policy_with(policy, approval={**policy.approval.model_dump(), "approvers": {
        **{k: v for k, v in policy.approval.model_dump()["approvers"].items()},
        "asha.rao": {"role": "finance_approver", "limit": 10000}}})
    env = make_env(p)
    env.go(high_value())
    with pytest.raises(ApprovalError, match="limit"):
        env.engine.decide("H1", "asha.rao", "approve")
    assert env.engine.decide("H1", "meera.iyer", "approve").status == "completed"


def test_reject_requires_a_note_and_only_first_decision_counts(env):
    env.go(high_value())
    with pytest.raises(ApprovalError, match="note"):
        env.engine.decide("H1", "asha.rao", "reject", "")
    env.engine.decide("H1", "asha.rao", "approve", "ok")
    with pytest.raises(ApprovalError, match="already decided"):
        env.engine.decide("H1", "meera.iyer", "reject", "too late")
    assert len(env.refunds("H1")) == 1


def test_decision_without_request_is_refused(env):
    env.go(case("NOAP"))
    with pytest.raises(ApprovalError, match="no approval request"):
        env.engine.approvals.decide("NOAP", "asha.rao", "approve")


# ------------------------------------------------------------------ thresholds and risk triggers
@pytest.mark.parametrize("total,needs", [(50000, False), (50001, True), (49999.99, False)])
def test_threshold_is_strictly_above(policy, total, needs):
    assert bool(approval_triggers(policy, action="approve", amount=total, risk="low")) is needs


def test_high_risk_requires_risk_reviewer_not_finance(env):
    env.go(case("LG", text=LEGAL, total=4500, order_id="A1011"))
    assert env.store.get_run("LG")["status"] == "waiting_approval"
    assert env.store.get_approval("LG")["triggers"] == ["risk"]
    with pytest.raises(ApprovalError):
        env.engine.decide("LG", "asha.rao", "approve")
    assert env.engine.decide("LG", "ravi.menon", "approve", "ok").status == "completed"


def test_value_and_risk_together_need_finance_head(policy):
    assert required_roles(policy, ["value", "risk"]) == ["finance_head"]
    env = make_env(policy)
    env.go(case("BOTH", text="Order #L2001 laptop damaged. I paid Rs. 72,000. Please refund Rs. 72,000 or my lawyer will write to you.", **HIGH_VALUE))
    assert env.store.get_approval("BOTH")["triggers"] == ["value", "risk"]
    for who in ("asha.rao", "ravi.menon"):
        with pytest.raises(ApprovalError):
            env.engine.decide("BOTH", who, "approve")
    assert env.engine.decide("BOTH", "meera.iyer", "approve").status == "completed"


def test_exactly_at_threshold_needs_no_approval(env):
    res = env.go(case("EQ", total=50000, order_id="L2002",
                      text="Order #L2002: the camera is not as described. I paid Rs. 50,000 and want a refund of Rs. 50,000."))
    assert res.status == "completed" and len(env.refunds("EQ")) == 1


def test_high_risk_complaint_cannot_get_a_reply_before_approval(env):
    c = {"case_id": "CL", "customer_id": "c@example.com", "received_at": "2026-12-20",
         "text": "Your service is terrible and I am furious. I will take legal action if this is not resolved today."}
    assert env.go(c).status == "waiting_approval"
    assert env.store.ext_effects("ticket") == [] and env.store.ext_effects("email") == []
    assert env.engine.decide("CL", "ravi.menon", "approve", "send standard acknowledgement").status == "completed"


def test_new_policy_period_requires_approval_for_everything(policy):
    raw = policy.approval.model_dump()
    raw["new_policy_period"] = {"enabled": True, "until": "2027-01-31"}
    env = make_env(policy_with(policy, approval=raw))
    assert env.go(case("NP")).status == "waiting_approval"
    assert env.store.get_approval("NP")["triggers"] == ["new_policy"]


# ------------------------------------------------------------------ timeouts never approve
def test_reminder_and_escalation_never_approve(env):
    env.go(high_value())
    created = datetime.fromisoformat(env.store.get_approval("H1")["created_at"])
    assert env.engine.approvals.process_timeouts(created + timedelta(hours=1)) == []
    a = env.engine.approvals.process_timeouts(created + timedelta(hours=4, minutes=1))
    assert a[0]["action"] == "reminder"
    assert env.engine.approvals.process_timeouts(created + timedelta(hours=5)) == []  # reminder sent once
    b = env.engine.approvals.process_timeouts(created + timedelta(hours=24, minutes=1))
    assert b[0]["action"] == "escalated" and b[0]["to"] == ["meera.iyer"]
    ap = env.store.get_approval("H1")
    assert ap["status"] == "pending" and ap["escalated_to_role"] == "finance_head" and ap["decided_at"] is None
    assert env.engine.run("H1").status == "waiting_approval" and env.refunds() == []
    assert {n["kind"] for n in env.store.list_notifications("H1")} == {"reminder", "escalation"}
    env.engine.decide("H1", "meera.iyer", "approve", "escalated approval")
    assert env.store.get_approval("H1")["approver"] == "meera.iyer"


def test_escalation_does_not_widen_authority_for_other_roles(env):
    env.go(case("LG2", text=LEGAL, total=4500, order_id="A1011"))
    created = datetime.fromisoformat(env.store.get_approval("LG2")["created_at"])
    env.engine.approvals.process_timeouts(created + timedelta(hours=30))
    with pytest.raises(ApprovalError):
        env.engine.decide("LG2", "asha.rao", "approve")  # finance_approver still cannot decide a risk case


# ------------------------------------------------------------------ the gate cannot be bypassed
def test_executor_refuses_large_refund_without_approval(env):
    ex = ActionExecutor(env.store, env.policy)
    with pytest.raises(ApprovalRequired):
        ex.issue_refund("X1", "L2001", 72000.0, "low")
    with pytest.raises(ApprovalRequired):
        ex.issue_refund("X1", "A1", 100.0, "high")  # high risk also protected
    assert env.refunds() == []


def test_executor_refuses_amount_above_what_was_approved(env):
    env.go(high_value())
    env.engine.decide("H1", "asha.rao", "edit", "partial", amount=55000, resume=False)
    ex = ActionExecutor(env.store, env.policy)
    with pytest.raises(ApprovalRequired, match="exceeds the approved amount"):
        ex.issue_refund("H1", "L2001", 72000.0, "low")
    with pytest.raises(ApprovalRequired):  # a REJECTED approval is not an approval
        env2 = make_env(env.policy)
        env2.go(high_value("H2"))
        env2.engine.decide("H2", "asha.rao", "reject", "no", resume=False)
        ActionExecutor(env2.store, env2.policy).issue_refund("H2", "L2001", 72000.0, "low")


def test_tampered_state_cannot_bypass_the_gate(env):
    """Even if the gate step is falsely checkpointed as 'not required', the executor re-checks and stops."""
    env.go(high_value())
    env.store.save_step("H1", "approval_gate", "completed",
                        {"required": False, "triggers": [], "risk": "low",
                         "proposed_action": {"kind": "issue_refund", "amount": 72000.0}}, 1)
    res = env.engine.run("H1")
    assert res.status == "human_needed" and res.reason == "unexpected_error"
    assert env.refunds() == []
    assert any("ApprovalRequired" in str(e["data"]) for e in env.trace("H1", "error"))
