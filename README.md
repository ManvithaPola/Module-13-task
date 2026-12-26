# Refund Desk: agentic workflow patterns and model routing (Module 13)

A controlled, observable, recoverable **case-processing workflow** for a customer refund desk. Code decides the path, models do the
language work (classify, extract, propose a decision), and a named person approves what matters. The project demonstrates:

* routing by **intent, complexity and risk** with a versioned, evidence-backed policy;
* a **human approval gate** that pauses and later resumes the run (a timeout never approves);
* **bounded retries**, a documented **fallback chain**, and a **human queue** instead of guesses;
* a **checkpoint after every step**, crash simulation, safe resume and **idempotent side effects**;
* a measured comparison against **single-model baselines** (quality per task type, p50/p95 latency, cost per 1,000 requests, cost per correct answer, misroutes).

> **Read this first.** No starter kit was supplied and no API key was available. Everything runs against **simulated ("mock") models**
> (`refund_workflow/mock_provider.py`). Tests and the bundled evaluation numbers validate the *workflow harness*, **not** the quality, latency
> or cost of any real model; tokens are estimated and prices are assumptions. An OpenAI-compatible provider is implemented
> (`refund_workflow/providers.py`) but has **not** been run against a live endpoint. See [Running with a real provider](#running-with-a-real-provider).

## Contents

1. [Problem statement and use case](#1-problem-statement-and-use-case)
2. [Architecture](#2-architecture)
3. [Workflow diagram](#3-workflow-diagram)
4. [Setup](#4-setup)
5. [Run the application](#5-run-the-application)
6. [Simulate approval, failure, crash and resume](#6-simulate-approval-failure-crash-and-resume)
7. [Run the tests](#7-run-the-tests)
8. [Run the evaluation](#8-run-the-evaluation)
9. [Where things are](#9-where-things-are)
10. [Running with a real provider](#running-with-a-real-provider)
11. [Known limitations](#known-limitations)

## 1. Problem statement and use case

A support team receives refund requests, subscription cancellations, complaints and FAQs. Mistakes are expensive (money leaves, customers
get emails), so the system must classify and extract reliably, apply the refund policy exactly, never pay a large refund without a named
approver, survive crashes without paying twice, and degrade to a human queue rather than guess. Details: [`docs/use_case_and_design.md`](docs/use_case_and_design.md),
policy text: [`docs/refund_policy.md`](docs/refund_policy.md).

## 2. Architecture

A **workflow** (fixed steps, code-chosen branches), deliberately not an agent: the steps can be drawn before the request arrives and no
tool-discovery loop is needed. 11 checkpointed steps:

`intake` > `classify` (model) > `route` > `extract` (model) > `compute` (code) > `checks` (parallel, code) > `decide` (model + code reviewer) > `approval_gate` (human) > `execute` (side effect) > `notify` (side effect) > `finalize`

* **Routing** (`router.py`, `signals.py`, `policy/routing_policy.yaml`): ordered rules, first match wins, evaluated per stage (`classify`, `extract`, `decide`) on measurable signals: modality, complexity (amount count, length, multi-step markers), risk (legal/fraud/regulator wording, order value), intent, return-window status. Every decision logs rule id, reason, model, tier and policy version. Defaults: small for classify/extract, medium for decide. Risk is monotonic: `risk = max(rule risk, model-reported risk)`.
* **Cascade**: a low-confidence classification or a failed semantic check (for example "refund intent but no order reference") escalates one tier; valid JSON is never treated as proof of correctness (every amount and quote must be grounded in the source text; the decision amount must equal the amount computed by code).
* **Deterministic code** owns dates, windows, thresholds, proration and rounding (`calc.py`), the parallel checks (`checks.py`, concurrency limit and per-branch timeout, failed branches are never dropped) and the approval rules.
* **Approval** (`approval.py`): triggers are refund above 50,000 INR (configurable), high risk, optional new-policy period. A named approver with an allowed role and a sufficient limit must approve, reject, or edit (lower the amount). Reminder after 4 h, escalation to the finance head after 24 h, never an automatic decision. The **executor re-checks approval itself**, so tampered state cannot bypass the gate.
* **Durability** (`store.py`, `engine.py`): SQLite (WAL, synchronous FULL). Output of each step is checkpointed in one transaction; on resume completed steps are skipped and their stored outputs reused. Side effects use idempotency keys (`refund:<case>:<order>`, `email:<case>:<kind>`, `ticket:<case>`).
* **Retries / fallback** (`caller.py`): 3 attempts per model, 20 s timeout, exponential backoff capped at 4 s (honours `Retry-After`); invalid output is retried with the validation error as feedback. Order: primary model, same-tier alternate provider (outage only), next stronger tier (invalid output only, at most one escalation), human queue. Permanent 4xx errors are never retried. Per-case cost and latency limits stop runaway cases. Every retry and fallback is logged and counted.
* **Event-driven / async** (`events.py`): `submit` accepts a job and returns a job id; duplicate event deliveries are ignored by event id; events that keep failing go to a dead-letter queue after 3 attempts.
* **Baselines** (`baseline.py`): one fixed model, one prompt, no routing, no fallback, no code arithmetic or checks.

## 3. Workflow diagram

Full diagrams (end-to-end flow, retry/fallback inside a model call, approval states, failure-path table):
**[`docs/workflow_diagram.md`](docs/workflow_diagram.md)** (Mermaid; renders on GitHub/VS Code or at <https://mermaid.live>). Condensed view:

```mermaid
flowchart LR
    E[event] --> I[intake] --> C{{route: classify}} --> CL(classify) --> RT[route by intent] --> X(extract) --> K[compute] --> P[parallel checks] --> D(decide) --> G{approval gate}
    G -- no trigger --> EX[execute] --> N[notify] --> F([completed])
    G -- trigger --> W[[waiting_approval]] -- named approver --> EX
    W -- reject --> R([rejected])
    I & CL & X & K & P & D -- failure after bounded retry / fallback --> H([human queue])
```

## 4. Setup

Requirements: Python 3.10+ (developed and tested on 3.13), no API key for the default mock mode.

```powershell
cd "C:\Users\manvitha\Downloads\Module 13"
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

On macOS/Linux: `python3 -m venv .venv && source .venv/bin/activate && pip install -r requirements.txt`.

Environment variables (all optional in mock mode; see `.env.example`, which holds placeholders only; the app reads real environment variables and does not load `.env` by itself, so set them in your shell):

| Variable | Default | Meaning |
|---|---|---|
| `RW_PROVIDER` | `mock` | `mock` or `openai` |
| `RW_DB_PATH` | `data/workflow.db` | SQLite checkpoint store (also `--db`) |
| `RW_POLICY_PATH` | `policy/routing_policy.yaml` | routing policy (also `--policy`) |
| `OPENAI_API_KEY`, `OPENAI_BASE_URL` | none / OpenAI URL | only for `RW_PROVIDER=openai` |

Check the policy: `python -m refund_workflow check-policy`.

## 5. Run the application

Scripted tour (temporary database; shows routing, approval, crash/resume, idempotency, retry/fallback, human queue):

```powershell
python -m refund_workflow demo
```

CLI (state is kept in `data/workflow.db`; `python -m refund_workflow --help` lists everything):

```powershell
python -m refund_workflow explain-route --case examples\refund_high_value.json   # signals + routing, no model call
python -m refund_workflow submit --case examples\refund_small.json               # async accept -> job id, status queued
python -m refund_workflow run DEMO-1                                              # process it
python -m refund_workflow status DEMO-1                                           # steps, approval, side effects, result
python -m refund_workflow trace DEMO-1                                            # routing, model calls, retries, fallbacks...
python -m refund_workflow worker                                                  # process every queued/interrupted run
python -m refund_workflow queue                                                   # human queue (reason + details + trace)
```

Example cases are in `examples/` (small refund, 72,000 INR refund, partial refund, outage case, unknown intent, legal complaint, subscription cancellation).

## 6. Simulate approval, failure, crash and resume

**Approval gate (pause, refusal, decision, resume):**

```powershell
python -m refund_workflow submit --case examples\refund_high_value.json
python -m refund_workflow run DEMO-2                      # => status waiting_approval; nothing was paid
python -m refund_workflow approvals list
python -m refund_workflow approvals show DEMO-2           # proposed action, reason, rule, evidence, models + attempts
python -m refund_workflow approve DEMO-2 --approver ravi.menon     # REFUSED: wrong role (exit code 3)
python -m refund_workflow approve DEMO-2 --approver nobody         # REFUSED: not a named approver
python -m refund_workflow approvals tick --now 2099-01-01T00:00:00+00:00   # reminder/escalation only, never approves
python -m refund_workflow approve DEMO-2 --approver asha.rao --note "damage verified"   # approves AND resumes
python -m refund_workflow status DEMO-2                   # one refund, approver + time recorded
```

Other decisions: `reject DEMO-2 --approver meera.iyer --note "..."` (no action, human queue) and `edit DEMO-2 --approver asha.rao --amount 60000 --note "..."` (lower amount). Approvers (policy `approval.approvers`): `asha.rao` (finance_approver), `ravi.menon` (risk_reviewer), `meera.iyer` (finance_head).

**Crash and resume** (the process is really killed with exit code 137):

```powershell
python -m refund_workflow submit --case examples\refund_crash.json
python -m refund_workflow run DEMO-3 --crash-after extract            # process dies after the extract checkpoint
python -m refund_workflow status DEMO-3                               # status running, steps intake..extract done, next_step compute
python -m refund_workflow resume DEMO-3                               # continues at compute
python -m refund_workflow trace DEMO-3 --kind step_skipped_already_completed   # intake, classify, route, extract skipped
```

Duplicate side effect protection: `run <case> --crash-before-checkpoint execute` kills the process after the refund was sent but before the step was
saved; `resume` re-sends the request and the idempotency key makes the gateway ignore it (`status` shows exactly one refund).

**Failures** (mock provider only; `--inject KIND[:TIMES][@MODEL_PREFIX]`, kinds: `timeout`, `rate_limit`, `server_error`, `bad_request`, `invalid_json`, `schema_violation`, `wrong_amount`; `--ambient` adds seeded random faults):

```powershell
python -m refund_workflow submit --case examples\refund_fallback.json
python -m refund_workflow run DEMO-4 --inject server_error:99@mock-small-a      # retries, then alternate provider small-b
python -m refund_workflow trace DEMO-4 --kind fallback
python -m refund_workflow submit --case examples\unknown_intent.json
python -m refund_workflow run DEMO-5                                             # human_needed: unknown_intent
python -m refund_workflow queue
```

To start over, delete `data\workflow.db*`.

## 7. Run the tests

```powershell
python -m pytest
```

Expected: **131 passed** in a few seconds (no network). They cover each route and branch, policy/validation behaviour, approval pause/resume/reject/edit,
unauthorized approvers, timeouts never approving, crash after every checkpoint and resume (completed steps and model calls not repeated),
idempotent side effects, bounded retries and backoff, fallback order and logging, human-queue handoff, high-value/high-risk bypass attempts,
parallel-check timeouts, duplicate events and the dead-letter queue, graders, dataset consistency and the evaluation pipeline.
Test map: [`docs/use_case_and_design.md`](docs/use_case_and_design.md#requirement---implementation---test-map).

## 8. Run the evaluation

```powershell
python -m evaluation.build_dataset      # (optional) regenerate evaluation\cases.jsonl, 51 cases
python -m evaluation.run_eval           # workflow + baseline-small/medium/large on the same cases, graders and prices
```

Writes `reports/evaluation_report.md` (the comparative report), `reports/results.json` (per-case details) and `reports/rule_evidence.json`
(evidence for every routing rule). Re-run it after any change to a model, prompt, policy or routing rule, then bump `policy.version`.
Dataset: [`evaluation/cases.jsonl`](evaluation/cases.jsonl) (hand-written expected outcomes; built by `evaluation/build_dataset.py`); graders:
[`evaluation/graders.py`](evaluation/graders.py) (classification, extraction, amount, policy decision and safety/approval graders, tolerance 0.01).

Headline result of the committed run (**mock models, estimated tokens, assumed prices**):

| Strategy | Quality (all 51) | Clean subset (43) | p50 ms | p95 ms | Cost / 1,000 | Cost / correct |
|---|---|---|---|---|---|---|
| workflow | 96.1% | 95.3% | ~2,690 | ~11,840 | $2.06 | $0.00214 |
| baseline-small | 58.8% | 60.5% | ~420 | ~1,710 | $0.08 | $0.00013 |
| baseline-medium | 92.2% | 97.7% | ~1,010 | ~2,540 | $0.53 | $0.00058 |
| baseline-large | 92.2% | 100.0% | ~5,750 | ~10,180 | $10.76 | $0.01167 |

The workflow beats the large baseline on cost and p50 but not on clean-subset quality or p95, and does **not** beat a fixed medium model on cost,
latency or clean-subset quality; its advantages are enforced approval, outage/invalid-output handling, vision routing and an explicit human queue
(see the report's findings, misroute list and analyst notes for details and caveats). Latency values vary by a few ms between runs because they
include measured local overhead.

## 9. Where things are

| What | Where |
|---|---|
| Routing policy (versioned) | `policy/routing_policy.yaml` (template for real models: `policy/routing_policy.openai.example.yaml`) |
| Workflow diagram | `docs/workflow_diagram.md` |
| Evaluation dataset / graders / baseline | `evaluation/cases.jsonl`, `evaluation/graders.py`, `refund_workflow/baseline.py` |
| Comparative report | `reports/evaluation_report.md` (+ `results.json`, `rule_evidence.json`, `analysis_notes.md`) |
| Tests | `tests/` |
| Use case, design, requirement map | `docs/use_case_and_design.md`, `docs/refund_policy.md` |
| Engine, caller, approval, store | `refund_workflow/engine.py`, `caller.py`, `approval.py`, `store.py` |

## Running with a real provider

Not exercised here. Steps: copy/adapt `policy/routing_policy.openai.example.yaml` (replace the `REPLACE_WITH_*` model names, enter real prices, add
same-tier alternates if you have them), then

```powershell
$env:OPENAI_API_KEY = "<your key>"
$env:RW_PROVIDER = "openai"
python -m evaluation.run_eval --provider openai --policy policy/routing_policy.openai.example.yaml --out reports\openai
python -m refund_workflow --provider openai --policy policy\routing_policy.openai.example.yaml run DEMO-1
```

Fault-injection cases are skipped for real providers, and every routing tier must be re-justified from your own results.

## Known limitations

* **Mock models**: capability differences between tiers are written into the simulator by the same author as the dataset; latency is simulated, tokens are estimated (chars / 4), prices are assumptions. Quality, latency and cost figures are not real-model results.
* The OpenAI-compatible provider is untested; its image support sends simulated OCR text, not real images; there is no real vision pipeline.
* No HTTP API or web UI: approvals are a CLI/API-in-code (`ApprovalService`). Reminders/escalations are recorded as notifications and run when `approvals tick` is invoked (no scheduler); time is simulated in tests.
* No model router (only rules + cascade). The two known under-routed cases (unmarked unit prices, negation) are reported, not fixed.
* Dataset is small (51 cases, one run, no confidence intervals); labels are the author's reading of the written policy.
* SQLite and a single process: no distributed locking or multi-worker leases. An in-process thread pool runs the parallel checks.
* Failed transient calls are assumed unbilled; per-case limits cover cost and total latency, not tokens per call.
* Map-reduce and agent/multi-agent patterns are intentionally not implemented (not needed for short single-case inputs; no evidence they would help).
