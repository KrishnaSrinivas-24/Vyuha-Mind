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


def _wait_for_breaker() -> float:
    """Sleep until the LLM circuit breaker is closed; return seconds waited.

    Without this, one burst of 429s opens the breaker and every later run
    measures the no-LLM path, which is not what LLM mode is meant to time.
    """
    from app import agents
    waited = 0.0
    while agents._llm_runner.breaker_open:
        time.sleep(1.0)
        waited += 1.0
    return waited


def run(mode: str, n_runs: int, pace_seconds: float = 0.0) -> Dict[str, Any]:
    """``pace_seconds``: pause between requests (LLM mode), to stay under the
    API's requests-per-minute quota. Pauses are not counted in latency."""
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
    llm_run_latencies: List[float] = []
    waited = 0.0
    for i, raw in enumerate(grid(limit=n_runs)):
        if mode == "llm":
            if i and pace_seconds:
                time.sleep(pace_seconds)
            waited += _wait_for_breaker()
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
        elif not llm.get("outcomes", {}).get("skipped_breaker_open"):
            llm_run_latencies.append(latencies[-1])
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
        # Latency of runs where every agent call reached the LLM (none skipped).
        "latency_ms_full_llm_runs": {"n": len(llm_run_latencies), "p50": percentile(llm_run_latencies, 50),
                                     "p95": percentile(llm_run_latencies, 95)},
        # Per-call latency of LLM calls that succeeded. On a rate-limited free
        # tier, run latency is mostly waiting; this is the model's own speed.
        "llm_call_latency_ms_ok": {
            "n": len(ok_ms := [c["latency_ms"] for c in all_calls if c.get("outcome") == "ok"]),
            "p50": percentile(ok_ms, 50), "p95": percentile(ok_ms, 95),
        },
        "pace_seconds": pace_seconds,
        "breaker_wait_seconds": waited,
        "llm_outcomes": outcome_counts(all_calls),
        "llm_calls_per_run": {"mean": mean(calls_per_run), "max": max(calls_per_run) if calls_per_run else None},
        "tokens_per_run": {"input_mean": mean(in_tok), "output_mean": mean(out_tok)},
        "cost_usd_per_run": {"mean": round(statistics.mean(costs), 6) if costs else None,
                             "p95": round(sorted(costs)[max(0, int(0.95 * len(costs)) - 1)], 6) if costs else None},
        "status_counts": statuses,
    }
