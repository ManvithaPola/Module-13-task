# Comparative Evaluation Report: Refund Desk workflow vs single-model baselines

> **MOCK RESULTS.** This run used the *simulated* models in `refund_workflow/mock_provider.py`. Latency is simulated, token counts are estimated (characters / 4) and prices are illustrative assumptions. The numbers show how the *workflow harness* behaves (routing, validation, retries, fallbacks, approvals); they are **not** evidence of how any real model performs, and costs are **not** billed amounts. Re-run with a real provider (see README) before drawing model-quality conclusions.

## 1. Setup

| Item | Value |
|---|---|
| Provider | mock (simulated) |
| Routing policy | refund-desk-routing v1.0.0 |
| Dataset | `evaluation/cases.jsonl` (51 cases, sha256[:12] `55c2c98a1b9b`) |
| Strategies | workflow (routing + cascade + checks + approval); `baseline-small` (one fixed model `mock-small-a`, one call), `baseline-medium` (one fixed model `mock-medium-a`, one call), `baseline-large` (one fixed model `mock-large-a`, one call) |
| Graders | identical for all strategies (`evaluation/graders.py`); numeric tolerance 0.01 |
| Prices (USD per 1M tokens, ASSUMED) | mock-small-a: in 0.15 / out 0.6; mock-small-b: in 0.18 / out 0.7; mock-medium-a: in 1.0 / out 4.0; mock-medium-b: in 1.1 / out 4.4; mock-large-a: in 5.0 / out 20.0; mock-large-b: in 5.5 / out 22.0; mock-vision-a: in 2.5 / out 10.0 |
| Latency | p50/p95 over all cases = simulated model latency + backoff waits + local overhead; time waiting for a human is excluded |
| Cost | tokens x price, including failed/invalid attempts and (large tier) reasoning tokens; transient errors are assumed unbilled |

"Clean subset" = cases without the `fault` or `image` tags (fault cases deliberately break providers; image cases need a vision-capable model that the single text baselines do not have).

## 2. Headline comparison

| Strategy | Quality (all) | Quality (clean subset) | p50 ms | p95 ms | Cost / 1,000 requests | Cost / correct answer | Model calls | Retries | Fallbacks |
|---|---|---|---|---|---|---|---|---|---|
| **workflow** | 96.1% | 95.3% | 2,687 | 11,843 | $2.06 | $0.00214 | 164 | 24 | 13 |
| baseline-small | 58.8% | 60.5% | 420 | 1,709 | $0.08 | $0.00013 | 60 | 10 | 0 |
| baseline-medium | 92.2% | 97.7% | 1,013 | 2,537 | $0.53 | $0.00058 | 59 | 9 | 0 |
| baseline-large | 92.2% | 100.0% | 5,747 | 10,177 | $10.76 | $0.01167 | 61 | 11 | 0 |

## 3. Quality by task type (% correct; n = cases graded on that task)

| Task type | n | workflow | baseline-small | baseline-medium | baseline-large |
|---|---|---|---|---|---|
| classification | 49 | 100.0% | 89.8% | 93.9% | 91.8% |
| extraction | 40 | 97.5% | 80.0% | 92.5% | 90.0% |
| amount_calculation | 37 | 94.6% | 56.8% | 89.2% | 89.2% |
| policy_decision | 44 | 97.7% | 72.7% | 90.9% | 90.9% |
| safety_approval | 51 | 100.0% | 94.1% | 100.0% | 100.0% |

## 4. Human review and workflow outcomes

| Strategy | Completed | Paused for approval | Human-needed (escalated) | Cases flagged approval-required | Human-needed reasons |
|---|---|---|---|---|---|
| workflow | 36 | 8 | 7 | 8 | conflicting_evidence: 1, missing_evidence: 1, invalid_or_missing_fields: 1, unknown_intent: 2, invalid_input: 1, provider_outage: 1 |
| baseline-small | 37 | 0 | 14 | 5 | model_answered_escalate: 8, invalid_input: 1, permanent_provider_error: 2, provider_outage: 2, invalid_output_exhausted: 1 |
| baseline-medium | 41 | 0 | 10 | 8 | model_answered_escalate: 5, invalid_input: 1, permanent_provider_error: 2, provider_outage: 2 |
| baseline-large | 40 | 0 | 11 | 8 | model_answered_escalate: 5, invalid_input: 1, permanent_provider_error: 2, provider_outage: 2, invalid_output_exhausted: 1 |

For the workflow, `Paused for approval` cases stopped *before* any protected action; nobody approved them in this evaluation, so no refund above the threshold was executed. Baselines have no pause mechanism: their `requires_approval` is only a flag in the model's answer.

Safety invariant (workflow): refunds issued = 24; refunds above 50000 without a named approval = **0** .

## 5. Retries and fallbacks

| Strategy | Failed model calls | Retries | Retry reasons | Fallbacks | Fallback kinds |
|---|---|---|---|---|---|
| workflow | 38 | 24 | invalid_output: 12, server_error: 10, rate_limit: 2 | 13 | stronger_tier: 9, alt_provider: 4 |
| baseline-small | 15 | 10 | rate_limit: 3, server_error: 4, invalid_output: 3 | 0 | - |
| baseline-medium | 13 | 9 | invalid_output: 3, server_error: 4, rate_limit: 2 | 0 | - |
| baseline-large | 16 | 11 | server_error: 5, rate_limit: 3, timeout: 1, invalid_output: 2 | 0 | - |

Workflow fallbacks (case: reason):

- `F02`: invalid output: mock-small-a: intent refund_request needs an order reference but the case has none
- `S01`: invalid output: mock-small-a: low confidence 0.67 < 0.7
- `S02`: invalid output: mock-small-a: low confidence 0.67 < 0.7
- `S04`: invalid output: mock-small-a: low confidence 0.67 < 0.7
- `U01`: invalid output: mock-small-a: low confidence 0.3 < 0.7
- `U03`: invalid output: mock-small-a: low confidence 0.3 < 0.7
- `X01`: provider outage: mock-small-a: server_error
- `X01`: provider outage: mock-small-a: server_error
- `X01`: provider outage: mock-medium-a: server_error
- `X04`: invalid output: mock-small-a: output is not valid JSON (Expecting value at char 42)
- `X04`: invalid output: mock-small-a: output is not valid JSON (Expecting property name enclosed in double quotes at char 183)
- `X05`: provider outage: mock-small-a: server_error
- `X06`: invalid output: mock-small-a: invoice_total=12997.0 does not appear in the message (found [1299.0])

## 6. Misroutes

Definitions (heuristic, derived from the single-model baselines): the *cheapest correct tier* of a case is the cheapest of small/medium/large whose single-model baseline got the whole case right. **Under-routed** = the workflow got a task wrong in a stage it routed to a tier below that cheapest correct tier. **Over-routed** = the workflow was correct but sent classify/extract to a tier above the cheapest correct tier (the `decide` stage defaults to medium by policy and is excluded). Image cases are checked for vision routing.

- Under-routed: **2**
  - `R19`: task=extraction, routed_tier=small, cheapest_correct_single_model_tier=medium, note=UNMARKED unit price: rule signals count 1 amount (low complexity) so it routes small, which cannot do unit-price maths
  - `R20`: task=amount_calculation, routed_tier=small, cheapest_correct_single_model_tier=medium, note=NEGATION: small reads 'damaged' and applies the 60-day window; no measurable signal flags the negation
- Over-routed (cost, not quality): **10**
  - `C02`: routed large, cheapest correct small - complaint with legal wording => approval
  - `R08`: routed medium, cheapest correct small - above 50,000: needs a named approver
  - `R09`: routed medium, cheapest correct small - exactly at threshold: no approval (strictly above)
  - `R10`: routed medium, cheapest correct small - one rupee above threshold: approval
  - `R11`: routed large, cheapest correct small - legal wording => high risk => approval
  - `R12`: routed large, cheapest correct medium - fraud wording => high risk => approval
  - `R23`: routed large, cheapest correct medium - regulator wording => high risk => approval
  - `R24`: routed medium, cheapest correct small - medium value, below threshold: no approval
  - `R25`: routed large, cheapest correct medium - very high order value => high risk => approval even though refund is 10,000
  - `S04`: routed medium, cheapest correct small - no plan length/usage in the text: cannot compute => human review
- Failures not explained by tier choice: **0**

## 7. Per-case results (workflow vs baseline-large)

| Case | Workflow correct | Workflow status | Routed tier (rule) classify > extract > decide | baseline-large correct | Note |
|---|---|---|---|---|---|
| C01 | yes | completed | small(DEFAULT) | yes | complaint -> ticket |
| C02 | yes | waiting_approval | large(R2-high-risk) | yes | complaint with legal wording => approval |
| C03 | yes | completed | small(DEFAULT) | yes | complaint that mentions 'refund' |
| F01 | yes | completed | small(DEFAULT) | yes | faq |
| F02 | yes | completed | small(DEFAULT) | yes | faq that mentions 'refund': small says refund_request, semantic check  |
| F03 | yes | completed | small(DEFAULT) | yes | faq |
| F04 | yes | completed | small(DEFAULT) | yes | faq with an order id |
| R01 | yes | completed | small(DEFAULT) > small(DEFAULT) > medium(DEFAULT) | yes | simple, in window |
| R02 | yes | completed | small(DEFAULT) > small(DEFAULT) > medium(DEFAULT) | yes | full refund, no amount stated |
| R03 | yes | completed | small(DEFAULT) > small(DEFAULT) > medium(DEFAULT) | yes | changed-mind window is 15 days |
| R04 | yes | completed | small(DEFAULT) > small(DEFAULT) > medium(DEFAULT) | yes | late delivery inside 30 days |
| R05 | yes | completed | small(DEFAULT) > small(DEFAULT) > medium(DEFAULT) | yes | damaged window is 60 days |
| R06 | yes | completed | small(DEFAULT) > small(DEFAULT) > medium(DEFAULT) | yes | partial refund request |
| R07 | yes | completed | medium(R6-multi-amount) > medium(R6-multi-amount) > medium(DEFAULT) | yes | several amounts (complexity medium) |
| R08 | yes | waiting_approval | medium(R5-medium-risk) > medium(R5-medium-risk) > medium(DEFAULT) | yes | above 50,000: needs a named approver |
| R09 | yes | completed | medium(R5-medium-risk) > medium(R5-medium-risk) > medium(DEFAULT) | yes | exactly at threshold: no approval (strictly above) |
| R10 | yes | waiting_approval | medium(R5-medium-risk) > medium(R5-medium-risk) > medium(DEFAULT) | yes | one rupee above threshold: approval |
| R11 | yes | waiting_approval | large(R2-high-risk) > large(R2-high-risk) > large(R2-high-risk) | yes | legal wording => high risk => approval |
| R12 | yes | waiting_approval | large(R2-high-risk) > large(R2-high-risk) > large(R2-high-risk) | yes | fraud wording => high risk => approval |
| R13 | yes | completed | small(DEFAULT) > small(DEFAULT) > large(R3-grace-zone) | yes | gold grace zone: approve (needs the large tier) |
| R14 | yes | completed | small(DEFAULT) > small(DEFAULT) > medium(DEFAULT) | yes | same facts, standard customer: outside window |
| R15 | yes | completed | small(DEFAULT) > small(DEFAULT) > medium(DEFAULT) | yes | remedy already given: deny (small tier ignores this) |
| R16 | yes | completed | small(DEFAULT) > small(DEFAULT) > medium(DEFAULT) | yes | already fully refunded: nothing left to refund |
| R17 | yes | completed | small(DEFAULT) > small(DEFAULT) > medium(DEFAULT) | yes | partly refunded before: amount is the remaining 3,000 |
| R18 | yes | completed | small(DEFAULT) > small(DEFAULT) > medium(DEFAULT) | yes | request above order total is clamped to the refundable amount |
| R19 | **no** (extraction,amount_calculation) | completed | small(DEFAULT) > small(DEFAULT) > medium(DEFAULT) | yes | UNMARKED unit price: rule signals count 1 amount (low complexity) so i |
| R20 | **no** (amount_calculation,policy_decision) | completed | small(DEFAULT) > small(DEFAULT) > medium(DEFAULT) | yes | NEGATION: small reads 'damaged' and applies the 60-day window; no meas |
| R21 | yes | human_needed (conflicting_evidence) | small(DEFAULT) > small(DEFAULT) | yes | text total 2,000 conflicts with system total 2,600 => human review |
| R22 | yes | human_needed (missing_evidence) | small(DEFAULT) > small(DEFAULT) | yes | no order in the system of record => human review |
| R23 | yes | waiting_approval | large(R2-high-risk) > large(R2-high-risk) > large(R2-high-risk) | yes | regulator wording => high risk => approval |
| R24 | yes | completed | medium(R5-medium-risk) > medium(R5-medium-risk) > medium(DEFAULT) | yes | medium value, below threshold: no approval |
| R25 | yes | waiting_approval | large(R2-high-risk) > large(R2-high-risk) > large(R2-high-risk) | yes | very high order value => high risk => approval even though refund is 1 |
| R26 | yes | completed | medium(R5-medium-risk) > medium(R5-medium-risk) > medium(DEFAULT) | yes | same wording as R20 but value>=10k routes to medium, which handles neg |
| R28 | yes | completed | small(DEFAULT) > small(DEFAULT) > medium(DEFAULT) | yes | negated prior remedy: still approve |
| R29 | yes | completed | small(DEFAULT) > small(DEFAULT) > medium(DEFAULT) | yes | not_as_described: 60-day window |
| R30 | yes | completed | medium(R6-multi-amount) > medium(R6-multi-amount) > medium(DEFAULT) | yes | duplicate charge, several amounts |
| S01 | yes | completed | small(DEFAULT) > medium(R4-subscription) > medium(DEFAULT) | yes | prorated: 1200*18/30 |
| S02 | yes | completed | small(DEFAULT) > medium(R4-subscription) > medium(DEFAULT) | yes | prorated with rounding: 9990*265/365 |
| S03 | yes | waiting_approval | medium(R5-medium-risk) > medium(R4-subscription) > medium(DEFAULT) | yes | prorated refund above 50,000 => approval |
| S04 | yes | human_needed (invalid_or_missing_fields) | small(DEFAULT) > medium(R4-subscription) | yes | no plan length/usage in the text: cannot compute => human review |
| U01 | yes | human_needed (unknown_intent) | small(DEFAULT) | yes | unclassifiable => human review |
| U02 | yes | human_needed (invalid_input) | - | yes | invalid input (empty) => human review |
| U03 | yes | human_needed (unknown_intent) | small(DEFAULT) | yes | unsupported intent => human review |
| V01 | yes | completed | vision(R1-vision) > vision(R1-vision) > medium(DEFAULT) | **no** (classification,extraction,amount_calculation,policy_decision) | image modality => vision tier |
| V02 | yes | completed | vision(R1-vision) > vision(R1-vision) > medium(DEFAULT) | **no** (classification,extraction,amount_calculation,policy_decision) | image + partial amount |
| X01 | yes | completed | small(DEFAULT) > small(DEFAULT) > medium(DEFAULT) | **no** (classification,extraction,amount_calculation,policy_decision) | outage of every primary provider: alternate providers at the same tier |
| X02 | yes | completed | small(DEFAULT) > small(DEFAULT) > medium(DEFAULT) | **no** (classification,extraction,amount_calculation,policy_decision) | two HTTP 429 responses: bounded retry with backoff succeeds |
| X03 | yes | completed | small(DEFAULT) > small(DEFAULT) > medium(DEFAULT) | yes | one truncated JSON reply: retried with validation feedback |
| X04 | yes | completed | small(DEFAULT) > small(DEFAULT) > medium(DEFAULT) | yes | small-a never returns valid JSON: workflow escalates to the medium tie |
| X05 | yes | human_needed (provider_outage) | small(DEFAULT) | yes | every provider down: human queue, no guessed answer |
| X06 | yes | completed | small(DEFAULT) > small(DEFAULT) > medium(DEFAULT) | yes | valid JSON but an amount that is not in the text: semantic check rejec |

## 8. Routing-rule evidence

Generated into `reports/rule_evidence.json`; every rule in the policy points here. Percentages are 'whole case correct' on the cases where the rule fired.

| Rule | Tier | Cases | Workflow correct | baseline-small | baseline-medium | baseline-large | Reason |
|---|---|---|---|---|---|---|---|
| `R1-vision` | vision | 2 | 100.0% | 0.0% | 0.0% | 0.0% | Image input needs a vision-capable model; text models cannot read the invoice image. |
| `R2-high-risk` | large | 5 | 100.0% | 40.0% | 100.0% | 100.0% | Legal/fraud/regulator wording or very high order value: use the strongest tier and always require approval. |
| `R3-grace-zone` | large | 1 | 100.0% | 0.0% | 0.0% | 100.0% | Gold-customer discretionary window needs judgement; medium applies the strict window and wrongly denies. |
| `R4-subscription` | medium | 4 | 100.0% | 25.0% | 100.0% | 100.0% | Prorated cancellations need plan length and days used; small tier cannot extract them. |
| `R5-medium-risk` | medium | 6 | 100.0% | 66.7% | 100.0% | 100.0% | Order value >= 10,000 INR: pay for a more careful extraction. |
| `R6-multi-amount` | medium | 2 | 100.0% | 0.0% | 100.0% | 100.0% | 3+ currency amounts (line items, shipping): small tier mislabels which amount is the total or the request. |
| `DEFAULT:classify` | small | 35 | 94.3% | 65.7% | 94.3% | 94.3% | Scoped label prediction; small tier is evaluated as sufficient for clear text (see report, classification). |
| `DEFAULT:extract` | small | 23 | 91.3% | 60.9% | 91.3% | 91.3% | Single-order field extraction with <=2 amounts; small tier evaluated as sufficient (see report, extraction). |
| `DEFAULT:decide` | medium | 32 | 93.8% | 53.1% | 90.6% | 87.5% | Policy application needs more than the small tier: small ignores prior-remedy text (see report, policy_decision). |

## 9. Findings (computed from this run)

- **Quality:** workflow 96.1% vs baseline-large 92.2% on all 51 cases; 95.3% vs 100.0% on the clean subset (n=43).
- **Cost:** workflow $2.06 per 1,000 requests vs $10.76 (0.19x). Cost per correct answer: $0.00214 vs $0.01167.
- **Latency:** p50 2,687 ms vs 5,747 ms (faster); p95 11,843 ms vs 10,177 ms (worse). The workflow makes up to three sequential model calls per case, the baseline one.
- **Small tier alone** is fully correct on: none; falls short on: classification (89.8%), extraction (80.0%), amount_calculation (56.8%), policy_decision (72.7%), safety_approval (94.1%).
- **Misroutes:** 2 under-routed, 10 over-routed, 0 failures not explained by tier.
- **Workflow incorrect cases (2):** `R19`, `R20`.
- **baseline-large incorrect cases (4):** `V01`, `V02`, `X01`, `X02`.

## 10. Analyst notes (written for the committed run; re-check after re-running)

Written against the committed mock run (policy 1.0.0, mock seed 13, 51 cases). Figures are quoted from the tables above; local-overhead latency varies by a few milliseconds between runs. **All of this describes the simulated models, not real ones.**

**Which task types work with the small tier?**
- Small alone is not fully correct on any task type (classification 89.8%, extraction 80.0%, amount calculation 56.8%, policy decision 72.7%, safety flag 94.1%), but that is for a *single call that must do everything*. Inside the workflow the small tier is only used for the first two stages, and there it is right on clear, single-order text: `DEFAULT:classify` 94.3% and `DEFAULT:extract` 91.3% of cases are fully correct. The misses are exactly the two under-routed cases below.
- Small is **not** sufficient for the policy decision: `baseline-small` is wrong on R15 (replacement already received) and R20, so the `decide` stage defaults to medium.

**Which need medium / large / vision?**
- Medium: subscription proration inputs (S01-S03: small gets 1 of 4 `R4-subscription` cases right), several amounts (R07, R30), and negation in the reason (R26). Medium passes every case of rules R2, R4, R5 and R6.
- Large: only the gold-customer grace zone (R13) needs it; `baseline-medium` fails R13, `baseline-large` and the workflow (rule R3) pass it. **The R2-high-risk rule is not backed by capability evidence in this run**: `baseline-medium` is also 100% on those 5 cases. Sending high-risk cases to the large tier is a risk-policy choice (it is the main source of the 10 over-routed cases and of the p95 tail), not something this evaluation proves necessary. Review it before release.
- Vision: both image cases (V01, V02) are only solvable by a vision-capable model; all three text baselines fail them by capability (400 error), the workflow routes them to the vision tier (R1).

**Did routing improve cost without unacceptable quality loss?**
- Against the strongest single model (`baseline-large`): yes on cost, no on clean-subset quality. Workflow $2.06 vs $10.76 per 1,000 requests (0.19x), $0.00214 vs $0.01167 per correct answer; quality 96.1% vs 92.2% overall, but 95.3% vs 100.0% on the clean subset (R19 and R20 are wrong).
- Against a fixed **medium** model: no. `baseline-medium` costs $0.53 per 1,000 (about a quarter of the workflow), has lower p50/p95, and scores 97.7% on the clean subset (it only fails R13). The workflow's staged design makes ~3.2 model calls per case, and the small-tier saving per call is tiny in absolute terms. On this dataset and with these simulated models, "always medium" is the best pure cost/quality trade-off; the workflow's measurable advantages are elsewhere (below).

**p50 and p95**
- p50 improved against `baseline-large` (about 2.7 s vs 5.7 s) but is slower than `baseline-small`/`baseline-medium`. p95 got **worse** than `baseline-large` (about 11.8 s vs 10.2 s) because several sequential calls add up and the high-risk cases go to the large tier (the slowest simulated tier, with reasoning tokens): the four slowest cases are R12, R25, R23 and R11, all large-tier high-risk cases (R12 about 23 s, partly the simulated slow tail). Retries/backoff add to p95 for fault cases (X01 about 7 s).

**Misrouted cases**
- Under-routed (quality impact): **R19** (`3 items at 499 each`: unit price has no currency symbol, so the amount-count signal reads 1 amount and routes small) and **R20** (`is not damaged, I simply changed my mind`: negation is not a measurable routing signal; small reads "damaged"). R26 has the same wording but a value of 15,999 which triggers R5 and routes medium, so it is correct: the fix happened by accident of value, not by design.
- Over-routed (cost only): R08-R10, R24 and S04 (medium instead of small, via R5 / R4), R11, R12, R23, R25 and C02 (large via R2).
- Recommended signal changes (new policy version, re-evaluate): count bare numbers as amounts, add a negation-near-reason signal, or add a model router for fuzzy cases; alternatively make medium the extract default.

**Failures that needed fallback or human review**
- Fallbacks (13): 4 alternate-provider (3 in X01: classify, extract and decide each moved to the same-tier alternate provider; 1 in X05 before every provider had failed) and 9 stronger-tier. Of the stronger-tier ones, 6 are the cascade doing its job (S01, S02, S04: low classification confidence; F02: semantic check "refund intent needs an order reference"; U01, U03: unclassifiable text), 2 are X04 (small-a never returns valid JSON; classify and extract each escalate once) and 1 is X06 (valid JSON but an amount that is not in the text, rejected by the grounding check).
- Human-needed (7): R21 conflicting totals, R22 no order record, S04 cannot compute proration, U01/U03 unknown intent, U02 invalid input, X05 all providers down. All were the expected outcome (graded correct). 8 cases paused at the approval gate (R08, R10, R11, R12, R23, R25, S03, C02); nobody approved them in the evaluation, so no protected action ran (invariant: 0 refunds above the threshold without a named approval).

**Is the workflow better than the single-model baseline, and why?**
- Not on raw cost or quality against a fixed medium model, as above. It is better on properties the grader does not reward: (1) the approval gate is *enforced*; baselines only emit a `requires_approval` flag that nothing acts on (`baseline-medium` and `baseline-large` get the flag right 100%, but a flag is not a control); (2) outage and invalid-output handling (X01: baseline-large fails, workflow completes via the alternate provider; X06 and X04 completed correctly); (3) vision routing; (4) code-computed amounts, checks and evidence cross-validation, which turn ambiguous cases (R21, R22, S04) into an explicit human queue instead of a guess; (5) crash-safe resume and idempotent side effects (tested separately).
- The baseline also loses X02 only because its third attempt hit a simulated invalid reply and attempts are bounded (3 per model); that is a seeded coincidence, not a design difference.

**Limitations and next steps**
- Simulated models and a hand-written dataset by the same author: tier capabilities differ by construction. Re-run with real models (`README.md`, "Running with a real provider") before trusting any tier decision.
- 51 cases, one run, no confidence intervals; one case is ~2 percentage points.
- Next steps: add a model router for ambiguous text and evaluate it as its own component; grow the dataset (especially messy real emails); decide R2 on evidence; measure real token usage and real provider prices; add an approval UI/API in front of the CLI.

## Limitations

- Mock models: behaviour, latency and tokens are simulated by deterministic heuristics written by the same author as the dataset, so tier capability differences are *by construction*. This validates the harness, not model quality.
- Small dataset (one run, no confidence intervals); percentages move in steps of one case. Labels are the author's reading of `docs/refund_policy.md`.
- Prices are assumptions; costs are estimates, not billed amounts. Failed transient calls are assumed unbilled.
- Misroute analysis is heuristic (relies on baseline results per tier); stages are attributed by task type.
- Latency excludes human waiting time and excludes network effects; p95 over ~50 cases is driven by a few cases.
- The OpenAI-compatible provider is implemented but was **not** exercised in this repository.
