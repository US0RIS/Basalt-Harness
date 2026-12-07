"""Release gate engine: evaluates the data-driven table in gates.json against raw evidence on disk.

Each gate = list of checks; a check returns (ok, findings, evidence). Nothing parses prose for a verdict: logs are
parsed for unittest's own counters, JSON evidence is evaluated by criteria expressions, files are checked for
existence/magic bytes/hashes, freshness uses git commit times and file mtimes.
"""
from __future__ import annotations

import json
import re
import time
from pathlib import Path

from . import REPORT_DIR, git, git_head, is_git_repo
from . import coverage as cov
from .exprs import CriterionError, evaluate

TABLE_PATH = Path(__file__).with_name("gates.json")
ID_RE = re.compile(r"\bS\d+(?:\.\d+)*-\d+\b")
MANDATORY_BAD = {cov.UNAUDITED, "not_implemented"}


def load_table(path: Path | None = None) -> dict:
    return json.loads(Path(path or TABLE_PATH).read_text(encoding="utf-8"))


def _read_json(p: Path):
    return json.loads(p.read_text(encoding="utf-8-sig"))


def _read_text(p: Path) -> str:
    raw = p.read_bytes()
    if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return raw.decode("utf-16", "replace")
    return raw.decode("utf-8", "replace").replace("\x00", "")


# -------------------------------------------------------------------------------------- freshness
def latest_source_time(root: Path, paths: list[str]) -> tuple[float, str]:
    """Newest change among source paths: last commit time touching them or mtime of any dirty/untracked file."""
    if is_git_repo(root):
        best, why = 0.0, "no source commits"
        out = git(root, "log", "-1", "--format=%ct", "--", *paths)
        if out and out.strip():
            best, why = float(out.strip()), "last source commit"
        st = git(root, "status", "--porcelain", "-uall", "--", *paths) or ""
        for line in st.splitlines():
            f = root / line[3:].split(" -> ")[-1].strip('"')
            if f.is_file() and f.stat().st_mtime > best:
                best, why = f.stat().st_mtime, f"uncommitted change {line[3:]}"
        return best, why
    best, why = 0.0, "no source files"
    for p in paths:
        base = root / p
        files = [base] if base.is_file() else (base.rglob("*") if base.is_dir() else [])
        for f in files:
            if f.is_file() and "__pycache__" not in f.parts and f.stat().st_mtime > best:
                best, why = f.stat().st_mtime, f"mtime {f.relative_to(root).as_posix()}"
    return best, why


def is_fresh(root: Path, log: Path, header: dict, paths: list[str]) -> tuple[bool, str]:
    src_t, why = latest_source_time(root, paths)
    mt = log.stat().st_mtime
    if mt >= src_t:
        return True, "log newer than latest source change"
    head = header.get("git-head")
    if head and is_git_repo(root):
        d = git(root, "diff", "--quiet", head, "--", *paths)
        # git() returns None on non-zero exit (differences) and '' on success
        if d is not None and not (git(root, "status", "--porcelain", "--", *paths) or "").strip():
            return True, f"sources unchanged since logged git-head {head[:10]}"
    return False, (f"log is older than latest source change ({why}: "
                   f"{time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(src_t))} > log "
                   f"{time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(mt))})")


# -------------------------------------------------------------------------------------- test logs
def parse_test_log(text: str) -> dict:
    header = {}
    for line in text.splitlines()[:12]:
        m = re.match(r"#\s*([\w-]+):\s*(.*)", line)
        if m:
            header[m.group(1)] = m.group(2).strip()
    ran = [int(x) for x in re.findall(r"^Ran (\d+) tests? in", text, re.M)]
    res = {"header": header, "ran": ran[-1] if ran else None, "failures": 0, "errors": 0, "skipped": 0, "ok": False}
    lines = [l.strip() for l in text.splitlines() if l.strip()]
    final = next((l for l in reversed(lines) if re.match(r"^(OK\b|FAILED\b)", l)), "")
    res["final"] = final
    for k in ("failures", "errors", "skipped"):
        m = re.search(rf"\b{k}=(\d+)", final)
        res[k] = int(m.group(1)) if m else 0
    res["ok"] = bool(re.match(r"^OK\b", final)) and res["ran"] is not None
    return res


def check_test_log(root, p, ctx):
    f = root / p["log"]
    if not f.is_file():
        return False, [f"missing log {p['log']}"], {}
    r = parse_test_log(_read_text(f))
    findings = []
    if r["ran"] is None:
        findings.append("no 'Ran N tests' line (not a unittest log)")
    elif r["ran"] < p.get("min_tests", 1):
        findings.append(f"only {r['ran']} tests ran; minimum {p.get('min_tests', 1)}")
    if not r["ok"] or r["failures"] or r["errors"]:
        findings.append(f"suite did not pass: {r['final'] or 'no OK/FAILED line'} (failures={r['failures']}, errors={r['errors']})")
    cmd = r["header"].get("command", "")
    for needle in p.get("header_command_contains", []):
        if needle not in cmd:
            findings.append(f"log header '# command:' does not contain {needle!r} (log not produced by `release run-suite`?)")
    ev = {"ran": r["ran"], "skipped": r["skipped"], "failures": r["failures"], "errors": r["errors"], "final": r["final"]}
    if p.get("fresh", True):
        ok, why = is_fresh(root, f, r["header"], ctx["source_paths"])
        ev["freshness"] = why
        if not ok:
            findings.append(why)
    return not findings, findings, ev


# -------------------------------------------------------------------------------------- json criteria
def _dig(data, dotted):
    cur = data
    for part in dotted.split("."):
        if not isinstance(cur, dict) or part not in cur:
            raise KeyError(dotted)
        cur = cur[part]
    return cur


def check_json_criteria(root, p, ctx):
    f = root / p["file"]
    if not f.is_file():
        return False, [f"missing evidence file {p['file']}"], {}
    try:
        data = _read_json(f)
    except ValueError as e:
        return False, [f"{p['file']}: invalid JSON: {e}"], {}
    if not isinstance(data, dict):
        return False, [f"{p['file']}: root must be an object"], {}
    findings, results = [], {}
    for fld in p.get("required", []):
        try:
            _dig(data, fld)
        except KeyError:
            findings.append(f"required field missing: {fld}")
    if findings:
        return False, findings, {}
    for c in p.get("criteria", []):
        try:
            ok = bool(evaluate(c["expr"], data, root))
        except CriterionError as e:
            ok = False
            findings.append(f"criterion {c['id']} could not be evaluated: {e}")
            results[c["id"]] = "error"
            continue
        results[c["id"]] = "pass" if ok else "fail"
        if not ok:
            findings.append(f"criterion {c['id']} failed: {c['expr']}")
    return not findings, findings, {"criteria": results}


def check_glob_files(root, p, ctx):
    files = sorted(root.glob(p["glob"]))
    findings = []
    good = []
    for f in files:
        if not f.is_file():
            continue
        if f.stat().st_size < p.get("min_bytes", 1):
            findings.append(f"{f.name}: smaller than {p.get('min_bytes', 1)} bytes")
        elif p.get("png") and f.read_bytes()[:8] != b"\x89PNG\r\n\x1a\n":
            findings.append(f"{f.name}: not a PNG")
        else:
            good.append(f.name)
    if len(good) < p.get("min_count", 1):
        findings.append(f"{len(good)} valid file(s) match {p['glob']}; need {p.get('min_count', 1)}")
    return not findings, findings, {"matched": good}


def check_checksum_matches(root, p, ctx):
    jf, cf = root / p["json"], root / p["checksum_file"]
    if not jf.is_file() or not cf.is_file():
        return False, [f"missing {p['json'] if not jf.is_file() else p['checksum_file']}"], {}
    want = _read_json(jf).get(p["field"])
    have = cf.read_text(encoding="utf-8").split()[0] if cf.read_text(encoding="utf-8").strip() else ""
    if want != have:
        return False, [f"smoke-tested zip sha256 {str(want)[:12]} != dist checksum {have[:12]}: smoke test is for a different archive"], {}
    return True, [], {"sha256": have}


# -------------------------------------------------------------------------------------- requirements
def _status_problems(rec: dict, kind: str, root: Path, p: dict) -> list[str]:
    rid, st = rec["id"], rec.get("status")
    out = []
    mandatory_kind = kind in p.get("blocking_kinds", [])
    if st == cov.UNAUDITED or st not in cov.STATUSES:
        return [f"{rid}: status {st!r} (not audited)"]
    if st == "not_implemented" and mandatory_kind:
        out.append(f"{rid} [{kind}]: not_implemented")
    if st == "partial" and mandatory_kind and p.get("partial_blocks", True):
        out.append(f"{rid} [{kind}]: partial")
    if st == "environment_blocked":
        blocker = (rec.get("blocker") or "").strip()
        proc = (rec.get("validation_procedure") or "").strip()
        if len(blocker) < p.get("min_blocker_chars", 40):
            out.append(f"{rid}: environment_blocked without an exact blocker (>= {p.get('min_blocker_chars', 40)} chars)")
        suffixes = tuple(p.get("executable_procedure_suffixes", [".py", ".sh", ".bat"]))
        if not proc or not proc.lower().endswith(suffixes) or Path(proc).is_absolute() or ".." in Path(proc).parts or not (root / proc).is_file():
            out.append(f"{rid}: environment_blocked without an existing executable validation_procedure ({'/'.join(suffixes)})")
    if st == "not_applicable" and not (rec.get("notes") or "").strip():
        out.append(f"{rid}: not_applicable requires a justification in notes")
    if st == "implemented":
        has_impl = bool(rec.get("implementation"))
        has_ver = bool(rec.get("tests")) or bool(rec.get("evidence"))
        if not has_ver:
            out.append(f"{rid}: implemented but no tests or evidence cited")
        if kind == "implementation" and not has_impl:
            out.append(f"{rid}: implemented but no implementation reference")
    return out


def check_requirements_audited(root, p, ctx):
    try:
        reqs = cov.load_requirements(root)
    except OSError:
        return False, [f"missing {cov.REQUIREMENTS_REL}"], {}
    try:
        records = {r["id"]: r for r in cov.load_coverage(root)}
    except OSError:
        return False, [f"missing {cov.COVERAGE_REL} (run `python -m harness.release coverage-init`)"], {}
    findings, counts = [], {}
    for r in reqs:
        rec = records.get(r["id"])
        if rec is None:
            findings.append(f"{r['id']}: no coverage record")
            counts["missing"] = counts.get("missing", 0) + 1
            continue
        counts[rec.get("status")] = counts.get(rec.get("status"), 0) + 1
        findings += _status_problems(rec, r["kind"], root, p)
    extra = set(records) - {r["id"] for r in reqs}
    findings += [f"{i}: coverage record for unknown requirement" for i in sorted(extra)]
    ctx["status_by_id"] = {i: r.get("status") for i, r in records.items()}
    summary = f"{len(findings)} problem(s) over {len(reqs)} requirements"
    return not findings, ([summary] + findings[:40] + ([f"... {len(findings) - 40} more"] if len(findings) > 40 else [])) if findings else [], {"status_counts": counts, "requirements": len(reqs)}


def check_coverage_check(root, p, ctx):
    try:
        res = cov.check_coverage(root)
    except (OSError, ValueError) as e:
        return False, [f"cannot load coverage: {e}"], {}
    probs = res["problems"]
    return not probs, (probs[:40] + ([f"... {len(probs) - 40} more"] if len(probs) > 40 else [])), {"records": res["records"], "refs_checked": res["refs_checked"]}


# -------------------------------------------------------------------------------------- documents
def check_docs(root, p, ctx):
    findings, ev = [], {}
    base = ctx.get("baseline_commit")
    have_git = is_git_repo(root) and base and git(root, "cat-file", "-t", base) is not None
    for d in p.get("updated_required", []):
        f = root / d
        if not f.is_file() or f.stat().st_size < 200:
            findings.append(f"{d}: missing or trivially small")
            continue
        text = f.read_text(encoding="utf-8", errors="replace")
        if p.get("must_mention") and p["must_mention"] not in text:
            findings.append(f"{d}: does not mention version {p['must_mention']}")
        if have_git:
            changed = git(root, "diff", "--quiet", base, "--", d)
            tracked_clean = git(root, "status", "--porcelain", "--", d) or ""
            if changed is not None and not tracked_clean.strip():
                findings.append(f"{d}: unchanged since baseline commit {base}")
        for ph in p.get("forbidden_phrases", {}).get(d, []):
            if ph.lower() in text.lower():
                findings.append(f"{d}: contains stale phrase {ph!r}")
    for d in p.get("exist_only", []):
        if not (root / d).is_file() or (root / d).stat().st_size < 200:
            findings.append(f"{d}: missing")
    for d, phs in p.get("forbidden_phrases", {}).items():
        if d in p.get("updated_required", []):
            continue
        f = root / d
        if f.is_file():
            text = f.read_text(encoding="utf-8", errors="replace").lower()
            findings += [f"{d}: contains stale phrase {ph!r}" for ph in phs if ph.lower() in text]
    ev["freshness_basis"] = f"git diff vs {base}" if have_git else "no git baseline available: existence + version mention only"
    return not findings, findings, ev


def check_next_steps(root, p, ctx):
    f = root / p["file"]
    if not f.is_file():
        return False, [f"missing {p['file']}"], {}
    text = f.read_text(encoding="utf-8", errors="replace")
    findings = []
    status = ctx.get("status_by_id")
    if status is None:
        try:
            status = {r["id"]: r.get("status") for r in cov.load_coverage(root)}
        except (OSError, ValueError):
            status = {}
    ids = sorted(set(ID_RE.findall(text)))
    for i in ids:
        st = status.get(i, "unknown id / no coverage record")
        if st not in ("implemented", "not_applicable"):
            findings.append(f"{i}: listed in NEXT_STEPS but status is {st}")
    for no, line in enumerate(text.splitlines(), 1):
        if re.search(r"\bmandatory\b", line, re.I) and re.search(r"defer", line, re.I):
            findings.append(f"line {no}: mandatory item marked deferred")
    low = text.lower()
    findings += [f"contains stale phrase {ph!r}" for ph in p.get("forbidden_phrases", []) if ph.lower() in low]
    return not findings, findings, {"requirement_ids_referenced": ids}


# -------------------------------------------------------------------------------------- misc
def check_secrets(root, p, ctx):
    from . import packaging
    try:
        files = packaging.collect_files(root, [])
    except packaging.PackagingError as e:
        return False, [str(e)], {}
    hits = [f"{rel}:{no}: possible {name}" for rel in files for no, name in packaging.scan_rel(root, rel)]
    return not hits, hits[:40], {"files_scanned": len(files)}


def check_version_consistent(root, p, ctx):
    want, findings = p["version"], []
    init = root / "harness" / "__init__.py"
    m = re.search(r'__version__\s*=\s*"([^"]+)"', init.read_text(encoding="utf-8")) if init.is_file() else None
    if not m or m.group(1) != want:
        findings.append(f"harness.__version__ is {m.group(1) if m else 'missing'}, want {want}")
    pp = root / "pyproject.toml"
    m = re.search(r'^version\s*=\s*"([^"]+)"', pp.read_text(encoding="utf-8"), re.M) if pp.is_file() else None
    if not m or m.group(1) != want:
        findings.append(f"pyproject.toml version is {m.group(1) if m else 'missing'}, want {want}")
    cl = root / "CHANGELOG.md"
    if not cl.is_file() or want not in cl.read_text(encoding="utf-8", errors="replace")[:4000]:
        findings.append(f"CHANGELOG.md top does not mention {want}")
    return not findings, findings, {}


def check_lockfile(root, p, ctx):
    f = root / p["file"]
    if not f.is_file():
        return False, [f"missing {p['file']}"], {}
    pins, bad = 0, []
    for no, line in enumerate(f.read_text(encoding="utf-8").splitlines(), 1):
        s = line.split("#")[0].strip()
        if not s or s.startswith(("-", "--")):
            continue
        if re.match(r"^[A-Za-z0-9_.\-\[\]]+==[\w.!+\-]+(\s*;.*)?(\s+--hash=\S+)*$", s):
            pins += 1
        else:
            bad.append(f"line {no}: not an exact pin: {s}")
    if not pins:
        bad.append("no pinned requirements")
    return not bad, bad, {"pins": pins}


def check_ci_matrix(root, p, ctx):
    f = root / p["file"]
    if not f.is_file():
        return False, [f"missing {p['file']}"], {}
    text = f.read_text(encoding="utf-8")
    findings = []
    try:
        import yaml
        doc = yaml.safe_load(text)
        jobs = doc["jobs"]
        matrices = [j.get("strategy", {}).get("matrix", {}) for j in jobs.values()]
        oses = set(sum((m.get("os", []) for m in matrices if isinstance(m.get("os"), list)), []))
        pys = set(str(x) for x in sum((m.get("python", []) for m in matrices if isinstance(m.get("python"), list)), []))
        uses_upload = "actions/upload-artifact" in text
    except ImportError:
        oses = {o for o in p["os"] if o in text}
        pys = {v for v in p["python"] if v in text}
        uses_upload = "actions/upload-artifact" in text
    except Exception as e:  # noqa: BLE001
        return False, [f"{p['file']} is not valid workflow YAML: {e}"], {}
    findings += [f"matrix lacks os {o}" for o in p["os"] if o not in oses]
    findings += [f"matrix lacks python {v}" for v in p["python"] if v not in pys]
    if not uses_upload:
        findings.append("no actions/upload-artifact step")
    return not findings, findings, {"os": sorted(oses), "python": sorted(pys)}


CHECKS = {
    "requirements_audited": check_requirements_audited, "coverage_check": check_coverage_check,
    "test_log": check_test_log, "json_criteria": check_json_criteria, "glob_files": check_glob_files,
    "checksum_matches": check_checksum_matches, "docs": check_docs, "next_steps": check_next_steps,
    "secrets": check_secrets, "version_consistent": check_version_consistent, "lockfile": check_lockfile,
    "ci_matrix": check_ci_matrix,
}


def run_gates(root: Path, table: dict | None = None, strict: bool = False) -> dict:
    root = Path(root)
    table = table or load_table()
    ctx = {"source_paths": table.get("source_paths", []), "baseline_commit": table.get("baseline_commit")}
    gates = []
    for g in table["gates"]:
        checks = []
        for c in g["checks"]:
            fn = CHECKS.get(c["type"])
            if fn is None:
                checks.append({"label": c.get("label", c["type"]), "type": c["type"], "ok": False, "findings": [f"unknown check type {c['type']}"], "evidence": {}})
                continue
            try:
                ok, findings, ev = fn(root, c, ctx)
            except Exception as e:  # noqa: BLE001 - a crashing check is a failing check
                ok, findings, ev = False, [f"check crashed: {type(e).__name__}: {e}"], {}
            checks.append({"label": c.get("label", c["type"]), "type": c["type"], "ok": bool(ok), "findings": findings, "evidence": ev})
        passed = all(c["ok"] for c in checks)
        gates.append({"id": g["id"], "title": g["title"], "mandatory": bool(g.get("mandatory", True)),
                      "status": "pass" if passed else "fail", "checks": checks})
    blocking = [g["id"] for g in gates if g["status"] == "fail" and (g["mandatory"] or strict)]
    advisory = [g["id"] for g in gates if g["status"] == "fail" and not g["mandatory"] and not strict]
    return {"generated_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "root": str(root), "git_head": git_head(root),
            "strict": strict, "release_ready": not blocking,
            "summary": {"gates": len(gates), "passed": sum(g["status"] == "pass" for g in gates),
                        "failed_blocking": blocking, "failed_advisory": advisory},
            "gates": gates}


def render_md(result: dict) -> str:
    lines = ["# Release validation", "",
             f"Generated {result['generated_utc']} at git head `{(result['git_head'] or 'n/a')[:12]}`; strict={result['strict']}.", "",
             f"**Release ready: {'YES' if result['release_ready'] else 'NO'}** "
             f"({result['summary']['passed']}/{result['summary']['gates']} gates pass; blocking failures: "
             f"{', '.join(result['summary']['failed_blocking']) or 'none'})", "",
             "| Gate | Mandatory | Status | Title |", "|---|---|---|---|"]
    for g in result["gates"]:
        lines.append(f"| {g['id']} | {'yes' if g['mandatory'] else 'advisory'} | {g['status'].upper()} | {g['title']} |")
    for g in result["gates"]:
        if g["status"] == "pass":
            continue
        lines += ["", f"## {g['id']} - FAIL", ""]
        for c in g["checks"]:
            if c["ok"]:
                continue
            lines.append(f"- **{c['label']}**")
            lines += [f"  - {f}" for f in c["findings"][:25]]
    return "\n".join(lines) + "\n"


def validate(root: Path, strict: bool = False, table_path: Path | None = None, write: bool = True) -> dict:
    root = Path(root)
    result = run_gates(root, load_table(table_path), strict)
    if write:
        out = root / REPORT_DIR
        out.mkdir(parents=True, exist_ok=True)
        (out / "release-validation.json").write_text(json.dumps(result, indent=1) + "\n", encoding="utf-8")
        (out / "release-validation.md").write_text(render_md(result), encoding="utf-8")
    return result
