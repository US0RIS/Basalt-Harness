"""Software-engineering support: repository indexing, symbol search, read-only git, transactional unified-diff
patching with rollback, test/lint/build detection, and test-weakening measurement."""
from __future__ import annotations

import ast
import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from .secure_fs import read_bytes as bounded_read

SKIP_DIRS = {".git", ".hg", ".svn", "node_modules", "__pycache__", ".venv", "venv", "env", "dist", "build", ".harness",
             ".mypy_cache", ".pytest_cache", ".ruff_cache", "target", ".idea", ".vscode", ".next", "coverage"}
CODE_EXT = {".py", ".js", ".mjs", ".ts", ".tsx", ".jsx", ".go", ".rs", ".java", ".kt", ".cs", ".c", ".h", ".cpp", ".hpp",
            ".swift", ".rb", ".php", ".scala", ".lua", ".sh", ".ps1", ".sql"}
SYMBOL_RE = {
    ".js": r"^\s*(?:export\s+)?(?:async\s+)?(?:function\s+(\w+)|class\s+(\w+)|(?:const|let|var)\s+(\w+)\s*=\s*(?:async\s*)?\()",
    ".ts": r"^\s*(?:export\s+)?(?:async\s+)?(?:function\s+(\w+)|class\s+(\w+)|interface\s+(\w+)|type\s+(\w+)\s*=|(?:const|let)\s+(\w+)\s*=\s*(?:async\s*)?\()",
    ".go": r"^\s*(?:func\s+(?:\([^)]*\)\s*)?(\w+)|type\s+(\w+)\s+(?:struct|interface))",
    ".rs": r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:fn\s+(\w+)|struct\s+(\w+)|enum\s+(\w+)|trait\s+(\w+)|impl(?:<[^>]*>)?\s+(\w+))",
    ".java": r"^\s*(?:public|private|protected|static|final|abstract|\s)*(?:class|interface|enum|record)\s+(\w+)|^\s*(?:public|private|protected|static|final|synchronized|\s)+[\w<>\[\],\s]+\s+(\w+)\s*\(",
    ".c": r"^\s*(?:static\s+|inline\s+|extern\s+)*[\w\*\s]+?\b(\w+)\s*\([^;]*\)\s*\{?\s*$|^\s*(?:typedef\s+)?struct\s+(\w+)",
    ".swift": r"^\s*(?:public\s+|private\s+|internal\s+|open\s+|final\s+)*(?:func|class|struct|enum|protocol)\s+(\w+)",
    ".rb": r"^\s*(?:def|class|module)\s+([\w.]+)",
    ".cs": r"^\s*(?:public|private|internal|protected|static|sealed|abstract|partial|\s)*(?:class|interface|struct|enum|record)\s+(\w+)",
}
for _a, _b in ((".mjs", ".js"), (".jsx", ".js"), (".tsx", ".ts"), (".kt", ".java"), (".scala", ".java"), (".h", ".c"),
               (".cpp", ".c"), (".hpp", ".c")):
    SYMBOL_RE[_a] = SYMBOL_RE[_b]


def iter_files(root: Path, exts: set[str] | None = None, limit: int = 20000):
    n = 0
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS and not d.startswith(".") and not (Path(dirpath)/d).is_symlink() and not getattr(Path(dirpath)/d,"is_junction",lambda:False)()]
        for f in filenames:
            p = Path(dirpath) / f
            if p.is_symlink() or getattr(p,"is_junction",lambda:False)() or not p.is_file():continue
            if exts is None or p.suffix.lower() in exts:
                try:
                    if root.resolve() not in p.resolve().parents or p.stat().st_nlink!=1:continue
                except OSError:continue
                yield p
                n += 1
                if n >= limit:
                    return


def python_symbols(text: str) -> list[dict]:
    out = []
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return out
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            kind = "class" if isinstance(node, ast.ClassDef) else "function"
            sig = ""
            if kind == "function":
                try:
                    sig = "(" + ast.unparse(node.args) + ")"
                except Exception:
                    sig = "(…)"
            out.append({"name": node.name, "kind": kind, "line": node.lineno, "end": getattr(node, "end_lineno", node.lineno),
                        "signature": sig})
    return out


def symbols_for(path: Path, text: str) -> list[dict]:
    if path.suffix == ".py":
        return python_symbols(text)
    rx = SYMBOL_RE.get(path.suffix.lower())
    if not rx:
        return []
    out = []
    for i, line in enumerate(text.splitlines(), 1):
        m = re.match(rx, line)
        if m:
            name = next((g for g in m.groups() if g), None)
            if name and name not in ("if", "for", "while", "switch", "return", "catch"):
                out.append({"name": name, "kind": "symbol", "line": i})
    return out


def repo_map(root: Path, max_files: int = 400) -> dict:
    files, langs = [], {}
    for p in iter_files(root, CODE_EXT | {".md", ".toml", ".json", ".yaml", ".yml", ".cfg", ".txt"}, limit=max_files * 5):
        rel = str(p.relative_to(root)).replace("\\", "/")
        try:
            size = p.stat().st_size
        except (OSError,ValueError):
            continue
        langs[p.suffix] = langs.get(p.suffix, 0) + 1
        entry = {"path": rel, "size": size}
        if p.suffix.lower() in CODE_EXT and size < 400_000:
            try:
                syms = symbols_for(p, bounded_read(root,p,5_000_000).decode("utf-8",errors="replace"))
                entry["symbols"] = [f"{s['name']}{s.get('signature', '')}" for s in syms[:40]]
            except (OSError,ValueError):
                pass
        files.append(entry)
        if len(files) >= max_files:
            break
    return {"root": str(root), "files": files, "languages": langs, "build": detect_build(root), "tests": detect_tests(root),
            "linters": detect_linters(root)}


def symbol_search(root: Path, name: str, limit: int = 50) -> list[dict]:
    rx = re.compile(name if any(c in name for c in "^$.*[]()") else rf"^{re.escape(name)}$", re.I)
    out = []
    for p in iter_files(root, CODE_EXT):
        try:
            text = bounded_read(root,p,5_000_000).decode("utf-8",errors="replace")
        except (OSError,ValueError):
            continue
        for s in symbols_for(p, text):
            if rx.search(s["name"]):
                out.append({"path": str(p.relative_to(root)).replace("\\", "/"), **s})
                if len(out) >= limit:
                    return out
    refs = 0
    for p in iter_files(root, CODE_EXT):
        if refs >= limit:
            break
        try:
            for i, line in enumerate(bounded_read(root,p,5_000_000).decode("utf-8",errors="replace").splitlines(), 1):
                if re.search(rf"\b{re.escape(name)}\b", line):
                    out.append({"path": str(p.relative_to(root)).replace("\\", "/"), "kind": "reference", "line": i,
                                "name": name, "text": line.strip()[:200]})
                    refs += 1
                    if refs >= limit:
                        break
        except (OSError,ValueError):
            continue
    return out


def detect_build(root: Path) -> list[str]:
    marks = {"pyproject.toml": "python (pyproject)", "setup.py": "python (setup.py)", "requirements.txt": "python (pip)",
             "package.json": "node (npm/yarn/pnpm)", "Cargo.toml": "rust (cargo)", "go.mod": "go", "pom.xml": "java (maven)",
             "build.gradle": "jvm (gradle)", "build.gradle.kts": "jvm (gradle)", "CMakeLists.txt": "c/c++ (cmake)",
             "Makefile": "make", "Package.swift": "swift (spm)", "*.sln": ".NET", "*.csproj": ".NET"}
    found = []
    for pat, label in marks.items():
        if list(root.glob(pat)):
            found.append(label)
    return found


def detect_tests(root: Path) -> dict:
    cmds = []
    if (root / "package.json").exists():
        try:
            pkg = json.loads(bounded_read(root,root / "package.json",1_000_000).decode("utf-8"))
            if (pkg.get("scripts") or {}).get("test"):
                cmds.append("npm test --silent")
        except (json.JSONDecodeError, OSError):
            pass
    if (root / "Cargo.toml").exists():
        cmds.append("cargo test")
    if (root / "go.mod").exists():
        cmds.append("go test ./...")
    py_tests = [p for p in iter_files(root, {".py"}, 5000) if re.match(r"(test_.*|.*_test)\.py$", p.name)]
    if py_tests:
        has_pytest = shutil.which("pytest") is not None or _importable("pytest")
        cmds.insert(0, "python -m pytest -q" if has_pytest else "python -m unittest discover -v")
    return {"commands": cmds, "python_test_files": len(py_tests)}


def detect_linters(root: Path) -> list[str]:
    out = []
    for tool, cmd in (("ruff", "ruff check ."), ("flake8", "flake8"), ("pyflakes", "pyflakes ."), ("eslint", "npx eslint ."),
                      ("cargo", "cargo clippy")):
        if shutil.which(tool):
            out.append(cmd)
    return out


def _importable(mod: str) -> bool:
    import importlib.util
    return importlib.util.find_spec(mod) is not None


def git(root: Path, args: list[str], timeout: float = 30) -> tuple[int, str]:
    allowed = {"status", "diff", "log", "show", "blame", "branch", "rev-parse", "ls-files"}
    if not args or args[0] not in allowed:
        raise ValueError(f"only read-only git subcommands are allowed: {sorted(allowed)}")
    if any(a.startswith(("--output","--ext-diff","--textconv","--exec","--config","--recurse-submodules")) or a in ("-o",) for a in args):
        raise ValueError("output redirection or executable-helper flags are not allowed")
    if args[0]=="branch" and any(a not in ("--list","-l","-a","--all","-r","--remotes","-v","-vv","--show-current","--no-color") for a in args[1:]):
        raise ValueError("branch is read-only; use --list or --show-current")
    exe = shutil.which("git")
    if not exe:
        return 127, "git is not installed"
    from .sandbox import base_env,run_capped
    import tempfile
    with tempfile.TemporaryDirectory(prefix="basalt-git-") as tmp:
        env={**base_env(Path(tmp),str(root)),"GIT_TERMINAL_PROMPT":"0","GIT_CONFIG_NOSYSTEM":"1","GIT_CONFIG_GLOBAL":os.devnull,"GIT_OPTIONAL_LOCKS":"0","GIT_NO_REPLACE_OBJECTS":"1"}
        safe_args=list(args)
        if args[0] in ("diff","log","show"):safe_args[1:1]=["--no-ext-diff","--no-textconv"]
        code,out,err,status,_,_=run_capped([exe,"--no-pager","-c","core.fsmonitor=false","-c","core.hooksPath="+os.devnull,"-c","core.pager=cat","-c","color.ui=never","-c","diff.external=",*safe_args],cwd=root,env=env,timeout=timeout,cancel=None,max_output=200_000)
    return code if code is not None else 124, (out+("\n"+err if err else ""))[:200_000]


# ------------------------------------------------------------------------------ test weakening
def test_profile(path: Path, text: str) -> dict | None:
    """Counts of tests and assertions, or None if the file isn't a test file."""
    name = path.name.lower()
    is_test = bool(re.match(r"(test_.*|.*_test|.*\.test|.*\.spec)\.\w+$", name)) or "/tests/" in str(path).replace("\\", "/")
    if not is_test:
        return None
    if path.suffix == ".py":
        try:
            tree = ast.parse(text)
            tests = sum(1 for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
                        and n.name.startswith("test"))
            asserts = sum(1 for n in ast.walk(tree) if isinstance(n, ast.Assert)) + len(re.findall(r"\bself\.assert\w+\(", text)) \
                + len(re.findall(r"\bpytest\.raises\(", text))
            skips = len(re.findall(r"@(pytest\.mark\.skip|unittest\.skip)|\bself\.skipTest\(", text))
            return {"tests": tests, "asserts": asserts, "skips": skips}
        except SyntaxError:
            pass
    tests = len(re.findall(r"\b(it|test|describe)\s*\(", text)) + len(re.findall(r"#\[test\]|func Test\w+\(", text))
    asserts = len(re.findall(r"\b(expect|assert\w*|require\.\w+)\s*\(", text))
    skips = len(re.findall(r"\.(skip|only)\(|xit\(|t\.Skip\(", text))
    return {"tests": tests, "asserts": asserts, "skips": skips}


def weakening(path: Path, before: str, after: str) -> dict | None:
    b, a = test_profile(path, before), test_profile(path, after)
    if b is None or a is None:
        return None
    weakened = a["tests"] < b["tests"] or a["asserts"] < b["asserts"] or a["skips"] > b["skips"]
    return {"path": str(path), "before": b, "after": a, "weakened": weakened}


# ------------------------------------------------------------------------------ unified-diff patching
class PatchError(Exception):
    pass


HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


def parse_patch(patch: str) -> list[dict]:
    files, cur, hunk = [], None, None
    lines = patch.replace("\r\n", "\n").split("\n")
    i = 0
    while i < len(lines):
        line = lines[i]
        if line.startswith("--- "):
            src = line[4:].split("\t")[0].strip()
            if i + 1 < len(lines) and lines[i + 1].startswith("+++ "):
                dst = lines[i + 1][4:].split("\t")[0].strip()
                cur = {"src": _strip_prefix(src), "dst": _strip_prefix(dst), "hunks": []}
                files.append(cur)
                i += 2
                continue
        m = HUNK.match(line)
        if m and cur is not None:
            hunk = {"old_start": int(m.group(1)), "lines": []}
            cur["hunks"].append(hunk)
        elif hunk is not None and line[:1] in (" ", "-", "+") and cur is not None:
            hunk["lines"].append(line)
        elif hunk is not None and line == "" and i < len(lines) - 1:
            hunk["lines"].append(" ")
        elif line.startswith("\\ No newline"):
            pass
        i += 1
    if not files:
        raise PatchError("no file headers (--- a/x, +++ b/x) found; send a unified diff")
    return files


def _strip_prefix(p: str) -> str:
    if p == "/dev/null":
        return p
    return p[2:] if p[:2] in ("a/", "b/") else p


def apply_hunks(original: str, hunks: list[dict], fuzz: int = 40) -> str:
    # Match patch context regardless of the file's line-ending style (CRLF files
    # written on Windows must still accept LF-normalized diff hunks), then
    # restore the original dominant style so files keep their endings.
    crlf = original.count("\r\n") > original.count("\n") - original.count("\r\n")
    if crlf:
        original = original.replace("\r\n", "\n")
    lines = original.split("\n")
    offset = 0
    for h in hunks:
        old = [l[1:] for l in h["lines"] if l[:1] in (" ", "-")]
        new = [l[1:] for l in h["lines"] if l[:1] in (" ", "+")]
        want = h["old_start"] - 1 + offset if h["old_start"] else 0
        pos = None
        for delta in range(0, fuzz + 1):
            for cand in (want + delta, want - delta):
                if 0 <= cand <= len(lines) - len(old) and lines[cand:cand + len(old)] == old:
                    pos = cand
                    break
            if pos is not None:
                break
        if pos is None:
            ctx = "\n".join(old[:6])
            raise PatchError(f"hunk at line {h['old_start']} does not match the file (context mismatch). "
                             f"Expected:\n{ctx}\nRe-read the file and regenerate the patch.")
        lines[pos:pos + len(old)] = new
        offset += len(new) - len(old)
    out = "\n".join(lines)
    if crlf:
        out = out.replace("\n", "\r\n")
    return out
