"""Durable execution: SQLite job queue with leases/heartbeats, retries with exponential backoff, pause/resume/cancel,
interval and daily schedules, task graphs (DAGs) with cycle detection, bounded parallel subtasks, dynamic subtask
creation, and crash recovery (interrupted subtasks resume from their task checkpoints)."""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from .context import Item

DAG_SCHEMA = {
    "type": "object",
    "properties": {"nodes": {"type": "array", "items": {"type": "object", "properties": {
        "id": {"type": "string"}, "title": {"type": "string"}, "request": {"type": "string"},
        "deps": {"type": "array", "items": {"type": "string"}}, "acceptance": {"type": "array", "items": {"type": "string"}},
        "mode": {"type": "string"}, "uncertainty": {"type": "string", "enum": ["low", "high"]},
        "replicas": {"type": "integer", "minimum": 1, "maximum": 3}}, "required": ["id", "request", "deps"]}}},
    "required": ["nodes"],
}
DAG_PROMPT = """Decompose the objective into a small task graph (2-8 subtasks) for an execution harness.
Each node: id (short, unique), title, request (self-contained instructions; the worker sees only this plus results of
its dependencies), deps (ids it needs), acceptance (checkable criteria), optional mode (verify_first, research,
software, tools, standard), optional uncertainty ("high" only for a node whose correct result is genuinely
doubtful: it is then run by 2 independent workers and any disagreement is settled by evidence). Dependencies must form a DAG. The LAST node must integrate all results into the final
deliverable for the original objective and depend (directly or indirectly) on every other node. Do not drop any
requirement of the objective. Return JSON only."""


class CycleError(ValueError):
    pass


def validate_dag(nodes: list[dict]) -> list[str]:
    """Returns a topological order or raises CycleError/ValueError."""
    ids = [n["id"] for n in nodes]
    if len(set(ids)) != len(ids):
        raise ValueError("duplicate node ids")
    known = set(ids)
    indeg = {i: 0 for i in ids}
    children = {i: [] for i in ids}
    for n in nodes:
        for d in n.get("deps", []):
            if d not in known:
                raise ValueError(f"node {n['id']} depends on unknown node {d}")
            indeg[n["id"]] += 1
            children[d].append(n["id"])
    order, q = [], [i for i in ids if indeg[i] == 0]
    while q:
        i = q.pop(0)
        order.append(i)
        for c in children[i]:
            indeg[c] -= 1
            if indeg[c] == 0:
                q.append(c)
    if len(order) != len(ids):
        raise CycleError("dependency cycle among: " + ", ".join(i for i in ids if indeg[i] > 0))
    return order


def plan_dag(h, objective: str, task_id: str | None, emit, cancel) -> list[dict]:
    from .orchestrator import _parse_json
    items = [Item("dsys", "system", {"role": "system", "content": DAG_PROMPT}, required=True),
             Item("dreq", "request", {"role": "user", "content": f"OBJECTIVE:\n{objective}"}, required=True)]
    nodes = None
    try:
        res = h._generate(task_id, "dag_plan", items, None, emit, cancel, role="planner", json_schema=DAG_SCHEMA)
        data = _parse_json(res.content) or {}
        nodes = data.get("nodes")
        if nodes:
            validate_dag(nodes)
    except Exception as e:
        h.store.event(None, task_id, "dag_plan_failed", {"error": str(e)})
        nodes = None
    if not nodes:
        nodes = [{"id": "main", "title": "complete the objective", "request": objective, "deps": [], "acceptance": []}]
    return nodes


def next_run(schedule: dict | None, now: float) -> float | None:
    if not schedule:
        return None
    if "every_s" in schedule:
        return now + max(60.0, float(schedule["every_s"]))
    if "daily_at" in schedule:
        hh, mm = map(int, schedule["daily_at"].split(":"))
        t = dt.datetime.fromtimestamp(now).replace(hour=hh, minute=mm, second=0, microsecond=0)
        if t.timestamp() <= now:
            t += dt.timedelta(days=1)
        return t.timestamp()
    raise ValueError("schedule must have every_s or daily_at")


def load_workflow(directory: str, name: str) -> dict:
    if not re.fullmatch(r"[\w.-]+", name or ""):
        raise ValueError("workflow name must be a simple file name")
    p = Path(directory) / f"{name}.json"
    if not p.exists():
        raise FileNotFoundError(f"workflow {p} not found")
    wf = json.loads(p.read_text(encoding="utf-8"))
    steps = wf.get("steps")
    if not isinstance(steps, list) or not steps:
        raise ValueError("workflow needs a non-empty 'steps' list")
    for s in steps:
        if not s.get("id") or not s.get("prompt"):
            raise ValueError("each step needs id and prompt")
    return wf


def pid_alive(pid: int) -> bool:
    from .store import pid_alive as _alive
    return _alive(pid)


class JobRunner:
    def __init__(self, harness):
        self.h = harness
        self.store = harness.store
        self.cfg = harness.cfg.jobs or {}
        self.owner = f"worker-{os.getpid()}-{uuid.uuid4().hex[:8]}"     # pid lets another process tell a dead owner from a live one
        self.stop_ev = threading.Event()
        self.threads: list[threading.Thread] = []
        self.cancels: dict[str, threading.Event] = {}
        self.lock = threading.Lock()

    # ------------------------------------------------------------ queue API
    def submit(self, request: str, *, session_id: str | None = None, mode: str | None = None, profile: str | None = None,
               schedule: dict | None = None, run_at: float | None = None, max_attempts: int = 3, priority: int = 0,
               app_instructions: str = "", kind: str = "task") -> str:
        jid = "J" + uuid.uuid4().hex[:10]
        now = time.time()
        if schedule:
            next_run(schedule, now)   # validate
        payload = {"request": request, "session_id": session_id or self.store.new_session(f"job {jid}"), "mode": mode,
                   "profile": profile, "app_instructions": app_instructions}
        with self.store.lock:
            self.store.db.execute("INSERT INTO jobs(id,kind,payload,status,priority,attempts,max_attempts,next_run_at,schedule,"
                                  "created,updated,progress) VALUES(?,?,?,?,?,0,?,?,?,?,?,?)",
                                  (jid, kind, json.dumps(payload), "queued", priority, max_attempts, run_at or now,
                                   json.dumps(schedule) if schedule else None, now, now, "{}"))
        self.store.event(payload["session_id"], None, "job_submitted", {"job": jid, "kind": kind, "schedule": schedule})
        return jid

    def submit_dag(self, objective: str, session_id: str | None = None, app_instructions: str = "") -> str:
        return self.submit(objective, session_id=session_id, kind="dag", app_instructions=app_instructions)

    def create_dag_job(self, objective: str, nodes: list[dict], session_id: str | None, app_instructions: str = "") -> str:
        validate_dag(nodes)
        jid = self.submit(objective, session_id=session_id, kind="dag", app_instructions=app_instructions)
        with self.store.lock:
            self.store.db.execute("UPDATE jobs SET status='held' WHERE id=?", (jid,))   # foreground run, not for workers
        self._insert_nodes(jid, nodes, "planner")
        return jid

    def _insert_nodes(self, jid: str, nodes: list[dict], origin: str):
        with self.store.lock:
            for n in nodes:
                self.store.db.execute("INSERT OR IGNORE INTO dag_nodes(job_id,node_id,title,request,deps,acceptance,status,"
                                      "origin) VALUES(?,?,?,?,?,?,?,?)",
                                      (jid, n["id"], n.get("title", ""), n["request"], json.dumps(n.get("deps", [])),
                                       json.dumps({"acceptance": n.get("acceptance", []), "mode": n.get("mode")}),
                                       "pending", origin))

    def job(self, jid: str) -> dict | None:
        with self.store.lock:
            r = self.store.db.execute("SELECT * FROM jobs WHERE id=?", (jid,)).fetchone()
            if not r:
                return None
            nodes = self.store.db.execute("SELECT * FROM dag_nodes WHERE job_id=? ORDER BY rowid", (jid,)).fetchall()
        d = dict(r)
        d["payload"] = json.loads(d["payload"])
        d["progress"] = json.loads(d["progress"] or "{}")
        d["nodes"] = [{**dict(n), "deps": json.loads(n["deps"]), "meta": json.loads(n["acceptance"] or "{}")} for n in nodes]
        return d

    def list(self, n: int = 50) -> list[dict]:
        with self.store.lock:
            rows = self.store.db.execute("SELECT id,kind,status,attempts,next_run_at,schedule,created,updated,error,progress "
                                         "FROM jobs ORDER BY created DESC LIMIT ?", (n,)).fetchall()
        return [dict(r) for r in rows]

    def _set(self, jid: str, **kw):
        kw["updated"] = time.time()
        cols = ", ".join(f"{k}=?" for k in kw)
        with self.store.lock:
            self.store.db.execute(f"UPDATE jobs SET {cols} WHERE id=?", (*kw.values(), jid))

    def _live_tasks(self, jid: str) -> list[str]:
        return [t["id"] for t in self.store.job_tasks(jid) if t["id"] in self.h.running]

    def pause(self, jid: str) -> bool:
        """Pause at the next safe point (the next checkpoint): in-flight work is not killed, state is persisted first."""
        j = self.job(jid)
        if not j or j["status"] not in ("queued", "running", "waiting_backend"):
            return False
        self._set(jid, status="paused")
        for tid in self._live_tasks(jid):
            self.h.durable.request_pause(tid)
        self.store.event(None, None, "job_paused", {"job": jid, "at": "next safe point"})
        return True

    def resume(self, jid: str) -> bool:
        j = self.job(jid)
        if not j or j["status"] not in ("paused", "failed", "cancelled"):
            return False
        released = [t for t in self._live_tasks(jid) if self.h.durable.release(t)]
        if released and j["status"] == "paused":
            self._set(jid, status="running", error=None)       # same worker thread continues from the safe point
        else:
            self._set(jid, status="queued", next_run_at=time.time(), error=None)   # re-claimed; resumes from the checkpoint
        self.store.event(None, None, "job_resumed", {"job": jid, "in_place": bool(released)})
        return True

    def progress(self, jid: str) -> dict | None:
        from .progress import job_progress
        return job_progress(self.store, jid)

    def cancel(self, jid: str) -> bool:
        j = self.job(jid)
        if not j or j["status"] in ("succeeded", "cancelled"):
            return False
        self._set(jid, status="cancelled", lease_owner=None)
        ev = self.cancels.get(jid)
        if ev:
            ev.set()
        self.store.event(None, None, "job_cancelled", {"job": jid})
        return True

    def restart(self, jid: str) -> bool:
        j = self.job(jid)
        if not j:
            return False
        with self.store.lock:
            self.store.db.execute("UPDATE dag_nodes SET status='pending', task_id=NULL, result=NULL, attempts=0 WHERE job_id=?",
                                  (jid,))
            # a restart means "from scratch": earlier resumable tasks are abandoned so run_job does not resume them
            self.store.db.execute("UPDATE tasks SET status='abandoned' WHERE job_id=? AND status IN "
                                  "('interrupted','running','waiting_backend','paused','cancelled','error')", (jid,))
        self._set(jid, status="queued", attempts=0, next_run_at=time.time(), error=None, progress="{}")
        return True

    def retry_node(self, jid: str, nid: str) -> bool:
        """Retry one failed DAG node and its blocked descendants, preserving other results.

        Only a terminal, unleased job can be requeued. Existing tasks/checkpoints
        are retained as historical evidence; the retried node gets a fresh task.
        """
        with self.store.lock:
            if jid in self.cancels or self._live_tasks(jid):
                return False
            db = self.store.db
            db.execute("BEGIN IMMEDIATE")
            try:
                job = self.job(jid)
                nodes = {n["node_id"]: n for n in job["nodes"]} if job else {}
                if (not job or job["kind"] != "dag" or job["status"] != "failed" or job["lease_owner"]
                        or nid not in nodes or nodes[nid]["status"] != "failed"
                        or any(nodes[d]["status"] != "succeeded" for d in nodes[nid]["deps"])):
                    db.execute("ROLLBACK")
                    return False
                reset = {nid}
                order = validate_dag([{"id": k, "deps": n["deps"]} for k, n in nodes.items()])
                for k in order:
                    if nodes[k]["status"] == "blocked" and reset.intersection(nodes[k]["deps"]):
                        reset.add(k)
                for k in reset:
                    db.execute("UPDATE dag_nodes SET status='pending', task_id=NULL, result=NULL, attempts=0 WHERE job_id=? AND node_id=?", (jid, k))
                db.execute("UPDATE jobs SET status='queued', attempts=0, next_run_at=?, updated=?, error=NULL, result=NULL, progress='{}', lease_expires=NULL WHERE id=?", (time.time(), time.time(), jid))
                db.execute("COMMIT")
            except Exception:
                db.execute("ROLLBACK")
                raise
        self.store.event(job["payload"]["session_id"], None, "job_node_retried", {"job": jid, "node": nid, "reset": sorted(reset)})
        return True

    # ------------------------------------------------------------ workers
    def recover(self, *, force: bool = False) -> dict:
        """Auto-resume after an application/OS restart: jobs whose owning worker is gone (dead pid, or lease expired) go back
        to the queue and continue from their task checkpoints; completed tool calls are never re-executed (idempotency keys).
        `force` also requeues jobs held by a live foreign pid (operator override)."""
        now = time.time()
        out = {"requeued": [], "skipped_alive": [], "tasks_without_job": []}
        with self.store.lock:
            rows = self.store.db.execute("SELECT id,lease_owner,lease_expires,status FROM jobs WHERE status IN "
                                         "('running','waiting_backend')").fetchall()
        for r in rows:
            owner = r["lease_owner"] or ""
            if owner == self.owner:
                continue
            m = re.match(r"worker-(\d+)-", owner)
            alive = bool(m) and pid_alive(int(m.group(1))) and (r["lease_expires"] or 0) >= now
            if alive and not force:
                out["skipped_alive"].append(r["id"])
                continue
            with self.store.lock:
                self.store.db.execute("UPDATE jobs SET status='queued', lease_owner=NULL, next_run_at=? WHERE id=?", (now, r["id"]))
            out["requeued"].append(r["id"])
            self.store.event(None, None, "job_recovered", {"job": r["id"], "previous_owner": owner, "was": r["status"]})
        with self.store.lock:
            orphans = self.store.db.execute("SELECT id FROM tasks WHERE status='interrupted' AND job_id IS NULL").fetchall()
        out["tasks_without_job"] = [o["id"] for o in orphans if self.store.latest_checkpoint(o["id"]) is not None]
        return out

    def start(self, workers: int | None = None):
        self.recover()
        self._last_retention = 0.0
        n = int(workers or self.cfg.get("workers", 1))
        for i in range(n):
            t = threading.Thread(target=self._worker, name=f"{self.owner}-{i}", daemon=True)
            t.start()
            self.threads.append(t)
        hb = threading.Thread(target=self._heartbeat, daemon=True)
        hb.start()
        self.threads.append(hb)

    def stop(self, timeout: float = 10):
        self.stop_ev.set()
        for ev in self.cancels.values():
            ev.set()
        for t in self.threads:
            t.join(timeout)
        # Jobs this process was running go back to the queue (their tasks are checkpointed and resumable).
        with self.store.lock:
            if not self.store._closed:
                self.store.db.execute("UPDATE jobs SET status='queued', lease_owner=NULL WHERE status IN ('running','waiting_backend') "
                                      "AND lease_owner=?", (self.owner,))

    def _maybe_retention(self, now: float) -> None:
        pol = (self.h.cfg.durability or {}).get("retention") or {}
        if not pol or now - getattr(self, "_last_retention", 0.0) < float(pol.get("interval_s", 3600)):
            return
        self._last_retention = now
        try:
            from .telemetry import enforce_retention
            enforce_retention(self.store, self.h.cfg.data_path, pol)
        except Exception as e:
            self.store.event(None, None, "retention_error", {"error": str(e)[:300]})

    def _heartbeat(self):
        lease = float(self.cfg.get("lease_s", 300))
        while not self.stop_ev.wait(min(30.0, lease / 3)):
            with self.store.lock:
                if self.store._closed:
                    return
                now = time.time()
                self.store.db.execute("UPDATE jobs SET lease_expires=? WHERE status IN ('running','waiting_backend') AND lease_owner=?",
                                      (now + lease, self.owner))
                self.store.db.execute("UPDATE jobs SET status='queued', lease_owner=NULL WHERE status IN ('running','waiting_backend') "
                                      "AND lease_expires < ?", (now,))
            self._maybe_retention(now)

    def claim(self) -> str | None:
        now = time.time()
        lease = float(self.cfg.get("lease_s", 300))
        with self.store.lock:
            if self.store._closed:
                return None
            r = self.store.db.execute("SELECT id FROM jobs WHERE status='queued' AND next_run_at<=? "
                                      "ORDER BY priority DESC, created LIMIT 1", (now,)).fetchone()
            if not r:
                return None
            n = self.store.db.execute("UPDATE jobs SET status='running', lease_owner=?, lease_expires=?, updated=? "
                                      "WHERE id=? AND status='queued'", (self.owner, now + lease, now, r["id"])).rowcount
            return r["id"] if n else None

    def _worker(self):
        poll = float(self.cfg.get("poll_s", 1.0))
        while not self.stop_ev.is_set():
            jid = self.claim()
            if not jid:
                self.stop_ev.wait(poll)
                continue
            self.run_job(jid)

    def _resumable_task(self, jid: str) -> str | None:
        """Newest task of this job that was cut short (restart, crash, pause, cancel at shutdown, backend error) and still has
        a verified checkpoint that is not past its loop. Finished tasks (recurring jobs) are never resumed."""
        for t in reversed(self.store.job_tasks(jid)):
            if t["status"] in ("interrupted", "running", "waiting_backend", "paused", "cancelled", "error"):
                cp = self.store.latest_checkpoint(t["id"])
                if cp and cp["state"].get("phase") not in ("done",) and t["id"] not in self.h.running:
                    return t["id"]
            return None       # only the most recent task is considered
        return None

    def run_job(self, jid: str) -> None:
        j = self.job(jid)
        cancel = threading.Event()
        self.cancels[jid] = cancel
        p = j["payload"]
        try:
            if j["kind"] == "dag":
                with self.store.lock:
                    has_nodes = self.store.db.execute("SELECT COUNT(*) FROM dag_nodes WHERE job_id=?", (jid,)).fetchone()[0]
                if not has_nodes:
                    self._insert_nodes(jid, plan_dag(self.h, p["request"], None, lambda k, d: None, cancel), "planner")
                res = self.run_dag(jid, cancel, None)
                ok, result = res["ok"], {"answer": res["answer"], "notes": res["notes"]}
            else:
                prior = self._resumable_task(jid)
                if prior:   # restart/crash/pause/backend outage: continue the SAME task from its verified checkpoint
                    self.store.event(p["session_id"], prior, "job_task_resumed", {"job": jid})
                    out = self.h.resume(prior, cancel=cancel)
                else:
                    out = self.h.ask(p["session_id"], p["request"], mode=p.get("mode"), profile=p.get("profile"),
                                     app_instructions=p.get("app_instructions", ""), cancel=cancel, job_id=jid)
                ok = out.status in ("completed", "completed_unverified")
                result = {"answer": out.answer, "status": out.status, "verification": out.verification_status,
                          "task_id": out.task_id}
                if out.status == "cancelled":
                    ok = None
            cur = self.job(jid)["status"]
            if ok is None and self.stop_ev.is_set() and cur not in ("paused", "cancelled"):
                self._set(jid, status="queued", lease_owner=None, next_run_at=time.time())   # shutdown, not a user cancel
                return
            if cur == "cancelled" or (cur == "paused" and not ok):
                return
            if ok is None:
                self._set(jid, status="cancelled", lease_owner=None)
                return
            if not ok:
                raise RuntimeError(f"job finished without success: {json.dumps(result)[:400]}")
            sched = json.loads(j["schedule"]) if j["schedule"] else None
            if sched:
                self._set(jid, status="queued", lease_owner=None, attempts=0, next_run_at=next_run(sched, time.time()),
                          result=json.dumps(result, default=str))
            else:
                self._set(jid, status="succeeded", lease_owner=None, result=json.dumps(result, default=str))
            self.store.event(p["session_id"], None, "job_done", {"job": jid, "ok": True})
        except Exception as e:
            attempts = (self.job(jid) or {}).get("attempts", 0) + 1
            if self.job(jid)["status"] in ("paused", "cancelled"):
                return
            if attempts < j["max_attempts"]:
                delay = min(3600.0, 5.0 * (2 ** (attempts - 1)))
                self._set(jid, status="queued", attempts=attempts, lease_owner=None, next_run_at=time.time() + delay,
                          error=f"{type(e).__name__}: {e}"[:2000])
                self.store.event(None, None, "job_retry", {"job": jid, "attempt": attempts, "delay_s": delay,
                                                           "error": str(e)[:300]})
            else:
                self._set(jid, status="failed", attempts=attempts, lease_owner=None, error=f"{type(e).__name__}: {e}"[:2000])
                self.store.event(None, None, "job_failed", {"job": jid, "error": str(e)[:300]})
        finally:
            self.cancels.pop(jid, None)

    # ------------------------------------------------------------ DAG execution
    def run_dag(self, jid: str, cancel: threading.Event, emit) -> dict:
        j = self.job(jid)
        p = j["payload"]
        objective = p["request"]
        workers = max(1, int(self.cfg.get("workers", 1)))
        # Crash recovery: nodes left running resume from their task checkpoint if possible.
        for n in j["nodes"]:
            if n["status"] == "running":
                with self.store.lock:
                    self.store.db.execute("UPDATE dag_nodes SET status='pending' WHERE job_id=? AND node_id=?",
                                          (jid, n["node_id"]))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            while not cancel.is_set():
                nodes = {n["node_id"]: n for n in self.job(jid)["nodes"]}
                done = {k for k, n in nodes.items() if n["status"] == "succeeded"}
                failed = {k for k, n in nodes.items() if n["status"] in ("failed", "blocked")}
                order = validate_dag([{"id": k, "deps": n["deps"]} for k, n in nodes.items()])
                for k in order:
                    n = nodes[k]
                    if n["status"] == "pending" and set(n["deps"]) & failed:
                        self._node(jid, k, status="blocked", result=json.dumps({"reason": "dependency failed"}))
                        n["status"] = "blocked"
                        failed.add(k)
                ready = [k for k, n in nodes.items() if n["status"] == "pending" and set(n["deps"]) <= done]
                self._progress(jid, nodes)
                if ready and self.job(jid)["status"] == "paused":    # user pause: no new subtasks start until resumed
                    time.sleep(0.2)
                    continue
                if not ready:
                    if any(n["status"] in ("pending", "running") for n in nodes.values()):
                        if not any(n["status"] == "running" for n in nodes.values()):
                            break   # only blocked/pending-with-failed-deps remain
                        time.sleep(0.2)
                        continue
                    break
                futs = [pool.submit(self._run_node, jid, nodes[k], nodes, objective, p, cancel, emit) for k in ready]
                for f in futs:
                    f.result()
        nodes = {n["node_id"]: n for n in self.job(jid)["nodes"]}
        self._progress(jid, nodes)
        order = validate_dag([{"id": k, "deps": n["deps"]} for k, n in nodes.items()])
        last = nodes[order[-1]]
        ok = all(n["status"] == "succeeded" for n in nodes.values())
        notes = [f"{k}: {n['status']}" for k, n in nodes.items()]
        answer = json.loads(last["result"] or "{}").get("answer", "") if last["result"] else ""
        if not ok:
            answer = answer or "\n\n".join(f"## {k}\n{json.loads(n['result'] or '{}').get('answer', '(no result)')}"
                                           for k, n in nodes.items() if n["status"] == "succeeded")
        return {"ok": ok, "answer": answer or "(task graph produced no final answer)", "notes": notes}

    def _progress(self, jid, nodes):
        counts = {}
        for n in nodes.values():
            counts[n["status"]] = counts.get(n["status"], 0) + 1
        self._set(jid, progress=json.dumps({"nodes": len(nodes), **counts}))

    def _node(self, jid, nid, **kw):
        cols = ", ".join(f"{k}=?" for k in kw)
        with self.store.lock:
            self.store.db.execute(f"UPDATE dag_nodes SET {cols} WHERE job_id=? AND node_id=?", (*kw.values(), jid, nid))

    def _run_node(self, jid, node, nodes, objective, payload, cancel, emit):
        nid = node["node_id"]
        meta = node["meta"]
        self._node(jid, nid, status="running", attempts=node["attempts"] + 1)
        if emit:
            emit("subtask", {"job": jid, "node": nid, "title": node["title"]})
        dep_ctx = []
        for d in node["deps"]:
            r = json.loads(nodes[d]["result"] or "{}")
            dep_ctx.append(f"### Result of '{d}' ({nodes[d]['title']}), verification: {r.get('verification')}\n"
                           f"{str(r.get('answer', ''))[:12000]}")
        request = (f"OVERALL OBJECTIVE (do not lose sight of it):\n{objective}\n\nYOUR SUBTASK '{nid}': {node['request']}"
                   + (f"\nAcceptance criteria: {meta.get('acceptance')}" if meta.get("acceptance") else "")
                   + ("\n\nINPUTS FROM COMPLETED SUBTASKS:\n" + "\n\n".join(dep_ctx) if dep_ctx else "")
                   + "\n\nIf you discover necessary extra work, end your answer with a ```json block "
                     '{"new_subtasks": [{"id": "...", "request": "...", "deps": []}]}```.')
        try:
            prior = node.get("task_id")
            prior_row = self.store.task(prior) if prior else None
            if prior_row and self.store.latest_checkpoint(prior) and prior_row["status"] in (
                    "interrupted", "running", "waiting_backend", "paused", "cancelled") and prior not in self.h.running:
                out = self.h.resume(prior, cancel=cancel)
            else:
                out = self.h.ask(payload["session_id"], request, mode=meta.get("mode"), cancel=cancel, history=[],
                                 app_instructions=payload.get("app_instructions", ""), job_id=jid)
            ok = out.status in ("completed", "completed_unverified")
            self._node(jid, nid, status="succeeded" if ok else ("pending" if node["attempts"] + 1 < 2 and out.status != "cancelled"
                                                                 else "failed"),
                       task_id=out.task_id, result=json.dumps({"answer": out.answer, "status": out.status,
                                                                "verification": out.verification_status}))
            if ok:
                self._add_dynamic(jid, nid, out.answer)
        except Exception as e:
            self._node(jid, nid, status="failed", result=json.dumps({"answer": "", "error": str(e)[:1000]}))

    def _add_dynamic(self, jid, parent, answer: str):
        m = re.findall(r"```json\s*(\{.*?\})\s*```", answer, re.S)
        if not m:
            return
        try:
            data = json.loads(m[-1])
        except json.JSONDecodeError:
            return
        new = data.get("new_subtasks") or []
        if not new:
            return
        existing = self.job(jid)["nodes"]
        ids = {n["node_id"] for n in existing}
        fresh = []
        for i, n in enumerate(new[:4]):
            nid = re.sub(r"\W+", "_", str(n.get("id") or f"dyn{i}"))[:30]
            while nid in ids:
                nid += "_x"
            ids.add(nid)
            deps = [d for d in (n.get("deps") or []) if d in ids] or [parent]
            fresh.append({"id": nid, "title": n.get("title", "dynamic subtask"), "request": str(n.get("request", ""))[:4000],
                          "deps": deps})
        all_nodes = [{"id": n["node_id"], "deps": n["deps"]} for n in existing] + fresh
        order = validate_dag(all_nodes)
        self._insert_nodes(jid, fresh, f"dynamic:{parent}")
        # Keep the integration node last: it must depend on the new nodes too.
        last = order[-1]
        if last not in {f["id"] for f in fresh}:
            node = next(n for n in existing if n["node_id"] == last)
            if node["status"] == "pending":
                self._node(jid, last, deps=json.dumps(sorted(set(node["deps"]) | {f["id"] for f in fresh})))
        self.store.event(None, None, "dag_extended", {"job": jid, "parent": parent, "added": [f["id"] for f in fresh]})
