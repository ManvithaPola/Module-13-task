"""Resilient model caller: bounded retries, validation feedback, explicit fallback chain, budgets.

Fallback order (see docs/workflow_diagram.md):
  1. primary model of the selected tier, up to `attempts_per_model` calls
       - transient error (timeout/429/5xx): retry with bounded exponential backoff
       - invalid output (bad JSON/schema/semantics): retry with the validation error as feedback
  2. outage on the primary  -> alternate provider of the SAME tier (never a stronger tier)
  3. invalid output          -> next stronger tier (up to `max_tier_escalations`)
  4. anything left           -> HumanNeeded (the case goes to the human queue; nothing is guessed)
Permanent 4xx errors are never retried.
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from pydantic import BaseModel, ValidationError

from .config import Policy
from .prompts import build_prompt
from .providers import ModelRequest, ModelResponse, PermanentError, Provider, TransientError
from .store import Store


class HumanNeeded(Exception):
    """The workflow cannot safely continue: park the case in the human queue with its trace."""

    def __init__(self, reason: str, details: Optional[dict[str, Any]] = None):
        super().__init__(reason)
        self.reason = reason
        self.details = details or {}


class ValidationFailure(Exception):
    """Output parsed but is not acceptable. retry_same_model=False => go straight to a stronger tier."""

    def __init__(self, message: str, retry_same_model: bool = True):
        super().__init__(message)
        self.message = message
        self.retry_same_model = retry_same_model


class Budget:
    """Per-case cost and latency accounting, cumulative across crash/resume segments."""

    def __init__(self, policy: Policy, prior_cost: float = 0.0, prior_ms: float = 0.0):
        self.max_cost = policy.limits.max_cost_usd_per_case
        self.max_ms = policy.limits.max_latency_ms_per_case
        self.cost_usd = prior_cost
        self.prior_ms = prior_ms
        self.virtual_ms = 0.0
        self._t0 = time.perf_counter()

    def advance_virtual(self, ms: float) -> None:
        self.virtual_ms += ms

    def segment_ms(self) -> float:
        return self.virtual_ms + (time.perf_counter() - self._t0) * 1000

    def elapsed_ms(self) -> float:
        return self.prior_ms + self.segment_ms()

    def check(self) -> None:
        if self.cost_usd >= self.max_cost:
            raise HumanNeeded("cost_limit_reached", {"cost_usd": round(self.cost_usd, 6), "limit": self.max_cost})
        if self.elapsed_ms() >= self.max_ms:
            raise HumanNeeded("latency_limit_reached", {"elapsed_ms": round(self.elapsed_ms()), "limit": self.max_ms})


@dataclass
class CallOutcome:
    parsed: BaseModel
    model: str
    tier: str
    attempts: int
    escalations: int
    fallbacks: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class _TierResult:
    ok: Optional[CallOutcome] = None
    failure: Optional[str] = None  # "outage" | "invalid"
    detail: str = ""


class ModelCaller:
    def __init__(self, policy: Policy, provider: Provider, store: Store, case_id: str, budget: Budget,
                 segment: Callable[[], int], allow_fallback: bool = True):
        self.policy, self.provider, self.store = policy, provider, store
        self.case_id, self.budget, self._segment = case_id, budget, segment
        self.allow_fallback = allow_fallback
        self.total_attempts = 0

    # ----------------------------------------------------------------- logging
    def log(self, kind: str, step: str, data: dict[str, Any]) -> None:
        self.store.add_trace(self.case_id, self._segment(), kind, step, data)

    def price(self, model: str, tokens_in: int, tokens_out: int) -> float:
        p = self.policy.models[model].price
        return (tokens_in * p.input_per_mtok + tokens_out * p.output_per_mtok) / 1_000_000

    def _sleep(self, seconds: float) -> None:
        if self.provider.virtual:
            self.budget.advance_virtual(seconds * 1000)
        else:
            time.sleep(seconds)

    # ----------------------------------------------------------------- public
    def call(self, *, step: str, task: str, start_tier: str, payload: dict[str, Any], schema: type[BaseModel],
             validate: Optional[Callable[[BaseModel], None]] = None, has_image: bool = False) -> CallOutcome:
        tier, escalations = start_tier, 0
        fallbacks: list[dict[str, Any]] = []
        rcfg = self.policy.retries
        while True:
            res = self._run_tier(step, task, tier, payload, schema, validate, has_image, escalations, fallbacks)
            if res.ok:
                res.ok.fallbacks = fallbacks
                return res.ok
            nxt = self.policy.tiers[tier].escalate_to
            can_escalate = self.allow_fallback and nxt and escalations < rcfg.max_tier_escalations
            if res.failure == "invalid" and can_escalate and rcfg.escalate_on_invalid_output:
                self._fallback(step, fallbacks, "stronger_tier", tier, nxt, f"invalid output: {res.detail}")
            elif res.failure == "outage" and can_escalate and rcfg.escalate_on_outage:
                self._fallback(step, fallbacks, "stronger_tier", tier, nxt, f"provider outage: {res.detail}")
            else:
                reason = "provider_outage" if res.failure == "outage" else "invalid_output_exhausted"
                self.log("retries_exhausted", step, {"tier": tier, "reason": reason, "detail": res.detail})
                raise HumanNeeded(reason, {"step": step, "tier": tier, "detail": res.detail, "fallbacks": fallbacks})
            tier, escalations = nxt, escalations + 1

    # ----------------------------------------------------------------- internals
    def _fallback(self, step: str, fallbacks: list, kind: str, frm: str, to: str, reason: str) -> None:
        rec = {"kind": kind, "from": frm, "to": to, "reason": reason}
        fallbacks.append(rec)
        self.log("fallback", step, rec)

    def _run_tier(self, step, task, tier, payload, schema, validate, has_image, escalations, fallbacks) -> _TierResult:
        models = self.policy.tiers[tier].models
        if not self.allow_fallback or not self.policy.retries.alt_provider_on_outage:
            models = models[:1]
        last = _TierResult(failure="outage", detail="no model attempted")
        for idx, model in enumerate(models):
            res = self._try_model(step, task, tier, model, payload, schema, validate, has_image, escalations)
            if res.ok or res.failure == "invalid":
                return res
            last = res  # outage on this model
            if idx + 1 < len(models):
                self._fallback(step, fallbacks, "alt_provider", model, models[idx + 1], f"provider outage: {res.detail}")
        return last

    def _try_model(self, step, task, tier, model, payload, schema, validate, has_image, escalations) -> _TierResult:
        rcfg = self.policy.retries
        system, user = build_prompt(task, self.policy, payload)
        feedback: Optional[str] = None
        last_kind, last_detail = "outage", ""
        for attempt in range(1, rcfg.attempts_per_model + 1):
            self.budget.check()
            req = ModelRequest(task=task, model=model, system=system, user=user, payload=payload,
                               case_id=self.case_id, attempt=attempt, feedback=feedback,
                               timeout_s=rcfg.timeout_s, has_image=has_image)
            self.total_attempts += 1
            try:
                resp = self.provider.complete(req)
            except TransientError as exc:
                self._charge_latency(exc.latency_ms)
                self.log("model_call", step, {"model": model, "tier": tier, "task": task, "attempt": attempt,
                                              "outcome": "transient_error", "error": exc.kind, "status": exc.status,
                                              "latency_ms": exc.latency_ms, "cost_usd": 0.0, "tokens_in": 0,
                                              "tokens_out": 0})
                last_kind, last_detail = "outage", f"{model}: {exc.kind}"
                if attempt < rcfg.attempts_per_model:
                    delay = exc.retry_after_s if exc.retry_after_s is not None else rcfg.backoff_base_s * 2 ** (attempt - 1)
                    delay = min(delay, rcfg.backoff_max_s)
                    self.log("retry", step, {"model": model, "attempt": attempt, "reason": exc.kind,
                                             "backoff_s": delay})
                    self._sleep(delay)
                continue
            except PermanentError as exc:
                self._charge_latency(exc.latency_ms)
                self.log("model_call", step, {"model": model, "tier": tier, "task": task, "attempt": attempt,
                                              "outcome": "permanent_error", "error": exc.kind, "status": exc.status,
                                              "latency_ms": exc.latency_ms, "cost_usd": 0.0, "tokens_in": 0,
                                              "tokens_out": 0})
                raise HumanNeeded("permanent_provider_error",
                                  {"step": step, "model": model, "error": str(exc), "status": exc.status}) from exc

            cost = self.price(model, resp.tokens_in, resp.tokens_out + resp.reasoning_tokens)
            self.budget.cost_usd += cost
            self._charge_latency(resp.latency_ms)
            data = {"model": model, "tier": tier, "task": task, "attempt": attempt, "tokens_in": resp.tokens_in,
                    "tokens_out": resp.tokens_out, "reasoning_tokens": resp.reasoning_tokens,
                    "usage_estimated": resp.usage_estimated, "cost_usd": cost, "latency_ms": resp.latency_ms}
            try:
                parsed = self._parse(resp, schema)
                if validate:
                    validate(parsed)
            except ValidationFailure as vf:
                self.log("model_call", step, {**data, "outcome": "invalid_output", "error": vf.message})
                last_kind, last_detail = "invalid", f"{model}: {vf.message}"
                if not vf.retry_same_model:
                    self.log("escalate_now", step, {"model": model, "reason": vf.message})
                    return _TierResult(failure="invalid", detail=last_detail)
                feedback = vf.message
                if attempt < rcfg.attempts_per_model:
                    self.log("retry", step, {"model": model, "attempt": attempt, "reason": "invalid_output",
                                             "feedback": vf.message})
                continue
            self.log("model_call", step, {**data, "outcome": "ok"})
            return _TierResult(ok=CallOutcome(parsed=parsed, model=model, tier=tier, attempts=attempt,
                                              escalations=escalations))
        return _TierResult(failure=last_kind, detail=last_detail)

    def _charge_latency(self, ms: float) -> None:
        if self.provider.virtual:
            self.budget.advance_virtual(ms)

    @staticmethod
    def _parse(resp: ModelResponse, schema: type[BaseModel]) -> BaseModel:
        try:
            raw = json.loads(resp.text)
        except json.JSONDecodeError as exc:
            raise ValidationFailure(f"output is not valid JSON ({exc.msg} at char {exc.pos})") from exc
        if not isinstance(raw, dict):
            raise ValidationFailure("output must be a JSON object")
        try:
            return schema.model_validate(raw)
        except ValidationError as exc:
            msgs = "; ".join(f"{'.'.join(map(str, e['loc'])) or 'root'}: {e['msg']}" for e in exc.errors()[:5])
            raise ValidationFailure(f"output does not match the schema: {msgs}") from exc
