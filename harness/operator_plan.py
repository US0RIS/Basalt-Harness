"""Operator-only, additive verification-plan evolution for quiescent tasks.

The authenticated HTTP layer supplies the actor. Do not expose as a model tool.
"""
from __future__ import annotations

from .state import TaskState
from .verification import plan as planlib
from .verification.providers import REGISTRY


_EDITABLE = {"interrupted", "paused", "partial", "cancelled", "error"}


def amend_task_plan(h, task_id, body, principal):
    if not isinstance(body, dict) or set(body) - {"expected_plan_id", "reason", "add_checks"}:
        raise ValueError("provide only expected_plan_id, reason and add_checks")
    reason, expected, additions = (body.get(k) for k in ("reason", "expected_plan_id", "add_checks"))
    if not isinstance(reason, str) or not 0 < len(reason.strip()) <= 2000:
        raise ValueError("an explicit amendment reason is required")
    if not isinstance(expected, str) or not expected:
        raise ValueError("expected_plan_id is required")
    if not isinstance(additions, list) or not 1 <= len(additions) <= 16:
        raise ValueError("add 1–16 checks")

    def idle():
        row = h.store.task(task_id)
        if row is None:
            raise KeyError(task_id)
        if task_id in h.running or row["status"] not in _EDITABLE or row["job_id"]:
            raise ValueError("only an idle, resumable standalone task can be amended; pause or cancel it first")
        return row

    idle()
    cp = h.store.latest_checkpoint(task_id)
    if not cp or cp["state"].get("phase") == "done":
        raise ValueError("no resumable checkpoint")
    state = TaskState.from_dict(cp["state"])
    current = planlib.load_effective(h.store, task_id)
    if current is None or current["_id"] != expected:
        raise ValueError("no matching frozen plan revision")
    reqs = current.get("_requirements", {})
    checks = []
    for check in additions:
        if not isinstance(check, dict) or set(check) - {"provider", "spec", "criterion", "covers_objective", "requirement_ids"}:
            raise ValueError("invalid check fields")
        name = check.get("provider")
        if not isinstance(name, str) or name not in REGISTRY or not isinstance(check.get("spec"), dict):
            raise ValueError("unknown provider or malformed specification")
        ids = check.get("requirement_ids")
        if not isinstance(ids, list) or not ids or any(not isinstance(x, str) or x not in reqs for x in ids):
            raise ValueError("new check must address original requirement IDs")
        if not isinstance(check.get("criterion"), str) or not check["criterion"].strip():
            raise ValueError("new check needs an explicit criterion")
        # Additional checks supplement the frozen objective; the operator may
        # not turn a new superficial check into an independent proof of it.
        checks.append({**check, "covers_objective": False})
    return h.engine(state).amend_plan(task_id, {"reason": reason, "actor": "operator:" + str(principal),
                                             "add_checks": checks}, expected_plan_id=expected,
                                     contract=state.contract, strict=True, before_save=idle)
