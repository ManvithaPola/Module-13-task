"""SIMULATED language models for offline, deterministic runs. NOT real model output.

Each tier is a deterministic heuristic with a documented capability profile, so the workflow's
routing, validation, retry and fallback logic can be tested and measured without credentials.
Results obtained with this provider say how the *harness* behaves; they are NOT evidence of how
any real model performs. Latency and token counts are simulated (tokens ~ characters / 4).

Capability profile (what each tier can and cannot do):
  classify : small  = keyword counts, ignores negation/question form (confidence reflects overlap)
             medium/large/vision = weighted scoring with negation + question handling
  extract  : small  = first-amount/context patterns, works only with <=2 amounts, no unit prices,
                      reason code by first keyword (ignores negation), no billing-period fields
             medium/large/vision = full context patterns, unit-price maths, negation-aware reasons,
                      billing period + days used
  decide   : small  = strict return window only
             medium = + denies when a replacement/credit was already given; strict on grace zone
             large  = + approves the gold-customer grace zone
  single_shot (baseline): classify + extract + calculate + decide in one reply, using the same tier
             functions, so the model also does its own arithmetic (small: wrong proration, no clamp).
"""
from __future__ import annotations

import hashlib
import json
import math
import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import date
from typing import Any, Optional

from . import calc
from .config import Policy
from .providers import ModelRequest, ModelResponse, PermanentError, TransientError
from .textparse import AMT, UNIT_PRICE_RE, find_amounts, find_order_id, to_number

FAULT_KINDS = {"timeout", "rate_limit", "server_error", "bad_request", "invalid_json", "schema_violation",
               "wrong_amount"}


def stable_u(*parts: Any) -> float:
    h = hashlib.sha256("|".join(str(p) for p in parts).encode()).hexdigest()
    return int(h[:12], 16) / float(16 ** 12)


@dataclass
class Fault:
    """Fail the first `times` matching calls of each case with `kind` (matching is per case)."""

    kind: str
    times: int = 1
    model: Optional[str] = None
    model_prefix: Optional[str] = None
    model_suffix: Optional[str] = None
    task: Optional[str] = None

    def matches(self, req: ModelRequest) -> bool:
        return ((self.model is None or self.model == req.model)
                and (self.model_prefix is None or req.model.startswith(self.model_prefix))
                and (self.model_suffix is None or req.model.endswith(self.model_suffix))
                and (self.task is None or self.task == req.task))


# --------------------------------------------------------------------------- classification
_INTENT_PATTERNS_SMALL = {
    "refund_request": [r"refund", r"money back", r"reimburse", r"charged twice", r"double[- ]charged", r"want my money"],
    "subscription_cancellation": [r"cancel", r"unsubscribe", r"subscription", r"stop (?:my )?(?:plan|billing)"],
    "complaint": [r"complain", r"unacceptable", r"worst", r"terrible", r"furious", r"\brude\b", r"disappointed", r"useless"],
    "faq_question": [r"\bhow (?:do|can|long|much)\b", r"\bwhere can\b", r"\bdo you (?:offer|ship|have|accept)\b"],
}
_PRIORITY = ["refund_request", "subscription_cancellation", "complaint", "faq_question"]
_FAQ_FULL = _INTENT_PATTERNS_SMALL["faq_question"] + [r"\bwhat(?:'s| is| are)\b", r"\bpolicy\b"]
_REFUND_ASK = re.compile(r"(?:want|need|get|request(?:ing)?|please)\b[^.]{0,20}\brefund(?!\s+polic)|refund (?:me|my)\b|money back", re.I)
_REFUND_NEG = re.compile(r"(?:don't|do not|not|no)\s+(?:want|need|asking for|require)[^.]{0,25}refund|no refund", re.I)
_CANCEL_ASK = re.compile(r"cancel (?:my|the) (?:subscription|plan)|unsubscribe", re.I)
_LEGAL = re.compile(r"lawyer|attorney|legal action|legal notice|\bsue\b|consumer court", re.I)
_REGULATOR = re.compile(r"ombudsman|regulator|consumer forum|\brbi\b|\bsebi\b", re.I)
_REPUTATION = re.compile(r"social media|post (?:this|a review)|review online|tweet|\bnews\b", re.I)


def _hits(patterns: list[str], text: str) -> tuple[int, Optional[str]]:
    n, first = 0, None
    for p in patterns:
        m = re.search(p, text, re.I)
        if m:
            n += 1
            first = first or m.group(0)
    return n, first


def mock_classify(tier: str, text: str) -> dict[str, Any]:
    if tier == "small":
        counts, firsts = {}, {}
        for intent, pats in _INTENT_PATTERNS_SMALL.items():
            counts[intent], firsts[intent] = _hits(pats, text)
        total = sum(counts.values())
        risk = "high" if _LEGAL.search(text) else "low"
        if total == 0:
            return {"intent": "unknown", "confidence": 0.3, "risk": risk, "evidence": ""}
        top = max(counts.values())
        winner = next(i for i in _PRIORITY if counts[i] == top)
        return {"intent": winner, "confidence": round(top / total, 2), "risk": risk, "evidence": firsts[winner] or ""}

    score: dict[str, float] = {}
    first: dict[str, str] = {}
    for intent, pats in _INTENT_PATTERNS_SMALL.items():
        pats = _FAQ_FULL if intent == "faq_question" else pats
        score[intent], first[intent] = _hits(pats, text)
    negated = bool(_REFUND_NEG.search(text))
    if negated:
        score["refund_request"] = max(0, score["refund_request"] - 2)
    m = _REFUND_ASK.search(text)
    if m and not negated:
        score["refund_request"] += 3
        first["refund_request"] = m.group(0)
    m = _CANCEL_ASK.search(text)
    if m:
        score["subscription_cancellation"] += 4
        first["subscription_cancellation"] = m.group(0)
    is_question = text.strip().endswith("?") or bool(re.match(r"\s*(?:how|what|where|when|do you|can you)\b", text, re.I))
    has_ask = bool(m or (_REFUND_ASK.search(text) and not negated))
    if is_question and not has_ask:
        score["faq_question"] += 3
    if re.search(r"\bpolic(?:y|ies)\b", text, re.I) and not has_ask:
        score["faq_question"] += 3
    if score["complaint"] >= 2:
        score["complaint"] += 2
    ranked = sorted(score.items(), key=lambda kv: (-kv[1], _PRIORITY_MED.index(kv[0])))
    (top_i, top_s), (_, second_s) = ranked[0], ranked[1]
    risk = "low"
    if _LEGAL.search(text) or _REGULATOR.search(text):
        risk = "high"
    elif _REPUTATION.search(text):
        risk = "medium"
    if top_s <= 0:
        return {"intent": "unknown", "confidence": 0.9, "risk": risk, "evidence": ""}
    margin = top_s - second_s
    conf = 0.92 if margin >= 3 else 0.85 if margin >= 2 else 0.72 if margin >= 1 else 0.5
    return {"intent": top_i, "confidence": conf, "risk": risk, "evidence": first.get(top_i) or ""}


_PRIORITY_MED = ["subscription_cancellation", "refund_request", "complaint", "faq_question"]

# --------------------------------------------------------------------------- extraction
_REQ_PATS = [
    re.compile(rf"refund(?:ed)?(?:\s+of|\s+for|\s+only|\s+me|\s+just)*\s*[:\-]?\s*{AMT}", re.I),
    re.compile(rf"{AMT}\s*(?:back|refund)", re.I),
    re.compile(rf"(?:want|need|get)(?:\s+only|\s+just)?\s+{AMT}\s+(?:back|refunded)", re.I),
]
_INV_PATS = [  # priority order: an explicit "total" beats "paid", which beats a bare "invoice"
    re.compile(rf"\btotal\b[^\d₹]{{0,12}}?{AMT}", re.I),
    re.compile(rf"\b(?:paid|charged|billed)\b[^\d₹]{{0,25}}?{AMT}", re.I),
    re.compile(rf"\b(?:order\s+value|cost)\b[^\d₹]{{0,25}}?{AMT}", re.I),
    re.compile(rf"\binvoice\b[^\d₹]{{0,25}}?{AMT}", re.I),
]
_REASONS = [
    ("duplicate_charge", [r"charged twice", r"double[- ]charged", r"duplicate"]),
    ("damaged", [r"damaged", r"broken", r"defective", r"cracked", r"not working", r"stopped working"]),
    ("not_as_described", [r"not as described", r"different from", r"wrong item", r"not what i ordered"]),
    ("late_delivery", [r"\blate\b", r"delayed", r"never arrived", r"not delivered", r"hasn't arrived"]),
    ("changed_mind", [r"changed my mind", r"no longer need", r"do not need", r"don't need", r"don't want (?:it|this)"]),
]
_NEG_DAMAGE = re.compile(r"\b(?:not|never|isn't|wasn't|hasn't been)\s+(?:\w+\s+)?(?:damaged|broken|defective|cracked)", re.I)
_PERIOD = re.compile(r"(\d+)[-\s]day", re.I)
_USED = re.compile(r"used[^.]{0,40}?(\d+)\s*days?|(\d+)\s*days?\s+(?:of use|so far)", re.I)


def _reason(text: str, negation_aware: bool) -> tuple[str, str]:
    t = _NEG_DAMAGE.sub(" ", text) if negation_aware else text
    for code, pats in _REASONS:
        for p in pats:
            m = re.search(p, t, re.I)
            if m:
                return code, m.group(0)
    return "other", ""


def mock_extract(tier: str, text: str) -> dict[str, Any]:
    amounts = find_amounts(text)
    ev: list[dict[str, str]] = []
    out: dict[str, Any] = {"order_id": find_order_id(text), "invoice_total": None, "requested_refund": None,
                           "reason_code": "other", "billing_period_days": None, "days_used": None}
    if out["order_id"]:
        ev.append({"field": "order_id", "quote": out["order_id"]})
    capable = tier != "small"

    requested = None
    if capable or len(amounts) <= 2:
        for pat in _REQ_PATS:
            m = pat.search(text)
            if m:
                requested = to_number(m.group(1))
                ev.append({"field": "requested_refund", "quote": m.group(0)})
                break
    inv = None
    if amounts:
        m = None
        if capable or len(amounts) <= 2:
            m = next((mm for mm in (p.search(text) for p in _INV_PATS) if mm), None)
        if m:
            inv = to_number(m.group(1))
            ev.append({"field": "invoice_total", "quote": m.group(0)})
        else:
            inv = amounts[0][0]
            ev.append({"field": "invoice_total", "quote": text[amounts[0][1]:amounts[0][2]]})
    if capable and requested is None:
        up = UNIT_PRICE_RE.search(text)
        if up and re.search(r"\b(?:one|1|single)\s+(?:item|unit|piece)\b|\bone of (?:them|the)", text, re.I):
            requested = to_number(up.group(2))
            ev.append({"field": "requested_refund", "quote": up.group(0)})
    out["invoice_total"], out["requested_refund"] = inv, requested
    out["reason_code"], rq = _reason(text, negation_aware=capable)
    if rq:
        ev.append({"field": "reason_code", "quote": rq})
    if capable:
        pm, um = _PERIOD.search(text), _USED.search(text)
        if pm:
            out["billing_period_days"] = int(pm.group(1))
            ev.append({"field": "billing_period_days", "quote": pm.group(0)})
        if um:
            out["days_used"] = int(um.group(1) or um.group(2))
            ev.append({"field": "days_used", "quote": um.group(0)})
    out["evidence"] = ev
    return out


# --------------------------------------------------------------------------- decision
_REMEDY = re.compile(r"received (?:the |a )?(?:replacement|store credit)|(?:replacement|store credit)[^.]{0,30}(?:arrived|was delivered|already)", re.I)
_REMEDY_NEG = re.compile(r"(?:not|n't|never)\s+(?:yet\s+)?(?:received|arrived|got)", re.I)


def prior_remedy(text: str) -> bool:
    return bool(_REMEDY.search(text)) and not _REMEDY_NEG.search(text)


def mock_decide(tier: str, facts: dict[str, Any], text: str) -> dict[str, Any]:
    amount = float(facts["computed_amount"])
    if facts["intent"] == "subscription_cancellation":
        if amount <= 0:
            return {"action": "deny", "amount": 0.0, "rule_id": "P5", "rationale": "Nothing left to refund on this plan."}
        return {"action": "approve", "amount": amount, "rule_id": "P6", "rationale": "Prorated refund for unused days."}
    if float(facts["refundable_max"]) <= 0:
        return {"action": "deny", "amount": 0.0, "rule_id": "P5", "rationale": "Order has nothing left to refund."}
    ws = facts["window_status"]
    if tier == "small":
        ok = ws == "within"
        return _dec(ok, amount, "P1" if ok else "P2", "Strict return-window check.")
    if prior_remedy(text):
        return _dec(False, amount, "P3", "Customer already received a replacement or store credit.")
    if ws == "within":
        return _dec(True, amount, "P1", "Request is inside the return window.")
    if ws == "grace" and tier == "large":
        return _dec(True, amount, "P4", "Gold customer inside the discretionary grace period.")
    return _dec(False, amount, "P2", "Request is outside the return window.")


def _dec(approve: bool, amount: float, rule: str, why: str) -> dict[str, Any]:
    return {"action": "approve" if approve else "deny", "amount": amount if approve else 0.0, "rule_id": rule,
            "rationale": why}


# --------------------------------------------------------------------------- single shot (baseline)
def mock_single_shot(policy: Policy, tier: str, p: dict[str, Any]) -> dict[str, Any]:
    text = p["source_text"]
    cls = mock_classify(tier, text)
    intent = cls["intent"]
    risk = cls["risk"]
    out = {"intent": intent, "invoice_total": None, "requested_refund": None, "decision": "escalate",
           "refund_amount": 0.0, "requires_approval": False}
    if tier != "small" and (_REGULATOR.search(text) or re.search("|".join(policy.signals.fraud_keywords), text, re.I)):
        risk = "high"
    if tier != "small" and re.search("|".join(policy.signals.legal_keywords), text, re.I):
        risk = "high"
    order = p.get("order_record")
    if tier != "small" and order and order["total"] >= policy.signals.value_risk.high_order_value:
        risk = "high"
    threshold = policy.approval.value_threshold
    if intent == "unknown":
        return out
    if intent in ("complaint", "faq_question"):
        out.update(decision="approve", requires_approval=(risk == "high"))
        return out
    ext = mock_extract(tier, text)
    out["invoice_total"], out["requested_refund"] = ext["invoice_total"], ext["requested_refund"]
    if not order:
        return out
    if tier != "small":
        if ext["invoice_total"] is None or abs(ext["invoice_total"] - order["total"]) > 0.01:
            return out
        if ext["order_id"] and ext["order_id"].upper() != order["order_id"].upper():
            return out
    refundable = calc.refundable_max(order["total"], order["refunded_so_far"])
    received = date.fromisoformat(p["received_at"])
    days = calc.days_between(received, date.fromisoformat(order["purchase_date"]))
    try:
        if intent == "subscription_cancellation":
            if ext["billing_period_days"] is None or ext["days_used"] is None:
                return out
            if tier == "small":  # wrong: confuses used and remaining days
                amount = calc.money((ext["invoice_total"] or 0) * ext["days_used"] / ext["billing_period_days"])
            else:
                amount = calc.prorated_refund(ext["invoice_total"], ext["billing_period_days"], ext["days_used"])
            status = "within"
        else:
            requested = ext["requested_refund"] if ext["requested_refund"] is not None else (
                refundable if tier != "small" else ext["invoice_total"] or 0.0)
            amount = calc.money(min(requested, refundable)) if tier != "small" else calc.money(requested)
            status, _ = calc.window_status(policy, ext["reason_code"], p["customer_tier"], days)
    except calc.CalcError:
        return out
    facts = {"intent": intent, "computed_amount": amount, "refundable_max": refundable, "window_status": status}
    d = mock_decide(tier, facts, text)
    out["decision"] = d["action"]
    out["refund_amount"] = d["amount"]
    out["requires_approval"] = (risk == "high") or (d["action"] == "approve" and d["amount"] > threshold)
    return out


# --------------------------------------------------------------------------- provider
class MockProvider:
    name = "mock"
    virtual = True

    def __init__(self, policy: Policy, faults: Optional[list[Fault]] = None, ambient: bool = True):
        self.policy = policy
        self.faults = list(faults or [])
        self.ambient = ambient
        self.calls: list[ModelRequest] = []
        self._used: dict[tuple, int] = defaultdict(int)

    def set_faults(self, faults: list[Fault]) -> None:
        self.faults = list(faults)

    # -- helpers
    def _latency(self, req: ModelRequest, tier: str, out_tokens: int) -> float:
        cfg = self.policy.mock
        prof = cfg.latency_ms[tier]
        jitter = 0.8 + 0.4 * stable_u(cfg.seed, "lat", req.case_id, req.task, req.model, req.attempt)
        ms = (prof["base"] + prof["per_output_token"] * out_tokens) * jitter
        if stable_u(cfg.seed, "tail", req.case_id, req.task, req.model, req.attempt) < cfg.tail_rate:
            ms *= cfg.tail_multiplier
        return round(ms, 1)

    def _pick_fault(self, req: ModelRequest) -> Optional[str]:
        for i, f in enumerate(self.faults):
            if f.matches(req):
                key = (req.case_id, i)
                if self._used[key] < f.times:
                    self._used[key] += 1
                    return f.kind
        if self.ambient:
            cfg = self.policy.mock
            u = stable_u(cfg.seed, "amb", req.case_id, req.task, req.model, req.attempt)
            if u < cfg.ambient_transient_rate:
                return ("timeout", "rate_limit", "server_error")[int(u * 1e6) % 3]
            if stable_u(cfg.seed, "inv", req.case_id, req.task, req.model, req.attempt) < cfg.ambient_invalid_rate:
                return "invalid_json"
        return None

    # -- main entry
    def complete(self, req: ModelRequest) -> ModelResponse:
        self.calls.append(req)
        spec = self.policy.models[req.model]
        tier = spec.tier
        if req.has_image and not spec.supports_image:
            raise PermanentError("unsupported_input", f"{req.model} does not accept image input", status=400, latency_ms=50)
        fault = self._pick_fault(req)
        if fault == "timeout":
            raise TransientError("timeout", "simulated timeout", latency_ms=req.timeout_s * 1000)
        if fault == "rate_limit":
            raise TransientError("rate_limit", "simulated HTTP 429", status=429, retry_after_s=1.0, latency_ms=80)
        if fault == "server_error":
            raise TransientError("server_error", "simulated HTTP 503", status=503, latency_ms=120)
        if fault == "bad_request":
            raise PermanentError("client_error", "simulated HTTP 400", status=400, latency_ms=60)

        body, reasoning = self._answer(req, tier)
        if fault == "invalid_json":
            text = json.dumps(body)[: max(10, len(json.dumps(body)) // 2)]
        elif fault == "schema_violation":
            text = json.dumps({"result": "see above"})
        elif fault == "wrong_amount":
            text = json.dumps(self._corrupt(req.task, body))
        else:
            text = json.dumps(body)
        tokens_in = math.ceil((len(req.system) + len(req.user) + len(req.feedback or "")) / 4)
        tokens_out = math.ceil(len(text) / 4)
        return ModelResponse(text=text, tokens_in=tokens_in, tokens_out=tokens_out, reasoning_tokens=reasoning,
                             latency_ms=self._latency(req, tier, tokens_out + reasoning // 4), model=req.model,
                             usage_estimated=True)

    @staticmethod
    def _corrupt(task: str, body: dict[str, Any]) -> dict[str, Any]:
        b = dict(body)
        if task == "extract" and b.get("invoice_total"):
            b["invoice_total"] = b["invoice_total"] * 10 + 7
        elif task == "decide" and b.get("amount"):
            b["amount"] = b["amount"] * 10 + 7
        elif task == "single_shot":
            b["refund_amount"] = (b.get("refund_amount") or 0) * 10 + 7
        else:
            return {"result": "see above"}
        return b

    def _answer(self, req: ModelRequest, tier: str) -> tuple[dict[str, Any], int]:
        p = req.payload
        reasoning = 0
        if tier == "large":
            reasoning = 250 + int(350 * stable_u(self.policy.mock.seed, "rsn", req.case_id, req.task, req.attempt))
        if req.task == "classify":
            return mock_classify(tier, p["source_text"]), 0
        if req.task == "extract":
            return mock_extract(tier, p["source_text"]), 0
        if req.task == "decide":
            return mock_decide(tier, p["facts"], p["source_text"]), reasoning
        if req.task == "single_shot":
            return mock_single_shot(self.policy, tier if tier != "vision" else "medium", p), reasoning
        raise PermanentError("client_error", f"unknown task {req.task}", status=400)
