"""Production allocation paths: exact arithmetic, plans, evidence retries and configured roles."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from harness.config import Config
from harness.execution_plan import validate
from harness.orchestrator import Harness
from harness.verification import base as vb
from tests.fakes import ScriptedAdapter


PLAN = {"nodes": [
    {"id": "finish", "objective": "write the result", "depends_on": ["check"], "evidence": "answer addresses every constraint"},
    {"id": "check", "objective": "inspect the constraints", "depends_on": [], "evidence": "requirements enumerated"},
]}


class AdaptiveExecution(unittest.TestCase):
    def make(self, **kw):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cfg = Config(workspace=tmp.name + "/ws", data_dir=tmp.name + "/data", reviewer=False,
                     sandbox={"provider": "native"}, **kw.pop("config", {}))
        ad = ScriptedAdapter(cfg, **kw)
        h = Harness(cfg, adapter=ad)
        self.addCleanup(h.close)
        return h, ad

    def test_exact_arithmetic_works_without_model_or_probe(self):
        h, ad = self.make()
        with patch.object(ad, "probe", side_effect=AssertionError("model engine must not be needed")):
            out = h.ask(h.store.new_session(), "what is 17 x 23?")
        self.assertEqual(out.answer, "391")
        self.assertEqual(out.verification_status, vb.DETERMINISTIC)
        self.assertEqual(out.metrics["completion_tokens"], 0)
        self.assertEqual(ad.calls, [])
        self.assertEqual(h.store.task_tool_calls(out.task_id)[0]["tool"], "calculator")
        self.assertEqual(h.store.latest_checkpoint(out.task_id)["state"]["phase"], "done")

    def test_calculator_respects_policy_and_verification_ablation(self):
        h, ad = self.make(config={"policy": {"read": "deny"}})
        out = h.ask(h.store.new_session(), "17*23")
        self.assertEqual(out.status, "error")
        self.assertNotEqual(out.verification_status, vb.DETERMINISTIC)
        self.assertEqual(ad.calls, [])
        h2, ad2 = self.make()
        out = h2.ask(h2.store.new_session(), "17*23", flags={"verify": False})
        self.assertEqual(out.answer, "391")
        self.assertEqual(out.verification_status, vb.UNVERIFIED)
        self.assertEqual(ad2.calls, [])

    def test_previous_context_or_app_instruction_disables_standalone_fast_path(self):
        h, ad = self.make(solve=["three hundred ninety-one"])
        out = h.ask(h.store.new_session(), "17*23", app_instructions="Answer in words")
        self.assertEqual(out.answer, "three hundred ninety-one")
        self.assertEqual([c["purpose"] for c in ad.calls], ["solve"])

    def test_planner_reorders_dependencies_and_rejects_cycle(self):
        self.assertEqual([n["id"] for n in validate(PLAN)["nodes"]], ["check", "finish"])
        bad = json.loads(json.dumps(PLAN))
        bad["nodes"][1]["depends_on"] = ["finish"]
        with self.assertRaisesRegex(ValueError, "cyclic"):
            validate(bad)

    def test_structured_planning_is_a_production_path(self):
        h, ad = self.make(dag=[json.dumps(PLAN)], solve=["An answer preserving all requirements."])
        request = "Provide a design:\n1. Identify the constraints\n2. Compare the tradeoffs\n3. Explain the dependencies"
        out = h.ask(h.store.new_session(), request, mode="standard")
        self.assertEqual([c["purpose"] for c in ad.calls], ["dag", "solve"])
        messages = ad.calls[-1]["messages"]
        self.assertTrue(any("ADVISORY EXECUTION PLAN" in m["content"] for m in messages))
        self.assertTrue(any(m["content"] == request for m in messages))
        cp = h.store.latest_checkpoint(out.task_id)["state"]
        self.assertEqual(cp["execution_plan"]["nodes"][0]["id"], "check")

    def test_missing_evidence_buys_one_targeted_retrieval_attempt(self):
        h, ad = self.make(solve=[{"tool_calls": [("fs_list", {})]}, "The total is 98765.",
                                 {"tool_calls": [("fs_read", {"path": "evidence.txt"})]}, "The total is 98765."])
        (h.cfg.workspace_path / "evidence.txt").write_text("Observed total: 98765", encoding="utf-8")
        out = h.ask(h.store.new_session(), "Read the source and report the total", mode="tools")
        self.assertIn("gather_missing_evidence", out.metrics["strategies"])
        self.assertEqual([r["tool"] for r in h.store.task_tool_calls(out.task_id)], ["fs_list", "fs_read"])
        self.assertTrue(any(c.check_id == "grounded:98765" and c.status == "pass" for c in out.report.checks))

    def test_code_and_research_specialists_are_selected_in_production(self):
        h, _ = self.make(config={"roles": {"code": {"model": "code-specialist"}, "research": {"model": "research-specialist"}}},
                         solve=["Code proposal", "Research answer"])
        for mode, role in (("software", "code"), ("research", "research")):
            out = h.ask(h.store.new_session(), "Provide a concise result", mode=mode, flags={"repairs": False, "reviewer": False})
            runs = h.store.last_runs(task_id=out.task_id)
            self.assertTrue(any(r["purpose"] == "solve" and r["role"] == role for r in runs), runs)
