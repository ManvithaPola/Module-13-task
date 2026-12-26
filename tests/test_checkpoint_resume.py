from __future__ import annotations

import json

import pytest

from conftest import HIGH_VALUE, case, make_env
from refund_workflow.engine import STEPS, SimulatedCrash, WorkflowEngine
from refund_workflow.mock_provider import MockProvider
from refund_workflow.store import Store

MODEL_STEPS = {"classify": "classify", "extract": "extract", "decide": "decide"}


def baseline_run(policy):
    env = make_env(policy)
    res = env.go(case("T1"))
    return env, res


def test_state_is_saved_after_every_step(env):
    env.go(case("T1"))
    saved = env.store.get_steps("T1")
    assert set(saved) == set(STEPS)
    assert {e["step"] for e in env.trace("T1", "step_completed")} | {e["step"] for e in env.trace("T1", "step_skipped")} == set(STEPS)


@pytest.mark.parametrize("crash_step", STEPS[:-1])
def test_crash_after_checkpoint_then_resume_skips_completed_work(policy, crash_step):
    ref_env, ref = baseline_run(policy)

    env = make_env(policy)
    env.engine.submit(case("T1"))
    with pytest.raises(SimulatedCrash):
        env.engine.run("T1", crash_after=crash_step)
    assert env.store.get_run("T1")["status"] == "running"  # process died mid-run
    done_before = set(env.store.get_steps("T1"))
    assert crash_step in done_before and set(STEPS[STEPS.index(crash_step) + 1:]).isdisjoint(done_before)
    calls_before = len(env.provider.calls)

    res = env.engine.run("T1")  # resume the same case
    assert res.status == "completed"
    assert res.result == ref.result  # identical outcome to an uninterrupted run
    skipped = [e["step"] for e in env.trace("T1", "step_skipped_already_completed")]
    assert skipped == [s for s in STEPS if s in done_before]  # exactly the completed steps were skipped
    # no completed model step was repeated: total model calls equal an uninterrupted run
    assert len(env.provider.calls) == len(ref_env.provider.calls)
    assert len(env.provider.calls) - calls_before == len([s for s in STEPS[STEPS.index(crash_step) + 1:] if s in MODEL_STEPS])
    assert len(env.refunds("T1")) == 1 and len(env.store.ext_effects("email")) == 1
    # the trace keeps both the original run and the resumed run
    segs = {e["segment"] for e in env.trace("T1")}
    assert segs == {1, 2}
    assert [e["kind"] for e in env.trace("T1") if e["kind"].startswith("run_")] == ["run_started", "run_resumed"]


def test_outputs_of_completed_steps_are_preserved_on_resume(policy):
    env = make_env(policy)
    env.engine.submit(case("T1"))
    with pytest.raises(SimulatedCrash):
        env.engine.run("T1", crash_after="extract")
    before = env.store.get_steps("T1")["extract"]["output"]
    env.engine.run("T1")
    assert env.store.get_steps("T1")["extract"]["output"] == before
    assert env.store.get_steps("T1")["extract"]["segment"] == 1


@pytest.mark.parametrize("step,kind", [("execute", "refund"), ("notify", "email")])
def test_crash_after_side_effect_before_checkpoint_is_idempotent(policy, step, kind):
    env = make_env(policy)
    env.engine.submit(case("T1"))
    with pytest.raises(SimulatedCrash):
        env.engine.run("T1", crash_before_checkpoint=step)
    assert step not in env.store.get_steps("T1")  # the step was NOT checkpointed...
    assert len(env.store.ext_effects(kind)) == 1  # ...but its side effect had already happened
    res = env.engine.run("T1")  # resume re-runs the step
    assert res.status == "completed"
    assert env.store.ext_call_count(kind) == 2  # the gateway received the request twice
    assert len(env.store.ext_effects(kind)) == 1  # but only one refund/email exists
    dup = [e for e in env.trace("T1", "side_effect") if e["data"].get("duplicate_suppressed")]
    assert len(dup) == 1


def test_idempotency_key_reuse_with_different_payload_is_refused(env):
    from refund_workflow.store import IdempotencyConflict

    env.store.ext_call("refund", "k1", {"amount": 10}, lambda: {"ok": True})
    _, dup = env.store.ext_call("refund", "k1", {"amount": 10}, lambda: {"ok": "never"})
    assert dup is True
    with pytest.raises(IdempotencyConflict):
        env.store.ext_call("refund", "k1", {"amount": 99}, lambda: {"ok": "never"})
    assert len(env.store.ext_effects("refund")) == 1


def test_repeated_execution_of_a_finished_run_does_nothing(env):
    env.go(case("T1"))
    calls = len(env.provider.calls)
    for _ in range(3):
        assert env.engine.run("T1").status == "completed"
    assert len(env.provider.calls) == calls and len(env.refunds()) == 1


def test_durable_across_process_restart_with_approval(tmp_path, policy):
    """A brand-new engine/store/provider (a 'restarted process') continues a case paused for approval."""
    db = str(tmp_path / "wf.db")
    env1 = make_env(policy, db=db)
    env1.go(case("H1", text="Order #L2001, my laptop has a cracked screen. I paid Rs. 72,000 and want a full refund of Rs. 72,000.",
                 **HIGH_VALUE))
    assert env1.store.get_run("H1")["status"] == "waiting_approval"
    env1.store.close()

    store2 = Store(db)
    provider2 = MockProvider(policy, ambient=False)
    engine2 = WorkflowEngine(store2, policy, provider2)
    assert store2.get_approval("H1")["status"] == "pending"  # pending approval survived the restart
    res = engine2.decide("H1", "asha.rao", "approve", "after restart")
    assert res.status == "completed"
    assert provider2.calls == []  # nothing before the gate was recomputed
    assert len([e for e in store2.ext_effects("refund")]) == 1


def test_crash_mid_run_survives_restart_in_a_new_process(tmp_path, policy):
    db = str(tmp_path / "wf.db")
    env1 = make_env(policy, db=db)
    env1.engine.submit(case("T1"))
    with pytest.raises(SimulatedCrash):
        env1.engine.run("T1", crash_after="decide")
    env1.store.close()
    store2 = Store(db)
    provider2 = MockProvider(policy, ambient=False)
    res = WorkflowEngine(store2, policy, provider2).run("T1")
    assert res.status == "completed" and provider2.calls == []


def test_cost_budget_carries_over_a_resume(policy):
    env = make_env(policy)
    env.engine.submit(case("T1"))
    with pytest.raises(SimulatedCrash):
        env.engine.run("T1", crash_after="extract")
    spent = sum(e["data"]["cost_usd"] for e in env.trace("T1", "model_call"))
    assert spent > 0
    env.engine.run("T1")
    ends = env.trace("T1", "segment_end")
    assert len(ends) == 1  # the crashed segment never reported an end; the resumed one did
    total = sum(e["data"]["cost_usd"] for e in env.trace("T1", "model_call"))
    assert total > spent
