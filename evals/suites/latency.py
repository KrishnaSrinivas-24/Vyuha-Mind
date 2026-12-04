"""Suite 4: end-to-end latency and cost of POST /simulate.

Calls the real API (FastAPI TestClient, in process) on a grid of inputs and
reports p50/p95 wall-clock latency, LLM calls and tokens per run, and dollar
cost per run from the recorded token counts and prices.json.
"""

from __future__ import annotations

import statistics
import time
from typing import Any, Dict, List

from fastapi.testclient import TestClient

from evals.common import cost_usd, outcome_counts, percentile
from evals.inputs import grid

STEPS = 5


def run(mode: str, n_runs: int) -> Dict[str, Any]:
    import app.main as main
    main.RATE_LIMIT_PER_MINUTE = 0  # the eval is the only client
    client = TestClient(main.app)

    latencies: List[float] = []
    calls_per_run: List[int] = []
    in_tok: List[int] = []
    out_tok: List[int] = []
    costs: List[float] = []
    failures = 0
    statuses: Dict[str, int] = {}
    all_calls: List[Dict[str, Any]] = []
    runs_without_llm = 0
    for raw in grid(limit=n_runs):
        started = time.perf_counter()
        resp = client.post("/simulate", json={"input": raw, "num_steps": STEPS})
        latencies.append((time.perf_counter() - started) * 1000.0)
        if resp.status_code != 200:
            failures += 1
            continue
        body = resp.json()
        llm = body.get("diagnostics", {}).get("llm", {})
        calls = body.get("diagnostics", {}).get("llm_calls", [])
        calls_per_run.append(llm.get("calls", 0))
        all_calls.extend(calls)
        if not llm.get("calls"):
            runs_without_llm += 1
        in_tok.append(llm.get("input_tokens") or 0)
        out_tok.append(llm.get("output_tokens") or 0)
        costs.append(cost_usd(calls)["usd"])
        status = body["evaluation"]["status"]
        statuses[status] = statuses.get(status, 0) + 1

    mean = lambda xs: round(statistics.mean(xs), 2) if xs else None  # noqa: E731
    return {
        "runs": n_runs,
        "steps": STEPS,
        "http_failures": failures,
        "latency_ms": {"p50": percentile(latencies, 50), "p95": percentile(latencies, 95), "max": round(max(latencies), 1)},
        # A run with no LLM calls fell back to deterministic agents, so its
        # latency is not an LLM latency. Check this before quoting the p50.
        "runs_without_llm": runs_without_llm,
        "llm_outcomes": outcome_counts(all_calls),
        "llm_calls_per_run": {"mean": mean(calls_per_run), "max": max(calls_per_run) if calls_per_run else None},
        "tokens_per_run": {"input_mean": mean(in_tok), "output_mean": mean(out_tok)},
        "cost_usd_per_run": {"mean": round(statistics.mean(costs), 6) if costs else None,
                             "p95": round(sorted(costs)[max(0, int(0.95 * len(costs)) - 1)], 6) if costs else None},
        "status_counts": statuses,
    }
