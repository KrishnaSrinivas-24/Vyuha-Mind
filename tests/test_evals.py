"""Smoke test for the eval harness: small samples, deterministic invariants."""

import unittest

from evals.suites import consistency, faults, prd_extraction


class EvalHarnessTests(unittest.TestCase):
    def test_prd_suite_scores_every_labelled_prd(self):
        out = prd_extraction.run("deterministic")
        self.assertEqual(out["n_prds"], 20)
        self.assertEqual(out["extraction_modes"], {"heuristic": 20})
        self.assertGreater(out["field_accuracy"]["rate"], 0.0)

    def test_deterministic_runs_are_repeatable(self):
        out = consistency.run("deterministic", repeats=2, repeat_inputs=2)
        self.assertEqual(out["repeatability"]["identical_scores"]["rate"], 1.0)

    def test_every_injected_fault_is_survived(self):
        out = faults.run("deterministic", n_inputs=2)
        for name, case in out["cases"].items():
            with self.subTest(case=name):
                self.assertNotIn("skipped", case)
                self.assertEqual(case["completed"]["rate"], 1.0)
                self.assertEqual(case["failure_detected"]["rate"], 1.0)


if __name__ == "__main__":
    unittest.main()
