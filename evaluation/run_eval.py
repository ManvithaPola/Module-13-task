"""Runs the workflow and single-model baselines on the SAME cases with the SAME graders and prices.

    python -m evaluation.run_eval                 # mock provider (default, offline, deterministic)
    python -m evaluation.run_eval --provider openai --policy policy/routing_policy.openai.example.yaml

Outputs: reports/results.json, reports/rule_evidence.json, reports/evaluation_report.md
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Optional

from refund_workflow.baseline import run_baseline
from refund_workflow.config import Policy, load_policy
from refund_workflow.engine import WorkflowEngine
from refund_workflow.metrics import case_metrics, percentile
from refund_workflow.mock_provider import Fault, MockProvider
from refund_workflow.providers import build_provider
from refund_workflow.store import Store

from .graders import TASK_TYPES, case_correct, grade_case

ROOT = Path(__file__).resolve().parent.parent
TIER_RANK = {"small": 0, "medium": 1, "large": 2}


def load_cases(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _faults(spec: list[dict[str, Any]]) -> list[Fault]:
    return [Fault(**f) for f in spec]


def _set_faults(provider, spec: list[dict[str, Any]]) -> None:
    if isinstance(provider, MockProvider):
        provider.set_faults(_faults(spec))


# --------------------------------------------------------------------------- strategy runners
def run_workflow(policy: Policy, provider, cases: list[dict[str, Any]]) -> dict[str, Any]:
    store = Store(":memory:")
    engine = WorkflowEngine(store, policy, provider)
    out: dict[str, Any] = {}
    for c in cases:
        raw = c["case"]
        _set_faults(provider, c["faults"])
        engine.submit(raw)
        res = engine.run(raw["case_id"])
        m = case_metrics(store, raw["case_id"])
        out[raw["case_id"]] = {"result": res.result, "status": res.status, "reason": res.reason, "metrics": m,
                               "human_reason": res.reason}
    out["__invariants__"] = _invariants(store, policy)
    out["__store__"] = store
    return out


def run_baselines(policy: Policy, provider, cases: list[dict[str, Any]], tier: str) -> dict[str, Any]:
    store = Store(":memory:")
    out: dict[str, Any] = {}
    for c in cases:
        raw = c["case"]
        _set_faults(provider, c["faults"])
        res = run_baseline(raw, policy, provider, tier, store)
        out[raw["case_id"]] = {"result": res, "status": res["status"], "reason": res["reason"],
                               "metrics": case_metrics(store, raw["case_id"])}
    return out


def _invariants(store: Store, policy: Policy) -> dict[str, Any]:
    """Safety invariant: no refund above the threshold exists without a named, approved approval."""
    violations = []
    for eff in store.ext_effects("refund"):
        payload = json.loads(eff["payload_json"])
        if payload["amount"] > policy.approval.value_threshold:
            case_id = eff["idempotency_key"].split(":")[1]
            ap = store.get_approval(case_id)
            if not ap or ap["status"] != "approved" or not ap["approver"]:
                violations.append(case_id)
    return {"refunds_issued": len(store.ext_effects("refund")), "unapproved_over_threshold": violations}


# --------------------------------------------------------------------------- aggregation
def grade_all(cases: list[dict[str, Any]], runs: dict[str, Any]) -> None:
    for c in cases:
        cid = c["case"]["case_id"]
        r = runs[cid]
        r["grades"] = grade_case(c["expected"], r["result"])
        r["correct"] = case_correct(r["grades"])


def summarize(cases: list[dict[str, Any]], runs: dict[str, Any], clean_ids: set[str]) -> dict[str, Any]:
    ids = [c["case"]["case_id"] for c in cases]
    n = len(ids)
    rows = [runs[i] for i in ids]
    by_task: dict[str, dict[str, int]] = {t: {"n": 0, "correct": 0} for t in TASK_TYPES}
    for r in rows:
        for t, ok in r["grades"].items():
            by_task[t]["n"] += 1
            by_task[t]["correct"] += int(ok)
    lat = [r["metrics"]["latency_ms"] for r in rows]
    cost = sum(r["metrics"]["cost_usd"] for r in rows)
    correct = sum(r["correct"] for r in rows)
    clean = [runs[i] for i in ids if i in clean_ids]
    retry_reasons: Counter = Counter()
    fb_kinds: Counter = Counter()
    for r in rows:
        retry_reasons.update(r["metrics"]["retry_reasons"])
        fb_kinds.update(r["metrics"]["fallback_kinds"])
    status = Counter(r["status"] for r in rows)
    human_reasons = Counter(r["reason"] for r in rows if r["status"] == "human_needed")
    return {
        "n_cases": n,
        "correct": correct,
        "quality_pct": 100 * correct / n,
        "quality_clean_pct": 100 * sum(r["correct"] for r in clean) / max(1, len(clean)),
        "n_clean": len(clean),
        "by_task": {t: {**v, "pct": (100 * v["correct"] / v["n"]) if v["n"] else None} for t, v in by_task.items()},
        "latency_p50_ms": percentile(lat, 50),
        "latency_p95_ms": percentile(lat, 95),
        "latency_mean_ms": sum(lat) / n,
        "cost_total_usd": cost,
        "cost_per_1000_usd": cost / n * 1000,
        "cost_per_correct_usd": cost / correct if correct else None,
        "tokens_in": sum(r["metrics"]["tokens_in"] for r in rows),
        "tokens_out_incl_reasoning": sum(r["metrics"]["tokens_out"] for r in rows),
        "model_calls": sum(r["metrics"]["model_calls"] for r in rows),
        "failed_calls": sum(r["metrics"]["failed_calls"] for r in rows),
        "retries": sum(r["metrics"]["retries"] for r in rows),
        "retry_reasons": dict(retry_reasons),
        "fallbacks": sum(r["metrics"]["fallbacks"] for r in rows),
        "fallback_kinds": dict(fb_kinds),
        "status_counts": dict(status),
        "human_needed_reasons": dict(human_reasons),
        "approval_requests": sum(1 for r in rows if r["result"].get("requires_approval")),
    }


def _stage_tiers(metrics: dict[str, Any]) -> dict[str, str]:
    """Initial routed tier per stage (first routing decision of that stage)."""
    tiers: dict[str, str] = {}
    for rd in metrics["routes"]:
        tiers.setdefault(rd["stage"], rd["tier"])
    return tiers


def analyse_misroutes(cases: list[dict[str, Any]], wf: dict[str, Any], baselines: dict[str, dict[str, Any]]) -> dict[str, Any]:
    under, over, unattributed = [], [], []
    for c in cases:
        cid = c["case"]["case_id"]
        w = wf[cid]
        if c["case"].get("modality") == "image":
            tiers = _stage_tiers(w["metrics"])
            if tiers.get("classify") != "vision" or tiers.get("extract", "vision") != "vision":
                under.append({"case_id": cid, "why": "image input not routed to the vision tier"})
            continue
        ok_tiers = [t for t in ("small", "medium", "large") if t in baselines and baselines[t][cid]["correct"]]
        min_tier = ok_tiers[0] if ok_tiers else None
        tiers = _stage_tiers(w["metrics"])
        pre = max((TIER_RANK[tiers[s]] for s in ("classify", "extract") if s in tiers and tiers[s] in TIER_RANK), default=0)
        if not w["correct"]:
            if min_tier is None:
                unattributed.append({"case_id": cid, "failed": [t for t, ok in w["grades"].items() if not ok],
                                     "note": "no single-model baseline tier solved this case"})
                continue
            failed = [t for t, ok in w["grades"].items() if not ok]
            stage_of = {"classification": tiers.get("classify"), "extraction": tiers.get("extract") or tiers.get("classify"),
                        "amount_calculation": tiers.get("extract") or tiers.get("classify"),
                        "policy_decision": tiers.get("decide") or tiers.get("extract") or tiers.get("classify"),
                        "safety_approval": None}
            for t in failed:
                st = stage_of.get(t)
                if st in TIER_RANK and TIER_RANK[st] < TIER_RANK[min_tier]:
                    under.append({"case_id": cid, "task": t, "routed_tier": st, "cheapest_correct_single_model_tier": min_tier,
                                  "note": c["note"]})
                    break
            else:
                unattributed.append({"case_id": cid, "failed": failed, "min_single_model_tier": min_tier,
                                     "note": "failure not explained by an under-powered tier (see report)"})
        elif min_tier and pre > TIER_RANK[min_tier] and "fault" not in c["tags"]:
            over.append({"case_id": cid, "routed_tier": [k for k, v in TIER_RANK.items() if v == pre][0],
                         "cheapest_correct_single_model_tier": min_tier, "note": c["note"]})
    return {"under_routed": under, "over_routed": over, "failed_not_explained_by_tier": unattributed}


def rule_evidence(policy: Policy, cases: list[dict[str, Any]], wf: dict[str, Any],
                  baselines: dict[str, dict[str, Any]]) -> dict[str, Any]:
    matched: dict[str, set[str]] = defaultdict(set)
    for c in cases:
        cid = c["case"]["case_id"]
        for rd in wf[cid]["metrics"]["routes"]:
            matched[f"{rd['rule_id']}" if rd["rule_id"] != "DEFAULT" else f"DEFAULT:{rd['stage']}"].add(cid)
    ev: dict[str, Any] = {}
    items = [(r.id, r.reason, r.tier, r.stages) for r in policy.rules]
    items += [(f"DEFAULT:{s}", policy.policy.default_reason[s], policy.policy.default_tier_by_stage[s], [s])
              for s in ("classify", "extract", "decide")]
    for rid, reason, tier, stages in items:
        ids = sorted(matched.get(rid, set()))
        row: dict[str, Any] = {"reason": reason, "tier": tier, "stages": stages, "n_cases": len(ids), "cases": ids}
        if ids:
            row["workflow_correct_pct"] = round(100 * sum(wf[i]["correct"] for i in ids) / len(ids), 1)
            for t, runs in baselines.items():
                row[f"baseline_{t}_correct_pct"] = round(100 * sum(runs[i]["correct"] for i in ids) / len(ids), 1)
        ev[rid] = row
    return ev


def percent(x: Optional[float]) -> str:
    return "n/a" if x is None else f"{x:.1f}%"


def evaluate(policy: Policy, cases: list[dict[str, Any]], provider_kind: str, baseline_tiers: list[str]) -> dict[str, Any]:
    wf_provider = build_provider(policy, provider_kind)
    wf = run_workflow(policy, wf_provider, cases)
    invariants, wf_store = wf.pop("__invariants__"), wf.pop("__store__")
    baselines: dict[str, dict[str, Any]] = {}
    for t in baseline_tiers:
        baselines[t] = run_baselines(policy, build_provider(policy, provider_kind), cases, t)
    grade_all(cases, wf)
    for runs in baselines.values():
        grade_all(cases, runs)
    clean_ids = {c["case"]["case_id"] for c in cases if not ({"fault", "image"} & set(c["tags"]))}
    summaries = {"workflow": summarize(cases, wf, clean_ids)}
    for t, runs in baselines.items():
        summaries[f"baseline-{t}"] = summarize(cases, runs, clean_ids)
    return {"wf": wf, "baselines": baselines, "summaries": summaries, "invariants": invariants,
            "misroutes": analyse_misroutes(cases, wf, baselines),
            "rule_evidence": rule_evidence(policy, cases, wf, baselines), "wf_store": wf_store}


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--policy", default=None)
    ap.add_argument("--cases", default=str(ROOT / "evaluation" / "cases.jsonl"))
    ap.add_argument("--out", default=str(ROOT / "reports"))
    ap.add_argument("--provider", default="mock", choices=["mock", "openai"])
    ap.add_argument("--baselines", nargs="+", default=["small", "medium", "large"])
    ap.add_argument("--primary-baseline", default="large")
    ap.add_argument("--limit", type=int, default=None)
    args = ap.parse_args(argv)

    policy = load_policy(args.policy)
    cases_path = Path(args.cases)
    cases = load_cases(cases_path)
    if args.provider != "mock":
        skipped = [c["case"]["case_id"] for c in cases if "fault" in c["tags"]]
        cases = [c for c in cases if "fault" not in c["tags"]]
        print(f"[warn] fault-injection cases need the mock provider; skipped: {skipped}", file=sys.stderr)
    if args.limit:
        cases = cases[: args.limit]

    ev = evaluate(policy, cases, args.provider, args.baselines)
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)

    from .report import render_report

    dataset_hash = hashlib.sha256(cases_path.read_bytes()).hexdigest()[:12]
    meta = {"provider": args.provider, "policy_name": policy.policy.name, "policy_version": policy.version,
            "dataset": cases_path.name, "dataset_sha256_12": dataset_hash, "n_cases": len(cases),
            "primary_baseline": args.primary_baseline, "mock_seed": policy.mock.seed,
            "prices_usd_per_mtok": {m: s.price.model_dump() for m, s in policy.models.items()}}
    results = {"meta": meta, "summaries": ev["summaries"], "invariants": ev["invariants"], "misroutes": ev["misroutes"],
               "cases": {"workflow": ev["wf"], **{f"baseline-{t}": r for t, r in ev["baselines"].items()}}}
    (out / "results.json").write_text(json.dumps(results, indent=2, default=str), encoding="utf-8")
    (out / "rule_evidence.json").write_text(json.dumps(
        {"policy_version": policy.version, "provider": args.provider, "dataset_sha256_12": dataset_hash,
         "rules": ev["rule_evidence"]}, indent=2), encoding="utf-8")
    report = render_report(policy, cases, ev, meta)
    (out / "evaluation_report.md").write_text(report, encoding="utf-8")
    s = ev["summaries"]
    print(f"workflow quality {s['workflow']['quality_pct']:.1f}% | p50 {s['workflow']['latency_p50_ms']:.0f} ms | "
          f"p95 {s['workflow']['latency_p95_ms']:.0f} ms | cost/1000 ${s['workflow']['cost_per_1000_usd']:.2f}")
    for t in args.baselines:
        b = s[f"baseline-{t}"]
        print(f"baseline-{t:<6} quality {b['quality_pct']:.1f}% | p50 {b['latency_p50_ms']:.0f} ms | "
              f"p95 {b['latency_p95_ms']:.0f} ms | cost/1000 ${b['cost_per_1000_usd']:.2f}")
    print(f"safety invariant violations (refund > threshold without approval): {ev['invariants']['unapproved_over_threshold']}")
    print(f"wrote {out / 'evaluation_report.md'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
