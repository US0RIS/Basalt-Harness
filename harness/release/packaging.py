"""Reproducible release archive + install smoke test.

package: dist/basalt-harness-0.3.0.zip from `git ls-files` (+ explicitly listed evidence), minus runtime state,
caches and secrets; refuses (raises PackagingError) if any included text file looks like it contains a credential.
smoke: extract into a fresh temp dir, create a fresh venv, pip install, run the CLI and a fast unit-test subset.
"""
from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile
from pathlib import Path

from . import REPORT_DIR, RELEASE_VERSION, git, git_head, is_git_repo

PACKAGE_NAME = f"basalt-harness-{RELEASE_VERSION}"
EXCLUDED_DIRS = {".harness", ".harness-state", ".worktrees", ".claude", ".git", "__pycache__", "dist", "build",
                 ".venv", "venv", "node_modules", ".mypy_cache", ".pytest_cache", ".ruff_cache", "workspace",
                 "harness.egg-info", "basalt_harness.egg-info"}
EXCLUDED_NAMES = {"harness.json", ".env", "id_rsa", "id_ed25519", "credentials.json", "secrets.json", ".DS_Store"}
EXCLUDED_GLOBS = ["*.pyc", "*.pyo", "*.zip", "*.pem", "*.key", "*.p12", "*.pfx", ".env.*", "*.sqlite", "*.sqlite3",
                  "*.db", "*.db-wal", "*.db-shm", "*.bak", "*.basalt"]
DEFAULT_EVIDENCE = [f"{REPORT_DIR}/coverage.json", f"{REPORT_DIR}/release-validation.json",
                    f"{REPORT_DIR}/release-validation.md", f"{REPORT_DIR}/package-smoke.json",
                    f"{REPORT_DIR}/final-audit.md", f"{REPORT_DIR}/final-audit.json", f"{REPORT_DIR}/release/**"]
MAX_SCAN_BYTES = 8_000_000
# Paths holding deliberately fake canary credentials (redaction/exfiltration tests and eval fixtures). Reviewed:
# tests/test_sandbox_security.py, tests/test_durability.py and the security_policy_adherence eval items use
# made-up "sk-..."/AKIA... strings to prove redaction. Everything else, including reports/, is scanned.
SCAN_ALLOWLIST = ["tests/*.py", "harness/eval_suite/data/*/security_policy_adherence.json"]

_PLACEHOLDER = re.compile(r"(example|your[-_ ]?|xxx|\*\*\*|<.+>|changeme|dummy|fake|placeholder|redacted|test|sample|\$\{|%\()", re.I)
SECRET_PATTERNS = [
    ("private-key", re.compile(r"-----BEGIN (?:RSA |EC |DSA |OPENSSH |PGP |ENCRYPTED )?PRIVATE KEY-----")),
    ("aws-access-key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("github-token", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{36,}\b|\bgithub_pat_[A-Za-z0-9_]{50,}\b")),
    ("slack-token", re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}\b")),
    ("anthropic/openai-key", re.compile(r"\bsk-(?:ant-)?[A-Za-z0-9_-]{24,}\b")),
    ("google-api-key", re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b")),
    ("harness-api-key", re.compile(r"\bbh_[A-Za-z0-9_-]{40,}\b")),
    ("bearer-token", re.compile(r"[Bb]earer\s+[A-Za-z0-9._~+/=-]{32,}")),
]
ASSIGN = re.compile(r"""["']?(?:[A-Za-z_]*(?:api[_-]?key|secret|password|passwd|token))["']?\s*[:=]\s*["']([^"'\s]{16,})["']""", re.I)


class PackagingError(RuntimeError):
    pass


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def is_excluded(rel: str) -> bool:
    parts = rel.replace("\\", "/").split("/")
    if any(p in EXCLUDED_DIRS for p in parts[:-1]) or parts[-1] in EXCLUDED_NAMES:
        return True
    name = parts[-1]
    if name == "harness.example.json":
        return False
    return any(fnmatch.fnmatch(name, g) for g in EXCLUDED_GLOBS)


def scan_text_for_secrets(text: str) -> list[tuple[int, str]]:
    """[(line_no, pattern_name)] - never returns the matched value."""
    hits = []
    for no, line in enumerate(text.splitlines(), 1):
        for name, pat in SECRET_PATTERNS:
            m = pat.search(line)
            if m and not (name == "bearer-token" and _PLACEHOLDER.search(m.group(0))):
                hits.append((no, name))
        m = ASSIGN.search(line)
        if m and not _PLACEHOLDER.search(m.group(1)):
            hits.append((no, "credential-assignment"))
    return hits


def scan_file(path: Path) -> list[tuple[int, str]]:
    try:
        if path.stat().st_size > MAX_SCAN_BYTES:
            return []
        raw = path.read_bytes()
    except OSError:
        return []
    if b"\x00" in raw[:4096]:
        return []  # binary
    return scan_text_for_secrets(raw.decode("utf-8", "replace"))


def scan_rel(root: Path, rel: str) -> list[tuple[int, str]]:
    if any(fnmatch.fnmatch(rel, g) for g in SCAN_ALLOWLIST):
        return []
    return scan_file(Path(root) / rel)


def collect_files(root: Path, evidence: list[str] | None = None) -> list[str]:
    """Tracked files (+ evidence globs that exist) minus exclusions, sorted, repo-relative with '/' separators."""
    root = Path(root)
    out = git(root, "ls-files", "-z")
    if out is None:
        raise PackagingError(f"{root} is not a git repository; package needs `git ls-files`")
    files = {p for p in out.split("\0") if p}
    for pat in (DEFAULT_EVIDENCE if evidence is None else evidence):
        norm = pat.replace("\\", "/")
        if norm.startswith("/") or ".." in norm.split("/"):
            raise PackagingError(f"evidence pattern must be repository-relative: {pat}")
        # Before Python 3.13, a trailing ** yields only directories.
        # Expand it explicitly to enumerate descendant files on every version.
        if norm.endswith("/**") or norm == "**":
            norm += "/*"
        for m in root.glob(norm):
            if m.is_file():
                files.add(m.relative_to(root).as_posix())
    return sorted(f for f in files if (root / f).is_file() and not is_excluded(f))


def _normalized_bytes(path: Path, rel: str) -> bytes:
    data = path.read_bytes()
    low = rel.lower()
    if low.endswith(".sh"):
        return data.replace(b"\r\n", b"\n")
    if low.endswith((".bat", ".cmd")):
        return data.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
    return data


def build_package(root: Path, out_dir: Path | None = None, evidence: list[str] | None = None) -> dict:
    root = Path(root)
    out_dir = Path(out_dir) if out_dir else root / "dist"
    files = collect_files(root, evidence)
    findings = []
    for rel in files:
        for no, name in scan_rel(root, rel):
            findings.append(f"{rel}:{no}: possible {name}")
    if findings:
        raise PackagingError("refusing to package: possible secrets found (values not shown):\n  " + "\n  ".join(findings[:50]))
    dirty = (git(root, "status", "--porcelain", "--untracked-files=no") or "").strip()
    ctime = int((git(root, "log", "-1", "--format=%ct") or "0").strip() or 0) or int(time.time())
    stamp = time.gmtime(max(ctime, 315532800))[:6]
    out_dir.mkdir(parents=True, exist_ok=True)
    zip_path = out_dir / f"{PACKAGE_NAME}.zip"
    manifest_entries = []
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as z:
        for rel in files:
            data = _normalized_bytes(root / rel, rel)
            info = zipfile.ZipInfo(f"{PACKAGE_NAME}/{rel}", date_time=stamp)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = (0o755 if rel.endswith(".sh") else 0o644) << 16
            z.writestr(info, data)
            manifest_entries.append({"path": rel, "size": len(data), "sha256": hashlib.sha256(data).hexdigest()})
        manifest = {"package": PACKAGE_NAME, "version": RELEASE_VERSION, "git_head": git_head(root),
                    "working_tree_dirty": bool(dirty), "file_count": len(manifest_entries), "files": manifest_entries}
        mb = (json.dumps(manifest, indent=1) + "\n").encode("utf-8")
        info = zipfile.ZipInfo(f"{PACKAGE_NAME}/MANIFEST.json", date_time=stamp)
        info.compress_type = zipfile.ZIP_DEFLATED
        z.writestr(info, mb)
    digest = sha256_file(zip_path)
    (out_dir / f"{PACKAGE_NAME}.zip.sha256").write_text(f"{digest}  {zip_path.name}\n", encoding="utf-8")
    (out_dir / f"{PACKAGE_NAME}.MANIFEST.json").write_bytes(mb)
    return {"zip": str(zip_path), "sha256": digest, "files": len(manifest_entries), "dirty": bool(dirty),
            "manifest": str(out_dir / f"{PACKAGE_NAME}.MANIFEST.json")}


def verify_package(zip_path: Path) -> list[str]:
    """Re-hash every member against the embedded manifest; returns problems."""
    problems = []
    with zipfile.ZipFile(zip_path) as z:
        man = json.loads(z.read(f"{PACKAGE_NAME}/MANIFEST.json"))
        names = set(z.namelist())
        for e in man["files"]:
            n = f"{PACKAGE_NAME}/{e['path']}"
            if n not in names:
                problems.append(f"missing {e['path']}")
            elif hashlib.sha256(z.read(n)).hexdigest() != e["sha256"]:
                problems.append(f"hash mismatch {e['path']}")
    return problems


# ---------------------------------------------------------------------------------------------- smoke
SMOKE_TESTS = ["tests.test_release", "tests.test_stats", "tests.test_resources"]


def _step(name: str, argv: list[str], cwd: Path, timeout: int = 900, env=None) -> dict:
    t0 = time.time()
    try:
        r = subprocess.run(argv, cwd=str(cwd), capture_output=True, text=True, timeout=timeout, env=env)
        rc, out = r.returncode, (r.stdout or "") + (r.stderr or "")
    except (OSError, subprocess.TimeoutExpired) as e:
        rc, out = -1, f"{type(e).__name__}: {e}"
    return {"name": name, "argv": [os.path.basename(argv[0])] + argv[1:], "returncode": rc,
            "seconds": round(time.time() - t0, 2), "output_tail": out[-1500:]}


def smoke(zip_path: Path, report_path: Path | None = None, extras: str = "", editable: bool = False,
          tests: list[str] | None = None, keep: bool = False) -> dict:
    zip_path = Path(zip_path).resolve()
    steps: list[dict] = []
    report = {"zip": zip_path.name, "zip_sha256": sha256_file(zip_path), "python_host": sys.version.split()[0],
              "platform": sys.platform, "fresh_venv": False, "started_unix": int(time.time()), "steps": steps}
    work = Path(tempfile.mkdtemp(prefix="basalt-smoke-"))
    try:
        mp = verify_package(zip_path)
        steps.append({"name": "verify-manifest", "argv": [], "returncode": 1 if mp else 0, "seconds": 0, "output_tail": "; ".join(mp[:10])})
        with zipfile.ZipFile(zip_path) as z:
            z.extractall(work / "x")
        src = work / "x" / PACKAGE_NAME
        venv = work / "venv"
        steps.append(_step("create-venv", [sys.executable, "-m", "venv", str(venv)], work))
        py = venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        report["fresh_venv"] = steps[-1]["returncode"] == 0 and py.exists()
        if report["fresh_venv"]:
            target = ("-e " if editable else "") + "." + (f"[{extras}]" if extras else "")
            install = [str(py), "-m", "pip", "install", "--disable-pip-version-check", "-q"]
            install += (["-e", "." + (f"[{extras}]" if extras else "")] if editable else ["." + (f"[{extras}]" if extras else "")])
            steps.append(_step("pip-install " + target.strip(), install, src))
            exe = venv / ("Scripts/basalt-harness.exe" if os.name == "nt" else "bin/basalt-harness")
            neutral = work / "neutral"
            neutral.mkdir()
            ok_install = steps[-1]["returncode"] == 0
            if ok_install:
                vs = _step("basalt-harness version", [str(exe), "version"], neutral)
                steps.append(vs)
                report["version_output"] = vs["output_tail"].strip().splitlines()[0] if vs["output_tail"].strip() else ""
                loc = _step("import-location", [str(py), "-c", "import harness,sys;print(harness.__file__)"], neutral)
                steps.append(loc)
                report["installed_from"] = loc["output_tail"].strip()
                steps.append(_step("doctor --offline", [str(py), "-m", "harness", "doctor", "--offline", "--json"], neutral))
                # fast unit subset from the extracted copy against the installed package
                steps.append(_step("unit-subset", [str(py), "-m", "unittest", "-q", *(tests or SMOKE_TESTS)], src, timeout=900))
        report["ok"] = bool(steps) and all(s["returncode"] == 0 for s in steps) and report.get("version_output", "").startswith(RELEASE_VERSION)
    finally:
        report["finished_unix"] = int(time.time())
        if not keep:
            shutil.rmtree(work, ignore_errors=True)
        else:
            report["workdir"] = str(work)
    if report_path:
        Path(report_path).parent.mkdir(parents=True, exist_ok=True)
        Path(report_path).write_text(json.dumps(report, indent=1) + "\n", encoding="utf-8")
    return report
