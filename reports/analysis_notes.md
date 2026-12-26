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
