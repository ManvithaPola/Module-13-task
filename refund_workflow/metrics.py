"""Per-case metrics derived from the persisted trace (same code for workflow and baseline)."""
from __future__ import annotations

from collections import Counter
from typing import Any

from .store import Store


def case_metrics(store: Store, case_id: str) -> dict[str, Any]:
    trace = store.get_trace(case_id)
    calls = [e for e in trace if e["kind"] == "model_call"]
    ends = [e for e in trace if e["kind"] == "segment_end"]
    fallbacks = [e["data"] for e in trace if e["kind"] == "fallback"]
    retries = [e["data"] for e in trace if e["kind"] == "retry"]
    routes = [e["data"] for e in trace if e["kind"] == "routing_decision"]
    return {
        "cost_usd": sum(e["data"].get("cost_usd", 0.0) for e in calls),
        "latency_ms": sum(e["data"]["latency_ms"] for e in ends),
        "model_calls": len(calls),
        "failed_calls": sum(1 for e in calls if e["data"]["outcome"] != "ok"),
        "tokens_in": sum(e["data"].get("tokens_in", 0) for e in calls),
        "tokens_out": sum(e["data"].get("tokens_out", 0) + e["data"].get("reasoning_tokens", 0) for e in calls),
        "retries": len(retries),
        "retry_reasons": dict(Counter(r["reason"] for r in retries)),
        "fallbacks": len(fallbacks),
        "fallback_kinds": dict(Counter(f["kind"] for f in fallbacks)),
        "fallback_reasons": [f["reason"] for f in fallbacks],
        "routes": routes,
        "tiers_used": sorted({e["data"]["tier"] for e in calls}),
    }


def percentile(values: list[float], p: float) -> float:
    """Linear-interpolation percentile (p in 0..100)."""
    if not values:
        return 0.0
    xs = sorted(values)
    k = (len(xs) - 1) * p / 100
    lo, hi = int(k), min(int(k) + 1, len(xs) - 1)
    return xs[lo] + (xs[hi] - xs[lo]) * (k - lo)
