"""Per-run telemetry for every LLM call: model, tokens, latency and outcome.

A simulation opens a run with ``start_run()``. Every LLM call made while that
run is active (including calls in worker threads started through
``run_in_context``) is appended to the run's call list with ``record()``.
``summarize()`` turns the list into the numbers the API returns and the eval
harness reads. Dollar cost is deliberately not computed here: prices change,
so cost is derived later from these token counts and a dated price table.
"""

from __future__ import annotations

import contextvars
import math
import threading
from contextlib import contextmanager
from typing import Any, Callable, Dict, Iterator, List, Optional

_calls: contextvars.ContextVar[Optional[List[Dict[str, Any]]]] = contextvars.ContextVar("llm_calls", default=None)
_llm_disabled: contextvars.ContextVar[bool] = contextvars.ContextVar("llm_disabled", default=False)
_lock = threading.Lock()


def start_run() -> contextvars.Token:
    """Begin collecting LLM calls for the current context."""
    return _calls.set([])


def end_run(token: contextvars.Token) -> List[Dict[str, Any]]:
    """Stop collecting and return the calls recorded since ``start_run``."""
    calls = _calls.get() or []
    _calls.reset(token)
    return list(calls)


def record(
    *,
    provider: str,
    model: str,
    agent: str,
    latency_ms: float,
    outcome: str,
    input_tokens: Optional[int] = None,
    output_tokens: Optional[int] = None,
) -> None:
    """Append one call to the active run. A no-op when no run is active."""
    calls = _calls.get()
    if calls is None:
        return
    entry = {
        "provider": provider,
        "model": model,
        "agent": agent,
        "latency_ms": round(float(latency_ms), 1),
        "outcome": outcome,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
    }
    with _lock:
        calls.append(entry)


def run_in_context(fn: Callable[..., Any], *args: Any) -> Callable[[], Any]:
    """Wrap ``fn(*args)`` so it runs in a copy of the caller's context (for thread pools)."""
    ctx = contextvars.copy_context()
    return lambda: ctx.run(fn, *args)


def llm_disabled() -> bool:
    return _llm_disabled.get()


@contextmanager
def llm_off() -> Iterator[None]:
    """Force deterministic mode for everything run inside this block (e.g. Monte Carlo)."""
    token = _llm_disabled.set(True)
    try:
        yield
    finally:
        _llm_disabled.reset(token)


def _percentile(values: List[float], pct: float) -> Optional[float]:
    if not values:
        return None
    ordered = sorted(values)
    rank = max(0, math.ceil(pct / 100.0 * len(ordered)) - 1)
    return round(ordered[rank], 1)


def summarize(calls: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Aggregate a run's calls: counts by outcome, token totals, latency percentiles."""
    outcomes: Dict[str, int] = {}
    for c in calls:
        outcomes[c["outcome"]] = outcomes.get(c["outcome"], 0) + 1
    # Calls the circuit breaker skipped were never sent: count them in
    # outcomes only, not in calls, tokens or latency.
    calls = [c for c in calls if c["outcome"] != "skipped_breaker_open"]
    latencies = [c["latency_ms"] for c in calls]
    in_tok = [c["input_tokens"] for c in calls if c["input_tokens"] is not None]
    out_tok = [c["output_tokens"] for c in calls if c["output_tokens"] is not None]
    return {
        "calls": len(calls),
        "outcomes": outcomes,
        "models": sorted({c["model"] for c in calls}),
        "input_tokens": sum(in_tok) if in_tok else 0,
        "output_tokens": sum(out_tok) if out_tok else 0,
        "calls_missing_usage": sum(1 for c in calls if c["input_tokens"] is None),
        "latency_ms_p50": _percentile(latencies, 50),
        "latency_ms_p95": _percentile(latencies, 95),
        "latency_ms_total": round(sum(latencies), 1),
    }
