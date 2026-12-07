"""Additional SS7 verifiers: metamorphic testing, exhaustive enumeration of bounded problems, constraint solving (z3 when
installed, otherwise the stdlib backtracking solver in genlib), and numerical tolerance handling.

Executed providers run model-authored verifier logic ONLY inside the sandbox program built by providers.build_program.
Candidate code runs in a child interpreter (genlib.CandidateProcess), never in the same interpreter as the oracle.
"""
from __future__ import annotations

import math
from typing import Any

from .base import DET, Check
from .providers import CAND_EPILOGUE, CAND_PRELUDE, CodeTests, ExecutedProvider, Provider, register


@register
class Metamorphic(ExecutedProvider):
    name = "metamorphic"
    summary = ("Metamorphic testing when no oracle exists: transform an input, call the candidate on both, and check a "
               "relation between the two outputs (e.g. sorting a permuted list gives the same result; f(x+c)=f(x)+c).")
    spec_help = ('{"entrypoint": "f", "generators": [{"type":"list","of":{"type":"int","min":-9,"max":9},"max_len":6}], '
                 '"relations": [{"name": "permutation invariance", "transform_code": "def transform(args):\\n    return [list(reversed(args[0]))]", '
                 '"relation_code": "def relation(args, out, args2, out2):\\n    return out == out2 or \\"outputs differ\\""}], "n": 150, "seed": 1}')
    solution_help = '{"code": "full source code"}'
    code_keys = ()
    optional_code_keys = ("generator_code",)
    body = CAND_PRELUDE + """
    rels = []
    for r in SPEC.get("relations", []):
        env = {"math": math, "json": json, "itertools": itertools, "copy": copy}
        exec(r["transform_code"], env)
        exec(r["relation_code"], env)
        rels.append((r.get("name", "relation"), env["transform"], env["relation"]))
    if not rels:
        out["unavailable"] = "no metamorphic relations supplied"
        cand.close()
        return
    def _bad(args, want_reason=False):
        o1 = _ask(args)
        for name, tf, rel in rels:
            try:
                args2 = tf(copy.deepcopy(args))
            except Exception as e:
                continue
            o2 = _ask(args2)
            try:
                r = rel(args, o1, args2, o2)
            except Exception as e:
                r = f"relation raised {type(e).__name__}: {e}"
            if r is not True and r is not None:
                why = f"{name}: f({args!r})={o1!r} but f({args2!r})={o2!r}: {r}"
                return why if want_reason else True
        return None if want_reason else False
    ncases = nadv = 0
    for src, args in _cases():
        ncases += 1
        nadv += src == "adversarial"
        if _bad(args):
            _report(args, _ask(args), _bad(args, True), src, _bad)
            break
""" + CAND_EPILOGUE

    def required_keys(self, spec):
        return ("relations",) if (spec.get("generators") or spec.get("generator_code")) else ("relations", "generators")

    def prepare(self, spec, solution, ctx):
        return CodeTests.prepare(self, spec, solution, ctx)


@register
class ExhaustiveEquivalence(ExecutedProvider):
    name = "exhaustive"
    summary = ("Exhaustive enumeration for BOUNDED problems: run the candidate on every point of a finite input domain "
               "and compare with a reference (or check each result). If the domain is too large the check is "
               "unavailable rather than silently sampled.")
    spec_help = ('{"entrypoint": "f", "generators": [{"type":"int","min":0,"max":30}, {"type":"bool"}], '
                 '"reference_code": "def reference(*args): ..." OR "check_code": "def check(args, result):\\n    return True or \\"why\\"", '
                 '"cap": 200000}')
    solution_help = '{"code": "full source code"}'
    code_keys = ()
    optional_code_keys = ("reference_code", "check_code")
    body = """
    code = SOLUTION.get("code") if isinstance(SOLUTION, dict) else SOLUTION
    if not code:
        out["failures"].append("no code submitted")
        return
    descs = SPEC.get("generators") or []
    it, total = enumerate_args(descs, int(SPEC.get("cap", 200000)))
    if it is None:
        out["unavailable"] = "not a bounded problem: " + str(total)
        return
    cand = Candidate(code, SPEC["entrypoint"], float(SPEC.get("call_timeout_s", 5)))
    out["stats"]["isolated"] = cand.isolated
    if not cand.isolated:
        out["unavailable"] = cand.start_error
        cand.close()
        return
    if cand.load_error:
        out["failures"].append("code fails to load: " + str(cand.load_error))
        cand.close()
        return
    n = 0
    for args in it:
        n += 1
        status, value = cand.call(copy.deepcopy(args))
        if status in ("timeout", "error", "unavailable"):
            cand.close()
            raise CandidateInterrupted(status, value, args)
        res = as_result(status, value)
        if "reference" in globals():
            try:
                exp = ("ok", reference(*copy.deepcopy(args)))
            except Exception as e:
                exp = ("raise", type(e).__name__)
            got = ("raise", res.name) if isinstance(res, Raised) else ("ok", res)
            bad = None if (got[0] == exp[0] and (got[0] == "raise" or _eq(_norm(got[1]), _norm(exp[1])))) else f"candidate {got!r} vs reference {exp!r}"
        else:
            r = check(args, res)
            bad = None if r is True or r is None else str(r)
        if bad:
            out["failures"].append(f"input {args!r}: {bad}")
            out.setdefault("counterexample", {"args": args, "reason": bad, "minimal": True, "source": "exhaustive"})
            if len(out["failures"]) >= 3:
                break
    out["stats"].update(states=n, domain=total, exhaustive=(n == total), failing=len(out["failures"]), seed=0)
    cand.close()
    """

    def required_keys(self, spec):
        return () if (spec.get("reference_code") or spec.get("check_code")) else ("reference_code",)

    def prepare(self, spec, solution, ctx):
        return CodeTests.prepare(self, spec, solution, ctx)


@register
class ConstraintSolver(ExecutedProvider):
    name = "constraint_solver"
    summary = ("Decide satisfiability / count / uniqueness / optimality of integer constraints. Exhaustive stdlib backtracking "
               "for small spaces; z3 (when installed) for large ones. Claims of 'unsatisfiable' are refuted with a witness.")
    spec_help = ('{"variables": {"x": {"range": [0, 9]}, "y": [1,2,3]}, "constraints": ["x + y == 10", "x != y"], '
                 '"query": "assignment" | "unsat" | "count" | "optimal", "objective": {"expr": "x*y", "sense": "max"}, '
                 '"backend": "auto" | "z3" | "backtracking"}')
    solution_help = ('query assignment/optimal: {"assignment": {"x": 3, "y": 7}}; query unsat: {"answer": true if NO solution exists}; '
                     'query count: {"answer": number of solutions}')
    code_keys = ()
    body = """
    doms = {}
    for k, v in SPEC["variables"].items():
        doms[k] = list(range(v["range"][0], v["range"][1] + 1)) if isinstance(v, dict) else list(v)
    cons = SPEC.get("constraints", [])
    query = SPEC.get("query", "assignment")
    backend = SPEC.get("backend", "auto")
    obj = SPEC.get("objective")
    space = 1
    for d in doms.values():
        space *= max(1, len(d))
    out["stats"]["space"] = space
    def _sat(a):
        bad = []
        for c in cons:
            try:
                if not eval(c, {"__builtins__": SAFE}, dict(a)):
                    bad.append(c)
            except Exception as e:
                bad.append(f"{c} (raised {type(e).__name__})")
        return bad
    def _z3_satisfiable():
        import z3
        if not all(isinstance(x, int) and not isinstance(x, bool) for d in doms.values() for x in d):
            raise ValueError("z3 path needs integer domains")
        Z = {k: z3.Int(k) for k in doms}
        s = z3.Solver()
        for k, d in doms.items():
            if d == list(range(min(d), max(d) + 1)):
                s.add(Z[k] >= min(d), Z[k] <= max(d))
            else:
                s.add(z3.Or(*[Z[k] == x for x in d]))
        env = {"__builtins__": {}, "And": z3.And, "Or": z3.Or, "Not": z3.Not, "Implies": z3.Implies, "If": z3.If,
               "Distinct": z3.Distinct, **Z}
        for c in cons:
            s.add(eval(c, env))
        r = s.check()
        if r == z3.unknown:
            raise ValueError("z3 returned unknown")
        if r == z3.sat:
            m = s.model()
            w = {k: m.eval(Z[k], model_completion=True).as_long() for k in doms}
            if _sat(w):
                raise ValueError("z3 witness disagrees with python semantics")
            return True, w
        return False, None
    def _decide():
        \"\"\"-> (satisfiable, witness, backend)\"\"\"
        if backend in ("z3", "auto") and (backend == "z3" or space > 5_000_000):
            try:
                sat, w = _z3_satisfiable()
                return sat, w, "z3"
            except ImportError:
                out["notes"].append("z3 not installed; using the stdlib backtracking solver")
            except Exception as e:
                out["notes"].append(f"z3 path unusable ({type(e).__name__}: {str(e)[:80]}); using backtracking")
        r = solve_csp(doms, cons, limit=1, node_limit=int(SPEC.get("node_limit", 3_000_000)))
        if not r["exhausted"] and not r["solutions"]:
            return None, None, "backtracking"
        return bool(r["solutions"]), (r["solutions"][0] if r["solutions"] else None), "backtracking"
    if query == "assignment" or query == "optimal":
        asg = SOLUTION.get("assignment", SOLUTION) if isinstance(SOLUTION, dict) else {}
        for k in doms:
            if k not in asg:
                out["failures"].append(f"variable {k} has no value")
            elif _norm(asg[k]) not in _norm(doms[k]):
                out["failures"].append(f"{k}={asg[k]!r} is outside its domain")
        if not out["failures"]:
            for c in _sat(asg):
                out["failures"].append(f"constraint violated: {c}")
        if not out["failures"] and (obj or query == "optimal" or SPEC.get("unique")):
            r = solve_csp(doms, cons, limit=2, node_limit=int(SPEC.get("node_limit", 3_000_000)),
                          objective=obj["expr"] if obj else None, sense=(obj or {}).get("sense", "max"))
            out["stats"]["backend"] = "backtracking"
            if not r["exhausted"]:
                out["unavailable"] = "search budget exhausted before optimality/uniqueness was established"
            else:
                if SPEC.get("unique") and r["count"] != 1:
                    out["failures"].append(f"the problem has {r['count']} solutions, not exactly one")
                if obj:
                    mine = eval(obj["expr"], {"__builtins__": SAFE}, dict(asg))
                    if not _eq(mine, r["best"]):
                        out["failures"].append(f"not optimal: objective {mine} but {r['best_a']} achieves {r['best']}")
                        out.setdefault("counterexample", {"assignment": r["best_a"], "reason": "strictly better assignment exists", "minimal": True})
        else:
            out["stats"]["backend"] = "evaluation"
    elif query == "unsat":
        claim = SOLUTION.get("answer") if isinstance(SOLUTION, dict) else SOLUTION
        sat, w, be = _decide()
        out["stats"]["backend"] = be
        if sat is None:
            out["unavailable"] = "search budget exhausted; satisfiability undecided"
        elif sat and claim is True:
            out["failures"].append(f"claimed unsatisfiable, but {w} satisfies every constraint")
            out["counterexample"] = {"assignment": w, "reason": "witness satisfies all constraints", "minimal": True}
        elif not sat and claim is not True:
            out["failures"].append("claimed satisfiable, but the constraints are unsatisfiable (proved by " + be + ")")
        elif claim not in (True, False):
            out["failures"].append("answer must be true (unsatisfiable) or false (satisfiable)")
    elif query == "count":
        claim = SOLUTION.get("answer") if isinstance(SOLUTION, dict) else SOLUTION
        r = solve_csp(doms, cons, limit=10**12, node_limit=int(SPEC.get("node_limit", 3_000_000)))
        out["stats"]["backend"] = "backtracking"
        if not r["exhausted"]:
            out["unavailable"] = "search budget exhausted before the solutions could be counted"
        elif claim != r["count"]:
            out["failures"].append(f"claimed {claim} solutions but exhaustive search found {r['count']}")
            out["counterexample"] = {"count": r["count"], "reason": "exhaustive count differs", "minimal": True}
    else:
        out["unavailable"] = f"unknown query {query!r}"
    out["stats"]["failing"] = len(out["failures"])
    """


def _walk(exp: Any, got: Any, rel: float, abs_: float, nan_equal: bool, path: str, errs: list, worst: list) -> None:
    if isinstance(exp, bool) or isinstance(got, bool) or isinstance(exp, str) or isinstance(got, str):
        if exp != got:
            errs.append(f"{path}: expected {exp!r}, got {got!r}")
        return
    if isinstance(exp, (list, tuple)):
        if not isinstance(got, (list, tuple)) or len(got) != len(exp):
            errs.append(f"{path}: expected a sequence of length {len(exp)}, got {got!r}")
            return
        for i, (e, g) in enumerate(zip(exp, got)):
            _walk(e, g, rel, abs_, nan_equal, f"{path}[{i}]", errs, worst)
        return
    if isinstance(exp, dict):
        if not isinstance(got, dict) or set(got) != set(exp):
            errs.append(f"{path}: keys differ (expected {sorted(exp)}, got {sorted(got) if isinstance(got, dict) else got!r})")
            return
        for k in exp:
            _walk(exp[k], got[k], rel, abs_, nan_equal, f"{path}.{k}", errs, worst)
        return
    if not isinstance(exp, (int, float)) or not isinstance(got, (int, float)):
        if exp != got:
            errs.append(f"{path}: expected {exp!r}, got {got!r}")
        return
    if math.isnan(exp) or math.isnan(got):
        if not (nan_equal and math.isnan(exp) and math.isnan(got)):
            errs.append(f"{path}: NaN is never an acceptable numerical result (expected {exp}, got {got})")
        return
    if math.isinf(exp) or math.isinf(got):
        if exp != got:
            errs.append(f"{path}: expected {exp}, got {got}")
        return
    err = abs(exp - got)
    scale = max(abs(exp), abs(got))
    worst.append(err / scale if scale else err)
    if not (err <= abs_ or err <= rel * scale):
        errs.append(f"{path}: expected {exp!r} +/- (rel {rel:g}, abs {abs_:g}), got {got!r} (error {err:.3g})")


@register
class NumericTolerance(Provider):
    name = "numeric_tolerance"
    summary = ("Compare numeric results (scalars, vectors, nested records) with explicit relative/absolute tolerance. NaN and "
               "inf are handled explicitly; exact strings/booleans must match exactly.")
    spec_help = '{"expected": 3.14159 | [..] | {"k": ..}, "rel_tol": 1e-6, "abs_tol": 1e-9, "nan_equal": false}'
    solution_help = '{"answer": <number | list | object>}'

    def run(self, spec, solution, ctx, check_id):
        if "expected" not in spec:
            return [Check(check_id, DET, "unavailable", "spec has no expected value", provider=self.name)]
        got = solution.get("answer", solution) if isinstance(solution, dict) and "answer" in solution else solution
        errs: list[str] = []
        worst: list[float] = []
        try:
            rel, abs_ = float(spec.get("rel_tol", 1e-9)), float(spec.get("abs_tol", 0.0))
        except (TypeError, ValueError):
            return [Check(check_id, DET, "unavailable", "tolerances must be numbers", provider=self.name)]
        _walk(spec["expected"], got, rel, abs_, bool(spec.get("nan_equal", False)), "$", errs, worst)
        if errs:
            return [Check(check_id, DET, "fail", "; ".join(errs[:6]), provider=self.name, failures=errs,
                          expected=str(spec["expected"])[:200], actual=str(got)[:200], evidence={"rel_tol": rel, "abs_tol": abs_})]
        return [Check(check_id, DET, "pass", f"within tolerance (max relative error {max(worst or [0.0]):.3g})",
                      provider=self.name, evidence={"rel_tol": rel, "abs_tol": abs_})]
