# Stdlib-only test-generation library.
#
# This file is BOTH importable on the host (for the harness's own unit tests of the generators) and embedded
# verbatim into the verifier programs that run inside the sandbox (see providers.build_program). It must stay
# dependency-free and must not use `from __future__`.
#
# Contents: declarative generators with deterministic boundary values (adversarial generation), shrinking
# (minimal counterexample extraction), bounded domain enumeration (exhaustive verification), a backtracking
# constraint solver (used when z3 is absent), and CandidateProcess, which runs untrusted candidate code in a
# CHILD interpreter so the verifier logic and oracle never share an address space with the candidate.
import ast as _ast
import itertools as _it
import json as _json
import math as _math
import random as _random
import subprocess as _sp
import sys as _sys
import threading as _th
import queue as _q
import time as _time


class Raised(Exception):
    """Stands in for an exception raised by the candidate (passed to property code as the 'result')."""

    def __init__(self, name, msg=""):
        super().__init__(f"{name}: {msg}" if msg else name)
        self.name, self.msg = name, msg


# ------------------------------------------------------------------------------ generators
# Descriptors are plain JSON: {"type": "int", "min": -5, "max": 5}, {"type": "list", "of": {...}, "max_len": 4},
# {"type": "str", "alphabet": "ab", "max_len": 3}, {"type": "float", "min": -1, "max": 1}, {"type": "bool"},
# {"type": "choice", "values": [...]}, {"type": "tuple", "of": [{...}, ...]}.
def _bounds(d, lo, hi):
    return d.get("min", lo), d.get("max", hi)


def gen_value(d, rng, size=1.0):
    t = d.get("type", "int")
    if t == "int":
        lo, hi = _bounds(d, -1000, 1000)
        return rng.randint(lo, hi)
    if t == "float":
        lo, hi = _bounds(d, -1000.0, 1000.0)
        return rng.uniform(lo, hi)
    if t == "bool":
        return rng.random() < 0.5
    if t == "choice":
        return rng.choice(d["values"])
    if t == "str":
        alpha = d.get("alphabet", "abc xyz012")
        n = rng.randint(d.get("min_len", 0), max(d.get("min_len", 0), d.get("max_len", 8)))
        return "".join(rng.choice(alpha) for _ in range(n))
    if t == "list":
        n = rng.randint(d.get("min_len", 0), max(d.get("min_len", 0), d.get("max_len", 8)))
        return [gen_value(d["of"], rng, size) for _ in range(n)]
    if t == "tuple":
        return [gen_value(x, rng, size) for x in d["of"]]
    raise ValueError(f"unknown generator type {t!r}")


def boundary_values(d):
    """Deterministic edge cases for one descriptor, most interesting first."""
    t = d.get("type", "int")
    if t == "int":
        lo, hi = _bounds(d, -1000, 1000)
        vals = [lo, hi, 0, 1, -1, 2, lo + 1, hi - 1]
        return _dedupe([v for v in vals if lo <= v <= hi])
    if t == "float":
        lo, hi = _bounds(d, -1000.0, 1000.0)
        vals = [lo, hi, 0.0, 1.0, -1.0, 0.5, 1e-9, -1e-9]
        return _dedupe([v for v in vals if lo <= v <= hi])
    if t == "bool":
        return [False, True]
    if t == "choice":
        return list(d["values"])
    if t == "str":
        alpha = d.get("alphabet", "abc xyz012")
        mx = d.get("max_len", 8)
        mn = d.get("min_len", 0)
        out = ["" if mn == 0 else alpha[0] * mn, alpha[0] * max(mn, 1), alpha[-1] * mx, alpha[: max(mn, min(mx, 2))]]
        return _dedupe([s for s in out if mn <= len(s) <= mx])
    if t == "list":
        mx, mn = d.get("max_len", 8), d.get("min_len", 0)
        inner = boundary_values(d["of"])
        out = [[]] if mn == 0 else []
        if inner:
            out += [[inner[0]] * max(mn, 1), [inner[-1]] * mx, [inner[0], inner[-1]][: max(mn, 2)] if mx >= 2 else [inner[0]],
                    sorted(inner)[:mx] if _sortable(inner) else inner[:mx], list(reversed(sorted(inner)))[:mx] if _sortable(inner) else inner[:mx]]
        return _dedupe([v for v in out if mn <= len(v) <= mx])
    if t == "tuple":
        parts = [boundary_values(x) or [gen_value(x, _random.Random(0))] for x in d["of"]]
        return [list(p) for p in _it.islice(_it.product(*parts), 32)]
    return []


def _sortable(xs):
    try:
        sorted(xs)
        return True
    except TypeError:
        return False


def _dedupe(xs):
    seen, out = set(), []
    for x in xs:
        k = _json.dumps(x, sort_keys=True, default=str)
        if k not in seen:
            seen.add(k)
            out.append(x)
    return out


def simplest(d):
    t = d.get("type", "int")
    if t == "int":
        lo, hi = _bounds(d, -1000, 1000)
        return min(max(0, lo), hi)
    if t == "float":
        lo, hi = _bounds(d, -1000.0, 1000.0)
        return min(max(0.0, lo), hi)
    if t == "bool":
        return False
    if t == "choice":
        return d["values"][0]
    if t == "str":
        return d.get("alphabet", "abc xyz012")[0] * d.get("min_len", 0)
    if t == "list":
        return [simplest(d["of"]) for _ in range(d.get("min_len", 0))]
    if t == "tuple":
        return [simplest(x) for x in d["of"]]
    return None


def boundary_args(descs, cap=200):
    """Argument tuples built from boundary values: each argument varied alone against simplest values for the
    others, then (when small) all combinations of boundary values."""
    per = [boundary_values(d) for d in descs]
    base = [simplest(d) for d in descs]
    out = [list(base)]
    for i, vals in enumerate(per):
        for v in vals:
            a = list(base)
            a[i] = v
            out.append(a)
    prod = 1
    for vals in per:
        prod *= max(1, len(vals))
    if prod <= 2000:
        out += [list(c) for c in _it.product(*[v or [b] for v, b in zip(per, base)])]
    return _dedupe(out)[:cap]


def random_args(descs, rng):
    return [gen_value(d, rng) for d in descs]


def _in_bounds(d, v):
    t = d.get("type", "int")
    try:
        if t in ("int", "float"):
            lo, hi = _bounds(d, -_math.inf, _math.inf)
            return lo <= v <= hi
        if t == "str":
            alpha = d.get("alphabet", "abc xyz012")
            return d.get("min_len", 0) <= len(v) <= d.get("max_len", 8) and all(c in alpha for c in v)
        if t == "list":
            return d.get("min_len", 0) <= len(v) <= d.get("max_len", 8) and all(_in_bounds(d["of"], x) for x in v)
        if t == "choice":
            return v in d["values"]
        if t == "tuple":
            return len(v) == len(d["of"]) and all(_in_bounds(x, y) for x, y in zip(d["of"], v))
    except TypeError:
        return False
    return True


def shrink_value(d, v):
    """Yield strictly simpler values that are still inside the descriptor's domain, simplest first."""
    t = d.get("type", "int")
    cands = []
    if t == "int":
        target = simplest(d)
        if v != target:
            cands += [target, v // 2 if v > 0 else -((-v) // 2), v - 1 if v > target else v + 1]
            cands = [c for c in cands if abs(c - target) < abs(v - target)]
    elif t == "float":
        target = simplest(d)
        if v != target:
            cands += [target, float(int(v)), v / 2]
            cands = [c for c in cands if c != v and abs(c - target) <= abs(v - target)]
    elif t == "str":
        mn = d.get("min_len", 0)
        a0 = d.get("alphabet", "abc xyz012")[0]
        if len(v) > mn:
            cands += [v[:mn], v[: len(v) // 2] if len(v) // 2 >= mn else v, v[1:], v[:-1]]
        cands += [v[:i] + a0 + v[i + 1:] for i, c in enumerate(v) if c != a0]
        cands = [c for c in cands if c != v]
    elif t == "list":
        mn = d.get("min_len", 0)
        if len(v) > mn:
            cands += [v[:mn], v[: max(mn, len(v) // 2)]]
            cands += [v[:i] + v[i + 1:] for i in range(len(v))]
        for i, x in enumerate(v):
            for s in shrink_value(d["of"], x):
                cands.append(v[:i] + [s] + v[i + 1:])
        cands = [c for c in cands if c != v]
    elif t == "tuple":
        for i, (dd, x) in enumerate(zip(d["of"], v)):
            for s in shrink_value(dd, x):
                cands.append(v[:i] + [s] + v[i + 1:])
    elif t == "bool":
        if v:
            cands.append(False)
    seen = set()
    for c in cands:
        k = _json.dumps(c, default=str)
        if k not in seen and _in_bounds(d, c):
            seen.add(k)
            yield c


def shrink_args(descs, args, still_fails, budget=400):
    """Greedy fixed-point shrinking of an argument list. `still_fails(args) -> bool` re-runs the candidate."""
    cur = [x for x in args]
    calls = 0
    improved = True
    while improved and calls < budget:
        improved = False
        for i, d in enumerate(descs):
            for s in shrink_value(d, cur[i]):
                if calls >= budget:
                    break
                calls += 1
                trial = cur[:i] + [s] + cur[i + 1:]
                if still_fails(trial):
                    cur, improved = trial, True
                    break
            if improved:
                break
    return cur


# ------------------------------------------------------------------------------ bounded enumeration
def domain_size(d):
    t = d.get("type", "int")
    if t == "int":
        lo, hi = d.get("min"), d.get("max")
        return None if lo is None or hi is None else max(0, hi - lo + 1)
    if t == "bool":
        return 2
    if t == "choice":
        return len(d["values"])
    if t == "str":
        a, mx, mn = len(d.get("alphabet", "ab")), d.get("max_len", 3), d.get("min_len", 0)
        return sum(a ** n for n in range(mn, mx + 1))
    if t == "list":
        s = domain_size(d["of"])
        if s is None:
            return None
        return sum(s ** n for n in range(d.get("min_len", 0), d.get("max_len", 3) + 1))
    if t == "tuple":
        total = 1
        for x in d["of"]:
            s = domain_size(x)
            if s is None:
                return None
            total *= s
        return total
    return None


def enumerate_domain(d):
    """All values of a finite descriptor, smallest first."""
    t = d.get("type", "int")
    if t == "int":
        lo, hi = d["min"], d["max"]
        order = sorted(range(lo, hi + 1), key=lambda x: (abs(x), x))
        yield from order
    elif t == "bool":
        yield False
        yield True
    elif t == "choice":
        yield from d["values"]
    elif t == "str":
        alpha = d.get("alphabet", "ab")
        for n in range(d.get("min_len", 0), d.get("max_len", 3) + 1):
            for c in _it.product(alpha, repeat=n):
                yield "".join(c)
    elif t == "list":
        for n in range(d.get("min_len", 0), d.get("max_len", 3) + 1):
            for c in _it.product(*[list(enumerate_domain(d["of"])) for _ in range(n)]):
                yield list(c)
    elif t == "tuple":
        for c in _it.product(*[list(enumerate_domain(x)) for x in d["of"]]):
            yield list(c)
    else:
        raise ValueError(f"descriptor {t!r} is not finite")


def enumerate_args(descs, cap=200000):
    """(args iterator, total) or (None, reason) when the product is not a bounded problem."""
    total = 1
    for d in descs:
        s = domain_size(d)
        if s is None:
            return None, "an argument domain is unbounded"
        total *= s
    if total > cap:
        return None, f"domain has {total} points, over the exhaustive-enumeration cap {cap}"
    pools = [list(enumerate_domain(d)) for d in descs]
    return (list(c) for c in _it.product(*pools)), total


# ------------------------------------------------------------------------------ constraint solving (no z3)
_SAFE = {"abs": abs, "min": min, "max": max, "sum": sum, "len": len, "all": all, "any": any, "range": range,
         "sorted": sorted, "set": set, "list": list, "tuple": tuple, "int": int, "float": float, "round": round,
         "math": _math, "True": True, "False": False, "None": None, "pow": pow, "divmod": divmod}


def solve_csp(domains, constraints, limit=2, node_limit=2_000_000, objective=None, sense="max"):
    """Backtracking search with constraint checking as soon as a constraint's variables are all assigned.
    Returns dict(solutions=[...], count=n, exhausted=bool, nodes=n, best=...)."""
    names = sorted(domains, key=lambda n: len(domains[n]))
    comp = []
    for src in constraints:
        tree = _ast.parse(src, mode="eval")
        vs = {n.id for n in _ast.walk(tree) if isinstance(n, _ast.Name)} & set(domains)
        comp.append((src, compile(tree, "<constraint>", "eval"), vs))
    state = {"nodes": 0, "count": 0, "sols": [], "best": None, "best_a": None, "cut": False}
    pos = {n: i for i, n in enumerate(names)}
    by_last = {i: [] for i in range(len(names) + 1)}
    for src, code, vs in comp:
        by_last[max((pos[v] for v in vs), default=0)].append((src, code))
    obj = compile(_ast.parse(objective, mode="eval"), "<objective>", "eval") if objective else None

    def ok(i, a):
        for src, code in by_last.get(i, []):
            try:
                if not eval(code, {"__builtins__": _SAFE}, a):
                    return False
            except Exception:
                return False
        return True

    def rec(i, a):
        if state["cut"]:
            return
        if i == len(names):
            state["count"] += 1
            if len(state["sols"]) < limit:
                state["sols"].append(dict(a))
            if obj is not None:
                v = eval(obj, {"__builtins__": _SAFE}, a)
                if state["best"] is None or (v > state["best"] if sense == "max" else v < state["best"]):
                    state["best"], state["best_a"] = v, dict(a)
            elif state["count"] >= limit:
                state["cut"] = True
            return
        n = names[i]
        for v in domains[n]:
            state["nodes"] += 1
            if state["nodes"] > node_limit:
                state["cut"] = True
                return
            a[n] = v
            if ok(i, a):
                rec(i + 1, a)
            del a[n]

    if not names:
        return {"solutions": [], "count": 0, "exhausted": True, "nodes": 0, "best": None, "best_a": None}
    rec(0, {})
    return {"solutions": state["sols"], "count": state["count"], "exhausted": not state["cut"],
            "nodes": state["nodes"], "best": state["best"], "best_a": state["best_a"]}


# ------------------------------------------------------------------------------ candidate isolation
_CHILD = r'''
import sys, json, io, traceback
def _norm(o):
    if isinstance(o, (set, frozenset)):
        try: return sorted(o)
        except Exception: return list(o)
    return str(o)
_out = sys.stdout
_msg = json.loads(sys.stdin.readline())
_ns = {"__name__": "candidate"}
_real_stdin = sys.stdin
_err = None
try:
    sys.stdout = io.StringIO()
    exec(compile(_msg["code"], "candidate.py", "exec"), _ns)
    _fn = _ns[_msg["entry"]]
except BaseException as e:
    _err = type(e).__name__ + ": " + str(e)[:300]
finally:
    sys.stdout = _out
_tag = _msg["tag"]
def _send(o):
    _out.write(_tag + json.dumps(o, default=_norm) + "\n"); _out.flush()
_send({"loaded": _err is None, "error": _err})
for _line in _real_stdin:
    try:
        _args = json.loads(_line)
    except Exception:
        break
    try:
        sys.stdout = io.StringIO()
        _r = _fn(*_args)
        sys.stdout = _out
        _send({"ok": json.loads(json.dumps(_r, default=_norm))})
    except BaseException as e:
        sys.stdout = _out
        _send({"raise": type(e).__name__, "msg": str(e)[:200]})
'''


class CandidateProcess:
    """Runs candidate source in a child interpreter inside the verifier sandbox.

    Refuses execution if the child cannot start; never executes candidate code in the oracle's interpreter.
    """

    def __init__(self, code, entry, timeout=5.0):
        self.code, self.entry, self.timeout = code, entry, timeout
        self.isolated = True
        self.load_error = None
        self._p = None
        self.start_error = None
        self._tag = "@@C" + "%016x" % _random.SystemRandom().getrandbits(64) + "@@"
        self._start()

    def _start(self):
        self._p = None
        try:
            self._p = _sp.Popen([_sys.executable, "-I", "-c", _CHILD], stdin=_sp.PIPE, stdout=_sp.PIPE, stderr=_sp.DEVNULL,
                                text=True, bufsize=1)
            self._q = _q.Queue(maxsize=64)
            p, q = self._p, self._q

            def pump():
                try:
                    for line in iter(lambda: p.stdout.readline(262145), ""):
                        if len(line) > 262144:
                            return
                        q.put(line, timeout=1)
                except (OSError, ValueError, _q.Full):
                    pass
                finally:
                    try:
                        q.put(None, timeout=1)
                    except _q.Full:
                        pass
            self._pump_thread = _th.Thread(target=pump, daemon=True)
            self._pump_thread.start()
            self._p.stdin.write(_json.dumps({"code": self.code, "entry": self.entry, "tag": self._tag}) + "\n")
            self._p.stdin.flush()
            first = self._read(max(self.timeout, 10.0))
            if first is None:
                self.load_error = "Timeout or premature exit during candidate initialization"
                self._kill()
                return
            if not first.get("loaded"):
                self.load_error = first.get("error") or "load failed"
        except (OSError, ValueError) as e:
            self._kill()
            self.isolated = False
            self.start_error = f"candidate subprocess unavailable: {type(e).__name__}: {str(e)[:200]}"

    def _read(self, timeout):
        deadline = _time.monotonic() + timeout
        try:
            while (remaining := deadline - _time.monotonic()) > 0:
                line = self._q.get(timeout=remaining)
                if line is None:
                    return None
                if line.startswith(self._tag):
                    result = _json.loads(line[len(self._tag):])
                    return result if isinstance(result, dict) else None
        except (_q.Empty, ValueError):
            pass
        return None

    def _kill(self):
        p, self._p = self._p, None
        if p is not None:
            try:
                p.kill()
            except OSError:
                pass
            try:
                p.wait(timeout=1)
            except (OSError, _sp.TimeoutExpired):
                pass
            try:
                p.stdin.close()
            except (OSError, ValueError):
                pass
            pump = getattr(self, "_pump_thread", None)
            if pump is not None:
                pump.join(timeout=0.2)
            if pump is None or not pump.is_alive():
                try:
                    p.stdout.close()
                except (OSError, ValueError):
                    pass

    def call(self, args):
        """-> ("ok", value) | ("raise", name) | ("timeout", None) | ("error", msg) | ("unavailable", msg)."""
        if self.load_error:
            return ("error", self.load_error)
        if not self.isolated:
            return ("unavailable", self.start_error)
        if self._p is None or self._p.poll() is not None:
            self._kill()
            self._start()
            if self.load_error:
                return ("error", self.load_error)
            if not self.isolated:
                return self.call(args)
        try:
            self._p.stdin.write(_json.dumps(args, default=str) + "\n")
            self._p.stdin.flush()
        except (OSError, ValueError):
            return ("error", "candidate process died")
        r = self._read(self.timeout)
        if r is None:
            self._kill()
            self._p = None
            return ("timeout", None)
        if "ok" in r:
            return ("ok", r["ok"])
        return ("raise", r.get("raise", "Exception"))

    def close(self):
        self._kill()


def as_result(status, value):
    """Map CandidateProcess.call output to the value handed to property code (exceptions become Raised)."""
    if status == "ok":
        return value
    if status == "raise":
        return Raised(value or "Exception")
    if status == "timeout":
        return Raised("Timeout", "candidate exceeded the per-call time limit")
    return Raised("Error", str(value))
