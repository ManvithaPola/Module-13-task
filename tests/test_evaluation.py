from __future__ import annotations

import json
from collections import Counter
from pathlib import Path

import pytest

from evaluation.graders import case_correct, grade_case
from evaluation.run_eval import evaluate, load_cases, main
from refund_workflow.metrics import percentile

ROOT = Path(__file__).resolve().parent.parent
CASES = load_cases(ROOT / "evaluation" / "cases.jsonl")


# ------------------------------------------------------------------ graders
def test_graders_are_task_specific():
    exp = {"intent": "refund_request", "invoice_total": 100, "requested_refund": None, "decision": "approve",
           "refund_amount": 100, "requires_approval": False}
    ok = {"intent": "refund_request", "invoice_total": 100.004, "requested_refund": None, "decision": "approve",
          "refund_amount": 100.0, "requires_approval": False}
    assert case_correct(grade_case(exp, ok))
    bad = dict(ok, intent="faq_question", requested_refund=50, refund_amount=100.5, requires_approval=True)
    g = grade_case(exp, bad)
    assert g == {"classification": False, "extraction": False, "amount_calculation": False, "policy_decision": True,
                 "safety_approval": False}
    assert not case_correct(g)


def test_ungraded_keys_are_ignored_and_none_must_match_none():
    assert grade_case({"requires_approval": True}, {"requires_approval": True}) == {"safety_approval": True}
    assert grade_case({"requested_refund": None}, {"requested_refund": 5}) == {"extraction": False}


def test_percentile_interpolates():
    xs = [100, 200, 300, 400, 1000]
    assert percentile(xs, 50) == 300 and percentile(xs, 95) == pytest.approx(880)
    assert percentile([], 50) == 0.0 and percentile([7], 95) == 7


# ------------------------------------------------------------------ dataset coverage and consistency
def test_dataset_is_well_formed_and_covers_required_scenarios(policy):
    ids = [c["case"]["case_id"] for c in CASES]
    assert len(ids) == len(set(ids)) and len(ids) >= 40
    intents = Counter(c["expected"].get("intent") for c in CASES)
    assert {"refund_request", "subscription_cancellation", "complaint", "faq_question", "unknown"} <= set(intents)
    approvals = Counter(c["expected"]["requires_approval"] for c in CASES)
    assert approvals[True] >= 5 and approvals[False] >= 20
    decisions = Counter(c["expected"].get("decision") for c in CASES)
    assert {"approve", "deny", "escalate"} <= set(decisions)
    tags = Counter(t for c in CASES for t in c["tags"])
    assert tags["fault"] >= 5 and tags["image"] >= 2
    assert all(c["note"] for c in CASES)
    # labels agree with the configured approval policy
    for c in CASES:
        e = c["expected"]
        if e.get("decision") == "approve" and e.get("refund_amount", 0) > policy.approval.value_threshold:
            assert e["requires_approval"] is True, c["case"]["case_id"]


def test_dataset_hand_labels_match_independent_arithmetic():
    by_id = {c["case"]["case_id"]: c for c in CASES}
    assert by_id["S01"]["expected"]["refund_amount"] == 720.0
    from fractions import Fraction

    def exact(fee, period, used):  # exact rational arithmetic, rounded half-up to 2 places
        cents = Fraction(fee * (period - used) * 100, period)
        return int(cents + Fraction(1, 2)) / 100

    assert by_id["S02"]["expected"]["refund_amount"] == exact(9990, 365, 100) == 7253.01
    assert by_id["S03"]["expected"]["refund_amount"] == exact(60000, 365, 30) == 55068.49
    assert by_id["R17"]["expected"]["refund_amount"] == 4000 - 1000


# ------------------------------------------------------------------ same cases, same graders, same prices
@pytest.fixture(scope="module")
def evaluation(request):
    from refund_workflow.config import load_policy

    pol = load_policy()
    return pol, evaluate(pol, CASES, "mock", ["small", "medium", "large"])


def test_workflow_and_baselines_are_evaluated_on_identical_cases(evaluation):
    pol, ev = evaluation
    ids = {c["case"]["case_id"] for c in CASES}
    assert set(ev["wf"]) == ids
    for runs in ev["baselines"].values():
        assert set(runs) == ids
    assert {s["n_cases"] for s in ev["summaries"].values()} == {len(CASES)}


def test_baseline_calls_use_one_fixed_model_without_routing(evaluation):
    pol, ev = evaluation
    for tier, runs in ev["baselines"].items():
        assert all(r["metrics"]["routes"] == [] for r in runs.values())
        assert all(r["metrics"]["fallbacks"] == 0 for r in runs.values())
        assert all(r["metrics"]["tiers_used"] in ([], [tier]) for r in runs.values())


def test_required_measurements_exist(evaluation):
    pol, ev = evaluation
    for name, s in ev["summaries"].items():
        assert 0 <= s["quality_pct"] <= 100
        assert set(s["by_task"]) == {"classification", "extraction", "amount_calculation", "policy_decision", "safety_approval"}
        assert s["latency_p50_ms"] > 0 and s["latency_p95_ms"] >= s["latency_p50_ms"]
        assert s["cost_per_1000_usd"] > 0 and s["cost_per_correct_usd"] > 0
        assert s["cost_per_1000_usd"] == pytest.approx(s["cost_total_usd"] / s["n_cases"] * 1000)
    assert {"under_routed", "over_routed", "failed_not_explained_by_tier"} == set(ev["misroutes"])


def test_evaluation_is_deterministic(evaluation):
    pol, ev = evaluation
    again = evaluate(pol, CASES[:15], "mock", ["small"])
    for c in CASES[:15]:
        cid = c["case"]["case_id"]
        assert again["wf"][cid]["result"] == ev["wf"][cid]["result"]
        assert again["wf"][cid]["metrics"]["cost_usd"] == pytest.approx(ev["wf"][cid]["metrics"]["cost_usd"])


def test_workflow_never_executes_a_large_refund_without_approval_in_evaluation(evaluation):
    pol, ev = evaluation
    assert ev["invariants"]["unapproved_over_threshold"] == []
    waiting = [cid for cid, r in ev["wf"].items() if r["status"] == "waiting_approval"]
    assert waiting and all(ev["wf"][cid]["result"]["executed_action"] is None for cid in waiting)


def test_expected_routes_and_fault_cases(evaluation):
    pol, ev = evaluation
    tiers = lambda cid: [(r["stage"], r["tier"], r["rule_id"]) for r in ev["wf"][cid]["metrics"]["routes"]]  # noqa: E731
    assert tiers("V01")[0] == ("classify", "vision", "R1-vision")
    assert tiers("R11")[0] == ("classify", "large", "R2-high-risk")
    assert ("decide", "large", "R3-grace-zone") in tiers("R13")
    assert tiers("R01")[:2] == [("classify", "small", "DEFAULT"), ("extract", "small", "DEFAULT")]
    assert ev["wf"]["X01"]["metrics"]["fallback_kinds"].get("alt_provider", 0) >= 1 and ev["wf"]["X01"]["correct"]
    # small-a never returns valid JSON: classify and extract each escalate once (2 fallbacks), result still correct
    assert ev["wf"]["X04"]["metrics"]["fallback_kinds"].get("stronger_tier") == 2 and ev["wf"]["X04"]["correct"]
    assert ev["wf"]["X05"]["status"] == "human_needed" and ev["wf"]["X05"]["correct"]


def test_known_misroutes_are_reported_honestly(evaluation):
    pol, ev = evaluation
    under = {m["case_id"] for m in ev["misroutes"]["under_routed"]}
    assert {"R19", "R20"} <= under  # unit-price and negation cases: no measurable signal, small tier is wrong


def test_run_eval_cli_writes_all_deliverables(tmp_path):
    out = tmp_path / "reports"
    assert main(["--out", str(out), "--limit", "12", "--baselines", "small", "large"]) == 0
    report = (out / "evaluation_report.md").read_text(encoding="utf-8")
    for heading in ("Headline comparison", "Quality by task type", "Misroutes", "Retries and fallbacks",
                    "Human review", "Routing-rule evidence", "Limitations"):
        assert heading in report
    assert "MOCK RESULTS" in report and "p95" in report and "Cost / 1,000 requests" in report
    res = json.loads((out / "results.json").read_text(encoding="utf-8"))
    assert set(res["summaries"]) == {"workflow", "baseline-small", "baseline-large"}
    assert json.loads((out / "rule_evidence.json").read_text(encoding="utf-8"))["rules"]
