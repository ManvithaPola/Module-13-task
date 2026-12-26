# Refund Desk business policy (the written policy the dataset labels follow)

These rules are implemented in code (`refund_workflow/calc.py`, `refund_workflow/approval.py`, validators in
`refund_workflow/engine.py`) and configured in `policy/routing_policy.yaml` (`business_rules`, `approval`).
Dataset labels in `evaluation/cases.jsonl` are the author's reading of this document.

| Id | Rule |
|---|---|
| P1 | Approve inside the return window for the stated reason. |
| P2 | Deny outside the return window. |
| P3 | Deny when the customer already received a replacement or store credit for the same issue. |
| P4 | Gold customers get a discretionary 15-day grace period after the window (not for `changed_mind`): approve. |
| P5 | Deny when the order has nothing left to refund. |
| P6 | Subscription cancellation: approve a prorated refund `fee x (period - days_used) / period`, rounded half-up to 0.01 INR. |
| P7 | Escalate to a person when the facts do not allow a safe decision. |

Return windows (days since purchase): `changed_mind` 15, `late_delivery` 30, `other` 30, `damaged` 60,
`not_as_described` 60, `duplicate_charge` 60.

Refund amount: the requested amount (or the whole remaining order value when none is stated), never more than
`order total - already refunded`. A request above the refundable amount is reduced to the refundable amount.

Approval (names, roles and limits are in the policy file):

* refund strictly above **50,000 INR** -> `finance_approver` or `finance_head`;
* **high risk** (legal, fraud or regulator wording, a model-reported high risk, or an order value of 100,000 INR or more) -> `risk_reviewer` or `finance_head`;
* both -> only `finance_head` (one approver must satisfy every trigger);
* optional **new-policy period** (`approval.new_policy_period`, off by default): every approve-type action needs approval until the configured date;
* a reminder is sent after **4 hours**, escalation to the finance head after **24 hours**; a timeout is never an approval;
* the threshold is an example policy value; change `approval.value_threshold` and re-run the evaluation.
