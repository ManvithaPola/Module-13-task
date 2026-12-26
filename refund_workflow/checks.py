"""Independent checks run in parallel (fan-out / fan-in) and merged by a deterministic rule.

Merge rule (no model involved):
  * any branch that errored or timed out  -> merged status 'incomplete'  (human review; never dropped)
  * any branch that reports 'conflict'    -> merged status 'conflict'    (human review)
  * otherwise                             -> 'ok'; 'flag' results raise risk / force a denial.
"""
from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from typing import Any, Callable

from .config import Policy
from .store import Store

Branch = Callable[[dict[str, Any]], dict[str, Any]]


def fraud_screen(f: dict[str, Any]) -> dict[str, Any]:
    if f["fraud_wording"] or f["legal_wording"]:
        return {"status": "flag", "detail": "fraud/legal wording present", "raise_risk": True}
    return {"status": "pass", "detail": "no fraud or legal wording"}


def eligibility_window(f: dict[str, Any]) -> dict[str, Any]:
    return {"status": "pass", "detail": f"{f['days_since_purchase']}d since purchase, window {f['window_days']}d "
                                         f"=> {f['window_status']}", "window_status": f["window_status"]}


def duplicate_refund(f: dict[str, Any]) -> dict[str, Any]:
    if f["refundable_max"] <= 0:
        return {"status": "flag", "detail": "order has nothing left to refund", "must_deny": True}
    return {"status": "pass", "detail": f"{f['refundable_max']:.2f} still refundable"}


def evidence_consistency(f: dict[str, Any]) -> dict[str, Any]:
    problems = []
    if f["extracted_order_id"] and f["extracted_order_id"].upper() != f["order_id"].upper():
        problems.append(f"order id in text {f['extracted_order_id']} != system record {f['order_id']}")
    if f["extracted_total"] is None or abs(f["extracted_total"] - f["order_total"]) > 0.01:
        problems.append(f"total in text {f['extracted_total']} != system record {f['order_total']}")
    if problems:
        return {"status": "conflict", "detail": "; ".join(problems)}
    return {"status": "pass", "detail": "extracted order id and total agree with the system of record"}


DEFAULT_BRANCHES: dict[str, Branch] = {
    "fraud_screen": fraud_screen,
    "eligibility_window": eligibility_window,
    "duplicate_refund": duplicate_refund,
    "evidence_consistency": evidence_consistency,
}


def run_parallel_checks(policy: Policy, facts: dict[str, Any], branches: dict[str, Branch] | None = None) -> dict[str, Any]:
    branches = branches or DEFAULT_BRANCHES
    cfg = policy.parallel
    results: dict[str, dict[str, Any]] = {}
    pool = ThreadPoolExecutor(max_workers=cfg.max_concurrency)
    try:
        futures = {name: pool.submit(fn, dict(facts)) for name, fn in branches.items()}
        deadline = time.monotonic() + cfg.branch_timeout_s
        for name, fut in futures.items():
            try:
                results[name] = fut.result(timeout=max(0.0, deadline - time.monotonic()))
            except FutureTimeout:
                fut.cancel()
                results[name] = {"status": "timeout", "detail": f"no result within {cfg.branch_timeout_s}s"}
            except Exception as exc:  # a failed branch must be visible, not swallowed
                results[name] = {"status": "error", "detail": f"{type(exc).__name__}: {exc}"}
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    return {"branches": results, "merge": merge_results(results, list(branches))}


def merge_results(results: dict[str, dict[str, Any]], expected: list[str]) -> dict[str, Any]:
    missing = [n for n in expected if n not in results or results[n].get("status") in ("timeout", "error")]
    conflicts = [n for n, r in results.items() if r.get("status") == "conflict"]
    flags = [n for n, r in results.items() if r.get("status") == "flag"]
    status = "incomplete" if missing else "conflict" if conflicts else "ok"
    return {
        "status": status,
        "missing": missing,
        "conflicts": {n: results[n]["detail"] for n in conflicts},
        "flags": flags,
        "raise_risk": any(results[n].get("raise_risk") for n in flags),
        "must_deny": any(results[n].get("must_deny") for n in flags),
    }
