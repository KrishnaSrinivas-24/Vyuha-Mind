"""Suite 3: fault injection.

Each case breaks one dependency on purpose and runs the simulation on a set of
inputs. A case passes for an input when the run completes, the failure shows up
in the response (a warning, an execution mode or an LLM outcome), and, where
the design says so, the score equals the fully deterministic score.

LLM faults use the real ``AdkJsonAgentRunner`` with ADK's ``Runner`` replaced by
a stub that raises or returns bad output, so the production error path runs
without a network call or an API key.
"""

from __future__ import annotations

import os
import time
from contextlib import ExitStack
from types import SimpleNamespace
from typing import Any, Callable, Dict, List
from unittest.mock import patch

import app.adk_runtime as adk_runtime
import app.agents as agents
import app.free_market_intel as fmi
import app.orchestrator as orchestrator
from app.evaluation import evaluate
from app.input_handler import build_config

from evals.common import percentile, rate
from evals.inputs import grid

STEPS = 5


def _simulate(raw: Dict[str, Any]) -> Dict[str, Any]:
    started = time.perf_counter()
    sim = orchestrator.run_simulation(build_config(raw), num_steps=STEPS)
    sim["_latency_ms"] = (time.perf_counter() - started) * 1000.0
    sim["_score"] = int(evaluate(sim["final_state"], sim["history"])["success_score"])
    return sim


class _StubRunner:
    """Stands in for google.adk.Runner. ``behaviour`` decides what run_async does."""

    behaviour = "raise"

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        pass

    async def run_async(self, **kwargs: Any):
        if self.behaviour == "raise":
            raise RuntimeError("injected: model call failed")
        if self.behaviour == "rate_limit":
            raise RuntimeError("429 RESOURCE_EXHAUSTED: injected quota error")
        # "bad_json": the model answers, but not with JSON.
        part = SimpleNamespace(text="Sure! Here is my analysis of the market...")
        yield SimpleNamespace(
            usage_metadata=SimpleNamespace(prompt_token_count=120, candidates_token_count=15),
            actions=None,
            content=SimpleNamespace(parts=[part]),
        )


def _llm_runner(behaviour: str) -> Callable[[ExitStack], None]:
    def setup(stack: ExitStack) -> None:
        if not adk_runtime.ADK_AVAILABLE:
            raise RuntimeError("google-adk is not installed")
        stack.enter_context(patch.dict(os.environ, {"ENABLE_ADK_AGENTS": "true", "GOOGLE_API_KEY": "injected-fake-key"}))
        stub = type("Stub", (_StubRunner,), {"behaviour": behaviour})
        stack.enter_context(patch.object(adk_runtime, "Runner", stub))
        stack.enter_context(patch.object(adk_runtime, "RETRY_BACKOFF_SECONDS", 0.0))  # keep the suite fast
        stack.enter_context(patch.object(agents, "_adk_runner", adk_runtime.AdkJsonAgentRunner()))
    return setup


def _free_sources(fail: str) -> Callable[[ExitStack], None]:
    def broken(*_a: Any, **_k: Any):
        if fail == "hang":
            time.sleep(1.5)
            return []
        raise ConnectionError("injected: source unreachable")

    def broken_signal(*a: Any, **k: Any):
        broken(*a, **k)
        return 0.5, False

    def setup(stack: ExitStack) -> None:
        stack.enter_context(patch.dict(os.environ, {"DISABLE_LIVE_MARKET_SOURCES": "false", "GROK_API_KEY": ""}))
        stack.enter_context(patch.object(fmi, "SOURCE_TIMEOUT_SECONDS", 0.3))
        for name in ["_fetch_google_news", "_fetch_reddit_rss"]:
            stack.enter_context(patch.object(fmi, name, broken))
        for name in ["_fetch_wikipedia_pageviews", "_fetch_pytrends_signal"]:
            stack.enter_context(patch.object(fmi, name, broken_signal))
    return setup


def _market_hang(stack: ExitStack) -> None:
    def slow(config: Dict[str, Any]) -> Dict[str, Any]:
        time.sleep(1.5)
        return {}
    stack.enter_context(patch.object(orchestrator, "market_analysis_agent", slow))
    stack.enter_context(patch.object(orchestrator, "MARKET_TIMEOUT_SECONDS", 0.3))


def _customer_crash(stack: ExitStack) -> None:
    def crash(*_a: Any, **_k: Any):
        raise RuntimeError("injected: customer agent crashed")
    stack.enter_context(patch.object(orchestrator, "customer_agent", crash))


def _outcomes(sim: Dict[str, Any]) -> Dict[str, int]:
    return sim.get("diagnostics", {}).get("llm", {}).get("outcomes", {}) or {}


# name -> (setup, check(sim, baseline_score) -> (detected, score_should_match))
CASES: Dict[str, Any] = {
    "free_sources_error": (
        _free_sources("error"),
        lambda s: s["market_context"].get("execution_mode") == "deterministic_defaults",
        True,
    ),
    "free_sources_hang": (
        _free_sources("hang"),
        lambda s: s["market_context"].get("execution_mode") == "deterministic_defaults",
        True,
    ),
    "market_agent_hang": (
        _market_hang,
        lambda s: "market_agent_timeout_scenario_defaults_used" in s["warnings"],
        True,
    ),
    "gemini_errors": (
        _llm_runner("raise"),
        lambda s: any(k.startswith("error:") for k in _outcomes(s)) or s["diagnostics"]["llm"]["calls"] == 0,
        True,
    ),
    "gemini_rate_limited": (
        _llm_runner("rate_limit"),
        lambda s: "rate_limited" in _outcomes(s) or s["diagnostics"]["llm"]["calls"] == 0,
        True,
    ),
    "gemini_bad_json": (
        _llm_runner("bad_json"),
        lambda s: "parse_fail" in _outcomes(s) or s["diagnostics"]["llm"]["calls"] == 0,
        True,
    ),
    "customer_agent_crash": (
        _customer_crash,
        lambda s: any(w.startswith("agent_fail:customer") for w in s["warnings"]),
        False,
    ),
}


def run(mode: str, n_inputs: int) -> Dict[str, Any]:
    inputs = grid(limit=n_inputs)
    baseline = {}
    with patch.dict(os.environ, {"ENABLE_ADK_AGENTS": "false", "DISABLE_LIVE_MARKET_SOURCES": "true"}), \
            patch.object(agents, "_adk_runner", adk_runtime.AdkJsonAgentRunner()):
        for i, raw in enumerate(inputs):
            baseline[i] = _simulate(raw)["_score"]

    results: Dict[str, Any] = {}
    for name, (setup, detected, should_match) in CASES.items():
        completed = flagged = matched = 0
        latencies: List[float] = []
        llm_calls: List[int] = []
        errors: List[str] = []
        with ExitStack() as stack:
            try:
                setup(stack)
            except Exception as exc:  # e.g. ADK not installed
                results[name] = {"skipped": str(exc)}
                continue
            for i, raw in enumerate(inputs):
                try:
                    sim = _simulate(raw)
                except Exception as exc:
                    errors.append(f"{type(exc).__name__}: {exc}"[:120])
                    continue
                completed += 1
                flagged += bool(detected(sim))
                matched += sim["_score"] == baseline[i]
                latencies.append(sim["_latency_ms"])
                llm_calls.append(sim.get("diagnostics", {}).get("llm", {}).get("calls", 0))
        n = len(inputs)
        results[name] = {
            "completed": rate(completed, n),
            "failure_detected": rate(flagged, n),
            "score_equals_deterministic": rate(matched, n) if should_match else None,
            "latency_ms": {"p50": percentile(latencies, 50), "p95": percentile(latencies, 95)},
            "llm_calls_per_run_max": max(llm_calls) if llm_calls else None,
            "errors": errors[:3],
        }
    return {"inputs": n_inputs, "steps": STEPS, "cases": results}
