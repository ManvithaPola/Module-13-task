# Use case and design notes

## Repository inspection (Phase 0)

The working directory was empty: **no starter kit or existing application was supplied**. This is therefore a clean implementation
(Python 3.11+, SQLite, pydantic, PyYAML, pytest). Nothing existing was replaced. No model/provider integration or
environment-variable convention existed, so `.env.example` defines them.

## Use case: Refund Desk case processing

| Question | Answer |
|---|---|
| Input | A customer message (email/chat/form/upload) with metadata: case id, customer id and tier, received date, optional image (simulated OCR text), and the order record from the system of record (order id, total, purchase date, amount already refunded). |
| Output | A decided and executed case: refund issued / refund denied email / support ticket / FAQ reply, **or** a human-queue entry with the reason and full trace, **or** a pending approval. Plus a persisted trace and metrics. |
| Supported intents | `refund_request`, `subscription_cancellation`, `complaint`, `faq_question`; anything else is `unknown` and goes to a person. |
| Architecture | **Workflow** (not agent, not multi-agent): the steps and branches can be drawn before the request arrives, so code decides the path; models only classify, extract and propose a decision; a person decides what matters. Patterns used: sequential, conditional, parallel fan-out/fan-in (checks), event-driven (idempotent ingestion + DLQ), cascade routing, generator-reviewer loop (model proposes, code reviews, bounded revisions). Map-reduce is not used (inputs are short single messages). |

### Steps: who does the work

| # | Step | Done by | Notes |
|---|---|---|---|
| 1 | intake | code | pydantic validation, signals (amount count, complexity, legal/fraud wording, order value) |
| 2 | classify | **model** (tier from router) | cascade: low confidence or failed semantic check escalates one tier |
| 3 | route | code | branch by intent; routes `extract` by intent + complexity + risk |
| 4 | extract | **model** | every number and quote must appear in the source text |
| 5 | compute | code | exact decimal maths: window, refundable amount, proration |
| 6 | checks | code, parallel | fraud screen, eligibility window, duplicate refund, evidence consistency; deterministic merge |
| 7 | decide | **model** + code reviewer | model proposes, code validates amount / window / rule id |
| 8 | approval_gate | code + **human** | value / risk / new-policy triggers |
| 9 | execute | tool (simulated gateway) | idempotency key, executor re-checks approval |
| 10 | notify | tool (simulated email) | idempotency key |
| 11 | finalize | code | result summary |

### Branches, approvals and failures

* Branches: intent (refund/cancellation vs complaint vs FAQ vs unknown), image vs text, risk level, window status (within / grace / outside), decision (approve / deny / escalate), approval required or not.
* Human approval: refund > 50,000 INR (configurable), high risk, new-policy period. Rejections stop the case.
* Retryable: timeouts, HTTP 429, HTTP 5xx, invalid structured output (with feedback). Not retryable: other 4xx, side effects without idempotency keys.
* Fallback / human: outage -> alternate provider -> human queue; invalid output -> stronger tier -> human queue; missing or conflicting evidence, unknown intent, invalid input, check failure, cost/latency limit -> human queue.
* Persisted state: `runs` (status, segment, result), `steps` (output of every completed step), `trace` (every routing decision, model call, retry, fallback, approval event, side effect, crash/resume), `approvals`, `human_queue`, `events`, `dead_letters`, simulated external systems (`ext_effects` keyed by idempotency key, `ext_calls` for every request).
* Measurement: quality per task type by graders, p50/p95 latency, cost from tokens x documented prices, cost per correct answer, misroutes, retries/fallbacks, human-review counts (`reports/evaluation_report.md`).

### Synchronous vs asynchronous

`submit` only accepts the job (status `queued`, returns the job id); `run`/`worker` processes it. Work that waits for a person
(approval) simply leaves the run in `waiting_approval` until `approve`/`reject` resumes it. There is no HTTP server: the CLI is the interface
(see Limitations in the README).

## Requirement -> implementation -> test map

| Requirement | Implementation | Tests |
|---|---|---|
| Route by intent, complexity, risk; model-routing decisions logged | `signals.py`, `router.py`, policy `rules` | `test_policy_and_routing.py` |
| Monotonic risk | `models.raise_risk`, `engine._step_classify` | `test_risk_merge_is_monotonic`, `test_model_can_raise_but_never_lower_risk` |
| Versioned policy, reason + evidence per rule | `policy/routing_policy.yaml`, `config.py`, `reports/rule_evidence.json` | `test_every_rule_has_reason_and_evidence_that_exists`, `test_invalid_policy_is_rejected` |
| Validation beyond JSON | `engine._step_extract/_step_decide` validators, `calc.py`, `checks.py` | `test_validation_and_branches.py` |
| Approval pauses / resumes, named approver, timeout never approves | `approval.py`, `engine._step_approval_gate` | `test_approval.py` |
| Large refund impossible without approval | gate + `executor._require_approval_if_needed` | `test_executor_refuses_*`, `test_tampered_state_cannot_bypass_the_gate` |
| Checkpoint every step, crash, resume, skip completed | `store.save_step`, `engine.run` | `test_checkpoint_resume.py` |
| Idempotent side effects | `store.ext_call`, `executor.py` | `test_crash_after_side_effect_before_checkpoint_is_idempotent` |
| Bounded retries, backoff, timeouts, fallback chain, human queue | `caller.py` | `test_retries_fallback.py` |
| Parallel checks, event-driven, DLQ | `checks.py`, `events.py` | `test_parallel_events.py` |
| Dataset, graders, single-model baseline, report | `evaluation/`, `refund_workflow/baseline.py` | `test_evaluation.py` |
