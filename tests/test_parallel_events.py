from __future__ import annotations

import time

import pytest

from conftest import case, make_env, policy_with
from refund_workflow.checks import DEFAULT_BRANCHES, merge_results, run_parallel_checks
from refund_workflow.events import EventIngestor


def facts(**kw):
    base = {"days_since_purchase": 5, "window_days": 60, "window_status": "within", "refundable_max": 1299.0,
            "fraud_wording": False, "legal_wording": False, "order_id": "A1001", "extracted_order_id": "A1001",
            "order_total": 1299.0, "extracted_total": 1299.0}
    return base | kw


# ------------------------------------------------------------------ parallel fan-out / fan-in
def test_parallel_checks_merge_deterministically(policy):
    res = run_parallel_checks(policy, facts())
    assert res["merge"]["status"] == "ok" and set(res["branches"]) == set(DEFAULT_BRANCHES)
    flagged = run_parallel_checks(policy, facts(fraud_wording=True, refundable_max=0.0))
    assert flagged["merge"]["raise_risk"] and flagged["merge"]["must_deny"]
    assert run_parallel_checks(policy, facts(extracted_total=1.0))["merge"]["status"] == "conflict"


def test_merge_rule_never_drops_failed_branches():
    ok = {"status": "pass", "detail": ""}
    assert merge_results({"a": ok, "b": {"status": "timeout", "detail": "x"}}, ["a", "b"])["status"] == "incomplete"
    assert merge_results({"a": ok}, ["a", "b"])["missing"] == ["b"]  # a branch with no result is "missing", not "passed"
    assert merge_results({"a": ok, "b": {"status": "error", "detail": "boom"}}, ["a", "b"])["missing"] == ["b"]


def test_slow_branch_hits_timeout_and_case_goes_to_human(policy):
    p = policy_with(policy, parallel={"max_concurrency": 3, "branch_timeout_s": 0.05})

    def slow(f):
        time.sleep(0.4)
        return {"status": "pass", "detail": "late"}

    env = make_env(p, branches={**DEFAULT_BRANCHES, "slow_check": slow})
    t0 = time.monotonic()
    res = env.go(case("P1"))
    assert time.monotonic() - t0 < 1.0  # did not wait for the slow branch
    assert (res.status, res.reason) == ("human_needed", "incomplete_checks")
    q = env.store.list_human_queue()[0]["summary"]["details"]
    assert q["missing_branches"] == ["slow_check"]
    assert env.refunds() == []


def test_crashing_branch_is_reported_not_swallowed(policy):
    def boom(f):
        raise RuntimeError("check backend down")

    env = make_env(policy, branches={**DEFAULT_BRANCHES, "boom": boom})
    res = env.go(case("P2"))
    assert (res.status, res.reason) == ("human_needed", "incomplete_checks")
    details = env.store.list_human_queue()[0]["summary"]["details"]
    assert "RuntimeError" in details["branches"]["boom"]["detail"]


def test_parallel_checks_respect_concurrency_limit(policy):
    import threading

    active, peak = 0, 0
    lock = threading.Lock()

    def tracked(f):
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
        time.sleep(0.05)
        with lock:
            active -= 1
        return {"status": "pass", "detail": ""}

    p = policy_with(policy, parallel={"max_concurrency": 2, "branch_timeout_s": 5.0})
    run_parallel_checks(p, facts(), {f"b{i}": tracked for i in range(6)})
    assert peak <= 2


# ------------------------------------------------------------------ event-driven entry
def event(eid="evt-1", **kw):
    return {"event_id": eid, "type": "case.received", "payload": case(**kw)}


def test_submit_is_asynchronous_and_processing_is_separate(env):
    ing = EventIngestor(env.store, env.policy, env.engine)
    r = ing.ingest(event(case_id="E1"))
    assert r["status"] == "accepted" and r["job_id"] == "E1" and r["run_status"] == "queued"
    assert env.provider.calls == [] and env.store.get_steps("E1") == {}  # nothing processed yet
    assert ing.process("evt-1")["run_status"] == "completed"


def test_duplicate_event_delivery_is_idempotent(env):
    ing = EventIngestor(env.store, env.policy, env.engine)
    ing.ingest(event(case_id="E2"))
    for _ in range(3):
        assert ing.ingest(event(case_id="E2"))["status"] == "duplicate_ignored"
    assert ing.process("evt-1")["status"] == "processed"
    assert ing.process("evt-1")["note"] == "already final"
    assert env.store.get_event("evt-1")["deliveries"] == 4
    assert len(env.store.list_runs()) == 1 and len(env.refunds("E2")) == 1


def test_event_without_id_is_rejected(env):
    with pytest.raises(ValueError, match="event_id"):
        EventIngestor(env.store, env.policy, env.engine).ingest({"payload": case()})


def test_repeatedly_failing_event_goes_to_dead_letter_queue(env, monkeypatch):
    ing = EventIngestor(env.store, env.policy, env.engine)
    ing.ingest(event(case_id="E3"))

    def broken_run(case_id, **kw):
        raise ConnectionError("downstream outage")

    monkeypatch.setattr(env.engine, "run", broken_run)
    results = [ing.process("evt-1") for _ in range(env.policy.events.max_delivery_attempts)]
    assert [r["status"] for r in results] == ["failed", "failed", "dead_lettered"]
    dl = env.store.list_dead_letters()
    assert len(dl) == 1 and dl[0]["event_id"] == "evt-1" and dl[0]["attempts"] == 3 and "downstream outage" in dl[0]["last_error"]
    assert ing.process("evt-1")["status"] == "dead_lettered"  # parked: not retried again


def test_malformed_event_payload_is_dead_lettered(env):
    ing = EventIngestor(env.store, env.policy, env.engine)
    bad = {"event_id": "evt-bad", "type": "case.received", "payload": {"text": "no case id"}}
    assert ing.ingest(bad)["status"] == "failed"
    assert ing.process("evt-bad")["status"] == "failed"
    assert ing.process("evt-bad")["status"] == "dead_lettered"
