from __future__ import annotations

import pytest

from conftest import case, make_env, policy_with
from refund_workflow.baseline import run_baseline
from refund_workflow.mock_provider import Fault
from refund_workflow.store import Store


def backoffs(env, cid):
    return [e["data"]["backoff_s"] for e in env.trace(cid, "retry") if e["data"]["reason"] != "invalid_output"]


def test_transient_errors_are_retried_with_exponential_backoff(policy):
    env = make_env(policy, faults=[Fault(kind="rate_limit", times=2, task="classify")])
    res = env.go(case("R1"))
    assert res.status == "completed"
    assert [c.attempt for c in env.calls("classify")] == [1, 2, 3]  # 2 failures + 1 success
    # HTTP 429 carries Retry-After=1.0s in the mock, which the caller honours (bounded by backoff_max_s)
    assert backoffs(env, "R1") == [1.0, 1.0]
    assert env.trace("R1", "fallback") == []  # a retry that works is not a fallback


def test_timeout_backoff_grows_and_is_capped(policy):
    p = policy_with(policy, retries={**policy.retries.model_dump(), "attempts_per_model": 5, "backoff_max_s": 1.5,
                                     "timeout_s": 2.0})
    env = make_env(p, faults=[Fault(kind="timeout", times=4, task="classify")])
    env.go(case("R2"))
    assert backoffs(env, "R2") == [0.5, 1.0, 1.5, 1.5]


def test_timeouts_consume_the_timeout_budget_in_latency(policy):
    env = make_env(policy, faults=[Fault(kind="timeout", times=1, task="classify")])
    env.go(case("R3"))
    failed = [e for e in env.trace("R3", "model_call") if e["data"]["outcome"] == "transient_error"]
    assert failed[0]["data"]["latency_ms"] == policy.retries.timeout_s * 1000
    assert env.calls("classify")[0].timeout_s == policy.retries.timeout_s


def test_retries_are_bounded_by_attempts_per_model(policy):
    env = make_env(policy, faults=[Fault(kind="server_error", times=999, model="mock-small-a")])
    env.go(case("R4"))
    assert len(env.calls("classify", "mock-small-a")) == policy.retries.attempts_per_model == 3
    assert len(env.calls("extract", "mock-small-a")) == 3


def test_outage_falls_back_to_alternate_provider_of_the_same_tier(policy):
    env = make_env(policy, faults=[Fault(kind="server_error", times=999, model="mock-small-a")])
    res = env.go(case("R5"))
    assert res.status == "completed" and res.result["decision"] == "approve"
    fb = [e["data"] for e in env.trace("R5", "fallback")]
    assert {f["kind"] for f in fb} == {"alt_provider"}
    assert all(f["from"] == "mock-small-a" and f["to"] == "mock-small-b" and "outage" in f["reason"] for f in fb)
    # outage must NOT upgrade to a more expensive tier for classify/extract
    assert {c.model for c in env.calls("classify")} == {"mock-small-a", "mock-small-b"}
    assert {c.model for c in env.calls("extract")} == {"mock-small-a", "mock-small-b"}


def test_invalid_output_retries_with_validation_feedback_then_escalates_tier(policy):
    env = make_env(policy, faults=[Fault(kind="invalid_json", times=999, model="mock-small-a", task="extract")])
    res = env.go(case("R6"))
    assert res.status == "completed"
    calls = env.calls("extract")
    assert [(c.model, c.attempt) for c in calls] == [("mock-small-a", 1), ("mock-small-a", 2), ("mock-small-a", 3),
                                                      ("mock-medium-a", 1)]
    assert calls[0].feedback is None
    assert "not valid JSON" in calls[1].feedback and "not valid JSON" in calls[2].feedback  # error returned to the model
    fb = [e["data"] for e in env.trace("R6", "fallback")]
    assert fb == [{"kind": "stronger_tier", "from": "small", "to": "medium", "reason": fb[0]["reason"]}]
    assert "invalid output" in fb[0]["reason"]
    assert not [c for c in env.provider.calls if c.model == "mock-small-b"]  # invalid output != provider outage


def test_one_invalid_reply_is_fixed_by_a_retry_on_the_same_model(policy):
    env = make_env(policy, faults=[Fault(kind="schema_violation", times=1, task="classify")])
    res = env.go(case("R7"))
    assert res.status == "completed"
    assert [c.model for c in env.calls("classify")] == ["mock-small-a", "mock-small-a"]
    assert "schema" in env.calls("classify")[1].feedback
    assert env.trace("R7", "fallback") == []


def test_all_providers_down_goes_to_human_queue_without_guessing(policy):
    env = make_env(policy, faults=[Fault(kind="server_error", times=9999, model_prefix="mock-")])
    res = env.go(case("R8"))
    assert (res.status, res.reason) == ("human_needed", "provider_outage")
    assert env.refunds() == [] and env.store.get_steps("R8").keys() == {"intake"}
    # bounded: 2 small providers x 3 attempts, and no stronger tier was tried
    assert len(env.provider.calls) == 6 and {c.model for c in env.provider.calls} == {"mock-small-a", "mock-small-b"}
    q = env.store.list_human_queue()
    assert q[0]["case_id"] == "R8" and q[0]["reason"] == "provider_outage"
    assert q[0]["summary"]["details"]["fallbacks"]  # full failure detail attached
    kinds = [e["kind"] for e in env.trace("R8")]
    assert "retries_exhausted" in kinds and "human_needed" in kinds  # complete trace preserved
    assert env.store.get_run("R8")["result"]["decision"] == "escalate"


def test_invalid_output_everywhere_is_bounded_and_goes_to_human(policy):
    env = make_env(policy, faults=[Fault(kind="invalid_json", times=9999, model_prefix="mock-", task="classify")])
    res = env.go(case("R9"))
    assert (res.status, res.reason) == ("human_needed", "invalid_output_exhausted")
    assert [(c.model) for c in env.calls("classify")] == ["mock-small-a"] * 3 + ["mock-medium-a"] * 3  # max_tier_escalations=1
    assert not env.calls("classify", "mock-large-a")


def test_permanent_errors_are_not_retried(policy):
    env = make_env(policy, faults=[Fault(kind="bad_request", times=999, task="classify")])
    res = env.go(case("R10"))
    assert (res.status, res.reason) == ("human_needed", "permanent_provider_error")
    assert len(env.calls("classify")) == 1
    assert env.trace("R10", "retry") == [] and env.trace("R10", "fallback") == []


def test_per_case_cost_limit_stops_the_workflow(policy):
    p = policy_with(policy, limits={"max_cost_usd_per_case": 0.0000001, "max_latency_ms_per_case": 60000})
    env = make_env(p)
    res = env.go(case("R11"))
    assert (res.status, res.reason) == ("human_needed", "cost_limit_reached")
    assert env.refunds() == []
    assert len(env.provider.calls) == 1  # stopped before the second call


def test_repeated_timeouts_exhaust_the_latency_budget(policy):
    # 20s timeouts x 3 attempts + backoff exceeds the 60s per-case budget: stop and hand over to a person
    env = make_env(policy, faults=[Fault(kind="timeout", times=99, task="classify")])
    res = env.go(case("R12B"))
    assert (res.status, res.reason) == ("human_needed", "latency_limit_reached")
    assert len(env.calls("classify")) == 3


def test_per_case_latency_limit_stops_the_workflow(policy):
    p = policy_with(policy, limits={"max_cost_usd_per_case": 0.05, "max_latency_ms_per_case": 0.0001})
    res = make_env(p).go(case("R12"))
    assert (res.status, res.reason) == ("human_needed", "latency_limit_reached")


def test_every_retry_and_fallback_is_counted_in_metrics(policy):
    from refund_workflow.metrics import case_metrics

    env = make_env(policy, faults=[Fault(kind="server_error", times=999, model="mock-small-a")])
    env.go(case("R13"))
    m = case_metrics(env.store, "R13")
    assert m["fallbacks"] == 2 and m["fallback_kinds"] == {"alt_provider": 2}
    assert m["retries"] == 4 and m["retry_reasons"] == {"server_error": 4}  # 2 per step x 2 steps
    assert m["failed_calls"] == 6


# ------------------------------------------------------------------ single-model baseline has no fallback chain
def test_baseline_has_no_fallback_or_escalation(policy):
    store = Store()
    env = make_env(policy, faults=[Fault(kind="server_error", times=999, model="mock-large-a")])
    res = run_baseline(case("B1"), policy, env.provider, "large", store)
    assert res["status"] == "human_needed" and res["reason"] == "provider_outage"
    assert {c.model for c in env.provider.calls} == {"mock-large-a"} and len(env.provider.calls) == 3
    assert store.get_trace("B1", "fallback") == []


def test_baseline_uses_one_fixed_model_and_one_call_when_all_is_well(policy):
    store = Store()
    env = make_env(policy)
    res = run_baseline(case("B2"), policy, env.provider, "medium", store)
    assert res["decision"] == "approve" and res["refund_amount"] == 1299.0
    assert [(c.task, c.model) for c in env.provider.calls] == [("single_shot", "mock-medium-a")]
    assert store.get_trace("B2", "routing_decision") == []  # no routing
