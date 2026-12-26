# Workflow diagram

Render with GitHub, VS Code (Markdown Preview Mermaid Support) or paste into <https://mermaid.live>.

Legend: **rectangle** = code step, **rounded** = model step, **hexagon** = routing decision, **diamond** = conditional branch,
**cylinder** = checkpoint written to SQLite, **double-bordered** = terminal state. Every step is followed by a checkpoint
(`steps` table); a resumed run skips every step that already has a checkpoint.

## 1. End-to-end workflow

```mermaid
flowchart TD
    EV["Event: case.received<br/>event_id = idempotency key"] -->|"same event_id again"| DUP["duplicate delivery:<br/>recorded and ignored"]
    EV -->|"new event"| ACC["accept job (async)<br/>status = queued, return job_id"]
    ACC --> INTAKE

    INTAKE["1 INTAKE (code)<br/>validate schema, length, content<br/>compute signals: amounts, complexity,<br/>legal / fraud wording, order value"]
    INTAKE -->|"invalid input"| HQ
    INTAKE --> CP1[("checkpoint: intake")]

    CP1 --> R1{{"ROUTER stage=classify<br/>modality / complexity / rule-risk<br/>log rule, reason, model, policy version"}}
    R1 -->|"image"| CLS_V("2 CLASSIFY  vision tier")
    R1 -->|"high risk"| CLS_L("2 CLASSIFY  large tier")
    R1 -->|"medium risk or multi-amount"| CLS_M("2 CLASSIFY  medium tier")
    R1 -->|"default"| CLS_S("2 CLASSIFY  small tier")

    CLS_V & CLS_L & CLS_M & CLS_S --> CLSV{"validate: schema, evidence quote in source,<br/>order reference present, confidence >= 0.7"}
    CLSV -->|"low confidence / semantic reject<br/>(cascade)"| CLS_UP["escalate to stronger tier<br/>(bounded, logged as fallback)"]
    CLS_UP --> CLSV
    CLSV -->|"retries / tiers exhausted"| HQ
    CLSV -->|"intent = unknown"| HQ
    CLSV -->|"ok: risk = max(rule risk, model risk)<br/>(monotonic: may rise, never fall)"| CP2[("checkpoint: classify")]

    CP2 --> ROUTE{"3 ROUTE by intent (code)"}
    ROUTE -->|"complaint"| GATE
    ROUTE -->|"faq_question"| GATE
    ROUTE -->|"refund_request /<br/>subscription_cancellation"| R2{{"ROUTER stage=extract<br/>intent + complexity + risk"}}
    ROUTE --> CP3[("checkpoint: route")]

    R2 --> EXT("4 EXTRACT  model: order id, totals, requested amount,<br/>reason code, plan days / days used, evidence quotes")
    EXT --> EXTV{"validate: schema, every number and quote<br/>must appear in the source text"}
    EXTV -->|"invalid: retry with validation feedback,<br/>then stronger tier"| EXT
    EXTV -->|"exhausted"| HQ
    EXTV -->|ok| CP4[("checkpoint: extract")]

    CP4 --> COMP["5 COMPUTE (code)<br/>days since purchase, return window,<br/>refundable amount, prorated amount,<br/>clamp to refundable (exact decimal maths)"]
    COMP -->|"no order record / missing or<br/>out-of-range fields"| HQ
    COMP --> CP5[("checkpoint: compute")]

    CP5 --> PAR["6 CHECKS in parallel (code, fan-out / fan-in)<br/>fraud screen | eligibility window |<br/>duplicate refund | evidence consistency"]
    PAR -->|"branch timeout / error (never dropped)<br/>or conflicting evidence"| HQ
    PAR -->|"merge ok (flags raise risk / force denial)"| CP6[("checkpoint: checks")]

    CP6 --> R3{{"ROUTER stage=decide<br/>risk, window status (grace zone => large)"}}
    R3 --> DEC("7 DECIDE  model proposes approve / deny / escalate,<br/>rule id, amount")
    DEC --> DECV{"code reviewer: amount = computed amount,<br/>no approval outside window / nothing refundable,<br/>rule id in catalog"}
    DECV -->|"invalid: feedback retry, then stronger tier"| DEC
    DECV -->|"exhausted, or model says escalate"| HQ
    DECV -->|ok| CP7[("checkpoint: decide")]

    CP7 --> GATE
    CP3 -.-> GATE
    GATE{"8 APPROVAL GATE (code)<br/>refund > 50,000 INR ? high risk ?<br/>new-policy period ?"}
    GATE -->|"no trigger"| CP8[("checkpoint: approval_gate")]
    GATE -->|"trigger"| PEND["approval record: proposed action, reason,<br/>policy rule, evidence, models + attempts<br/>run status = waiting_approval<br/>NOTHING after this point runs"]
    PEND -->|"reminder after 4h, escalate to finance head after 24h<br/>timeout NEVER approves"| PEND
    PEND -->|"named approver: approve / edit(lower amount)<br/>role + limit checked, note, time recorded"| CP8
    PEND -->|"reject"| REJ(["REJECTED<br/>no action, human queue"])

    CP8 --> EXE["9 EXECUTE (side effect)<br/>refund / ticket - idempotency key<br/>executor re-checks approval itself"]
    EXE --> CP9[("checkpoint: execute")]
    CP9 --> NOT["10 NOTIFY (side effect)<br/>customer email - idempotency key"]
    NOT --> CP10[("checkpoint: notify")]
    CP10 --> FIN(["11 FINALIZE: completed<br/>result + full trace"])

    HQ(["HUMAN QUEUE: status = human_needed<br/>reason + details + trace preserved<br/>nothing is guessed"])
    CRASH["process crash / restart at any point"] -.->|"run again: load checkpoints,<br/>skip completed steps, continue at next step"| INTAKE
```

## 2. Inside every model call (retry, fallback, budgets)

```mermaid
flowchart TD
    A["call(step, task, selected tier)"] --> B{"cost or latency budget<br/>for the case exhausted?"}
    B -->|yes| HQ(["HUMAN QUEUE: cost_limit / latency_limit"])
    B -->|no| C["send request to primary model of tier<br/>timeout 20s, attempt n of 3"]
    C -->|"timeout, HTTP 429, HTTP 5xx (transient)"| D{"attempt < 3 ?"}
    D -->|yes| E["backoff 0.5s, 1s, 2s (cap 4s)<br/>honour Retry-After; log retry"] --> B
    D -->|"no: provider outage"| F{"alternate provider<br/>in same tier?"}
    F -->|yes| G["log fallback alt_provider<br/>(NO stronger tier for an outage)"] --> B
    F -->|no| HQ2(["HUMAN QUEUE: provider_outage"])
    C -->|"other 4xx (permanent)"| HQ3(["HUMAN QUEUE: permanent_provider_error<br/>no retry"])
    C -->|"reply received (tokens + cost recorded,<br/>failed attempts are billed too)"| H{"valid JSON + schema +<br/>semantic checks?"}
    H -->|yes| OK(["accept output"])
    H -->|"no, low confidence / semantic reject"| UP
    H -->|"no, malformed / invalid"| I{"attempt < 3 ?"}
    I -->|"yes: validation error returned<br/>to the model as feedback"| B
    I -->|no| UP{"stronger tier exists and<br/>escalations < 1 ?"}
    UP -->|yes| J["log fallback stronger_tier"] --> B
    UP -->|no| HQ4(["HUMAN QUEUE: invalid_output_exhausted"])
```

Fallback order: **primary model (3 attempts) -> same-tier alternate provider (outage only) -> next stronger tier (invalid output only, at most 1 escalation) -> human queue.** Every retry and fallback is a trace event
(`retry`, `fallback`, `retries_exhausted`) and is counted in the evaluation report.

## 3. Approval states

```mermaid
stateDiagram-v2
    [*] --> pending: gate trigger (value / risk / new policy)
    pending --> pending: reminder (4h), escalation to finance_head (24h) - never a decision
    pending --> approved: named approver, allowed role and limit
    pending --> approved: edit (lower amount, note required)
    pending --> rejected: named approver, note required
    approved --> [*]: workflow resumes at EXECUTE
    rejected --> [*]: workflow stops, human queue
```

## 4. Run status and failure paths

| Failure / event | Where | Outcome (status, reason) |
|---|---|---|
| Invalid input (schema, empty, too long) | intake | `human_needed`, `invalid_input` |
| Unknown intent / low confidence at top tier | classify | `human_needed`, `unknown_intent` / `invalid_output_exhausted` |
| Timeout, 429, 5xx | any model call | bounded retry with backoff, then alternate provider, then `human_needed` `provider_outage` |
| Permanent 4xx (bad request, unsupported image) | any model call | no retry, `human_needed` `permanent_provider_error` |
| Invalid JSON / schema | any model call | retry with feedback, then stronger tier, then `human_needed` `invalid_output_exhausted` |
| Valid JSON but wrong (ungrounded amount, wrong decision amount, approve outside window) | extract / decide validators | same as invalid output |
| Missing order / conflicting totals | compute / checks | `human_needed` `missing_evidence` / `conflicting_evidence` |
| Missing fields for exact calculation | compute | `human_needed` `invalid_or_missing_fields` |
| Check branch timeout or crash | checks | `human_needed` `incomplete_checks` (branch is never dropped) |
| Model answers `escalate` | decide | `human_needed` `model_escalated` |
| Approval needed | gate | `waiting_approval`; nothing downstream executes |
| Approval rejected | gate | `rejected` + human queue |
| Approval not received | gate | stays `waiting_approval`; reminder, escalation; never auto-approved |
| Cost or latency limit | any model call | `human_needed` `cost_limit_reached` / `latency_limit_reached` |
| Crash / restart | anywhere | run stays `running`; `run` again resumes after the last checkpoint |
| Crash after side effect, before checkpoint | execute / notify | step re-runs; idempotency key suppresses the duplicate |
| Duplicate event delivery | ingest | recorded and ignored |
| Event keeps failing | process | dead-letter queue after 3 attempts |
| Unexpected exception | any step | `human_needed` `unexpected_error` with traceback in the trace |
