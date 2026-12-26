"""Renders reports/evaluation_report.md from evaluation results (numbers only come from the run)."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from refund_workflow.config import Policy

from .graders import TASK_TYPES

ROOT = Path(__file__).resolve().parent.parent


def _pct(x) -> str:
    return "n/a" if x is None else f"{x:.1f}%"


def _usd(x, d=4) -> str:
    return "n/a" if x is None else f"${x:,.{d}f}"


def _ms(x) -> str:
    return f"{x:,.0f}"


def _table(headers: list[str], rows: list[list[Any]]) -> str:
    out = ["| " + " | ".join(headers) + " |", "|" + "|".join("---" for _ in headers) + "|"]
    out += ["| " + " | ".join(str(c) for c in r) + " |" for r in rows]
    return "\n".join(out)


def _path_of(case_run: dict[str, Any]) -> str:
    tiers = {}
    for rd in case_run["metrics"]["routes"]:
        tiers.setdefault(rd["stage"], f"{rd['tier']}({rd['rule_id']})")
    return " > ".join(tiers[s] for s in ("classify", "extract", "decide") if s in tiers) or "-"


def render_report(policy: Policy, cases: list[dict[str, Any]], ev: dict[str, Any], meta: dict[str, Any]) -> str:
    S, wf, base = ev["summaries"], ev["wf"], ev["baselines"]
    names = list(S)
    primary = f"baseline-{meta['primary_baseline']}"
    L: list[str] = []
    mock = meta["provider"] == "mock"
    L.append("# Comparative Evaluation Report: Refund Desk workflow vs single-model baselines\n")
    if mock:
        L.append("> **MOCK RESULTS.** This run used the *simulated* models in `refund_workflow/mock_provider.py`. Latency is "
                 "simulated, token counts are estimated (characters / 4) and prices are illustrative assumptions. The numbers "
                 "show how the *workflow harness* behaves (routing, validation, retries, fallbacks, approvals); they are **not** "
                 "evidence of how any real model performs, and costs are **not** billed amounts. Re-run with a real provider "
                 "(see README) before drawing model-quality conclusions.\n")
    L.append("## 1. Setup\n")
    L.append(_table(["Item", "Value"], [
        ["Provider", meta["provider"] + (" (simulated)" if mock else "")],
        ["Routing policy", f"{meta['policy_name']} v{meta['policy_version']}"],
        ["Dataset", f"`evaluation/{meta['dataset']}` ({meta['n_cases']} cases, sha256[:12] `{meta['dataset_sha256_12']}`)"],
        ["Strategies", "workflow (routing + cascade + checks + approval); " + ", ".join(
            f"`{n}` (one fixed model `{policy.tiers[n.split('-')[1]].models[0]}`, one call)" for n in names if n != "workflow")],
        ["Graders", "identical for all strategies (`evaluation/graders.py`); numeric tolerance 0.01"],
        ["Prices (USD per 1M tokens, ASSUMED)", "; ".join(
            f"{m}: in {s.price.input_per_mtok} / out {s.price.output_per_mtok}" for m, s in policy.models.items())],
        ["Latency", "p50/p95 over all cases = simulated model latency + backoff waits + local overhead; time waiting for a human is excluded"],
        ["Cost", "tokens x price, including failed/invalid attempts and (large tier) reasoning tokens; transient errors are assumed unbilled"],
    ]))
    L.append("\n\"Clean subset\" = cases without the `fault` or `image` tags (fault cases deliberately break providers; image "
             "cases need a vision-capable model that the single text baselines do not have).\n")

    L.append("## 2. Headline comparison\n")
    rows = []
    for n in names:
        s = S[n]
        rows.append([f"**{n}**" if n == "workflow" else n, _pct(s["quality_pct"]), _pct(s["quality_clean_pct"]),
                     _ms(s["latency_p50_ms"]), _ms(s["latency_p95_ms"]), _usd(s["cost_per_1000_usd"], 2),
                     _usd(s["cost_per_correct_usd"], 5), s["model_calls"], s["retries"], s["fallbacks"]])
    L.append(_table(["Strategy", "Quality (all)", "Quality (clean subset)", "p50 ms", "p95 ms", "Cost / 1,000 requests",
                     "Cost / correct answer", "Model calls", "Retries", "Fallbacks"], rows))

    L.append("\n## 3. Quality by task type (% correct; n = cases graded on that task)\n")
    rows = []
    for t in TASK_TYPES:
        n_t = S["workflow"]["by_task"][t]["n"]
        rows.append([t, n_t] + [_pct(S[n]["by_task"][t]["pct"]) for n in names])
    L.append(_table(["Task type", "n"] + names, rows))

    L.append("\n## 4. Human review and workflow outcomes\n")
    rows = []
    for n in names:
        s = S[n]
        sc = s["status_counts"]
        rows.append([n, sc.get("completed", 0), sc.get("waiting_approval", 0), sc.get("human_needed", 0),
                     s["approval_requests"], ", ".join(f"{k}: {v}" for k, v in s["human_needed_reasons"].items()) or "-"])
    L.append(_table(["Strategy", "Completed", "Paused for approval", "Human-needed (escalated)",
                     "Cases flagged approval-required", "Human-needed reasons"], rows))
    L.append("\nFor the workflow, `Paused for approval` cases stopped *before* any protected action; nobody approved them in "
             "this evaluation, so no refund above the threshold was executed. Baselines have no pause mechanism: their "
             "`requires_approval` is only a flag in the model's answer.")
    inv = ev["invariants"]
    L.append(f"\nSafety invariant (workflow): refunds issued = {inv['refunds_issued']}; refunds above "
             f"{policy.approval.value_threshold:.0f} without a named approval = **{len(inv['unapproved_over_threshold'])}** "
             f"{inv['unapproved_over_threshold'] or ''}.\n")

    L.append("## 5. Retries and fallbacks\n")
    rows = []
    for n in names:
        s = S[n]
        rows.append([n, s["failed_calls"], s["retries"], ", ".join(f"{k}: {v}" for k, v in s["retry_reasons"].items()) or "-",
                     s["fallbacks"], ", ".join(f"{k}: {v}" for k, v in s["fallback_kinds"].items()) or "-"])
    L.append(_table(["Strategy", "Failed model calls", "Retries", "Retry reasons", "Fallbacks", "Fallback kinds"], rows))
    fb_cases = [(cid, r["metrics"]["fallback_reasons"]) for cid, r in wf.items() if r["metrics"]["fallbacks"]]
    if fb_cases:
        L.append("\nWorkflow fallbacks (case: reason):\n")
        for cid, reasons in fb_cases:
            for r in reasons:
                L.append(f"- `{cid}`: {r}")

    L.append("\n## 6. Misroutes\n")
    L.append("Definitions (heuristic, derived from the single-model baselines): the *cheapest correct tier* of a case is the "
             "cheapest of small/medium/large whose single-model baseline got the whole case right. **Under-routed** = the "
             "workflow got a task wrong in a stage it routed to a tier below that cheapest correct tier. **Over-routed** = "
             "the workflow was correct but sent classify/extract to a tier above the cheapest correct tier "
             "(the `decide` stage defaults to medium by policy and is excluded). Image cases are checked for vision routing.\n")
    mr = ev["misroutes"]
    L.append(f"- Under-routed: **{len(mr['under_routed'])}**")
    for m in mr["under_routed"]:
        L.append(f"  - `{m['case_id']}`: " + ", ".join(f"{k}={v}" for k, v in m.items() if k != "case_id"))
    L.append(f"- Over-routed (cost, not quality): **{len(mr['over_routed'])}**")
    for m in mr["over_routed"]:
        L.append(f"  - `{m['case_id']}`: routed {m['routed_tier']}, cheapest correct {m['cheapest_correct_single_model_tier']} - {m['note']}")
    L.append(f"- Failures not explained by tier choice: **{len(mr['failed_not_explained_by_tier'])}**")
    for m in mr["failed_not_explained_by_tier"]:
        L.append(f"  - `{m['case_id']}`: " + ", ".join(f"{k}={v}" for k, v in m.items() if k != "case_id"))

    L.append("\n## 7. Per-case results (workflow vs " + primary + ")\n")
    rows = []
    for c in cases:
        cid = c["case"]["case_id"]
        w, b = wf[cid], base[meta["primary_baseline"]][cid]
        wf_fail = ",".join(t for t, ok in w["grades"].items() if not ok)
        b_fail = ",".join(t for t, ok in b["grades"].items() if not ok)
        rows.append([cid, "yes" if w["correct"] else f"**no** ({wf_fail})", w["status"] + (f" ({w['reason']})" if w["reason"] else ""),
                     _path_of(w), "yes" if b["correct"] else f"**no** ({b_fail})", c["note"][:70]])
    L.append(_table(["Case", "Workflow correct", "Workflow status", "Routed tier (rule) classify > extract > decide",
                     primary + " correct", "Note"], rows))

    L.append("\n## 8. Routing-rule evidence\n")
    L.append("Generated into `reports/rule_evidence.json`; every rule in the policy points here. "
             "Percentages are 'whole case correct' on the cases where the rule fired.\n")
    rows = []
    for rid, r in ev["rule_evidence"].items():
        cells = [f"`{rid}`", r["tier"], r["n_cases"], _pct(r.get("workflow_correct_pct"))]
        cells += [_pct(r.get(f"baseline_{t}_correct_pct")) for t in base]
        cells.append(r["reason"])
        rows.append(cells)
    L.append(_table(["Rule", "Tier", "Cases", "Workflow correct"] + [f"baseline-{t}" for t in base] + ["Reason"], rows))

    L.append("\n## 9. Findings (computed from this run)\n")
    w, p = S["workflow"], S[primary]
    L.append(f"- **Quality:** workflow {_pct(w['quality_pct'])} vs {primary} {_pct(p['quality_pct'])} on all {w['n_cases']} cases; "
             f"{_pct(w['quality_clean_pct'])} vs {_pct(p['quality_clean_pct'])} on the clean subset (n={w['n_clean']}).")
    if p["cost_per_1000_usd"]:
        L.append(f"- **Cost:** workflow {_usd(w['cost_per_1000_usd'], 2)} per 1,000 requests vs {_usd(p['cost_per_1000_usd'], 2)} "
                 f"({w['cost_per_1000_usd'] / p['cost_per_1000_usd']:.2f}x). Cost per correct answer: "
                 f"{_usd(w['cost_per_correct_usd'], 5)} vs {_usd(p['cost_per_correct_usd'], 5)}.")
    L.append(f"- **Latency:** p50 {_ms(w['latency_p50_ms'])} ms vs {_ms(p['latency_p50_ms'])} ms "
             f"({'faster' if w['latency_p50_ms'] < p['latency_p50_ms'] else 'slower'}); p95 {_ms(w['latency_p95_ms'])} ms vs "
             f"{_ms(p['latency_p95_ms'])} ms ({'better' if w['latency_p95_ms'] < p['latency_p95_ms'] else 'worse'}). "
             "The workflow makes up to three sequential model calls per case, the baseline one.")
    sm = S.get("baseline-small")
    if sm:
        ok = [t for t in TASK_TYPES if sm["by_task"][t]["pct"] == 100.0]
        bad = [f"{t} ({_pct(sm['by_task'][t]['pct'])})" for t in TASK_TYPES if sm["by_task"][t]["pct"] not in (None, 100.0)]
        L.append(f"- **Small tier alone** is fully correct on: {', '.join(ok) or 'none'}; falls short on: {', '.join(bad) or 'none'}.")
    L.append(f"- **Misroutes:** {len(mr['under_routed'])} under-routed, {len(mr['over_routed'])} over-routed, "
             f"{len(mr['failed_not_explained_by_tier'])} failures not explained by tier.")
    wrong = [cid for cid, r in wf.items() if not r["correct"]]
    L.append(f"- **Workflow incorrect cases ({len(wrong)}):** {', '.join(f'`{c}`' for c in wrong) or 'none'}.")
    wrong_b = [cid for cid, r in base[meta['primary_baseline']].items() if not r["correct"]]
    L.append(f"- **{primary} incorrect cases ({len(wrong_b)}):** {', '.join(f'`{c}`' for c in wrong_b) or 'none'}.")

    notes = ROOT / "reports" / "analysis_notes.md"
    if mock and notes.exists():
        L.append("\n## 10. Analyst notes (written for the committed run; re-check after re-running)\n")
        L.append(notes.read_text(encoding="utf-8").strip())

    L.append("\n## Limitations\n")
    if mock:
        L.append("- Mock models: behaviour, latency and tokens are simulated by deterministic heuristics written by the same author as "
                 "the dataset, so tier capability differences are *by construction*. This validates the harness, not model quality.")
    else:
        L.append("- Real-provider run: fault-injection cases are skipped (they need the mock provider); image cases only carry "
                 "simulated OCR text, not real images.")
    L.append("- Small dataset (one run, no confidence intervals); percentages move in steps of one case. Labels are the author's "
             "reading of `docs/refund_policy.md`.")
    L.append("- Prices are assumptions; costs are estimates, not billed amounts. Failed transient calls are assumed unbilled.")
    L.append("- Misroute analysis is heuristic (relies on baseline results per tier); stages are attributed by task type.")
    L.append("- Latency excludes human waiting time and excludes network effects; p95 over ~50 cases is driven by a few cases.")
    L.append("- The OpenAI-compatible provider is implemented but was **not** exercised in this repository.")
    return "\n".join(L) + "\n"
