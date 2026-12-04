"""Unit tests for the 0-100 viability score in app/evaluation.py."""

import unittest

from app.evaluation import SCORE_WEIGHTS, compute_success_score, evaluate


def _state(demand, confidence, competition, risk, volatility):
    return {
        "demand": demand,
        "confidence": confidence,
        "competition": competition,
        "risk": risk,
        "market_volatility": volatility,
    }


class ScoreRangeTests(unittest.TestCase):
    def test_weights_sum_to_one(self):
        self.assertAlmostEqual(sum(SCORE_WEIGHTS.values()), 1.0)

    def test_best_state_scores_100(self):
        self.assertEqual(compute_success_score(1, 1, 0, 0, 0), 100)

    def test_worst_state_scores_0(self):
        self.assertEqual(compute_success_score(0, 0, 1, 1, 1), 0)

    def test_inputs_outside_unit_range_are_clamped(self):
        self.assertEqual(compute_success_score(5, 5, -3, -3, -3), 100)
        self.assertEqual(compute_success_score(-1, -1, 4, 4, 4), 0)


class StatusBandTests(unittest.TestCase):
    """Every status band must be reachable (the old formula capped at 70)."""

    def _status(self, *args):
        return evaluate(_state(*args), [])["status"]

    def test_high_potential_reachable(self):
        self.assertEqual(self._status(0.95, 0.9, 0.15, 0.15, 0.2), "HIGH_POTENTIAL")

    def test_moderate_potential_reachable(self):
        self.assertEqual(self._status(0.75, 0.6, 0.4, 0.35, 0.4), "MODERATE_POTENTIAL")

    def test_risky_reachable(self):
        self.assertEqual(self._status(0.5, 0.45, 0.55, 0.5, 0.5), "RISKY")

    def test_not_recommended_reachable(self):
        self.assertEqual(self._status(0.2, 0.2, 0.8, 0.7, 0.7), "NOT_RECOMMENDED")


class MonotonicityTests(unittest.TestCase):
    """Better inputs must never lower the score; worse inputs must never raise it."""

    BASE = dict(demand=0.5, confidence=0.5, competition=0.5, risk=0.5, market_volatility=0.5)
    STEPS = [i / 10 for i in range(11)]

    def _scores(self, key):
        out = []
        for v in self.STEPS:
            args = dict(self.BASE, **{key: v})
            out.append(compute_success_score(**args))
        return out

    def test_positive_signals_never_lower_score(self):
        for key in ("demand", "confidence"):
            s = self._scores(key)
            self.assertEqual(s, sorted(s), key)
            self.assertLess(s[0], s[-1], key)

    def test_negative_signals_never_raise_score(self):
        for key in ("competition", "risk", "market_volatility"):
            s = self._scores(key)
            self.assertEqual(s, sorted(s, reverse=True), key)
            self.assertGreater(s[0], s[-1], key)


if __name__ == "__main__":
    unittest.main()
