"""Rule router: ordered, first-match-wins, every decision carries rule id + reason + policy version."""
from __future__ import annotations

from typing import Any, Optional

from .config import STAGES, Policy
from .models import RoutingDecision


class UnknownRoute(Exception):
    """Raised when routing cannot produce a safe tier (never guess)."""


def _match_value(cond: Any, actual: Any) -> bool:
    if actual is None:
        return False
    if isinstance(cond, list):
        return actual in cond
    return actual == cond


def condition_matches(when: dict[str, Any], ctx: dict[str, Any]) -> bool:
    for key, cond in when.items():
        if key.endswith("_gte"):
            actual = ctx.get(key[:-4])
            if actual is None or actual < cond:
                return False
        else:
            if not _match_value(cond, ctx.get(key)):
                return False
    return True


class Router:
    def __init__(self, policy: Policy):
        self.policy = policy

    def route(self, stage: str, ctx: dict[str, Any]) -> RoutingDecision:
        """ctx keys: intent, complexity, risk, modality, customer_tier, window_status, amount_count ..."""
        if stage not in STAGES:
            raise UnknownRoute(f"unknown stage '{stage}'")
        for rule in self.policy.rules:  # ordered: first match wins
            if stage in rule.stages and condition_matches(rule.when, ctx):
                return self._decision(stage, rule.tier, rule.id, rule.reason, ctx)
        tier = self.policy.policy.default_tier_by_stage[stage]
        return self._decision(stage, tier, "DEFAULT", self.policy.policy.default_reason[stage], ctx)

    def _decision(self, stage: str, tier: str, rule_id: str, reason: str, ctx: dict[str, Any]) -> RoutingDecision:
        models = self.policy.tiers[tier].models
        if not models:
            raise UnknownRoute(f"tier '{tier}' has no models")
        keys = ("intent", "complexity", "risk", "modality", "customer_tier", "window_status", "amount_count")
        return RoutingDecision(
            stage=stage,
            tier=tier,
            model=models[0],
            rule_id=rule_id,
            reason=reason,
            policy_version=self.policy.version,
            signals={k: ctx.get(k) for k in keys if ctx.get(k) is not None},
        )


def next_tier(policy: Policy, tier: str) -> Optional[str]:
    return policy.tiers[tier].escalate_to
