"""Durable execution services for the orchestrator (SPEC 9).

* build_snapshot  - the full 9.1 durable record embedded in every checkpoint (`state["durable"]`).
* Durable.wait_backend - model-server crash/unavailability or temporary resource exhaustion: the task enters
  `waiting_backend`, polls backend health with exponential backoff and continues automatically; it never fails for that.
* Durable.safe_point - user pause parks the task at the next checkpoint (state fully persisted) until resumed.
* FailureGuard - the same deterministic error fingerprint twice stops retrying; repeated invalid model output is bounded.
* Workspace file snapshots before side-effecting tool calls and rollback(task, to_checkpoint).
* on_checkpoint - evidence-backed progress, stagnation detection and escalation.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
import uuid
from pathlib import Path

from . import progress as prog_mod

DEFAULTS = {
    "backend_wait": {"enabled": True, "initial_s": 2.0, "max_s": 60.0, "factor": 2.0, "max_total_s": 3600.0,
                     "resource_retries": 5, "resource_initial_s": 2.0, "interactive": False},
    "snapshots": {"enabled": True, "max_tree_files": 2000, "max_tree_bytes": 64 * 2**20, "max_file_bytes": 16 * 2**20},
    "progress": {"stagnation_checkpoints": 8, "stop_after_checkpoints": 24},
    "failures": {"deterministic_repeat": 2, "blocked_stop": 3, "malformed_stop": 5},
    "checkpoint_every_s": 0,
}
SNAPSHOT_FIELDS = ("objective", "requirements", "plan", "completed_work", "pending_work", "failed_approaches",
                   "verification_results", "artifacts", "conversation_state", "tool_history", "resource_usage",
                   "dependencies", "blockers")
WAIT_KINDS = ("connection", "timeout", "model_missing")
RESOURCE_KINDS = ("oom",)
RESUMABLE_TASK_STATES = ("interrupted", "running", "waiting_backend", "paused", "cancelled", "error")
SIDE_EFFECT_PATH_TOOLS = ("fs_write", "rollback_file")
TRANSIENT_RE = re.compile(r"timed?[ -]?out|temporar|connection (?:reset|refused|aborted)|try again|rate.?limit|\b50[234]\b|"
                          r"busy|unavailable|ECONN|resource exhaust|out of memory|broken pipe", re.I)


def cfg_for(cfg, key: str) -> dict:
    d = json.loads(json.dumps(DEFAULTS[key])) if isinstance(DEFAULTS[key], dict) else DEFAULTS[key]
    user = (getattr(cfg, "durability", None) or {}).get(key)
    if isinstance(d, dict) and isinstance(user, dict):
        d.update(user)
        return d
    return user if user is not None else d


def _sha(x) -> str:
    return hashlib.sha256((x if isinstance(x, bytes) else str(x).encode("utf-8", "replace"))).hexdigest()


# --------------------------------------------------------------------------- 9.1 snapshot
def build_snapshot(h, state, budget=None) -> dict:
    """Every durable-state field of SPEC 9.1, derived from authoritative rows + TaskState (no model summaries)."""
    st = h.store
    tid = state.task_id
    c = state.contract or {}
    row = st.task(tid)
    job_id = row["job_id"] if row else None
    calls = st.task_tool_calls(tid)
    with st.lock:
        ver = st.db.execute("SELECT candidate_version,check_id,method,status,detail,ts FROM verifications WHERE task_id=? "
                            "ORDER BY id DESC LIMIT 100", (tid,)).fetchall()
        runs = st.db.execute("SELECT COUNT(*) n, COALESCE(SUM(prompt_tokens),0) p, COALESCE(SUM(completion_tokens),0) c, "
                             "COALESCE(SUM(total_s),0) t FROM runs WHERE task_id=?", (tid,)).fetchone()
        nodes = ([dict(r) for r in st.db.execute("SELECT node_id,title,deps,status,task_id FROM dag_nodes WHERE job_id=?",
                                                 (job_id,)).fetchall()] if job_id else [])
    arts = st.task_artifacts(tid)
    prog = prog_mod.compute(st, state, job_id)
    ok_calls = [x for x in calls if x["status"] == "ok"]
    failed_calls = [x for x in calls if x["status"] in ("error", "denied")]
    ledger = state.ledger or {}
    ldata = (ledger.get("data") or {})
    blockers = []
    if row and row["status"] == "waiting_backend":
        blockers.append({"kind": "backend_unavailable", "since": time.time()})
    for x in calls:
        if x["status"] in ("started", "ambiguous"):
            blockers.append({"kind": "ambiguous_tool_call", "call": x["id"], "tool": x["tool"]})
    for q in (c.get("blocking_questions") or []):
        blockers.append({"kind": "open_question", "text": str(q)[:300]})
    for fp, e in (state.error_fingerprints or {}).items():
        if isinstance(e, dict) and e.get("count", 0) >= 2:
            blockers.append({"kind": "deterministic_failure", "tool": e.get("tool"), "error": str(e.get("error"))[:200]})
    resource = {"generations": runs["n"], "prompt_tokens": runs["p"], "completion_tokens": runs["c"], "inference_s": round(runs["t"], 3),
                "tool_calls": len(calls)}
    if budget is not None:
        resource["budget"] = budget.to_dict() if hasattr(budget, "to_dict") else {}
    return {
        "objective": {"text": state.request, "sha256": _sha(state.request), "ledger_objective": ledger.get("objective")},
        "requirements": {"explicit": c.get("requirements") or {}, "hard_constraints": c.get("hard_constraints") or [],
                         "operator_acceptance_count": len(state.operator_acceptance or [])},   # criteria stay hidden from every model-visible view
        "plan": {"phase": state.phase, "mode": state.mode, "verification_plan": {"frozen_id": (state.plan or {}).get("_id"), "checks": len((state.plan or {}).get("checks") or [])}, "strategies": state.strategies_used,
                 "active_tools": state.active_tools, "contract_version": state.contract_version},
        "completed_work": {"tool_calls": [{"call": x["id"], "tool": x["tool"], "idem_key": x["idem_key"]} for x in ok_calls[-200:]],
                           "requirements_met": [u["id"] for u in prog["units"] if u["done"]],
                           "candidates": [{"version": k.get("version"), "status": k.get("status")} for k in state.candidates]},
        "pending_work": {"units": prog["pending"],
                         "nodes": [n["node_id"] for n in nodes if n["status"] in ("pending", "running")]},
        "failed_approaches": {"rejected": ldata.get("rejected") or [], "verification_failures": ldata.get("verification_failures") or [],
                              "failed_tool_calls": [{"call": x["id"], "tool": x["tool"], "status": x["status"]} for x in failed_calls[-50:]],
                              "deterministic_failures": list((state.error_fingerprints or {}).values())[-20:],
                              "strategies_used": state.strategies_used, "notes": [str(n)[:300] for n in state.notes[-20:]]},
        "verification_results": [{"candidate": r["candidate_version"], "check": r["check_id"], "method": r["method"],
                                  "status": r["status"], "detail": (r["detail"] or "")[:200]} for r in ver],
        "artifacts": [{"id": a["id"], "path": a["path"], "sha": a["sha"], "size": a["size"], "kind": a["kind"]} for a in arts[-200:]],
        "conversation_state": {"session_id": state.session_id, "history_messages": len(state.history or []),
                               "loop_items": len(state.loop or []), "variables": state.variables,
                               "session_facts": [{"key": f["key"], "value": f["value"][:300]} for f in st.session_facts(state.session_id)][:50]},
        "tool_history": [{"call": x["id"], "tool": x["tool"], "status": x["status"], "action_class": x["action_class"],
                          "decision": x["decision"], "exit_code": x["exit_code"], "idem_key": x["idem_key"],
                          "started": x["started"], "ended": x["ended"], "output_sha": _sha(x["output"] or "")} for x in calls[-200:]],
        "resource_usage": resource,
        "dependencies": {"job": job_id, "nodes": [{"node": n["node_id"], "deps": json.loads(n["deps"] or "[]"), "status": n["status"]}
                                                  for n in nodes]},
        "blockers": blockers,
        "progress": {k: prog[k] for k in ("fraction", "units_done", "units_total", "evidence", "requirements")},
        "ts": time.time(),
    }


# --------------------------------------------------------------------------- deterministic failure guard
def _norm_error(text: str) -> str:
    t = re.sub(r"0x[0-9a-fA-F]+|\b\d{4,}\b|[0-9a-f]{12,}", "#", text or "")
    t = re.sub(r"\s+", " ", t).strip()
    return t[:240]


class FailureGuard:
    """Same call + same normalised error twice => deterministic: stop retrying. Transient errors are never fingerprinted."""

    def __init__(self, cfg):
        self.c = cfg_for(cfg, "failures")

    @staticmethod
    def call_key(tool: str, args: dict) -> str:
        return _sha(f"{tool}|{json.dumps(args or {}, sort_keys=True, default=str)}")[:16]

    def before(self, state, tool: str, args: dict):
        """Returns (blocked_message | None, stop_reason | None)."""
        key = self.call_key(tool, args)
        for fp, e in state.error_fingerprints.items():
            if e.get("call") == key and e.get("count", 0) >= self.c["deterministic_repeat"]:
                e["blocked"] = e.get("blocked", 0) + 1
                msg = (f"[harness] this exact {tool} call already failed {e['count']} times with the same error "
                       f"({e.get('error')!r}). The failure is deterministic; it was NOT re-run. Change the approach "
                       "(different arguments, a different tool, or a different strategy) or report the blocker.")
                stop = None
                total = sum(x.get("blocked", 0) for x in state.error_fingerprints.values())
                if total >= self.c["blocked_stop"]:
                    stop = f"stopped: repeated deterministic failures ({tool}: {e.get('error')!r}) were retried {total} times after being blocked"
                return msg, stop
        return None, None

    def after(self, state, tool: str, args: dict, status: str, text: str) -> str | None:
        key = self.call_key(tool, args)
        if status == "ok":
            for fp in [f for f, e in state.error_fingerprints.items() if e.get("call") == key]:
                state.error_fingerprints.pop(fp, None)
            state.error_fingerprints.pop("__malformed__", None)
            return None
        if status != "error" or TRANSIENT_RE.search(text or ""):
            return None
        err = _norm_error(text)
        fp = _sha(f"{tool}|{key}|{err}")[:16]
        e = state.error_fingerprints.setdefault(fp, {"call": key, "tool": tool, "error": err, "count": 0, "blocked": 0})
        e["count"] += 1
        if e["count"] >= self.c["deterministic_repeat"]:
            return (f"[harness] the same error has now occurred {e['count']} times for this exact call; it is deterministic "
                    "and will not be retried. Use a different approach.")
        return None

    def malformed(self, state, raw: str) -> str | None:
        """Bounded re-ask for invalid tool-call output. Returns a stop reason once the bound is hit."""
        e = state.error_fingerprints.setdefault("__malformed__", {"call": "-", "tool": "(model output)", "error": "invalid tool call",
                                                                   "count": 0, "blocked": 0})
        e["count"] += 1
        if e["count"] >= self.c["malformed_stop"]:
            return f"stopped: the model produced invalid tool calls {e['count']} times in a row"
        return None


# --------------------------------------------------------------------------- the service object
class Durable:
    def __init__(self, harness):
        self.h = harness
        self.cfg = harness.cfg
        self.guard = FailureGuard(harness.cfg)
        self._pause: dict[str, threading.Event] = {}
        self.parked: set[str] = set()
        self.enrolled: set[str] = set()
        self._lock = threading.Lock()
        self._sleep_hook = None          # tests may replace the wait primitive

    # ------------------------------------------------------------ enrolment
    def enroll(self, task_id: str) -> None:
        self.enrolled.add(task_id)

    def _durable_task(self, task_id: str | None) -> bool:
        if not task_id:
            return False
        if task_id in self.enrolled or cfg_for(self.cfg, "backend_wait").get("interactive"):
            return True
        row = self.h.store.task(task_id)
        return bool(row and row["job_id"])

    # ------------------------------------------------------------ backend / resource waiting
    def wait_backend(self, task_id, err, role: str, emit, cancel: threading.Event, state: dict) -> bool:
        """Called by Harness._generate on a BackendError. True => retry the generation; raises the error when it must fail."""
        c = cfg_for(self.cfg, "backend_wait")
        if not c.get("enabled") or not self._durable_task(task_id):
            return False
        kind = err.kind
        if kind in WAIT_KINDS:
            mode = "backend"
        elif kind in RESOURCE_KINDS:
            mode = "resource"
            state["resource_tries"] = state.get("resource_tries", 0) + 1
            if state["resource_tries"] > int(c["resource_retries"]):
                return False
        else:
            return False
        st = self.h.store
        t0 = state.setdefault("t0", time.monotonic())
        delay = float(c["resource_initial_s"] if mode == "resource" else c["initial_s"])
        first = not state.get("announced")
        if first:
            state["announced"] = True
            self._set_waiting(task_id, True)
            st.event(None, task_id, "backend_waiting", {"kind": kind, "mode": mode, "error": err.message[:300]})
            emit("warning", {"text": f"backend {kind}: task paused in waiting_backend; polling with backoff"})
        attempt = 0
        adapter = self.h.roles[role].adapter if role in self.h.roles else self.h.adapter
        while True:
            attempt += 1
            if cancel.is_set():
                self._set_waiting(task_id, False)
                from .adapters import BackendError
                raise BackendError("cancelled", "cancelled while waiting for the backend") from err
            waited = time.monotonic() - t0
            if waited > float(c["max_total_s"]):
                self._set_waiting(task_id, False)
                st.event(None, task_id, "backend_wait_gave_up", {"waited_s": round(waited, 1), "kind": kind})
                return False
            st.event(None, task_id, "backend_poll", {"attempt": attempt, "delay_s": round(delay, 2), "kind": kind,
                                                      "waited_s": round(waited, 1)})
            if (self._sleep_hook or cancel.wait)(delay):
                continue
            if mode == "resource":
                break          # resource exhaustion: the backoff itself is the remedy; retry the generation
            if self._healthy(adapter):
                break
            delay = min(float(c["max_s"]), delay * float(c["factor"]))
        self._set_waiting(task_id, False)
        st.event(None, task_id, "backend_restored", {"waited_s": round(time.monotonic() - t0, 2), "polls": attempt, "mode": mode})
        emit("warning", {"text": f"backend available again after {time.monotonic() - t0:.1f}s; resuming"})
        state["t0"] = time.monotonic()
        state["announced"] = False
        return True

    @staticmethod
    def _healthy(adapter) -> bool:
        try:
            caps = adapter.probe()
            return bool(caps.reachable and caps.model_present)
        except Exception:
            return False

    def _set_waiting(self, task_id: str, waiting: bool) -> None:
        st = self.h.store
        row = st.task(task_id)
        if not row:
            return
        if waiting and row["status"] == "running":
            st.set_task_status(task_id, "waiting_backend")
        elif not waiting and row["status"] == "waiting_backend":
            st.set_task_status(task_id, "running")
        if row["job_id"]:
            with st.lock:
                if waiting:
                    st.db.execute("UPDATE jobs SET status='waiting_backend' WHERE id=? AND status='running'", (row["job_id"],))
                else:
                    st.db.execute("UPDATE jobs SET status='running' WHERE id=? AND status='waiting_backend'", (row["job_id"],))

    # ------------------------------------------------------------ pause / safe point
    def request_pause(self, task_id: str) -> None:
        with self._lock:
            ev = self._pause.get(task_id)
            if ev is None:
                self._pause[task_id] = threading.Event()      # cleared == paused
            else:
                ev.clear()

    def release(self, task_id: str) -> bool:
        with self._lock:
            ev = self._pause.get(task_id)
        if ev is None:
            return False
        ev.set()
        return True

    def is_parked(self, task_id: str) -> bool:
        return task_id in self.parked

    def safe_point(self, task_id: str) -> None:
        with self._lock:
            ev = self._pause.get(task_id)
        if ev is None or ev.is_set():
            return
        st = self.h.store
        cancel = self.h.running.get(task_id)
        self.parked.add(task_id)
        st.set_task_status(task_id, "paused")
        st.event(None, task_id, "task_paused", {"at": "checkpoint"})
        try:
            while not ev.wait(0.1):
                if (cancel is not None and cancel.is_set()) or getattr(self.h, "_closed", False):
                    break
        finally:
            self.parked.discard(task_id)
            with self._lock:
                self._pause.pop(task_id, None)
            row = st.task(task_id)
            if row and row["status"] == "paused":
                st.set_task_status(task_id, "running")
            st.event(None, task_id, "task_resumed", {"from": "pause"})

    # ------------------------------------------------------------ checkpoint hook
    def on_checkpoint(self, state, loop, budget, seq: int) -> None:
        """Progress bookkeeping + stagnation escalation + pause safe point. Never raises into the task loop."""
        tid = state.task_id
        try:
            row = self.h.store.task(tid)
            prog = prog_mod.compute(self.h.store, state, row["job_id"] if row else None)
            state.progress = {**{k: prog[k] for k in ("fraction", "units_done", "units_total", "evidence", "requirements")},
                              "escalation": (state.progress or {}).get("escalation", 0)}
            prog_mod.record(self.h.store, state, prog, seq)
            if row and row["job_id"]:
                self._job_progress(row["job_id"], prog)
            self._escalate(state, loop, budget)
        except Exception as e:      # observability must never break execution
            self.h.store.event(None, tid, "durable_hook_error", {"error": f"{type(e).__name__}: {e}"[:300]})
        self.safe_point(tid)

    def _job_progress(self, job_id: str, prog: dict) -> None:
        with self.h.store.lock:
            self.h.store.db.execute("UPDATE jobs SET progress=? WHERE id=? AND kind<>'dag'", (json.dumps(
                {"fraction": prog["fraction"], "units_done": prog["units_done"], "units_total": prog["units_total"],
                 "evidence": prog["evidence"]}), job_id))

    def _escalate(self, state, loop, budget) -> None:
        pc = cfg_for(self.cfg, "progress")
        window = int(pc["stagnation_checkpoints"])
        stag = prog_mod.stagnation(self.h.store, state.task_id, window)
        if not stag["stagnant"]:
            return
        n = stag["checkpoints_without_evidence"]
        esc = state.progress.get("escalation", 0)
        if esc < 1:
            state.progress["escalation"] = 1
            msg = (f"No new evidence in {n} checkpoints (nothing verified, written or completed). Stop repeating the same "
                   "steps: re-read the requirements, pick a different approach or tool, and make concrete verifiable progress.")
            self.h.store.event(None, state.task_id, "progress_stagnation", {"level": 1, "checkpoints": n, "action": "strategy_change_prompt"})
            state.notes.append(f"stagnation escalation 1 after {n} checkpoints without new evidence")
            if loop is not None:
                from .context import Item
                loop.append(Item(f"stag{n}", "loop", {"role": "user", "content": "[harness] " + msg}, required=True, priority=80))
        elif n >= int(pc["stop_after_checkpoints"]) and esc < 2:
            state.progress["escalation"] = 2
            reason = f"stopped: no new evidence of progress in {n} checkpoints (stagnation); the partial state is resumable"
            self.h.store.event(None, state.task_id, "progress_stagnation", {"level": 2, "checkpoints": n, "action": "stop"})
            state.notes.append(reason)
            budget.force_stop = reason

    # ------------------------------------------------------------ file snapshots / rollback
    def _snap_cfg(self) -> dict:
        return cfg_for(self.cfg, "snapshots")

    def _blob_dir(self) -> Path:
        d = self.cfg.data_path / "snapshots" / "blobs"
        d.mkdir(parents=True, exist_ok=True)
        return d

    def _put_blob(self, data: bytes) -> str:
        sha = hashlib.sha256(data).hexdigest()
        p = self._blob_dir() / sha[:2] / sha
        if not p.exists():
            p.parent.mkdir(parents=True, exist_ok=True)
            tmp = p.with_name(p.name + "." + uuid.uuid4().hex[:6])
            tmp.write_bytes(data)
            os.replace(tmp, p)
        return sha

    def _read_blob(self, sha: str) -> bytes:
        data = (self._blob_dir() / sha[:2] / sha).read_bytes()
        if hashlib.sha256(data).hexdigest() != sha:
            raise ValueError(f"snapshot blob {sha[:12]} is corrupt")
        return data

    def _paths_for(self, tool: str, args: dict) -> list[str] | None:
        """Workspace-relative paths a side-effecting call may modify; None => unknown (whole-tree snapshot)."""
        if tool in SIDE_EFFECT_PATH_TOOLS and isinstance(args.get("path"), str):
            return [args["path"]]
        if tool == "apply_patch":
            from .coding import PatchError, parse_patch
            try:
                out = []
                for f in parse_patch(args.get("patch", "")):
                    for k in ("dst", "src"):
                        if f[k] and f[k] != "/dev/null" and f[k] not in out:
                            out.append(f[k])
                return out
            except PatchError:
                return []
        return None

    def snapshot_before(self, state, call_id: str, tool: str, args: dict) -> int:
        """Snapshot workspace files before a side-effecting tool call. Returns the number of rows recorded."""
        c = self._snap_cfg()
        if not c.get("enabled"):
            return 0
        st = self.h.store
        ws = self.cfg.workspace_path
        with st.lock:
            seq = st.db.execute("SELECT COALESCE(MAX(seq),0) FROM checkpoints WHERE task_id=?", (state.task_id,)).fetchone()[0]
        from .secure_fs import read_bytes
        n = 0
        paths = self._paths_for(tool, args)
        rows = []
        try:
            if paths is not None:
                for rel in paths:
                    try:
                        rel_norm = self._rel(ws, rel)
                    except ValueError:
                        continue
                    try:
                        data = read_bytes(ws, rel_norm, c["max_file_bytes"])
                        rows.append((rel_norm, 1, self._put_blob(data), len(data)))
                    except FileNotFoundError:
                        rows.append((rel_norm, 0, None, 0))
                    except (OSError, ValueError):
                        rows.append((rel_norm, -1, None, 0))      # unreadable / too large: recorded, cannot be restored
            else:
                rows = self._tree_rows(ws, c, read_bytes)
        except Exception as e:
            st.event(None, state.task_id, "snapshot_failed", {"call": call_id, "tool": tool, "error": f"{type(e).__name__}: {e}"[:200]})
            return 0
        now = time.time()
        with st.lock:
            for rel, existed, sha, size in rows:
                st.db.execute("INSERT INTO file_snapshots(task_id,call_id,tool,checkpoint_seq,path,existed,sha,blob,size,ts) "
                              "VALUES(?,?,?,?,?,?,?,?,?,?)", (state.task_id, call_id, tool, seq, rel, existed, sha, sha, size, now))
                n += 1
        return n

    @staticmethod
    def _rel(ws: Path, p: str) -> str:
        raw = Path(p)
        target = raw if raw.is_absolute() else ws / raw
        try:
            return str(target.resolve().relative_to(ws.resolve())).replace("\\", "/")
        except ValueError:
            raise ValueError("path outside workspace")

    def _tree_rows(self, ws: Path, c: dict, read_bytes) -> list:
        rows, total = [], 0
        skip = {".git", "node_modules", "__pycache__", ".venv", ".harness"}
        for root, dirs, files in os.walk(ws):
            dirs[:] = [d for d in dirs if d not in skip]
            for f in files:
                if len(rows) >= c["max_tree_files"]:
                    rows.append(("*", -2, None, 0))       # marker: tree snapshot truncated
                    return rows
                p = Path(root) / f
                rel = str(p.relative_to(ws)).replace("\\", "/")
                try:
                    size = p.stat().st_size
                    if size > c["max_file_bytes"] or total + size > c["max_tree_bytes"]:
                        rows.append((rel, -1, None, size))
                        continue
                    data = read_bytes(ws, rel, c["max_file_bytes"])
                except (OSError, ValueError):
                    rows.append((rel, -1, None, 0))
                    continue
                total += len(data)
                rows.append((rel, 1, self._put_blob(data), len(data)))
        rows.append(("*", 2, None, 0))                  # marker: complete tree manifest (files absent from it were created later)
        return rows

    def rollback(self, task_id: str, to_checkpoint: int) -> dict:
        """Undo every file change made after checkpoint `to_checkpoint`, drop later checkpoints and make the task resumable
        from that checkpoint. Calls whose effects were undone become re-runnable (idempotency rows marked rolled_back)."""
        st = self.h.store
        if task_id in self.h.running:
            raise ValueError("task is executing; pause or cancel it before rolling back")
        cp = st.latest_checkpoint(task_id, max_seq=to_checkpoint)
        if cp is None or cp["seq"] != to_checkpoint:
            raise ValueError(f"checkpoint {to_checkpoint} does not exist or is corrupt for task {task_id}")
        with st.lock:
            rows = st.db.execute("SELECT * FROM file_snapshots WHERE task_id=? AND checkpoint_seq>=? ORDER BY id",
                                 (task_id, to_checkpoint)).fetchall()
        from .secure_fs import read_bytes, replace_bytes
        ws = self.cfg.workspace_path
        restored, deleted, failed = [], [], []
        first: dict[str, dict] = {}
        trees = []
        for r in rows:
            if r["path"] == "*":
                trees.append(r)
                continue
            first.setdefault(r["path"], dict(r))
        for rel, r in first.items():
            try:
                if r["existed"] == 1:
                    data = self._read_blob(r["sha"])
                    try:
                        cur = read_bytes(ws, rel)
                    except FileNotFoundError:
                        cur = None
                    if cur != data:
                        replace_bytes(ws, rel, data, create=cur is None)
                        restored.append(rel)
                elif r["existed"] == 0:
                    p = ws / rel
                    if p.exists():
                        p.unlink()
                        deleted.append(rel)
                else:
                    failed.append(rel)
            except (OSError, ValueError) as e:
                failed.append(f"{rel}: {e}")
        # Files created after the earliest complete tree snapshot (they are absent from its manifest).
        for t in trees[:1]:
            if t["existed"] == 2:
                manifest = {r["path"] for r in rows if r["call_id"] == t["call_id"]}
                skip = {".git", "node_modules", "__pycache__", ".venv", ".harness"}
                for root, dirs, files in os.walk(ws):
                    dirs[:] = [d for d in dirs if d not in skip]
                    for f in files:
                        rel = str((Path(root) / f).relative_to(ws)).replace("\\", "/")
                        if rel not in manifest and (Path(root) / f).stat().st_mtime >= t["ts"] - 1:
                            try:
                                (Path(root) / f).unlink()
                                deleted.append(rel)
                            except OSError as e:
                                failed.append(f"{rel}: {e}")
        call_ids = sorted({r["call_id"] for r in rows})
        with st.lock:
            for cid in call_ids:
                st.db.execute("UPDATE tool_calls SET status='rolled_back' WHERE id=?", (cid,))
            st.db.execute("DELETE FROM file_snapshots WHERE task_id=? AND checkpoint_seq>=?", (task_id, to_checkpoint))
            st.db.execute("DELETE FROM artifacts WHERE task_id=? AND kind='file' AND created>?", (task_id, cp["ts"]))
            dropped = st.truncate_checkpoints(task_id, to_checkpoint)
            st.db.execute("DELETE FROM progress_log WHERE task_id=? AND checkpoint_seq>?", (task_id, to_checkpoint))
            st.db.execute("UPDATE tasks SET status='interrupted', finished=NULL WHERE id=?", (task_id,))
        # Written-file hashes recorded after the checkpoint no longer match; resume() re-reads stale files.
        result = {"task": task_id, "to_checkpoint": to_checkpoint, "restored": restored, "deleted": deleted, "failed": failed,
                  "checkpoints_dropped": dropped, "calls_reverted": call_ids}
        st.event(None, task_id, "rollback", result)
        st.audit("operator", "rollback", task_id, "done" if not failed else "partial", result)
        return result

    # ------------------------------------------------------------ corrupted artifacts
    def verify_artifacts(self, task_id: str) -> dict:
        """Recover from corrupted/missing artifacts: sha mismatch => re-derive text artifacts from the event/tool record when
        possible, otherwise mark them `corrupt` so nothing silently relies on them."""
        st = self.h.store
        report = {"ok": 0, "rederived": [], "marked_corrupt": [], "missing": []}
        for a in st.task_artifacts(task_id):
            p = Path(a["path"])
            try:
                data = p.read_bytes()
            except OSError:
                report["missing"].append(a["id"])
                with st.lock:
                    st.db.execute("UPDATE artifacts SET kind='missing' WHERE id=? AND kind NOT IN ('missing','corrupt')", (a["id"],))
                continue
            if a["kind"] == "file":
                continue      # workspace files legitimately change after being written; hashes tracked in TaskState
            if hashlib.sha256(data).hexdigest() == a["sha"]:
                report["ok"] += 1
                continue
            good = self._rederive(task_id, a)
            if good is not None:
                p.write_bytes(good)
                report["rederived"].append(a["id"])
            else:
                with st.lock:
                    st.db.execute("UPDATE artifacts SET kind='corrupt' WHERE id=?", (a["id"],))
                report["marked_corrupt"].append(a["id"])
        if report["rederived"] or report["marked_corrupt"] or report["missing"]:
            st.event(None, task_id, "artifact_recovery", report)
        return report

    def _rederive(self, task_id: str, a) -> bytes | None:
        st = self.h.store
        if a["kind"] == "tool_output":
            for c in st.task_tool_calls(task_id):
                out = c["output"] or ""
                if hashlib.sha256(out.encode("utf-8")).hexdigest() == a["sha"]:
                    return out.encode("utf-8")
        for r in st.db.execute("SELECT content FROM candidates WHERE task_id=?", (task_id,)).fetchall():
            if hashlib.sha256((r["content"] or "").encode("utf-8")).hexdigest() == a["sha"]:
                return r["content"].encode("utf-8")
        return None
