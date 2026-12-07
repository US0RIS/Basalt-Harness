"""Requirement coverage ledger: skeleton creation and referential-integrity checking.

coverage.json is a list with one record per requirement id in requirements.json:
  {"id", "status", "implementation": ["file:symbol"], "tests": ["tests.module.Class.test"],
   "evidence": ["reports/..."], "validation_level": [...], "notes",
   "blocker", "validation_procedure"}            # the last two only matter for status environment_blocked
`coverage-init` never invents a status: every record starts "unaudited" and auditors fill it in.
"""
from __future__ import annotations

import importlib
import json
import sys
import unittest
from pathlib import Path

from . import REPORT_DIR

STATUSES = ("implemented", "partial", "not_implemented", "environment_blocked", "not_applicable")
UNAUDITED = "unaudited"
VALIDATION_LEVELS = ("unit", "integration", "live_model", "windows", "macos", "linux")
REQUIREMENTS_REL = f"{REPORT_DIR}/requirements.json"
COVERAGE_REL = f"{REPORT_DIR}/coverage.json"


def skeleton_record(req_id: str) -> dict:
    return {"id": req_id, "status": UNAUDITED, "implementation": [], "tests": [], "evidence": [],
            "validation_level": [], "notes": "", "blocker": "", "validation_procedure": ""}


def load_requirements(root: Path) -> list[dict]:
    return json.loads((Path(root) / REQUIREMENTS_REL).read_text(encoding="utf-8"))


def load_coverage(root: Path) -> list[dict]:
    return json.loads((Path(root) / COVERAGE_REL).read_text(encoding="utf-8"))


def init(root: Path, force: bool = False) -> dict:
    """Create the skeleton, or (default) add missing ids while preserving every audited record."""
    root = Path(root)
    reqs = load_requirements(root)
    out = root / COVERAGE_REL
    existing: dict[str, dict] = {}
    if out.exists() and not force:
        existing = {r["id"]: r for r in json.loads(out.read_text(encoding="utf-8"))}
    records, added = [], 0
    for r in reqs:
        if r["id"] in existing:
            records.append(existing[r["id"]])
        else:
            records.append(skeleton_record(r["id"]))
            added += 1
    out.write_text(json.dumps(records, indent=1) + "\n", encoding="utf-8")
    return {"path": str(out), "total": len(records), "added": added, "kept": len(records) - added}


# ---------------------------------------------------------------------------------------------- checking
def _module_for(rel: str) -> str:
    p = Path(rel.replace("\\", "/"))
    parts = list(p.with_suffix("").parts)
    if parts and parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


def _resolve_symbol(obj, dotted: str):
    for part in dotted.split("."):
        obj = getattr(obj, part)
    return obj


def check_implementation_ref(root: Path, ref: str) -> str | None:
    """'path/file.py:Symbol.attr' -> None if OK else a problem string. Non-.py files: must exist (and, with a
    symbol, contain that text)."""
    if not isinstance(ref, str) or not ref.strip():
        return "empty implementation reference"
    rel, _, symbol = ref.partition(":")
    if len(rel) == 1 and symbol[:1] in ("\\", "/"):  # windows drive letter, not allowed anyway
        return f"{ref}: absolute paths are not allowed"
    if Path(rel).is_absolute() or ".." in Path(rel).parts:
        return f"{ref}: path must be repository-relative"
    f = root / rel
    if not f.is_file():
        return f"{ref}: file {rel} does not exist"
    if f.suffix != ".py":
        if symbol and symbol not in f.read_text(encoding="utf-8", errors="replace"):
            return f"{ref}: text {symbol!r} not found in {rel}"
        return None
    modname = _module_for(rel)
    try:
        mod = importlib.import_module(modname)
    except Exception as e:  # noqa: BLE001 - report any import failure
        return f"{ref}: cannot import {modname}: {type(e).__name__}: {e}"
    if Path(getattr(mod, "__file__", "") or "").resolve() != f.resolve():
        return f"{ref}: module {modname} resolved to {getattr(mod, '__file__', None)} not {rel}"
    if not symbol:
        return None
    try:
        _resolve_symbol(mod, symbol)
    except AttributeError:
        return f"{ref}: symbol {symbol} not found in {modname}"
    return None


def check_test_ref(name: str) -> str | None:
    if not isinstance(name, str) or not name.strip():
        return "empty test reference"
    suite = unittest.defaultTestLoader.loadTestsFromName(name)

    def flat(s):
        for t in s:
            if isinstance(t, unittest.TestSuite):
                yield from flat(t)
            else:
                yield t
    tests = list(flat(suite))
    if not tests:
        return f"{name}: matches no tests"
    for t in tests:
        if type(t).__name__ == "_FailedTest":
            return f"{name}: not loadable ({getattr(t, '_exception', 'load error')})"
    return None


def check_coverage(root: Path, coverage: list[dict] | None = None) -> dict:
    """Validate every reference in every record. Returns {"problems": [...], "records": n, "refs_checked": {...}}."""
    root = Path(root)
    records = coverage if coverage is not None else load_coverage(root)
    problems: list[str] = []
    counts = {"implementation": 0, "tests": 0, "evidence": 0}
    sys.path.insert(0, str(root))
    importlib.invalidate_caches()
    try:
        seen_ids = set()
        for rec in records:
            rid = rec.get("id", "?")
            if rid in seen_ids:
                problems.append(f"{rid}: duplicate record")
            seen_ids.add(rid)
            st = rec.get("status")
            if st != UNAUDITED and st not in STATUSES:
                problems.append(f"{rid}: invalid status {st!r}")
            for lv in rec.get("validation_level", []) or []:
                if lv not in VALIDATION_LEVELS:
                    problems.append(f"{rid}: invalid validation_level {lv!r}")
            for ref in rec.get("implementation", []) or []:
                counts["implementation"] += 1
                msg = check_implementation_ref(root, ref)
                if msg:
                    problems.append(f"{rid}: {msg}")
            for t in rec.get("tests", []) or []:
                counts["tests"] += 1
                msg = check_test_ref(t)
                if msg:
                    problems.append(f"{rid}: {msg}")
            for ev in rec.get("evidence", []) or []:
                counts["evidence"] += 1
                if not isinstance(ev, str) or Path(ev).is_absolute() or ".." in Path(ev).parts or not (root / ev).exists():
                    problems.append(f"{rid}: evidence path {ev!r} does not exist (repository-relative required)")
    finally:
        try:
            sys.path.remove(str(root))
        except ValueError:
            pass
    return {"problems": problems, "records": len(records), "refs_checked": counts}
