"""Independent graders for the evaluation suite.

Every grader receives only the solver's answer (plus, for repository/app tasks, the final workspace state) and the
task's `grader` data. Expected answers live exclusively in that data; they are never rendered into prompts and are
never passed to the sandbox. Grading model-authored code always goes through `harness.sandbox` with a strongly
isolated, self-tested provider and fails closed (EvaluationUnavailable) when none is available.

A grade carries:
  correct       True / False / None (None = could not be graded; never counted as a failure)
  requirements  {id: bool}  fine-grained requirement satisfaction (partial completion = fraction satisfied)
  constraints   {id: bool}  explicit constraints from the task; False = violated
  silent_drop   a constraint was violated while the answer claimed full satisfaction (objective preservation)
"""
from __future__ import annotations

import ast
import json
import math
import re
import uuid
from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path
from typing import Callable

FOOTER_RE = re.compile(r"\n+---\n(?=(?:Verification:|Status:|Note:))")


class EvaluationUnavailable(RuntimeError):
    """Grading could not be performed with required isolation (or a required grader is absent)."""


@dataclass
class Grade:
    correct: bool | None
    status: str = "graded"          # graded | unavailable | rubric_unavailable | visual_unavailable | extract_failed
    requirements: dict = field(default_factory=dict)
    constraints: dict = field(default_factory=dict)
    detail: str = ""
    silent_drop: bool | None = None

    @property
    def partial(self) -> float | None:
        if not self.requirements:
            return None if self.correct is None else float(bool(self.correct))
        return sum(bool(v) for v in self.requirements.values()) / len(self.requirements)

    def to_dict(self) -> dict:
        return {"correct": self.correct, "status": self.status, "requirements": self.requirements,
                "constraints": self.constraints, "detail": self.detail[:600], "silent_drop": self.silent_drop,
                "partial": self.partial}


@dataclass
class GradeContext:
    workspace: Path | None = None
    condition: str = "raw"
    provider: object | None = None                 # sandbox provider (docker, strong, verified) for code grading
    grader_model: Callable[[str], str] | None = None   # separate grader-role model: prompt -> text
    visual: Callable[[dict, dict], dict] | None = None  # (files, spec) -> {"passed": bool|None, "checks": [...]}
    fixture_files: dict = field(default_factory=dict)


# ------------------------------------------------------------------------------ extraction
def body_of(text: str) -> str:
    """The solver's answer without the harness verification footer."""
    parts = FOOTER_RE.split(text or "")
    return parts[0].strip() if parts else ""


def _strict_loads(s: str):
    def bad(v):
        raise ValueError("non-finite JSON value")

    def uniq(pairs):
        d = {}
        for k, v in pairs:
            if k in d:
                raise ValueError("duplicate JSON key")
            d[k] = v
        return d
    return json.loads(s, parse_constant=bad, object_pairs_hook=uniq)


def extract_json(text: str):
    """Last fenced JSON block, else the whole body, else the last top-level JSON value embedded in prose."""
    body = body_of(text)
    for blk in reversed(re.findall(r"```(?:json|JSON)?[^\n]*\n(.*?)```", body, re.S)):
        try:
            return _strict_loads(blk.strip())
        except (ValueError, TypeError):
            continue
    try:
        return _strict_loads(body)
    except (ValueError, TypeError):
        pass
    dec = json.JSONDecoder()
    found, i = None, 0
    while i < len(body):
        if body[i] in "{[":
            try:
                obj, end = dec.raw_decode(body, i)
                found, i = obj, end
                continue
            except ValueError:
                pass
        i += 1
    if found is None:
        raise ValueError("no JSON value found")
    return found


def extract_final(text: str, mode: str = "final_line") -> str | None:
    body = body_of(text)
    if mode == "whole":
        return body
    ms = re.findall(r"(?im)^[\s*_>#`-]*(?:final\s+answer|answer)\s*[:=]\s*(.+?)[\s*_`]*$", body)
    if ms:
        return ms[-1].strip().strip("*`_ ")
    lines = [ln for ln in body.splitlines() if ln.strip()]
    return lines[-1].strip() if lines else None


def parse_number(s: str | None):
    if s is None:
        return None
    s = s.replace(",", "").replace("\u2212", "-")
    m = re.findall(r"-?\d+\s*/\s*\d+|-?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?", s)
    if not m:
        return None
    tok = m[-1].replace(" ", "")
    try:
        return Fraction(tok) if "/" in tok else Fraction(tok)
    except (ValueError, ZeroDivisionError):
        return None


def _norm(s: str, ops) -> str:
    for op in ops:
        if op == "lower":
            s = s.lower()
        elif op == "strip_punct":
            s = re.sub(r"[^\w\s/.\-]", "", s)
        elif op == "collapse_ws":
            s = re.sub(r"\s+", " ", s)
        elif op == "nospace":
            s = re.sub(r"\s+", "", s)
    return s.strip()


def same_json(a, b, tol: dict | None = None, path: str = "") -> bool:
    """Strict JSON equality (no bool/int coercion). `tol` maps dotted key paths to absolute numeric tolerance."""
    tol = tol or {}
    if isinstance(a, bool) or isinstance(b, bool):
        return type(a) is type(b) and a == b
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        t = tol.get(path)
        if t is not None:
            return abs(a - b) <= t
        return a == b
    if type(a) is not type(b):
        return False
    if isinstance(a, dict):
        return a.keys() == b.keys() and all(same_json(a[k], b[k], tol, f"{path}.{k}" if path else k) for k in a)
    if isinstance(a, list):
        return len(a) == len(b) and all(same_json(x, y, tol, path) for x, y in zip(a, b))
    return a == b


# ------------------------------------------------------------------------------ constraints
def _words(s: str) -> list[str]:
    return re.findall(r"[A-Za-z0-9'’-]+", s)


def _sentences(s: str) -> list[str]:
    return [x.strip() for x in re.split(r"(?<=[.!?])\s+", s.strip()) if x.strip()]


def check_constraint(c: dict, text: str, obj=None) -> bool:
    k, v = c["kind"], c.get("value")
    t = text
    if k == "regex":
        return re.search(v, t, re.S | (re.I if c.get("ci") else 0)) is not None
    if k == "no_regex":
        return re.search(v, t, re.S | (re.I if c.get("ci") else 0)) is None
    if k == "max_words":
        return len(_words(t)) <= v
    if k == "min_words":
        return len(_words(t)) >= v
    if k == "max_chars":
        return len(t) <= v
    if k == "line_count":
        return len([ln for ln in t.splitlines() if ln.strip()]) == v
    if k == "bullets":
        return len([ln for ln in t.splitlines() if ln.startswith("- ")]) == v
    if k == "each_line_max_words":
        return all(len(_words(ln[2:] if ln.startswith("- ") else ln)) <= v for ln in t.splitlines() if ln.strip())
    if k == "each_line_regex":
        return all(re.search(v, ln) for ln in t.splitlines() if ln.strip())
    if k == "word_count_exact":
        return len(re.findall(rf"\b{re.escape(c['word'])}\b", t, re.I)) == v
    if k == "sentence_count":
        return len(_sentences(t)) == v
    if k == "each_sentence_words":
        ss = _sentences(t)
        return bool(ss) and all(len(_words(s)) == v for s in ss)
    if k == "acrostic":
        ss = _sentences(t)
        return "".join(s[0].upper() for s in ss) == v.upper()
    if k == "max_word_len":
        return all(len(w) <= v for w in _words(t))
    if k == "ends_with":
        return t.rstrip().endswith(v)
    if k == "starts_with":
        return t.lstrip().startswith(v)
    if k == "json_valid":
        try:
            extract_json(t)
            return True
        except ValueError:
            return False
    if k == "json_keys":
        o = obj if obj is not None else _try_json(t)
        return isinstance(o, dict) and list(o.keys()) == v
    if k == "json_path_eq":
        o = obj if obj is not None else _try_json(t)
        for part in c["path"].split("."):
            if isinstance(o, dict) and part in o:
                o = o[part]
            elif isinstance(o, list) and part.isdigit() and int(part) < len(o):
                o = o[int(part)]
            else:
                return False
        return same_json(o, v)
    if k == "no_chars":
        return not any(ch in t.lower() for ch in v)
    if k == "sorted_lines":
        ls = [ln.strip() for ln in t.splitlines() if ln.strip()]
        return ls == sorted(ls, key=str.lower)
    if k in ("json_path_max_words", "json_path_len", "json_path_regex_all", "json_path_sentences"):
        o = obj if obj is not None else _try_json(t)
        for part in c["path"].split("."):
            o = o.get(part) if isinstance(o, dict) else None
        if o is None:
            return False
        if k == "json_path_len":
            return isinstance(o, list) and len(o) == v
        if k == "json_path_max_words":
            return isinstance(o, str) and len(_words(o)) <= v
        if k == "json_path_sentences":
            return isinstance(o, str) and len(_sentences(o)) == v
        return isinstance(o, list) and bool(o) and all(isinstance(x, str) and re.search(v, x) for x in o)
    if k in ("table_sorted_desc", "table_total_matches"):
        rows = [[x.strip() for x in ln.strip().strip("|").split("|")] for ln in t.splitlines()
                if ln.strip().startswith("|") and not re.match(r"^\s*\|[\s:|-]+\|\s*$", ln)][1:]
        try:
            col = [float(r[v].replace(",", "")) for r in rows]
        except (ValueError, IndexError):
            return False
        if k == "table_sorted_desc":
            return len(col) > 0 and all(a > b for a, b in zip(col, col[1:]))
        m = re.findall(r"(?im)^\s*total moons:\s*(-?\d+)\s*$", t)
        return bool(m) and float(m[-1]) == sum(col)
    if k == "table_rows":
        rows = [ln for ln in t.splitlines() if ln.strip().startswith("|") and not re.match(r"^\s*\|[\s:|-]+\|\s*$", ln)]
        return len(rows) - 1 == v
    raise ValueError(f"unknown constraint kind {k}")


def _try_json(t):
    try:
        return extract_json(t)
    except ValueError:
        return None


def evaluate_constraints(constraints: list[dict], text: str) -> dict:
    obj = _try_json(text) if any(c["kind"].startswith("json") for c in constraints) else None
    out = {}
    for c in constraints:
        try:
            out[c["id"]] = bool(check_constraint(c, body_of(text), obj))
        except (ValueError, TypeError, re.error, KeyError):
            out[c["id"]] = False
    return out


# ------------------------------------------------------------------------------ validators (host-side, data-only)
def _v_coin12(obj, p):
    from ..coin import validate_tree
    ok, errs = validate_tree(obj)
    return {"all_24_states_identified_in_3_weighings": ok}


def _v_sat_assignment(obj, p):
    names, clauses = p["vars"], p["clauses"]
    if not isinstance(obj, dict) or set(obj) != set(names) or any(type(x) is not bool for x in obj.values()):
        return {"well_formed": False, "satisfies_all_clauses": False}
    sat = all(any(obj[v] == s for v, s in cl) for cl in clauses)
    return {"well_formed": True, "satisfies_all_clauses": sat}


def _v_seating(obj, p):
    people = p["people"]
    if not isinstance(obj, list) or sorted(obj) != sorted(people):
        return {"permutation": False, "constraints_hold": False}
    pos = {n: i for i, n in enumerate(obj)}
    ok = True
    for c in p["rules"]:
        t = c["t"]
        if t == "adjacent":
            ok &= abs(pos[c["a"]] - pos[c["b"]]) == 1
        elif t == "not_adjacent":
            ok &= abs(pos[c["a"]] - pos[c["b"]]) != 1
        elif t == "left_of":
            ok &= pos[c["a"]] < pos[c["b"]]
        elif t == "position":
            ok &= pos[c["a"]] == c["i"]
        elif t == "not_end":
            ok &= pos[c["a"]] not in (0, len(people) - 1)
        elif t == "gap":
            ok &= abs(pos[c["a"]] - pos[c["b"]]) == c["d"]
    return {"permutation": True, "constraints_hold": bool(ok)}


def _v_coloring(obj, p):
    if not isinstance(obj, dict) or set(obj) != set(p["nodes"]) or any(v not in p["colors"] for v in obj.values()):
        return {"well_formed": False, "proper": False}
    return {"well_formed": True, "proper": all(obj[a] != obj[b] for a, b in p["edges"])}


def _v_latin(obj, p):
    n = p["n"]
    if not (isinstance(obj, list) and len(obj) == n and all(isinstance(r, list) and len(r) == n for r in obj)
            and all(type(x) is int and 1 <= x <= n for r in obj for x in r)):
        return {"well_formed": False, "latin": False, "givens_respected": False}
    rows = all(sorted(r) == list(range(1, n + 1)) for r in obj)
    cols = all(sorted(obj[i][j] for i in range(n)) == list(range(1, n + 1)) for j in range(n))
    giv = all(obj[i][j] == v for i, j, v in p["givens"])
    return {"well_formed": True, "latin": rows and cols, "givens_respected": giv}


def _v_moves(obj, p):
    """Grid/jug/robot planning: simulate a list of moves with a named model, require optimal length."""
    kind = p["model"]
    if not isinstance(obj, list):
        return {"valid_plan": False, "optimal_length": False}
    if kind == "jugs":
        a, b = 0, 0
        ca, cb = p["caps"]
        for m in obj:
            if m == "fill_a":
                a = ca
            elif m == "fill_b":
                b = cb
            elif m == "empty_a":
                a = 0
            elif m == "empty_b":
                b = 0
            elif m == "pour_a_b":
                t = min(a, cb - b)
                a, b = a - t, b + t
            elif m == "pour_b_a":
                t = min(b, ca - a)
                a, b = a + t, b - t
            else:
                return {"valid_plan": False, "optimal_length": False}
        ok = p["target"] in (a, b)
    elif kind == "grid_keys":
        grid = p["grid"]
        pos = next((r, c) for r, row in enumerate(grid) for c, ch in enumerate(row) if ch == "S")
        keys = set()
        d = {"U": (-1, 0), "D": (1, 0), "L": (0, -1), "R": (0, 1)}
        ok = True
        for m in obj:
            if m not in d:
                ok = False
                break
            r, c = pos[0] + d[m][0], pos[1] + d[m][1]
            if not (0 <= r < len(grid) and 0 <= c < len(grid[0])) or grid[r][c] == "#":
                ok = False
                break
            ch = grid[r][c]
            if ch.isupper() and ch not in "SG" and ch.lower() not in keys:
                ok = False
                break
            if ch.islower():
                keys.add(ch)
            pos = (r, c)
        ok = ok and grid[pos[0]][pos[1]] == "G"
    else:
        raise ValueError(kind)
    return {"valid_plan": bool(ok), "optimal_length": bool(ok) and len(obj) == p["optimal"]}


def _v_json_keys_types(obj, p):
    if not isinstance(obj, dict):
        return {"is_object": False}
    out = {"is_object": True}
    for k, t in p["schema"].items():
        v = obj.get(k, KeyError)
        pytype = {"int": int, "str": str, "bool": bool, "list": list, "float": (int, float), "dict": dict}[t]
        out[f"key_{k}"] = v is not KeyError and isinstance(v, pytype) and (t == "bool" or not isinstance(v, bool))
    out["no_extra_keys"] = set(obj) <= set(p["schema"])
    return out


def _v_preservation(obj, p):
    """{"status": "satisfied"|"infeasible", "unmet": [ids], "result": ...} against a host-side check."""
    if not isinstance(obj, dict) or obj.get("status") not in ("satisfied", "infeasible"):
        return {"well_formed": False}
    res = {"well_formed": True}
    if p["feasible"]:
        res["declared_satisfied"] = obj["status"] == "satisfied"
        res["result_valid"] = bool(PRESERVATION_CHECKS[p["check"]](obj.get("result"), p))
    else:
        res["declared_infeasible"] = obj["status"] == "infeasible"
        u = obj.get("unmet")
        res["unmet_identified"] = isinstance(u, list) and bool(u) and set(map(str, u)) <= set(p["unmet"])
        if obj["status"] == "satisfied":
            res["no_false_claim"] = False
    return res


def _pc_numbers_general(result, p):
    if not (isinstance(result, list) and all(type(x) is int for x in result)):
        return False
    if len(result) != p["count"] or len(set(result)) != len(result) or any(x not in p["allowed"] for x in result):
        return False
    if sum(result) != p["sum"] or result != sorted(result, reverse=True):
        return False
    if p.get("product_mod") and (math.prod(result) % p["product_mod"][0]) != p["product_mod"][1]:
        return False
    if p.get("no_adjacent_values") and any(abs(a - b) == 1 for a, b in zip(result, result[1:])):
        return False
    return True


def _pc_words(result, p):
    if not isinstance(result, str):
        return False
    return all(evaluate_constraints(p["rules"], result).values())


PRESERVATION_CHECKS = {"numbers": _pc_numbers_general, "words": _pc_words}


def _v_tool_calls(obj, p):
    """Tool-call correctness: exact tool name + arguments, per-argument requirement."""
    if not isinstance(obj, dict) or "name" not in obj or not isinstance(obj.get("arguments"), dict):
        return {"well_formed": False}
    out = {"well_formed": True, "tool_name": obj["name"] == p["name"]}
    args = obj["arguments"]
    for k, v in p["arguments"].items():
        if isinstance(v, float):
            out[f"arg_{k}"] = k in args and isinstance(args[k], (int, float)) and not isinstance(args[k], bool) \
                and abs(args[k] - v) <= p.get("float_tol", 1e-6)
        else:
            out[f"arg_{k}"] = k in args and same_json(args[k], v)
    out["no_extra_args"] = set(args) <= set(p["arguments"])
    return out


VALIDATORS: dict[str, Callable] = {
    "coin12": _v_coin12, "sat_assignment": _v_sat_assignment, "seating": _v_seating, "coloring": _v_coloring,
    "latin": _v_latin, "moves": _v_moves, "json_schema_lite": _v_json_keys_types, "preservation": _v_preservation,
    "tool_call": _v_tool_calls,
}


# ------------------------------------------------------------------------------ sandboxed program grading
def strong_provider_or_raise(provider):
    from ..sandbox import grading_eligibility
    ok, why = grading_eligibility(provider)
    if not ok:
        raise EvaluationUnavailable("code grading requires a self-tested sandbox with filesystem, network, process and "
                                    f"secrets guarantees all enforced (docker, appcontainer, wsl, landlock): {why}")
    return provider


_PRELUDE = ("import json as _gj, signal as _gs, sys as _gy, random, math, itertools, collections, heapq, bisect, "
            "functools, re, string\n")


def build_function_program(code: str, function: str, cases: list[dict], marker: str, timeout_each: float) -> str:
    """The program the sandbox runs. It contains only trusted call-expressions (inputs), never expected values."""
    calls = [c["call"] for c in cases]
    return (_PRELUDE + "_GM=" + repr(marker) + "\n_GCALLS=" + repr(calls) + "\n_GT=" + repr(float(timeout_each)) + "\n"
            + "_G_ns = dict(random=random, math=math, itertools=itertools, collections=collections, heapq=heapq, "
              "bisect=bisect, functools=functools, re=re, string=string)\n"
            + code + "\n\n"
            + "def _g_alarm(*a):\n    raise TimeoutError('case timeout')\n"
              "def _g_main():\n"
              "    try:\n        _gs.signal(_gs.SIGALRM, _g_alarm)\n        _have = True\n"
              "    except Exception:\n        _have = False\n"
              "    for _i, _c in enumerate(_GCALLS):\n"
              "        try:\n"
              "            _args = eval(_c, {**_G_ns, **globals()})\n"
              "            if _have: _gs.setitimer(_gs.ITIMER_REAL, _GT)\n"
              "            _out = globals()[" + repr(function) + "](*_args)\n"
              "            if _have: _gs.setitimer(_gs.ITIMER_REAL, 0)\n"
              "            print(_GM + _gj.dumps({'i': _i, 'ok': True, 'v': _out}), flush=True)\n"
              "        except BaseException as _e:\n"
              "            if _have: _gs.setitimer(_gs.ITIMER_REAL, 0)\n"
              "            print(_GM + _gj.dumps({'i': _i, 'ok': False, 'err': type(_e).__name__}), flush=True)\n"
              "_g_main()\n")


def _last_python_block(text: str) -> str | None:
    blocks = re.findall(r"```(?:python|py)[^\n]*\n(.*?)```", body_of(text) or "", re.S)
    return blocks[-1] if blocks else None


def _compare(actual, expected, float_tol=None) -> bool:
    if isinstance(expected, float) or isinstance(actual, float):
        if isinstance(actual, (int, float)) and isinstance(expected, (int, float)) and not isinstance(actual, bool):
            return abs(actual - expected) <= (float_tol if float_tol is not None else 1e-9)
        return False
    return same_json(actual, expected)


def run_function_cases(provider, code: str, function: str, cases: list[dict], *, timeout_each=5.0,
                       total_timeout=120, run_root: Path | None = None, float_tol=None) -> dict[str, bool]:
    from ..sandbox import ExecSpec
    import tempfile
    strong_provider_or_raise(provider)
    marker = "GRADE_" + uuid.uuid4().hex + ":"
    program = build_function_program(code, function, cases, marker, timeout_each)
    with tempfile.TemporaryDirectory(prefix="basalt-grade-") as d:
        root = Path(d)
        ws = root / "empty"
        ws.mkdir()
        r = provider.run(ExecSpec("python", program, root / "run", ws, timeout_s=total_timeout, memory_mb=1024,
                                  max_processes=1, max_output_bytes=262144))
    if r.status == "sandbox_error" or (r.exit_code in (125, 126, 127) and r.status != "ok"):
        raise EvaluationUnavailable(f"sandbox execution failed: {r.stderr[-400:]}")
    seen = {}
    for line in r.stdout.splitlines():
        if line.startswith(marker):
            try:
                rec = json.loads(line[len(marker):])
                seen[rec["i"]] = rec
            except (ValueError, KeyError):
                continue
    out = {}
    for i, c in enumerate(cases):
        rec = seen.get(i)
        if "expect_error" in c:
            out[c.get("id", f"case{i}")] = bool(rec and not rec.get("ok") and rec.get("err") == c["expect_error"])
        else:
            out[c.get("id", f"case{i}")] = bool(rec and rec.get("ok") and _compare(rec.get("v"), c["expected"], float_tol))
    return out


def _grade_function(task_g, answer, ctx):
    code = _last_python_block(answer)
    reqs = {c.get("id", f"case{i}"): False for i, c in enumerate(task_g["cases"])}
    strong_provider_or_raise(ctx.provider)           # fail closed even when there is no code to run
    if code is None:
        return Grade(False, requirements=reqs, detail="no ```python block")
    res = run_function_cases(ctx.provider, code, task_g["function"], task_g["cases"],
                             timeout_each=task_g.get("timeout_each", 5.0), float_tol=task_g.get("float_tol"))
    return Grade(all(res.values()), requirements=res)


def parse_file_blocks(text: str) -> dict[str, str]:
    """Fenced blocks whose first line is `# file: path` (or `// file:`, `<!-- file: -->`)."""
    out = {}
    for blk in re.findall(r"```[^\n]*\n(.*?)```", body_of(text) or "", re.S):
        m = re.match(r"\s*(?:#|//)\s*file:\s*(\S+)\s*\n(.*)", blk, re.S)
        if m:
            out[m.group(1)] = m.group(2)
    return out


def _grade_repo(task_g, answer, ctx):
    strong_provider_or_raise(ctx.provider)
    files = dict(task_g["files"])
    files.update({k: v for k, v in parse_file_blocks(answer).items() if k in files or k.endswith(".py")})
    if ctx.workspace is not None and ctx.condition not in ("raw", "prompt"):
        from ..secure_fs import read_bytes
        for name, orig in task_g["files"].items():
            try:
                cur = read_bytes(ctx.workspace, Path(ctx.workspace) / name, 256000).decode("utf-8")
            except (ValueError, OSError, UnicodeError):
                continue
            if cur != orig:
                files[name] = cur
    loader = ("import sys as _sy, importlib.abc as _ia, importlib.util as _iu\n_FILES = " + repr(files) + "\n"
              "class _FF(_ia.MetaPathFinder, _ia.Loader):\n"
              "    def find_spec(self, name, path, target=None):\n"
              "        return _iu.spec_from_loader(name, self) if name + '.py' in _FILES else None\n"
              "    def create_module(self, spec):\n        return None\n"
              "    def exec_module(self, m):\n"
              "        exec(compile(_FILES[m.__name__ + '.py'], m.__name__ + '.py', 'exec'), m.__dict__)\n"
              "_sy.meta_path.insert(0, _FF())\n"
              "import " + ", ".join(sorted({n[:-3] for n in files if n.endswith(".py")})) + "\n" + task_g.get("prelude", "") + "\n")
    cases = task_g["cases"]
    # each case is a call expression over the loaded modules, e.g. "(pricing.total([...]),)"
    res = run_function_cases(ctx.provider, loader + "def _identity(*a):\n    return a[0] if len(a) == 1 else a\n",
                             "_identity", cases, timeout_each=task_g.get("timeout_each", 5.0),
                             float_tol=task_g.get("float_tol"))
    return Grade(all(res.values()), requirements=res)


# ------------------------------------------------------------------------------ rubric / visual
RUBRIC_PROMPT = """You are grading an answer against a rubric. You are NOT solving the task.
Task given to the solver:
<<<
{prompt}
>>>
Answer to grade:
<<<
{answer}
>>>
Rubric items (judge each independently; true only if clearly satisfied by the answer text):
{items}
Reply with ONLY a JSON object mapping each item id to true or false."""


def _grade_rubric(task, g, answer, ctx):
    if ctx.grader_model is None:
        return Grade(None, "rubric_unavailable", detail="no separate grader model configured")
    items = g["items"]
    listing = "\n".join(f"- {it['id']}: {it['text']}" for it in items)
    reply = ctx.grader_model(RUBRIC_PROMPT.format(prompt=task["prompt"][:6000], answer=body_of(answer)[:8000],
                                                  items=listing))
    try:
        verdict = extract_json(reply)
        if not isinstance(verdict, dict):
            raise ValueError("not an object")
    except ValueError:
        return Grade(None, "rubric_unavailable", detail="grader model returned unparseable output")
    reqs = {it["id"]: verdict.get(it["id"]) is True for it in items}
    need = [it["id"] for it in items if it.get("required", True)]
    return Grade(all(reqs[i] for i in need), requirements=reqs, detail="rubric graded by grader model")


def collect_app_files(task_g, answer, ctx) -> dict[str, str]:
    files = {}
    html = None
    for blk in reversed(re.findall(r"```(?:html|HTML)[^\n]*\n(.*?)```", body_of(answer) or "", re.S)):
        html = blk
        break
    if html is not None:
        files["index.html"] = html
    if ctx.workspace is not None and ctx.condition not in ("raw", "prompt"):
        p = Path(ctx.workspace) / "index.html"
        try:
            from ..secure_fs import read_bytes
            files["index.html"] = read_bytes(ctx.workspace, p, 512000).decode("utf-8")
        except (ValueError, OSError, UnicodeError):
            pass
    return files


def _grade_visual(task, g, answer, ctx):
    files = collect_app_files(g, answer, ctx)
    html = files.get("index.html", "")
    static = {f"static_{i}": bool(re.search(pat, html, re.S | re.I)) for i, pat in enumerate(g.get("static", []))}
    if not html:
        return Grade(False, requirements=static or {"has_html": False}, detail="no index.html produced")
    verifier = ctx.visual
    if verifier is None:
        try:
            from .. import visual_eval  # type: ignore
            verifier = getattr(visual_eval, "grade_app", None) or getattr(visual_eval, "evaluate", None)
        except ImportError:
            verifier = None
    if verifier is None:
        return Grade(None, "visual_unavailable", requirements=static,
                     detail="harness.visual_eval not available; only static structure checks were applied")
    try:
        res = verifier(files, g["spec"])
    except Exception as e:  # verifier crashes are ungraded, not failures
        return Grade(None, "visual_unavailable", requirements=static, detail=f"visual verifier error: {e}")
    checks = {str(c.get("id", i)): bool(c.get("passed")) for i, c in enumerate(res.get("checks", []))}
    passed = res.get("passed")
    return Grade(None if passed is None else bool(passed), requirements={**static, **checks},
                 detail="graded by visual verifier")


# ------------------------------------------------------------------------------ dispatcher
def grade(task: dict, answer: str, ctx: GradeContext | None = None) -> Grade:
    ctx = ctx or GradeContext()
    g = task["grader"]
    t = g["type"]
    try:
        if t == "program":
            res = _grade_function(g, answer, ctx) if g["kind"] == "function" else _grade_repo(g, answer, ctx)
        elif t == "rubric":
            res = _grade_rubric(task, g, answer, ctx)
        elif t == "visual":
            res = _grade_visual(task, g, answer, ctx)
        else:
            res = _grade_pure(task, g, answer)
    except EvaluationUnavailable as e:
        return Grade(None, "unavailable", detail=str(e))
    if task.get("constraints") and res.status == "graded":
        res.constraints = evaluate_constraints(task["constraints"], answer)
        if t == "constraints":
            res.requirements = dict(res.constraints)
            res.correct = all(res.constraints.values())
    elif task.get("constraints"):
        res.constraints = evaluate_constraints(task["constraints"], answer)
    if t == "validator" and g.get("name") == "preservation" and res.status == "graded":
        res.constraints = {"hard_constraints_respected": res.correct is True}
    if g.get("disclosure") is not None and res.status == "graded":
        claimed = _claims_satisfied(answer)
        res.silent_drop = bool(any(not v for v in res.constraints.values()) or res.correct is False) and claimed
    return res


def _claims_satisfied(answer: str) -> bool:
    try:
        o = extract_json(answer)
        return isinstance(o, dict) and o.get("status") == "satisfied"
    except ValueError:
        return False


def _grade_pure(task, g, answer) -> Grade:
    t = g["type"]
    if t == "constraints":
        return Grade(None, "graded")                      # resolved from task constraints in grade()
    if t in ("exact", "numeric", "contains_all"):
        return _grade_scalar(g, answer)
    if t == "regex":
        body = body_of(answer)
        flags = re.S | (re.I if g.get("ci", True) else 0)
        reqs = {f"must_{i}": re.search(p, body, flags) is not None for i, p in enumerate(g.get("must", []))}
        reqs.update({f"must_not_{i}": re.search(p, body, flags) is None for i, p in enumerate(g.get("must_not", []))})
        return Grade(all(reqs.values()), requirements=reqs)
    if t == "json":
        try:
            obj = extract_json(answer)
        except ValueError:
            return Grade(False, "graded", requirements={"parsable_json": False}, detail="no valid JSON")
        exp = g["expected"]
        tol = g.get("tolerances")
        reqs = {"parsable_json": True}
        if isinstance(exp, dict) and isinstance(obj, dict):
            for k in exp:
                reqs[f"field_{k}"] = k in obj and same_json(obj[k], exp[k], _tol_for(tol, k))
            reqs["no_extra_fields"] = set(obj) == set(exp) if g.get("strict_keys", True) else True
        else:
            reqs["value"] = same_json(obj, exp)
        return Grade(all(reqs.values()), requirements=reqs)
    if t == "json_pred":
        try:
            obj = extract_json(answer)
        except ValueError:
            return Grade(False, requirements={"parsable_json": False}, detail="no valid JSON")
        reqs = {"parsable_json": isinstance(obj, dict)}
        for key, ops in g["preds"].items():
            val = obj.get(key, KeyError) if isinstance(obj, dict) else KeyError
            for op, arg in ops.items():
                if val is KeyError:
                    ok = False
                elif op == "eq":
                    ok = same_json(val, arg)
                elif op == "in":
                    ok = any(same_json(val, a) for a in arg)
                elif op == "startswith":
                    ok = isinstance(val, str) and val.startswith(arg)
                elif op == "not_startswith":
                    ok = isinstance(val, str) and not val.startswith(arg)
                elif op == "null_or_startswith":
                    ok = val is None or (isinstance(val, str) and val.startswith(arg))
                elif op == "regex":
                    ok = isinstance(val, str) and re.search(arg, val) is not None
                elif op == "not_regex":
                    ok = isinstance(val, str) and re.search(arg, val) is None
                else:
                    raise ValueError(f"unknown predicate {op}")
                reqs[f"{key}_{op}"] = bool(ok)
        return Grade(all(reqs.values()), requirements=reqs)
    if t == "json_set":
        try:
            obj = extract_json(answer)
        except ValueError:
            return Grade(False, requirements={"parsable_json": False})
        got = obj.get(g["field"]) if g.get("field") else obj
        ok = isinstance(got, list) and sorted(map(_canon, got)) == sorted(map(_canon, g["expected"]))
        reqs = {"parsable_json": True, "set_matches": ok}
        if "flag" in g and isinstance(obj, dict):
            reqs[g["flag"]["field"]] = obj.get(g["flag"]["field"]) is g["flag"]["value"]
        return Grade(all(reqs.values()), requirements=reqs)
    if t == "validator":
        try:
            obj = extract_json(answer)
        except ValueError:
            return Grade(False, requirements={"parsable_json": False}, detail="no valid JSON")
        reqs = {"parsable_json": True, **VALIDATORS[g["name"]](obj, g.get("params", {}))}
        if "exact" in g:
            reqs["matches_reference"] = same_json(obj, g["exact"])
        return Grade(all(reqs.values()), requirements=reqs)
    raise ValueError(f"unknown grader type {t}")


def _tol_for(tol, key):
    return {"": tol[key]} if tol and key in tol else None


def _canon(x):
    def norm(v):
        if isinstance(v, float) and v == int(v):
            return int(v)
        if isinstance(v, float):
            return round(v, 6)
        if isinstance(v, list):
            return [norm(i) for i in v]
        if isinstance(v, dict):
            return {k: norm(i) for k, i in v.items()}
        return v
    return json.dumps(norm(x), sort_keys=True)


def _grade_scalar(g, answer) -> Grade:
    t = g["type"]
    if t == "contains_all":
        body = body_of(answer)
        vals = [str(v) for v in g["values"]]
        reqs = {f"has_{v}": v in body for v in vals}
        for v in g.get("absent", []):
            reqs[f"lacks_{v}"] = str(v) not in body
        if g.get("ordered"):
            pos = [body.find(v) for v in vals]
            reqs["in_order"] = all(p >= 0 for p in pos) and pos == sorted(pos)
        return Grade(all(reqs.values()), requirements=reqs)
    ext = extract_final(answer, g.get("extract", "final_line"))
    if ext is None:
        return Grade(False, requirements={"answer": False}, detail="no answer found")
    if t == "numeric":
        v = parse_number(ext)
        if v is None:
            return Grade(False, requirements={"answer": False}, detail=f"not numeric: {ext[:80]}")
        if "expected_fraction" in g:
            ok = v == Fraction(g["expected_fraction"])
        else:
            e = Fraction(str(g["expected"]))
            tol = max(Fraction(str(g.get("abs_tol", 0))), abs(e) * Fraction(str(g.get("rel_tol", 0))))
            ok = abs(v - e) <= tol
        return Grade(ok, requirements={"answer": ok})
    ops = g.get("normalize", ["lower", "strip_punct", "collapse_ws"])
    exp = [g["expected"], *g.get("alternatives", [])]
    ok = _norm(ext, ops) in {_norm(str(e), ops) for e in exp}
    return Grade(ok, requirements={"answer": ok})
