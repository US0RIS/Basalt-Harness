import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from harness import hardware
from harness.bench_context_agent import run_agent_context_bench


class PcieTests(unittest.TestCase):
    def test_nvidia_link_and_throughput(self):
        with patch.object(hardware, "_run", side_effect=["0, 4, 5, 8, 16\n1, N/A, 4, N/A, 16",
                "# gpu rxpci txpci\n# Idx MB/s MB/s\n 0 250 30\n 1 - -\n"]):
            r = hardware.pcie_telemetry()
        self.assertEqual(r["devices"][0]["width_current"], 8)
        self.assertEqual(r["devices"][0]["rx_mb_s"], 250)
        self.assertIsNone(r["devices"][1]["rx_mb_s"])
        self.assertTrue(r["activity_available"])

    def test_missing_counters_not_zero(self):
        with patch.object(hardware, "_run", return_value=None):
            r = hardware.pcie_telemetry()
        self.assertEqual(r["devices"], [])
        self.assertFalse(r["activity_available"])


class ContextAgentTests(unittest.TestCase):
    def test_fresh_agent_runs_and_actual_telemetry(self):
        class Store:
            n = 0
            def new_session(self, title):
                self.n += 1
                return str(self.n)
            def last_runs(self, task_id):
                return [{"prompt_tokens": 1234, "completion_tokens": 20, "purpose": "solve"}]
            def task_tool_calls(self, task_id):
                return [1]
        class H:
            cfg = SimpleNamespace(reserve_output=200)
            ctx = SimpleNamespace(num_ctx=2048)
            counter = SimpleNamespace(cpt=3.4, count=lambda x: (1200, False))
            store = Store()
            def probe(self):
                return SimpleNamespace(reachable=True, model_present=True, model="fixture")
            def ask(self, sid, prompt, **kw):
                self.last_kw = kw
                return SimpleNamespace(task_id="t"+sid, status="completed", mode=kw["mode"],
                                       answer="not an answer", verification_outcome="unverified")
        h = H()
        with tempfile.TemporaryDirectory() as d:
            rows = run_agent_context_bench(h,[1500,5000],[.1,.8],Path(d),kinds=["needle"],log=lambda *a: None)
            self.assertEqual(len(rows), 4)
            self.assertEqual(h.store.n, 2)
            self.assertEqual(rows[0]["max_observed_prompt_tokens"], 1234)
            self.assertEqual(rows[1]["generated_tokens"], 20)
            self.assertFalse(rows[0]["correct"])
            self.assertEqual(rows[2]["status"], "unsupported_capacity")
            self.assertEqual(h.last_kw["history"], [])
            self.assertTrue((Path(d)/"agent_context_trials.jsonl").exists())
