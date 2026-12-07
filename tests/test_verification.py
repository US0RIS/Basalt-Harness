import copy
import json
import shutil
import sys
import tempfile
import unittest
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from fakes import ScriptedAdapter  # noqa: E402

from harness.coin import reference_tree  # noqa: E402
from harness.config import Config  # noqa: E402
from harness.orchestrator import Harness  # noqa: E402
from harness.permissions import deny_all  # noqa: E402
from harness.sandbox import ExecSpec, SandboxManager  # noqa: E402
from harness.store import Store  # noqa: E402
from harness.verification import base as vb  # noqa: E402
from harness.verification.engine import VerificationEngine, mutate  # noqa: E402
from harness.verification.providers import REGISTRY, validate_schema  # noqa: E402

# ------------------------------------------------------------------ the coin problem, in the GENERIC tree format
COIN_SPEC = {
    "hypotheses_code": "def hypotheses():\n    return [[c, k] for c in range(1, 13) for k in ('heavy', 'light')]",
    "outcome_code": ("def outcome(test, h):\n    left, right = test\n    c, k = h\n    d = 1 if k == 'heavy' else -1\n"
                     "    wl = d if c in left else 0\n    wr = d if c in right else 0\n"
                     "    return 'left_heavy' if wl > wr else 'right_heavy' if wr > wl else 'balanced'"),
    "expected_code": "def expected(h):\n    return {'coin': h[0], 'kind': h[1]}",
    "max_depth": 3, "outcomes": ["left_heavy", "balanced", "right_heavy"]}
COIN_PLAN = {"solution_schema": {"type": "object", "required": ["tree"]},
             "solution_instructions": "Submit {tree, table}.",
             "checks": [{"provider": "decision_tree", "spec": COIN_SPEC, "covers_objective": True,
                         "criterion": "every coin/kind identified within 3 weighings"}],
             "positive_examples": [], "negative_examples": [{"tree": {"conclusion": {"coin": 1, "kind": "heavy"}}}]}


def generic(n):
    if "weigh" in n:
        return {"test": n["weigh"], "branches": {k: generic(n[k]) for k in ("left_heavy", "balanced", "right_heavy")}}
    return {"impossible": True} if n.get("impossible") else {"conclusion": {"coin": n["coin"], "kind": n["kind"]}}


def resolution_table(tree):
    rows = []
    for c in range(1, 13):
        for k in ("heavy", "light"):
            node, path = tree, []
            while "test" in node:
                l, r = node["test"]
                d = 1 if k == "heavy" else -1
                wl, wr = (d if c in l else 0), (d if c in r else 0)
                o = "left_heavy" if wl > wr else "right_heavy" if wr > wl else "balanced"
                path.append(o)
                node = node["branches"][o]
            rows.append({"hypothesis": [c, k], "path": path, "conclusion": node.get("conclusion")})
    return rows


def qwen4_faulty_solution():
    """The observed Qwen4 failure: correct strategy and correct verification table, but after the first weighing shows
    the RIGHT side heavier, the two outer branches of the second weighing are reversed in the tree."""
    good = generic(reference_tree())
    table = resolution_table(good)
    bad = copy.deepcopy(good)
    br = bad["branches"]["right_heavy"]["branches"]
    br["left_heavy"], br["right_heavy"] = br["right_heavy"], br["left_heavy"]
    return {"tree": bad, "table": table}, {"tree": good, "table": table}


class Env(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.store = Store(self.tmp / "d")
        from harness.sandbox import NativeProvider
        prov = NativeProvider(self.tmp / "d", {})  # trusted fixed provider fixtures; isolation tested separately

        def execute(program, timeout):
            rd = self.tmp / "v" / uuid.uuid4().hex
            return prov.run(ExecSpec("python", program, rd, self.tmp, timeout_s=timeout, memory_mb=2048))
        self.execute = execute
        self.engine = VerificationEngine(self.store, execute, self.tmp, mutation_tests=6)

    def tearDown(self):
        self.store.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def ctx(self, solution, answer="", mode="verify_first", calls=None):
        return vb.VerifyContext("t", {}, answer, solution, calls or [], self.store, self.execute, self.tmp, mode)

    def run_provider(self, name, spec, solution, answer=""):
        return REGISTRY[name].run(spec, solution, self.ctx(solution, answer), name)


class TestProviders(Env):
    def status(self, checks):
        return "fail" if any(c.status == "fail" for c in checks) else ("unavailable" if any(
            c.status == "unavailable" for c in checks) else "pass")

    def test_exact_answer(self):
        spec = {"expected_code": "def expected():\n    return sum(i*i for i in range(1000)) % 9973"}
        self.assertEqual(self.status(self.run_provider("exact_answer", spec, {"answer": 4571})), "pass")
        self.assertEqual(self.status(self.run_provider("exact_answer", spec, {"answer": 4570})), "fail")
        self.assertEqual(self.status(self.run_provider("exact_answer", spec, {"answer": "4,571"})), "pass")

    def test_constraint_optimality_and_uniqueness(self):
        spec = {"variables": {"x": {"range": [0, 10]}, "y": {"range": [0, 10]}},
                "constraints": ["x + y <= 10", "x - y >= 2"], "objective": {"expr": "3*x + 2*y", "sense": "max"}}
        self.assertEqual(self.status(self.run_provider("constraint_satisfaction", spec, {"assignment": {"x": 10, "y": 0}})), "pass")
        c = self.run_provider("constraint_satisfaction", spec, {"assignment": {"x": 6, "y": 4}})
        self.assertIn("not optimal", c[0].detail)
        c = self.run_provider("constraint_satisfaction", spec, {"assignment": {"x": 2, "y": 4}})
        self.assertIn("constraint violated", c[0].detail)

    def test_graph_path(self):
        spec = {"edges": [["A", "B", 1], ["B", "C", 1], ["A", "C", 5]], "source": "A", "target": "C"}
        self.assertEqual(self.status(self.run_provider("graph_path", spec, {"path": ["A", "B", "C"], "cost": 2})), "pass")
        c = self.run_provider("graph_path", spec, {"path": ["A", "C"], "cost": 5})
        self.assertIn("not shortest", c[0].detail)
        c = self.run_provider("graph_path", spec, {"path": ["A", "B", "C"], "cost": 3})
        self.assertIn("claimed cost", c[0].detail)
        c = self.run_provider("graph_path", spec, {"path": ["A", "D", "C"]})
        self.assertIn("does not exist", c[0].detail)

    def test_schedule(self):
        spec = {"tasks": [{"id": "a", "duration": 2, "resources": {"crew": 1}},
                          {"id": "b", "duration": 2, "resources": {"crew": 1}},
                          {"id": "c", "duration": 1, "deps": ["a", "b"], "resources": {"crew": 1}}],
                "capacity": {"crew": 1}, "objective": "min_makespan"}
        c = self.run_provider("schedule", spec, {"start": {"a": 0, "b": 0, "c": 2}})
        self.assertIn("over capacity", c[0].detail)
        c = self.run_provider("schedule", spec, {"start": {"a": 0, "b": 2, "c": 4}, "makespan": 5})
        self.assertEqual(c[0].status, "pass")
        self.assertIn("optimal", c[0].detail)
        c = self.run_provider("schedule", spec, {"start": {"a": 0, "b": 2, "c": 3}})
        self.assertIn("before dependency", c[0].detail)

    def test_json_schema(self):
        s = {"type": "object", "required": ["n"], "properties": {"n": {"type": "integer", "minimum": 1},
                                                                 "tags": {"type": "array", "uniqueItems": True}},
             "additionalProperties": False}
        self.assertEqual(validate_schema(s, {"n": 2, "tags": ["a"]}), [])
        self.assertTrue(validate_schema(s, {"n": 0}))
        self.assertTrue(validate_schema(s, {"n": 1, "tags": ["a", "a"]}))
        self.assertTrue(validate_schema(s, {"n": 1, "x": 1}))
        self.assertTrue(validate_schema({"oneOf": [{"type": "string"}, {"type": "integer"}]}, 1.5))

    def test_code_tests_functional(self):
        spec = {"entrypoint": "add", "tests": ["assert add(1, 2) == 3", "assert add(-1, 1) == 0"]}
        self.assertEqual(self.status(self.run_provider("code_tests", spec, {"code": "def add(a, b):\n    return a + b"})), "pass")
        c = self.run_provider("code_tests", spec, {"code": "def add(a, b):\n    return a + b + (a < 0)"})
        self.assertIn("FAILED assert add(-1, 1) == 0", c[0].detail)
        c = self.run_provider("code_tests", spec, {"code": "def nope(): pass"})
        self.assertIn("not defined", c[0].detail)

    def test_code_from_answer_block(self):
        spec = {"entrypoint": "f", "tests": ["assert f(2) == 4"]}
        c = REGISTRY["code_tests"].run(spec, None, self.ctx(None, "Here:\n```python\ndef f(x):\n    return x*2\n```"), "c")
        self.assertEqual(c[0].status, "pass")

    def test_property_and_differential(self):
        prop = {"entrypoint": "srt", "generator_code": "def gen(rng):\n    return ([rng.randint(-9, 9) for _ in range(rng.randint(0, 8))],)",
                "property_code": "def prop(args, result):\n    return result == sorted(args[0]) or f'got {result}'", "n": 200}
        good = {"code": "def srt(xs):\n    return sorted(xs)"}
        bad = {"code": "def srt(xs):\n    return sorted(set(xs))"}
        self.assertEqual(self.status(self.run_provider("property_based", prop, good)), "pass")
        c = self.run_provider("property_based", prop, bad)
        self.assertIn("counterexample", c[0].detail)
        diff = {"entrypoint": "srt", "reference_code": "def reference(xs):\n    return sorted(xs)",
                "generator_code": prop["generator_code"], "n": 200}
        self.assertIn("candidate", self.run_provider("differential", diff, bad)[0].detail)

    def test_reconcile_symbolic_acceptance_dynamic_enumeration(self):
        rec = {"expected_code": "def expected():\n    return [{'k': 'a', 'v': 1.0}, {'k': 'b', 'v': 2.0}]"}
        self.assertEqual(self.status(self.run_provider("data_reconcile", rec, {"rows": [{"k": "b", "v": 2}, {"k": "a", "v": 1}]})), "pass")
        self.assertIn("missing row", self.run_provider("data_reconcile", rec, {"rows": [{"k": "a", "v": 1}]})[0].detail)
        sym = {"equations": ["x**2 - 5*x + 6 = 0"], "variables": ["x"]}
        st = self.status(self.run_provider("symbolic", sym, {"roots": [2, 3]}))
        self.assertIn(st, ("pass", "unavailable"))
        if st == "pass":
            self.assertIn("missing roots", self.run_provider("symbolic", sym, {"roots": [2]})[0].detail)
        acc = {"predicates": [{"criterion": "under 10 words", "code": "def check(s, a):\n    return len(a.split()) < 10"}]}
        self.assertEqual(self.status(self.run_provider("acceptance", acc, {}, "short answer")), "pass")
        self.assertEqual(self.status(self.run_provider("acceptance", acc, {}, "w " * 20)), "fail")
        dyn = {"verify_code": "def verify(s, a):\n    return [] if s.get('n', 0) % 7 == 0 else ['n must be a multiple of 7']"}
        self.assertEqual(self.status(self.run_provider("dynamic", dyn, {"n": 14})), "pass")
        self.assertEqual(self.status(self.run_provider("dynamic", dyn, {"n": 15})), "fail")
        en = {"states_code": "def states():\n    yield from range(10)",
              "check_code": "def check(sol, s):\n    return None if sol['f'][s] == s*s else f'wrong at {s}'"}
        self.assertEqual(self.status(self.run_provider("finite_enumeration", en, {"f": [i * i for i in range(10)]})), "pass")
        c = self.run_provider("finite_enumeration", en, {"f": [i * i for i in range(9)] + [80]})
        self.assertIn("wrong at 9", c[0].detail)

    def test_verifier_code_is_sandboxed_not_trusted(self):
        hostile = {"expected_code": "def expected():\n    return open('/etc/passwd').read()"}
        from harness.sandbox import RestrictedProvider
        provider = RestrictedProvider(self.tmp / "d", {})
        def restricted(program, timeout):
            return provider.run(ExecSpec("python", program, self.tmp / "security-probe", self.tmp, timeout_s=timeout))
        ctx = self.ctx({"answer": "x"})
        ctx.execute = restricted
        c = REGISTRY["exact_answer"].run(hostile, {"answer": "x"}, ctx, "exact_answer")
        self.assertIn(c[0].status, ("fail", "unavailable"))
        self.assertNotIn("root:", c[0].detail)

    def test_citations(self):
        eid = self.store.add_evidence("t", "web", "http://x", "The bridge opened in 1932 after delays.", "untrusted")
        ok = REGISTRY["citations"].run({}, None, self.ctx(None, f'It "opened in 1932 after delays" [{eid}].'), "cit")
        self.assertTrue(any(c.status == "pass" for c in ok))
        bad = REGISTRY["citations"].run({}, None, self.ctx(None, f'It "opened in 1933" [{eid}] and [Eabcdef].'), "cit")
        self.assertEqual(sum(1 for c in bad if c.status == "fail"), 2)

    def test_mutations_change_solution(self):
        sol, _ = qwen4_faulty_solution()
        ms = mutate(sol, 6)
        self.assertTrue(ms)
        self.assertTrue(all(m != sol for m in ms))


class TestEngine(Env):
    def test_plan_validation_rejects_bad_checks(self):
        plan = {"checks": [{"provider": "exact_answer", "spec": {"expected_code": "def expected():\n    return 5"}},
                           {"provider": "exact_answer", "spec": {"expected_code": "def expected():\n    return 6"}},
                           {"provider": "nonexistent", "spec": {}}],
                "positive_examples": [{"answer": 5}], "negative_examples": [{"answer": 4}]}
        val = self.engine.validate_plan(plan, {}, "t")
        self.assertEqual([c["valid"] for c in val["checks"]], [True, False, False])
        self.assertEqual(val["negatives_uncaught"], [])
        weak = {"checks": [{"provider": "dynamic", "spec": {"verify_code": "def verify(s, a):\n    return []"}}],
                "negative_examples": [{"answer": 4}]}
        self.assertEqual(self.engine.validate_plan(weak, {}, "t")["negatives_uncaught"], [0])

    def test_weak_verifier_not_counted_as_proof(self):
        plan = {"checks": [{"provider": "dynamic", "spec": {"verify_code": "def verify(s, a):\n    return []"},
                            "covers_objective": True}]}
        rep = self.engine.verify(self.ctx({"answer": 3, "x": [1, 2]}, "3"), 1, plan)
        self.assertEqual(rep.status, vb.PARTIAL)
        self.assertTrue(any("too weak" in n for n in rep.notes))

    def test_coin_regression_detected_by_general_engine(self):
        bad, good = qwen4_faulty_solution()
        claim = "Final decision tree below. All 24 states are correctly resolved in three weighings."
        rep = self.engine.verify(self.ctx(bad, claim), 1, COIN_PLAN)
        self.assertEqual(rep.status, vb.FAILED)
        tree_check = next(c for c in rep.checks if c.check_id == "decision_tree:0")
        failing = [f for f in tree_check.failures if f.startswith("hypothesis")]
        self.assertEqual(len(failing), 5)    # 1L, 2L, 3L, 5H, 6H go through the reversed branches
        self.assertTrue(any("[1, 'light']" in f for f in failing))
        self.assertTrue(any("CONTRADICTION" in f for f in tree_check.failures))   # table disagrees with tree
        self.assertTrue(any(c.check_id == "claim:overclaim" and c.status == "fail" for c in rep.checks))
        ok = self.engine.verify(self.ctx(good, "Here is the tree."), 2, COIN_PLAN)
        self.assertEqual(ok.status, vb.DETERMINISTIC, ok.to_dict())


class TestOrchestratorVerification(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.cfg = Config(workspace=str(self.tmp / "ws"), data_dir=str(self.tmp / "d"), num_ctx=65536, reserve_output=4096,
                          reviewer=False)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def harness(self, ad):
        from tests.fakes import TrustedFixtureHarness
        h = TrustedFixtureHarness(self.cfg, adapter=ad, approver=deny_all)
        self.addCleanup(h.close)
        return h

    def test_coin_regression_end_to_end_requires_repair(self):
        bad, good = qwen4_faulty_solution()
        ad = ScriptedAdapter(self.cfg, plan=[json.dumps(COIN_PLAN)], solve=[
            {"tool_calls": [("submit_solution", {"solution": bad})]},
            "Here is the decision tree. All 24 states are correctly resolved in at most three weighings.",
            {"tool_calls": [("submit_solution", {"solution": good})]},
            "Corrected: in the right-heavy branch the second weighing's outer branches were reversed. Fixed tree submitted."])
        h = self.harness(ad)
        out = h.ask(h.store.new_session(), "/mode verify_first Solve the 12-coin counterfeit problem with a decision tree.")
        self.assertEqual(out.verification_status, vb.DETERMINISTIC, out.render())
        self.assertEqual(out.status, "completed")
        repair = [m["content"] for c in ad.calls for m in c["messages"] if "HARNESS VERIFICATION FAILED" in m.get("content", "")]
        self.assertTrue(repair)
        self.assertIn("[1, 'light']", repair[0])           # concrete failing state handed back to the solver
        self.assertIn("CONTRADICTION", repair[0])
        self.assertIn("Weigh", out.render().replace("Test", "Weigh"))   # final rendering derived from the validated tree
        self.assertTrue(out.rendered_solution)
        # The solver never saw the verifier code.
        solver_text = " ".join(m.get("content") or "" for c in ad.calls if c["purpose"] == "solve" for m in c["messages"])
        self.assertNotIn("def outcome(test, h)", solver_text)

    def test_unrepaired_failure_is_reported_not_hidden(self):
        bad, _ = qwen4_faulty_solution()
        ad = ScriptedAdapter(self.cfg, plan=[json.dumps(COIN_PLAN)], solve=[
            {"tool_calls": [("submit_solution", {"solution": bad})]}] + ["All 24 states verified."] * 12)
        h = self.harness(ad)
        out = h.ask(h.store.new_session(), "/mode verify_first /profile speed Solve the 12-coin problem.")
        self.assertEqual(out.status, "failed_verification")
        r = out.render()
        self.assertIn("Verification failed", r)
        self.assertIn("NOT verified", r)
        self.assertFalse(out.rendered_solution)

    def test_frozen_plan_cannot_be_altered(self):
        ad = ScriptedAdapter(self.cfg, plan=[json.dumps(COIN_PLAN)], solve=["x"])
        h = self.harness(ad)
        st = h.store
        st.save_verifier("tid", COIN_PLAN, {})
        with st.lock:
            st.db.execute("UPDATE verifiers SET plan=? WHERE task_id='tid'", (json.dumps({"checks": []}),))
        with self.assertRaises(RuntimeError):
            st.verifier("tid")

    def test_missing_structured_solution_prompted_then_extracted(self):
        plan = {"solution_schema": {"type": "object", "required": ["answer"]}, "solution_instructions": "Submit {answer}.",
                "checks": [{"provider": "exact_answer", "spec": {"expected_code": "def expected():\n    return 4571"},
                            "covers_objective": True}],
                "positive_examples": [{"answer": 4571}], "negative_examples": [{"answer": 4570}]}
        ad = ScriptedAdapter(self.cfg, plan=[json.dumps(plan)], solve=[
            "It is 4571.", 'The answer is 4571.\n```json\n{"answer": 4571}\n```'])
        h = self.harness(ad)
        out = h.ask(h.store.new_session(), "/mode verify_first what is sum(i*i for i<1000) mod 9973")
        self.assertEqual(out.verification_status, vb.DETERMINISTIC, out.render())
        nudges = [m["content"] for c in ad.calls for m in c["messages"] if "not called submit_solution" in (m.get("content") or "")]
        self.assertTrue(nudges)

    def test_prose_contradicting_solution_fails(self):
        plan = {"solution_schema": {"type": "object"}, "solution_instructions": "Submit {answer}.",
                "checks": [{"provider": "exact_answer", "spec": {"expected_code": "def expected():\n    return 49"},
                            "covers_objective": True}], "negative_examples": [{"answer": 48}]}
        ad = ScriptedAdapter(self.cfg, plan=[json.dumps(plan)], solve=[
            {"tool_calls": [("submit_solution", {"solution": {"answer": 49}})]}, "The answer is 47.",
            "The answer is 49."])
        h = self.harness(ad)
        out = h.ask(h.store.new_session(), "/mode verify_first 7^222 mod 1000")
        self.assertEqual(out.verification_status, vb.DETERMINISTIC)
        first = h.store.db.execute("SELECT check_id, status FROM verifications WHERE candidate_version=1 AND "
                                   "check_id='prose:answer'").fetchone()
        self.assertEqual(first["status"], "fail")


if __name__ == "__main__":
    unittest.main()
