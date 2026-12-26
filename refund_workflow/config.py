"""Loads and validates the versioned routing policy (YAML)."""
from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any, Literal, Optional

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_POLICY_PATH = ROOT / "policy" / "routing_policy.yaml"

STAGES = ("classify", "extract", "decide")
TIERS = ("small", "medium", "large", "vision")


class ConfigError(Exception):
    """Invalid or incomplete configuration (policy file, credentials, ...)."""


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class PolicyMeta(_Strict):
    name: str
    version: str
    owner: str
    currency: str = "INR"
    evidence_report: str
    rule_evidence_file: str
    default_tier_by_stage: dict[str, str]
    default_reason: dict[str, str]


class Price(_Strict):
    input_per_mtok: float = Field(ge=0)
    output_per_mtok: float = Field(ge=0)


class ModelSpec(_Strict):
    tier: str
    provider: Literal["mock", "openai"] = "mock"
    model_name: Optional[str] = None
    supports_image: bool = False
    price: Price


class TierSpec(_Strict):
    models: list[str] = Field(min_length=1)
    escalate_to: Optional[str] = None


class Rule(_Strict):
    id: str
    stages: list[str]
    when: dict[str, Any]
    tier: str
    reason: str = Field(min_length=10)
    evidence: str = Field(min_length=3)


class Complexity(_Strict):
    medium_amount_count: int
    high_amount_count: int
    medium_text_len: int


class ValueRisk(_Strict):
    medium_order_value: float
    high_order_value: float


class SignalsCfg(_Strict):
    legal_keywords: list[str]
    fraud_keywords: list[str]
    multi_step_markers: list[str]
    complexity: Complexity
    value_risk: ValueRisk
    max_text_len: int = 5000


class BusinessRules(_Strict):
    windows_days: dict[str, int]
    gold_grace_days: int
    catalog: dict[str, str]


class ClassificationCfg(_Strict):
    confidence_threshold: float = Field(ge=0, le=1)


class RetryCfg(_Strict):
    attempts_per_model: int = Field(ge=1, le=10)
    timeout_s: float = Field(gt=0)
    backoff_base_s: float = Field(ge=0)
    backoff_max_s: float = Field(ge=0)
    max_tier_escalations: int = Field(ge=0, le=3)
    escalate_on_invalid_output: bool
    alt_provider_on_outage: bool
    escalate_on_outage: bool


class LimitsCfg(_Strict):
    max_cost_usd_per_case: float = Field(gt=0)
    max_latency_ms_per_case: float = Field(gt=0)


class ParallelCfg(_Strict):
    max_concurrency: int = Field(ge=1)
    branch_timeout_s: float = Field(gt=0)


class EventsCfg(_Strict):
    max_delivery_attempts: int = Field(ge=1)


class NewPolicyPeriod(_Strict):
    enabled: bool = False
    until: str = ""


class Approver(_Strict):
    role: str
    limit: Optional[float] = None


class ApprovalCfg(_Strict):
    value_threshold: float = Field(ge=0)
    high_risk_requires_approval: bool
    new_policy_period: NewPolicyPeriod
    reminder_after_hours: float
    escalate_after_hours: float
    escalation_role: str
    roles_for: dict[str, list[str]]
    approvers: dict[str, Approver]


class MockCfg(_Strict):
    seed: int = 13
    ambient_transient_rate: float = 0.0
    ambient_invalid_rate: float = 0.0
    tail_rate: float = 0.0
    tail_multiplier: float = 1.0
    latency_ms: dict[str, dict[str, float]]


class Policy(_Strict):
    policy: PolicyMeta
    models: dict[str, ModelSpec]
    tiers: dict[str, TierSpec]
    rules: list[Rule]
    signals: SignalsCfg
    business_rules: BusinessRules
    classification: ClassificationCfg
    retries: RetryCfg
    limits: LimitsCfg
    parallel: ParallelCfg
    events: EventsCfg
    approval: ApprovalCfg
    mock: MockCfg

    @property
    def version(self) -> str:
        return self.policy.version

    @model_validator(mode="after")
    def _cross_checks(self) -> "Policy":
        errs: list[str] = []
        for tier, spec in self.tiers.items():
            if tier not in TIERS:
                errs.append(f"unknown tier '{tier}'")
            if spec.escalate_to and spec.escalate_to not in self.tiers:
                errs.append(f"tier '{tier}' escalates to unknown tier '{spec.escalate_to}'")
            for m in spec.models:
                if m not in self.models:
                    errs.append(f"tier '{tier}' references unknown model '{m}'")
                elif self.models[m].tier != tier:
                    errs.append(f"model '{m}' is declared as tier '{self.models[m].tier}' but listed under '{tier}'")
        for stage in STAGES:
            t = self.policy.default_tier_by_stage.get(stage)
            if t not in self.tiers:
                errs.append(f"default tier for stage '{stage}' is missing or unknown ({t!r})")
            if not self.policy.default_reason.get(stage):
                errs.append(f"default reason for stage '{stage}' is missing")
        seen: set[str] = set()
        for r in self.rules:
            if r.id in seen:
                errs.append(f"duplicate rule id '{r.id}'")
            seen.add(r.id)
            if r.tier not in self.tiers:
                errs.append(f"rule '{r.id}' selects unknown tier '{r.tier}'")
            for s in r.stages:
                if s not in STAGES:
                    errs.append(f"rule '{r.id}' has unknown stage '{s}'")
        for who, a in self.approval.approvers.items():
            if a.role not in {r for roles in self.approval.roles_for.values() for r in roles}:
                errs.append(f"approver '{who}' has role '{a.role}' that is not allowed for any approval reason")
        if self.approval.escalation_role not in {a.role for a in self.approval.approvers.values()}:
            errs.append("escalation_role has no approver")
        if self.approval.escalate_after_hours <= self.approval.reminder_after_hours:
            errs.append("escalate_after_hours must be greater than reminder_after_hours")
        for pat in self.signals.legal_keywords + self.signals.fraud_keywords + self.signals.multi_step_markers:
            try:
                re.compile(pat)
            except re.error as exc:
                errs.append(f"invalid signal regex {pat!r}: {exc}")
        if errs:
            raise ValueError("; ".join(errs))
        return self


def load_policy(path: str | os.PathLike | None = None) -> Policy:
    p = Path(path or os.environ.get("RW_POLICY_PATH") or DEFAULT_POLICY_PATH)
    if not p.is_absolute() and not p.exists():
        p = ROOT / p
    if not p.exists():
        raise ConfigError(f"Policy file not found: {p}")
    try:
        raw = yaml.safe_load(p.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise ConfigError(f"Policy file {p} is not valid YAML: {exc}") from exc
    try:
        return Policy.model_validate(raw)
    except ValidationError as exc:
        raise ConfigError(f"Policy file {p} failed validation:\n{exc}") from exc


def check_credentials(policy: Policy, provider: str) -> None:
    """Fail early and clearly when a real provider is requested without credentials."""
    if provider == "openai":
        if not os.environ.get("OPENAI_API_KEY"):
            raise ConfigError(
                "RW_PROVIDER=openai requires the OPENAI_API_KEY environment variable "
                "(see .env.example). Use RW_PROVIDER=mock to run without credentials."
            )
        missing = [m for m, s in policy.models.items() if s.provider == "openai" and not s.model_name]
        if missing:
            raise ConfigError(f"Policy models without model_name for the openai provider: {missing}")
    elif provider != "mock":
        raise ConfigError(f"Unknown provider '{provider}' (expected 'mock' or 'openai')")
