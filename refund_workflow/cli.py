"""Command line interface.

    python -m refund_workflow.cli --help
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from .approval import ApprovalError
from .config import ConfigError, load_policy
from .engine import STEPS, SimulatedCrash, WorkflowEngine
from .events import EventIngestor
from .mock_provider import Fault, MockProvider
from .providers import build_provider
from .router import Router
from .signals import compute_signals
from .store import Store

DEFAULT_DB = "data/workflow.db"


def out(obj: Any) -> None:
    print(json.dumps(obj, indent=2, ensure_ascii=True, default=str))


def parse_inject(specs: list[str]) -> list[Fault]:
    """--inject kind[:times][@model_prefix]   e.g. server_error:99@mock-small-a"""
    faults = []
    for s in specs or []:
        body, _, prefix = s.partition("@")
        kind, _, times = body.partition(":")
        faults.append(Fault(kind=kind, times=int(times) if times else 1, model_prefix=prefix or None))
    return faults


def build(args: argparse.Namespace) -> tuple[Store, Any, WorkflowEngine]:
    policy = load_policy(args.policy)
    store = Store(args.db)
    kind = args.provider or os.environ.get("RW_PROVIDER", "mock")
    kwargs = {}
    if kind == "mock":
        kwargs = {"faults": parse_inject(getattr(args, "inject", [])), "ambient": bool(getattr(args, "ambient", False))}
    provider = build_provider(policy, kind, **kwargs)
    return store, policy, WorkflowEngine(store, policy, provider)


def _load_case(path: str) -> dict[str, Any]:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    return data["case"] if "case" in data and "expected" in data else data


def _summary(res) -> dict[str, Any]:
    return {"case_id": res.case_id, "status": res.status, "reason": res.reason, "result": res.result}


# ----------------------------------------------------------------------------- commands
def cmd_submit(a: argparse.Namespace) -> int:
    store, policy, engine = build(a)
    case = _load_case(a.case)
    event = {"event_id": a.event_id or f"evt-{case.get('case_id')}", "type": "case.received", "payload": case}
    out(EventIngestor(store, policy, engine).ingest(event))
    return 0


def cmd_run(a: argparse.Namespace) -> int:
    store, policy, engine = build(a)
    if not store.get_run(a.case_id):
        print(f"unknown case {a.case_id}; submit it first", file=sys.stderr)
        return 2
    try:
        res = engine.run(a.case_id, crash_after=a.crash_after, crash_before_checkpoint=a.crash_before_checkpoint)
    except SimulatedCrash as exc:
        print(f"*** SIMULATED CRASH: {exc}\n*** process terminated abruptly (exit 137). "
              f"Resume with: python -m refund_workflow.cli resume {a.case_id}", flush=True)
        os._exit(137)
    out(_summary(res))
    return 0


def cmd_status(a: argparse.Namespace) -> int:
    store, policy, engine = build(a)
    run = store.get_run(a.case_id)
    if not run:
        print("unknown case", file=sys.stderr)
        return 2
    steps = store.get_steps(a.case_id)
    out({"case_id": a.case_id, "status": run["status"], "segment": run["segment"], "policy_version": run["policy_version"],
         "steps": {s: steps[s]["status"] + f" (segment {steps[s]['segment']})" for s in STEPS if s in steps},
         "next_step": next((s for s in STEPS if s not in steps), None),
         "approval": store.get_approval(a.case_id), "result": run["result"],
         "side_effects": [json.loads(e["payload_json"]) | {"key": e["idempotency_key"]} for e in store.ext_effects()
                          if a.case_id in e["idempotency_key"]]})
    return 0


def cmd_trace(a: argparse.Namespace) -> int:
    store, *_ = build(a)
    for e in store.get_trace(a.case_id, a.kind):
        data = json.dumps(e["data"], ensure_ascii=True, default=str)
        print(f"[seg {e['segment']}] {e['ts'][11:23]} {e['kind']:<32} {e['step'] or '-':<14} {data[: a.width]}")
    return 0


def cmd_decide(a: argparse.Namespace, decision: Optional[str] = None) -> int:
    store, policy, engine = build(a)
    decision = decision or a.decision
    try:
        res = engine.decide(a.case_id, a.approver, decision, a.note or "", a.amount, resume=not a.no_resume)
    except ApprovalError as exc:
        print(f"APPROVAL REFUSED: {exc}", file=sys.stderr)
        return 3
    out(_summary(res) if not isinstance(res, dict) else res)
    return 0


def cmd_approvals(a: argparse.Namespace) -> int:
    store, policy, engine = build(a)
    if a.action == "list":
        for ap in store.list_approvals(a.status):
            print(f"{ap['case_id']:<10} {ap['status']:<9} roles={ap['required_roles']} triggers={ap['triggers']} "
                  f"proposed={ap['proposed_action']}")
    elif a.action == "show":
        out(store.get_approval(a.case_id))
    elif a.action == "tick":
        now = datetime.fromisoformat(a.now) if a.now else datetime.now(timezone.utc)
        out(engine.approvals.process_timeouts(now))
    return 0


def cmd_queue(a: argparse.Namespace) -> int:
    store, *_ = build(a)
    if a.action == "resolve":
        out({"resolved": store.resolve_human_queue(a.case_id, a.note or "")})
    else:
        out(store.list_human_queue())
    return 0


def cmd_worker(a: argparse.Namespace) -> int:
    store, policy, engine = build(a)
    done = []
    for r in store.list_runs("queued") + store.list_runs("running"):
        done.append(_summary(engine.run(r["case_id"])))
    out(done)
    return 0


def cmd_explain_route(a: argparse.Namespace) -> int:
    from .models import CaseInput

    policy = load_policy(a.policy)
    case = CaseInput.model_validate(_load_case(a.case))
    sig = compute_signals(case, policy)
    router = Router(policy)
    ctx = {"complexity": sig.complexity, "risk": sig.rule_risk, "modality": sig.modality,
           "customer_tier": sig.customer_tier, "amount_count": sig.amount_count}
    out({"signals": sig.model_dump(),
         "classify_route": router.route("classify", ctx).model_dump(),
         "extract_route_if_refund": router.route("extract", {**ctx, "intent": "refund_request"}).model_dump()})
    return 0


def cmd_policy(a: argparse.Namespace) -> int:
    p = load_policy(a.policy)
    print(f"policy OK: {p.policy.name} v{p.version}, owner={p.policy.owner}, {len(p.rules)} rules, "
          f"{len(p.models)} models, approval threshold {p.approval.value_threshold:.0f} {p.policy.currency}")
    return 0


def cmd_demo(a: argparse.Namespace) -> int:
    from .demo import run_demo

    return run_demo(a)


def main(argv: Optional[list[str]] = None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
    except Exception:
        pass
    ap = argparse.ArgumentParser(prog="refund_workflow", description="Refund Desk workflow CLI")
    ap.add_argument("--db", default=os.environ.get("RW_DB_PATH", DEFAULT_DB))
    ap.add_argument("--policy", default=None)
    ap.add_argument("--provider", default=None, choices=["mock", "openai"])
    sub = ap.add_subparsers(dest="cmd", required=True)

    def add_provider_opts(p: argparse.ArgumentParser) -> None:
        p.add_argument("--inject", action="append", default=[], metavar="KIND[:TIMES][@MODEL_PREFIX]",
                       help="mock provider only: inject faults (timeout, rate_limit, server_error, bad_request, "
                            "invalid_json, schema_violation, wrong_amount)")
        p.add_argument("--ambient", action="store_true", help="mock provider only: enable random ambient faults")

    p = sub.add_parser("submit", help="accept a case (event) and return a job id; does not process it")
    p.add_argument("--case", required=True)
    p.add_argument("--event-id")
    p.set_defaults(fn=cmd_submit)

    for name in ("run", "resume"):
        p = sub.add_parser(name, help="run (or resume) a case until it finishes, pauses or needs a human")
        p.add_argument("case_id")
        p.add_argument("--crash-after", choices=STEPS, help="kill the process right after this step's checkpoint")
        p.add_argument("--crash-before-checkpoint", choices=STEPS,
                       help="kill the process after this step's side effects but before its checkpoint")
        add_provider_opts(p)
        p.set_defaults(fn=cmd_run)

    p = sub.add_parser("worker", help="process all queued/interrupted runs")
    add_provider_opts(p)
    p.set_defaults(fn=cmd_worker)

    p = sub.add_parser("status")
    p.add_argument("case_id")
    p.set_defaults(fn=cmd_status)

    p = sub.add_parser("trace")
    p.add_argument("case_id")
    p.add_argument("--kind")
    p.add_argument("--width", type=int, default=160)
    p.set_defaults(fn=cmd_trace)

    for name in ("approve", "reject", "edit", "decide"):
        p = sub.add_parser(name, help=f"record an approval decision ({name})")
        p.add_argument("case_id")
        p.add_argument("--approver", required=True, help="named approver from the policy directory")
        p.add_argument("--note", default="")
        p.add_argument("--amount", type=float, help="edit only: reduced refund amount")
        p.add_argument("--no-resume", action="store_true")
        if name == "decide":
            p.add_argument("--decision", required=True, choices=["approve", "reject", "edit"])
            p.set_defaults(fn=cmd_decide)
        else:
            p.set_defaults(fn=lambda ns, n=name: cmd_decide(ns, n))
        add_provider_opts(p)

    p = sub.add_parser("approvals", help="list/show approvals; 'tick' sends reminders/escalations (never approves)")
    p.add_argument("action", choices=["list", "show", "tick"])
    p.add_argument("case_id", nargs="?")
    p.add_argument("--status")
    p.add_argument("--now", help="ISO timestamp to simulate the passing of time (tick)")
    p.set_defaults(fn=cmd_approvals)

    p = sub.add_parser("queue", help="human queue")
    p.add_argument("action", choices=["list", "resolve"], nargs="?", default="list")
    p.add_argument("case_id", nargs="?")
    p.add_argument("--note")
    p.set_defaults(fn=cmd_queue)

    p = sub.add_parser("explain-route", help="show signals and routing for a case file without calling a model")
    p.add_argument("--case", required=True)
    p.set_defaults(fn=cmd_explain_route)

    p = sub.add_parser("check-policy", help="validate the routing policy file")
    p.set_defaults(fn=cmd_policy)

    p = sub.add_parser("demo", help="scripted end-to-end demonstration on a temporary database")
    p.set_defaults(fn=cmd_demo)

    args = ap.parse_args(argv)
    try:
        return args.fn(args)
    except ConfigError as exc:
        print(f"CONFIG ERROR: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
