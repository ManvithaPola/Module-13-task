"""Durable workflow engine: explicit steps, checkpoint after every step, approval pause, crash/resume."""
from __future__ import annotations

import traceback
from dataclasses import dataclass
from typing import Any, Callable, Optional

from pydantic import ValidationError

from . import calc
from .approval import ApprovalService, approval_triggers
from .caller import Budget, HumanNeeded, ModelCaller, ValidationFailure
from .checks import DEFAULT_BRANCHES, Branch, run_parallel_checks
from .config import Policy
from .executor import ActionExecutor, faq_answer
from .models import (CaseInput, ClassificationOut, DecisionOut, ExtractionOut, RoutingDecision, raise_risk)
from .providers import Provider
from .router import Router, UnknownRoute
from .signals import compute_signals
from .store import Store
from .textparse import find_order_id, grounded_numbers, quote_in_source

STEPS = ["intake", "classify", "route", "extract", "compute", "checks", "decide", "approval_gate", "execute",
         "notify", "finalize"]
TERMINAL = {"completed", "rejected", "human_needed"}
BRANCH_OF = {"refund_request": "refund", "subscription_cancellation": "refund", "complaint": "complaint",
             "faq_question": "faq"}
REFUND_ONLY = {"extract", "compute", "checks", "decide"}


class SimulatedCrash(BaseException):
    """Simulates a process dying. BaseException so no workflow code can swallow it."""


class WaitingApproval(Exception):
    pass


@dataclass
class RunResult:
    case_id: str
    status: str
    result: dict[str, Any]
    reason: Optional[str] = None


class WorkflowEngine:
    def __init__(self, store: Store, policy: Policy, provider: Provider,
                 branches: Optional[dict[str, Branch]] = None):
        self.store, self.policy, self.provider = store, policy, provider
        self.router = Router(policy)
        self.approvals = ApprovalService(store, policy)
        self.executor = ActionExecutor(store, policy)
        self.branches = branches or DEFAULT_BRANCHES

    # ------------------------------------------------------------------ intake of a job
    def submit(self, raw_case: dict[str, Any]) -> dict[str, Any]:
        """Async-style acceptance: persist the job, return its id; processing happens in run()."""
        case_id = str(raw_case.get("case_id") or "").strip()
        if not case_id:
            raise ValueError("case has no case_id")
        created = self.store.create_run(case_id, raw_case, self.policy.version)
        return {"job_id": case_id, "status": "accepted" if created else "already_exists",
                "run_status": self.store.get_run(case_id)["status"]}  # type: ignore[index]

    # ------------------------------------------------------------------ main loop
    def run(self, case_id: str, crash_after: Optional[str] = None,
            crash_before_checkpoint: Optional[str] = None) -> RunResult:
        run = self.store.get_run(case_id)
        if not run:
            raise KeyError(f"unknown case {case_id}")
        if run["status"] in TERMINAL:
            self.store.add_trace(case_id, run["segment"], "run_ignored", None, {"status": run["status"]})
            return RunResult(case_id, run["status"], run["result"] or {}, None)

        segment = run["segment"] + 1
        done = self.store.get_steps(case_id)
        self.store.update_run(case_id, status="running", segment=segment)
        seg = lambda: segment  # noqa: E731
        kind = "resumed" if done or segment > 1 else "started"
        self.store.add_trace(case_id, segment, f"run_{kind}", None,
                             {"segment": segment, "completed_steps": sorted(done), "policy_version": self.policy.version})

        prior = self.store.get_trace(case_id, "model_call")
        prior_cost = sum(e["data"].get("cost_usd", 0.0) for e in prior)
        prior_ms = sum(e["data"]["latency_ms"] for e in self.store.get_trace(case_id, "segment_end"))
        budget = Budget(self.policy, prior_cost, prior_ms)
        ctx = _Ctx(case_id=case_id, raw=run["case"], budget=budget, segment=segment,
                   outputs={s: r["output"] for s, r in done.items()},
                   caller=ModelCaller(self.policy, self.provider, self.store, case_id, budget, seg))

        status, reason = "running", None
        try:
            for step in STEPS:
                if step in done:
                    self.store.add_trace(case_id, segment, "step_skipped_already_completed", step,
                                         {"completed_in_segment": done[step]["segment"]})
                    continue
                if step in REFUND_ONLY and ctx.outputs.get("route", {}).get("branch") != "refund":
                    out, st = {"reason": f"branch={ctx.outputs.get('route', {}).get('branch')}"}, "skipped"
                else:
                    self.store.add_trace(case_id, segment, "step_started", step, {})
                    out, st = getattr(self, f"_step_{step}")(ctx), "completed"
                if crash_before_checkpoint == step:
                    raise SimulatedCrash(f"crash after side effects of '{step}' but BEFORE its checkpoint")
                self.store.save_step(case_id, step, st, out, segment)
                ctx.outputs[step] = out
                self.store.add_trace(case_id, segment, f"step_{st}", step, {})
                if crash_after == step:
                    raise SimulatedCrash(f"crash after checkpoint of '{step}'")
                if out.get("halt") == "rejected":
                    status, reason = "rejected", "approver_rejected"
                    break
            else:
                status = "completed"
        except WaitingApproval:
            status = "waiting_approval"
        except HumanNeeded as hn:
            status, reason = "human_needed", hn.reason
            self.store.add_trace(case_id, segment, "human_needed", self._last_step(ctx),
                                 {"reason": hn.reason, "details": hn.details})
            ctx.human = hn
        except SimulatedCrash:
            self.store.add_trace(case_id, segment, "crash", None, {"note": "simulated process crash; run stays 'running' until resumed"})
            raise
        except Exception as exc:  # never swallow silently: park the case with the error attached
            status, reason = "human_needed", "unexpected_error"
            ctx.human = HumanNeeded("unexpected_error", {"error": f"{type(exc).__name__}: {exc}",
                                                         "traceback": traceback.format_exc(limit=6)})
            self.store.add_trace(case_id, segment, "error", self._last_step(ctx), ctx.human.details)

        result = self._build_result(case_id, ctx, status, reason)
        if status == "human_needed":
            hn = getattr(ctx, "human")
            self.store.add_human_queue(case_id, reason or "unknown", {
                "details": hn.details, "completed_steps": sorted(ctx.outputs), "partial_result": result,
                "cost_usd": round(budget.cost_usd, 6)})
        elif status == "rejected":
            self.store.add_human_queue(case_id, "approver_rejected", {
                "completed_steps": sorted(ctx.outputs), "approval": self.store.get_approval(case_id)})
        self.store.add_trace(case_id, segment, "segment_end", None, {
            "status": status, "latency_ms": budget.segment_ms(), "cost_usd": budget.cost_usd - prior_cost})
        self.store.update_run(case_id, status=status, result=result)
        return RunResult(case_id, status, result, reason)

    @staticmethod
    def _last_step(ctx: "_Ctx") -> Optional[str]:
        for s in reversed(STEPS):
            if s in ctx.outputs:
                return s
        return None

    # ------------------------------------------------------------------ approval commands
    def decide(self, case_id: str, approver: str, decision: str, note: str = "", amount: Optional[float] = None,
               resume: bool = True) -> RunResult | dict[str, Any]:
        rec = self.approvals.decide(case_id, approver, decision, note, amount)
        return self.run(case_id) if resume else rec

    # ------------------------------------------------------------------ steps
    def _case(self, ctx: "_Ctx") -> CaseInput:
        return CaseInput.model_validate(ctx.raw)

    def _step_intake(self, ctx: "_Ctx") -> dict[str, Any]:
        try:
            case = CaseInput.model_validate(ctx.raw)
        except ValidationError as exc:
            errs = [f"{'.'.join(map(str, e['loc'])) or 'case'}: {e['msg']}" for e in exc.errors()]
            raise HumanNeeded("invalid_input", {"errors": errs}) from exc
        if len(case.source_text) > self.policy.signals.max_text_len:
            raise HumanNeeded("invalid_input", {"errors": [f"text longer than {self.policy.signals.max_text_len} characters"]})
        sig = compute_signals(case, self.policy)
        return {"signals": sig.model_dump(), "policy_version": self.policy.version}

    def _log_route(self, ctx: "_Ctx", step: str, rd: RoutingDecision) -> None:
        self.store.add_trace(ctx.case_id, ctx.segment, "routing_decision", step, rd.model_dump())

    def _route_ctx(self, ctx: "_Ctx", **extra: Any) -> dict[str, Any]:
        sig = ctx.outputs["intake"]["signals"]
        base = {"complexity": sig["complexity"], "risk": sig["rule_risk"], "modality": sig["modality"],
                "customer_tier": sig["customer_tier"], "amount_count": sig["amount_count"]}
        base.update(extra)
        return base

    def _step_classify(self, ctx: "_Ctx") -> dict[str, Any]:
        case = self._case(ctx)
        src = case.source_text
        rd = self.router.route("classify", self._route_ctx(ctx))
        self._log_route(ctx, "classify", rd)
        thr = self.policy.classification.confidence_threshold

        def validate(c: ClassificationOut) -> None:
            if c.evidence and not quote_in_source(c.evidence, src):
                raise ValidationFailure("the evidence quote does not appear in the message")
            if c.intent in ("refund_request", "subscription_cancellation") and not (
                    case.order_record or find_order_id(src)):
                raise ValidationFailure(f"intent {c.intent} needs an order reference but the case has none",
                                        retry_same_model=False)
            if c.confidence < thr:
                raise ValidationFailure(f"low confidence {c.confidence} < {thr}", retry_same_model=False)

        out = ctx.caller.call(step="classify", task="classify", start_tier=rd.tier, payload={"source_text": src},
                              schema=ClassificationOut, validate=validate, has_image=case.modality == "image")
        c: ClassificationOut = out.parsed  # type: ignore[assignment]
        sig_risk = ctx.outputs["intake"]["signals"]["rule_risk"]
        risk = raise_risk(sig_risk, c.risk)  # monotonic: a model can raise, never lower
        result = {"route": rd.model_dump(), "intent": c.intent, "confidence": c.confidence, "model_risk": c.risk,
                  "rule_risk": sig_risk, "risk": risk, "evidence": c.evidence, "model": out.model, "tier": out.tier,
                  "attempts": out.attempts, "escalations": out.escalations}
        if c.intent == "unknown":
            ctx.outputs["classify"] = result
            raise HumanNeeded("unknown_intent", {"classification": result})
        return result

    def _step_route(self, ctx: "_Ctx") -> dict[str, Any]:
        cl = ctx.outputs["classify"]
        branch = BRANCH_OF.get(cl["intent"])
        if not branch:
            raise HumanNeeded("unknown_route", {"intent": cl["intent"]})
        out: dict[str, Any] = {"branch": branch, "intent": cl["intent"], "risk": cl["risk"]}
        if branch == "refund":
            try:
                rd = self.router.route("extract", self._route_ctx(ctx, intent=cl["intent"], risk=cl["risk"]))
            except UnknownRoute as exc:
                raise HumanNeeded("unknown_route", {"error": str(exc)}) from exc
            self._log_route(ctx, "route", rd)
            out["extract_route"] = rd.model_dump()
        return out

    def _step_extract(self, ctx: "_Ctx") -> dict[str, Any]:
        case = self._case(ctx)
        src = case.source_text
        allowed = grounded_numbers(src)

        def validate(e: ExtractionOut) -> None:
            for ev in e.evidence:
                if not quote_in_source(ev.quote, src):
                    raise ValidationFailure(f"evidence quote for '{ev.field}' does not appear in the message")
            for name in ("invoice_total", "requested_refund"):
                v = getattr(e, name)
                if v is not None and not any(abs(v - a) < 0.005 for a in allowed):
                    raise ValidationFailure(f"{name}={v} does not appear in the message (found {sorted(allowed)})")
            if e.order_id and e.order_id.lower() not in src.lower():
                raise ValidationFailure(f"order_id {e.order_id} does not appear in the message")

        rd = RoutingDecision.model_validate(ctx.outputs["route"]["extract_route"])
        out = ctx.caller.call(step="extract", task="extract", start_tier=rd.tier, payload={"source_text": src},
                              schema=ExtractionOut, validate=validate, has_image=case.modality == "image")
        return {"route": rd.model_dump(), "extraction": out.parsed.model_dump(), "model": out.model, "tier": out.tier,
                "attempts": out.attempts, "escalations": out.escalations}

    def _step_compute(self, ctx: "_Ctx") -> dict[str, Any]:
        case = self._case(ctx)
        order = case.order_record
        if order is None:
            raise HumanNeeded("missing_evidence", {"missing": "order_record", "note": "no order found in the system of record"})
        ext = ExtractionOut.model_validate(ctx.outputs["extract"]["extraction"])
        intent = ctx.outputs["route"]["intent"]
        try:
            days = calc.days_between(case.received_at, order.purchase_date)
            refundable = calc.refundable_max(order.total, order.refunded_so_far)
            if intent == "subscription_cancellation":
                requested = calc.prorated_refund(ext.invoice_total, ext.billing_period_days, ext.days_used)
                status, window = "within", 0
                reason = "other"
            else:
                reason = ext.reason_code
                if ext.requested_refund is not None and ext.requested_refund <= 0:
                    raise calc.CalcError("requested refund must be greater than 0")
                requested = ext.requested_refund if ext.requested_refund is not None else refundable
                status, window = calc.window_status(self.policy, reason, case.customer_tier, days)
            computed = calc.money(min(requested, refundable))
        except calc.CalcError as exc:
            raise HumanNeeded("invalid_or_missing_fields", {"error": str(exc)}) from exc
        return {"order_id": order.order_id, "order_total": order.total, "refunded_so_far": order.refunded_so_far,
                "days_since_purchase": days, "window_days": window, "window_status": status,
                "reason_code": reason, "refundable_max": refundable, "requested_amount": requested,
                "computed_amount": computed, "clamped_to_refundable": requested > refundable + 0.005}

    def _step_checks(self, ctx: "_Ctx") -> dict[str, Any]:
        sig = ctx.outputs["intake"]["signals"]
        comp, ext = ctx.outputs["compute"], ctx.outputs["extract"]["extraction"]
        facts = {**comp, "fraud_wording": sig["fraud_wording"], "legal_wording": sig["legal_wording"],
                 "order_id": comp["order_id"], "extracted_order_id": ext.get("order_id"),
                 "extracted_total": ext.get("invoice_total")}
        res = run_parallel_checks(self.policy, facts, self.branches)
        merge = res["merge"]
        if merge["status"] == "incomplete":
            raise HumanNeeded("incomplete_checks", {"missing_branches": merge["missing"], "branches": res["branches"]})
        if merge["status"] == "conflict":
            raise HumanNeeded("conflicting_evidence", {"conflicts": merge["conflicts"]})
        risk = ctx.outputs["route"]["risk"]
        if merge["raise_risk"]:
            risk = raise_risk(risk, "high")
        return {**res, "risk": risk}

    def _step_decide(self, ctx: "_Ctx") -> dict[str, Any]:
        case = self._case(ctx)
        comp, chk = ctx.outputs["compute"], ctx.outputs["checks"]
        intent = ctx.outputs["route"]["intent"]
        rctx = self._route_ctx(ctx, intent=intent, risk=chk["risk"], window_status=comp["window_status"])
        rd = self.router.route("decide", rctx)
        self._log_route(ctx, "decide", rd)
        facts = {"intent": intent, "computed_amount": comp["computed_amount"], "refundable_max": comp["refundable_max"],
                 "window_status": comp["window_status"], "window_days": comp["window_days"],
                 "days_since_purchase": comp["days_since_purchase"], "reason_code": comp["reason_code"],
                 "customer_tier": case.customer_tier, "must_deny": chk["merge"]["must_deny"]}

        def validate(d: DecisionOut) -> None:
            if d.rule_id not in self.policy.business_rules.catalog:
                raise ValidationFailure(f"rule_id {d.rule_id} is not in the policy catalog")
            if d.action == "approve":
                if abs(d.amount - comp["computed_amount"]) > 0.01:
                    raise ValidationFailure(f"approved amount {d.amount} must equal the computed amount "
                                            f"{comp['computed_amount']}")
                if comp["computed_amount"] <= 0 or comp["refundable_max"] <= 0 or chk["merge"]["must_deny"]:
                    raise ValidationFailure("cannot approve: nothing is refundable on this order")
                if comp["window_status"] == "outside":
                    raise ValidationFailure("cannot approve: the request is outside the return window")
            elif d.action == "deny" and d.amount != 0:
                raise ValidationFailure("a denial must have amount 0")

        out = ctx.caller.call(step="decide", task="decide", start_tier=rd.tier,
                              payload={"source_text": case.source_text, "facts": facts}, schema=DecisionOut,
                              validate=validate)
        d: DecisionOut = out.parsed  # type: ignore[assignment]
        res = {"route": rd.model_dump(), "decision": d.model_dump(), "facts": facts, "model": out.model,
               "tier": out.tier, "attempts": out.attempts, "escalations": out.escalations}
        if d.action == "escalate":
            ctx.outputs["decide"] = res
            raise HumanNeeded("model_escalated", {"rule_id": d.rule_id, "rationale": d.rationale})
        return res

    # -- approval gate -------------------------------------------------------
    def _proposed_action(self, ctx: "_Ctx") -> tuple[str, dict[str, Any], str]:
        branch = ctx.outputs["route"]["branch"]
        if branch == "refund":
            d = ctx.outputs["decide"]["decision"]
            comp = ctx.outputs["compute"]
            if d["action"] == "approve":
                return "approve", {"kind": "issue_refund", "amount": d["amount"], "order_id": comp["order_id"],
                                   "currency": self.policy.policy.currency}, ctx.outputs["checks"]["risk"]
            return "deny", {"kind": "send_denial", "amount": 0.0, "order_id": comp["order_id"]}, ctx.outputs["checks"]["risk"]
        if branch == "complaint":
            return "ticket", {"kind": "create_ticket", "amount": 0.0}, ctx.outputs["route"]["risk"]
        return "email", {"kind": "send_faq_reply", "amount": 0.0}, ctx.outputs["route"]["risk"]

    def _step_approval_gate(self, ctx: "_Ctx") -> dict[str, Any]:
        case = self._case(ctx)
        action, proposed, risk = self._proposed_action(ctx)
        triggers = approval_triggers(self.policy, action=action, amount=float(proposed["amount"]), risk=risk,
                                     today=case.received_at)
        if not triggers:
            return {"required": False, "triggers": [], "risk": risk, "proposed_action": proposed}
        reasons = {
            "value": f"refund {proposed['amount']:.2f} exceeds the approval threshold {self.policy.approval.value_threshold:.0f}",
            "risk": "high-risk case (legal/fraud/regulator wording, model-flagged risk or very high order value)",
            "new_policy": "initial period after a policy change: every approval-eligible action is reviewed",
        }
        context = {
            "reason_stopped": [reasons[t] for t in triggers],
            "policy_version": self.policy.version,
            "policy_rule": (ctx.outputs.get("decide", {}).get("decision", {}) or {}).get("rule_id"),
            "rationale": (ctx.outputs.get("decide", {}).get("decision", {}) or {}).get("rationale"),
            "risk": risk,
            "evidence": ctx.outputs.get("extract", {}).get("extraction", {}).get("evidence", []),
            "checks": ctx.outputs.get("checks", {}).get("merge"),
            "models": self._model_summary(ctx),
            "message_excerpt": case.source_text[:600],
            "customer_tier": case.customer_tier,
        }
        ap = self.approvals.request(ctx.case_id, proposed, context, triggers)
        if ap["status"] == "pending":
            self.store.add_trace(ctx.case_id, ctx.segment, "waiting_for_approval", "approval_gate",
                                 {"required_roles": ap["required_roles"], "triggers": triggers})
            raise WaitingApproval()
        out = {"required": True, "triggers": triggers, "risk": risk, "approval_id": ap["approval_id"],
               "status": ap["status"], "decision": ap["decision"], "approver": ap["approver"], "note": ap["note"],
               "decided_at": ap["decided_at"], "proposed_action": ap["proposed_action"]}
        if ap["status"] == "rejected":
            out["halt"] = "rejected"
        return out

    @staticmethod
    def _model_summary(ctx: "_Ctx") -> list[dict[str, Any]]:
        rows = []
        for step in ("classify", "extract", "decide"):
            o = ctx.outputs.get(step)
            if o and "model" in o:
                rows.append({"step": step, "model": o["model"], "tier": o["tier"], "attempts": o["attempts"],
                             "escalations": o["escalations"], "rule": o["route"]["rule_id"]})
        return rows

    # -- side effects ----------------------------------------------------------
    def _step_execute(self, ctx: "_Ctx") -> dict[str, Any]:
        gate = ctx.outputs["approval_gate"]
        branch = ctx.outputs["route"]["branch"]
        risk = gate["risk"]
        if branch == "refund":
            d = ctx.outputs["decide"]["decision"]
            if d["action"] != "approve":
                return {"action": "none", "reason": "refund denied"}
            amount = gate["proposed_action"]["amount"] if gate["required"] else d["amount"]
            res, dup = self.executor.issue_refund(ctx.case_id, ctx.outputs["compute"]["order_id"], amount, risk)
            self.store.add_trace(ctx.case_id, ctx.segment, "side_effect", "execute",
                                 {"kind": "refund", "duplicate_suppressed": dup, "result": res})
            return {"action": "refund_issued", "amount": amount, "result": res, "duplicate_suppressed": dup}
        if branch == "complaint":
            res, dup = self.executor.create_ticket(ctx.case_id, ctx.raw.get("text", "")[:200], risk)
            self.store.add_trace(ctx.case_id, ctx.segment, "side_effect", "execute",
                                 {"kind": "ticket", "duplicate_suppressed": dup, "result": res})
            return {"action": "ticket_created", "result": res, "duplicate_suppressed": dup}
        return {"action": "none", "reason": "faq answered by email"}

    def _step_notify(self, ctx: "_Ctx") -> dict[str, Any]:
        case = self._case(ctx)
        branch = ctx.outputs["route"]["branch"]
        risk = ctx.outputs["approval_gate"]["risk"]
        amount = 0.0
        if branch == "refund":
            d = ctx.outputs["decide"]["decision"]
            if d["action"] == "approve":
                amount = ctx.outputs["execute"]["amount"]
                kind, body = "refund_confirmation", f"Your refund of INR {amount:.2f} has been issued."
            else:
                kind, body = "refund_denied", f"We could not approve your refund: {d['rationale']}"
        elif branch == "complaint":
            kind, body = "complaint_ack", "We have logged your complaint and a manager will contact you."
        else:
            kind, body = "faq_reply", faq_answer(case.source_text)
        res, dup = self.executor.send_email(ctx.case_id, kind, case.customer_id, body, risk, amount)
        self.store.add_trace(ctx.case_id, ctx.segment, "side_effect", "notify",
                             {"kind": "email", "email_kind": kind, "duplicate_suppressed": dup})
        return {"email_kind": kind, "result": res, "duplicate_suppressed": dup}

    def _step_finalize(self, ctx: "_Ctx") -> dict[str, Any]:
        return {"result": self._build_result(ctx.case_id, ctx, "completed", None)}

    # ------------------------------------------------------------------ result summary
    def _build_result(self, case_id: str, ctx: "_Ctx", status: str, reason: Optional[str]) -> dict[str, Any]:
        o = ctx.outputs
        cl, ex = o.get("classify"), o.get("extract", {}).get("extraction") or {}
        dec = (o.get("decide") or {}).get("decision")
        branch = (o.get("route") or {}).get("branch")
        result: dict[str, Any] = {
            "case_id": case_id, "status": status, "reason": reason,
            "intent": cl["intent"] if cl else None,
            "invoice_total": ex.get("invoice_total"), "requested_refund": ex.get("requested_refund"),
            "decision": None, "refund_amount": 0.0,
            "requires_approval": bool(self.store.get_approval(case_id)),
            "executed_action": (o.get("execute") or {}).get("action"),
        }
        if status == "human_needed":
            result["decision"] = "escalate"
        elif branch == "refund" and dec:
            result["decision"] = dec["action"]
            result["refund_amount"] = dec["amount"] if dec["action"] == "approve" else 0.0
        elif branch in ("complaint", "faq"):
            result["decision"] = "n/a"
        if status == "rejected":
            result["decision"] = "rejected"
        return result


@dataclass
class _Ctx:
    case_id: str
    raw: dict[str, Any]
    budget: Budget
    segment: int
    outputs: dict[str, dict[str, Any]]
    caller: ModelCaller
    human: Optional[HumanNeeded] = None
