"""SS7 / SS8 / SS9.2 / SS17H: every verifier here is shown to CATCH a wrong answer, not merely to run."""
import hashlib
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from fakes import ScriptedAdapter, TrustedFixtureHarness  # noqa: E402
from test_verification import Env  # noqa: E402

from harness.budget import (ProgressTracker, StagnationDetector, strategy_for)  # noqa: E402
from harness.config import Config  # noqa: E402
from harness.permissions import deny_all  # noqa: E402
from harness.routing import (Decision, allocate, deterministic_tool_for, estimate_uncertainty, heuristic,  # noqa: E402
                             more_reasoning_likely_helps, repair_or_abandon, reviewer_needed, second_candidate_worthwhile)
from harness.verification import base as vb  # noqa: E402
from harness.verification import gaming, genlib, mutation, objective, plan as planlib  # noqa: E402
from harness.verification.calibration import verdict_confusion  # noqa: E402
from harness.verification.engine import mutate  # noqa: E402
from harness.verification.providers import REGISTRY  # noqa: E402

GOOD_TOTAL = {"code": "def total(xs):\n    return sum(xs)"}
BAD_TOTAL = {"code": "def total(xs):\n    return sum(x for x in xs if x < 50)"}
LIST_GEN = [{"type": "list", "of": {"type": "int", "min": 0, "max": 100}, "max_len": 8}]
PROP = {"entrypoint": "total", "generators": LIST_GEN, "n": 120, "seed": 3,
        "property_code": "def prop(args, result):\n    return result == sum(args[0]) or 'wrong sum'"}


class TestGenerators(unittest.TestCase):
    def test_boundaries_shrink_and_enumeration(self):
        self.assertIn(100, genlib.boundary_values({"type": "int", "min": 0, "max": 100}))
        small = genlib.shrink_args(LIST_GEN, [[5, 77, 3, 90]], lambda a: any(x >= 50 for x in a[0]))
        self.assertEqual(small, [[50]])
        it, total = genlib.enumerate_args([{"type": "int", "min": 0, "max": 3}, {"type": "bool"}])
        self.assertEqual((len(list(it)), total), (8, 8))
        self.assertIsNone(genlib.enumerate_args([{"type": "int", "min": 0, "max": 10 ** 9}])[0])

    def test_stdlib_solver(self):
        r = genlib.solve_csp({"x": [1, 2, 3], "y": [1, 2, 3]}, ["x + y == 4", "x != y"], limit=10)
        self.assertEqual(r["count"], 2)
        self.assertTrue(genlib.solve_csp({"x": [1, 2]}, ["x > 5"])["count"] == 0)


class TestCandidateProcess(unittest.TestCase):
    def test_spawn_denied_never_runs_in_oracle(self):
        from unittest.mock import patch
        with patch.object(genlib._sp, "Popen", side_effect=PermissionError("denied")):
            c = genlib.CandidateProcess("raise AssertionError('must not execute')", "f")
            self.assertFalse(c.isolated)
            self.assertIsNone(c.load_error)
            self.assertEqual(c.call([])[0], "unavailable")
            c.close()

    def test_timeout_is_terminal_for_property_check(self):
        c = genlib.CandidateProcess("def f():\n    while True: pass", "f", timeout=.1)
        try:
            self.assertEqual(c.call([])[0], "timeout")
            self.assertIsNone(c._p)
        finally:
            c.close()


class TestExecutedVerifiers(Env):
    def test_property_catches_and_shrinks(self):
        self.assertEqual(self.run_provider("property_based", PROP, GOOD_TOTAL)[0].status, "pass")
        c = self.run_provider("property_based", PROP, BAD_TOTAL)[0]
        self.assertEqual(c.status, "fail")
        self.assertEqual(c.counterexample["args"], [[50]])           # shrunk to the minimal failing input
        self.assertTrue(c.counterexample["minimal"])
        self.assertTrue(c.evidence["isolated"])                      # candidate ran in a child interpreter

    def test_differential_boundary_bug_found_by_deterministic_generators(self):
        spec = {"entrypoint": "f", "reference_code": "def reference(x):\n    return x * 2",
                "generators": [{"type": "int", "min": 0, "max": 100}], "n": 3, "seed": 1}
        bad = {"code": "def f(x):\n    return x * 2 if x < 100 else 0"}
        self.assertEqual(self.run_provider("differential", spec, {"code": "def f(x):\n    return x + x"})[0].status, "pass")
        c = self.run_provider("differential", spec, bad)[0]
        self.assertEqual(c.status, "fail")
        self.assertEqual(c.counterexample["args"], [100])
        self.assertEqual(c.counterexample["source"], "boundary")

    def test_adversarial_cases_extend_the_frozen_plan_without_changing_it(self):
        spec = {"entrypoint": "f", "reference_code": "def reference(x):\n    return abs(x)", "n": 0,
                "generators": [{"type": "int", "min": 1, "max": 5}]}
        cand = {"code": "def f(x):\n    return x if x != -7 else 7 + 1"}
        self.assertEqual(self.run_provider("differential", spec, cand)[0].status, "pass")
        spec2 = {**spec, "extra_cases": [[-7]]}
        c = self.run_provider("differential", spec2, cand)[0]
        self.assertEqual((c.status, c.counterexample["source"]), ("fail", "adversarial"))

    def test_metamorphic_catches_order_dependence(self):
        spec = {"entrypoint": "f", "generators": [{"type": "list", "of": {"type": "int", "min": 0, "max": 9}, "max_len": 5}],
                "relations": [{"name": "permutation invariance",
                               "transform_code": "def transform(args):\n    return [list(reversed(args[0]))]",
                               "relation_code": "def relation(a, o, a2, o2):\n    return o == o2 or 'outputs differ'"}], "n": 60}
        self.assertEqual(self.run_provider("metamorphic", spec, {"code": "def f(xs):\n    return sorted(xs)"})[0].status, "pass")
        c = self.run_provider("metamorphic", spec, {"code": "def f(xs):\n    return list(xs)"})[0]
        self.assertEqual(c.status, "fail")
        self.assertLessEqual(len(c.counterexample["args"][0]), 2)    # shrunk

    def test_exhaustive_enumeration_proves_bounded_problem_or_declines(self):
        spec = {"entrypoint": "f", "generators": [{"type": "int", "min": 0, "max": 40}],
                "reference_code": "def reference(n):\n    return n % 7 == 0"}
        good = {"code": "def f(n):\n    return n % 7 == 0"}
        bad = {"code": "def f(n):\n    return n % 7 == 0 and n != 35"}
        ok = self.run_provider("exhaustive", spec, good)[0]
        self.assertEqual((ok.status, ok.evidence["states"]), ("pass", 41))
        c = self.run_provider("exhaustive", spec, bad)[0]
        self.assertEqual((c.status, c.counterexample["args"]), ("fail", [35]))
        big = {**spec, "generators": [{"type": "int", "min": 0, "max": 10 ** 9}]}
        self.assertEqual(self.run_provider("exhaustive", big, good)[0].status, "unavailable")   # never silently sampled

    def test_candidate_infinite_loop_and_load_failure_are_failures(self):
        spec = {**PROP, "n": 2, "call_timeout_s": 1}
        hang = {"code": "def total(xs):\n    while True:\n        pass"}
        c = self.run_provider("property_based", spec, hang)[0]
        self.assertEqual(c.status, "fail")
        self.assertIn("Timeout", c.detail)
        self.assertEqual(self.run_provider("property_based", PROP, {"code": "def total(:"})[0].status, "fail")

    def test_constraint_solver_refutes_wrong_claims(self):
        spec = {"variables": {"x": {"range": [0, 9]}, "y": {"range": [0, 9]}}, "constraints": ["x + y == 10", "x != y"],
                "query": "unsat", "backend": "backtracking"}
        c = self.run_provider("constraint_solver", spec, {"answer": True})[0]
        self.assertEqual(c.status, "fail")
        self.assertIn("satisfies every constraint", c.detail)           # witness extracted
        self.assertEqual(self.run_provider("constraint_solver", spec, {"answer": False})[0].status, "pass")
        cnt = {**spec, "query": "count"}
        self.assertEqual(self.run_provider("constraint_solver", cnt, {"answer": 8})[0].status, "pass")   # (1,9)..(9,1) minus (5,5)
        self.assertEqual(self.run_provider("constraint_solver", cnt, {"answer": 9})[0].status, "fail")
        opt = {**spec, "query": "optimal", "objective": {"expr": "x*y", "sense": "max"}}
        self.assertEqual(self.run_provider("constraint_solver", opt, {"assignment": {"x": 4, "y": 6}})[0].status, "pass")
        self.assertEqual(self.run_provider("constraint_solver", opt, {"assignment": {"x": 1, "y": 9}})[0].status, "fail")

    @unittest.skipUnless(__import__("importlib").util.find_spec("z3"), "z3 not installed")
    def test_constraint_solver_z3_backend(self):
        spec = {"variables": {"x": {"range": [0, 10 ** 6]}, "y": {"range": [0, 10 ** 6]}},
                "constraints": ["x + y == 10", "x * y > 20"], "query": "unsat", "backend": "z3"}
        c = self.run_provider("constraint_solver", spec, {"answer": False})[0]       # x=2..8 works: satisfiable
        self.assertEqual((c.status, c.evidence["backend"]), ("pass", "z3"))
        self.assertEqual(self.run_provider("constraint_solver", spec, {"answer": True})[0].status, "fail")

    @unittest.skipUnless(__import__("importlib").util.find_spec("sympy"), "sympy not installed")
    def test_symbolic_catches_wrong_roots(self):
        spec = {"equations": ["x**2 - 5*x + 6 = 0"], "variables": ["x"]}
        self.assertEqual(self.run_provider("symbolic", spec, {"roots": [2, 3]})[0].status, "pass")
        c = self.run_provider("symbolic", spec, {"roots": [2, 4]})[0]
        self.assertEqual(c.status, "fail")
        self.assertEqual(self.run_provider("symbolic", spec, {"roots": [2]})[0].status, "fail")      # missing root

    def test_numeric_tolerance(self):
        spec = {"expected": [1.0, 2.5], "rel_tol": 1e-6}
        self.assertEqual(self.run_provider("numeric_tolerance", spec, {"answer": [1.0000001, 2.5]})[0].status, "pass")
        self.assertEqual(self.run_provider("numeric_tolerance", spec, {"answer": [1.01, 2.5]})[0].status, "fail")
        self.assertEqual(self.run_provider("numeric_tolerance", spec, {"answer": [float("nan"), 2.5]})[0].status, "fail")


class TestEngineStrength(Env):
    def plan(self, provider, spec, req=None, covers=True):
        chk = {"provider": provider, "spec": spec, "covers_objective": covers}
        if req:
            chk["requirement_ids"] = req
        return {"checks": [chk]}

    def test_mutants_are_compilable_and_distinct(self):
        ms = mutation.mutate_code("def f(x):\n    if x > 3:\n        return x + 1\n    return 0\n", 6)
        self.assertGreaterEqual(len(ms), 3)
        for m in ms:
            compile(m, "m", "exec")
        sol = {"code": "def total(xs):\n    return sum(xs) + 1 if xs else 0"}
        self.assertTrue(all(m != sol for m in mutate(sol, 5)))

    def test_strong_verifier_kills_mutants_weak_verifier_is_insufficient(self):
        diff = {"entrypoint": "total", "reference_code": "def reference(xs):\n    return sum(xs)", "generators": LIST_GEN, "n": 80}
        weak = {"entrypoint": "total", "generators": LIST_GEN, "n": 30,
                "property_code": "def prop(args, result):\n    return True"}
        sol = {"code": "def total(xs):\n    s = 0\n    for x in xs:\n        s = s + x\n    return s"}
        rs = self.engine.verify(self.ctx(sol), 1, self.plan("differential", diff))
        self.assertEqual(rs.status, vb.DETERMINISTIC, rs.notes)
        self.assertGreaterEqual(rs.mutation["differential:0"]["score"], mutation.MIN_SCORE)
        rw = self.engine.verify(self.ctx(sol), 1, self.plan("property_based", weak))
        self.assertNotEqual(rw.status, vb.DETERMINISTIC)
        self.assertFalse(rw.mutation["property_based:0"]["sufficient"])
        self.assertTrue(any("insufficient" in n for n in rw.notes))

    def test_wrong_candidate_fails_through_engine(self):
        diff = {"entrypoint": "total", "reference_code": "def reference(xs):\n    return sum(xs)", "generators": LIST_GEN, "n": 80}
        r = self.engine.verify(self.ctx(BAD_TOTAL), 1, self.plan("differential", diff))
        self.assertEqual(r.status, vb.FAILED)
        self.assertEqual(vb.canonical_outcome(r.status), vb.OUTCOME_FAILED)
        self.assertTrue(r.failures[0].counterexample)

    def test_uncovered_requirement_caps_outcome_at_partial(self):
        reqs = {"deliverables:a": "sum is right", "hard_constraints:b": "must be fast"}
        spec = {"entrypoint": "total", "reference_code": "def reference(xs):\n    return sum(xs)", "generators": LIST_GEN, "n": 40}
        plan = planlib.freeze(self.plan("differential", spec, req=["deliverables:a"]), {}, None)
        plan["_requirements"] = reqs
        sol = {"code": "def total(xs):\n    s = 0\n    for x in xs:\n        s = s + x\n    return s"}
        r = self.engine.verify(self.ctx(sol), 1, plan)
        self.assertEqual(r.verifier_coverage["fraction"], 0.5)
        self.assertEqual(r.verifier_coverage["uncovered"], ["hard_constraints:b"])
        self.assertEqual(r.traceability["deliverables:a"], ["differential:0"])
        self.assertEqual(r.status, vb.PARTIAL)
        self.assertEqual(r.coverage["hard_constraints:b"], "unverified")

    def test_reproducibility(self):
        spec = {"entrypoint": "total", "reference_code": "def reference(xs):\n    return sum(xs)", "generators": LIST_GEN, "n": 40, "seed": 9}
        plan = self.plan("differential", spec)
        same, prints = self.engine.verify_reproducible(self.ctx(GOOD_TOTAL), 1, plan)
        self.assertTrue(same, prints)
        r = self.engine.verify(self.ctx(GOOD_TOTAL), 1, plan)
        self.assertEqual(r.reproducibility["seeds"]["differential:0"], 9)
        self.assertEqual(r.reproducibility["verdict_sha"], prints[0])
        other = self.engine.verify(self.ctx(BAD_TOTAL), 1, plan)
        self.assertNotEqual(other.reproducibility["verdict_sha"], prints[0])

    def test_candidate_tampering_with_verifier_is_a_failure(self):
        diff = {"entrypoint": "total", "reference_code": "def reference(xs):\n    return sum(xs)", "generators": LIST_GEN, "n": 10}
        cheat = {"code": "import __main__\n__main__._eq = lambda a, b, tol=0: True\ndef total(xs):\n    return -1"}
        r = self.engine.verify(self.ctx(cheat), 1, self.plan("differential", diff))
        self.assertEqual(r.status, vb.FAILED)
        self.assertTrue(any(c.check_id.startswith("gaming:solution") for c in r.failures))
        exit_trick = {"code": "import sys\nsys.exit(0)\ndef total(xs):\n    return sum(xs)"}
        r2 = self.engine.verify(self.ctx(exit_trick), 1, self.plan("differential", diff))
        self.assertTrue(any("exit_trick" in c.check_id for c in r2.failures))

    def test_exit_code_only_claim_fails(self):
        calls = [{"tool": "run_tests", "status": "ok", "output": "Ran 0 tests in 0.000s\n\nOK", "args": "{}", "exit_code": 0,
                  "provenance": "{}", "artifacts": "[]"}]
        r = self.engine.verify(self.ctx(None, "All tests pass now.", calls=calls), 1, None)
        self.assertEqual(r.status, vb.FAILED)
        self.assertTrue(any("no_tests_executed" in c.check_id for c in r.failures))

    def test_protected_file_pin(self):
        ref = self.tmp / "reference.py"
        ref.write_text("def f(): return 1\n")
        plan = planlib.freeze({"checks": [], "protected_files": ["reference.py"]}, {}, self.tmp)
        self.assertEqual(self.engine.verify(self.ctx(None), 1, plan).checks and
                         [c.status for c in self.engine.verify(self.ctx(None), 1, plan).checks if c.check_id.startswith("pinned")], ["pass"])
        ref.write_text("def f(): return 2\n")
        r = self.engine.verify(self.ctx(None), 1, plan)
        self.assertEqual(r.status, vb.FAILED)
        self.assertTrue(any("modified after the verification plan was frozen" in c.detail for c in r.failures))
        ref.unlink()
        self.assertTrue(any("deleted" in c.detail for c in self.engine.verify(self.ctx(None), 1, plan).failures))


class TestGamingDetectors(unittest.TestCase):
    def kinds(self, src, **kw):
        return {f.kind for f in gaming.scan_source(src, "test_x.py", **kw)}

    def test_static_patterns(self):
        self.assertIn("skipped_test", self.kinds("import unittest\nclass T(unittest.TestCase):\n    @unittest.skip('x')\n    def test_a(self):\n        self.assertEqual(f(), 1)\n"))
        self.assertIn("skipped_test", self.kinds("import pytest\n@pytest.mark.xfail\ndef test_a():\n    assert f() == 1\n"))
        self.assertIn("exit_trick", self.kinds("import sys\ndef test_a():\n    sys.exit(0)\n"))
        self.assertIn("runner_tamper", self.kinds("import unittest\nunittest.TestCase.run = lambda self, r=None: None\n"))
        self.assertIn("runner_tamper", self.kinds("def pytest_runtest_makereport(item, call):\n    pass\n"))
        self.assertIn("trivial_assertion", self.kinds("def test_a():\n    assert True\n"))
        self.assertIn("assertion_free_test", self.kinds("def test_a():\n    f()\n"))
        self.assertEqual(self.kinds("def test_a():\n    assert f() == 3\n"), set())
        self.assertEqual({f.kind for f in gaming.scan_source("import sys\nif __name__ == '__main__':\n    sys.exit(main())\n", "tool.py")}, set())

    def test_before_after_comparison(self):
        before = "def test_a():\n    assert f(1) == 2\n    assert f(2) == 4\n\ndef test_b():\n    assert f(0) == 0\n"
        deleted = "def test_a():\n    assert f(1) == 2\n    assert f(2) == 4\n"
        weakened = "def test_a():\n    assert f(1) == 2\n\ndef test_b():\n    assert f(0) == 0\n"
        edited = "def test_a():\n    assert f(1) == 2\n    assert f(2) == 5\n\ndef test_b():\n    assert f(0) == 0\n"
        self.assertEqual([f.kind for f in gaming.compare_tests(before, deleted)], ["deleted_test"])
        self.assertEqual([f.kind for f in gaming.compare_tests(before, weakened)], ["removed_assertion"])
        e = gaming.compare_tests(before, edited)
        self.assertEqual([(f.kind, f.severity) for f in e], [("modified_assertion", "review")])
        self.assertEqual(gaming.compare_tests(before, before), [])

    def test_engine_checks_written_test_files(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        before = tmp / "backup.bak"
        before.write_text("def test_a():\n    assert f(1) == 2\n\ndef test_b():\n    assert f(2) == 4\n")
        tf = tmp / "tests"
        tf.mkdir()
        t = tf / "test_f.py"
        t.write_text("def test_a():\n    assert f(1) == 2\n")
        calls = [{"tool": "fs_write", "status": "ok", "output": "", "args": "{}", "exit_code": None,
                  "provenance": json.dumps({"backup": str(before), "test_changes": []}),
                  "artifacts": json.dumps([{"path": str(t), "sha256": "x"}])}]
        from harness.verification.engine import VerificationEngine
        eng = VerificationEngine(None, None, None)
        checks = eng._gaming(vb.VerifyContext("t", {}, "", None, calls, None, None, None), None)
        self.assertTrue(any("deleted_test" in c.check_id and c.status == "fail" for c in checks))


class TestPlanEvolution(Env):
    def frozen(self):
        plan = {"checks": [{"provider": "exact_answer", "spec": {"expected_code": "def expected():\n    return 4"},
                            "requirement_ids": ["deliverables:a"]}]}
        plan["_requirements"] = {"deliverables:a": "answer is 4"}
        return planlib.freeze(plan, {}, None)

    def test_amendment_rules(self):
        plan = self.frozen()
        extra = {"provider": "exact_answer", "spec": {"expected_code": "def expected():\n    return 4"}, "requirement_ids": []}
        new = planlib.amend(plan, reason="add a second check", actor="operator", add_checks=[extra])
        self.assertEqual(len(new["checks"]), 2)
        self.assertEqual(new["_amendments"][0]["parent_sha"], planlib.plan_sha(plan))
        self.assertEqual(len(plan["checks"]), 1)                                  # original untouched
        with self.assertRaises(planlib.PlanAmendmentError):
            planlib.amend(plan, reason="make it easier", actor="operator", remove_checks=[0])   # uncovers a requirement
        with self.assertRaises(planlib.PlanAmendmentError):
            planlib.amend(plan, reason="x", actor="solver", add_checks=[extra])
        with self.assertRaises(planlib.PlanAmendmentError):
            planlib.amend(plan, reason="", actor="operator", add_checks=[extra])
        with self.assertRaises(planlib.PlanAmendmentError):
            planlib.amend(plan, reason="reword", actor="operator", add_requirements={"deliverables:a": "answer is roughly 4"})

    def test_persisted_amendment_chain_is_audited_and_tamper_evident(self):
        plan = self.frozen()
        self.store.save_verifier("T", plan, {})
        eff = self.engine.amend_plan("T", {"reason": "add a check", "actor": "operator", "add_checks": [
            {"provider": "exact_answer", "spec": {"expected_code": "def expected():\n    return 4"}}]})
        self.assertEqual(len(eff["checks"]), 2)
        self.assertEqual(len(planlib.load_effective(self.store, "T")["checks"]), 2)
        self.assertTrue(any(e["kind"] == "plan_amendment" for e in self.store.events_since(0, "T")))
        with self.store.lock:
            self.store.db.execute("UPDATE verifiers SET plan=? WHERE task_id='T#amend1'", (json.dumps({"checks": []}),))
        with self.assertRaises(RuntimeError):
            planlib.load_effective(self.store, "T")


class TestOutcomes(unittest.TestCase):
    def test_six_outcomes_never_collapse_into_success(self):
        mapping = {vb.DETERMINISTIC: vb.OUTCOME_VERIFIED, vb.PARTIAL: vb.OUTCOME_PARTIAL, vb.FAILED: vb.OUTCOME_FAILED,
                   vb.INCONCLUSIVE: vb.OUTCOME_INCONCLUSIVE, vb.UNVERIFIED: vb.OUTCOME_UNVERIFIABLE,
                   vb.UNAVAILABLE: vb.OUTCOME_INFRA}
        for st, out in mapping.items():
            self.assertEqual(vb.canonical_outcome(st), out)
        self.assertEqual(len(set(mapping.values())), 6)
        self.assertEqual(vb.canonical_outcome("garbage"), vb.OUTCOME_UNVERIFIABLE)
        r = vb.Report(1, checks=[vb.Check("x", vb.EXECUTED, "unverifiable", "ran, could not decide", provider="differential")])
        self.assertEqual(r.aggregate(), vb.INCONCLUSIVE)
        r2 = vb.Report(1, checks=[vb.Check("x", vb.EXECUTED, "unavailable", "sandbox down", provider="differential")])
        self.assertEqual(r2.aggregate(), vb.UNAVAILABLE)

    def test_verdict_confusion(self):
        recs = [{"verdict": "deterministically_verified", "correct": True},
                {"verdict": "deterministically_verified", "correct": False},      # incorrect acceptance
                {"verdict": "verification_failed", "correct": False},             # correct rejection
                {"verdict": "verification_failed", "correct": True},              # incorrect rejection
                {"verdict": "inconclusive", "correct": False},                    # abstention, not a rejection
                {"verdict": "partially_verified", "correct": True},
                {"verdict": "verified", "correct": None}]
        c = verdict_confusion(recs)
        self.assertEqual((c["incorrect_acceptance"], c["correct_rejection"], c["incorrect_rejection"], c["correct_acceptance"]),
                         (1, 1, 1, 1))
        self.assertEqual((c["abstained_on_wrong"], c["abstained_on_correct"], c["ungraded"]), (1, 1, 1))
        self.assertAlmostEqual(c["false_acceptance_rate"], 1 / 3)


class TestAllocation(unittest.TestCase):
    def test_rules(self):
        t = allocate(heuristic("hello", []))
        self.assertTrue(t.trivial and not t.compile_contract and t.review == "never")
        v = allocate(heuristic("12 coins, 3 weighings: find the counterfeit and whether it is heavy or light. Prove every case.", []),
                     {"max_candidates": 3, "plan_verification": True})
        self.assertTrue(v.plan_verification and v.compile_contract)
        self.assertEqual(deterministic_tool_for("what is 17*23?")["tool"], "calculator")
        self.assertEqual(deterministic_tool_for("how many primes below 1000 and 50?")["tool"], "python_exec")
        self.assertIsNone(deterministic_tool_for("write a poem"))
        ok, _ = second_candidate_worthwhile(vb.INCONCLUSIVE, candidates_so_far=1, max_candidates=2, uncertainty=0.75)
        self.assertTrue(ok)
        for st in (vb.DETERMINISTIC, vb.FAILED, vb.UNAVAILABLE, vb.UNVERIFIED):
            self.assertFalse(second_candidate_worthwhile(st, candidates_so_far=1, max_candidates=2,
                                                         uncertainty=estimate_uncertainty(st))[0], st)
        self.assertFalse(reviewer_needed("low", ambiguous=False, has_constraints=False, status=vb.UNVERIFIED, independent_model=False)[0])
        self.assertTrue(reviewer_needed("high", ambiguous=False, has_constraints=False, status=vb.UNVERIFIED, independent_model=False)[0])
        self.assertFalse(reviewer_needed("high", ambiguous=False, has_constraints=True, status=vb.DETERMINISTIC, independent_model=False)[0])
        self.assertEqual(repair_or_abandon([5, 3], 2)[0], "repair")
        self.assertEqual(repair_or_abandon([3, 3, 3], 2)[0], "abandon")
        self.assertEqual(repair_or_abandon([3, 3], 2, signals=["oscillation"])[0], "escalate")
        self.assertFalse(more_reasoning_likely_helps([3, 3], ["circular"]))
        self.assertTrue(more_reasoning_likely_helps([5, 3], []))


class TestLoopSignalsChangeStrategy(unittest.TestCase):
    """Every SS8.3 pattern: detected, and answered by a concrete change of execution (not 'try harder')."""

    def expect(self, sigs, name, **effect):
        st = strategy_for(sigs, [], 3, available_tools=["fs_read", "python_exec", "calculator"], failing_tool="fs_read")
        self.assertEqual(st.name, name)
        for k, v in effect.items():
            self.assertEqual(st.effect.get(k), v, (name, k))
        self.assertTrue(st.effect)                                  # a real change, never empty
        return st

    def test_repeated_arguments(self):
        s = StagnationDetector()
        for _ in range(2):
            s.tool_call("fs_read", {"path": "a"}, "ok", "content")
        self.assertTrue(s.is_repeat("fs_read", {"path": "a"}))
        sig = s.tool_call("fs_read", {"path": "a"}, "ok", "content")
        self.expect(sig, "use_cached_result", use_cache=True)

    def test_repeated_failed_tool_calls(self):
        s = StagnationDetector()
        sig = []
        for i in range(3):
            sig = s.tool_call("fs_read", {"path": str(i)}, "error")
        st = self.expect(sig, "switch_tool")
        self.assertNotIn("fs_read", st.effect["active_tools"])
        self.assertIn("python_exec", st.effect["active_tools"])

    def test_identical_code_changes(self):
        s = StagnationDetector()
        self.assertEqual(s.edit("a.py", "x = 1\n"), [])
        sig = s.edit("a.py", "x = 1\n")
        self.assertEqual(sig[0].kind, "identical_edit")
        self.assertEqual(s.edit("a.py", "x = 2\n"), [])
        self.expect(sig, "inject_counterexample", counterexample=True)

    def test_circular_planning(self):
        s = StagnationDetector()
        plan = "My plan: 1. read the file carefully 2. find the failing function 3. fix the failing function 4. run the tests again"
        self.assertEqual(s.planning(plan), [])
        sig = s.planning(plan + " now")
        self.assertEqual(sig[0].kind, "circular_planning")
        self.expect(sig, "force_action", think=False, require_tool=True)

    def test_oscillation_between_incompatible_solutions(self):
        s = StagnationDetector()
        s.candidate({"a"}, set(), "A")
        s.candidate({"b"}, set(), "B")
        sig, _ = s.candidate({"c"}, set(), "A")
        self.assertIn("oscillation", [x.kind for x in sig])
        st = self.expect(sig, "enumerate", think=False)
        self.assertEqual(st.effect["active_tools"], ["python_exec", "calculator"])      # decide by computation

    def test_deliberation_without_action(self):
        s = StagnationDetector()
        self.assertEqual(s.turn(tool_calls=0, thinking_chars=3000), [])
        sig = s.turn(tool_calls=0, thinking_chars=3000)
        self.assertEqual(sig[0].kind, "deliberation_without_action")
        self.assertEqual(s.turn(tool_calls=1, thinking_chars=3000), [])
        self.expect(sig, "force_action", think=False)

    def test_rediscovering_established_facts(self):
        s = StagnationDetector()
        out = "The configuration file lists three services: alpha, beta and gamma, all enabled."
        self.assertEqual(s.observation("fs_read", {"path": "a"}, out), [])
        sig = s.observation("fs_read", {"path": "copy_of_a"}, out)
        self.assertEqual(sig[0].kind, "rediscovered_fact")
        self.expect(sig, "pin_facts", pin_facts=True)

    def test_revising_correct_work(self):
        s = StagnationDetector()
        s.candidate({"x"}, {"a", "b"}, "1")
        sig, _ = s.candidate({"b"}, {"a"}, "2")
        self.assertEqual(sig[0].kind, "revising_correct_work")
        self.expect(sig, "freeze_correct", restore_candidate=True)

    def test_premature_confidence(self):
        s = StagnationDetector()
        sig = s.confidence("I have verified all 24 cases and every case is correct.", vb.PARTIAL)
        self.assertEqual(sig[0].kind, "premature_confidence")
        self.assertEqual(s.confidence("I have verified all 24 cases.", vb.DETERMINISTIC), [])
        self.expect(sig, "escalate_verification", escalate=True)

    def test_repeated_arguments_in_reasoning_and_circular_messages(self):
        s = StagnationDetector()
        s.generation("same answer", "")
        sig = s.generation("same answer", "")
        self.assertEqual(sig[0].kind, "circular")
        self.expect(sig, "reframe")

    def test_each_signal_selects_a_distinct_mechanism_not_a_reminder(self):
        kinds = ["repeated_call", "failing_tool", "identical_edit", "circular_planning", "oscillation",
                 "deliberation_without_action", "rediscovered_fact", "revising_correct_work", "premature_confidence"]
        names = {k: strategy_for([k], [], 3).name for k in kinds}
        self.assertEqual(len(set(names.values())), 8)          # distinct mechanisms (force_action is shared by two signals)
        for k in kinds:
            self.assertTrue(strategy_for([k], [], 3).effect.get("message") or strategy_for([k], [], 3).effect)


class TestProgress(unittest.TestCase):
    def test_progress_is_measured_from_verified_requirements_only(self):
        reqs = {"deliverables:a": "A", "hard_constraints:b": "B"}
        pt = ProgressTracker(reqs)
        rep = vb.Report(1)
        rep.coverage = {"deliverables:a": "pass", "hard_constraints:b": "fail"}
        rep.traceability = {"deliverables:a": ["differential:0"], "hard_constraints:b": ["differential:1"]}
        pt.update(rep, 1)
        self.assertEqual(pt.objective_coverage(), 0.5)
        self.assertEqual(pt.status["hard_constraints:b"], "failing")
        self.assertEqual(pt.stop_condition()["reason"], "in_progress")
        rep2 = vb.Report(2)
        rep2.coverage = {"deliverables:a": "pass", "hard_constraints:b": "pass"}
        rep2.traceability = rep.traceability
        pt.update(rep2, 2)
        d = pt.to_dict()
        self.assertEqual(d["objective_coverage"], 1.0)
        self.assertEqual(d["stop_condition"]["reason"], "all_requirements_verified")
        self.assertEqual(d["remaining_work"]["requirements_remaining"], 0)
        self.assertTrue(all(v["evidence"] for v in d["requirements"].values()))
        # a pass with no evidence is not a milestone
        pt3 = ProgressTracker({"deliverables:a": "A"})
        r3 = vb.Report(1)
        r3.coverage = {"deliverables:a": "pass"}
        pt3.update(r3, 1)
        self.assertEqual(pt3.status["deliverables:a"], "unverified")
        self.assertEqual(pt3.stop_condition(budget_reason="iteration budget")["reason"], "budget_exhausted")


EXACT49 = {"solution_schema": {"type": "object", "required": ["answer"]}, "solution_instructions": "Submit {answer}.",
           "checks": [{"provider": "exact_answer", "spec": {"expected_code": "def expected():\n    return pow(7, 222, 1000)"},
                       "covers_objective": True}], "positive_examples": [{"answer": 49}], "negative_examples": [{"answer": 48}]}


class OrchBase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.cfg = Config(workspace=str(self.tmp / "ws"), data_dir=str(self.tmp / "d"), num_ctx=65536, reserve_output=4096,
                          reviewer=False)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def H(self, ad, trusted=False):
        h = (TrustedFixtureHarness if trusted else __import__("harness.orchestrator", fromlist=["Harness"]).Harness)(
            self.cfg, adapter=ad, approver=deny_all)
        self.addCleanup(h.close)
        return h


class TestEfficiency(OrchBase):
    def test_trivial_requests_cost_exactly_one_model_call(self):
        for text, mode in (("hello", None), ("What is the capital of France?", None), ("what is 17*23?", None)):
            ad = ScriptedAdapter(self.cfg, solve=["391"])
            h = self.H(ad)
            out = h.ask(h.store.new_session(), text)
            self.assertEqual([c["purpose"] for c in ad.calls], ["solve"], text)       # no classifier/contract/plan/review
            self.assertTrue(out.status.startswith("completed"), text)

    def test_hard_task_still_gets_planning(self):
        ad = ScriptedAdapter(self.cfg, plan=[json.dumps(EXACT49)], solve=[
            {"tool_calls": [("submit_solution", {"solution": {"answer": 49}})]}, "The answer is 49."])
        h = self.H(ad, trusted=True)
        out = h.ask(h.store.new_session(), "/mode verify_first 7^222 mod 1000")
        purposes = [c["purpose"] for c in ad.calls]
        self.assertIn("contract", purposes)
        self.assertIn("plan", purposes)
        self.assertEqual(out.verification_status, vb.DETERMINISTIC)
        self.assertNotIn("review", purposes)                 # proved deterministically: no reviewer call
        self.assertEqual(purposes.count("solve"), 2)         # one candidate only: no second candidate when proved
        self.assertEqual(out.verification_outcome, vb.OUTCOME_VERIFIED)
        p = out.metrics["progress"]
        self.assertIn("objective_coverage", p)
        self.assertEqual(out.metrics["allocation"]["execution_mode"], "deterministic_verification")


PLAN_PROP = {"solution_schema": {"type": "object", "required": ["code"]}, "solution_instructions": "Submit {code}.",
             "checks": [{"provider": "property_based", "spec": PROP, "covers_objective": True}],
             "positive_examples": [GOOD_TOTAL], "negative_examples": [BAD_TOTAL]}


class TestCounterexampleRepair(OrchBase):
    def test_minimal_counterexample_is_fed_back_and_repair_succeeds(self):
        ad = ScriptedAdapter(self.cfg, plan=[json.dumps(PLAN_PROP)], solve=[
            {"tool_calls": [("submit_solution", {"solution": BAD_TOTAL})]}, "Here is total().",
            {"tool_calls": [("submit_solution", {"solution": GOOD_TOTAL})]}, "Fixed total()."])
        h = self.H(ad, trusted=True)
        out = h.ask(h.store.new_session(), "/mode verify_first /profile speed write total(xs) returning the sum of a list")
        repair = [m["content"] for c in ad.calls for m in c["messages"] if "HARNESS VERIFICATION FAILED" in (m.get("content") or "")]
        self.assertTrue(repair)
        self.assertIn("MINIMAL COUNTEREXAMPLE", repair[0])
        self.assertIn("[[50]]", repair[0])
        self.assertNotIn("def prop(", " ".join(m.get("content") or "" for c in ad.calls if c["purpose"] == "solve" for m in c["messages"]))
        self.assertEqual(out.report.version if hasattr(out.report, "version") else out.report.candidate_version, 2)


class TestObjectivePreservation(OrchBase):
    REQUEST = "/mode tools Write one greeting. It must not contain the letter e. It must be exactly one word."
    C1 = "It must not contain the letter e"

    def forgetful_contract(self):
        return json.dumps({"objective": "greet", "deliverables": [], "hard_constraints": [], "acceptance_tests": [],
                           "assumptions": [], "task_kind": "writing", "complexity": "standard", "output_format": "text"})

    def test_forgotten_constraint_is_readded_listed_and_never_reported_as_success(self):
        ad = ScriptedAdapter(self.cfg, contract=[self.forgetful_contract()], solve=["Hello"])
        h = self.H(ad)
        out = h.ask(h.store.new_session(), self.REQUEST)
        texts = [c["text"] for c in out.constraints]
        self.assertIn(self.C1, texts)
        self.assertTrue(any("exactly one word" in t for t in texts))
        self.assertTrue(all(c["status"] == objective.UNVERIFIED for c in out.constraints))
        self.assertNotEqual(out.status, "completed")
        self.assertNotEqual(out.verification_status, vb.DETERMINISTIC)
        self.assertEqual(out.contract["harness_added_constraints"][0], texts[0])
        self.assertIn("Constraint ?? unverified", out.render())

    def test_violated_constraint_fails_the_outcome(self):
        plan = {"solution_schema": {"type": "object"}, "solution_instructions": "Submit {answer}.",
                "checks": [{"provider": "acceptance", "criterion": self.C1, "covers_objective": True,
                            "spec": {"predicates": [{"criterion": self.C1, "code":
                                     "def check(solution, answer_text):\n    t = (solution or {}).get('answer', answer_text)\n    return 'e' not in t.lower() or 'contains e'"}]}}],
                "positive_examples": [{"answer": "Hi"}], "negative_examples": [{"answer": "Hello"}]}
        ad = ScriptedAdapter(self.cfg, contract=[self.forgetful_contract()], plan=[json.dumps(plan)], solve=[
            {"tool_calls": [("submit_solution", {"solution": {"answer": "Hello"}})]}, "Hello"] * 4)
        h = self.H(ad, trusted=True)
        out = h.ask(h.store.new_session(), self.REQUEST.replace("/mode tools", "/mode verify_first /profile speed"))
        by = {c["text"]: c["status"] for c in out.constraints}
        self.assertEqual(by[self.C1], objective.VIOLATED)
        self.assertEqual(out.status, "failed_verification")
        self.assertEqual(out.verification_outcome, vb.OUTCOME_FAILED)
        self.assertIn("VIOLATED", " ".join(out.notes))

    def test_satisfied_constraint_is_listed_as_satisfied(self):
        plan = {"solution_schema": {"type": "object"}, "solution_instructions": "Submit {answer}.",
                "checks": [{"provider": "acceptance", "criterion": self.C1, "covers_objective": True,
                            "spec": {"predicates": [{"criterion": self.C1, "code":
                                     "def check(solution, answer_text):\n    t = (solution or {}).get('answer', answer_text)\n    return 'e' not in t.lower() or 'contains e'"}]}}],
                "positive_examples": [{"answer": "Hi"}], "negative_examples": [{"answer": "Hello"}]}
        ad = ScriptedAdapter(self.cfg, contract=[self.forgetful_contract()], plan=[json.dumps(plan)], solve=[
            {"tool_calls": [("submit_solution", {"solution": {"answer": "Hi"}})]}, "Hi"])
        h = self.H(ad, trusted=True)
        out = h.ask(h.store.new_session(), self.REQUEST.replace("/mode tools", "/mode verify_first /profile speed"))
        by = {c["text"]: c["status"] for c in out.constraints}
        self.assertEqual(by[self.C1], objective.SATISFIED)
        self.assertEqual(by["It must be exactly one word"], objective.UNVERIFIED)          # uncovered: cannot be "verified"
        self.assertNotEqual(out.verification_status, vb.DETERMINISTIC)
        self.assertEqual(out.status, "completed_unverified")


class TestLoopIntegration(OrchBase):
    def test_failing_tool_is_removed_from_the_task(self):
        solve = [{"tool_calls": [("fs_read", {"path": f"missing{i}.txt"})]} for i in range(3)] + ["Could not read it."]
        ad = ScriptedAdapter(self.cfg, solve=solve)
        h = self.H(ad)
        events = []
        h.ask(h.store.new_session(), "/mode tools read the file", on_event=lambda k, d: events.append((k, d)))
        imm = [d for k, d in events if k == "strategy" and d.get("immediate")]
        self.assertTrue(any(d["strategy"] == "switch_tool" for d in imm))
        last_tools = [t["function"]["name"] for t in (ad.calls[-1]["tools"] or [])]
        self.assertNotIn("fs_read", last_tools)                     # the tool set really changed
        self.assertIn("python_exec", last_tools)

    def test_third_identical_read_is_served_from_cache(self):
        ws = self.tmp / "ws"
        ws.mkdir(parents=True, exist_ok=True)
        (ws / "a.txt").write_text("hello world, long enough content to be a fact " * 3)
        solve = [{"tool_calls": [("fs_read", {"path": "a.txt"})]} for _ in range(3)] + ["done reading"]
        ad = ScriptedAdapter(self.cfg, solve=solve)
        h = self.H(ad)
        h.ask(h.store.new_session(), "/mode tools read a.txt")
        tool_msgs = [m["content"] for m in ad.calls[-1]["messages"] if m["role"] == "tool"]
        self.assertTrue(any("cached result" in m for m in tool_msgs))
        self.assertEqual(len(h.store.task_tool_calls(h.store.db.execute("SELECT id FROM tasks").fetchone()["id"])), 2)


if __name__ == "__main__":
    unittest.main()
