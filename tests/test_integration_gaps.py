"""Integration gaps: eval ablation flags enforced, ledger decisions, coordinator fan-out/replicas, inference-gate coverage."""
import json
import shutil
import sys
import tempfile
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from fakes import ScriptedAdapter, TrustedFixtureHarness  # noqa: E402

from harness.adapters import BackendError  # noqa: E402
from harness.config import Config  # noqa: E402
from harness.context import Item  # noqa: E402
from harness.eval_suite import conditions as C  # noqa: E402
from harness.permissions import deny_all  # noqa: E402
from harness.state import TaskLedger  # noqa: E402
from harness.verification import base as vb  # noqa: E402

PLAN = {"solution_schema": {"type": "object", "required": ["answer"]}, "solution_instructions": "Submit {answer}.",
        "checks": [{"provider": "exact_answer", "spec": {"expected_code": "def expected():\n    return 4571"},
                    "covers_objective": True}],
        "positive_examples": [{"answer": 4571}], "negative_examples": [{"answer": 4570}]}

DEF_ADD_PLUS = "def add(a, b):" + chr(10) + "    return a + b" + chr(10)
DEF_ADD_MINUS = "def add(a, b):" + chr(10) + "    return a - b" + chr(10)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.cfg = Config(workspace=str(self.tmp / "ws"), data_dir=str(self.tmp / "d"), num_ctx=65536, reserve_output=4096,
                          reviewer=False)

    def harness(self, ad):
        h = TrustedFixtureHarness(self.cfg, adapter=ad, approver=deny_all)
        self.addCleanup(h.close)
        return h


class TestAblationFlags(Base):
    def solve(self):
        return ["It is 4571.", 'The answer is 4571.\n```json\n{"answer": 4571}\n```']

    def test_every_condition_flag_is_now_enforced_by_the_orchestrator(self):
        for name in ("full_no_verification", "full_no_retrieval", "full_no_compaction"):
            self.assertEqual(C.unenforced_flags(name), [], name)

    def test_verify_false_skips_verification_and_is_never_verified(self):
        ad = ScriptedAdapter(self.cfg, plan=[json.dumps(PLAN)], solve=self.solve())
        h = self.harness(ad)
        on = h.ask(h.store.new_session(), "/mode verify_first what is sum(i*i for i<1000) mod 9973")
        self.assertEqual(on.verification_status, vb.DETERMINISTIC, on.render())
        self.assertEqual(on.status, "completed")
        ad2 = ScriptedAdapter(self.cfg, plan=[json.dumps(PLAN)], solve=self.solve())
        h2 = self.harness(ad2)
        off = h2.ask(h2.store.new_session(), "/mode verify_first what is sum(i*i for i<1000) mod 9973", flags={"verify": False})
        self.assertNotEqual(off.verification_status, vb.DETERMINISTIC)
        self.assertEqual(off.status, "completed_unverified")
        self.assertEqual(off.metrics["outcome"], vb.canonical_outcome(vb.UNVERIFIED))
        self.assertNotIn("plan", {c["purpose"] for c in ad2.calls})          # no verification plan was even requested
        self.assertIn("plan", {c["purpose"] for c in ad.calls})

    def test_retrieval_false_drops_pinned_memory_and_retrieval_tools(self):
        def run(flags):
            ad = ScriptedAdapter(self.cfg, solve=["ok"] * 6)
            h = self.harness(ad)
            sid = h.store.new_session()
            h.store.set_session_fact(sid, "limit", "The budget limit is exactly 4242 widgets.", "user")
            h.ask(sid, "/mode verify_first compute 2+2 carefully", flags=flags)
            text = " ".join(m.get("content") or "" for c in ad.calls if c["purpose"] == "solve" for m in c["messages"])
            names = {t["function"]["name"] for c in ad.calls if c["purpose"] == "solve" for t in (c["tools"] or [])}
            return text, names
        text, names = run({})
        self.assertIn("4242 widgets", text)
        self.assertIn("history_get", names)
        text, names = run({"retrieval": False})
        self.assertNotIn("4242 widgets", text)
        self.assertNotIn("history_get", names)

    def _generate_with_overflow(self, flags):
        calls = []

        def boom(messages, kw):
            calls.append(1)
            if len(calls) == 1:
                raise BackendError("context_overflow", "prompt too long; n_ctx = 4096")
            return "fine"
        ad = ScriptedAdapter(self.cfg, solve=[boom, boom])
        h = self.harness(ad)
        tid = h.store.create_task(h.store.new_session(), "x", "agentic", {}, "verify_first", "balanced", None)
        h.task_flags[tid] = flags
        h.ledgers[tid] = TaskLedger()
        big = [Item(f"t{i}", "loop", {"role": "user", "content": "data " * 4000}) for i in range(6)]
        items = [Item("sys", "system", {"role": "system", "content": "s"}, required=True)] + big + \
                [Item("req", "request", {"role": "user", "content": "go"}, required=True)]
        h.recovery_policy.backoff = (0.0,)
        try:
            h._generate(tid, "solve", items, None, lambda k, d: None, threading.Event())
            return "ok", h, len(calls)
        except BackendError as e:
            return e.kind, h, len(calls)

    def test_compaction_false_disables_proactive_and_recovery_compaction(self):
        res, h, n = self._generate_with_overflow({})
        self.assertEqual((res, n), ("ok", 2))                       # overflow -> compact -> retry succeeds
        self.assertGreaterEqual(h.compactor.stats["compactions"], 1)
        res, h, n = self._generate_with_overflow({"compaction": False})
        self.assertEqual((res, n), ("context_overflow", 1))         # surfaces as an error, never compacted
        self.assertEqual(h.compactor.stats["compactions"], 0)


class TestLedgerDecisions(Base):
    def test_mid_loop_decisions_enter_the_ledger_and_survive_forced_compaction(self):
        wrong = 'Answer.\n```json\n{"answer": 4570}\n```'
        ad = ScriptedAdapter(self.cfg, plan=[json.dumps(PLAN)], solve=[wrong] * 14)
        h = self.harness(ad)
        out = h.ask(h.store.new_session(), "/mode verify_first /profile speed what is sum(i*i for i<1000) mod 9973")
        self.assertIn(out.status, ("failed_verification", "completed_unverified"))
        led = h.ledgers[out.task_id]
        self.assertTrue(any("exact_answer" in x for x in led.data["verification_failures"]), led.data)
        self.assertTrue(any("rejected" in x and "exact_answer" in x for x in led.data["rejected"]), led.data)
        # force a compaction of a long loop: the decisions must come back verbatim in the ledger item
        items = [Item("sys", "system", {"role": "system", "content": "s"}, required=True)]
        items += [Item(f"t{i}", "loop", {"role": "user", "content": "data " * 4000}) for i in range(8)]
        items += [Item("ledger", "ledger", {"role": "user", "content": led.render()}, required=True),
                  Item("req", "request", {"role": "user", "content": "go"}, required=True)]
        new, info = h.compactor.prepare(out.task_id, items, None, 6000, 500, led, force=True)
        self.assertTrue(info["compacted"])
        kept = next(it for it in new if it.kind == "ledger").message["content"]
        self.assertIn(led.data["rejected"][-1], kept)
        self.assertIn(led.data["verification_failures"][-1], kept)

    def test_loop_strategy_change_is_recorded_with_reason(self):
        ad = ScriptedAdapter(self.cfg, solve=["ok"])
        h = self.harness(ad)
        from harness.budget import Signal, StagnationDetector
        from harness.state import TaskState
        st = TaskState("tid", "sid", "do it", "verify_first", "balanced")
        sig = Signal("repeat_call", "same call 3x")
        h._loop_reaction(st, StagnationDetector(), [sig], lambda k, d: None)
        led = h.ledgers["tid"]
        self.assertTrue(any(x.startswith("strategy change ->") and "repeat_call" in x for x in led.data["decisions"]), led.data)


class TestInferenceGateCoverage(Base):
    ALLOWED = {"adapters.py", "basalt_backend.py", "scheduler.py", "bench.py", "autotune.py", "orchestrator.py"}

    def test_no_harness_module_calls_adapter_chat_around_the_gate(self):
        import re
        root = Path(__file__).resolve().parents[1] / "harness"
        offenders = []
        for f in root.rglob("*.py"):
            if f.name in self.ALLOWED and f.parent == root:
                continue
            for n, line in enumerate(f.read_text(encoding="utf-8").splitlines(), 1):
                if re.search(r"adapter\.chat\(|\bad\.chat\(", line):
                    offenders.append(f"{f.relative_to(root)}:{n}")
        self.assertEqual(offenders, [])

    def _blocked(self, h, call):
        gate = h.inference_gate
        release, held = threading.Event(), threading.Event()

        def holder():
            with gate.acquire(threading.Event(), role="solver", est_tokens=10, owner="holder"):
                held.set()
                release.wait(10)
        t = threading.Thread(target=holder)
        t.start()
        self.assertTrue(held.wait(5))
        done = threading.Event()
        box = {}

        def runner():
            box["r"] = call()
            done.set()
        t2 = threading.Thread(target=runner)
        t2.start()
        self.assertFalse(done.wait(0.6), "call site bypassed a gate at capacity")
        queued = [d for d in gate.decisions if d["decision"] == "queued" and d["owner"] != "holder"]
        self.assertTrue(queued and queued[0]["est_tokens"], list(gate.decisions))
        release.set()
        self.assertTrue(done.wait(10))
        t.join()
        t2.join()
        return box["r"]

    def test_gate_chat_queues_at_capacity_with_owner_and_estimate(self):
        h = self.harness(ScriptedAdapter(self.cfg, solve=["ok"]))
        h.inference_gate.maximum = 1
        r = self._blocked(h, lambda: h.inference_gate.chat(h.adapter, [{"role": "user", "content": "hi"}], owner="site"))
        self.assertEqual(r.content, "ok")

    def test_rubric_grader_site_queues_at_capacity(self):
        from harness.eval_suite import runner as RUN
        h = self.harness(ScriptedAdapter(self.cfg, solve=['{"score": 1}']))
        h.inference_gate.maximum = 1
        call, _kind = RUN.build_grader_model(h, True)
        out = self._blocked(h, lambda: call("grade this"))
        self.assertIn("score", out)


class TestGradingProviders(Base):
    """Code grading accepts any provider with filesystem+network+process+secrets enforced AND a verified self-test."""

    class Fake:
        def __init__(self, name, status="enforced", level="strong", verified=True, table=True):
            from harness.sandbox import Isolation
            self.name = name
            self.iso = Isolation(name, level=level, verified=verified)
            if table:
                self.guarantees = {k: {"status": status} for k in ("filesystem", "network", "process", "resources", "secrets")}

    def test_eligibility_follows_the_capability_table_not_the_provider_name(self):
        from harness.sandbox import grading_eligibility
        for name in ("docker", "appcontainer", "wsl", "landlock"):
            self.assertTrue(grading_eligibility(self.Fake(name))[0], name)
        self.assertFalse(grading_eligibility(self.Fake("appcontainer", status="contained"))[0])
        self.assertFalse(grading_eligibility(self.Fake("wsl", verified=False))[0])
        self.assertFalse(grading_eligibility(self.Fake("restricted", level="guarded", verified=False))[0])
        bad = self.Fake("wsl")
        bad.guarantees["process"] = {"status": "contained"}
        self.assertFalse(grading_eligibility(bad)[0])
        self.assertFalse(grading_eligibility(None)[0])
        self.assertFalse(grading_eligibility(self.Fake("appcontainer", table=False))[0])   # no table: only hardened docker
        self.assertTrue(grading_eligibility(self.Fake("docker", table=False))[0])

    def test_graders_accept_a_non_docker_provider_and_still_refuse_weak_ones(self):
        from harness.eval_suite import graders as G
        self.assertIsNotNone(G.strong_provider_or_raise(self.Fake("appcontainer")))
        with self.assertRaises(G.EvaluationUnavailable):
            G.strong_provider_or_raise(self.Fake("restricted", level="guarded", verified=False))

    def test_real_host_providers_grade_code_through_run_function_cases(self):
        from harness.eval_suite import graders as G
        from harness.sandbox import SandboxManager, grading_eligibility, grader_can_run_python
        tried = []
        for name in ("appcontainer", "wsl", "landlock", "docker"):
            m = SandboxManager(self.tmp / ("sb-" + name), {"provider": name})
            p = m.detect()
            if p.name != name or not grading_eligibility(p)[0]:
                continue
            ok, why = grader_can_run_python(p)
            self.assertTrue(ok, why)
            tried.append(name)
            cases = [{"id": "a", "call": "(2, 3)", "expected": 5}, {"id": "b", "call": "(10, -4)", "expected": 6}]
            good = G.run_function_cases(p, DEF_ADD_PLUS, "add", cases)
            bad = G.run_function_cases(p, DEF_ADD_MINUS, "add", cases)
            self.assertEqual(good, {"a": True, "b": True}, name)
            self.assertEqual(bad, {"a": False, "b": False}, name)
        if not tried:
            self.skipTest("no enforced+verified sandbox provider on this host")


if __name__ == "__main__":
    unittest.main()
