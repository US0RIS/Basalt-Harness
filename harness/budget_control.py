"""Operator-only, durable edits to a task's permitted execution limits.

The task row is the authoritative control record; the worker applies it at
safe boundaries. Do not mutate the worker's budget concurrently from HTTP.
Existing policy and fixed-compute / agent ceilings are not changed.
"""
from __future__ import annotations

import json
import math

FIELDS = {
    "max_iterations": ("max_iterations", "iterations", 1),
    "max_tool_calls": ("max_tool_calls", "tool_calls", 0),
    "max_repairs": ("max_repairs", "repairs", 0),
    "max_generated_tokens": ("max_gen_tokens", "gen_tokens", 1),
    "wall_s": ("wall_s", "wall_s", 1),
}


def controls(row):
    record = json.loads(row["budget"] or "{}")
    return {"revision": int(record.get("control_revision", 0)),
            "limits": dict(record.get("operator_limits") or {})}


def permitted(h, row):
    initial = json.loads(row["budget"] or "{}")
    # By default the operator may reduce and restore the initial permitted
    # budget. Additional headroom requires explicit startup configuration.
    configured = h.cfg.scheduling.get("budget_adjustment_caps", {})
    hard = h._budget_overrides()
    caps = {}
    for key, (_, override, minimum) in FIELDS.items():
        cap = configured.get(key, initial.get(key))
        if isinstance(cap, bool) or not isinstance(cap, (int, float)) or not math.isfinite(cap):
            continue
        if override in hard:
            cap = min(cap, hard[override])
        if key != "wall_s":
            cap = int(cap)
        if cap >= minimum:
            caps[key] = cap
    return caps


def status(h, row):
    control = controls(row)
    active = h.active_budgets.get(row["id"])
    cp = h.store.latest_checkpoint(row["id"])
    actual = active.to_dict() if active else ((cp or {}).get("state", {}).get("budget") or json.loads(row["budget"] or "{}"))
    editable = row["status"] in ("running","waiting_backend","interrupted","paused","partial","cancelled","error") and (
        active is not None or (cp and cp["state"].get("phase") != "done"))
    # Per-agent limits and fixed-compute arms have additional independent
    # controls. For now do not offer adjustments on tasks owned by agents.
    with h.store.lock:
        agent = h.store.db.execute("SELECT 1 FROM agents WHERE task_id=?", (row["id"],)).fetchone()
    return {**control, "applied_revision": actual.get("control_revision",0),
            "editable": bool(editable and not agent), "permitted": permitted(h,row), "actual": actual}


def update(h, tid, body, actor):
    if not isinstance(body,dict) or set(body) != {"expected_revision","limits","reason"}:
        raise ValueError("expected_revision, limits and reason required")
    rev, limits, reason = (body[k] for k in ("expected_revision","limits","reason"))
    if type(rev) is not int or rev < 0 or not isinstance(limits,dict) or not limits:
        raise ValueError("invalid revision or limits")
    if not isinstance(reason,str) or not reason.strip() or len(reason) > 1000:
        raise ValueError("explicit adjustment reason required")
    with h.store.lock:
        row = h.store.task(tid)
        if not row:
            raise KeyError(tid)
        current = status(h,row)
        if not current["editable"]:
            raise ValueError("task budget is not editable")
        if current["revision"] != rev:
            raise ValueError("stale budget revision; refresh")
        caps = current["permitted"]
        for key,value in limits.items():
            if key not in caps or isinstance(value,bool) or not isinstance(value,(int,float)) or not math.isfinite(value):
                raise ValueError(f"invalid budget field {key}")
            if key != "wall_s" and type(value) is not int:
                raise ValueError(f"{key} must be an integer")
            if not FIELDS[key][2] <= value <= caps[key]:
                raise ValueError(f"{key} outside permitted range [{FIELDS[key][2]}, {caps[key]}]")
        record = json.loads(row["budget"] or "{}")
        record["control_revision"] = rev+1
        record["operator_limits"] = {**current["limits"],**limits}
        h.store.db.execute("UPDATE tasks SET budget=? WHERE id=?",(json.dumps(record),tid))
        h.store.audit(actor,"task_budget_adjust",tid,"approved",{"revision":rev+1,"limits":limits,"reason":reason})
        h.store.event(row["session_id"],tid,"budget_adjustment_requested",{"revision":rev+1,"limits":limits,"reason":reason})
        return status(h,h.store.task(tid))


def apply_pending(h, tid, budget):
    if not tid:
        return
    row = h.store.task(tid)
    if not row:
        return
    c = controls(row)
    if c["revision"] <= budget.control_revision:
        return
    caps = permitted(h,row)
    for key,value in c["limits"].items():
        if key not in caps:
            raise ValueError("stored budget control no longer permitted")
        value = min(value,caps[key])
        setattr(budget,FIELDS[key][0],value)
        if key == "max_iterations":
            budget.iteration_ceiling = value
        elif key == "max_repairs":
            budget.repair_cap = value
    budget.control_revision = c["revision"]
    h.store.event(row["session_id"],tid,"budget_adjustment_applied",{"revision":c["revision"],"limits":c["limits"]})
