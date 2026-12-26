"""Scripted end-to-end demonstration (mock provider, temporary database). Run:

    python -m refund_workflow.cli demo
"""
from __future__ import annotations

import json
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .approval import ApprovalError
from .config import ROOT, load_policy
from .engine import SimulatedCrash, WorkflowEngine
from .events import EventIngestor
from .mock_provider import Fault, MockProvider
from .store import Store

EX = ROOT / "examples"


def _case(name: str) -> dict:
    return json.loads((EX / name).read_text(encoding="utf-8"))


def _h(title: str) -> None:
    print(f"\n{'=' * 78}\n{title}\n{'=' * 78}")


def run_demo(args=None) -> int:
    policy = load_policy(getattr(args, "policy", None))
    tmp = Path(tempfile.mkdtemp(prefix="rw_demo_")) / "demo.db"
    store = Store(tmp)
    provider = MockProvider(policy, ambient=False)
    engine = WorkflowEngine(store, policy, provider)
    ingestor = EventIngestor(store, policy, engine)
    print(f"[demo] database: {tmp}\n[demo] provider: MOCK (simulated models); policy v{policy.version}")

    _h("1. Happy path: small refund, no approval needed (event -> accepted job -> run)")
    ev = {"event_id": "evt-1", "type": "case.received", "payload": _case("refund_small.json")}
    print("ingest   :", ingestor.ingest(ev))
    print("duplicate:", ingestor.ingest(ev), " <- same event delivered twice is ignored")
    res = engine.run("DEMO-1")
    print("result   :", res.status, res.result["decision"], res.result["refund_amount"])
    for r in store.get_trace("DEMO-1", "routing_decision"):
        d = r["data"]
        print(f"route    : stage={d['stage']:<8} tier={d['tier']:<6} model={d['model']:<13} rule={d['rule_id']}")

    _h("2. Human approval gate: refund of 72,000 INR must pause")
    engine.submit(_case("refund_high_value.json"))
    res = engine.run("DEMO-2")
    print("status   :", res.status, "| refunds issued for DEMO-2 so far:",
          len([e for e in store.ext_effects("refund") if "DEMO-2" in e["idempotency_key"]]))
    ap = store.get_approval("DEMO-2")
    print("approval :", json.dumps({k: ap[k] for k in ("status", "required_roles", "triggers", "proposed_action")}))
    print("context  :", json.dumps(ap["context"]["reason_stopped"]))
    try:
        engine.decide("DEMO-2", "nobody", "approve")
    except ApprovalError as exc:
        print("refused  :", exc)
    try:
        engine.decide("DEMO-2", "ravi.menon", "approve")
    except ApprovalError as exc:
        print("refused  :", exc)
    now = datetime.fromisoformat(ap["created_at"])
    print("timeout  : +5h  ->", engine.approvals.process_timeouts(now + timedelta(hours=5)))
    print("timeout  : +25h ->", engine.approvals.process_timeouts(now + timedelta(hours=25)))
    print("still    :", store.get_run("DEMO-2")["status"], "(a timeout never approves)")
    res = engine.decide("DEMO-2", "asha.rao", "approve", "verified order and damage photos")
    print("approved :", res.status, "| approver:", store.get_approval("DEMO-2")["approver"],
          "| refund effects for DEMO-2:", [e["idempotency_key"] for e in store.ext_effects("refund") if "DEMO-2" in e["idempotency_key"]])

    _h("3. Crash after a checkpoint, then resume (completed steps are skipped)")
    engine.submit(_case("refund_crash.json"))
    try:
        engine.run("DEMO-3", crash_after="extract")
    except SimulatedCrash as exc:
        print("CRASH    :", exc)
    calls_before = len(provider.calls)
    print("persisted:", sorted(store.get_steps("DEMO-3")), "| run status:", store.get_run("DEMO-3")["status"])
    res = engine.run("DEMO-3")
    skipped = [e["step"] for e in store.get_trace("DEMO-3", "step_skipped_already_completed")]
    print("resumed  :", res.status, "| skipped completed steps:", skipped)
    print("model calls made after resume:", len(provider.calls) - calls_before, "(only the 'decide' step; classify/extract not repeated)")

    _h("4. Crash AFTER the side effect but BEFORE its checkpoint: idempotency prevents a double refund")
    case = _case("refund_crash.json") | {"case_id": "DEMO-3B"}
    engine.submit(case)
    try:
        engine.run("DEMO-3B", crash_before_checkpoint="execute")
    except SimulatedCrash as exc:
        print("CRASH    :", exc)
    engine.run("DEMO-3B")
    print("gateway requests:", store.ext_call_count("refund", "DEMO-3B"), "| refunds actually issued:",
          len([e for e in store.ext_effects("refund") if "DEMO-3B" in e["idempotency_key"]]),
          "<- the second request was recognised by its idempotency key")

    _h("5. Retries and fallback: primary small provider is down")
    provider.set_faults([Fault(kind="server_error", times=99, model="mock-small-a")])
    engine.submit(_case("refund_fallback.json"))
    res = engine.run("DEMO-4")
    for kind in ("retry", "fallback"):
        for e in store.get_trace("DEMO-4", kind):
            print(f"{kind:<9}:", json.dumps(e["data"]))
    print("result   :", res.status, res.result["decision"], "(handled by the alternate small provider, no tier upgrade)")

    _h("6. Exhausted failures go to the human queue (no guessed answer)")
    provider.set_faults([Fault(kind="server_error", times=999, model_prefix="mock-")])
    engine.submit(_case("unknown_intent.json") | {"case_id": "DEMO-5A", "text": "Order #A1004 arrived damaged, I paid Rs. 899. Please refund Rs. 899."})
    res = engine.run("DEMO-5A")
    print("status   :", res.status, "| reason:", res.reason)
    print("queue    :", [(q["case_id"], q["reason"]) for q in store.list_human_queue()])
    provider.set_faults([])

    _h("7. Unknown intent and high-risk complaint")
    engine.submit(_case("unknown_intent.json"))
    print("DEMO-5   :", engine.run("DEMO-5").status, "->", store.get_run("DEMO-5")["result"]["reason"])
    engine.submit(_case("complaint_legal.json"))
    print("DEMO-6   :", engine.run("DEMO-6").status, "(legal wording => risk reviewer must approve before any reply)")
    print("tickets created for DEMO-6:", len([e for e in store.ext_effects("ticket") if "DEMO-6" in e["idempotency_key"]]))
    print("\n[demo] done. Inspect any case with: python -m refund_workflow.cli --db", tmp, "trace DEMO-2")
    return 0
