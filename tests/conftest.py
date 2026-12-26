from __future__ import annotations

import copy
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from refund_workflow.config import Policy, load_policy  # noqa: E402
from refund_workflow.engine import WorkflowEngine  # noqa: E402
from refund_workflow.mock_provider import Fault, MockProvider  # noqa: E402
from refund_workflow.store import Store  # noqa: E402


class TweakProvider(MockProvider):
    """Mock provider whose answers can be altered per task (to simulate a model that is wrong but well-formed)."""

    def __init__(self, *a: Any, **kw: Any):
        super().__init__(*a, **kw)
        self.tweaks: dict[str, Callable[[dict], dict]] = {}

    def _answer(self, req, tier):  # type: ignore[override]
        body, reasoning = super()._answer(req, tier)
        if req.task in self.tweaks:
            body = self.tweaks[req.task](dict(body))
        return body, reasoning


@dataclass
class Env:
    policy: Policy
    store: Store
    provider: TweakProvider
    engine: WorkflowEngine

    def go(self, case: dict, **kw: Any):
        self.engine.submit(case)
        return self.engine.run(case["case_id"], **kw)

    def calls(self, task: Optional[str] = None, model: Optional[str] = None) -> list:
        return [c for c in self.provider.calls if (task is None or c.task == task) and (model is None or c.model == model)]

    def refunds(self, case_id: Optional[str] = None) -> list:
        return [e for e in self.store.ext_effects("refund") if case_id is None or case_id in e["idempotency_key"]]

    def trace(self, case_id: str, kind: Optional[str] = None) -> list:
        return self.store.get_trace(case_id, kind)


def make_env(policy: Policy, faults: Optional[list[Fault]] = None, db: str = ":memory:", branches=None) -> Env:
    store = Store(db)
    provider = TweakProvider(policy, faults=faults, ambient=False)
    return Env(policy, store, provider, WorkflowEngine(store, policy, provider, branches=branches))


def case(case_id: str = "T1", text: Optional[str] = None, total: float = 1299, days: int = 10, order_id: str = "A1001",
         tier: str = "standard", refunded: float = 0.0, order: bool = True, **extra: Any) -> dict:
    from datetime import date, timedelta

    recv = date(2026, 12, 20)
    c: dict[str, Any] = {
        "case_id": case_id, "customer_id": "c@example.com", "customer_tier": tier, "channel": "email",
        "received_at": recv.isoformat(),
        "text": text if text is not None else
        f"Hi, my order #{order_id} arrived damaged. I paid Rs. {total:,.0f} in total and want a refund of Rs. {total:,.0f}.",
    }
    if order:
        c["order_record"] = {"order_id": order_id, "total": total, "refunded_so_far": refunded,
                             "purchase_date": (recv - timedelta(days=days)).isoformat()}
    c.update(extra)
    return c


HIGH_VALUE = dict(total=72000, order_id="L2001")


@pytest.fixture
def policy() -> Policy:
    return load_policy()


@pytest.fixture
def env(policy: Policy) -> Env:
    return make_env(policy)


def policy_with(policy: Policy, **sections: dict) -> Policy:
    """Return a modified deep copy of the policy (validated)."""
    raw = copy.deepcopy(policy.model_dump())
    for section, changes in sections.items():
        raw[section].update(changes)
    return Policy.model_validate(raw)
