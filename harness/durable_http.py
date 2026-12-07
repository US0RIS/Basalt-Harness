"""HTTP routes for durability/observability (kept out of server.py so that file's diff stays small).

GET  /v1/tasks/<id>/checkpoints   verified checkpoint list + the durable (SPEC 9.1) record of the newest valid one
GET  /v1/tasks/<id>/progress      evidence-backed progress, remaining work, stagnation
GET  /v1/tasks/<id>/manifest      reproducibility manifest
GET  /v1/jobs/<id>/progress       job-level progress
POST /v1/tasks/<id>/rollback      {"to_checkpoint": N}  (admin)
POST /v1/jobs/recover             requeue jobs orphaned by a dead worker (admin)
POST /v1/retention                {"dry_run": bool} apply the configured retention policy (admin)
"""
from __future__ import annotations

import re

ROUTES = [
    ("GET", r"/v1/tasks/\w+/(checkpoints|progress|manifest)|/v1/jobs/\w+/progress", "read"),
    ("POST", r"/v1/tasks/\w+/rollback|/v1/jobs/recover|/v1/retention", "admin"),
]


def handle(srv, handler, method: str, path: str, q: dict, body: dict) -> bool:
    h = srv.h
    send = handler._json
    if method == "GET":
        m = re.fullmatch(r"/v1/tasks/(\w+)/(checkpoints|progress|manifest)", path)
        if m:
            tid, what = m.groups()
            if not h.store.task(tid):
                send(404, {"error": {"message": "no such task"}})
                return True
            if what == "checkpoints":
                cp = h.store.latest_checkpoint(tid)
                send(200, {"task": tid, "checkpoints": h.store.checkpoint_list(tid),
                           "latest": {"seq": cp["seq"], "phase": cp["state"].get("phase"),
                                      "durable": cp["state"].get("durable")} if cp else None})
            elif what == "progress":
                from .progress import task_progress
                send(200, task_progress(h.store, tid) or {"task": tid, "fraction": 0.0, "basis": "no checkpoint yet"})
            else:
                from .telemetry import get_manifest
                man = get_manifest(h.store, tid)
                send(200 if man else 404, man or {"error": {"message": "no manifest"}})
            return True
        m = re.fullmatch(r"/v1/jobs/(\w+)/progress", path)
        if m:
            from .progress import job_progress
            p = job_progress(h.store, m.group(1))
            send(200 if p else 404, p or {"error": {"message": "no such job"}})
            return True
        return False
    m = re.fullmatch(r"/v1/tasks/(\w+)/rollback", path)
    if m:
        try:
            to = int(body.get("to_checkpoint"))
            send(200, h.durable.rollback(m.group(1), to))
        except (TypeError, ValueError) as e:
            send(400, {"error": {"message": str(e) or "to_checkpoint (int) is required"}})
        return True
    if path == "/v1/jobs/recover":
        send(200, srv.jobs().recover())
        return True
    if path == "/v1/retention":
        from .telemetry import enforce_retention
        pol = (h.cfg.durability or {}).get("retention") or {}
        send(200, enforce_retention(h.store, h.cfg.data_path, pol, dry_run=bool(body.get("dry_run"))))
        return True
    return False
