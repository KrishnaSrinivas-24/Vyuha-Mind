"""Unit tests for the fixes the eval harness drove: PRD heuristics and scenario classification."""

import unittest

from app.input_handler import _classify_scenario
from app.prd_extractor import heuristic_parse_prd_text


class ScenarioClassifierTests(unittest.TestCase):
    def test_negated_shock_is_not_a_crisis(self):
        self.assertEqual(_classify_scenario("Stable demand; no major supply or price shocks expected.")[0], "stable_market")

    def test_named_lpg_crisis_wins_over_generic_energy(self):
        self.assertEqual(_classify_scenario("An LPG crisis after the Strait of Hormuz disruption cut supply")[0], "lpg_crisis_2026")

    def test_growing_market_is_growth(self):
        self.assertEqual(_classify_scenario("Spending is growing strongly as the economy expands")[0], "economic_growth")


class HeuristicExtractorTests(unittest.TestCase):
    def test_dollar_and_euro_prices(self):
        self.assertEqual(heuristic_parse_prd_text("Name: A\nList price is $499 per month.")["price"], 499.0)
        self.assertEqual(heuristic_parse_prd_text("Name: B\nWe launch at €1,299.")["price"], 1299.0)

    def test_income_figures_are_not_the_price(self):
        text = "Name: C\nTarget: households earning ₹40K-80K monthly income\nPrice: ₹2,499"
        self.assertEqual(heuristic_parse_prd_text(text)["price"], 2499.0)

    def test_name_from_heading_section_and_title(self):
        self.assertEqual(heuristic_parse_prd_text("# PRD\n\n## Product Name\nAI Oven\n")["product_name"], "AI Oven")
        self.assertEqual(heuristic_parse_prd_text("Snackr — healthy vending\n\nSome text")["product_name"], "Snackr")

    def test_region_from_currency_and_mentions(self):
        self.assertEqual(heuristic_parse_prd_text("Name: D\nSold in the United States at $89.")["region"], "US")
        self.assertEqual(heuristic_parse_prd_text("Name: E\nFor European cities. €790")["region"], "EU")


if __name__ == "__main__":
    unittest.main()
