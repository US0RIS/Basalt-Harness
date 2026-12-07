"""Isolated agent workspaces with conflict detection and controlled 3-way integration.

Isolated agents get either a git worktree (branch ``agent/<id>``) when the base directory is
inside a git repository with commits, or a snapshot copy. In both cases an immutable baseline
(manifest of sha256 + content-addressed blobs) is stored under ``data_dir/agent-ws/<id>`` so that
changes and 3-way merges do not depend on git state. The user's branch/index are never modified.
"""
from __future__ import annotations

import difflib
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

DEFAULT_IGNORE = (".git", "node_modules", "__pycache__", ".venv", "venv", ".mypy_cache",
                  ".pytest_cache", ".tox", ".idea")
_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


class WorkspaceError(Exception):
    pass


@dataclass
class WorkspaceHandle:
    agent_id: str
    path: Path
    mode: str
    base_snapshot_id: str
    kind: str = "shared"          # shared | git | copy
    parent_agent_id: str | None = None


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _is_link(p) -> bool:
    try:
        st = os.lstat(p)
    except OSError:
        return False
    return stat.S_ISLNK(st.st_mode) or bool(getattr(st, "st_file_attributes", 0) & 0x400)


def _replace(src, dst, tries: int = 20):
    for i in range(tries):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if i == tries - 1:
                raise
            time.sleep(0.05 * (i + 1))


def _rmtree(path):
    def onerr(func, p, exc):
        try:
            os.chmod(p, stat.S_IWRITE)
            func(p)
        except OSError:
            pass
    for _ in range(5):
        if not os.path.lexists(path):
            return
        shutil.rmtree(path, onerror=onerr)
        if not os.path.lexists(path):
            return
        time.sleep(0.1)


def resolve_in(root, rel: str) -> Path:
    """Resolve a relative '/'-separated path under root; reject escapes and links."""
    root = Path(root)
    if not isinstance(rel, str) or not rel or "\x00" in rel or rel.startswith(("/", "\\")):
        raise WorkspaceError(f"invalid path: {rel!r}")
    parts = rel.replace("\\", "/").split("/")
    if any(x in ("", ".", "..") or (os.name == "nt" and ":" in x) for x in parts):
        raise WorkspaceError(f"path escapes workspace: {rel!r}")
    p = root
    for x in parts:
        p = p / x
        if os.path.lexists(p) and _is_link(p):
            raise WorkspaceError(f"symlink/junction in path: {rel!r}")
    try:
        real_root = root.resolve(strict=True)
        p.parent.resolve(strict=False).relative_to(real_root)
    except (ValueError, OSError):
        raise WorkspaceError(f"path escapes workspace: {rel!r}") from None
    return p


# ---------------------------------------------------------------- 3-way merge
def _render(b, s, e, hs):
    res, pos = [], s
    for h1, h2, new in sorted(hs, key=lambda h: (h[0], h[1])):
        res.extend(b[pos:h1])
        res.extend(new)
        pos = h2
    res.extend(b[pos:e])
    return res


def _merge_python(base: bytes, ours: bytes, theirs: bytes):
    """Line-based diff3. Returns (merged_bytes, conflict: bool). Touching hunks conflict."""
    b = base.splitlines(True)
    o = ours.splitlines(True)
    t = theirs.splitlines(True)

    def hunks(x):
        sm = difflib.SequenceMatcher(None, b, x, autojunk=False)
        return [(i1, i2, x[j1:j2]) for tag, i1, i2, j1, j2 in sm.get_opcodes() if tag != "equal"]
    allh = sorted([(h, 0) for h in hunks(o)] + [(h, 1) for h in hunks(t)], key=lambda z: (z[0][0], z[0][1]))
    out, pos, i = [], 0, 0
    while i < len(allh):
        s, e = allh[i][0][0], allh[i][0][1]
        grp = [allh[i]]
        i += 1
        while i < len(allh) and allh[i][0][0] <= e:
            e = max(e, allh[i][0][1])
            grp.append(allh[i])
            i += 1
        out.extend(b[pos:s])
        if len({sd for _, sd in grp}) == 1:
            out.extend(_render(b, s, e, [h for h, _ in grp]))
        else:
            ro = _render(b, s, e, [h for h, sd in grp if sd == 0])
            rt = _render(b, s, e, [h for h, sd in grp if sd == 1])
            if ro != rt:
                return b"", True
            out.extend(ro)
        pos = e
    out.extend(b[pos:])
    return b"".join(out), False


class AgentWorkspaces:
    def __init__(self, base_dir, data_dir, *, ignore=DEFAULT_IGNORE, max_files: int = 20000,
                 max_bytes: int = 512 * 1024 * 1024, max_file_bytes: int = 32 * 1024 * 1024,
                 use_git: bool = True):
        self.base_dir = Path(base_dir).resolve()
        self.data_dir = Path(data_dir).resolve()
        self.ignore = frozenset(ignore)
        self.max_files, self.max_bytes, self.max_file_bytes = max_files, max_bytes, max_file_bytes
        self.root = self.data_dir / "agent-ws"
        self.root.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._git = shutil.which("git") if use_git else None

    # ------------------------------------------------------------ helpers
    def _git_run(self, args, cwd, check=False):
        try:
            r = subprocess.run([self._git, *args], cwd=str(cwd), capture_output=True, timeout=120)
        except (OSError, subprocess.SubprocessError) as e:
            if check:
                raise WorkspaceError(f"git failed: {e}") from None
            return None
        if check and r.returncode != 0:
            raise WorkspaceError("git %s failed: %s" % (args[0], r.stderr.decode("utf-8", "replace").strip()))
        return r

    def _is_git_repo(self, path) -> bool:
        if not self._git:
            return False
        r = self._git_run(["rev-parse", "--show-toplevel"], path)
        if not r or r.returncode != 0:
            return False
        r = self._git_run(["rev-parse", "--verify", "-q", "HEAD"], path)
        return bool(r and r.returncode == 0)

    def _skip_rel(self, root: Path):
        try:
            return {self.data_dir.relative_to(root.resolve()).as_posix()}
        except ValueError:
            return set()

    def _scan(self, root, *, cap: bool = False) -> dict:
        """Return {rel: sha}. Links are never followed; ignored dirs skipped."""
        root = Path(root)
        skip_rel = self._skip_rel(root)
        out, nbytes = {}, 0
        stack = [(root, "")]
        while stack:
            d, prefix = stack.pop()
            try:
                entries = list(os.scandir(d))
            except OSError:
                continue
            for en in entries:
                rel = prefix + en.name
                try:
                    st = en.stat(follow_symlinks=False)
                except OSError:
                    continue
                if stat.S_ISLNK(st.st_mode) or (getattr(st, "st_file_attributes", 0) & 0x400):
                    continue
                if en.name in self.ignore:  # also covers the `.git` file of a worktree
                    continue
                if stat.S_ISDIR(st.st_mode):
                    if rel in skip_rel:
                        continue
                    stack.append((Path(en.path), rel + "/"))
                elif stat.S_ISREG(st.st_mode):
                    if cap:
                        nbytes += st.st_size
                        if st.st_size > self.max_file_bytes:
                            raise WorkspaceError(f"file too large for agent workspace: {rel} ({st.st_size} bytes)")
                        if len(out) + 1 > self.max_files:
                            raise WorkspaceError(f"workspace exceeds file-count cap ({self.max_files})")
                        if nbytes > self.max_bytes:
                            raise WorkspaceError(f"workspace exceeds size cap ({self.max_bytes} bytes)")
                    out[rel] = _sha(self._read(Path(en.path)))
        return out

    @staticmethod
    def _read(p) -> bytes:
        with open(p, "rb") as f:
            return f.read()

    def _dir(self, agent_id):
        return self.root / agent_id

    def _meta(self, agent_id) -> dict:
        if not isinstance(agent_id, str) or not _ID_RE.match(agent_id):
            raise WorkspaceError(f"invalid agent id: {agent_id!r}")
        try:
            return json.loads((self._dir(agent_id) / "meta.json").read_text("utf-8"))
        except (OSError, ValueError):
            raise WorkspaceError(f"unknown agent workspace: {agent_id}") from None

    def _blob(self, agent_id, sha) -> bytes:
        return self._read(self._dir(agent_id) / "blobs" / sha)

    @staticmethod
    def _handle(m) -> WorkspaceHandle:
        return WorkspaceHandle(m["agent_id"], Path(m["path"]), m["mode"], m["base_snapshot_id"],
                               m["kind"], m.get("parent_agent_id"))

    def get(self, agent_id) -> WorkspaceHandle:
        return self._handle(self._meta(agent_id))

    def list(self) -> list:
        out = []
        for d in sorted(self.root.iterdir()):
            try:
                m = json.loads((d / "meta.json").read_text("utf-8"))
                out.append({k: m.get(k) for k in ("agent_id", "path", "mode", "kind", "base_snapshot_id", "parent_agent_id")})
            except (OSError, ValueError):
                continue
        return out

    # ------------------------------------------------------------ create
    def create(self, agent_id, mode="isolated", parent_agent_id=None) -> WorkspaceHandle:
        if not isinstance(agent_id, str) or not _ID_RE.match(agent_id):
            raise WorkspaceError(f"invalid agent id: {agent_id!r}")
        if mode not in ("isolated", "shared"):
            raise WorkspaceError(f"invalid workspace mode: {mode!r}")
        with self._lock:
            d = self._dir(agent_id)
            if (d / "meta.json").exists():
                raise WorkspaceError(f"workspace already exists for agent {agent_id}")
            parent = self._meta(parent_agent_id) if parent_agent_id else None
            src = Path(parent["path"]) if parent else self.base_dir
            if mode == "shared":
                d.mkdir(parents=True, exist_ok=True)
                m = dict(agent_id=agent_id, path=str(src), mode="shared", base_snapshot_id="shared",
                         kind="shared", parent_agent_id=parent_agent_id, target=str(src))
                self._write_meta(d, m)
                return self._handle(m)
            try:
                return self._create_isolated(agent_id, src, parent_agent_id, d)
            except BaseException:
                try:
                    mf = d / "meta.json"
                    self._remove(agent_id, d, json.loads(mf.read_text("utf-8")) if mf.exists() else {})
                except Exception:
                    _rmtree(d)
                raise

    @staticmethod
    def _write_meta(d, m):
        (d / "meta.json").write_text(json.dumps(m, indent=1), "utf-8")

    def _create_isolated(self, agent_id, src, parent_agent_id, d):
        snap = self._scan(src, cap=True)
        d.mkdir(parents=True, exist_ok=True)
        blobs = d / "blobs"
        blobs.mkdir(exist_ok=True)
        for rel, sha in snap.items():
            bp = blobs / sha
            if not bp.exists():
                shutil.copyfile(resolve_in(src, rel), bp)
        snap_id = _sha(json.dumps(sorted(snap.items())).encode())[:16]
        (d / "baseline.json").write_text(json.dumps(snap), "utf-8")
        if self._is_git_repo(src):
            wt = self.data_dir / "worktrees" / agent_id
            wt.parent.mkdir(parents=True, exist_ok=True)
            m = dict(agent_id=agent_id, path=str(wt), mode="isolated", kind="git", base_snapshot_id=snap_id,
                     parent_agent_id=parent_agent_id, target=str(src), repo=str(src), branch=f"agent/{agent_id}")
            self._write_meta(d, m)  # first, so a failure below can be cleaned up
            self._git_run(["worktree", "add", "-b", f"agent/{agent_id}", str(wt), "HEAD"], src, check=True)
            work = wt.resolve()
            m["path"] = str(work)
            # bring the worktree to the exact snapshot state (uncommitted/untracked included)
            have = self._scan(work)
            for rel in set(have) - set(snap):
                os.remove(resolve_in(work, rel))
            for rel, sha in snap.items():
                if have.get(rel) != sha:
                    dst = resolve_in(work, rel)
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(blobs / sha, dst)
        else:
            work = d / "work"
            work.mkdir(exist_ok=True)
            for rel, sha in snap.items():
                dst = resolve_in(work, rel)
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(blobs / sha, dst)
            m = dict(agent_id=agent_id, path=str(work), mode="isolated", kind="copy", base_snapshot_id=snap_id,
                     parent_agent_id=parent_agent_id, target=str(src))
        self._write_meta(d, m)
        return self._handle(m)

    # ------------------------------------------------------------ diff
    def _baseline(self, agent_id) -> dict:
        return json.loads((self._dir(agent_id) / "baseline.json").read_text("utf-8"))

    def changes(self, agent_id) -> list:
        m = self._meta(agent_id)
        if m["mode"] == "shared":
            return []
        base = self._baseline(agent_id)
        cur = self._scan(m["path"])
        out = []
        for rel in sorted(set(base) | set(cur)):
            b, c = base.get(rel), cur.get(rel)
            if b != c:
                out.append({"path": rel, "status": "added" if b is None else "deleted" if c is None else "modified",
                            "sha256": c})
        return out

    def _target_root(self, m, target_agent_id=None) -> Path:
        if target_agent_id:
            return Path(self._meta(target_agent_id)["path"])
        if m.get("parent_agent_id"):
            return Path(self._meta(m["parent_agent_id"])["path"])
        return self.base_dir

    def _sha_at(self, root, rel):
        try:
            p = resolve_in(root, rel)
        except WorkspaceError:
            return "unsafe"
        return _sha(self._read(p)) if p.is_file() else None

    def conflicts(self, agent_ids, target_agent_id=None) -> dict:
        per = {a: {c["path"]: c["sha256"] for c in self.changes(a)} for a in agent_ids}
        paths = {}
        for a, ch in per.items():
            for p, s in ch.items():
                paths.setdefault(p, {})[a] = s
        overlap = [{"path": p, "agents": sorted(w), "shas": w} for p, w in sorted(paths.items())
                   if len(w) > 1 and len(set(w.values())) > 1]
        target_changed = []
        for a, ch in per.items():
            m = self._meta(a)
            if m["mode"] == "shared":
                continue
            base = self._baseline(a)
            root = self._target_root(m, target_agent_id)
            for p in sorted(ch):
                cur = self._sha_at(root, p)
                if cur != base.get(p):
                    target_changed.append({"agent_id": a, "path": p, "baseline_sha": base.get(p), "target_sha": cur})
        return {"overlap": overlap, "target_changed": target_changed}

    # ------------------------------------------------------------ merge
    def _merge3(self, base: bytes, ours: bytes, theirs: bytes):
        """Returns (merged, conflict)."""
        if b"\x00" in base + ours + theirs:
            return b"", True
        if self._git:
            tmp = tempfile.mkdtemp(prefix="merge-", dir=str(self.root))
            try:
                fs = []
                for n, data in (("ours", ours), ("base", base), ("theirs", theirs)):
                    p = os.path.join(tmp, n)
                    with open(p, "wb") as f:
                        f.write(data)
                    fs.append(p)
                r = subprocess.run([self._git, "merge-file", "-p", *fs], capture_output=True, timeout=60)
                if 0 <= r.returncode < 127:
                    return (r.stdout, False) if r.returncode == 0 else (b"", True)
            except (OSError, subprocess.SubprocessError):
                pass
            finally:
                _rmtree(tmp)
        return _merge_python(base, ours, theirs)

    @staticmethod
    def _atomic_write(path: Path, data: bytes):
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.parent / f".{path.name}.{uuid.uuid4().hex[:8]}.tmp"
        try:
            with open(tmp, "wb") as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            _replace(tmp, path)
        finally:
            if os.path.lexists(tmp):
                try:
                    os.remove(tmp)
                except OSError:
                    pass

    def integrate(self, agent_id, target_agent_id=None) -> dict:
        """3-way merge the agent's changes into its parent workspace (or base_dir / given target)."""
        with self._lock:
            m = self._meta(agent_id)
            res = {"ok": True, "source_agent": agent_id, "applied": [], "conflicts": [], "merged": []}
            if m["mode"] == "shared":
                return res
            root = self._target_root(m, target_agent_id)
            if not root.is_dir():
                raise WorkspaceError("integration target does not exist")
            base = self._baseline(agent_id)
            work = Path(m["path"])

            def conflict(rel, reason, o, t):
                res["conflicts"].append({"path": rel, "reason": reason, "ours_sha": o, "theirs_sha": t})

            for ch in self.changes(agent_id):
                rel, st, t_sha, b_sha = ch["path"], ch["status"], ch["sha256"], base.get(ch["path"])
                try:
                    tp = resolve_in(root, rel)
                except WorkspaceError as e:
                    conflict(rel, f"unsafe path: {e}", None, t_sha)
                    continue
                if os.path.lexists(tp) and not tp.is_file():
                    conflict(rel, "target is not a regular file", None, t_sha)
                    continue
                o_sha = _sha(self._read(tp)) if os.path.lexists(tp) else None
                if o_sha == t_sha:
                    continue  # target already identical
                if o_sha == b_sha:
                    action = st
                    new = None if st == "deleted" else self._read(resolve_in(work, rel))
                else:
                    if st == "deleted" or o_sha is None:
                        conflict(rel, "deleted in target, modified in source" if o_sha is None
                                 else "modified in target, deleted in source", o_sha, t_sha)
                        continue
                    merged, bad = self._merge3(self._blob(agent_id, b_sha) if b_sha else b"",
                                               self._read(tp), self._read(resolve_in(work, rel)))
                    if bad:
                        conflict(rel, "both modified" if b_sha else "both added with different content", o_sha, t_sha)
                        continue
                    new, action = merged, "merged"
                try:
                    if new is None:
                        os.remove(tp)
                    else:
                        self._atomic_write(tp, new)
                except OSError as e:
                    conflict(rel, f"write failed: {e}", o_sha, t_sha)
                    continue
                res["applied"].append({"path": rel, "action": action, "before_sha": o_sha,
                                       "after_sha": None if new is None else _sha(new), "source_agent": agent_id})
                if action == "merged":
                    res["merged"].append(rel)
            res["ok"] = not res["conflicts"]
            try:
                with open(self._dir(agent_id) / "provenance.jsonl", "a", encoding="utf-8") as f:
                    f.write(json.dumps({"ts": time.time(), "target": str(root), "applied": res["applied"],
                                        "conflicts": [c["path"] for c in res["conflicts"]]}) + "\n")
            except OSError:
                pass
            return res

    # ------------------------------------------------------------ discard
    def _remove(self, agent_id, d, m):
        if m.get("kind") == "git" and self._git:
            repo = m.get("repo", "")
            cwd = repo if os.path.isdir(repo) else self.base_dir
            self._git_run(["worktree", "remove", "--force", m["path"]], cwd)
            _rmtree(m["path"])
            self._git_run(["worktree", "prune"], cwd)
            self._git_run(["branch", "-D", m.get("branch", f"agent/{agent_id}")], cwd)
        _rmtree(d)

    def discard(self, agent_id) -> bool:
        with self._lock:
            self._remove(agent_id, self._dir(agent_id), self._meta(agent_id))
            return True
