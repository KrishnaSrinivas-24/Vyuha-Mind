"""Tests for the stage 2 fixes: pricing, investor range, market budget, telemetry, cost caps."""

import time
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

import app.agents as agents
import app.free_market_intel as fmi
import app.orchestrator as orchestrator
from app import llm_telemetry
from app.input_handler import build_config
from app.main import app
from app.prd_extractor import extract_prd_fields
from app.utils import price_to_index


def _input(**overrides):
    base = {
        "product_name": "Electric Cooker",
        "product_description": "Induction cooker",
        "features": ["fast heating", "auto shutoff"],
        "price": 3000,
        "pricing_strategy": "Value-Based",
        "target_audience": "middle class",
        "market_scenario": "LPG shortage",
        "region": "India",
    }
    base.update(overrides)
    return base


class PricingTests(unittest.TestCase):
    def test_same_relative_price_gives_same_index_in_every_currency(self):
        self.assertAlmostEqual(price_to_index(5000, "IN"), 0.5)
        self.assertAlmostEqual(price_to_index(60, "US"), 0.5)
        self.assertAlmostEqual(price_to_index(55, "EU"), 0.5)

    def test_dollar_price_is_not_treated_as_rupees(self):
        us = build_config(_input(price=72, region="US"))
        india = build_config(_input(price=6000, region="India"))
        self.assertAlmostEqual(us["product"]["price_index"], india["product"]["price_index"])

    def test_competitor_price_cut_keeps_currency_scale(self):
        cfg = build_config(_input(price=60, region="US"))
        state = orchestrator.initialize_state(cfg)
        state.update(demand=0.9, market_volatility=0.9, supply_disruption=0.1)
        out = agents.competitor_agent(state, cfg, 2)
        expected = state["price_index"] * out["raw_price"] / state["raw_price"]
        self.assertAlmostEqual(out["price_index"], expected)


class ScenarioTaggingTests(unittest.TestCase):
    def test_recession_is_recognised(self):
        self.assertEqual(build_config(_input(market_scenario="recession"))["market"]["scenario_tag"], "recession")


class InvestorRangeTests(unittest.TestCase):
    def _state(self, demand, competition, volatility, stress, price_index):
        return {
            "demand": demand,
            "competition": competition,
            "market_volatility": volatility,
            "consumer_stress": stress,
            "price_index": price_index,
        }

    def test_strong_state_can_reach_buy(self):
        out = agents.investor_agent(self._state(0.9, 0.2, 0.2, 0.2, 0.5), 2)
        self.assertGreater(out["confidence"], 0.7)
        self.assertEqual(out["verdict"], "buy")

    def test_weak_state_is_avoid(self):
        out = agents.investor_agent(self._state(0.3, 0.7, 0.7, 0.6, 0.2), 2)
        self.assertLess(out["confidence"], 0.5)
        self.assertEqual(out["verdict"], "avoid")


class MarketBudgetTests(unittest.TestCase):
    def test_market_timeout_falls_back_to_scenario_defaults(self):
        def slow_market(config):
            time.sleep(1.0)
            return {}

        cfg = build_config(_input(market_scenario="LPG crisis energy shortage"))
        expected = agents.scenario_market_defaults(cfg)
        with patch.object(orchestrator, "market_analysis_agent", slow_market), patch.object(
            orchestrator, "MARKET_TIMEOUT_SECONDS", 0.2
        ):
            sim = orchestrator.run_simulation(cfg, num_steps=1)
        self.assertEqual(sim["market_context"]["execution_mode"], "deterministic_defaults")
        self.assertIn("market_agent_timeout_scenario_defaults_used", sim["warnings"])
        self.assertAlmostEqual(sim["history"][0]["supply_disruption"], expected["supply_disruption"])

    def test_free_sources_are_fetched_in_parallel(self):
        def slow(*_args, **_kwargs):
            time.sleep(0.5)
            return []

        def slow_signal(*_args, **_kwargs):
            time.sleep(0.5)
            return 0.5, False

        cfg = build_config(_input(market_scenario="geopolitical war"))
        decision = fmi._source_selector(cfg)
        with patch.object(fmi, "_fetch_google_news", slow), patch.object(fmi, "_fetch_reddit_rss", slow), patch.object(
            fmi, "_fetch_wikipedia_pageviews", slow_signal
        ), patch.object(fmi, "_fetch_pytrends_signal", slow_signal):
            start = time.perf_counter()
            fmi._gather_sources(decision, "q", cfg)
            elapsed = time.perf_counter() - start
        self.assertLess(elapsed, 1.2)  # four 0.5 s sources would take 2 s in sequence


class FakeRunner:
    """Stands in for the Gemini runner: records a call with fixed usage, returns no output."""

    def __init__(self):
        self.disabled_flags = []

    def run_json_agent(self, *, name, instruction, prompt, output_schema):
        self.disabled_flags.append(llm_telemetry.llm_disabled())
        if llm_telemetry.llm_disabled():
            return None
        llm_telemetry.record(
            provider="fake", model="fake-model", agent=name, latency_ms=10.0, outcome="ok",
            input_tokens=100, output_tokens=20,
        )
        return None


class TelemetryTests(unittest.TestCase):
    def test_every_llm_call_is_counted_in_diagnostics(self):
        fake = FakeRunner()
        cfg = build_config(_input())
        with patch.object(agents, "_adk_runner", fake):
            sim = orchestrator.run_simulation(cfg, num_steps=3)
        llm = sim["diagnostics"]["llm"]
        steps = len(sim["history"])
        self.assertEqual(llm["calls"], 1 + 3 * steps)  # market + 3 agents per step
        self.assertEqual(llm["input_tokens"], 100 * llm["calls"])
        self.assertEqual(llm["output_tokens"], 20 * llm["calls"])
        self.assertEqual(llm["outcomes"], {"ok": llm["calls"]})
        self.assertEqual(llm["latency_ms_p50"], 10.0)

    def test_summary_percentiles(self):
        calls = [{"latency_ms": v, "outcome": "ok", "model": "m", "input_tokens": None, "output_tokens": None}
                 for v in [10, 20, 30, 40, 100]]
        s = llm_telemetry.summarize(calls)
        self.assertEqual(s["latency_ms_p50"], 30)
        self.assertEqual(s["latency_ms_p95"], 100)
        self.assertEqual(s["calls_missing_usage"], 5)


class CostCapTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = TestClient(app)

    def test_monte_carlo_is_capped_and_makes_no_llm_calls(self):
        fake = FakeRunner()
        with patch.object(agents, "_adk_runner", fake):
            r = self.client.post(
                "/simulate/monte-carlo?num_runs=5000",
                json={"input": _input(), "num_steps": 120},
            )
        self.assertEqual(r.status_code, 200)
        self.assertLessEqual(r.json()["num_runs"], 200)
        # Only the single base run may call the LLM; every perturbed run must have it off.
        enabled_calls = fake.disabled_flags.count(False)
        self.assertLessEqual(enabled_calls, 1 + 3 * 20)
        self.assertGreater(fake.disabled_flags.count(True), 0)

    def test_rate_limit_returns_429(self):
        import app.main as main

        with patch.object(main, "RATE_LIMIT_PER_MINUTE", 2):
            main._request_log.clear()
            codes = [self.client.post("/simulate", json={"input": _input(), "num_steps": 1}).status_code for _ in range(3)]
            main._request_log.clear()
        self.assertEqual(codes, [200, 200, 429])


class PrdExtractorTests(unittest.TestCase):
    def test_without_a_key_the_heuristic_parser_is_used(self):
        with patch.dict("os.environ", {"GOOGLE_API_KEY": "", "GEMINI_API_KEY": ""}):
            out = extract_prd_fields("Product Name: SmartCook\nPrice: 4999\n- Timer\n- App control\nScenario: LPG crisis")
        self.assertEqual(out["extraction_mode"], "heuristic")
        self.assertEqual(out["product_name"], "SmartCook")
        self.assertEqual(out["price"], 4999.0)


class CompetitionDynamicsTests(unittest.TestCase):
    def _state(self, cfg, **kw):
        state = orchestrator.initialize_state(cfg)
        state.update(agents.scenario_market_defaults(cfg))
        orchestrator._set_competition_baseline(state)
        state.update(kw)
        return state

    def test_competition_starts_from_the_scenario(self):
        boom = self._state(build_config(_input(market_scenario="economic boom growth")))
        lpg = self._state(build_config(_input(market_scenario="LPG crisis energy shortage")))
        self.assertLess(boom["competition"], lpg["competition"])

    def test_competition_eases_when_threat_is_low(self):
        cfg = build_config(_input(market_scenario="economic boom growth"))
        state = self._state(cfg, demand=0.2, market_volatility=0.1)
        state["competition"] = state["competition_baseline"] + 0.2
        out = agents.competitor_agent(state, cfg, 4)
        self.assertEqual(out["strategy"], "ignore")
        self.assertLess(out["competition"], state["competition"])

    def test_strong_demand_still_raises_competition(self):
        cfg = build_config(_input(market_scenario="economic boom growth"))
        state = self._state(cfg, demand=0.95, market_volatility=0.6)
        out = agents.competitor_agent(state, cfg, 2)
        self.assertGreater(out["competition"], state["competition"])


if __name__ == "__main__":
    unittest.main()
