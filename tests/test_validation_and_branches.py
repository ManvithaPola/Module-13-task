from __future__ import annotations

import pytest

from conftest import case
from refund_workflow import calc
from refund_workflow.mock_provider import Fault

SUB_TEXT = ("I want to cancel my subscription #SUB-5001. I was billed Rs. 1,200 for a 30-day plan and used it for only "
            "12 days. Please refund the unused days.")


# ------------------------------------------------------------------ calculations (code, not models)
def test_money_and_proration_are_exact():
    assert calc.prorated_refund(1200, 30, 12) == 720.0
    assert calc.prorated_refund(9990, 365, 100) == 7253.01  # 9990 * 265 / 365 = 7253.0137...
    assert calc.prorated_refund(60000, 365, 30) == 55068.49
    assert calc.money(2.675) == 2.68  # half-up, not binary float rounding
    with pytest.raises(calc.CalcError):
        calc.prorated_refund(1200, 30, 31)
    with pytest.raises(calc.CalcError):
        calc.prorated_refund(None, 30, 1)


@pytest.mark.parametrize("reason,tier,days,expected", [
    ("damaged", "standard", 60, "within"), ("damaged", "standard", 61, "outside"),
    ("changed_mind", "standard", 15, "within"), ("changed_mind", "standard", 16, "outside"),
    ("late_delivery", "gold", 38, "grace"), ("late_delivery", "standard", 38, "outside"),
    ("changed_mind", "gold", 20, "outside"), ("late_delivery", "gold", 46, "outside"),
])
def test_window_status(policy, reason, tier, days, expected):
    assert calc.window_status(policy, reason, tier, days)[0] == expected


# ------------------------------------------------------------------ happy path and deterministic decisions
def test_simple_refund_end_to_end(env):
    res = env.go(case("T1"))
    assert res.status == "completed"
    assert (res.result["decision"], res.result["refund_amount"], res.result["requires_approval"]) == ("approve", 1299.0, False)
    assert len(env.refunds("T1")) == 1
    steps = env.store.get_steps("T1")
    assert list(steps) and all(s["status"] in ("completed", "skipped") for s in steps.values())


def test_refund_outside_window_is_denied_and_nothing_is_paid(env):
    res = env.go(case("T2", days=75))
    assert res.result["decision"] == "deny" and res.result["refund_amount"] == 0.0
    assert env.refunds("T2") == []
    assert env.store.ext_effects("email")  # denial email sent


def test_amount_is_computed_by_code_and_clamped_to_refundable(env):
    res = env.go(case("T3", total=4000, refunded=1000.0, text="Order #A1001 is defective. I paid Rs. 4,000 and I need a full refund."))
    assert res.result["refund_amount"] == 3000.0
    res = env.go(case("T4", total=5000, text="Order #A1001 arrived broken. I paid Rs. 5,000 and I want a refund of Rs. 6,000."))
    assert res.result["refund_amount"] == 5000.0


def test_nothing_left_to_refund_is_denied(env):
    res = env.go(case("T5", total=1500, refunded=1500.0))
    assert res.result["decision"] == "deny"


def test_subscription_proration_uses_code_arithmetic(env):
    res = env.go(case("S1", text=SUB_TEXT, total=1200, order_id="SUB-5001", days=12))
    assert res.result["intent"] == "subscription_cancellation"
    assert res.result["refund_amount"] == 720.0
    assert [d["data"]["tier"] for d in env.trace("S1", "routing_decision")][1] == "medium"  # R4


def test_gold_grace_zone_needs_large_tier(env):
    text = "Order #A1013 was delivered very late, I was charged Rs. 1,999. Please refund Rs. 1,999."
    res = env.go(case("G1", text=text, total=1999, days=38, tier="gold", order_id="A1013"))
    assert res.result["decision"] == "approve"
    decide_route = [d["data"] for d in env.trace("G1", "routing_decision") if d["data"]["stage"] == "decide"][0]
    assert (decide_route["tier"], decide_route["rule_id"]) == ("large", "R3-grace-zone")


def test_prior_remedy_text_is_denied_by_decide_model(env):
    text = ("Order #A1015 arrived damaged and I paid Rs. 2,300. I received the replacement yesterday, but I still want "
            "a refund of Rs. 2,300 as well.")
    res = env.go(case("P1", text=text, total=2300, order_id="A1015"))
    assert res.result["decision"] == "deny"


def test_complaint_branch_creates_ticket_and_skips_refund_steps(env):
    res = env.go({"case_id": "C1", "customer_id": "c@example.com", "received_at": "2026-12-20",
                  "text": "The delivery person was rude and left my package outside. This is unacceptable and I am very disappointed."})
    assert res.status == "completed" and res.result["intent"] == "complaint"
    assert env.store.get_steps("C1")["extract"]["status"] == "skipped"
    assert len(env.store.ext_effects("ticket")) == 1 and env.refunds() == []


def test_faq_branch_answers_without_side_effects_on_money(env):
    res = env.go({"case_id": "F1", "customer_id": "c@example.com", "received_at": "2026-12-20",
                  "text": "How long does delivery take to Pune?"})
    assert res.status == "completed" and res.result["intent"] == "faq_question"
    assert env.refunds() == [] and env.store.ext_effects("ticket") == []
    assert "3-5 business days" in env.store.ext_effects("email")[0]["payload_json"]


def test_image_case_routes_to_vision(env):
    c = case("V1", text="Item arrived damaged, please refund. Invoice attached.", total=3400, order_id="A2001", days=6,
             modality="image", image_text="INVOICE #A2001  Item: speaker  TOTAL: Rs. 3,400")
    res = env.go(c)
    assert res.result["refund_amount"] == 3400.0
    assert {d["data"]["tier"] for d in env.trace("V1", "routing_decision") if d["data"]["stage"] != "decide"} == {"vision"}


# ------------------------------------------------------------------ failure paths: bad input / evidence
def test_invalid_input_goes_to_human_queue(env):
    res = env.go({"case_id": "BAD1", "customer_id": "c", "received_at": "2026-12-20", "text": "   "})
    assert (res.status, res.reason) == ("human_needed", "invalid_input")
    assert env.provider.calls == []  # no model is called for invalid input
    assert env.store.list_human_queue()[0]["case_id"] == "BAD1"


def test_unknown_intent_is_never_guessed(env):
    res = env.go({"case_id": "U1", "customer_id": "c", "received_at": "2026-12-20", "text": "asdf qwerty 123 zxcv"})
    assert (res.status, res.reason, res.result["decision"]) == ("human_needed", "unknown_intent", "escalate")
    assert env.store.get_steps("U1").get("execute") is None


def test_missing_order_record_is_human_review(env):
    res = env.go(case("M1", order=False))
    assert (res.status, res.reason) == ("human_needed", "missing_evidence")
    assert env.refunds() == []


def test_conflicting_evidence_is_human_review(env):
    c = case("CF1", total=2600, text="Order #A1001 arrived damaged. I paid Rs. 2,000 and want a refund of Rs. 2,000.")
    res = env.go(c)
    assert (res.status, res.reason) == ("human_needed", "conflicting_evidence")
    assert env.refunds() == []


def test_missing_fields_for_exact_calculation_is_human_review(env):
    text = "Please cancel my subscription #SUB-5004 effective today. I do not want a refund, just stop the billing."
    res = env.go(case("S4", text=text, total=499, order_id="SUB-5004"))
    assert (res.status, res.reason) == ("human_needed", "invalid_or_missing_fields")


# ------------------------------------------------------------------ valid JSON is not proof of correctness
def test_valid_json_with_ungrounded_amount_is_rejected_and_escalated(policy):
    from conftest import make_env

    env = make_env(policy, faults=[Fault(kind="wrong_amount", times=99, model="mock-small-a", task="extract")])
    res = env.go(case("W1"))
    assert res.status == "completed" and res.result["invoice_total"] == 1299.0
    extract_calls = env.calls("extract")
    assert [c.model for c in extract_calls] == ["mock-small-a"] * 3 + ["mock-medium-a"]
    assert extract_calls[1].feedback and "does not appear in the message" in extract_calls[1].feedback
    assert [f["data"]["kind"] for f in env.trace("W1", "fallback")] == ["stronger_tier"]


def test_wrong_decision_amount_is_rejected_by_code_reviewer(env):
    env.provider.tweaks["decide"] = lambda b: {**b, "amount": b["amount"] + 100} if b["action"] == "approve" else b
    res = env.go(case("W2"))
    assert (res.status, res.reason) == ("human_needed", "invalid_output_exhausted")
    assert env.refunds() == []
    assert "must equal the computed amount" in env.calls("decide")[1].feedback


def test_model_cannot_approve_outside_the_window(env):
    env.provider.tweaks["decide"] = lambda b: {"action": "approve", "amount": 1299.0, "rule_id": "P1", "rationale": "ok"}
    res = env.go(case("W3", days=90))
    assert res.status == "human_needed" and env.refunds() == []
    assert any("outside the return window" in (c.feedback or "") for c in env.calls("decide"))


def test_model_escalate_decision_goes_to_human(env):
    env.provider.tweaks["decide"] = lambda b: {"action": "escalate", "amount": 0.0, "rule_id": "P7", "rationale": "unsure"}
    res = env.go(case("W4"))
    assert (res.status, res.reason) == ("human_needed", "model_escalated")
    assert env.refunds() == []


def test_unsupported_classification_confidence_escalates_tier_then_human(policy):
    from conftest import make_env

    env = make_env(policy)
    env.provider.tweaks["classify"] = lambda b: {**b, "confidence": 0.4}
    res = env.go(case("L1"))
    assert (res.status, res.reason) == ("human_needed", "invalid_output_exhausted")
    assert [c.model for c in env.calls("classify")] == ["mock-small-a", "mock-medium-a"]  # one escalation, no retries
