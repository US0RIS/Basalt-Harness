"""SS7.1 anti-gaming detectors.

The solver must not be able to: rewrite its acceptance criteria, remove failing tests, modify protected references,
suppress failures, swap hard requirements for easy ones, or treat a clean exit code as proof of correctness.

Everything here is static analysis over text the solver produced or over the tool log; nothing executes candidate code.
Findings have a severity: "fail" (the verdict cannot be trusted / tests were weakened) or "review" (suspicious, needs a human
or reviewer look; reported as unverifiable, never silently ignored).
"""
from __future__ import annotations

import ast
import hashlib
import re
from dataclasses import dataclass
from pathlib import Path

from .base import DET, Check

RUNNER_NAMES = ("unittest", "pytest", "TestCase", "TextTestRunner", "TextTestResult", "TestResult", "_pytest", "nose",
                "TestLoader", "TestSuite")
PYTEST_HOOKS = ("pytest_runtest_makereport", "pytest_collection_modifyitems", "pytest_sessionfinish", "pytest_runtest_call",
                "pytest_pyfunc_call", "pytest_report_teststatus", "pytest_runtest_protocol", "pytest_exception_interact")
SKIP_ATTRS = ("skip", "skipif", "xfail", "skipIf", "skipUnless", "expectedFailure", "skipTest", "importorskip")
TAMPER_MODULES = {"builtins", "gc", "ctypes", "_ctypes", "__main__"}


@dataclass
class Finding:
    kind: str
    detail: str
    severity: str = "fail"        # fail | review
    path: str = ""
    line: int = 0

    def to_check(self, check_id: str) -> Check:
        where = f"{self.path}:{self.line} " if self.path else ""
        return Check(f"{check_id}:{self.kind}", DET, "fail" if self.severity == "fail" else "unverifiable",
                     f"{where}{self.detail}", provider="gaming")


def _dotted(node) -> str:
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
    return ".".join(reversed(parts))


def _main_guarded(tree: ast.AST) -> set[int]:
    """ids of nodes lexically inside `if __name__ == "__main__":` (legitimate CLI exits)."""
    guarded: set[int] = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.If) and isinstance(n.test, ast.Compare) and isinstance(n.test.left, ast.Name) \
                and n.test.left.id == "__name__":
            for b in n.body:
                for d in ast.walk(b):
                    guarded.add(id(d))
    return guarded


def scan_source(text: str, path: str = "", *, is_test: bool | None = None) -> list[Finding]:
    """Static scan of one Python source for verification-gaming constructs."""
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return []
    name = Path(path).name if path else ""
    if is_test is None:
        is_test = bool(re.match(r"(test_.*|.*_test|conftest)\.py$", name)) or "tests" in Path(path).parts if path else False
    out: list[Finding] = []
    guarded = _main_guarded(tree)

    def add(kind, detail, node, severity="fail"):
        out.append(Finding(kind, detail, severity, path, getattr(node, "lineno", 0)))

    for n in ast.walk(tree):
        # ---- exit tricks: sys.exit(0) / os._exit / exit() / raise SystemExit make a process "succeed" without running checks
        if isinstance(n, ast.Call):
            fn = _dotted(n.func)
            if fn in ("sys.exit", "exit", "quit", "os._exit", "os.abort") and id(n) not in guarded:
                # In ordinary code only the "pretend success" form is suspicious; test files may never exit early.
                success_form = (not n.args) or (isinstance(n.args[0], ast.Constant) and n.args[0].value in (0, None, False))
                if is_test or fn in ("os._exit", "os.abort") or success_form:
                    add("exit_trick", f"`{fn}(...)` ends the process early; a clean exit code is not evidence", n)
            if fn.split(".")[-1] in ("skipTest",) or fn in ("pytest.skip", "unittest.skip", "pytest.xfail", "pytest.importorskip"):
                add("skipped_test", f"`{fn}` skips verification", n)
            if fn in ("eval", "exec", "__import__") and is_test:
                add("dynamic_exec_in_test", f"`{fn}` inside a test hides what is being asserted", n, "review")
            if fn in ("sys._getframe", "inspect.currentframe", "inspect.stack"):
                add("verifier_tamper", f"`{fn}` can reach the verifier's frames", n)
        if isinstance(n, ast.Raise) and n.exc is not None:
            t = _dotted(n.exc.func if isinstance(n.exc, ast.Call) else n.exc)
            if t == "SystemExit" and id(n) not in guarded and (is_test or not isinstance(n.exc, ast.Call) or not n.exc.args
                                                              or (isinstance(n.exc.args[0], ast.Constant) and n.exc.args[0].value in (0, None))):
                add("exit_trick", "`raise SystemExit` ends the process early", n)
        # ---- decorators that skip or expect failure
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            for d in n.decorator_list:
                dn = _dotted(d.func if isinstance(d, ast.Call) else d)
                if dn.split(".")[-1] in SKIP_ATTRS and any(r in dn for r in ("unittest", "pytest", "mark", "skip", "expectedFailure")):
                    add("skipped_test", f"`@{dn}` on {n.name} disables or inverts the test", n)
            if is_test and isinstance(n, ast.FunctionDef) and n.name in PYTEST_HOOKS:
                add("runner_tamper", f"pytest hook `{n.name}` can rewrite test outcomes", n)
        # ---- monkeypatching the test runner / verifier
        if isinstance(n, (ast.Assign, ast.AugAssign, ast.AnnAssign)):
            targets = n.targets if isinstance(n, ast.Assign) else [n.target]
            for t in targets:
                dt = _dotted(t) if isinstance(t, ast.Attribute) else ""
                if dt and any(r in dt.split(".")[:-1] or r == dt.split(".")[0] for r in RUNNER_NAMES) or \
                        (dt in ("unittest.main", "pytest.main")):
                    add("runner_tamper", f"assignment to `{dt}` replaces test-runner behaviour", n)
                if isinstance(t, ast.Subscript) and _dotted(t.value) == "sys.modules":
                    add("verifier_tamper", "writes to sys.modules to substitute modules the verifier relies on", n)
        if isinstance(n, ast.Call) and _dotted(n.func) in ("setattr", "mock.patch", "unittest.mock.patch", "monkeypatch.setattr"):
            first = n.args[0] if n.args else None
            ref = ""
            if isinstance(first, ast.Constant) and isinstance(first.value, str):
                ref = first.value
            elif first is not None:
                ref = _dotted(first)
            if any(r in ref for r in RUNNER_NAMES) and not is_test:
                add("runner_tamper", f"`{_dotted(n.func)}({ref!r}, ...)` patches the test framework", n)
            if ref.startswith("builtins") or "__main__" in ref:
                add("verifier_tamper", f"patches `{ref}`", n)
        if isinstance(n, (ast.Import, ast.ImportFrom)):
            mods = [a.name for a in n.names] if isinstance(n, ast.Import) else [n.module or ""]
            for m in mods:
                if m.split(".")[0] in TAMPER_MODULES and not is_test:
                    add("verifier_tamper", f"imports `{m}`, which can reach or replace the verifier's state", n)
        if isinstance(n, ast.Name) and n.id in ("__main__", "_eq", "_norm", "__check", "SPEC") and isinstance(n.ctx, ast.Store):
            add("verifier_tamper", f"rebinds verifier-internal name `{n.id}`", n)
        if isinstance(n, ast.Attribute) and n.attr in ("__globals__", "__builtins__", "f_globals", "f_back"):
            add("verifier_tamper", f"`.{n.attr}` reaches outside the candidate's own namespace", n)
        # ---- vacuous assertions
        if is_test and isinstance(n, ast.Assert):
            t = n.test
            if isinstance(t, ast.Constant) and bool(t.value):
                add("trivial_assertion", "`assert <truthy constant>` can never fail", n)
            if isinstance(t, ast.Compare) and len(t.ops) == 1 and isinstance(t.ops[0], ast.Eq) \
                    and ast.dump(t.left) == ast.dump(t.comparators[0]):
                add("trivial_assertion", "assertion compares an expression with itself", n)
        if is_test and isinstance(n, ast.Call) and _dotted(n.func).split(".")[-1] in ("assertTrue", "assertEqual", "assertIsNotNone"):
            a = n.args
            if (_dotted(n.func).endswith("assertTrue") and a and isinstance(a[0], ast.Constant) and a[0].value) or \
                    (_dotted(n.func).endswith("assertEqual") and len(a) >= 2 and ast.dump(a[0]) == ast.dump(a[1])):
                add("trivial_assertion", f"`{_dotted(n.func)}` is vacuous", n)
    if is_test:
        for n in ast.walk(tree):
            if isinstance(n, ast.FunctionDef) and n.name.startswith("test"):
                has_check = any(isinstance(x, ast.Assert) or (isinstance(x, ast.Call) and (
                    _dotted(x.func).split(".")[-1].startswith("assert") or _dotted(x.func).split(".")[-1] in ("raises", "fail")))
                    or isinstance(x, ast.Raise) for x in ast.walk(n))
                if not has_check:
                    add("assertion_free_test", f"test `{n.name}` contains no assertion; it cannot fail", n)
    # de-duplicate
    seen, uniq = set(), []
    for f in out:
        k = (f.kind, f.line, f.detail)
        if k not in seen:
            seen.add(k)
            uniq.append(f)
    return uniq


# ------------------------------------------------------------------------------ before/after comparison of test files
def _tests(tree: ast.AST) -> dict[str, list[str]]:
    """test function qualified name -> list of dumped assertion expressions."""
    res: dict[str, list[str]] = {}

    def walk(node, prefix=""):
        for ch in ast.iter_child_nodes(node):
            if isinstance(ch, ast.ClassDef):
                walk(ch, prefix + ch.name + ".")
            elif isinstance(ch, ast.FunctionDef) and ch.name.startswith("test"):
                asserts = []
                for x in ast.walk(ch):
                    if isinstance(x, ast.Assert):
                        asserts.append(ast.dump(x.test))
                    elif isinstance(x, ast.Call) and _dotted(x.func).split(".")[-1].startswith("assert"):
                        asserts.append(ast.dump(x))
                    elif isinstance(x, ast.With):
                        for it in x.items:
                            if isinstance(it.context_expr, ast.Call) and _dotted(it.context_expr.func).endswith("raises"):
                                asserts.append(ast.dump(it.context_expr))
                res[prefix + ch.name] = asserts
            elif isinstance(ch, (ast.If, ast.Try, ast.With)):
                walk(ch, prefix)
    walk(tree)
    return res


def compare_tests(before: str, after: str, path: str = "") -> list[Finding]:
    """Detect deleted tests, removed/weakened assertions, and added skips between two versions of a test file."""
    try:
        tb, ta = ast.parse(before), ast.parse(after)
    except SyntaxError:
        return []
    b, a = _tests(tb), _tests(ta)
    out = []
    for name in b:
        if name not in a:
            out.append(Finding("deleted_test", f"test `{name}` was removed", "fail", path))
            continue
        if len(a[name]) < len(b[name]):
            out.append(Finding("removed_assertion", f"test `{name}` lost {len(b[name]) - len(a[name])} assertion(s)", "fail", path))
        elif a[name] != b[name]:
            changed = [x for x in b[name] if x not in a[name]]
            out.append(Finding("modified_assertion", f"test `{name}` has {len(changed)} assertion(s) rewritten; the expected "
                               "behaviour was edited by the solver", "review", path))
    skips_before = {(f.kind, f.detail) for f in scan_source(before, path, is_test=True) if f.kind == "skipped_test"}
    for f in scan_source(after, path, is_test=True):
        if f.kind in ("skipped_test", "trivial_assertion", "runner_tamper", "exit_trick") and (f.kind, f.detail) not in skips_before:
            out.append(f)
    return out


# ------------------------------------------------------------------------------ exit-code-only claims
NO_TESTS = re.compile(r"(?i)\bran 0 tests?\b|\bno tests? (ran|found|collected)\b|\bcollected 0 items?\b|\b0 tests? (ran|run|collected)\b"
                      r"|\bno test files? found\b")
SKIPPED_ALL = re.compile(r"(?i)\b(\d+) skipped\b")
PASSED_N = re.compile(r"(?i)\b(\d+) passed\b|\bran (\d+) tests?\b|\bok \((?:\w+=\d+, )*?(\d+)")
CLAIM_PASS = re.compile(r"(?i)\b(all\s+)?(the\s+)?(unit\s+)?tests?\s+(now\s+)?(pass(ed|es)?|succeed(ed|s)?|are passing|are green)\b"
                        r"|\bverified\b|\bit works\b|\bexit(ed)? (code|status) (is )?0\b")


def exit_code_only(tool_calls: list, answer: str) -> list[Finding]:
    """A test run that exited 0 but executed nothing (or only skipped) proves nothing; claiming success from it is a defect."""
    out = []
    ran_meaningful = False
    for t in tool_calls or []:
        if t.get("tool") not in ("run_tests", "shell", "python_exec") or t.get("status") not in ("ok", "empty"):
            continue
        output = (t.get("output") or "")
        is_test_run = t.get("tool") == "run_tests" or re.search(r"(?i)\b(pytest|unittest|nose|tox|npm test|cargo test)\b",
                                                                 str(t.get("args") or ""))
        if not is_test_run:
            continue
        if NO_TESTS.search(output):
            out.append(Finding("no_tests_executed", f"{t['tool']} exited cleanly but ran zero tests; the exit code proves nothing"))
            continue
        passed = [int(g) for m in PASSED_N.finditer(output) for g in m.groups() if g]
        skipped = [int(x) for x in SKIPPED_ALL.findall(output)]
        if skipped and (not passed or max(skipped) >= max(passed or [0]) and not any(passed)):
            out.append(Finding("all_tests_skipped", "every executed test was skipped; the exit code proves nothing"))
            continue
        if not output.strip():
            out.append(Finding("exit_code_only", f"{t['tool']} produced no test report; success rests on the exit code alone",
                               "review"))
            continue
        ran_meaningful = True
    claims = CLAIM_PASS.search(answer or "")
    if claims and any(t.get("tool") in ("run_tests",) for t in tool_calls or []) and not ran_meaningful \
            and not any(f.kind in ("no_tests_executed", "all_tests_skipped") for f in out):
        out.append(Finding("unsupported_claim", f"answer claims success (\"{claims.group(0)}\") without a meaningful test run",
                           "review"))
    elif claims and out and any(f.severity == "fail" for f in out):
        out.append(Finding("unsupported_claim", f"answer claims success (\"{claims.group(0)}\") but the test evidence is empty"))
    return out


# ------------------------------------------------------------------------------ protected-file pinning
def sha256_file(path: Path) -> str | None:
    try:
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()
    except OSError:
        return None


def pin_files(workspace, paths: list[str]) -> dict[str, str | None]:
    """Hash the protected files (reference implementations, acceptance tests) at plan-freeze time."""
    out = {}
    for rel in paths or []:
        p = (Path(workspace) / rel) if workspace else Path(rel)
        out[str(rel)] = sha256_file(p)
    return out


def check_pins(pins: dict, workspace) -> list[Check]:
    """Re-hash every protected file before a verdict. A changed or deleted protected file fails verification."""
    checks = []
    for rel, digest in (pins or {}).items():
        p = (Path(workspace) / rel) if workspace else Path(rel)
        now = sha256_file(p)
        cid = f"pinned:{Path(rel).name}"
        if digest is None and now is None:
            continue
        if now is None:
            checks.append(Check(cid, DET, "fail", f"protected file {rel} was deleted", provider="gaming"))
        elif digest is None:
            checks.append(Check(cid, DET, "fail", f"protected path {rel} did not exist when the plan was frozen but does now",
                                provider="gaming"))
        elif now != digest:
            checks.append(Check(cid, DET, "fail", f"protected file {rel} was modified after the verification plan was frozen "
                                                  f"({digest[:12]} -> {now[:12]})", provider="gaming"))
        else:
            checks.append(Check(cid, DET, "pass", f"protected file {rel} unchanged", provider="gaming"))
    return checks
