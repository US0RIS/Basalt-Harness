"""Verification providers.

Two kinds:
- Deterministic providers implemented here in Python (graph paths, schedules, JSON Schema, citations,
  test integrity, prose/solution consistency). They take a spec + structured solution.
- Executed providers: the spec contains model-authored code written from the TASK ONLY (never from the
  candidate). The harness wraps it in a fixed driver and runs it in the sandbox. Verifier code is data
  to the harness; it never runs in the harness process.
"""
from __future__ import annotations

import heapq
import json
import math
import re
import textwrap
from pathlib import Path
from typing import Any

from .base import DET, EVID, EXECUTED, Check, VerifyContext

RESULT_MARK = "@@RESULT@@"
GENLIB_SRC = (Path(__file__).with_name("genlib.py")).read_text(encoding="utf-8")


# ------------------------------------------------------------------------------ registry
class Provider:
    name = ""
    kind = DET                 # DET or EXECUTED
    summary = ""               # shown to the verifier-author model
    spec_help = ""             # spec format, shown to the verifier-author model
    solution_help = ""         # solution format the solver must submit

    def run(self, spec: dict, solution: Any, ctx: VerifyContext, check_id: str) -> list[Check]:  # pragma: no cover
        raise NotImplementedError


REGISTRY: dict[str, Provider] = {}


def register(cls):
    REGISTRY[cls.name] = cls()
    return cls


def catalog() -> str:
    lines = []
    for p in REGISTRY.values():
        if p.summary:
            lines.append(f"- {p.name} [{p.kind}]: {p.summary}\n  spec: {p.spec_help}\n  solution: {p.solution_help}")
    return "\n".join(lines)


# ------------------------------------------------------------------------------ executed-provider driver
DRIVER = r'''
import json, math, itertools, random, collections, fractions, functools, re, copy, sys
sys.setrecursionlimit(10000)
__GENLIB__
Candidate = CandidateProcess
class CandidateInterrupted(Exception):
    def __init__(self, status, value, args):
        self.status, self.value, self.args_tested = status, value, args

SPEC = json.loads(__SPEC__)
SOLUTIONS = json.loads(__SOLUTIONS__)
ANSWER_TEXT = __ANSWER__
SAFE = {"abs": abs, "min": min, "max": max, "sum": sum, "len": len, "all": all, "any": any, "range": range,
        "sorted": sorted, "set": set, "list": list, "tuple": tuple, "int": int, "float": float, "round": round,
        "math": math, "True": True, "False": False, "None": None, "pow": pow, "divmod": divmod, "abs": abs}

def _eq(a, b, tol=1e-9):
    if isinstance(a, bool) or isinstance(b, bool):
        return a == b
    if isinstance(a, (int, float, fractions.Fraction)) and isinstance(b, (int, float, fractions.Fraction)):
        if a == b:
            return True
        return math.isclose(float(a), float(b), rel_tol=tol, abs_tol=tol)
    if isinstance(a, str) and isinstance(b, (int, float)) or isinstance(b, str) and isinstance(a, (int, float)):
        try:
            return _eq(float(str(a).replace(",", "")), float(str(b).replace(",", "")), tol)
        except ValueError:
            return False
    if isinstance(a, str) and isinstance(b, str):
        return " ".join(a.split()).casefold() == " ".join(b.split()).casefold()
    if isinstance(a, (list, tuple)) and isinstance(b, (list, tuple)):
        return len(a) == len(b) and all(_eq(x, y, tol) for x, y in zip(a, b))
    if isinstance(a, dict) and isinstance(b, dict):
        return a.keys() == b.keys() and all(_eq(a[k], b[k], tol) for k in a)
    return a == b

def _norm(x):
    return json.loads(json.dumps(x, default=str))

__USER_CODE__

def __check(SOLUTION, out):
__BODY__

__results = []
for __sol in SOLUTIONS:
    __out = {"failures": [], "notes": [], "stats": {}}
    try:
        __check(__sol, __out)
    except CandidateInterrupted as __e:
        if __e.status == "unavailable":
            __out["unavailable"] = str(__e.value)
        else:
            __reason = "Timeout: candidate exceeded the per-call time limit" if __e.status == "timeout" else str(__e.value)
            __out["failures"].append(__reason)
            __out["counterexample"] = {"args": __e.args_tested, "reason": __reason, "minimal": False, "source": "execution"}
            __out["stats"]["failing"] = 1
    except Exception as __e:
        import traceback
        __out["error"] = type(__e).__name__ + ": " + str(__e)[:500]
        __out["trace"] = traceback.format_exc()[-1200:]
    __out["failures"] = __out["failures"][:60]
    __results.append(__out)
print("@@RESULT@@" + json.dumps(__results, default=str))
'''


def build_program(user_code: str, body: str, spec: dict, solutions: list, answer_text: str) -> str:
    prog = DRIVER.replace("__SPEC__", repr(json.dumps(spec, default=str)))
    prog = prog.replace("__SOLUTIONS__", repr(json.dumps(solutions, default=str)))
    prog = prog.replace("__ANSWER__", repr(answer_text or ""))
    prog = prog.replace("__GENLIB__", GENLIB_SRC)
    prog = prog.replace("__USER_CODE__", user_code or "")
    return prog.replace("__BODY__", textwrap.indent(textwrap.dedent(body).strip("\n"), "    "))


def run_program(ctx: VerifyContext, program: str, n: int, timeout: float = 60) -> tuple[list[dict] | None, str]:
    if ctx.execute is None:
        return None, "no execution provider available"
    r = ctx.execute(program, timeout)
    if r.status != "ok" or r.exit_code != 0 or r.truncated:
        return None, f"verifier execution failed: {r.status}, exit={r.exit_code}, {(r.stderr or '')[-400:]}"
    lines = [l for l in (r.stdout or "").splitlines() if l.startswith(RESULT_MARK)]
    if not lines:
        return None, f"verifier did not produce a result (status={r.status}, exit={r.exit_code}): {(r.stderr or '')[-800:]}"
    try:
        res = json.loads(lines[-1][len(RESULT_MARK):])
    except json.JSONDecodeError as e:
        return None, f"verifier output unparseable: {e}"
    if not isinstance(res,list) or len(res) != n or any(not isinstance(x,dict) or not isinstance(x.get("failures"),list) or not isinstance(x.get("notes"),list) or not isinstance(x.get("stats"),dict) for x in res):
        return None, "verifier returned malformed result records"
    return res, ""


class ExecutedProvider(Provider):
    kind = EXECUTED
    body = ""
    code_keys: tuple = ()

    def user_code(self, spec: dict) -> str:
        keys = set(self.code_keys) | set(getattr(self, "optional_code_keys", ()))
        return "\n\n".join(str(spec.get(k, "")) for k in [*self.code_keys, *getattr(self, "optional_code_keys", ())]
                            if spec.get(k) and k in keys)

    def prepare(self, spec: dict, solution: Any, ctx: VerifyContext) -> Any:
        return solution

    def required_keys(self, spec: dict) -> tuple:
        return self.code_keys

    def evaluate(self, spec: dict, solutions: list, ctx: VerifyContext, timeout: float = 60):
        missing = [k for k in self.required_keys(spec) if not spec.get(k)]
        if missing:
            return None, f"spec is missing {missing}"
        sols = [self.prepare(spec, s, ctx) for s in solutions]
        prog = build_program(self.user_code(spec), self.body, spec, sols, ctx.answer_text)
        return run_program(ctx, prog, len(sols), timeout=float(spec.get("timeout_s", timeout)))

    def run(self, spec, solution, ctx, check_id):
        res, err = self.evaluate(spec, [solution], ctx)
        if res is None:
            return [Check(check_id, EXECUTED, "unavailable", err, provider=self.name)]
        out = res[0]
        if out.get("unavailable"):
            return [Check(check_id, EXECUTED, "unavailable", out["unavailable"], provider=self.name)]
        if out.get("error"):
            return [Check(check_id, EXECUTED, "fail", f"verifier raised on the candidate: {out['error']}",
                          provider=self.name, failures=[out.get("trace", "")])]
        stats = out.get("stats", {})
        if out["failures"]:
            n = stats.get("failing", len(out["failures"]))
            head = "; ".join(str(f) for f in out["failures"][:6])
            return [Check(check_id, EXECUTED, "fail", f"{n} failing case(s): {head}", provider=self.name,
                          failures=out["failures"], counterexample=out.get("counterexample"), evidence=dict(stats))]
        note = ", ".join(f"{k}={v}" for k, v in stats.items())
        return [Check(check_id, EXECUTED, "pass", f"all checks passed{(' (' + note + ')') if note else ''}"
                      + (("; " + "; ".join(out["notes"][:3])) if out.get("notes") else ""), provider=self.name,
                      evidence=dict(stats))]


# ------------------------------------------------------------------------------ executed providers
@register
class ExactAnswer(ExecutedProvider):
    name = "exact_answer"
    summary = ("Independently compute the correct answer from the problem statement and compare. Use for any "
               "question with a single computable answer (numbers, dates, counts, strings, small structures).")
    spec_help = '{"expected_code": "def expected():\\n    ... return the correct answer computed from the task ...", "tolerance": 1e-9}'
    solution_help = '{"answer": <the final answer>}'
    code_keys = ("expected_code",)
    body = """
    exp = expected()
    got = SOLUTION.get("answer") if isinstance(SOLUTION, dict) and "answer" in SOLUTION else SOLUTION
    if not _eq(_norm(got), _norm(exp), SPEC.get("tolerance", 1e-9)):
        out["failures"].append(f"answer {got!r} does not match the independently computed value")
        out["stats"]["failing"] = 1
    """


@register
class DecisionTree(ExecutedProvider):
    name = "decision_tree"
    summary = ("Exhaustively simulate every hypothesis through a decision tree (weighing puzzles, diagnosis, "
               "guessing games, search strategies). Also checks any claimed resolution table against the tree.")
    spec_help = ('{"hypotheses_code": "def hypotheses():\\n    return [...all possible hidden states...]", '
                 '"outcome_code": "def outcome(test, h):\\n    return <outcome label string for applying test when h is true>", '
                 '"expected_code": "def expected(h):\\n    return <the conclusion that must be reached for h>", '
                 '"max_depth": 3, "outcomes": ["label1", "label2", ...]}')
    solution_help = ('{"tree": node, "table": [optional {"hypothesis": h, "path": [outcome labels], "conclusion": c}]} where '
                     'node = {"test": <test description, e.g. [[1,2,3],[4,5,6]]>, "branches": {"<outcome label>": node, ...}} '
                     'or {"conclusion": c} or {"impossible": true}')
    code_keys = ("hypotheses_code", "outcome_code", "expected_code")
    body = """
    tree = SOLUTION.get("tree", SOLUTION) if isinstance(SOLUTION, dict) else SOLUTION
    maxd = SPEC.get("max_depth")
    labels = SPEC.get("outcomes")
    hyps = list(hypotheses())
    resolved = {}
    failing = 0
    for h in hyps:
        hk = json.dumps(_norm(h), sort_keys=True)
        node, path, depth, bad = tree, [], 0, None
        while isinstance(node, dict) and "test" in node:
            o = str(outcome(_norm(node["test"]), h))
            if labels and o not in [str(l) for l in labels]:
                bad = f"outcome() returned unknown label {o!r}"
                break
            path.append(o)
            br = node.get("branches") or {}
            if o not in br:
                bad = f"after outcomes {path} the tree has no branch for {o!r}"
                break
            node, depth = br[o], depth + 1
        if bad is None and maxd is not None and depth > maxd:
            bad = f"needs {depth} tests (> {maxd}) via {path}"
        if bad is None:
            if not isinstance(node, dict):
                bad = f"path {path} ends in a malformed node {node!r}"
            elif node.get("impossible"):
                bad = f"path {path} reaches a leaf marked impossible"
            else:
                exp = _norm(expected(h))
                got = _norm(node.get("conclusion"))
                if not _eq(got, exp):
                    bad = f"path {path} concludes {got!r} but the truth is {exp!r}"
        resolved[hk] = {"path": path, "conclusion": _norm(node.get("conclusion")) if isinstance(node, dict) else None}
        if bad:
            failing += 1
            out["failures"].append(f"hypothesis {_norm(h)!r}: {bad}")
    contradictions = 0
    for row in (SOLUTION.get("table") or []) if isinstance(SOLUTION, dict) else []:
        hk = json.dumps(_norm(row.get("hypothesis")), sort_keys=True)
        act = resolved.get(hk)
        if act is None:
            out["failures"].append(f"table lists hypothesis {row.get('hypothesis')!r} which is not a valid hypothesis")
            contradictions += 1
            continue
        if row.get("path") is not None and [str(x) for x in row["path"]] != act["path"]:
            contradictions += 1
            out["failures"].append(f"CONTRADICTION: the table says {row.get('hypothesis')!r} follows {row['path']} "
                                   f"but the tree actually gives {act['path']}")
        if "conclusion" in row and not _eq(_norm(row["conclusion"]), act["conclusion"]):
            contradictions += 1
            out["failures"].append(f"CONTRADICTION: the table says {row.get('hypothesis')!r} concludes "
                                   f"{row['conclusion']!r} but the tree concludes {act['conclusion']!r}")
    out["stats"].update(hypotheses=len(hyps), failing=failing, table_contradictions=contradictions)
    """


@register
class FiniteEnumeration(ExecutedProvider):
    name = "finite_enumeration"
    summary = "Enumerate every state of a finite space and check the solution handles each one."
    spec_help = ('{"states_code": "def states():\\n    yield ...", '
                 '"check_code": "def check(solution, state):\\n    return None if OK else \\"what is wrong\\""}')
    solution_help = "any JSON the check function understands"
    code_keys = ("states_code", "check_code")
    body = """
    n = bad = 0
    for s in states():
        n += 1
        r = check(SOLUTION, s)
        if r not in (None, True, ""):
            bad += 1
            if len(out["failures"]) < 60:
                out["failures"].append(f"state {_norm(s)!r}: {r}")
    if not n:
        out["unavailable"] = "no states enumerated"
    out["stats"].update(states=n, failing=bad)
    """


@register
class ConstraintSatisfaction(ExecutedProvider):
    name = "constraint_satisfaction"
    summary = ("Check an assignment against variable domains and constraints; exhaustively confirms optimality "
               "or uniqueness when the space is small enough (<= 2,000,000 combinations).")
    spec_help = ('{"variables": {"x": [1,2,3] or {"range": [lo, hi]}}, "constraints": ["x + y == 10", "x != y"], '
                 '"objective": {"expr": "x*y", "sense": "max"} (optional), "unique": true (optional)}')
    solution_help = '{"assignment": {"x": 3, "y": 7}}'
    code_keys = ()
    body = """
    doms = {}
    for k, v in SPEC["variables"].items():
        doms[k] = list(range(v["range"][0], v["range"][1] + 1)) if isinstance(v, dict) else list(v)
    cons = SPEC.get("constraints", [])
    def viol(a):
        bad = []
        for c in cons:
            try:
                if not eval(c, {"__builtins__": SAFE}, dict(a)):
                    bad.append(c)
            except Exception as e:
                bad.append(f"{c} (raised {type(e).__name__}: {e})")
        return bad
    asg = SOLUTION.get("assignment", SOLUTION) if isinstance(SOLUTION, dict) else {}
    for k in doms:
        if k not in asg:
            out["failures"].append(f"variable {k} has no value")
        elif _norm(asg[k]) not in _norm(doms[k]):
            out["failures"].append(f"{k}={asg[k]!r} is outside its domain")
    if not out["failures"]:
        for c in viol(asg):
            out["failures"].append(f"constraint violated: {c}")
    obj = SPEC.get("objective")
    total = 1
    for d in doms.values():
        total *= len(d)
    out["stats"]["space"] = total
    if not out["failures"] and (obj or SPEC.get("unique")) and total <= 2_000_000:
        names = list(doms)
        count, best, best_a = 0, None, None
        for vals in itertools.product(*[doms[n] for n in names]):
            a = dict(zip(names, vals))
            if viol(a):
                continue
            count += 1
            if obj:
                v = eval(obj["expr"], {"__builtins__": SAFE}, a)
                if best is None or (v > best if obj.get("sense", "max") == "max" else v < best):
                    best, best_a = v, a
        out["stats"]["solutions"] = count
        if SPEC.get("unique") and count != 1:
            out["failures"].append(f"the problem has {count} solutions, not exactly one")
        if obj:
            mine = eval(obj["expr"], {"__builtins__": SAFE}, dict(asg))
            if not _eq(mine, best):
                out["failures"].append(f"not optimal: objective {mine} but {best_a} achieves {best}")
            else:
                out["notes"].append(f"optimality confirmed exhaustively over {total} combinations")
    elif not out["failures"] and (obj or SPEC.get("unique")):
        out["notes"].append(f"space too large ({total}) to confirm optimality/uniqueness exhaustively")
        out["stats"]["optimality"] = "unconfirmed"
        out["unavailable"] = "requested optimality/uniqueness not established within search budget"
    out["stats"]["failing"] = len(out["failures"])
    """


@register
class CodeTests(ExecutedProvider):
    name = "code_tests"
    summary = ("Run independently written tests against the candidate code (functional correctness, edge cases, "
               "regressions). Write tests from the task, not from any implementation.")
    spec_help = ('{"entrypoint": "function_name", "tests": ["assert f(1) == 2", "assert f(0) == 0", ...], '
                 '"setup": "optional imports", "file": "optional workspace path holding the code"}')
    solution_help = '{"code": "full source code"}'
    code_keys = ()
    body = """
    code = SOLUTION.get("code") if isinstance(SOLUTION, dict) else SOLUTION
    if not code:
        out["failures"].append("no code submitted")
        return
    ns = {"__name__": "candidate"}
    try:
        exec(compile(code, "candidate.py", "exec"), ns)
    except Exception as e:
        out["failures"].append(f"code fails to load: {type(e).__name__}: {e}")
        return
    ep = SPEC.get("entrypoint")
    if ep and ep not in ns:
        out["failures"].append(f"entrypoint {ep!r} is not defined")
        return
    if SPEC.get("setup"):
        exec(SPEC["setup"], ns)
    if not SPEC.get("tests"):
        out["unavailable"] = "no independent tests supplied"
        return
    passed = 0
    for t in SPEC.get("tests", []):
        env = dict(ns)
        try:
            exec(t, env)
            passed += 1
        except AssertionError as e:
            out["failures"].append(f"FAILED {t.strip()[:200]}" + (f" ({e})" if str(e) else ""))
        except Exception as e:
            out["failures"].append(f"ERROR {t.strip()[:200]}: {type(e).__name__}: {str(e)[:200]}")
    out["stats"].update(tests=len(SPEC.get("tests", [])), passed=passed, failing=len(out["failures"]))
    """

    def prepare(self, spec, solution, ctx):
        if spec.get("file") and ctx.workspace is not None:
            from ..tools import safe_path, ArgError
            try:
                p = safe_path(Path(ctx.workspace),spec["file"])
                if not p.is_file() or p.stat().st_size>2_000_000:return {"code":""}
                from ..secure_fs import read_bytes
                return {"code": read_bytes(ctx.workspace,p,2_000_000).decode("utf-8")}
            except (OSError,ArgError,ValueError):
                return {"code": ""}
        if isinstance(solution, str):
            return {"code": solution}
        if not (isinstance(solution, dict) and solution.get("code")):
            blocks = re.findall(r"```(?:python|py)[^\n]*\n(.*?)```", ctx.answer_text or "", re.S)
            if blocks:
                return {"code": blocks[-1]}
        return solution


CAND_PRELUDE = """
    code = SOLUTION.get("code") if isinstance(SOLUTION, dict) else SOLUTION
    if not code:
        out["failures"].append("no code submitted")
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
    descs = SPEC.get("generators")
    seed = SPEC.get("seed", 1)
    out["stats"]["seed"] = seed
    def _cases():
        for a in SPEC.get("extra_cases", []) or []:
            yield "adversarial", list(a)
        if descs:
            for a in boundary_args(descs):
                yield "boundary", a
        rng = random.Random(seed)
        for _ in range(int(SPEC.get("n", 300))):
            yield "random", (random_args(descs, rng) if descs else list(gen(rng)))
    def _ask(args):
        status, value = cand.call(copy.deepcopy(args))
        if status in ("timeout", "error", "unavailable"):
            cand.close()
            raise CandidateInterrupted(status, value, args)
        return as_result(status, value)
    def _report(args, res, why, src, failing_fn):
        orig = args
        if descs and SPEC.get("shrink", True):
            args = shrink_args(descs, args, failing_fn)
            res = _ask(args)
            why = failing_fn(args, True) or why
        out["failures"].append(f"counterexample {args!r} -> {res!r}: {why}" + (" (shrunk from %r)" % (orig,) if args != orig else "")
                               + f" [{src}]")
        out.setdefault("counterexample", {"args": args, "result": repr(res), "reason": str(why), "original": orig,
                                          "minimal": args != orig or not descs, "source": src})
"""

CAND_EPILOGUE = """
    out["stats"].update(cases=ncases, failing=len(out["failures"]), adversarial=nadv)
    cand.close()
"""


@register
class PropertyBased(ExecutedProvider):
    name = "property_based"
    summary = ("Generate boundary values then random inputs and check a property of the candidate's outputs; counterexamples "
               "are shrunk to a minimal failing input. Candidate runs in a child interpreter.")
    spec_help = ('{"entrypoint": "f", "generators": [{"type":"int","min":-5,"max":5}, {"type":"list","of":{"type":"int"},"max_len":6}] '
                 '(or "generator_code": "def gen(rng):\\n    return (args tuple)"), '
                 '"property_code": "def prop(args, result):\\n    return True or \\"why it is wrong\\"", "n": 300, "seed": 1}')
    solution_help = '{"code": "full source code"}'
    code_keys = ("property_code",)
    optional_code_keys = ("generator_code",)
    body = CAND_PRELUDE + """
    def _bad(args, want_reason=False):
        res = _ask(args)
        try:
            r = prop(args, res)
        except Exception as e:
            r = f"property raised {type(e).__name__}: {e}"
        bad = r is not True and r is not None
        return (r if bad else None) if want_reason else bad
    ncases = nadv = 0
    for src, args in _cases():
        ncases += 1
        nadv += src == "adversarial"
        if _bad(args):
            _report(args, _ask(args), _bad(args, True), src, _bad)
            break
""" + CAND_EPILOGUE

    def required_keys(self, spec):
        return ("property_code",) if (spec.get("generators") or spec.get("generator_code")) else ("property_code", "generators")

    def prepare(self, spec, solution, ctx):
        return CodeTests.prepare(self, spec, solution, ctx)


@register
class Differential(ExecutedProvider):
    name = "differential"
    summary = ("Compare the candidate against an independently written reference implementation on boundary and random inputs; "
               "mismatches are shrunk to a minimal input. Candidate runs in a child interpreter; the reference never sees it.")
    spec_help = ('{"entrypoint": "f", "reference_code": "def reference(*args): ...", '
                 '"generators": [{"type":"int","min":0,"max":50}] (or "generator_code": "def gen(rng): return (args tuple)"), '
                 '"n": 300, "seed": 1}')
    solution_help = '{"code": "full source code"}'
    code_keys = ("reference_code",)
    optional_code_keys = ("generator_code",)
    body = CAND_PRELUDE + """
    def _ref(args):
        try:
            return ("ok", reference(*copy.deepcopy(args)))
        except Exception as e:
            return ("raise", type(e).__name__)
    def _bad(args, want_reason=False):
        res = _ask(args)
        a = ("raise", res.name) if isinstance(res, Raised) else ("ok", res)
        b = _ref(args)
        bad = a[0] != b[0] or (a[0] == "ok" and not _eq(_norm(a[1]), _norm(b[1])))
        why = f"candidate {a!r} vs reference {b!r}"
        return (why if bad else None) if want_reason else bad
    ncases = nadv = 0
    for src, args in _cases():
        ncases += 1
        nadv += src == "adversarial"
        if _bad(args):
            _report(args, _ask(args), _bad(args, True), src, _bad)
            break
""" + CAND_EPILOGUE

    def required_keys(self, spec):
        return ("reference_code",) if (spec.get("generators") or spec.get("generator_code")) else ("reference_code", "generators")

    def prepare(self, spec, solution, ctx):
        return CodeTests.prepare(self, spec, solution, ctx)


@register
class DataReconcile(ExecutedProvider):
    name = "data_reconcile"
    summary = "Recompute a data transformation independently and reconcile rows/totals with the candidate's output."
    spec_help = '{"expected_code": "def expected():\\n    return [rows as dicts]", "keys": ["id"], "tolerance": 1e-6, "ordered": false}'
    solution_help = '{"rows": [ {...}, ... ]}'
    code_keys = ("expected_code",)
    body = """
    exp = _norm(expected())
    got = _norm(SOLUTION.get("rows", SOLUTION) if isinstance(SOLUTION, dict) else SOLUTION)
    tol = SPEC.get("tolerance", 1e-6)
    if SPEC.get("ordered"):
        if len(exp) != len(got):
            out["failures"].append(f"row count {len(got)} != expected {len(exp)}")
        for i, (a, b) in enumerate(zip(got, exp)):
            if not _eq(a, b, tol):
                out["failures"].append(f"row {i}: {a!r} != expected {b!r}")
    else:
        remaining = list(exp)
        for r in got:
            hit = next((i for i, e in enumerate(remaining) if _eq(r, e, tol)), None)
            if hit is None:
                out["failures"].append(f"unexpected or wrong row {r!r}")
            else:
                remaining.pop(hit)
        for e in remaining:
            out["failures"].append(f"missing row {e!r}")
    out["stats"].update(rows=len(exp), failing=len(out["failures"]))
    """


@register
class Symbolic(ExecutedProvider):
    name = "symbolic"
    summary = "Symbolic mathematics with SymPy: substitute claimed solutions into equations, or prove claimed identities."
    spec_help = '{"equations": ["x**2 - 5*x + 6 = 0", ...], "variables": ["x"], "check_all_roots": true}'
    solution_help = '{"values": {"x": 2}} or {"roots": [2, 3]} or {"identities": [["lhs", "rhs"], ...]}'
    code_keys = ()
    body = """
    try:
        import sympy as sp
    except ImportError:
        out["unavailable"] = "sympy is not installed"
        return
    from sympy.parsing.sympy_parser import parse_expr, standard_transformations, implicit_multiplication_application
    T = standard_transformations + (implicit_multiplication_application,)
    P = lambda s: parse_expr(str(s).replace("^", "**"), transformations=T)
    syms = {v: sp.Symbol(v) for v in SPEC.get("variables", [])}
    eqs = []
    for e in SPEC.get("equations", []):
        l, _, r = str(e).partition("=")
        eqs.append(sp.simplify(P(l) - (P(r) if r else 0)))
    sol = SOLUTION if isinstance(SOLUTION, dict) else {}
    if "values" in sol:
        sub = {syms.get(k, sp.Symbol(k)): P(v) for k, v in sol["values"].items()}
        for e, src in zip(eqs, SPEC.get("equations", [])):
            if sp.simplify(e.subs(sub)) != 0:
                out["failures"].append(f"{src} is not satisfied by {sol['values']}")
    if "roots" in sol and len(syms) == 1 and eqs:
        x = list(syms.values())[0]
        true = set(sp.solve(eqs[0], x))
        claimed = {P(r) for r in sol["roots"]}
        for r in claimed:
            if sp.simplify(eqs[0].subs(x, r)) != 0:
                out["failures"].append(f"{r} is not a root")
        if SPEC.get("check_all_roots", True):
            missing = [t for t in true if not any(sp.simplify(t - c) == 0 for c in claimed)]
            if missing:
                out["failures"].append(f"missing roots: {missing}")
    for lhs, rhs in sol.get("identities", []):
        if sp.simplify(P(lhs) - P(rhs)) != 0:
            out["failures"].append(f"identity does not hold: {lhs} = {rhs}")
    out["stats"]["failing"] = len(out["failures"])
    """


@register
class Acceptance(ExecutedProvider):
    name = "acceptance"
    summary = "User acceptance criteria compiled into executable predicates over the solution and/or the answer text."
    spec_help = ('{"predicates": [{"criterion": "text of the requirement", '
                 '"code": "def check(solution, answer_text):\\n    return True or \\"why not\\""}]}')
    solution_help = "the structured solution"
    code_keys = ()
    body = """
    for i, p in enumerate(SPEC.get("predicates", [])):
        env = {"json": json, "re": re, "math": math, "collections": collections, "itertools": itertools}
        try:
            exec(p["code"], env)
            r = env["check"](SOLUTION, ANSWER_TEXT)
        except Exception as e:
            r = f"predicate raised {type(e).__name__}: {e}"
        if r is not True and r is not None:
            out["failures"].append(f"criterion not met: {p.get('criterion', i)}" + ("" if r is False else f" — {r}"))
    out["stats"]["failing"] = len(out["failures"])
    """


@register
class Dynamic(ExecutedProvider):
    name = "dynamic"
    summary = ("Custom verifier for problems no other provider fits: write verify(solution, answer_text) returning a "
               "list of concrete failure strings (empty list = correct). Must be derivable from the task alone.")
    spec_help = '{"verify_code": "def verify(solution, answer_text):\\n    failures = []\\n    ...\\n    return failures"}'
    solution_help = "whatever structure verify() expects (describe it in solution_schema)"
    code_keys = ("verify_code",)
    body = """
    r = verify(SOLUTION, ANSWER_TEXT)
    if r:
        out["failures"].extend(str(x) for x in r)
    out["stats"]["failing"] = len(out["failures"])
    """


# ------------------------------------------------------------------------------ deterministic providers
@register
class GraphPath(Provider):
    name = "graph_path"
    summary = "Validate a path in a weighted graph (edges exist, cost adds up) and prove optimality with Dijkstra."
    spec_help = '{"edges": [["A","B",4], ...], "directed": false, "source": "A", "target": "Z", "objective": "shortest"}'
    solution_help = '{"path": ["A", ..., "Z"], "cost": 12}'

    def run(self, spec, solution, ctx, check_id):
        try:
            edges = [(str(u), str(v), float(w)) for u, v, w in spec["edges"]]
        except (KeyError, ValueError, TypeError) as e:
            return [Check(check_id, DET, "unavailable", f"bad graph spec: {e}", provider=self.name)]
        if any(w < 0 for _, _, w in edges):
            return [Check(check_id, DET, "unavailable", "negative weights: Dijkstra optimality proof not applicable",
                          provider=self.name)]
        adj: dict[str, dict[str, float]] = {}
        for u, v, w in edges:
            adj.setdefault(u, {})
            adj[u][v] = min(w, adj[u].get(v, math.inf))
            if not spec.get("directed"):
                adj.setdefault(v, {})
                adj[v][u] = min(w, adj[v].get(u, math.inf))
        sol = solution if isinstance(solution, dict) else {}
        path = [str(x) for x in sol.get("path") or []]
        fails = []
        src, dst = str(spec.get("source")), str(spec.get("target"))
        if not path:
            fails.append("no path submitted")
        else:
            if path[0] != src or path[-1] != dst:
                fails.append(f"path must run from {src} to {dst}, got {path[0]} … {path[-1]}")
            cost = 0.0
            for a, b in zip(path, path[1:]):
                if b not in adj.get(a, {}):
                    fails.append(f"edge {a}->{b} does not exist")
                else:
                    cost += adj[a][b]
            if "cost" in sol and not fails and not math.isclose(float(sol["cost"]), cost, rel_tol=1e-9, abs_tol=1e-9):
                fails.append(f"claimed cost {sol['cost']} but the path's edges sum to {cost:g}")
            if spec.get("objective", "shortest") == "shortest" and not fails:
                best, prev = _dijkstra(adj, src)
                if dst not in best:
                    fails.append(f"{dst} is unreachable from {src}")
                elif not math.isclose(best[dst], cost, rel_tol=1e-9, abs_tol=1e-9):
                    fails.append(f"not shortest: cost {cost:g}, optimum {best[dst]:g} via {_walk(prev, dst)}")
        if fails:
            return [Check(check_id, DET, "fail", "; ".join(fails), provider=self.name, failures=fails)]
        return [Check(check_id, DET, "pass", f"valid path, cost {cost:g}, optimal (Dijkstra)", provider=self.name)]


def _dijkstra(adj, src):
    dist, prev, pq = {src: 0.0}, {}, [(0.0, src)]
    while pq:
        d, u = heapq.heappop(pq)
        if d > dist.get(u, math.inf):
            continue
        for v, w in adj.get(u, {}).items():
            nd = d + w
            if nd < dist.get(v, math.inf):
                dist[v], prev[v] = nd, u
                heapq.heappush(pq, (nd, v))
    return dist, prev


def _walk(prev, dst):
    out = [dst]
    while out[-1] in prev:
        out.append(prev[out[-1]])
    return out[::-1]


@register
class Schedule(Provider):
    name = "schedule"
    summary = ("Validate a schedule: dependencies, resource capacities at every instant, deadline, makespan; "
               "proves optimality when makespan equals the critical-path/resource lower bound.")
    spec_help = ('{"tasks": [{"id": "a", "duration": 3, "deps": [], "resources": {"crew": 1}}], '
                 '"capacity": {"crew": 2}, "deadline": 10, "objective": "min_makespan"}')
    solution_help = '{"start": {"a": 0, "b": 3}, "makespan": 7}'

    def run(self, spec, solution, ctx, check_id):
        tasks = {str(t["id"]): t for t in spec.get("tasks", [])}
        start = {str(k): float(v) for k, v in ((solution or {}).get("start") or {}).items()}
        cap = spec.get("capacity", {})
        fails = []
        for tid in tasks:
            if tid not in start:
                fails.append(f"task {tid} has no start time")
        for tid, t in tasks.items():
            if tid not in start:
                continue
            if start[tid] < 0:
                fails.append(f"task {tid} starts before 0")
            for d in t.get("deps", []):
                if str(d) in start and start[tid] < start[str(d)] + float(tasks[str(d)]["duration"]) - 1e-9:
                    fails.append(f"task {tid} starts at {start[tid]:g} before dependency {d} finishes "
                                 f"({start[str(d)] + float(tasks[str(d)]['duration']):g})")
        points = sorted({start[t] for t in start} | {start[t] + float(tasks[t]["duration"]) for t in start if t in tasks})
        for p in points:
            use: dict[str, float] = {}
            for tid, s in start.items():
                if tid in tasks and s <= p < s + float(tasks[tid]["duration"]):
                    for r, a in (tasks[tid].get("resources") or {}).items():
                        use[r] = use.get(r, 0) + a
            for r, a in use.items():
                if r in cap and a > cap[r] + 1e-9:
                    fails.append(f"resource {r} over capacity at t={p:g}: {a:g} > {cap[r]:g}")
        makespan = max((start[t] + float(tasks[t]["duration"]) for t in start if t in tasks), default=0)
        claimed = (solution or {}).get("makespan")
        if claimed is not None and not math.isclose(float(claimed), makespan, abs_tol=1e-9):
            fails.append(f"claimed makespan {claimed} but the schedule ends at {makespan:g}")
        if spec.get("deadline") is not None and makespan > float(spec["deadline"]) + 1e-9:
            fails.append(f"makespan {makespan:g} exceeds deadline {spec['deadline']}")
        fails = list(dict.fromkeys(fails))
        if fails:
            return [Check(check_id, DET, "fail", "; ".join(fails[:8]), provider=self.name, failures=fails)]
        lb = _schedule_lower_bound(tasks, cap)
        if spec.get("objective") == "min_makespan":
            if makespan <= lb + 1e-9:
                return [Check(check_id, DET, "pass", f"feasible and optimal (makespan {makespan:g} = lower bound)",
                              provider=self.name)]
            return [Check(check_id, DET, "pass", f"feasible, makespan {makespan:g}", provider=self.name),
                    Check(check_id + ":optimality", DET, "unverifiable",
                          f"makespan {makespan:g} is above the provable lower bound {lb:g}; optimality not established",
                          provider=self.name)]
        return [Check(check_id, DET, "pass", f"feasible, makespan {makespan:g}", provider=self.name)]


def _schedule_lower_bound(tasks, cap) -> float:
    memo: dict[str, float] = {}

    def finish(t, seen=()):
        if t in memo:
            return memo[t]
        if t in seen:
            return math.inf
        d = float(tasks[t]["duration"])
        memo[t] = d + max((finish(str(x), seen + (t,)) for x in tasks[t].get("deps", []) if str(x) in tasks), default=0)
        return memo[t]
    cp = max((finish(t) for t in tasks), default=0)
    work = 0.0
    for r, c in cap.items():
        w = sum(float(t["duration"]) * (t.get("resources") or {}).get(r, 0) for t in tasks.values())
        work = max(work, w / c if c else 0)
    return max(cp, work)


@register
class JsonSchemaProvider(Provider):
    name = "json_schema"
    summary = "Validate the solution against a JSON Schema (types, required, enums, ranges, patterns, lengths, combinators)."
    spec_help = '{"schema": {...JSON Schema...}}'
    solution_help = "the JSON value to validate"

    def run(self, spec, solution, ctx, check_id):
        errs = validate_schema(spec.get("schema", {}), solution)
        if errs:
            return [Check(check_id, DET, "fail", "; ".join(errs[:8]), provider=self.name, failures=errs)]
        return [Check(check_id, DET, "pass", "valid against schema", provider=self.name)]


def validate_schema(schema: dict, v: Any, path: str = "$") -> list[str]:
    errs: list[str] = []
    if not isinstance(schema, dict):
        return errs
    t = schema.get("type")
    tmap = {"object": dict, "array": list, "string": str, "integer": int, "number": (int, float), "boolean": bool,
            "null": type(None)}
    if t:
        types = t if isinstance(t, list) else [t]
        ok = False
        for ty in types:
            py = tmap.get(ty)
            if py and isinstance(v, py) and not (isinstance(v, bool) and ty in ("integer", "number")):
                ok = True
            if ty == "integer" and isinstance(v, float) and v.is_integer():
                ok = True
        if not ok:
            return [f"{path}: expected {t}, got {type(v).__name__}"]
    if "const" in schema and v != schema["const"]:
        errs.append(f"{path}: must equal {schema['const']!r}")
    if "enum" in schema and v not in schema["enum"]:
        errs.append(f"{path}: must be one of {schema['enum']}")
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        for k, op in (("minimum", lambda a, b: a < b), ("maximum", lambda a, b: a > b),
                      ("exclusiveMinimum", lambda a, b: a <= b), ("exclusiveMaximum", lambda a, b: a >= b)):
            if k in schema and op(v, schema[k]):
                errs.append(f"{path}: violates {k}={schema[k]}")
        if "multipleOf" in schema and schema["multipleOf"] and (v / schema["multipleOf"]) % 1:
            errs.append(f"{path}: not a multiple of {schema['multipleOf']}")
    if isinstance(v, str):
        if len(v) < schema.get("minLength", 0):
            errs.append(f"{path}: shorter than {schema['minLength']}")
        if "maxLength" in schema and len(v) > schema["maxLength"]:
            errs.append(f"{path}: longer than {schema['maxLength']}")
        if "pattern" in schema and not re.search(schema["pattern"], v):
            errs.append(f"{path}: does not match /{schema['pattern']}/")
    if isinstance(v, list):
        if len(v) < schema.get("minItems", 0):
            errs.append(f"{path}: fewer than {schema['minItems']} items")
        if "maxItems" in schema and len(v) > schema["maxItems"]:
            errs.append(f"{path}: more than {schema['maxItems']} items")
        if schema.get("uniqueItems") and len({json.dumps(x, sort_keys=True) for x in v}) != len(v):
            errs.append(f"{path}: items are not unique")
        if isinstance(schema.get("items"), dict):
            for i, x in enumerate(v):
                errs += validate_schema(schema["items"], x, f"{path}[{i}]")
    if isinstance(v, dict):
        for r in schema.get("required", []):
            if r not in v:
                errs.append(f"{path}: missing required '{r}'")
        props = schema.get("properties", {})
        for k, x in v.items():
            if k in props:
                errs += validate_schema(props[k], x, f"{path}.{k}")
            elif schema.get("additionalProperties") is False:
                errs.append(f"{path}: unexpected property '{k}'")
            elif isinstance(schema.get("additionalProperties"), dict):
                errs += validate_schema(schema["additionalProperties"], x, f"{path}.{k}")
    for sub in schema.get("allOf", []):
        errs += validate_schema(sub, v, path)
    if "anyOf" in schema and not any(not validate_schema(s, v, path) for s in schema["anyOf"]):
        errs.append(f"{path}: matches none of anyOf")
    if "oneOf" in schema and sum(1 for s in schema["oneOf"] if not validate_schema(s, v, path)) != 1:
        errs.append(f"{path}: must match exactly one of oneOf")
    if "not" in schema and not validate_schema(schema["not"], v, path):
        errs.append(f"{path}: must not match 'not' schema")
    return errs


CITE = re.compile(r"\[(E[0-9a-f]{6})\]")
QUOTE_NEAR = re.compile(r"[\"“]([^\"”]{12,400})[\"”]\s*\[(E[0-9a-f]{6})\]")


@register
class Citations(Provider):
    name = "citations"
    kind = EVID
    summary = "Check cited evidence ids exist and quoted passages actually appear in the retrieved source."
    spec_help = '{"require_citations": true}'
    solution_help = "answer text with citations like [E1a2b3c] after quoted passages"

    def run(self, spec, solution, ctx, check_id):
        text = ctx.answer_text or ""
        ids = set(CITE.findall(text))
        known = {r["id"] for r in ctx.store.task_evidence(ctx.task_id)} if ctx.store else set()
        checks = []
        for eid in sorted(ids - known):
            checks.append(Check(f"{check_id}:{eid}", EVID, "fail", f"citation {eid} does not refer to evidence retrieved "
                                                                   "in this task (fabricated or stale)", provider=self.name))
        for m in QUOTE_NEAR.finditer(text):
            quote, eid = m.group(1), m.group(2)
            if eid not in known:
                continue
            src = ctx.store.evidence_text(eid) or ""
            norm = lambda s: " ".join(s.split()).casefold()
            if norm(quote) in norm(src):
                checks.append(Check(f"{check_id}:{eid}:quote", EVID, "pass", "quoted passage found in source",
                                    provider=self.name))
            else:
                checks.append(Check(f"{check_id}:{eid}:quote", EVID, "fail",
                                    f"quote not found in {eid}: \"{quote[:120]}\"", provider=self.name))
        valid = ids & known
        if valid and not any(c.check_id.endswith(":quote") for c in checks):
            checks.append(Check(check_id, EVID, "unverifiable", f"{len(valid)} citation(s) reference real evidence but "
                                "carry no quotation, so support for the specific claims is unchecked", provider=self.name))
        if spec.get("require_citations") and not ids:
            checks.append(Check(check_id, EVID, "fail", "the task requires citations but the answer has none",
                                provider=self.name))
        return checks


@register
class TestIntegrity(Provider):
    name = "test_integrity"
    summary = "Detect deleted or weakened tests in files modified during the task (counts asserts and test functions)."
    spec_help = "{}"
    solution_help = "n/a (inspects files written in this task)"

    def run(self, spec, solution, ctx, check_id):
        checks = []
        for t in ctx.tool_calls:
            if t["tool"] not in ("fs_write", "apply_patch") or t["status"] != "ok":
                continue
            prov = json.loads(t["provenance"] or "{}")
            for item in prov.get("test_changes", []):
                if item["after"]["asserts"] < item["before"]["asserts"] or item["after"]["tests"] < item["before"]["tests"]:
                    checks.append(Check(f"{check_id}:{Path(item['path']).name}", DET, "fail",
                                        f"tests weakened in {item['path']}: {item['before']} -> {item['after']}",
                                        provider=self.name))
        return checks


@register
class ProseConsistency(Provider):
    name = "prose_consistency"
    summary = "The prose answer must state the verified structured answer and must not contradict it."
    spec_help = "{}"
    solution_help = '{"answer": scalar}'

    def run(self, spec, solution, ctx, check_id):
        if not isinstance(solution, dict) or "answer" not in solution:
            return []
        ans = solution["answer"]
        if not isinstance(ans, (int, float, str)) or isinstance(ans, bool):
            return []
        text = (ctx.answer_text or "").replace(",", "")
        if isinstance(ans, (int, float)):
            nums = [float(x) for x in re.findall(r"-?\d+(?:\.\d+)?", text)]
            ok = any(math.isclose(n, float(ans), rel_tol=1e-9, abs_tol=1e-9) for n in nums)
        else:
            ok = " ".join(str(ans).split()).casefold() in " ".join(text.split()).casefold()
        if ok:
            return [Check(check_id, DET, "pass", "prose states the structured answer", provider=self.name)]
        return [Check(check_id, DET, "fail", f"the prose answer does not state the submitted structured answer {ans!r}",
                      provider=self.name)]


# Declarative, non-executable reference verifiers.
from . import formal  # noqa: E402,F401
from . import extra  # noqa: E402,F401
from .. import visual_eval  # noqa: E402,F401  (registers the visual_render provider)
