"""CLI: python -m harness.release <command>"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from pathlib import Path

from . import REPORT_DIR, default_root, git, git_head
from . import coverage as cov
from . import gates, packaging

SECURITY_MODULES = ["tests.test_sandbox_security", "tests.test_security_paths", "tests.test_browser_security"]


def _suite(root: Path, argv: list[str], log: Path) -> int:
    """Run unittest and write a log with a machine-readable header (command, git head, dirty flag, timestamps)."""
    started = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    dirty = bool((git(root, "status", "--porcelain", "--untracked-files=no") or "").strip())
    cmd = [sys.executable, "-m", "unittest", *argv]
    r = subprocess.run(cmd, cwd=str(root), capture_output=True, text=True, errors="replace")
    header = (f"# command: python -m unittest {' '.join(argv)}\n# git-head: {git_head(root) or 'n/a'}\n# git-dirty: {str(dirty).lower()}\n"
              f"# started_utc: {started}\n# finished_utc: {time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}\n"
              f"# python: {sys.version.split()[0]} {sys.platform}\n# exit: {r.returncode}\n")
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text(header + (r.stdout or "") + (r.stderr or ""), encoding="utf-8")
    return r.returncode


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m harness.release", description="Basalt Harness v0.3.0 release tooling")
    ap.add_argument("--root", default=str(default_root()))
    sub = ap.add_subparsers(dest="cmd", required=True)
    ci = sub.add_parser("coverage-init", help="create/extend coverage.json from requirements.json (status 'unaudited')")
    ci.add_argument("--force", action="store_true", help="discard existing audit records (dangerous)")
    sub.add_parser("coverage-check", help="verify referenced files/symbols/tests/evidence exist")
    rs = sub.add_parser("run-suite", help="run full regression + security suites and write release logs")
    rs.add_argument("--only", choices=["regression", "security"], default=None)
    v = sub.add_parser("validate", help="evaluate release gates; non-zero exit if a mandatory gate fails")
    v.add_argument("--strict", action="store_true", help="advisory gates are also blocking")
    v.add_argument("--table", default=None, help="alternative gate table JSON")
    pk = sub.add_parser("package", help="build dist/basalt-harness-0.3.0.zip + sha256 + MANIFEST")
    pk.add_argument("--out", default=None)
    pk.add_argument("--evidence", action="append", default=None, help="extra repo-relative evidence glob (repeatable)")
    sm = sub.add_parser("smoke", help="fresh-venv install smoke test of a package zip")
    sm.add_argument("zip")
    sm.add_argument("--extras", default="", help="pip extras to install, e.g. 'optional'")
    sm.add_argument("--editable", action="store_true")
    sm.add_argument("--keep", action="store_true")
    sm.add_argument("--report", default=None)
    a = ap.parse_args(argv)
    root = Path(a.root).resolve()

    if a.cmd == "coverage-init":
        print(json.dumps(cov.init(root, a.force), indent=1))
        return 0
    if a.cmd == "coverage-check":
        res = cov.check_coverage(root)
        for p in res["problems"][:200]:
            print("PROBLEM:", p)
        print(f"{res['records']} records, refs checked {res['refs_checked']}, {len(res['problems'])} problem(s)")
        return 1 if res["problems"] else 0
    if a.cmd == "run-suite":
        rel = root / REPORT_DIR / "release"
        rc = 0
        if a.only in (None, "regression"):
            rc |= _suite(root, ["discover"], rel / "regression-suite.log")
        if a.only in (None, "security"):
            for m in SECURITY_MODULES:
                rc |= _suite(root, [m], rel / f"security-{m.split('.')[-1]}.log")
        print("suite logs written to", rel, "exit", rc)
        return 1 if rc else 0
    if a.cmd == "validate":
        res = gates.validate(root, a.strict, Path(a.table) if a.table else None)
        for g in res["gates"]:
            print(f"{g['status'].upper():4} {'M' if g['mandatory'] else 'a'} {g['id']}")
        s = res["summary"]
        print(f"{s['passed']}/{s['gates']} gates pass; blocking failures: {', '.join(s['failed_blocking']) or 'none'}")
        print(f"wrote {REPORT_DIR}/release-validation.json and .md")
        return 0 if res["release_ready"] else 1
    if a.cmd == "package":
        try:
            res = packaging.build_package(root, Path(a.out) if a.out else None, a.evidence)
        except packaging.PackagingError as e:
            print(f"PACKAGE REFUSED: {e}", file=sys.stderr)
            return 2
        print(json.dumps(res, indent=1))
        if res["dirty"]:
            print("WARNING: working tree has uncommitted tracked changes; archive reflects the working tree, not HEAD", file=sys.stderr)
        return 0
    if a.cmd == "smoke":
        rep = Path(a.report) if a.report else root / REPORT_DIR / "package-smoke.json"
        res = packaging.smoke(Path(a.zip), rep, a.extras, a.editable, keep=a.keep)
        for s in res["steps"]:
            print(f"{'ok  ' if s['returncode'] == 0 else 'FAIL'} {s['name']} ({s['seconds']}s)")
            if s["returncode"] != 0:
                print("     ", s["output_tail"][-400:].replace("\n", "\n      "))
        print("smoke", "PASSED" if res["ok"] else "FAILED", "->", rep)
        return 0 if res["ok"] else 1
    return 2


if __name__ == "__main__":
    sys.exit(main())
