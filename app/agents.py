"""
Autonomous AI Agents Module

Four specialized AI agents that model different market participants:

1. **Market Analysis Agent** — Analyzes geopolitical events and market trends
   - Input: Market scenario, product, region, pricing strategy
   - Output: Market metrics (volatility, demand shift, supply disruption, etc.)
   - Execution: Free sources (News/Reddit RSS, Wikipedia) → Grok → Gemini or a local model → Scenario defaults

2. **Customer Agent** — Models customer behavior and purchasing decisions
   - Input: Current state, product features, price, market conditions
   - Output: Demand signal, sentiment, price verdict, reasoning
   - Execution: Deterministic formula + optional LLM adjustment (Gemini or Ollama)

3. **Competitor Agent** — Models competitive response and market positioning
   - Input: Market threat level, product demand, current strategy
   - Output: Competitive action, price adjustment, strategy, reasoning
   - Execution: Deterministic threat model + optional LLM adjustment (Gemini or Ollama)

4. **Investor Agent** — Evaluates investment viability and risk
   - Input: Growth signals, risk factors, market conditions
   - Output: Confidence score, risk level, investment verdict, warnings
   - Execution: Deterministic scoring + optional LLM adjustment (Gemini or Ollama)

Fallback Strategy:
- All agents have deterministic baseline logic
- Optional, bounded LLM adjustment (Gemini via google-genai, or a local Ollama model)
- Agent failure doesn't halt simulation (fallback values returned)
- Transparent execution mode tracking (deterministic vs. llm)
"""

from __future__ import annotations

from copy import deepcopy
from typing import Any, Dict

from app.llm_runtime import JsonAgentRunner
from app.free_market_intel import fetch_free_market_intel
from app.grok_market import get_grok_market_analysis
from app.utils import SCENARIO_DEFAULTS, clamp


_llm_runner = JsonAgentRunner()


def _apply_market_context_adjustments(
    values: Dict[str, float],
    *,
    scenario_tag: str,
    product: str,
    region: str,
    strategy: str,
) -> Dict[str, float]:
    """
    Apply scenario and regional adjustments to market metrics.
    
    Tweaks the base market values based on:
    - Scenario (e.g., geopolitical_crisis, energy_crisis)
    - Region (IN, US, EU patterns)
    - Product type (electric cooker, etc.)
    - Pricing strategy (penetration, premium, value-based)
    
    Args:
        values: Base market metric dict (with demand_shift, volatility, etc.)
        scenario_tag: Scenario identifier (e.g., "lpg_crisis", "stable_market")
        product: Product name (lowercase)
        region: Region code (IN, US, EU, etc.)
        strategy: Pricing strategy (penetration, premium, value_based)
        
    Returns:
        Adjusted market metrics (all clamped to [0,1])
        
    Adjustments Applied:
        - Energy crisis + electric cooker: +15% demand shift
        - India (IN): +10% price sensitivity, +5% consumer stress
        - US: -5% price sensitivity
        - EU: +5% market volatility
        - Geopolitical crisis: +20% market volatility
        - Penetration strategy: +20% price sensitivity
        - Premium strategy: -30% price sensitivity
    """
    adjusted = deepcopy(values)

    if product == "electric cooker" and scenario_tag == "energy_crisis":
        adjusted["demand_shift"] = clamp(adjusted["demand_shift"] + 0.15)
    if region == "IN":
        adjusted["price_sensitivity"] = clamp(adjusted["price_sensitivity"] + 0.1)
        adjusted["consumer_stress"] = clamp(adjusted["consumer_stress"] + 0.05)
    if region == "US":
        adjusted["price_sensitivity"] = clamp(adjusted["price_sensitivity"] - 0.05)
    if region == "EU":
        adjusted["market_volatility"] = clamp(adjusted["market_volatility"] + 0.05)
    if scenario_tag == "geopolitical_crisis":
        adjusted["market_volatility"] = clamp(adjusted["market_volatility"] + 0.2)

    if strategy == "penetration":
        adjusted["price_sensitivity"] = clamp(adjusted["price_sensitivity"] * 1.2)
    elif strategy == "premium":
        adjusted["price_sensitivity"] = clamp(adjusted["price_sensitivity"] * 0.7)

    return adjusted


def _scenario_values(config: Dict[str, Any]) -> Dict[str, float]:
    scenario_tag = config["market"]["scenario_tag"]
    values = deepcopy(SCENARIO_DEFAULTS.get(scenario_tag, SCENARIO_DEFAULTS["stable_market"]))
    return _apply_market_context_adjustments(
        values,
        scenario_tag=scenario_tag,
        product=config["product"]["name"],
        region=config["market"]["region"],
        strategy=config["product"].get("pricing_strategy", ""),
    )


def scenario_market_defaults(config: Dict[str, Any], reason: str = "") -> Dict[str, Any]:
    """Deterministic market context for the scenario: the last-resort fallback tier."""
    scenario_tag = config["market"]["scenario_tag"]
    region = config["market"]["region"]
    events = [
        "Energy and supply conditions reflected via deterministic defaults",
        "Regional sensitivity adjustments applied",
        "Pricing strategy modifiers applied",
    ]
    if reason:
        events.insert(0, f"Live market analysis unavailable ({reason}); scenario defaults used")
    return {
        **_scenario_values(config),
        "summary": f"Scenario '{scenario_tag}' is active for region {region}.",
        "key_events": events,
        "sources_used": ["deterministic_defaults"],
        "execution_mode": "deterministic_defaults",
    }


def baseline_competition(state: Dict[str, Any]) -> float:
    """Starting competition for the scenario: crowded, high-pressure markets start higher.

    Stable market ~0.32, economic boom ~0.29, LPG crisis ~0.47.
    """
    return round(clamp(0.2 + 0.3 * float(state.get("market_pressure", 0.4))), 4)


# Competition change per step for each strategy, before step and supply adjustments.
# "ignore" is negative: when a product poses little threat, rivals shift attention elsewhere.
COMPETITION_DELTAS = {"aggressive": 0.10, "reactive": 0.06, "monitoring": 0.02, "ignore": -0.03}
# Pull toward the scenario baseline each step, so competition settles instead of only rising.
COMPETITION_REVERSION = 0.15


def market_analysis_agent(config: Dict[str, Any]) -> Dict[str, Any]:
    """
    Analyze market conditions and generate market metrics.
    
    Cascading fallback strategy ensures market analysis always succeeds:
    1. Free market intel (Google News RSS, Reddit RSS, Wikipedia, pytrends)
    2. Grok (xAI API), if GROK_API_KEY is set
    3. The LLM (Gemini or Ollama), if ENABLE_LLM_AGENTS=true
    4. Scenario defaults as the final fallback
    
    This ensures simulation never fails due to API unavailability while
    preferring live data when available.
    
    Args:
        config: Normalized config with market scenario, product, region, strategy
        
    Returns:
        Dict with keys:
        - Market metrics: fuel_price_index, supply_disruption, demand_shift,
                         market_volatility, price_sensitivity, market_pressure,
                         consumer_stress, etc. (all in [0,1] range)
        - Reasoning: summary (str), key_events (list), sources_used (list)
        - Metadata: execution_mode (grok/free_market_intel/llm/deterministic_defaults)
        
    Execution Modes:
        - "grok": Live X/Twitter analysis via Grok API
        - "free_market_intel": RSS, Reddit, Wikipedia aggregation
        - "llm": LLM-generated analysis (Gemini or Ollama)
        - "deterministic_defaults": Hard-coded scenario defaults
        
    Example:
        >>> market = market_analysis_agent(config)
        >>> print(f"Market volatility: {market['market_volatility']:.2f}")
        >>> print(f"Source: {market['execution_mode']}")
        >>> print(f"Key events: {', '.join(market['key_events'][:2])}")
    """
    scenario_tag = config["market"]["scenario_tag"]
    product = config["product"]["name"]
    region = config["market"]["region"]
    strategy = config["product"].get("pricing_strategy", "")
    defaults = _scenario_values(config)

    free_output = fetch_free_market_intel(config)
    if free_output:
        for key in [
            "fuel_price_index",
            "supply_disruption",
            "demand_shift",
            "market_volatility",
            "price_sensitivity",
            "market_pressure",
            "consumer_stress",
            "regulatory_risk",
            "tech_maturity",
            "sentiment_hype",
        ]:
            defaults[key] = clamp(float(free_output[key]))
        defaults = _apply_market_context_adjustments(
            defaults,
            scenario_tag=scenario_tag,
            product=product,
            region=region,
            strategy=strategy,
        )
        return {
            **defaults,
            "summary": free_output.get("summary", "Live market snapshot unavailable."),
            "key_events": free_output.get("key_events", []),
            "sources_used": free_output.get("sources_used", []),
            "execution_mode": "free_market_intel",
        }

    grok_output = get_grok_market_analysis(config)
    if grok_output:
        for key in [
            "fuel_price_index",
            "supply_disruption",
            "demand_shift",
            "market_volatility",
            "price_sensitivity",
            "market_pressure",
            "consumer_stress",
            "regulatory_risk",
            "tech_maturity",
            "sentiment_hype",
        ]:
            defaults[key] = clamp(float(grok_output[key]))
        defaults = _apply_market_context_adjustments(
            defaults,
            scenario_tag=scenario_tag,
            product=product,
            region=region,
            strategy=strategy,
        )
        return {
            **defaults,
            "summary": grok_output.get("summary", "Grok market summary unavailable."),
            "key_events": grok_output.get("key_events", []),
            "sources_used": ["grok"],
            "execution_mode": "grok",
        }

    llm_output = _llm_runner.run_json_agent(
        name="market_analysis_agent",
        instruction=(
            "You are a market analysis agent. Return strict JSON only with numeric"
            " fields in [0,1], plus summary and key_events."
        ),
        prompt=(
            f"Scenario: {config['market']['raw_scenario']}\n"
            f"Scenario Tag: {scenario_tag}\n"
            f"Product: {product}\n"
            f"Region: {region}\n"
            f"Pricing Strategy: {strategy}\n"
            "Provide realistic market variables for this context."
        ),
        output_schema={
            "type": "object",
            "properties": {
                "fuel_price_index": {"type": "number"},
                "supply_disruption": {"type": "number"},
                "demand_shift": {"type": "number"},
                "market_volatility": {"type": "number"},
                "price_sensitivity": {"type": "number"},
                "market_pressure": {"type": "number"},
                "consumer_stress": {"type": "number"},
                "summary": {"type": "string"},
                "key_events": {"type": "array", "items": {"type": "string"}},
            },
            "required": [
                "fuel_price_index",
                "supply_disruption",
                "demand_shift",
                "market_volatility",
                "price_sensitivity",
                "market_pressure",
                "consumer_stress",
                "summary",
                "key_events",
            ],
        },
    )

    if llm_output:
        for key in [
            "fuel_price_index",
            "supply_disruption",
            "demand_shift",
            "market_volatility",
            "price_sensitivity",
            "market_pressure",
            "consumer_stress",
            "regulatory_risk",
            "tech_maturity",
            "sentiment_hype",
        ]:
            if key in llm_output:
                defaults[key] = clamp(float(llm_output[key]))
        defaults = _apply_market_context_adjustments(
            defaults,
            scenario_tag=scenario_tag,
            product=product,
            region=region,
            strategy=strategy,
        )
        summary = str(llm_output.get("summary", "")).strip() or (
            f"Scenario '{scenario_tag}' is active for region {region}."
        )
        key_events = llm_output.get("key_events", [])
        if not isinstance(key_events, list):
            key_events = []
        return {
            **defaults,
            "summary": summary,
            "key_events": [str(x) for x in key_events][:5],
            "sources_used": ["llm"],
            "execution_mode": "llm",
        }

    return scenario_market_defaults(config)


def customer_agent(state: Dict[str, Any], config: Dict[str, Any]) -> Dict[str, Any]:
    """
    Model customer behavior and purchasing decisions.
    
    Combines deterministic behavioral model with optional LLM enhancement:
    - Deterministic: Formula-based demand calculation from market factors
    - LLM adjustment: the LLM proposes a bounded demand adjustment and reasoning
    
    Demand Factors:
    - Price pressure (negative): Higher prices reduce demand
    - Market boost (positive): Demand shifts from market events
    - Quality boost (positive): Better features increase demand
    - Competition drag (negative): More competitors reduce demand
    - Consumer stress (negative multiplier): Hard times reduce spending
    
    Args:
        state: Current simulation state (demand, price_index, features, etc.)
        config: Configuration with region, pricing strategy, audience data
        
    Returns:
        Dict with keys:
        - demand: Updated demand signal (0-1 scale)
        - sentiment: Customer mood ("very_positive", "positive", "neutral",
                     "negative", "very_negative")
        - price_verdict: Price perception ("too_expensive", "fair",
                        "good_value", "excellent_value")
        - reasoning: Explanation of customer reaction
        - execution_mode: "deterministic" or "llm" (if LLM enhanced)
        
    Example:
        >>> result = customer_agent(state, config)
        >>> print(f"New demand: {result['demand']:.2f}")
        >>> print(f"Sentiment: {result['sentiment']}")
        >>> print(f"Reasoning: {result['reasoning']}")
    """
    price_pressure = state["price_index"] * state["price_sensitivity"]
    market_boost = state["demand_shift"] * (1 - state["consumer_stress"] * 0.3)
    competition_drag = state["competition"] * 0.25
    quality_boost = state["feature_score"] * 0.2

    formula_demand = clamp(0.5 + market_boost + quality_boost - price_pressure - competition_drag)

    # deterministic baseline delta
    llm_delta = clamp((0.5 - price_pressure) * 0.2 + (market_boost - 0.3) * 0.2, -0.3, 0.3)

    llm_output = _llm_runner.run_json_agent(
        name="customer_agent",
        instruction=(
            "You are a customer behavior agent. Return strict JSON with demand_adjustment,"
            " sentiment, price_verdict, and reasoning."
        ),
        prompt=(
            f"Region: {config['market']['region']}\n"
            f"Price index: {state['price_index']:.3f}\n"
            f"Price sensitivity: {state['price_sensitivity']:.3f}\n"
            f"Demand shift: {state['demand_shift']:.3f}\n"
            f"Competition: {state['competition']:.3f}\n"
            f"Feature score: {state['feature_score']:.3f}\n"
            f"Consumer stress: {state['consumer_stress']:.3f}\n"
            "Return a realistic demand adjustment in range [-0.3,0.3]."
        ),
        output_schema={
            "type": "object",
            "properties": {
                "demand_adjustment": {"type": "number"},
                "sentiment": {"type": "string"},
                "price_verdict": {"type": "string"},
                "reasoning": {"type": "string"},
            },
            "required": ["demand_adjustment", "sentiment", "price_verdict", "reasoning"],
        },
    )
    if llm_output and "demand_adjustment" in llm_output:
        llm_delta = clamp(float(llm_output["demand_adjustment"]), -0.3, 0.3)

    blended = clamp(0.6 * formula_demand + 0.4 * clamp(formula_demand + llm_delta))

    sentiment = "neutral"
    if blended >= 0.8:
        sentiment = "very_positive"
    elif blended >= 0.65:
        sentiment = "positive"
    elif blended < 0.35:
        sentiment = "negative"

    price_verdict = "fair"
    if price_pressure > 0.55:
        price_verdict = "too_expensive"
    elif price_pressure < 0.25:
        price_verdict = "good_value"

    reasoning = (
        f"Customers in {config['market']['region']} show {sentiment} reaction "
        "based on current stress, value, and market shift."
    )
    execution_mode = "deterministic"
    if llm_output:
        execution_mode = "llm"
        sentiment = str(llm_output.get("sentiment", sentiment)).lower()
        if sentiment not in {"very_positive", "positive", "neutral", "negative", "very_negative"}:
            sentiment = "neutral"
        price_verdict = str(llm_output.get("price_verdict", price_verdict)).lower()
        if price_verdict not in {"too_expensive", "fair", "good_value", "excellent_value"}:
            price_verdict = "fair"
        reasoning = str(llm_output.get("reasoning", reasoning)).strip() or reasoning

    return {
        "demand": blended,
        "sentiment": sentiment,
        "price_verdict": price_verdict,
        "reasoning": reasoning,
        "execution_mode": execution_mode,
    }


def competitor_agent(state: Dict[str, Any], config: Dict[str, Any], step: int) -> Dict[str, Any]:
    """
    Model competitive response based on perceived threat level.
    
    Threat Assessment:
    - High threat (>75%): Aggressive response (price cuts 15%)
    - Medium-high threat (>50%): Reactive response (price cuts 8%)
    - Medium threat (>30%): Monitoring mode (marketing, minimal action)
    - Low threat (≤30%): Ignore mode (competition eases by 0.03)
    
    Adjustments to a rising delta:
    - Step 1: Competitors hesitant (60% of normal delta)
    - Step 3+: Aggressive/reactive competitors add 0.02
    - High supply disruption: Blunted response (75% of normal)
    Every step, competition is also pulled 15% of the way back toward the
    scenario's baseline (``state["competition_baseline"]``), so it can fall.
    
    Threat Calculation:
        threat = demand * 60% + market_volatility * 40%
    
    Args:
        state: Current simulation state (demand, competition, market_volatility)
        config: Configuration with product base price
        step: Current step number (1-N) for step-based adjustments
        
    Returns:
        Dict with keys:
        - strategy: Competitive strategy ("aggressive", "reactive",
                   "monitoring", "ignore")
        - competition: Updated competition level (0-1)
        - raw_price: New competitor price (in local currency)
        - price_index: New price as 0-1 index
        - competitor_action: Action taken ("price_cut", "feature_launch",
                            "marketing_push", "none")
        - competitor_reasoning: Explanation of competitive response
        - execution_mode: "deterministic" or "llm" (if LLM enhanced)
        
    Price Constraints:
        - Min price floor: 40% of product's base price (prevents irrational pricing)
        - Max price cut per step: 20%
    """
    threat = state["demand"] * 0.6 + state["market_volatility"] * 0.4

    if threat > 0.75:
        strategy, price_cut_pct, action = "aggressive", 0.15, "price_cut"
    elif threat > 0.50:
        strategy, price_cut_pct, action = "reactive", 0.08, "price_cut"
    elif threat > 0.30:
        strategy, price_cut_pct, action = "monitoring", 0.0, "marketing_push"
    else:
        strategy, price_cut_pct, action = "ignore", 0.0, "none"
    competition_delta = COMPETITION_DELTAS[strategy]

    if competition_delta > 0:
        if step == 1:
            competition_delta *= 0.6
        if step >= 3 and strategy in {"aggressive", "reactive"}:
            competition_delta += 0.02
        if state["supply_disruption"] > 0.6:
            competition_delta *= 0.75

    llm_output = _llm_runner.run_json_agent(
        name="competitor_agent",
        instruction=(
            "You are a competitor strategy agent. Return strict JSON for strategy,"
            " competition_delta, price_adjustment_pct, action, reasoning."
        ),
        prompt=(
            f"Step: {step}\nDemand: {state['demand']:.3f}\nThreat: {threat:.3f}\n"
            f"Market volatility: {state['market_volatility']:.3f}\n"
            f"Supply disruption: {state['supply_disruption']:.3f}\n"
            "Return realistic competitive response."
        ),
        output_schema={
            "type": "object",
            "properties": {
                "strategy": {"type": "string"},
                "competition_delta": {"type": "number"},
                "price_adjustment_pct": {"type": "number"},
                "action": {"type": "string"},
                "reasoning": {"type": "string"},
            },
            "required": [
                "strategy",
                "competition_delta",
                "price_adjustment_pct",
                "action",
                "reasoning",
            ],
        },
    )
    if llm_output:
        strategy = str(llm_output.get("strategy", strategy)).lower()
        if strategy not in {"aggressive", "reactive", "monitoring", "ignore"}:
            strategy = "reactive"
        competition_delta = clamp(float(llm_output.get("competition_delta", competition_delta)), -0.1, 0.35)
        price_cut_pct = clamp(float(llm_output.get("price_adjustment_pct", price_cut_pct)), 0.0, 0.2)
        action = str(llm_output.get("action", action)).lower()
        if action not in {"price_cut", "feature_launch", "marketing_push", "none"}:
            action = "none"

    baseline = float(state.get("competition_baseline", state["competition"]))
    competition_delta -= COMPETITION_REVERSION * (state["competition"] - baseline)
    new_competition = clamp(state["competition"] + competition_delta)

    original_price = state["raw_price"]
    new_price = original_price * (1 - price_cut_pct)
    floor_price = config["product"]["raw_price"] * 0.4
    new_price = max(new_price, floor_price)

    competitor_reasoning = f"Threat {threat:.2f} triggered {strategy} response."
    execution_mode = "deterministic"
    if llm_output:
        execution_mode = "llm"
        competitor_reasoning = str(llm_output.get("reasoning", competitor_reasoning)).strip() or competitor_reasoning

    return {
        "strategy": strategy,
        "competition": new_competition,
        "raw_price": round(new_price, 2),
        # Scale the current index by the price change, so the regional
        # currency normalisation and any penetration discount are preserved.
        "price_index": clamp(state["price_index"] * (new_price / original_price)) if original_price > 0 else state["price_index"],
        "competitor_action": action,
        "competitor_reasoning": competitor_reasoning,
        "execution_mode": execution_mode,
    }


def investor_agent(state: Dict[str, Any], step: int) -> Dict[str, Any]:
    """
    Evaluate investment viability based on growth, profit, and risk signals.
    
    Investment Scoring:
    - Growth signal: demand * 60% + (1 - competition) * 40%
    - Profit signal: 50% pricing power (price_index * 1.8, capped at 1) + 50% (1 - competition)
    - Risk score: competition * 35% + volatility * 35% + stress * 20%
    - Confidence: growth * 45% + profit * 30% + (1 - risk) * 25%
      (weights sum to 1, so confidence can span the full 0-1 range;
      the old formula topped out around 0.55)
    
    Investment Verdict:
    - Confidence > 70%: "buy" (strong opportunity)
    - Confidence > 50%: "hold" (monitor but don't commit)
    - Confidence ≤ 50%: "avoid" (too risky)
    
    Risk Flags:
    - Competition > 65%: "Competition escalating"
    - Risk > 60%: "Macro risk elevated"
    - Step ≥ 3 AND competition > 55%: "Window may narrow in late steps"
    
    Args:
        state: Current simulation state (demand, competition, market_volatility,
               consumer_stress, price_index)
        step: Current step number (for late-stage risk assessment)
        
    Returns:
        Dict with keys:
        - confidence: Investor confidence level (0-1)
        - risk: Risk assessment (0-1, higher = more risky)
        - verdict: Investment recommendation ("buy", "hold", "avoid")
        - risk_flags: List of risk factors identified
        - reasoning: Explanation of investment thesis
        - execution_mode: "deterministic" or "llm" (if LLM enhanced)
        
    Example:
        >>> result = investor_agent(state, step=2)
        >>> print(f"Verdict: {result['verdict']}")
        >>> if result['risk_flags']:
        ...     print(f"Warnings: {', '.join(result['risk_flags'])}")
    """
    growth_signal = state["demand"] * 0.6 + (1 - state["competition"]) * 0.4
    risk = state["competition"] * 0.35 + state["market_volatility"] * 0.35 + state["consumer_stress"] * 0.2
    profit_signal = clamp(0.5 * clamp(state["price_index"] * 1.8) + 0.5 * (1 - state["competition"]))

    confidence = clamp(0.45 * growth_signal + 0.30 * profit_signal + 0.25 * (1 - clamp(risk)))

    # deterministic baseline adjustments
    confidence = clamp(confidence + ((state["demand"] - 0.5) * 0.1))
    risk = clamp(risk + ((state["market_volatility"] - 0.5) * 0.05))

    llm_output = _llm_runner.run_json_agent(
        name="investor_agent",
        instruction=(
            "You are an investor evaluation agent. Return strict JSON with confidence_adjustment,"
            " risk_adjustment, verdict, risk_flags, reasoning."
        ),
        prompt=(
            f"Step: {step}\nDemand: {state['demand']:.3f}\nCompetition: {state['competition']:.3f}\n"
            f"Market volatility: {state['market_volatility']:.3f}\nConsumer stress: {state['consumer_stress']:.3f}\n"
            f"Current confidence: {confidence:.3f}\nCurrent risk: {risk:.3f}"
        ),
        output_schema={
            "type": "object",
            "properties": {
                "confidence_adjustment": {"type": "number"},
                "risk_adjustment": {"type": "number"},
                "verdict": {"type": "string"},
                "risk_flags": {"type": "array", "items": {"type": "string"}},
                "reasoning": {"type": "string"},
            },
            "required": [
                "confidence_adjustment",
                "risk_adjustment",
                "verdict",
                "risk_flags",
                "reasoning",
            ],
        },
    )
    if llm_output:
        confidence = clamp(confidence + clamp(float(llm_output.get("confidence_adjustment", 0.0)), -0.2, 0.2))
        risk = clamp(risk + clamp(float(llm_output.get("risk_adjustment", 0.0)), -0.1, 0.2))

    if confidence > 0.7:
        verdict = "buy"
    elif confidence > 0.5:
        verdict = "hold"
    else:
        verdict = "avoid"

    risk_flags = []
    if state["competition"] > 0.65:
        risk_flags.append("Competition escalating")
    if risk > 0.6:
        risk_flags.append("Macro risk elevated")
    if step >= 3 and state["competition"] > 0.55:
        risk_flags.append("Window may narrow in late steps")

    reasoning = "Investor view combines growth signal, risk load, and pricing quality."
    execution_mode = "deterministic"
    if llm_output:
        execution_mode = "llm"
        verdict = str(llm_output.get("verdict", verdict)).lower()
        if verdict not in {"strong_buy", "buy", "hold", "sell", "avoid"}:
            verdict = "hold"
        rf = llm_output.get("risk_flags", risk_flags)
        if isinstance(rf, list):
            risk_flags = [str(x) for x in rf][:5]
        reasoning = str(llm_output.get("reasoning", reasoning)).strip() or reasoning

    return {
        "confidence": confidence,
        "risk": risk,
        "verdict": verdict,
        "risk_flags": risk_flags,
        "reasoning": reasoning,
        "execution_mode": execution_mode,
    }
