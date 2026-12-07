"""Regressions for defects found only by running the real local model (reports/v030-completion/live/).

1. Qwen-style XML tool calls leaked a malformed closing tag (`</parameter;`) into an empty file's content.
2. The agent then oscillated a file between two states with patch add/remove for ~30 tool calls and re-submitted
   identical solutions, without the loop detector reacting.
"""
import shutil
import tempfile
import unittest
from pathlib import Path

from harness.adapters import repair_tool_arguments
from harness.budget import StagnationDetector
from harness.config import Config
from harness.orchestrator import Harness
from tests.agent_support import MultiScript


class TestArgumentRepair(unittest.TestCase):
    def test_leaked_closing_markup_is_removed(self):
        for raw, want in [("</parameter;", ""), ("</parameter >", ""), ("x = 1\n</parameter>", "x = 1")]:
            args, notes = repair_tool_arguments({"content": raw, "path": "a.py"})
            self.assertEqual(args["content"], want)
            self.assertEqual(args["path"], "a.py")
            self.assertTrue(notes)

    def test_legitimate_content_is_untouched(self):
        for raw in ["print('ok')\n", "<html></html>\n", "a</function>", "", "value"]:
            args, notes = repair_tool_arguments({"content": raw})
            self.assertEqual(args["content"], raw)
            self.assertEqual(notes, [])


class TestFileOscillation(unittest.TestCase):
    def test_a_b_a_is_oscillation(self):
        d = StagnationDetector()
        self.assertEqual(d.file_state("t.py", "aaa"), [])
        self.assertEqual(d.file_state("t.py", "bbb"), [])
        sig = d.file_state("t.py", "aaa")
        self.assertEqual([s.kind for s in sig], ["oscillation"])

    def test_monotone_edits_are_not_oscillation(self):
        d = StagnationDetector()
        for h in ("a", "b", "c", "c", "d"):
            self.assertEqual(d.file_state("t.py", h), [])


class TestProgramFailureIsNotToolFailure(unittest.TestCase):
    def test_nonzero_program_exits_do_not_drop_the_tool(self):
        d = StagnationDetector()
        sigs = []
        for i in range(4):
            sigs += d.tool_call("python_exec", {"code": f"raise SystemExit({i + 1})"}, "error", program_failure=True)
        self.assertNotIn("failing_tool", [s.kind for s in sigs])

    def test_infrastructure_failures_still_count(self):
        d = StagnationDetector()
        sigs = []
        for i in range(3):
            sigs += d.tool_call("python_exec", {"code": str(i)}, "error")
        self.assertIn("failing_tool", [s.kind for s in sigs])


class TestEndToEnd(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_empty_file_write_with_leaked_markup_produces_empty_file(self):
        cfg = Config(workspace=str(self.tmp / "ws"), data_dir=str(self.tmp / "d"), num_ctx=65536, reserve_output=4096,
                     reviewer=False)
        script = {"w": [{"tool_calls": [("fs_write", {"path": "pkg/__init__.py", "content": "</parameter;", "mode": "create"})]},
                        "created the empty package marker"]}
        ad = MultiScript(cfg, script)
        h = Harness(cfg, adapter=ad, approver=lambda req: True)
        self.addCleanup(h.close)
        h.probe()
        h.ask("s", "[[w]] create an empty pkg/__init__.py", mode="tools", history=[])
        f = cfg.workspace_path / "pkg" / "__init__.py"
        self.assertTrue(f.exists())
        self.assertEqual(f.read_bytes(), b"")
        ev = [e for e in h.store.events_since(0, limit=1000) if e["kind"] == "recovery"]
        self.assertTrue(any("repaired_tool_arguments" in str(e["data"]) for e in ev), ev)


if __name__ == "__main__":
    unittest.main()


class TestPythonExecProjectImports(unittest.TestCase):
    """Live finding: workers concluded their files were missing because `import pkg` failed from the scratch cwd."""

    def test_workspace_package_imports_and_traceback_lines_match(self):
        from harness.tools import ToolContext  # noqa: F401  (import check)
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        cfg = Config(workspace=str(tmp / "ws"), data_dir=str(tmp / "d"), num_ctx=65536, reserve_output=4096, reviewer=False)
        (cfg.workspace_path / "pkgx").mkdir(parents=True)
        (cfg.workspace_path / "pkgx" / "__init__.py").write_text("VALUE = 41\n", encoding="utf-8")
        script = {"p": [{"tool_calls": [("python_exec", {"code": "import pkgx\nprint('V', pkgx.VALUE + 1)\n"}),
                                        ("python_exec", {"code": "x = 1\nraise ValueError('boom')\n"})]}, "done"]}
        ad = MultiScript(cfg, script)
        h = Harness(cfg, adapter=ad, approver=lambda req: True)
        self.addCleanup(h.close)
        h.probe()
        if not h.sandbox_provider().iso.verified:
            self.skipTest("no verified strong sandbox on this host")
        out = h.ask("s", "[[p]] import the package", mode="tools", history=[])
        calls = h.store.task_tool_calls(out.task_id)
        outputs = [c["output"] or "" for c in calls if c["tool"] == "python_exec"]
        self.assertTrue(any("V 42" in o for o in outputs), outputs)
        self.assertTrue(any('main.py", line 2' in o for o in outputs), outputs)


class TestResubmissionFinalizes(unittest.TestCase):
    def test_three_submissions_without_final_answer_finalize_with_latest(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        cfg = Config(workspace=str(tmp / "ws"), data_dir=str(tmp / "d"), num_ctx=65536, reserve_output=4096, reviewer=False)
        sub = lambda t: {"tool_calls": [("submit_solution", {"solution": t})]}
        script = {"p": [sub("answer is 41"), sub("answer is 42"), sub("the answer is 42."),
                        sub("again 42"), sub("again 42!"), sub("x"), "never reached"]}
        ad = MultiScript(cfg, script)
        h = Harness(cfg, adapter=ad, approver=lambda req: True)
        self.addCleanup(h.close)
        out = h.ask("s", "[[p]] what is 6*7? submit it", mode="tools", history=[])
        self.assertEqual(out.answer.strip(), "the answer is 42.")                 # the latest submission, verbatim
        self.assertEqual(len([c for c in ad.calls if c["purpose"] == "solve"]), 3)


class TestAgentCheckCommandsRunInWorkspace(unittest.TestCase):
    """Live finding (run 4): the independent check ran `unittest discover` in the sandbox scratch dir, found 0 tests,
    and overrode a correct verifier pass with 'fail'."""

    def _rt(self, tmp):
        cfg = Config(workspace=str(tmp / "ws"), data_dir=str(tmp / "d"), num_ctx=65536, reserve_output=4096, reviewer=False)
        h = Harness(cfg, adapter=MultiScript(cfg, {}), approver=lambda req: True)
        self.addCleanup(h.close)
        h.probe()
        if not (h.sandbox_provider().iso.level == "strong" and h.sandbox_provider().iso.verified):
            self.skipTest("no verified strong sandbox on this host")
        return h.agents, cfg.workspace_path

    def test_discover_runs_against_project_tests(self):
        from harness.agents.aggregate import run_command
        tmp = Path(tempfile.mkdtemp()); self.addCleanup(shutil.rmtree, tmp, True)
        rt, ws = self._rt(tmp)
        (ws / "tests").mkdir(parents=True)
        (ws / "tests" / "__init__.py").write_text("", encoding="utf-8")
        (ws / "tests" / "test_x.py").write_text("import unittest\nclass T(unittest.TestCase):\n    def test_ok(self):\n        self.assertTrue(True)\n", encoding="utf-8")
        r = run_command(rt, "python -m unittest discover -v", ws)
        self.assertEqual(r["status"], "pass", r)
        (ws / "tests" / "test_x.py").write_text("import unittest\nclass T(unittest.TestCase):\n    def test_bad(self):\n        self.assertTrue(False)\n", encoding="utf-8")
        self.assertEqual(run_command(rt, "python -m unittest discover -v", ws)["status"], "fail")

    def test_zero_collected_tests_is_inconclusive(self):
        from harness.agents.aggregate import run_command
        tmp = Path(tempfile.mkdtemp()); self.addCleanup(shutil.rmtree, tmp, True)
        rt, ws = self._rt(tmp)
        ws.mkdir(parents=True, exist_ok=True)
        r = run_command(rt, "python -m unittest discover -v", ws)
        self.assertEqual(r["status"], "unavailable", r)
        self.assertFalse(r["conclusive"])
