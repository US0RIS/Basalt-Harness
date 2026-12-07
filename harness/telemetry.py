"""Observability and reproducibility (SPEC 14).

* ProcessTelemetry   - per-inference-call attribution of harness-process RAM/CPU and GPU (nvidia-smi), every number
                       labelled `measured` or `estimated` (never silently guessed; absent sensors say so).
* build_manifest     - reproducibility manifest per task: versions, config hash (+ redacted snapshot), prompt version,
                       seeds, sampling, model ids, backend identity, tool-registry hash.
* enforce_retention  - configurable max age / max size for task records, content scrubbing and log rotation.
* StructuredLog      - JSON-lines structured log with levels, redacted, size-rotated.
"""
from __future__ import annotations

import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

from . import PROMPT_VERSION, __version__

TASK_TABLES = ("events", "tool_calls", "candidates", "verifications", "evidence", "artifacts", "runs", "checkpoints",
               "verifiers", "file_snapshots", "progress_log", "repro_manifests")
LIVE_STATES = ("running", "waiting_backend", "paused", "interrupted")


# --------------------------------------------------------------------------- per-call attribution
def _rss_mb() -> float | None:
    try:
        import psutil
        return round(psutil.Process().memory_info().rss / 2**20, 1)
    except ImportError:
        pass
    if os.name == "nt":
        try:
            import ctypes
            from ctypes import wintypes

            class PMC(ctypes.Structure):
                _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD), ("PeakWorkingSetSize", ctypes.c_size_t),
                            ("WorkingSetSize", ctypes.c_size_t), ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                            ("QuotaPagedPoolUsage", ctypes.c_size_t), ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                            ("QuotaNonPagedPoolUsage", ctypes.c_size_t), ("PagefileUsage", ctypes.c_size_t),
                            ("PeakPagefileUsage", ctypes.c_size_t)]
            pmc = PMC()
            pmc.cb = ctypes.sizeof(PMC)
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.GetCurrentProcess.restype = wintypes.HANDLE
            psapi = ctypes.WinDLL("psapi", use_last_error=True)
            psapi.GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.POINTER(PMC), wintypes.DWORD]
            if psapi.GetProcessMemoryInfo(k32.GetCurrentProcess(), ctypes.byref(pmc), pmc.cb):
                return round(pmc.WorkingSetSize / 2**20, 1)
        except Exception:
            return None
        return None
    try:
        with open("/proc/self/statm") as f:
            return round(int(f.read().split()[1]) * os.sysconf("SC_PAGE_SIZE") / 2**20, 1)
    except OSError:
        pass
    try:
        import resource
        r = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        return round(r / (2**20 if sys.platform == "darwin" else 2**10), 1)   # peak, not current
    except Exception:
        return None


class ProcessTelemetry:
    def __init__(self, gpu: bool = True):
        self.gpu = gpu and shutil.which("nvidia-smi") is not None
        self._lock = threading.Lock()
        self._active = 0

    def _nvsmi(self, args: list[str]) -> str | None:
        try:
            r = subprocess.run(["nvidia-smi", *args, "--format=csv,noheader,nounits"], capture_output=True, text=True, timeout=4)
            return r.stdout if r.returncode == 0 else None
        except (OSError, subprocess.SubprocessError):
            return None

    def _gpu_sample(self) -> dict | None:
        if not self.gpu:
            return None
        out = self._nvsmi(["--query-gpu=utilization.gpu,memory.used"])
        if not out:
            return None
        used, util = 0.0, []
        for line in out.strip().splitlines():
            try:
                u, m = [float(x) for x in line.split(",")]
            except ValueError:
                continue
            util.append(u)
            used += m
        proc = None
        apps = self._nvsmi(["--query-compute-apps=pid,used_memory"])
        for line in (apps or "").strip().splitlines():
            try:
                pid, mem = [x.strip() for x in line.split(",")]
                if int(pid) == os.getpid():
                    proc = (proc or 0.0) + float(mem)
            except ValueError:
                continue
        return {"util_pct": max(util) if util else None, "vram_used_mb": used, "process_vram_mb": proc}

    def begin(self) -> dict:
        with self._lock:
            self._active += 1
            overlap = self._active
        return {"t": time.perf_counter(), "cpu": time.process_time(), "rss": _rss_mb(), "gpu": self._gpu_sample(), "overlap": overlap,
                "max_overlap": overlap}

    def end(self, tok: dict) -> dict:
        wall = max(1e-6, time.perf_counter() - tok["t"])
        with self._lock:
            concurrent = max(tok["max_overlap"], self._active)
            self._active -= 1
        cpu = (time.process_time() - tok["cpu"]) / wall * 100.0
        rss = _rss_mb()
        shared = concurrent > 1
        res = {"ram_rss_mb": {"value": rss, "basis": "measured", "scope": "harness process (not the model server)"} if rss is not None
               else {"value": None, "basis": "unavailable"},
               "cpu_pct": {"value": round(cpu, 1), "basis": "estimated" if shared else "measured",
                           "scope": "harness process CPU time / wall time" + ("; other calls overlapped so attribution is an estimate" if shared else "")},
               "wall_s": round(wall, 4)}
        g1 = self._gpu_sample()
        g0 = tok["gpu"]
        if g1 is None:
            res["gpu"] = {"basis": "unavailable", "reason": "nvidia-smi not found or failed" if not self.gpu else "sample failed"}
        else:
            if g1.get("process_vram_mb") is not None:
                res["gpu"] = {"basis": "measured", "process_vram_mb": g1["process_vram_mb"], "util_pct": g1["util_pct"],
                              "scope": "nvidia-smi compute-apps entry for the harness pid"}
            else:
                res["gpu"] = {"basis": "estimated", "util_pct": g1["util_pct"], "system_vram_used_mb": g1["vram_used_mb"],
                              "vram_delta_mb": round(g1["vram_used_mb"] - g0["vram_used_mb"], 1) if g0 else None,
                              "scope": "system-wide totals; the engine runs in another process so per-call GPU use is an estimate"}
        return res


# --------------------------------------------------------------------------- reproducibility manifest
def _canon(obj) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), default=str).encode()


def build_manifest(h, task_id: str, state=None) -> dict:
    cfg = h.cfg
    cdict = h.redactor.deep(cfg.to_dict()) if hasattr(h.redactor, "deep") else cfg.to_dict()
    for k in ("workspace", "data_dir"):
        cdict.pop(k, None)
    roles = {}
    for name, r in h.roles.items():
        roles[name] = {"model": r.model or r.adapter.config.model, "backend": r.adapter.name, "think": r.think,
                       "seed": getattr(r.sampling, "seed", None), "temperature": getattr(r.sampling, "temperature", None),
                       "top_p": getattr(r.sampling, "top_p", None), "top_k": getattr(r.sampling, "top_k", None)}
    tools_blob = _canon({n: t.parameters for n, t in sorted(h.tools.items())})
    caps = h.caps.to_dict() if h.caps else None
    row = h.store.task(task_id)
    deps = {}
    for mod in ("psutil", "numpy", "PIL"):
        try:
            deps[mod] = getattr(__import__(mod), "__version__", "present")
        except ImportError:
            deps[mod] = None
    m = {
        "format": "basalt-repro-manifest-v1", "task_id": task_id, "created": time.time(),
        "harness_version": __version__, "prompt_version": PROMPT_VERSION, "python": sys.version.split()[0],
        "platform": platform.platform(), "dependencies": deps,
        "config_sha256": hashlib.sha256(_canon(cdict)).hexdigest(), "config": cdict,
        "model_id": cfg.model, "roles": roles, "seeds": {k: v["seed"] for k, v in roles.items()},
        "backend": {"name": h.adapter.name, "base_url": cfg.base_url,
                    "version": (caps or {}).get("version"), "capabilities": caps},
        "tool_registry_sha256": hashlib.sha256(tools_blob).hexdigest(), "tools": sorted(h.tools),
        "schema_version": h.store.schema_version(), "sandbox": h.sandbox.describe().get("label") if hasattr(h.sandbox, "describe") else None,
        "request_sha256": hashlib.sha256((row["request"] if row else "").encode()).hexdigest(),
        "mode": row["mode"] if row else None, "profile": row["profile"] if row else None,
        "determinism_note": "seeds are recorded when configured; sampling with seed=None is not reproducible. Replay of a trace "
                            "re-reads recorded tool results; it never re-executes tools.",
    }
    return m


def ensure_manifest(h, task_id: str, state=None) -> bool:
    st = h.store
    with st.lock:
        if st.db.execute("SELECT 1 FROM repro_manifests WHERE task_id=?", (task_id,)).fetchone():
            return False
    m = build_manifest(h, task_id, state)
    blob = json.dumps(m, sort_keys=True, default=str)
    with st.lock:
        st.db.execute("INSERT OR IGNORE INTO repro_manifests(task_id,manifest,sha,ts) VALUES(?,?,?,?)",
                      (task_id, blob, hashlib.sha256(blob.encode()).hexdigest(), time.time()))
    return True


def get_manifest(store, task_id: str) -> dict | None:
    with store.lock:
        r = store.db.execute("SELECT * FROM repro_manifests WHERE task_id=?", (task_id,)).fetchone()
    if not r:
        return None
    if hashlib.sha256(r["manifest"].encode()).hexdigest() != r["sha"]:
        raise ValueError("reproducibility manifest was modified after creation")
    return json.loads(r["manifest"])


# --------------------------------------------------------------------------- retention
def _dir_size(path: Path) -> int:
    total = 0
    for root, _d, files in os.walk(path):
        for f in files:
            try:
                total += (Path(root) / f).stat().st_size
            except OSError:
                pass
    return total


def _delete_task(store, data_dir: Path, tid: str) -> int:
    freed = 0
    with store.lock:
        for a in store.db.execute("SELECT path,kind FROM artifacts WHERE task_id=?", (tid,)).fetchall():
            p = Path(a["path"])
            try:
                if a["kind"] != "file" and data_dir in p.resolve().parents and p.exists():
                    freed += p.stat().st_size
                    p.unlink()
            except OSError:
                pass
        for t in TASK_TABLES:
            store.db.execute(f"DELETE FROM {t} WHERE task_id=?", (tid,))
        store.db.execute("DELETE FROM tasks WHERE id=?", (tid,))
    bk = data_dir / "backups" / tid
    if bk.exists():
        freed += _dir_size(bk)
        shutil.rmtree(bk, ignore_errors=True)
    return freed


def _task_bytes(store, tid: str) -> int:
    with store.lock:
        q = lambda sql: store.db.execute(sql, (tid,)).fetchone()[0] or 0   # noqa: E731
        return (q("SELECT SUM(LENGTH(output)+LENGTH(args)) FROM tool_calls WHERE task_id=?") + q("SELECT SUM(size) FROM artifacts WHERE task_id=? AND kind<>'file'")
                + q("SELECT SUM(LENGTH(state)) FROM checkpoints WHERE task_id=?") + q("SELECT SUM(LENGTH(data)) FROM events WHERE task_id=?")
                + q("SELECT SUM(size) FROM file_snapshots WHERE task_id=?"))


def _gc_blobs(store, data_dir: Path) -> int:
    root = data_dir / "snapshots" / "blobs"
    if not root.exists():
        return 0
    with store.lock:
        live = {r[0] for r in store.db.execute("SELECT DISTINCT blob FROM file_snapshots WHERE blob IS NOT NULL").fetchall()}
    n = 0
    for p in root.glob("*/*"):
        if p.name not in live and "." not in p.name:
            try:
                p.unlink()
                n += 1
            except OSError:
                pass
    return n


def enforce_retention(store, data_dir, policy: dict, *, now: float | None = None, dry_run: bool = False) -> dict:
    """policy: max_age_days (0=off) delete finished task records older than this; content_max_age_days (0=off) scrub tool
    output/args and event payloads of older finished tasks but keep metadata; max_total_mb (0=off) delete oldest finished
    tasks until the data dir fits; max_log_mb rotate events.jsonl. Tasks that may still be resumed are never deleted."""
    data_dir = Path(data_dir).resolve()
    now = now or time.time()
    res = {"deleted_tasks": [], "scrubbed_tasks": [], "log_rotated": False, "blobs_removed": 0, "freed_bytes": 0, "dry_run": dry_run}
    marks = ",".join("?" * len(LIVE_STATES))
    age = float(policy.get("max_age_days") or 0)
    if age > 0:
        cutoff = now - age * 86400
        with store.lock:
            old = [r["id"] for r in store.db.execute(
                f"SELECT id FROM tasks WHERE status NOT IN ({marks}) AND COALESCE(finished,created)<?", (*LIVE_STATES, cutoff)).fetchall()]
        for tid in old:
            if not dry_run:
                res["freed_bytes"] += _delete_task(store, data_dir, tid)
            res["deleted_tasks"].append(tid)
    cage = float(policy.get("content_max_age_days") or 0)
    if cage > 0:
        cutoff = now - cage * 86400
        with store.lock:
            olds = [r["id"] for r in store.db.execute(
                f"SELECT id FROM tasks WHERE status NOT IN ({marks}) AND COALESCE(finished,created)<? AND id NOT IN "
                "(SELECT task_id FROM events WHERE kind='content_scrubbed' AND task_id IS NOT NULL)", (*LIVE_STATES, cutoff)).fetchall()]
        for tid in olds:
            if tid in res["deleted_tasks"]:
                continue
            if not dry_run:
                with store.lock:
                    store.db.execute("UPDATE tool_calls SET output='[expired by retention]', args='{}' WHERE task_id=?", (tid,))
                    store.db.execute("UPDATE events SET data='{}' WHERE task_id=? AND kind IN ('tool_start','tool_end','output_batch','contract')",
                                     (tid,))
                    store.db.execute("UPDATE candidates SET content='[expired by retention]' WHERE task_id=?", (tid,))
                    store.db.execute("DELETE FROM checkpoints WHERE task_id=?", (tid,))
                store.event(None, tid, "content_scrubbed", {"policy_days": cage})
            res["scrubbed_tasks"].append(tid)
    cap = float(policy.get("max_total_mb") or 0) * 2**20
    if cap > 0:
        size = _dir_size(data_dir)
        if size > cap:
            with store.lock:
                cands = [r["id"] for r in store.db.execute(
                    f"SELECT id FROM tasks WHERE status NOT IN ({marks}) ORDER BY COALESCE(finished,created)", LIVE_STATES).fetchall()]
            for tid in cands:
                if size <= cap:
                    break
                if tid in res["deleted_tasks"]:
                    continue
                est = _task_bytes(store, tid)
                if not dry_run:
                    res["freed_bytes"] += _delete_task(store, data_dir, tid)
                size -= est
                res["deleted_tasks"].append(tid)
    if not dry_run and res["deleted_tasks"]:
        res["blobs_removed"] = _gc_blobs(store, data_dir)
        with store.lock:
            try:
                store.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                store.db.execute("VACUUM")
            except Exception:
                pass
    lg = float(policy.get("max_log_mb") or 0)
    if lg > 0 and not dry_run:
        res["log_rotated"] = store.rotate_event_log(int(lg * 2**20))
    if not dry_run and (res["deleted_tasks"] or res["scrubbed_tasks"] or res["log_rotated"]):
        store.audit("retention", "enforce", str(data_dir), "applied", {k: (len(v) if isinstance(v, list) else v) for k, v in res.items()})
    return res


# --------------------------------------------------------------------------- structured log
class StructuredLog:
    """JSON-lines application log: {ts, level, component, task, session, msg, ...}. Secrets are redacted before writing."""
    LEVELS = {"debug": 10, "info": 20, "warning": 30, "error": 40}

    def __init__(self, path: Path, redactor=None, level: str = "info", max_bytes: int = 32 * 2**20, keep: int = 3):
        self.path, self.red, self.min, self.max, self.keep = Path(path), redactor, self.LEVELS[level], max_bytes, keep
        self.lock = threading.Lock()
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def log(self, level: str, component: str, msg: str, *, task: str | None = None, session: str | None = None, **fields) -> None:
        if self.LEVELS.get(level, 20) < self.min:
            return
        rec = {"ts": round(time.time(), 3), "level": level, "component": component, "task": task, "session": session, "msg": msg, **fields}
        line = json.dumps(self.red.deep(rec) if hasattr(self.red, "deep") else rec, default=str)
        with self.lock:
            try:
                if self.path.exists() and self.path.stat().st_size > self.max:
                    for i in range(self.keep, 0, -1):
                        src = self.path if i == 1 else self.path.with_name(f"{self.path.name}.{i - 1}")
                        if src.exists():
                            os.replace(src, self.path.with_name(f"{self.path.name}.{i}"))
                with open(self.path, "a", encoding="utf-8") as f:
                    f.write(line + "\n")
            except OSError:
                pass


ERROR_KINDS = ("task_interrupted", "tool_denied", "checkpoint_corrupt", "snapshot_failed", "durable_hook_error",
               "backend_wait_gave_up", "store_recovered", "tool_calls_ambiguous", "progress_stagnation", "context_dropped")


def attach_structured_log(store, log: StructuredLog) -> None:
    """Mirror every store event into the structured log with a derived level (recovery actions are warnings)."""
    def listener(rec):
        k = rec["kind"]
        level = "error" if k in ("task_interrupted", "backend_wait_gave_up", "store_recovered") else \
            "warning" if (k in ERROR_KINDS or k.startswith(("backend_", "rollback", "artifact_recovery", "recovery"))) else "info"
        log.log(level, "events", k, task=rec.get("task"), session=rec.get("session"), event_id=rec["id"], data=rec.get("data"))
    store.listeners.append(listener)
