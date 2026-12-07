"""Evidence-backed progress (SPEC 9.2).

Progress is NOT tokens, elapsed time or tool-call count. It is the fraction of *units* that carry evidence:

  * requirement units  - every compiled requirement (deliverable / hard constraint / acceptance test). A requirement is
                         done only when the latest candidate's verification coverage marks it `pass` (evidence: the
                         candidate version and the passing check ids).
  * milestone units    - contract compiled, verification plan frozen (when one is expected), work produced (a successful
                         side-effecting tool call or a written artifact), candidate submitted, candidate verified.
  * dependency units   - for jobs, each task-graph node; done when the node succeeded (evidence: its task id).

Stagnation: the number of evidence items is recorded at every checkpoint (`progress_log`). If it has not grown for
`stagnation_checkpoints` consecutive checkpoints the task is stagnating and is escalated (see Durable.on_checkpoint).
Remaining work is the count of units without evidence plus a clearly labelled *estimate* of the checkpoints needed.
"""
from __future__ import annotations

import json
import time
from typing import Any

PASSING = ("pass",)


def _latest_cov(state) -> tuple[dict, int | None]:
    for c in reversed(state.candidates or []):
        if c.get("coverage") is not None:
            return c["coverage"], c.get("version")
    return {}, None


def compute(store, state, job_id: str | None = None) -> dict:
    """Pure measurement from persisted rows + state. Never consults tokens or clocks."""
    tid = state.task_id
    contract = state.contract or {}
    reqs = contract.get("requirements") or {}
    cov, cov_version = _latest_cov(state)
    with store.lock:
        calls = store.db.execute("SELECT id,tool,status FROM tool_calls WHERE task_id=? AND status='ok'", (tid,)).fetchall()
        arts = store.db.execute("SELECT COUNT(*) FROM artifacts WHERE task_id=? AND kind='file'", (tid,)).fetchone()[0]
        passed_checks = []
        if cov_version is not None:
            passed_checks = [r["check_id"] for r in store.db.execute(
                "SELECT check_id FROM verifications WHERE task_id=? AND candidate_version=? AND status='pass'",
                (tid, cov_version)).fetchall()]
        verifier = store.db.execute("SELECT id FROM verifiers WHERE task_id=?", (tid,)).fetchone()
        nodes = []
        if job_id:
            nodes = [dict(r) for r in store.db.execute(
                "SELECT node_id,status,task_id FROM dag_nodes WHERE job_id=?", (job_id,)).fetchall()]
    side_effect_ok = [c for c in calls if c["tool"] in ("fs_write", "apply_patch", "shell", "rollback_file")]
    units: list[dict] = []

    def unit(uid, kind, text, done, evidence):
        units.append({"id": uid, "kind": kind, "text": text[:200], "done": bool(done), "evidence": evidence if done else None})

    last = (state.candidates or [None])[-1]
    unit("m:contract", "milestone", "contract compiled", bool(contract), {"contract_version": state.contract_version})
    if state.mode in ("verify_first", "software") or state.plan or verifier:
        unit("m:plan", "milestone", "verification plan frozen", bool(verifier), {"verifier": verifier["id"] if verifier else None})
    unit("m:work", "milestone", "work produced (side-effecting call or artifact)", side_effect_ok or arts,
         {"calls": [c["id"] for c in side_effect_ok][:5], "file_artifacts": arts})
    unit("m:candidate", "milestone", "candidate submitted", bool(last), {"version": last and last.get("version")})
    unit("m:verified", "milestone", "latest candidate verified", last and last.get("status") in (
        "deterministically_verified", "supported_by_evidence"), {"version": last and last.get("version"),
                                                                  "status": last and last.get("status")})
    for rid, text in reqs.items():
        done = cov.get(rid) in PASSING
        unit("r:" + rid, "requirement", text, done, {"candidate_version": cov_version, "checks": passed_checks[:8]})
    for n in nodes:
        unit("d:" + n["node_id"], "dependency", f"task-graph node {n['node_id']}", n["status"] == "succeeded",
             {"task_id": n["task_id"]})
    done = [u for u in units if u["done"]]
    total = len(units)
    evidence = len(done) + len(side_effect_ok) + arts + len(passed_checks)
    req_units = [u for u in units if u["kind"] == "requirement"]
    return {"fraction": round(len(done) / total, 4) if total else 0.0, "units_done": len(done), "units_total": total,
            "evidence": evidence,
            "requirements": {"done": sum(1 for u in req_units if u["done"]), "total": len(req_units),
                             "coverage": round(sum(1 for u in req_units if u["done"]) / len(req_units), 4) if req_units else None},
            "objective_coverage": round(len(done) / total, 4) if total else 0.0,
            "units": units, "pending": [u["id"] for u in units if not u["done"]],
            "basis": "evidence-backed units (requirements, milestones, dependencies); not tokens, time or tool-call counts"}


def record(store, state, prog: dict, checkpoint_seq: int) -> None:
    with store.lock:
        store.db.execute("INSERT INTO progress_log(task_id,checkpoint_seq,ts,units_done,units_total,evidence,fraction,detail) "
                         "VALUES(?,?,?,?,?,?,?,?)",
                         (state.task_id, checkpoint_seq, time.time(), prog["units_done"], prog["units_total"],
                          prog["evidence"], prog["fraction"], json.dumps({"pending": prog["pending"][:20]})))
        store.db.execute("DELETE FROM progress_log WHERE task_id=? AND id NOT IN (SELECT id FROM progress_log WHERE task_id=? "
                         "ORDER BY id DESC LIMIT 500)", (state.task_id, state.task_id))


def history(store, task_id: str, n: int = 200) -> list[dict]:
    with store.lock:
        rows = store.db.execute("SELECT * FROM progress_log WHERE task_id=? ORDER BY id DESC LIMIT ?", (task_id, n)).fetchall()
    return [dict(r) for r in reversed(rows)]


def stagnation(store, task_id: str, window: int) -> dict:
    """No new evidence for `window` consecutive checkpoints (counted back from the newest to the last evidence gain)."""
    h = history(store, task_id, 500)
    if len(h) < window + 1:
        return {"stagnant": False, "checkpoints_without_evidence": 0, "window": window}
    run = 0
    for i in range(len(h) - 1, 0, -1):
        if h[i]["evidence"] > h[i - 1]["evidence"]:
            break
        run += 1
    else:
        run = len(h) - 1
    return {"stagnant": run >= window, "checkpoints_without_evidence": run, "window": window}


def remaining(store, task_id: str, prog: dict) -> dict:
    """Remaining work = units without evidence. The checkpoint estimate is derived from the observed rate of evidence
    gain on this task and is labelled estimated; with no gain yet it is unknown rather than guessed."""
    h = history(store, task_id, 500)
    left = prog["units_total"] - prog["units_done"]
    est = None
    if len(h) >= 2 and prog["units_done"] > 0:
        gained = max(1, h[-1]["units_done"] - h[0]["units_done"])
        est = round(left * (len(h) - 1) / gained, 1)
    return {"units_remaining": left, "pending": prog["pending"], "checkpoints_estimate": est,
            "estimate_basis": "estimated from observed evidence per checkpoint" if est is not None else "unknown (no evidence gained yet)"}


def task_progress(store, task_id: str, window: int = 8) -> dict | None:
    """Progress view for the API, recomputed from the latest verified checkpoint + live rows."""
    from .state import TaskState
    cp = store.latest_checkpoint(task_id)
    row = store.task(task_id)
    if not cp or not row:
        return None
    state = TaskState.from_dict(cp["state"])
    prog = compute(store, state, row["job_id"])
    return {"task": task_id, "status": row["status"], **{k: prog[k] for k in (
        "fraction", "units_done", "units_total", "evidence", "requirements", "objective_coverage", "basis", "pending")},
        "units": prog["units"], "remaining": remaining(store, task_id, prog), "stagnation": stagnation(store, task_id, window),
        "checkpoint_seq": cp["seq"]}


def job_progress(store, job_id: str, window: int = 8) -> dict | None:
    """Job-level progress: task-graph nodes weighted equally; a running node counts its task's evidence fraction."""
    with store.lock:
        j = store.db.execute("SELECT id,kind,status FROM jobs WHERE id=?", (job_id,)).fetchone()
        nodes = [dict(r) for r in store.db.execute("SELECT node_id,status,task_id FROM dag_nodes WHERE job_id=?", (job_id,)).fetchall()]
    if not j:
        return None
    tasks = [dict(t) for t in store.job_tasks(job_id)]
    if nodes:
        parts, detail = [], []
        for n in nodes:
            if n["status"] == "succeeded":
                f = 1.0
            elif n["task_id"] and n["status"] in ("running", "pending"):
                tp = task_progress(store, n["task_id"], window)
                f = tp["fraction"] if tp else 0.0
            else:
                f = 0.0
            parts.append(f)
            detail.append({"node": n["node_id"], "status": n["status"], "fraction": round(f, 4)})
        frac = round(sum(parts) / len(parts), 4)
        out: dict[str, Any] = {"job": job_id, "status": j["status"], "fraction": frac, "nodes": detail,
                               "units_done": sum(1 for n in nodes if n["status"] == "succeeded"), "units_total": len(nodes),
                               "basis": "task-graph nodes with evidence (succeeded + verified); not tokens or time"}
        stag = {"stagnant": False}
        for n in nodes:
            if n["task_id"] and n["status"] == "running":
                stag = stagnation(store, n["task_id"], window)
                if stag["stagnant"]:
                    break
        out["stagnation"] = stag
        out["remaining"] = {"units_remaining": len(nodes) - out["units_done"], "checkpoints_estimate": None,
                            "estimate_basis": "node count only"}
        return out
    if tasks:
        tp = task_progress(store, tasks[-1]["id"], window)
        if tp:
            return {"job": job_id, "status": j["status"], **{k: tp[k] for k in (
                "fraction", "units_done", "units_total", "requirements", "remaining", "stagnation", "basis", "pending")},
                "task": tasks[-1]["id"]}
    return {"job": job_id, "status": j["status"], "fraction": 0.0, "units_done": 0, "units_total": 0,
            "basis": "no task started yet", "remaining": {"units_remaining": None}, "stagnation": {"stagnant": False}}
