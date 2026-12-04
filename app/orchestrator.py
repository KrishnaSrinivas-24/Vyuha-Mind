"""
Multi-Agent Orchestration Engine

Coordinates the execution of four specialized AI agents (market, customer, competitor, investor)
in a simulation loop. Implements:
- Sequential agent execution (market, then customer → competitor → investor per step) with timeouts
- Graceful fallback logic when agents fail
- Convergence detection to stop early when demand stabilizes
- Comprehensive logging and diagnostics

Key Design Patterns:
- Timeout-safe agent calls prevent hanging on slow LLM APIs
- All agents have deterministic fallback values
- Agent failures don't halt the simulation
- Early convergence detection optimizes runtime
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, TimeoutError
from copy import deepcopy
from typing import Any, Callable, Dict, List, Optional, Tuple

import os

from app import llm_telemetry
from app.agents import (
    competitor_agent,
    customer_agent,
    investor_agent,
    market_analysis_agent,
    baseline_competition,
    scenario_market_defaults,
)

# Configuration constants
AGENT_TIMEOUT_SECONDS = float(os.getenv("AGENT_TIMEOUT_SECONDS", "12"))  # Timeout per agent call (seconds)
# The market agent tries up to four tiers in sequence (free sources ~4 s in parallel,
# Grok up to 8 s, then Gemini), so its budget must exceed the sum of its parts.
MARKET_TIMEOUT_SECONDS = float(os.getenv("MARKET_TIMEOUT_SECONDS", "25"))
CONVERGENCE_DELTA_THRESHOLD = 0.01  # Min demand delta to trigger convergence check
CONVERGENCE_STREAK_REQUIRED = 2  # How many steps of low delta to trigger early stop


def _run_with_timeout(
    fn: Callable[..., Dict[str, Any]], *args: Any, timeout: Optional[float] = None
) -> Dict[str, Any]:
    """
    Execute a function with timeout protection using thread pool.
    
    Prevents agent calls from hanging if LLM APIs are slow or unresponsive.
    Uses ThreadPoolExecutor with explicit timeout handling and cleanup.
    
    Args:
        fn: Callable to execute (typically an agent function)
        *args: Arguments to pass to the function
        
    Returns:
        Function result as dictionary
        
    Raises:
        TimeoutError: If function exceeds AGENT_TIMEOUT_SECONDS
        Exception: Any exception raised by the function
        
    Note:
        The executor is immediately shut down without blocking
        to prevent resource leaks on timeout scenarios.
    """
    executor = ThreadPoolExecutor(max_workers=1)
    # Run in a copy of the caller's context so LLM telemetry and llm_off() reach the worker thread.
    future = executor.submit(llm_telemetry.run_in_context(fn, *args))
    try:
        return future.result(timeout=AGENT_TIMEOUT_SECONDS if timeout is None else timeout)
    except TimeoutError:
        future.cancel()
        raise
    finally:
        # Do not block on shutdown if a worker is still executing after timeout.
        executor.shutdown(wait=False, cancel_futures=True)


def _safe_agent_call(
    *,
    agent_name: str,
    fn: Callable[..., Dict[str, Any]],
    required_keys: List[str],
    args: Tuple[Any, ...],
) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """
    Safely call an agent with timeout, error handling, and validation.
    
    Catches all exceptions (timeout, parsing, network) and returns graceful
    error tuples instead of raising. Validates that returned output contains
    all required keys before returning success.
    
    Args:
        agent_name: Name of the agent (for error reporting)
        fn: Agent function to call
        required_keys: List of keys that must exist in output dict
        args: Arguments to pass to the agent function
        
    Returns:
        Tuple of (output_dict or None, error_string or None)
        - On success: (output_dict, None)
        - On failure: (None, error_code_string)
        
    Error codes:
        - "agent_timeout:{name}" — Agent exceeded time limit
        - "agent_fail:{name}" — Agent raised an exception
        - "llm_parse_fail:{name}" — Output wasn't a dict or missing keys
        
    Example:
        >>> output, err = _safe_agent_call(
        ...     agent_name="customer",
        ...     fn=customer_agent,
        ...     required_keys=["demand", "sentiment"],
        ...     args=(state, config)
        ... )
        >>> if err:
        ...     print(f"Agent failed: {err}")
        ... else:
        ...     print(f"Demand: {output['demand']}")
    """
    try:
        output = _run_with_timeout(fn, *args)
    except TimeoutError:
        return None, f"agent_timeout:{agent_name}"
    except Exception:
        return None, f"agent_fail:{agent_name}"

    if not isinstance(output, dict):
        return None, f"llm_parse_fail:{agent_name}"

    for key in required_keys:
        if key not in output:
            return None, f"llm_parse_fail:{agent_name}"

    return output, None


def _set_competition_baseline(state: Dict[str, Any]) -> None:
    """Start competition from the scenario once market values are known."""
    state["competition_baseline"] = baseline_competition(state)
    state["competition"] = state["competition_baseline"]


def initialize_state(config: Dict[str, Any]) -> Dict[str, Any]:
    """
    Initialize simulation state from config.
    
    Creates the initial state dictionary with all metrics at default values
    (demand/competition/confidence at 0.5, risk at 0.3). These represent
    neutral market conditions before any agent reasoning.
    
    Args:
        config: Normalized configuration dict with product, audience, market info
        
    Returns:
        Initial state dict with all metrics and empty history lists
        
    State Structure:
        - Metrics: demand, competition, confidence, risk (0-1 scale)
        - Market factors: price_index, market_volatility, supply_disruption, etc.
        - History: Lists of decisions from each agent per step
        
    Example:
        >>> state = initialize_state(config)
        >>> assert state['demand'] == 0.5
        >>> assert len(state['customer_history']) == 0
    """
    return {
        "raw_price": config["product"]["raw_price"],
        "price_index": config["product"]["price_index"],
        "demand": 0.5,
        "competition": 0.35,
        "confidence": 0.5,
        "risk": 0.3,
        "market_pressure": 0.0,
        "fuel_price_index": 0.0,
        "supply_disruption": 0.0,
        "demand_shift": 0.0,
        "market_volatility": 0.0,
        "price_sensitivity": config["audience"]["price_sensitivity"],
        "consumer_stress": 0.0,
        "regulatory_risk": 0.0,
        "tech_maturity": 0.0,
        "sentiment_hype": 0.0,
        "feature_score": config["product"]["feature_score"],
        "step": 0,
        "customer_history": [],
        "competitor_history": [],
        "investor_history": [],
    }


def run_simulation(config: Dict[str, Any], num_steps: int = 5) -> Dict[str, Any]:
    """Run the simulation and attach LLM telemetry (calls, tokens, latency) to diagnostics."""
    token = llm_telemetry.start_run()
    try:
        result = _run_simulation(config, num_steps)
    finally:
        calls = llm_telemetry.end_run(token)
    result["diagnostics"]["llm"] = llm_telemetry.summarize(calls)
    result["diagnostics"]["llm_calls"] = calls
    return result


def _run_simulation(config: Dict[str, Any], num_steps: int = 5) -> Dict[str, Any]:
    """
    Execute the complete multi-agent simulation.
    
    Orchestrates market analysis, then runs a loop of customer/competitor/investor
    agent reasoning steps. Implements:
    - Sequential agent execution in each step (each agent reads the previous agent's update)
    - Graceful fallback for failed agents
    - Convergence detection (early stop when demand stabilizes)
    - Comprehensive logging and error tracking
    
    Execution Flow:
    1. Run market analysis agent (sets initial market conditions)
    2. For each step:
       a. Customer agent updates demand
       b. Competitor agent updates competition & price
       c. Investor agent updates confidence & risk
       d. Check if demand has converged (stop early if stable)
    3. Return history, logs, and diagnostics
    
    Args:
        config: Normalized configuration dict with product/market/audience info
        num_steps: Number of simulation steps to run (default 5, max 120)
        
    Returns:
        Dict with keys:
        - history: List of state snapshots after each step
        - agent_logs: List of agent execution details per step
        - market_context: Market analysis results and metadata
        - final_state: State at end of simulation
        - warnings: List of error/warning codes that occurred
        - diagnostics: Detailed execution mode and error tracking info
        
    Error Handling:
        - Agent timeout: Returns safe default values, logs warning
        - Agent parsing error: Uses previous step's values, logs warning
        - Market analysis fail: Uses deterministic defaults, continues simulation
        - Loop exception: Returns partial history with warning
        
    Early Convergence:
        If demand delta < CONVERGENCE_DELTA_THRESHOLD for CONVERGENCE_STREAK_REQUIRED
        consecutive steps, simulation stops early and warning is added.
        
    Example:
        >>> result = run_simulation(config, num_steps=5)
        >>> print(f"Simulated {len(result['history'])} steps")
        >>> print(f"Final demand: {result['final_state']['demand']:.2f}")
        >>> if 'convergence_early_stop' in ' '.join(result['warnings']):
        ...     print("Early stop due to convergence")
    """
    state = initialize_state(config)
    history: List[Dict[str, Any]] = []
    agent_logs: List[Dict[str, Any]] = []
    step_diagnostics: List[Dict[str, Any]] = []
    warnings: List[str] = []
    error_counter = 0
    convergence_triggered = False
    convergence_step: Optional[int] = None
    demand_stability_streak = 0
    previous_demand = float(state["demand"])

    try:
        market = _run_with_timeout(market_analysis_agent, config, timeout=MARKET_TIMEOUT_SECONDS)
        if not isinstance(market, dict):
            raise ValueError("invalid_market_output")
    except TimeoutError:
        market = scenario_market_defaults(config, reason="timeout")
        warnings.append("market_agent_timeout_scenario_defaults_used")
    except Exception as exc:
        market = scenario_market_defaults(config, reason=type(exc).__name__)
        warnings.append("market_agent_fail_scenario_defaults_used")

    state.update(
        {
            k: v
            for k, v in market.items()
            if k
            not in [
                "summary",
                "key_events",
                "sources_used",
            ]
        }
    )
    _set_competition_baseline(state)

    try:
        for step in range(1, num_steps + 1):
            state["step"] = step

            c_out, c_err = _safe_agent_call(
                agent_name="customer",
                fn=customer_agent,
                required_keys=["demand", "sentiment", "reasoning"],
                args=(state, config),
            )
            if c_err:
                warnings.append(c_err)
                error_counter += 1
                c_out = {
                    "demand": state["demand"],
                    "sentiment": "neutral",
                    "price_verdict": "fair",
                    "reasoning": "Customer update skipped due to agent failure; previous state preserved.",
                }

            state["demand"] = float(c_out["demand"])
            state["customer_history"].append(
                {
                    "step": step,
                    "demand": state["demand"],
                    "sentiment": c_out.get("sentiment", "neutral"),
                    "reasoning": c_out.get("reasoning", ""),
                }
            )

            comp_out, comp_err = _safe_agent_call(
                agent_name="competitor",
                fn=competitor_agent,
                required_keys=["strategy", "competition", "raw_price", "price_index", "competitor_action"],
                args=(state, config, step),
            )
            if comp_err:
                warnings.append(comp_err)
                error_counter += 1
                comp_out = {
                    "strategy": "monitoring",
                    "competition": state["competition"],
                    "raw_price": state["raw_price"],
                    "price_index": state["price_index"],
                    "competitor_action": "none",
                    "competitor_reasoning": "Competitor update skipped due to agent failure; previous state preserved.",
                }

            state["competition"] = float(comp_out["competition"])
            state["raw_price"] = float(comp_out["raw_price"])
            state["price_index"] = float(comp_out["price_index"])
            state["competitor_history"].append(
                {
                    "step": step,
                    "strategy": comp_out.get("strategy", "monitoring"),
                    "action": comp_out.get("competitor_action", "none"),
                    "competition": state["competition"],
                    "price": state["raw_price"],
                    "reasoning": comp_out.get("competitor_reasoning", ""),
                }
            )

            inv_out, inv_err = _safe_agent_call(
                agent_name="investor",
                fn=investor_agent,
                required_keys=["confidence", "risk", "verdict", "risk_flags", "reasoning"],
                args=(state, step),
            )
            if inv_err:
                warnings.append(inv_err)
                error_counter += 1
                inv_out = {
                    "confidence": state["confidence"],
                    "risk": state["risk"],
                    "verdict": "hold",
                    "risk_flags": ["Investor update skipped due to agent failure"],
                    "reasoning": "Investor update skipped due to agent failure; previous state preserved.",
                }

            state["confidence"] = float(inv_out["confidence"])
            state["risk"] = float(inv_out["risk"])
            state["investor_history"].append(
                {
                    "step": step,
                    "confidence": state["confidence"],
                    "risk": state["risk"],
                    "verdict": inv_out.get("verdict", "hold"),
                    "risk_flags": inv_out.get("risk_flags", []),
                    "reasoning": inv_out.get("reasoning", ""),
                }
            )

            demand_delta = abs(float(state["demand"]) - previous_demand)
            if demand_delta < CONVERGENCE_DELTA_THRESHOLD:
                demand_stability_streak += 1
            else:
                demand_stability_streak = 0
            previous_demand = float(state["demand"])

            history.append(deepcopy(state))
            agent_logs.append(
                {
                    "step": step,
                    "customer": {
                        "reasoning": c_out.get("reasoning", ""),
                        "sentiment": c_out.get("sentiment", "neutral"),
                        "execution_mode": c_out.get("execution_mode", "deterministic"),
                        "error": c_err,
                    },
                    "competitor": {
                        "strategy": comp_out.get("strategy", "monitoring"),
                        "action": comp_out.get("competitor_action", "none"),
                        "execution_mode": comp_out.get("execution_mode", "deterministic"),
                        "error": comp_err,
                    },
                    "investor": {
                        "verdict": inv_out.get("verdict", "hold"),
                        "risk_flag": len(inv_out.get("risk_flags", [])) > 0,
                        "execution_mode": inv_out.get("execution_mode", "deterministic"),
                        "error": inv_err,
                    },
                }
            )

            step_diagnostics.append(
                {
                    "step": step,
                    "customer": {
                        "execution_mode": c_out.get("execution_mode", "deterministic"),
                        "fallback_reason": c_err,
                    },
                    "competitor": {
                        "execution_mode": comp_out.get("execution_mode", "deterministic"),
                        "fallback_reason": comp_err,
                    },
                    "investor": {
                        "execution_mode": inv_out.get("execution_mode", "deterministic"),
                        "fallback_reason": inv_err,
                    },
                    "demand_delta": round(demand_delta, 6),
                    "demand_stability_streak": demand_stability_streak,
                }
            )

            if demand_stability_streak >= CONVERGENCE_STREAK_REQUIRED:
                convergence_triggered = True
                convergence_step = step
                warnings.append(f"convergence_early_stop:step_{step}")
                break

    except Exception:
        warnings.append("loop_exception:partial_history_returned")

    if error_counter:
        warnings.append(f"agent_error_count:{error_counter}")

    return {
        "history": history,
        "agent_logs": agent_logs,
        "market_context": {
            "summary": market.get("summary", "Market summary unavailable."),
            "key_events": market.get("key_events", []),
            "sources_used": market.get("sources_used", []),
            "execution_mode": market.get("execution_mode", "unknown"),
        },
        "final_state": state,
        "warnings": warnings,
        "diagnostics": {
            "market_execution_mode": market.get("execution_mode", "unknown"),
            "agent_error_count": error_counter,
            "convergence_triggered": convergence_triggered,
            "convergence_step": convergence_step,
            "step_agent_modes": step_diagnostics,
        },
    }


def run_simulation_with_fixed_market(
    config: Dict[str, Any],
    market_context_values: Dict[str, Any],
    num_steps: int,
) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    """
    Run simulation with fixed market conditions (for recommendation engine).
    
    Similar to run_simulation but uses predetermined market values instead of
    querying the market analysis agent. Used by the recommendation engine to
    test multiple pricing/positioning variations against the same market.
    
    This enables fair comparison: each variation is evaluated under identical
    market conditions, isolating the effect of the pricing/positioning change.
    
    Args:
        config: Normalized configuration dict with product/market/audience info
        market_context_values: Pre-determined market metrics to use for all steps
                             (typically from a prior market analysis)
        num_steps: Number of simulation steps to run
        
    Returns:
        Tuple of (final_state, history)
        - final_state: State after all steps
        - history: List of state snapshots after each step
        
    Differences from run_simulation:
        - No market agent call (uses provided values)
        - No convergence detection (runs all steps)
        - Minimal error handling (returns None silently on agent failures)
        - No diagnostics/warnings (simplified for recommendation use)
        
    Use Case:
        Recommendation engine generates 3 variations (different prices/positions),
        runs each through this function with same market conditions, compares results.
        
    Example:
        >>> # Get market context from prior simulation
        >>> market_ctx = result['market_context']
        >>> # Test new pricing variation
        >>> new_config = modify_price(config, new_price=4000)
        >>> final_state, hist = run_simulation_with_fixed_market(
        ...     new_config,
        ...     market_ctx,
        ...     num_steps=5
        ... )
        >>> print(f"New pricing demand: {final_state['demand']:.2f}")
    """
    state = initialize_state(config)
    history: List[Dict[str, Any]] = []
    state.update(market_context_values)
    _set_competition_baseline(state)

    for step in range(1, num_steps + 1):
        state["step"] = step

        c_out, _ = _safe_agent_call(
            agent_name="customer",
            fn=customer_agent,
            required_keys=["demand", "sentiment", "reasoning"],
            args=(state, config),
        )
        if c_out:
            state["demand"] = float(c_out["demand"])

        comp_out, _ = _safe_agent_call(
            agent_name="competitor",
            fn=competitor_agent,
            required_keys=["strategy", "competition", "raw_price", "price_index", "competitor_action"],
            args=(state, config, step),
        )
        if comp_out:
            state["competition"] = float(comp_out["competition"])
            state["raw_price"] = float(comp_out["raw_price"])
            state["price_index"] = float(comp_out["price_index"])

        inv_out, _ = _safe_agent_call(
            agent_name="investor",
            fn=investor_agent,
            required_keys=["confidence", "risk", "verdict", "risk_flags", "reasoning"],
            args=(state, step),
        )
        if inv_out:
            state["confidence"] = float(inv_out["confidence"])
            state["risk"] = float(inv_out["risk"])

        history.append(deepcopy(state))

    return state, history
