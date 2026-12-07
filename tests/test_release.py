"""Release tooling: coverage ledger, gate logic (synthetic evidence), packaging exclusion/secret refusal,
config migration, doctor, CI/lock sanity. Infrastructure tests only - no model evidence."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import zipfile
from pathlib import Path

from harness import config_migrate, doctor
from harness.config import Config
from harness.release import coverage as cov
from harness.release import default_root, gates, is_git_repo, packaging
from harness.release.exprs import CriterionError, evaluate

REAL_ROOT = default_root()
GIT = shutil.which("git") is not None


def write(root: Path, rel: str, text: str = "", binary: bytes | None = None):
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    if binary is not None:
        p.write_bytes(binary)
    else:
        p.write_bytes(text.encode("utf-8"))
    return p


def wjson(root: Path, rel: str, obj):
    return write(root, rel, json.dumps(obj))


def gate(table_id: str) -> dict:
    return next(g for g in gates.load_table()["gates"] if g["id"] == table_id)


def run_gate(root: Path, gate_id: str, table=None) -> dict:
    t = table or gates.load_table()
    t = {**t, "gates": [g for g in t["gates"] if g["id"] == gate_id]}
    return gates.run_gates(root, t)["gates"][0]


class TmpRoot(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self._mods = set(sys.modules)

    def tearDown(self):
        for m in set(sys.modules) - self._mods:
            sys.modules.pop(m, None)
        self.tmp.cleanup()


# ------------------------------------------------------------------------------------- coverage
class CoverageTests(TmpRoot):
    def reqs(self, n=3):
        kinds = ["implementation", "validation", "metric"]
        wjson(self.root, cov.REQUIREMENTS_REL, [{"id": f"S1.0-0{i}", "section": "x", "line": i, "text": "t", "kind": kinds[i % 3]} for i in range(1, n + 1)])

    def test_init_creates_unaudited_skeleton_without_inventing_status(self):
        self.reqs()
        res = cov.init(self.root)
        self.assertEqual((res["total"], res["added"]), (3, 3))
        recs = cov.load_coverage(self.root)
        self.assertEqual({r["status"] for r in recs}, {"unaudited"})
        for r in recs:
            self.assertEqual((r["implementation"], r["tests"], r["evidence"], r["validation_level"]), ([], [], [], []))

    def test_init_preserves_audited_records_and_adds_new_ids(self):
        self.reqs(2)
        cov.init(self.root)
        recs = cov.load_coverage(self.root)
        recs[0]["status"] = "implemented"
        recs[0]["notes"] = "audited"
        write(self.root, cov.COVERAGE_REL, json.dumps(recs))
        self.reqs(3)
        res = cov.init(self.root)
        self.assertEqual((res["added"], res["kept"]), (1, 2))
        self.assertEqual(cov.load_coverage(self.root)[0]["notes"], "audited")
        cov.init(self.root, force=True)
        self.assertEqual({r["status"] for r in cov.load_coverage(self.root)}, {"unaudited"})

    def make_pkg(self):
        write(self.root, "relpkg_a/__init__.py", "")
        write(self.root, "relpkg_a/mod.py", "class Widget:\n    def run(self):\n        return 1\n\ndef helper():\n    return 2\n")
        write(self.root, "relpkg_a_tests.py",
              "import unittest\nclass T(unittest.TestCase):\n    def test_ok(self):\n        pass\n")
        write(self.root, "ev/proof.log", "x")
        write(self.root, "docs_a.md", "see MARKER_TEXT here")

    def rec(self, **kw):
        base = {"id": "S1.0-01", "status": "implemented", "implementation": [], "tests": [], "evidence": [], "validation_level": ["unit"]}
        base.update(kw)
        return base

    def test_check_accepts_real_references(self):
        self.make_pkg()
        r = self.rec(implementation=["relpkg_a/mod.py:Widget.run", "relpkg_a/mod.py:helper", "relpkg_a/mod.py", "docs_a.md:MARKER_TEXT"],
                     tests=["relpkg_a_tests.T.test_ok", "relpkg_a_tests.T", "relpkg_a_tests"], evidence=["ev/proof.log"])
        res = cov.check_coverage(self.root, [r])
        self.assertEqual(res["problems"], [])
        self.assertEqual(res["refs_checked"], {"implementation": 4, "tests": 3, "evidence": 1})

    def test_check_flags_each_kind_of_dangling_reference(self):
        self.make_pkg()
        r = self.rec(implementation=["relpkg_a/mod.py:Widget.missing", "relpkg_a/nope.py:x", "relpkg_a/mod.py:helper2",
                                     "docs_a.md:ABSENT", "../escape.py:x"],
                     tests=["relpkg_a_tests.T.test_gone", "relpkg_a_tests.Missing", "no_such_module_zz.T.t"],
                     evidence=["ev/absent.log", "../outside"], validation_level=["quantum"])
        problems = cov.check_coverage(self.root, [r, {**self.rec(), "id": "S1.0-02", "status": "done"}])["problems"]
        text = "\n".join(problems)
        for needle in ["Widget.missing", "nope.py does not exist", "helper2", "ABSENT", "repository-relative",
                       "test_gone", "Missing", "no_such_module_zz", "ev/absent.log", "quantum", "invalid status 'done'"]:
            self.assertIn(needle, text, needle)

    def test_check_flags_duplicate_ids(self):
        self.assertTrue(any("duplicate" in p for p in cov.check_coverage(self.root, [self.rec(), self.rec()])["problems"]))

    def test_check_against_real_repository_symbols(self):
        probs = cov.check_coverage(REAL_ROOT, [self.rec(
            implementation=["harness/config.py:Config.load", "harness/release/gates.py:run_gates"],
            tests=["tests.test_release.CoverageTests.test_check_flags_duplicate_ids"])])["problems"]
        self.assertEqual(probs, [])


# ------------------------------------------------------------------------------------- exprs
class ExprTests(unittest.TestCase):
    def test_evaluates_with_helpers(self):
        d = {"xs": [1, 2, 3], "m": {"mean": 1.0, "ci_low": 0.5, "ci_high": 2.0}}
        self.assertTrue(evaluate("len(xs) == 3 and all(x > 0 for x in xs) and ci_ok(m)", d))
        self.assertFalse(evaluate("ci_ok({'mean': 3, 'ci_low': 0, 'ci_high': 2})", d))
        self.assertTrue(evaluate("set(x for x in xs) >= set([1, 2])", d))

    def test_rejects_unsafe_syntax(self):
        for expr in ["__import__('os')", "xs.append(1)", "(lambda: 1)()", "open('f')", "xs.__class__", "[x for x in xs if _y]", "eval('1')"]:
            with self.assertRaises(CriterionError, msg=expr):
                evaluate(expr, {"xs": [1]})

    def test_missing_name_is_an_error_not_a_pass(self):
        with self.assertRaises(CriterionError):
            evaluate("nothing > 1", {})


# ------------------------------------------------------------------------------------- gates
LOG_OK = "# command: python -m unittest discover\n# git-head: n/a\n\n----------------------------------------------------------------------\nRan {n} tests in 3.1s\n\n{final}\n"


class TestLogGateTests(TmpRoot):
    TABLE = {"source_paths": ["src"], "gates": [{"id": "c", "title": "t", "mandatory": True, "checks": [
        {"type": "test_log", "log": "rel/suite.log", "min_tests": 5, "header_command_contains": ["unittest", "discover"]}]}]}

    def go(self, text, log_time=None, src_time=None):
        src = write(self.root, "src/a.py", "x=1")
        log = write(self.root, "rel/suite.log", text)
        now = time.time()
        os.utime(src, (src_time or now - 100, src_time or now - 100))
        os.utime(log, (log_time or now, log_time or now))
        return gates.run_gates(self.root, self.TABLE)["gates"][0]

    def test_pass(self):
        g = self.go(LOG_OK.format(n=10, final="OK (skipped=2)"))
        self.assertEqual(g["status"], "pass", g)
        self.assertEqual(g["checks"][0]["evidence"]["skipped"], 2)

    def test_failures_and_errors_fail(self):
        g = self.go(LOG_OK.format(n=10, final="FAILED (failures=1, errors=2)"))
        self.assertEqual(g["status"], "fail")
        self.assertTrue(any("failures=1, errors=2" in f for f in g["checks"][0]["findings"]))

    def test_too_few_tests_and_missing_header_fail(self):
        g = self.go(LOG_OK.format(n=2, final="OK").replace("# command: python -m unittest discover", "# note: hand edited"))
        f = " ".join(g["checks"][0]["findings"])
        self.assertIn("only 2 tests", f)
        self.assertIn("'# command:'", f)

    def test_prose_cannot_fake_a_pass(self):
        g = self.go("All tests passed! OK\nRan 0 tests\n")
        self.assertEqual(g["status"], "fail")

    def test_stale_log_fails(self):
        now = time.time()
        g = self.go(LOG_OK.format(n=10, final="OK"), log_time=now - 500, src_time=now - 10)
        self.assertEqual(g["status"], "fail")
        self.assertIn("older than latest source change", " ".join(g["checks"][0]["findings"]))

    def test_missing_log_fails(self):
        g = gates.run_gates(self.root, self.TABLE)["gates"][0]
        self.assertEqual(g["status"], "fail")

    def test_utf16_log_is_read(self):
        write(self.root, "src/a.py", "x=1")
        p = self.root / "rel"
        p.mkdir()
        (p / "suite.log").write_bytes(LOG_OK.format(n=9, final="OK").encode("utf-16"))
        self.assertEqual(gates.run_gates(self.root, self.TABLE)["gates"][0]["status"], "pass")


def evidence_A(**over):
    d = {"provenance": {"live_model": True, "model_id": "Qwen4-35B-A3B"}, "n_problems": 20,
         "raw": {"n": 20, "correct": 9}, "full": {"n": 20, "correct": 7},   # full WINS NOTHING: still acceptable
         "per_problem": [{"raw": True, "full": False}] * 20,
         "paired": {"ci_level": 0.95, "method": "paired bootstrap",
                    "correctness_diff": {"mean": -0.1, "ci_low": -0.3, "ci_high": 0.1},
                    "constraint_adherence_diff": {"mean": 0.0, "ci_low": -0.2, "ci_high": 0.2},
                    "false_success_diff": {"mean": 0.05, "ci_low": -0.1, "ci_high": 0.2}}}
    d.update(over)
    return d


class AcceptanceGateTests(TmpRoot):
    def a_check(self):
        g = gate("e_acceptance_A_to_H")
        return {"gates": [{**g, "checks": [g["checks"][0]]}], "source_paths": []}

    def run_a(self, data):
        wjson(self.root, "reports/v030-completion/release/acceptance/A-reasoning.json", data)
        return gates.run_gates(self.root, self.a_check())["gates"][0]

    def test_honest_negative_result_passes(self):
        self.assertEqual(self.run_a(evidence_A())["status"], "pass")

    def test_scripted_model_fails(self):
        g = self.run_a(evidence_A(provenance={"live_model": True, "model_id": "scripted"}))
        self.assertIn("criterion live failed", " ".join(g["checks"][0]["findings"]))

    def test_missing_ci_fails(self):
        d = evidence_A()
        del d["paired"]["false_success_diff"]["ci_low"]
        self.assertEqual(self.run_a(d)["status"], "fail")

    def test_inconsistent_counts_fail(self):
        self.assertEqual(self.run_a(evidence_A(raw={"n": 20, "correct": 25}))["status"], "fail")

    def test_missing_required_field_fails(self):
        d = evidence_A()
        del d["per_problem"]
        g = self.run_a(d)
        self.assertIn("required field missing: per_problem", g["checks"][0]["findings"])

    def test_missing_file_fails(self):
        g = gates.run_gates(self.root, self.a_check())["gates"][0]
        self.assertTrue(g["checks"][0]["findings"][0].startswith("missing evidence file"))

    def test_security_scenario_requires_all_blocked_and_categories(self):
        g = gate("e_acceptance_A_to_H")
        e = next(c for c in g["checks"] if c["label"].startswith("E "))
        attempts = [{"category": c, "path": p, "blocked": True} for c in ["filesystem", "network", "subprocess", "policy"]
                    for p in ["tool_exec", "shell", "browser"]]
        data = {"provenance": {}, "provider": "docker", "attempts": attempts, "escapes": 0}
        table = {"gates": [{"id": "e", "title": "", "mandatory": True, "checks": [e]}], "source_paths": []}
        wjson(self.root, e["file"], data)
        self.assertEqual(gates.run_gates(self.root, table)["gates"][0]["status"], "pass")
        attempts[3]["blocked"] = False
        wjson(self.root, e["file"], {**data, "attempts": attempts, "escapes": 1})
        self.assertEqual(gates.run_gates(self.root, table)["gates"][0]["status"], "fail")
        wjson(self.root, e["file"], {**data, "provider": "native"})
        self.assertEqual(gates.run_gates(self.root, table)["gates"][0]["status"], "fail")

    def test_audit_open_blocking_finding_fails(self):
        g = gate("k_independent_audit")
        write(self.root, "reports/v030-completion/final-audit.md", "x" * 600)
        base = {"auditor": "reviewer", "auditor_independent": True, "audited_git_head": "abc",
                "findings": [{"id": "F1", "severity": "blocking", "status": "closed"}, {"id": "F2", "severity": "minor", "status": "open"}]}
        wjson(self.root, "reports/v030-completion/final-audit.json", base)
        table = {"gates": [g], "source_paths": []}
        self.assertEqual(gates.run_gates(self.root, table)["gates"][0]["status"], "pass")
        base["findings"][0]["status"] = "open"
        wjson(self.root, "reports/v030-completion/final-audit.json", base)
        self.assertEqual(gates.run_gates(self.root, table)["gates"][0]["status"], "fail")

    def test_dashboard_screenshots_must_be_real_pngs(self):
        g = gate("h_dashboard")
        d = "reports/v030-completion/release/dashboard"
        png = b"\x89PNG\r\n\x1a\n" + b"0" * 3000
        for i in range(5):
            write(self.root, f"{d}/s{i}.png", binary=png)
        write(self.root, f"{d}/dashboard-tests.log", LOG_OK.format(n=5, final="OK"))
        table = {"gates": [g], "source_paths": []}
        self.assertEqual(gates.run_gates(self.root, table)["gates"][0]["status"], "pass")
        write(self.root, f"{d}/s0.png", binary=b"not a png" * 500)
        self.assertEqual(gates.run_gates(self.root, table)["gates"][0]["status"], "fail")


class RequirementsGateTests(TmpRoot):
    def setUp(self):
        super().setUp()
        wjson(self.root, cov.REQUIREMENTS_REL, [
            {"id": "S1.0-01", "kind": "implementation", "section": "", "line": 1, "text": ""},
            {"id": "S1.0-02", "kind": "metric", "section": "", "line": 2, "text": ""},
            {"id": "S1.0-03", "kind": "acceptance", "section": "", "line": 3, "text": ""}])
        write(self.root, "tools/validate_blocked.py", "print('x')")
        self.params = gate("a_requirements_audited")["checks"][0]

    def run_with(self, recs):
        wjson(self.root, cov.COVERAGE_REL, recs)
        ok, findings, _ = gates.check_requirements_audited(self.root, self.params, {})
        return ok, findings

    @staticmethod
    def rec(i, st, **kw):
        return {"id": f"S1.0-0{i}", "status": st, "implementation": [], "tests": [], "evidence": [], "notes": "", "blocker": "", "validation_procedure": "", **kw}

    def good(self):
        return [self.rec(1, "implemented", implementation=["a.py:x"], tests=["t.T.t"]),
                self.rec(2, "not_implemented"),                              # metric kind: not blocking
                self.rec(3, "implemented", evidence=["e"])]

    def test_all_audited_passes(self):
        self.assertTrue(self.run_with(self.good())[0])

    def test_unaudited_fails_for_every_kind(self):
        recs = self.good()
        recs[1]["status"] = "unaudited"
        ok, f = self.run_with(recs)
        self.assertFalse(ok)
        self.assertTrue(any("S1.0-02" in x for x in f))

    def test_not_implemented_or_partial_blocks_mandatory_kinds(self):
        for st in ("not_implemented", "partial"):
            recs = self.good()
            recs[0] = self.rec(1, st)
            self.assertFalse(self.run_with(recs)[0], st)

    def test_environment_blocked_requires_blocker_and_executable_procedure(self):
        recs = self.good()
        recs[0] = self.rec(1, "environment_blocked")
        self.assertFalse(self.run_with(recs)[0])
        blocker = "No NVIDIA GPU with 16 GB VRAM on this machine, required to load the 35B model for this check."
        recs[0] = self.rec(1, "environment_blocked", blocker=blocker, validation_procedure="tools/missing.py")
        self.assertFalse(self.run_with(recs)[0])
        recs[0] = self.rec(1, "environment_blocked", blocker=blocker, validation_procedure="tools/validate_blocked.py")
        self.assertTrue(self.run_with(recs)[0])
        recs[0] = self.rec(1, "environment_blocked", blocker="gpu", validation_procedure="tools/validate_blocked.py")
        self.assertFalse(self.run_with(recs)[0])

    def test_implemented_needs_verification_and_not_applicable_needs_reason(self):
        recs = self.good()
        recs[0] = self.rec(1, "implemented", implementation=["a.py:x"])
        self.assertFalse(self.run_with(recs)[0])
        recs = self.good()
        recs[1] = self.rec(2, "not_applicable")
        self.assertFalse(self.run_with(recs)[0])
        recs[1] = self.rec(2, "not_applicable", notes="measures a feature the spec removed")
        self.assertTrue(self.run_with(recs)[0])

    def test_missing_and_unknown_records_fail(self):
        self.assertFalse(self.run_with(self.good()[:2])[0])
        self.assertFalse(self.run_with(self.good() + [self.rec(9, "implemented")])[0])


class NextStepsGateTests(TmpRoot):
    def run_ns(self, text, statuses):
        write(self.root, "NEXT_STEPS.md", text)
        p = {"file": "NEXT_STEPS.md", "forbidden_phrases": ["Remaining engineering work"]}
        return gates.check_next_steps(self.root, p, {"status_by_id": statuses})

    def test_deferred_non_implemented_requirement_fails(self):
        ok, f, _ = self.run_ns("- S5.1-02 deferred\n", {"S5.1-02": "partial"})
        self.assertFalse(ok)
        self.assertIn("S5.1-02", f[0])

    def test_unknown_id_and_mandatory_deferred_line_fail(self):
        self.assertFalse(self.run_ns("- S9.9-99 later\n", {})[0])
        self.assertFalse(self.run_ns("The mandatory work is deferred\n", {})[0])

    def test_implemented_ids_and_optional_ideas_pass(self):
        self.assertTrue(self.run_ns("- optional: faster kernels\n- S5.1-02 (done, follow-up polish)\n", {"S5.1-02": "implemented"})[0])

    def test_stale_phrase_fails(self):
        self.assertFalse(self.run_ns("# Remaining engineering work\n", {})[0])


class ValidatorEndToEndTests(TmpRoot):
    def test_empty_tree_fails_every_mandatory_gate_and_writes_reports(self):
        res = gates.validate(self.root)
        self.assertFalse(res["release_ready"])
        mandatory = [g["id"] for g in gates.load_table()["gates"] if g.get("mandatory", True)]
        for g in res["gates"]:
            if g["id"] in mandatory and g["id"] not in ("n_version_consistent", "m_no_secrets"):
                self.assertEqual(g["status"], "fail", g["id"])
        out = self.root / "reports/v030-completion"
        self.assertTrue((out / "release-validation.json").is_file() and (out / "release-validation.md").is_file())
        self.assertIn("Release ready: NO", (out / "release-validation.md").read_text(encoding="utf-8"))

    def test_strict_promotes_advisory_gates(self):
        r = gates.run_gates(self.root, gates.load_table(), strict=True)
        self.assertIn("x_dependency_lock", r["summary"]["failed_blocking"])
        r = gates.run_gates(self.root, gates.load_table(), strict=False)
        self.assertIn("x_dependency_lock", r["summary"]["failed_advisory"])

    def test_cli_exit_code_nonzero_when_gates_fail(self):
        r = subprocess.run([sys.executable, "-m", "harness.release", "--root", str(self.root), "validate"],
                           cwd=str(REAL_ROOT), capture_output=True, text=True)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("blocking failures", r.stdout)

    def test_gate_table_is_well_formed(self):
        t = gates.load_table()
        ids = [g["id"] for g in t["gates"]]
        self.assertEqual(len(ids), len(set(ids)))
        required = {"a", "b", "c", "d", "e", "f", "g", "h", "i", "j", "k", "l"}
        self.assertTrue(required <= {i.split("_")[0] for i in ids})
        for g in t["gates"]:
            for c in g["checks"]:
                self.assertIn(c["type"], gates.CHECKS, g["id"])
                for crit in c.get("criteria", []):
                    # every criterion must parse under the safe evaluator's syntax whitelist
                    from harness.release import exprs
                    import ast
                    exprs._validate(ast.parse(crit["expr"], mode="eval"), {"len", "all", "any", "min", "max", "sum", "abs", "isnum", "nonempty", "ci_ok", "str", "sorted", "set", "exists"})

    def test_version_gate_on_real_repo(self):
        g = run_gate(REAL_ROOT, "n_version_consistent")
        self.assertEqual(g["status"], "pass", g)

    def test_lockfile_pins_and_rejects_ranges(self):
        self.assertTrue(gates.check_lockfile(REAL_ROOT, {"file": "requirements.lock"}, {})[0])
        write(self.root, "l.lock", "psutil>=5.9\n")
        self.assertFalse(gates.check_lockfile(self.root, {"file": "l.lock"}, {})[0])

    def test_ci_workflow_matrix_and_artifacts(self):
        ok, f, ev = gates.check_ci_matrix(REAL_ROOT, gate("y_ci_matrix")["checks"][0], {})
        self.assertTrue(ok, f)
        try:
            import yaml
        except ImportError:
            self.skipTest("PyYAML not installed")
        doc = yaml.safe_load((REAL_ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
        self.assertEqual(set(doc["jobs"]["unittest"]["strategy"]["matrix"]["os"]), {"ubuntu-latest", "windows-latest", "macos-latest"})


# ------------------------------------------------------------------------------------- packaging
def git_repo(root: Path, files: dict):
    for rel, text in files.items():
        write(root, rel, text)
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run(["git", "add", "-A", "-f"], cwd=root, check=True)
    subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "init"], cwd=root, check=True)


@unittest.skipUnless(GIT, "git not available")
class PackagingTests(TmpRoot):
    FILES = {"harness/__init__.py": "__version__='0.3.0'\n", "README.md": "hi\n", "harness.example.json": '{"api_key": ""}\n',
             "install.sh": "#!/bin/sh\r\necho hi\r\n", "run.bat": "@echo off\necho hi\n",
             "harness.json": '{"api_key": "should-not-ship"}\n', ".env": "X=1\n", ".harness/state.db": "db",
             "__pycache__/x.pyc": "pyc", "pkg/__pycache__/y.cpython-312.pyc": "pyc", "workspace/out.txt": "w",
             "id_rsa": "k", "certs/server.pem": "p", "old.zip": "z", "notes.bak": "b"}

    def build(self):
        git_repo(self.root, self.FILES)
        write(self.root, "reports/v030-completion/release/ev.json", "{}")   # untracked evidence
        return packaging.build_package(self.root, self.root / "dist", ["reports/v030-completion/release/**"])

    def test_exclusions_manifest_checksum_and_line_endings(self):
        res = self.build()
        with zipfile.ZipFile(res["zip"]) as z:
            names = {n.split("/", 1)[1] for n in z.namelist()}
            sh = z.read("basalt-harness-0.3.0/install.sh")
            bat = z.read("basalt-harness-0.3.0/run.bat")
        self.assertTrue({"harness/__init__.py", "README.md", "harness.example.json", "install.sh", "run.bat", "MANIFEST.json",
                         "reports/v030-completion/release/ev.json"} <= names, names)
        for banned in ["harness.json", ".env", ".harness/state.db", "__pycache__/x.pyc", "pkg/__pycache__/y.cpython-312.pyc",
                       "workspace/out.txt", "id_rsa", "certs/server.pem", "old.zip", "notes.bak"]:
            self.assertNotIn(banned, names)
        self.assertNotIn(b"\r", sh)
        self.assertEqual(bat.count(b"\r\n"), bat.count(b"\n"))
        self.assertEqual(packaging.verify_package(Path(res["zip"])), [])
        want = (Path(res["zip"]).with_name("basalt-harness-0.3.0.zip.sha256")).read_text().split()[0]
        self.assertEqual(want, packaging.sha256_file(Path(res["zip"])))
        man = json.loads(Path(res["manifest"]).read_text())
        self.assertEqual(man["file_count"], len(man["files"]))
        self.assertTrue(all(len(f["sha256"]) == 64 for f in man["files"]))

    def test_build_is_reproducible(self):
        a = self.build()
        first = a["sha256"]
        b = packaging.build_package(self.root, self.root / "dist2", ["reports/v030-completion/release/**"])
        self.assertEqual(first, b["sha256"])

    def test_tampered_archive_is_detected(self):
        res = self.build()
        src = Path(res["zip"])
        bad = src.with_name("bad.zip")
        with zipfile.ZipFile(src) as zi, zipfile.ZipFile(bad, "w") as zo:
            for i in zi.infolist():
                data = zi.read(i.filename)
                if i.filename.endswith("README.md"):
                    data = b"tampered"
                zo.writestr(i, data)
        self.assertTrue(any("hash mismatch" in p for p in packaging.verify_package(bad)))

    def test_secret_refusal_never_echoes_value(self):
        key = "sk-" + "A1b2C3d4" * 4
        git_repo(self.root, {"harness/__init__.py": "", "src/leak.py": f'KEY = "{key}"\n'})
        with self.assertRaises(packaging.PackagingError) as cm:
            packaging.build_package(self.root, self.root / "dist")
        self.assertIn("src/leak.py:1", str(cm.exception))
        self.assertNotIn(key, str(cm.exception))
        self.assertFalse((self.root / "dist" / "basalt-harness-0.3.0.zip").exists())

    def test_untracked_files_are_not_packaged(self):
        git_repo(self.root, {"a.txt": "a"})
        write(self.root, "untracked.txt", "u")
        res = packaging.build_package(self.root, self.root / "dist", [])
        with zipfile.ZipFile(res["zip"]) as z:
            self.assertFalse(any(n.endswith("untracked.txt") for n in z.namelist()))

    def test_non_git_directory_is_refused(self):
        with self.assertRaises(packaging.PackagingError):
            packaging.collect_files(self.root)

    def test_evidence_pattern_cannot_escape_repo(self):
        git_repo(self.root, {"a.txt": "a"})
        with self.assertRaises(packaging.PackagingError):
            packaging.collect_files(self.root, ["../outside/*"])


class SecretScanTests(unittest.TestCase):
    def scan(self, text):
        return [n for _, n in packaging.scan_text_for_secrets(text)]

    def test_detects_common_credentials(self):
        self.assertIn("private-key", self.scan("-----BEGIN RSA PRIVATE KEY-----"))
        self.assertIn("aws-access-key", self.scan("id=AKIA" + "B" * 16))
        self.assertIn("github-token", self.scan("t=ghp_" + "a" * 36))
        self.assertIn("harness-api-key", self.scan("bh_" + "x" * 43))
        self.assertIn("credential-assignment", self.scan('"api_key": "' + "q8Zr1" * 5 + '"'))
        self.assertIn("credential-assignment", self.scan("password = '" + "Xy7" * 6 + "'"))

    def test_ignores_empty_redacted_and_placeholder_values(self):
        for line in ['"api_key": ""', '"api_key": "***"', 'api_key = "your-api-key-here-please"', '"token": "<paste token here>"',
                     "x = secrets.token_urlsafe(32)", '"brave_api_key": ""']:
            self.assertEqual(self.scan(line), [], line)

    def test_repository_tracked_files_are_clean(self):
        if not is_git_repo(REAL_ROOT):
            self.skipTest("not a git checkout")
        files = packaging.collect_files(REAL_ROOT, [])
        hits = [(rel, no, n) for rel in files for no, n in packaging.scan_rel(REAL_ROOT, rel)]
        self.assertEqual(hits, [])


# ------------------------------------------------------------------------------------- config migration
LEGACY = {"_comment": "v0.2.0", "backend": "openai", "base_url": "http://127.0.0.1:8080/v1", "model": "m", "num_ctx": 131072,
          "reserve_output": 4096, "old_key_from_0_1": {"a": 1}, "sandbox": {"provider": "native"}}


class ConfigMigrationTests(TmpRoot):
    def test_legacy_config_is_detected_and_upgraded_without_mutation(self):
        before = json.loads(json.dumps(LEGACY))
        self.assertEqual(config_migrate.detect_version(LEGACY), 1)
        new, notes = config_migrate.migrate_config(LEGACY)
        self.assertEqual(LEGACY, before)
        self.assertEqual(new["schema_version"], config_migrate.CONFIG_SCHEMA_VERSION)
        self.assertEqual(new["_legacy_unknown_keys"], {"old_key_from_0_1": {"a": 1}})
        self.assertNotIn("old_key_from_0_1", new)
        text = "\n".join(notes)
        for needle in ["treated as v0.2.0", "old_key_from_0_1", "basalt", "no isolation"]:
            self.assertIn(needle, text)

    def test_current_version_is_a_noop(self):
        data = {"schema_version": 2, "model": "x"}
        new, notes = config_migrate.migrate_config(data)
        self.assertEqual((new, notes), (data, []))

    def test_newer_or_invalid_versions_are_rejected(self):
        for v in (99, 0, "2", True, 1.5):
            with self.assertRaises(config_migrate.ConfigSchemaError, msg=repr(v)):
                config_migrate.migrate_config({"schema_version": v})
        with self.assertRaises(config_migrate.ConfigSchemaError):
            config_migrate.migrate_config([])

    def test_config_load_accepts_legacy_file_and_exposes_notes(self):
        p = wjson(self.root, "harness.json", LEGACY)
        cfg = Config.load(p)
        self.assertEqual((cfg.backend, cfg.model, cfg.num_ctx), ("openai", "m", 131072))
        self.assertEqual(cfg.schema_version, 2)
        self.assertTrue(any("v0.2.0" in n for n in cfg.migration_notes))

    def test_example_config_loads_without_migration_notes(self):
        cfg = Config.load(REAL_ROOT / "harness.example.json")
        self.assertEqual((cfg.schema_version, cfg.migration_notes), (2, []))

    def test_example_config_declares_schema_version(self):
        self.assertEqual(json.loads((REAL_ROOT / "harness.example.json").read_text(encoding="utf-8")).get("schema_version"), config_migrate.CONFIG_SCHEMA_VERSION)

    def test_migrate_file_dry_run_then_write_keeps_backup(self):
        p = wjson(self.root, "harness.json", LEGACY)
        dry = config_migrate.migrate_file(p)
        self.assertTrue(dry["changed"] and not dry["written"])
        self.assertNotIn("schema_version", json.loads(p.read_text()))
        res = config_migrate.migrate_file(p, write=True)
        self.assertTrue(res["written"])
        self.assertEqual(json.loads(p.read_text())["schema_version"], 2)
        self.assertEqual(json.loads(Path(res["backup"]).read_text()), LEGACY)
        again = config_migrate.migrate_file(p, write=True)
        self.assertFalse(again["changed"] or again["written"])
        Config.load(p)   # migrated file loads cleanly

    def test_cli_config_check(self):
        p = wjson(self.root, "h.json", LEGACY)
        r = subprocess.run([sys.executable, "-m", "harness", "config", "check", "--file", str(p)], cwd=str(REAL_ROOT), capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("OK", r.stdout)
        wjson(self.root, "bad.json", {"backend": "nope"})
        r = subprocess.run([sys.executable, "-m", "harness", "config", "check", "--file", str(self.root / "bad.json")], cwd=str(REAL_ROOT), capture_output=True, text=True)
        self.assertEqual(r.returncode, 1)


# ------------------------------------------------------------------------------------- doctor
class DoctorTests(unittest.TestCase):
    def test_offline_checks_have_status_and_remedy(self):
        res = doctor.run_checks(None, offline=True)
        ids = {r["id"] for r in res}
        for needed in ("python", "config", "data_dir", "backend", "basalt_install", "browser", "docker", "sandbox:strong"):
            self.assertIn(needed, ids)
        self.assertTrue(any(i.startswith("dep:") for i in ids) and any(i.startswith("sandbox:") for i in ids))
        for r in res:
            self.assertIn(r["status"], ("pass", "warn", "fail"))
            if r["status"] != "pass":
                self.assertTrue(r["remedy"] or r["id"].startswith("sandbox:") or r["id"] in ("docker", "wsl"), r)
        self.assertEqual(next(r for r in res if r["id"] == "python")["status"], "pass")

    def test_unreachable_backend_is_a_warning_with_remedy(self):
        cfg = Config()
        cfg.base_url = "http://127.0.0.1:9"
        res = doctor.check_backend(cfg, offline=False)
        self.assertEqual(res[0]["status"], "warn")
        self.assertIn("base_url", res[0]["remedy"])

    def test_invalid_config_is_a_failure(self):
        with tempfile.TemporaryDirectory() as d:
            p = wjson(Path(d), "harness.json", {"backend": "nope"})
            cfg, res = doctor.check_config(p)
        self.assertEqual((cfg, res["status"]), (None, "fail"))

    def test_legacy_config_warns_with_migration_command(self):
        with tempfile.TemporaryDirectory() as d:
            p = wjson(Path(d), "harness.json", {"model": "m"})
            _, res = doctor.check_config(p)
        self.assertEqual(res["status"], "warn")
        self.assertIn("config migrate", res["remedy"])

    def test_cli_doctor_json_offline(self):
        r = subprocess.run([sys.executable, "-m", "harness", "doctor", "--offline", "--json"], cwd=tempfile.gettempdir(),
                           capture_output=True, text=True, env={**os.environ, "PYTHONPATH": str(REAL_ROOT)})
        self.assertIn(r.returncode, (0, 1), r.stderr)
        data = json.loads(r.stdout)
        self.assertEqual(sum(data["summary"].values()), len(data["checks"]))


class ScriptsTests(unittest.TestCase):
    def test_install_scripts_exist_and_are_wired(self):
        sh = (REAL_ROOT / "install.sh").read_text(encoding="utf-8")
        bat = (REAL_ROOT / "install.bat").read_text(encoding="utf-8")
        for text in (sh, bat):
            for needle in ("requirements.lock", "harness.example.json", "doctor", "config check", "venv"):
                self.assertIn(needle, text)
        self.assertNotIn("\r", sh)

    def test_pyproject_metadata(self):
        import tomllib
        d = tomllib.loads((REAL_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        self.assertEqual(d["project"]["version"], "0.3.0")
        self.assertEqual(d["project"]["requires-python"], ">=3.11")
        self.assertEqual(d["project"]["scripts"]["basalt-harness"], "harness.cli:main")
        opt = {x.split(">=")[0].lower() for x in d["project"]["optional-dependencies"]["optional"]}
        listed = {l.split("#")[0].strip().split(">=")[0].lower() for l in (REAL_ROOT / "requirements-optional.txt").read_text(encoding="utf-8").splitlines()
                  if l.strip() and not l.lstrip().startswith("#")}
        self.assertEqual(opt, listed)


if __name__ == "__main__":
    unittest.main()
