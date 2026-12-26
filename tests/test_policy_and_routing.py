from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from conftest import case, make_env
from refund_workflow.config import ConfigError, Policy, load_policy
from refund_workflow.models import CaseInput, raise_risk
from refund_workflow.providers import build_provider
from refund_workflow.router import Router
from refund_workflow.signals import compute_signals

ROOT = Path(__file__).resolve().parent.parent


def test_policy_is_versioned_and_loads(policy):
    assert policy.version == "1.0.0"
    assert policy.policy.owner and policy.policy.name
    assert policy.policy.default_tier_by_stage["classify"] == "small"  # documented default


def test_every_rule_has_reason_and_evidence_that_exists(policy):
    evidence = json.loads((ROOT / policy.policy.rule_evidence_file).read_text(encoding="utf-8"))
    assert evidence["policy_version"] == policy.version, "re-run python -m evaluation.run_eval after a policy change"
    for rule in policy.rules:
        assert len(rule.reason) >= 10
        path, _, rule_id = rule.evidence.partition("#")
        assert path == policy.policy.rule_evidence_file
        assert rule_id == rule.id
        assert rule.id in evidence["rules"], f"no evaluation evidence recorded for {rule.id}"
        assert evidence["rules"][rule.id]["n_cases"] > 0, f"rule {rule.id} never fired in the evaluation set"
    for stage in ("classify", "extract", "decide"):
        assert f"DEFAULT:{stage}" in evidence["rules"]


def test_invalid_policy_is_rejected(policy):
    raw = copy.deepcopy(policy.model_dump())
    raw["rules"][0]["tier"] = "gigantic"
    with pytest.raises(ValidationError):
        Policy.model_validate(raw)
    raw = copy.deepcopy(policy.model_dump())
    raw["rules"][0]["reason"] = ""
    with pytest.raises(ValidationError):
        Policy.model_validate(raw)
    raw = copy.deepcopy(policy.model_dump())
    raw["approval"]["escalate_after_hours"] = 1
    with pytest.raises(ValidationError):
        Policy.model_validate(raw)


def test_missing_policy_file_and_credentials(policy, monkeypatch):
    with pytest.raises(ConfigError):
        load_policy("does/not/exist.yaml")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    with pytest.raises(ConfigError, match="OPENAI_API_KEY"):
        build_provider(policy, "openai")


@pytest.mark.parametrize("stage,ctx,tier,rule", [
    ("classify", {"modality": "image", "risk": "high"}, "vision", "R1-vision"),          # first match wins
    ("classify", {"risk": "high"}, "large", "R2-high-risk"),
    ("decide", {"risk": "high"}, "large", "R2-high-risk"),
    ("decide", {"window_status": "grace", "risk": "low"}, "large", "R3-grace-zone"),
    ("extract", {"intent": "subscription_cancellation", "risk": "low"}, "medium", "R4-subscription"),
    ("classify", {"risk": "medium"}, "medium", "R5-medium-risk"),
    ("extract", {"complexity": "medium", "risk": "low"}, "medium", "R6-multi-amount"),
    ("classify", {"complexity": "low", "risk": "low"}, "small", "DEFAULT"),
    ("extract", {"complexity": "low", "risk": "low"}, "small", "DEFAULT"),
    ("decide", {"complexity": "low", "risk": "low", "window_status": "within"}, "medium", "DEFAULT"),
])
def test_router_selects_tier_and_logs_reason(policy, stage, ctx, tier, rule):
    rd = Router(policy).route(stage, ctx)
    assert (rd.tier, rd.rule_id) == (tier, rule)
    assert rd.reason and rd.policy_version == policy.version
    assert rd.model == policy.tiers[tier].models[0]


def test_routing_decisions_are_logged_in_the_trace(env):
    env.go(case("T1"))
    decisions = env.trace("T1", "routing_decision")
    assert [d["data"]["stage"] for d in decisions] == ["classify", "extract", "decide"]
    assert all(d["data"]["policy_version"] == "1.0.0" and d["data"]["reason"] for d in decisions)


def test_different_requests_route_to_different_tiers(env):
    env.go(case("SIMPLE"))
    env.go(case("LEGAL", text="Order #A1011 arrived damaged. I paid Rs. 4,500. Please refund Rs. 4,500 or I will contact my lawyer.",
                total=4500, order_id="A1011"))
    tiers = lambda cid: [d["data"]["tier"] for d in env.trace(cid, "routing_decision")]  # noqa: E731
    assert tiers("SIMPLE") == ["small", "small", "medium"]
    assert tiers("LEGAL") == ["large", "large", "large"]


def test_signals_complexity_and_risk(policy):
    def sig(**kw):
        return compute_signals(CaseInput.model_validate(case(**kw)), policy)

    assert sig().complexity == "low" and sig().rule_risk == "low"
    assert sig(total=15000).rule_risk == "medium"
    assert sig(total=150000).rule_risk == "high"
    many = "Items Rs. 100, Rs. 200, Rs. 300, total Rs. 600. Order #A1001 refund please."
    assert sig(text=many).complexity == "medium"
    assert sig(text="Order #A1001 my lawyer will call you").rule_risk == "high"
    assert sig(text="Order #A1001 this is an unauthorized charge").rule_risk == "high"


def test_risk_merge_is_monotonic():
    levels = ["low", "medium", "high"]
    for a in levels:
        for b in levels:
            merged = raise_risk(a, b)
            assert levels.index(merged) >= levels.index(a) and levels.index(merged) >= levels.index(b)
    assert raise_risk("high", "low") == "high"


def test_model_can_raise_but_never_lower_risk(policy):
    # model says HIGH for text with no risky wording -> approval required (risk raised)
    env = make_env(policy)
    env.provider.tweaks["classify"] = lambda b: {**b, "risk": "high"}
    res = env.go(case("UP"))
    assert env.store.get_run("UP")["status"] == "waiting_approval"
    assert env.store.get_approval("UP")["triggers"] == ["risk"]
    # rules say HIGH (legal wording), model says LOW -> still high
    env2 = make_env(policy)
    env2.provider.tweaks["classify"] = lambda b: {**b, "risk": "low"}
    legal = case("DOWN", text="Order #A1001 arrived damaged. I paid Rs. 1,299. Please refund Rs. 1,299 or I will contact my lawyer.")
    env2.go(legal)
    out = env2.store.get_steps("DOWN")["classify"]["output"]
    assert out["model_risk"] == "low" and out["rule_risk"] == "high" and out["risk"] == "high"
    assert env2.store.get_run("DOWN")["status"] == "waiting_approval"
