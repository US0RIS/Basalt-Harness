import time
import unittest
from harness.adapters import GenResult
from harness.scheduler import InferenceGate


class SchedulerCosts(unittest.TestCase):
    def gate(self):
        return InferenceGate({"priority_age_s": 1, "background_priority_penalty": 2,
                              "short_job_wait_s": 1, "max_model_affinity_wait_s": 0}, "ollama")

    def test_duration_is_unavailable_until_both_rates_are_observed(self):
        g = self.gate()
        self.assertIsNone(g.estimate_duration("primary", "m", 100, 50))
        g.observe_duration("primary", "m", GenResult(prefill_tps=100))
        self.assertIsNone(g.estimate_duration("primary", "m", 100, 50))
        g.observe_duration("primary", "m", GenResult(decode_tps=50))
        self.assertEqual(g.estimate_duration("primary", "m", 100, 50), 2)
        g.observe_duration("primary", "m", GenResult(prefill_tps=200, decode_tps=100, finish_reason="cancelled"))
        self.assertEqual(g.estimate_duration("primary", "m", 100, 50), 2)
        self.assertIsNone(g.estimate_duration("primary", "other", 100, 50))

    def test_interactive_priority_and_aging(self):
        g = self.gate()
        now = time.monotonic()
        background, foreground = (2, 1), (0, 2)
        g.waiters = [background, foreground]
        g.meta = {background: {"since": now, "engine": "primary", "model": "m"},
                  foreground: {"since": now, "engine": "primary", "model": "m"}}
        self.assertEqual(g._next_ticket(), foreground)
        g.meta[background]["since"] -= 3
        self.assertEqual(g._next_ticket(), background)

    def test_short_job_reordering_is_bounded_and_model_specific(self):
        g = self.gate()
        now = time.monotonic()
        a, b = (0, 1), (0, 2)
        g.waiters = [a, b]
        g.meta = {a: {"since": now, "engine": "primary", "model": "m", "estimated_duration_s": 20},
                  b: {"since": now, "engine": "primary", "model": "m", "estimated_duration_s": 2}}
        self.assertEqual(g._next_ticket(), b)
        g.meta[b]["model"] = "other"
        self.assertEqual(g._next_ticket(), a)
        g.meta[b]["model"] = "m"
        g.meta[a]["since"] -= 2
        self.assertEqual(g._next_ticket(), a)

    def test_admission_records_background_and_cost(self):
        g = self.gate()
        g.observe_duration("primary", "m", GenResult(prefill_tps=100, decode_tps=50))
        with g.acquire(None, engine="primary", model="m", background=True,
                       prompt_tokens=100, output_tokens=50, est_tokens=150):
            inflight = g.to_dict()["in_flight"]
            self.assertTrue(inflight[0]["background"])
            self.assertEqual(inflight[0]["estimated_duration_s"], 2)
        self.assertEqual(g.active, 0)
