"""The LLM circuit breaker opens after repeated failures and closes again after a cooldown."""

import os
import unittest
from unittest.mock import patch

import app.adk_runtime as adk_runtime
from app import llm_telemetry
from evals.suites.faults import _StubRunner


class _FailingRunner(_StubRunner):
    behaviour = "raise"


@unittest.skipUnless(adk_runtime.ADK_AVAILABLE, "google-adk is not installed")
class CircuitBreakerTests(unittest.TestCase):
    def _runner(self):
        with patch.dict(os.environ, {"ENABLE_ADK_AGENTS": "true", "GOOGLE_API_KEY": "fake-key"}):
            return adk_runtime.AdkJsonAgentRunner()

    def _call(self, runner):
        return runner.run_json_agent(name="t", instruction="i", prompt="p", output_schema={"type": "object"})

    def test_breaker_opens_then_recovers_after_cooldown(self):
        runner = self._runner()
        clock = [1000.0]
        with patch.object(adk_runtime, "Runner", _FailingRunner), \
                patch.object(adk_runtime.time, "monotonic", lambda: clock[0]):
            token = llm_telemetry.start_run()
            for _ in range(adk_runtime.MAX_CONSECUTIVE_FAILURES):
                self.assertIsNone(self._call(runner))
            self.assertTrue(runner.breaker_open)
            self.assertIsNone(self._call(runner))  # skipped, not sent
            clock[0] += adk_runtime.BREAKER_COOLDOWN_SECONDS + 1
            self.assertFalse(runner.breaker_open)
            self.assertTrue(runner.enabled)  # never permanently disabled
            self._call(runner)  # trial call is sent again
            calls = llm_telemetry.end_run(token)
        outcomes = [c["outcome"] for c in calls]
        self.assertEqual(outcomes.count("skipped_breaker_open"), 1)
        self.assertEqual(len(outcomes), adk_runtime.MAX_CONSECUTIVE_FAILURES + 2)
        summary = llm_telemetry.summarize(calls)
        self.assertEqual(summary["calls"], adk_runtime.MAX_CONSECUTIVE_FAILURES + 1)
        self.assertEqual(summary["outcomes"]["skipped_breaker_open"], 1)


if __name__ == "__main__":
    unittest.main()
