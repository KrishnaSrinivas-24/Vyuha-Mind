"""Build evals/REPORT.md from the result files in evals/results/."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Optional

EVALS = Path(__file__).resolve().parent
RESULTS = EVALS / "results"


def _pct(r: Optional[Dict[str, Any]]) -> str:
    if not r or r.get("rate") is None:
        return "n/a"
    lo, hi = r["ci95"]
    return f"{r['rate'] * 100:.0f}% (n={r['n']}, 95% CI {lo * 100:.0f}–{hi * 100:.0f}%)"


def _ms(v: Any) -> str:
    return "n/a" if v is None else f"{v:,.0f} ms" if v >= 10 else f"{v:.1f} ms"


def _outcomes(counts: Dict[str, int]) -> str:
    return ", ".join(f"{k}: {v}" for k, v in counts.items())


def _section(res: Dict[str, Any]) -> List[str]:
    s = res["suites"]
    title = "Deterministic mode (no LLM)" if res["mode"] == "deterministic" else f"LLM mode ({res.get('provider') or 'gemini'}: {res['model']})"
    lines = [f"## {title}", "",
             f"Run {res['ran_at']} on commit `{res['commit']}`, Python {res['python']}, "
             f"live market sources {'on' if res['live_sources'] else 'off'}"
             f"{', quick sample' if res['quick'] else ''}. Raw numbers: `evals/results/{res['mode']}{'' if res['mode'] != 'llm' or (res.get('provider') or 'gemini') == 'gemini' else '-' + res['provider']}{'-quick' if res['quick'] else ''}.json`.", ""]

    for key, label in [("prd", "development set"), ("prd_holdout", "held-out set")]:
        if key not in s:
            continue
        p = s[key]
        modes = ", ".join(f"{k}: {v}" for k, v in p["extraction_modes"].items())
        lines += [f"### 1{'a' if key == 'prd' else 'b'}. PRD extraction, {label}", "",
                  f"{p['n_prds']} hand-labelled PRDs (`evals/datasets/{key}`), 6 fields each. Extraction path used: {modes}.", "",
                  "| Metric | Result |", "|---|---|",
                  f"| Field accuracy (all 6 fields) | {_pct(p['field_accuracy'])} |",
                  f"| PRDs with every field right | {_pct(p['all_fields_correct'])} |",
                  f"| Feature list F1 (mean) | {p['features_f1_mean']:.2f} |"]
        for f, r in p["per_field"].items():
            lines.append(f"| {f} | {_pct(r)} |")
        lines += [f"| Latency per PRD | p50 {_ms(p['latency_ms']['p50'])}, p95 {_ms(p['latency_ms']['p95'])} |",
                  f"| LLM calls / cost | {p['llm']['calls']} calls, ${p['llm']['cost']['usd']:.4f} total |"]
        if p["llm"].get("outcomes"):
            lines.append(f"| LLM call outcomes | {_outcomes(p['llm']['outcomes'])} |")
        lines.append("")

    if "consistency" in s:
        c = s["consistency"]
        rp = c["repeatability"]
        lines += ["### 2. Consistency", "",
                  f"Repeatability: {rp['inputs']} inputs × {rp['repeats']} runs each. Relations allow a tolerance of {c['tolerance_points']} points.", "",
                  "| Check | Result |", "|---|---|",
                  f"| Same input gives the same score | {_pct(rp['identical_scores'])}; max spread {rp['max_spread_points']} points |",
                  f"| Raising price 0.8× → 1.6× does not raise the score | {_pct(c['relations']['price_up_not_better'])} |",
                  f"| A boom scores at least as well as a recession | {_pct(c['relations']['boom_not_worse_than_recession'])} |",
                  f"| 6 features score at least as well as 1 | {_pct(c['relations']['more_features_not_worse'])} |", ""]
        if c.get("violations"):
            lines += ["Example violations (first few):", ""]
            for rel, rows in c["violations"].items():
                for row in rows[:3]:
                    lines.append(f"- `{rel}`: {json.dumps(row)}")
            lines.append("")

    if "faults" in s:
        f = s["faults"]
        lines += ["### 3. Fault injection", "",
                  f"Each case breaks one dependency and runs {f['inputs']} simulations ({f['steps']} steps).", "",
                  "| Injected fault | Run completed | Failure visible in response | Score = deterministic score | Latency p95 |",
                  "|---|---|---|---|---|"]
        for name, r in f["cases"].items():
            if "skipped" in r:
                lines.append(f"| {name} | skipped: {r['skipped']} | | | |")
                continue
            match = _pct(r["score_equals_deterministic"]) if r["score_equals_deterministic"] else "not expected"
            lines.append(f"| {name} | {_pct(r['completed'])} | {_pct(r['failure_detected'])} | {match} | {_ms(r['latency_ms']['p95'])} |")
        lines.append("")

    if "latency" in s:
        l = s["latency"]
        cost = l["cost_usd_per_run"]
        lines += ["### 4. Latency and cost of `POST /simulate`", "",
                  f"{l['runs']} requests, {l['steps']} steps each, in-process API client.", "",
                  "| Metric | Result |", "|---|---|",
                  f"| Latency | p50 {_ms(l['latency_ms']['p50'])}, p95 {_ms(l['latency_ms']['p95'])}, max {_ms(l['latency_ms']['max'])} |",
                  f"| LLM calls per run | mean {l['llm_calls_per_run']['mean']}, max {l['llm_calls_per_run']['max']} |",
                  *([f"| Runs with no LLM call (deterministic fallback) | {l['runs_without_llm']} of {l['runs']} |"] if res["mode"] == "llm" and "runs_without_llm" in l else []),
                  *([f"| Latency, runs where every agent reached the LLM | n={l['latency_ms_full_llm_runs']['n']}, p50 {_ms(l['latency_ms_full_llm_runs']['p50'])}, p95 {_ms(l['latency_ms_full_llm_runs']['p95'])} |"] if res["mode"] == "llm" and "latency_ms_full_llm_runs" in l else []),
                  *([f"| LLM call outcomes | {_outcomes(l['llm_outcomes'])} |"] if l.get("llm_outcomes") else []),
                  f"| Tokens per run | {l['tokens_per_run']['input_mean']} in, {l['tokens_per_run']['output_mean']} out (mean) |",
                  f"| Cost per run | mean ${cost['mean']:.5f}, p95 ${cost['p95']:.5f} |",
                  f"| HTTP failures | {l['http_failures']} |",
                  f"| Status bands | {', '.join(f'{k} {v}' for k, v in sorted(l['status_counts'].items()))} |", ""]
    return lines


HEADER = """# Vyuha-Mind eval report

Generated by `python -m evals.run` (see `evals/README.md`). Every number below
comes from a result file in `evals/results/`, and re-running the command
reproduces it. Do not edit this file by hand.

**What is measured**

1. **PRD extraction:** does `/prd/parse` pull the right product name, price, region,
   pricing strategy, audience, scenario and features out of a PRD? Scored against
   20 hand-labelled development PRDs, plus 10 held-out PRDs that were written
   before any fix and not looked at while fixing, so fixes can't be tuned to them.
2. **Consistency:** is a run repeatable, and do known-direction changes (price up,
   boom vs recession, more features) move the score the right way?
3. **Fault injection:** when a market source, the market agent, Gemini, or an
   agent fails, does the run still finish, does the response say so, and does the
   score fall back to the deterministic value?
4. **Latency and cost** of `POST /simulate`, from recorded token counts and the
   dated prices in `evals/prices.json`.

**Limits.** 20 and 10 PRDs are small sets: the 95% confidence intervals are shown so the
uncertainty is visible. 28 of the 30 PRDs were written for this eval and labelled by
hand, so they test the extractor on clean, realistic documents, not on messy real
ones. The held-out set has now been used to check one round of fixes; a new one
should be written before the next round. The simulator itself has no ground truth to score against, so suites 2–4
check behaviour and reliability, not whether a launch would really succeed.
"""


def write_report() -> Path:
    parts = [HEADER]
    order = ["deterministic.json", "llm.json", "llm-ollama.json",
             "deterministic-quick.json", "llm-quick.json", "llm-ollama-quick.json"]
    found = [RESULTS / n for n in order if (RESULTS / n).exists()]
    if not any(p.name.startswith("llm") for p in found):
        parts.append("## LLM mode\n\nNot run yet. Run `python -m evals.run --mode llm` with `GOOGLE_API_KEY` set in `.env`.\n")
    for path in found:
        parts.append("\n".join(_section(json.loads(path.read_text(encoding="utf-8")))))
    out = EVALS / "REPORT.md"
    out.write_text("\n".join(parts).rstrip() + "\n", encoding="utf-8")
    return out


if __name__ == "__main__":
    print(write_report())
