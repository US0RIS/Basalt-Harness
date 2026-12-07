"""Read-only aggregation routes for the dashboard (/v1/dashboard/*). Every value is read from a real subsystem
(store, agent runtime, inference gate, adapter telemetry, sandbox probes, eval output dirs); nothing is invented.
Auth is enforced by server.ROUTES before these handlers run (read scope; approvals need 'approve'; integrate needs 'admin')."""
from __future__ import annotations

import base64
import difflib
import hashlib
import json
import os
import re
import stat
import threading
import time
from pathlib import Path

MAX_JSON = 8_000_000
MAX_TEXT = 200_000
_ID = re.compile(r"[0-9A-Za-z_-]{1,64}")

# route regexes (kept here so server.ROUTES can import them and stay in sync)
GET_RX = r"/v1/dashboard/(overview|inference|sandbox|checkpoints|evals|visual|visual/image|agents/conflicts|evals/\w+|tasks/\w+|agents/\w+/diff)"
POST_RX = r"/v1/dashboard/agents/\w+/integrate"
APPROVALS_RX = r"/v1/dashboard/approvals"


def _loads(s, default=None):
    try:
        return json.loads(s) if isinstance(s, (str, bytes)) else (s if s is not None else default)
    except ValueError:
        return default


def _ok(handler, obj, code=200):
    return handler._json(code, obj)


def _err(handler, code, msg):
    return handler._json(code, {"error": {"message": msg}})


# ------------------------------------------------------------------------------ inference
_RING = []
_RING_LOCK = threading.Lock()


def _ring_add(sample: dict):
    with _RING_LOCK:
        if _RING and sample["ts"] - _RING[-1]["ts"] < 0.8:
            return list(_RING)
        _RING.append(sample)
        del _RING[:-300]
        return list(_RING)


def _telemetry_of(run: dict) -> dict:
    """Per-call telemetry with provenance: 'measured' only where the backend reported it (native timings)."""
    st = _loads(run.get("settings"), {}) or {}
    nm = st.get("native_metrics") or {}
    native = bool(nm.get("timings") or nm.get("prompt_tokens_details"))
    src = "measured" if native else "derived"      # derived = harness wall clock / token counts, not engine-reported
    out = {"id": run["id"], "task_id": run["task_id"], "purpose": run["purpose"], "role": run.get("role"), "model": run["model"],
           "backend": run["backend"], "ts": run["ts"], "finish_reason": run["finish_reason"],
           "prompt_tokens": run["prompt_tokens"], "completion_tokens": run["completion_tokens"],
           "est_prompt_tokens": run["est_prompt_tokens"],
           "ttft_s": run["ttft"], "total_s": run["total_s"], "prefill_tps": run["prefill_tps"], "decode_tps": run["decode_tps"],
           "source": {"ttft_s": src, "prefill_tps": src, "decode_tps": src, "prompt_tokens": "measured",
                      "completion_tokens": "measured", "est_prompt_tokens": "estimated"},
           "context": st.get("context"),"estimated_duration_s":nm.get("harness_estimated_duration_s"),
           "background":nm.get("harness_background"),"queue_s":nm.get("harness_queue_s"),
           "stream_intervals":nm.get("stream_intervals"),"resources":nm.get("harness_resources")}
    if native:
        try:
            from .basalt_backend import timings_summary
            out["native"] = timings_summary(nm)
        except Exception:
            out["native"] = {}
    return out


def inference(srv) -> dict:
    h = srv.h
    caps = h.caps.to_dict() if getattr(h, "caps", None) else None
    ad = h.adapter
    snap = None
    try:
        snap = ad.resource_snapshot()
    except Exception as e:
        snap = {"error": str(e)}
    managed = None
    if hasattr(ad, "server_status"):
        try:
            managed = ad.server_status()
        except Exception as e:
            managed = {"error": str(e)}
    try:
        from .hardware import sample
        hw = sample()
    except Exception as e:
        hw = {"ts": time.time(), "error": str(e)}
    g0 = (hw.get("gpus") or [{}])[0] if isinstance(hw, dict) else {}
    ring = _ring_add({"ts": hw.get("ts", time.time()), "cpu_pct": hw.get("cpu_pct"), "ram_used_gb": hw.get("ram_used_gb"),
                      "ram_total_gb": hw.get("ram_total_gb"), "gpu_util_pct": g0.get("util_pct"),
                      "vram_used_mb": g0.get("vram_used_mb"), "vram_total_mb": g0.get("vram_total_mb")})
    gate = h.inference_gate.to_dict() if getattr(h, "inference_gate", None) else None
    runs = [_telemetry_of(dict(r)) for r in h.store.last_runs(60)]
    native_metrics = None
    if hasattr(ad, "metrics_report"):
        try:
            native_metrics = ad.metrics_report()
        except Exception as e:
            native_metrics = {"error": str(e)}
    return {"backend": {"name": getattr(ad, "name", "?"), "model": h.cfg.model, "base_url": getattr(h.cfg, "base_url", None),
                        "capabilities": caps, "num_ctx": h.cfg.num_ctx},
            "managed": managed, "gate": gate, "resource_snapshot": snap, "hardware": hw, "history": ring,
            "runs": runs, "native_metrics": native_metrics,
            "labels": {"measured": "reported by the inference engine", "derived": "computed by the harness from its own clock/token counts",
                       "estimated": "harness estimate, not engine-reported"}}


# ------------------------------------------------------------------------------ tasks
def _fs_diff(tool: str, args: dict, output: str) -> str | None:
    if tool == "fs_write" and isinstance(args.get("content"), str):
        body = args["content"][:MAX_TEXT].splitlines(keepends=True)
        return "".join(difflib.unified_diff([], body, "/dev/null", "b/" + str(args.get("path")), n=0))
    if tool == "apply_patch":
        p = args.get("patch") or args.get("diff") or args.get("content")
        return p[:MAX_TEXT] if isinstance(p, str) else (output or "")[:MAX_TEXT]
    return None


def task_detail(srv, tid: str):
    h, st = srv.h, srv.h.store
    row = st.task(tid)
    if not row:
        return None
    t = dict(row)
    result = _loads(t.get("result"), {}) or {}
    report = result.get("report") or {}
    metrics = result.get("metrics") or {}
    cp = st.latest_checkpoint(tid)
    state = (cp or {}).get("state") or {}
    events = st.events_since(0, tid, 5000)
    calls = []
    for r in st.task_tool_calls(tid):
        r = dict(r)
        args = _loads(r["args"], {}) or {}
        provenance = _loads(r.get("provenance"), {}) or {}
        calls.append({"id": r["id"], "tool": r["tool"], "args": args, "action_class": r["action_class"], "decision": r["decision"],
                      "status": r["status"], "exit_code": r["exit_code"], "output": (r["output"] or "")[:4000],
                      "started": r["started"], "ended": r["ended"],
                      "duration_s": (r["ended"] - r["started"]) if r["ended"] and r["started"] else None,
                      "execution_duration_s": provenance.get("execution_duration_s"), "queue_s": provenance.get("resource_queue_s"),
                      "resource_class": provenance.get("resource_class"), "execution_started": provenance.get("execution_started"),
                      "test_summary": provenance.get("test_summary"), "test_command": provenance.get("test_command"),
                      "browser_observation": provenance.get("browser_observation"),
                      "performance_comparison": provenance.get("performance_comparison"),
                      "isolation": _loads(r.get("isolation"), None), "diff": _fs_diff(r["tool"], args, r["output"] or "")})
    from .measurement import tool_timings
    timing = tool_timings(calls)
    with st.lock:
        verifs = [dict(v) for v in st.db.execute("SELECT * FROM verifications WHERE task_id=? ORDER BY id", (tid,)).fetchall()]
    constraints = report.get("constraints") or metrics.get("constraints") or state.get("constraints") or []
    if not constraints:
        for e in reversed(events):
            if e["kind"] == "constraints" or (isinstance(e["data"], dict) and e["data"].get("constraints")):
                constraints = e["data"].get("constraints") or e["data"]
                break
    progress = metrics.get("progress")
    if progress is None:
        for e in reversed(events):
            if e["kind"] == "progress":
                progress = e["data"]
                break
    arts = []
    for a in st.task_artifacts(tid):
        a = dict(a)
        arts.append({"id": a["id"], "kind": a["kind"], "size": a["size"], "path": os.path.basename(str(a["path"])),
                     "image": str(a["path"]).lower().endswith(".png")})
    dependencies = []
    if t.get("job_id"):
        with st.lock:
            nodes = [dict(n) for n in st.db.execute("SELECT node_id,task_id,title,status,deps FROM dag_nodes WHERE job_id=?", (t["job_id"],)).fetchall()]
        by_id = {n["node_id"]: n for n in nodes}
        node = next((n for n in nodes if n["task_id"] == tid), None)
        if node:
            dependencies = [{"id": k, "task_id": by_id[k]["task_id"], "title": by_id[k]["title"], "status": by_id[k]["status"]}
                            for k in _loads(node["deps"], []) if k in by_id]
    from .verification.plan import load_effective
    effective = load_effective(st, tid)
    from .budget_control import status as budget_status
    control = budget_status(h,row) if hasattr(h,"active_budgets") else None
    phase_events = [e for e in events if e["kind"] in ("repair", "strategy", "allocation", "error", "context", "route", "plan_amendment")]
    return {"task": {"id": t["id"], "request": t["request"], "route": t["route"], "mode": t.get("mode"), "profile": t.get("profile"),
                     "status": t["status"], "verification_status": t.get("verification_status"), "created": t["created"],
                     "finished": t["finished"], "tainted": bool(t.get("tainted")), "job_id": t.get("job_id"),
                     "session_id": t["session_id"]},
            "running": tid in h.running,
            "contract": _loads(t.get("contract"), None), "budget": control["actual"] if control else _loads(t.get("budget"), None),
            "budget_control": control,
            "plan": {"plan": effective or state.get("plan"), "original": state.get("plan"), "validation": state.get("plan_validation")},
            "dependencies": dependencies, "execution_plan": state.get("execution_plan"),
            "verification": {"report": report or None, "outcome": report.get("outcome") or metrics.get("outcome"),
                             "history": verifs},
            "constraints": constraints, "progress": progress, "tool_calls": calls, "tool_timing": timing, "artifacts": arts,
            "repairs": [e for e in phase_events if e["kind"] == "repair"], "phase_events": phase_events[-40:],
            "notes": result.get("notes"), "completion_decision": result.get("completion_decision"),
            "metrics": {k: v for k, v in metrics.items() if k not in ("progress", "allocation")},
            "checkpoint": {"seq": cp["seq"], "ts": cp["ts"], "phase": state.get("phase")} if cp else None,
            "agent": next((a for a in ([h.agents.summary(r) for r in h.agents.a.list(limit=500) if r.task_id == tid])), None)
            if getattr(h, "agents", None) else None}


def checkpoints(srv, tid: str) -> dict:
    st = srv.h.store
    with st.lock:
        rows = st.db.execute("SELECT seq,ts,state FROM checkpoints WHERE task_id=? ORDER BY seq DESC", (tid,)).fetchall()
    out = []
    for r in rows:
        s = _loads(r["state"], {}) or {}
        b = s.get("budget") or {}
        out.append({"seq": r["seq"], "ts": r["ts"], "phase": s.get("phase"), "iterations": b.get("iterations"),
                    "tool_calls": b.get("tool_calls"), "candidates": len(s.get("candidates") or []),
                    "written_files": sorted((s.get("written_files") or {}).keys())[:50]})
    task = st.task(tid)
    return {"task": tid, "checkpoints": out, "status": task["status"] if task else None,
            "running": tid in srv.h.running,
            "rollback": {"available": True, "endpoint": "POST /v1/tasks/{id}/rollback", "list_endpoint": "GET /v1/tasks/{id}/checkpoints"}}


# ------------------------------------------------------------------------------ approvals
def approvals(srv) -> dict:
    out = []
    for r in srv.approvals.list():
        out.append({"id": r.id, "task_id": r.task_id, "tool": r.tool, "action_class": r.action_class,
                    "reason": r.reason, "args": r.args, "created": r.created, "summary": r.summary()})
    return {"approvals": out, "timeout_s": srv.approvals.timeout_s}


# ------------------------------------------------------------------------------ agents
def _text_of(b: bytes):
    if b"\x00" in b[:4096]:
        return None
    return b[:MAX_TEXT].decode("utf-8", errors="replace")


def agent_diff(srv, aid: str):
    rt = srv.h.agents
    try:
        rec = rt.record(aid)
    except Exception:
        return None, "no such agent"
    mode = (rec.workspace or {}).get("mode")
    if mode != "isolated":
        return {"agent": aid, "mode": mode, "changes": [], "note": "shared workspace: edits are made directly in the project "
                "workspace; see the task's tool-call diffs"}, None
    try:
        ws = rt.workspaces()
        base = ws._baseline(aid)
        changes = ws.changes(aid)
        root = Path(rec.workspace["path"]).resolve()
    except Exception as e:
        return None, f"workspace unavailable: {e}"
    out = []
    for c in changes[:200]:
        rel = c["path"]
        old = new = b""
        try:
            if base.get(rel):
                old = ws._blob(aid, base[rel])
            p = (root / rel).resolve()
            if c["status"] != "deleted" and root in p.parents and p.is_file():
                new = p.read_bytes()
        except Exception:
            pass
        ot, nt = _text_of(old), _text_of(new)
        if ot is None or nt is None:
            diff = None
        else:
            diff = "".join(difflib.unified_diff(ot.splitlines(keepends=True), nt.splitlines(keepends=True),
                                                "a/" + rel if old else "/dev/null", "b/" + rel if c["status"] != "deleted" else "/dev/null"))
        out.append({**c, "diff": diff, "binary": diff is None})
    return {"agent": aid, "mode": mode, "parent_id": rec.parent_id, "status": rec.status, "changes": out}, None


def agent_conflicts(srv, root: str):
    rt = srv.h.agents
    ids = [r.id for r in rt.a.list(root=root) if (r.workspace or {}).get("mode") == "isolated"]
    if not ids:
        return {"root": root, "agents": [], "overlap": [], "target_changed": []}
    try:
        res = rt.workspaces().conflicts(ids)
    except Exception as e:
        return {"root": root, "agents": ids, "overlap": [], "target_changed": [], "error": str(e)}
    return {"root": root, "agents": ids, **res}


# ------------------------------------------------------------------------------ sandbox
def sandbox(srv) -> dict:
    d = srv.h.sandbox.describe()
    table = []
    for name, p in (d.get("probes") or {}).items():
        g = p.get("guarantees") or {}
        table.append({"provider": name, "available": bool(p.get("available")), "level": p.get("level"), "detail": p.get("detail"),
                      "confirmed": p.get("confirmed"), "selected": name == d.get("selected"),
                      "guarantees": {k: (v or {}).get("status", "unavailable") for k, v in g.items()},
                      "evidence": {k: (v or {}).get("evidence") for k, v in g.items()}})
    return {"selected": d.get("selected"), "label": d.get("label"), "isolation": d.get("isolation"), "providers": table,
            "note": "'enforced' appears only after a self-test on this host; 'contained' is best-effort; 'unavailable' means no guarantee"}


# ------------------------------------------------------------------------------ evaluations / reports
def _report_roots(h):
    roots = [h.cfg.data_path / "evaluations", h.cfg.data_path / "reports", h.cfg.data_path / "eval", h.cfg.data_path / "autotune",
             h.cfg.data_path / "bench"]
    for extra in filter(None, os.environ.get("BASALT_DASHBOARD_REPORT_DIRS", "").split(os.pathsep)):
        roots.append(Path(extra))      # operator-controlled via environment, never via the request
    return [r for r in roots if r.is_dir()]


def _classify(data):
    if isinstance(data, dict):
        if "groups" in data and "manifest" in data:
            return "eval_suite"
        if "by_condition" in data:
            return "eval"
        if isinstance(data.get("candidates"), dict):
            return "autotune"
        if "rows" in data or "results" in data:
            return "benchmark"
    elif isinstance(data, list) and data and isinstance(data[0], dict):
        return "benchmark"
    return None


def _scan_reports(h):
    found = {}
    for root in _report_roots(h):
        base_depth = len(root.parts)
        for dirpath, dirs, files in os.walk(root):
            if len(Path(dirpath).parts) - base_depth >= 3:
                dirs[:] = []
            for f in files:
                if not f.endswith(".json") or f in ("job.json", "manifest.json", "answers.json", "api_keys.json"):
                    continue
                p = Path(dirpath) / f
                try:
                    stt = p.lstat()
                    if not stat.S_ISREG(stt.st_mode) or stt.st_size > MAX_JSON:
                        continue
                    data = json.loads(p.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                kind = _classify(data)
                if not kind:
                    continue
                rid = hashlib.sha1(str(p.resolve()).encode()).hexdigest()[:16]
                job = {}
                jp = p.parent / "job.json"
                if jp.exists():
                    job = _loads(jp.read_text(encoding="utf-8", errors="replace"), {}) or {}
                found[rid] = {"id": rid, "kind": kind, "path": p, "name": p.parent.name + "/" + p.name, "mtime": stt.st_mtime,
                              "job": job, "data": data}
    return found


def evals_list(srv) -> dict:
    runs = []
    for r in _scan_reports(srv.h).values():
        d = r["data"]
        conds = []
        if r["kind"] == "eval":
            conds = list(d["by_condition"])
        elif r["kind"] == "eval_suite":
            conds = list((d.get("manifest") or {}).get("conditions") or [])
        elif r["kind"] == "autotune":
            conds = list(d["candidates"])
        runs.append({"id": r["id"], "kind": r["kind"], "name": r["name"], "mtime": r["mtime"], "conditions": conds,
                     "job": {k: r["job"].get(k) for k in ("id", "status", "started", "finished", "repeats", "trials")} if r["job"] else None})
    runs.sort(key=lambda x: x["mtime"], reverse=True)
    return {"runs": runs[:200], "jobs": srv.evaluations.list()}


def eval_detail(srv, rid: str):
    r = _scan_reports(srv.h).get(rid)
    if not r:
        return None
    return {"id": rid, "kind": r["kind"], "name": r["name"], "mtime": r["mtime"], "data": r["data"]}


# ------------------------------------------------------------------------------ visual
def visual(srv, tid: str) -> dict:
    h = srv.h
    shots = []
    for a in h.store.task_artifacts(tid):
        a = dict(a)
        if str(a["path"]).lower().endswith(".png"):
            shots.append({"id": a["id"], "kind": a["kind"], "size": a["size"], "created": a["created"]})
    base_root = h.cfg.data_path / "visual-baselines" / re.sub(r"[^\w-]", "", tid)
    baselines = []
    if base_root.is_dir():
        for p in sorted(base_root.rglob("*.png"))[:200]:
            rel = p.relative_to(base_root).as_posix()
            baselines.append({"path": rel, "bytes": p.stat().st_size, "is_diff": p.name.endswith(".diff.png"),
                              "report": p.with_name(p.stem + ".report.html").exists()})
    return {"task": tid, "screenshots": shots, "baselines": baselines}


def visual_image(srv, tid: str, rel: str):
    base_root = (srv.h.cfg.data_path / "visual-baselines" / re.sub(r"[^\w-]", "", tid)).resolve()
    p = (base_root / rel).resolve()
    if base_root not in p.parents or p.suffix != ".png" or not p.is_file() or p.stat().st_size > 4_000_000:
        return None
    return {"path": rel, "data": base64.b64encode(p.read_bytes()).decode("ascii")}


# ------------------------------------------------------------------------------ overview
def overview(srv) -> dict:
    h = srv.h
    from . import __version__
    agents = {"roots": [], "count": 0}
    if getattr(h, "agents", None):
        rows = h.agents.a.list(limit=500)
        agents = {"count": len(rows), "active": sum(1 for r in rows if r.status in ("running", "pending", "waiting")),
                  "roots": [r.id for r in rows if r.parent_id is None][:50]}
    return {"version": __version__, "backend": getattr(h.adapter, "name", "?"), "model": h.cfg.model,
            "running_tasks": list(h.running), "pending_approvals": len(srv.approvals.list()),
            "auth_mode": getattr(srv.auth, "mode", None), "agents": agents, "event_cursor": _last_event_id(h)}


def _last_event_id(h) -> int:
    with h.store.lock:
        r = h.store.db.execute("SELECT COALESCE(MAX(id),0) AS m FROM events").fetchone()
    return int(r["m"])


# ------------------------------------------------------------------------------ dispatch
def handle_get(srv, handler, path: str, q: dict):
    h = srv.h
    try:
        if path == "/v1/dashboard/overview":
            return _ok(handler, overview(srv))
        if path == "/v1/dashboard/inference":
            return _ok(handler, inference(srv))
        if path == "/v1/dashboard/sandbox":
            return _ok(handler, sandbox(srv))
        if path == "/v1/dashboard/approvals":
            return _ok(handler, approvals(srv))
        if path == "/v1/dashboard/checkpoints":
            tid = q.get("task", [""])[0]
            if not _ID.fullmatch(tid):
                return _err(handler, 400, "task is required")
            return _ok(handler, checkpoints(srv, tid))
        if path == "/v1/dashboard/evals":
            return _ok(handler, evals_list(srv))
        m = re.fullmatch(r"/v1/dashboard/evals/(\w+)", path)
        if m:
            d = eval_detail(srv, m.group(1))
            return _ok(handler, d) if d else _err(handler, 404, "no such report")
        m = re.fullmatch(r"/v1/dashboard/tasks/(\w+)", path)
        if m:
            d = task_detail(srv, m.group(1))
            return _ok(handler, d) if d else _err(handler, 404, "no such task")
        if path == "/v1/dashboard/visual":
            tid = q.get("task", [""])[0]
            if not _ID.fullmatch(tid):
                return _err(handler, 400, "task is required")
            return _ok(handler, visual(srv, tid))
        if path == "/v1/dashboard/visual/image":
            d = visual_image(srv, q.get("task", [""])[0], q.get("path", [""])[0])
            return _ok(handler, d) if d else _err(handler, 404, "image unavailable")
        if path == "/v1/dashboard/agents/conflicts":
            root = q.get("root", [""])[0]
            if not _ID.fullmatch(root):
                return _err(handler, 400, "root is required")
            return _ok(handler, agent_conflicts(srv, root))
        m = re.fullmatch(r"/v1/dashboard/agents/(\w+)/diff", path)
        if m:
            d, e = agent_diff(srv, m.group(1))
            return _ok(handler, d) if d else _err(handler, 404, e)
    except Exception as e:      # an aggregation failure must not take the connection down
        return _err(handler, 500, f"dashboard aggregation failed: {type(e).__name__}: {e}")
    return _err(handler, 404, "not found")


def handle_post(srv, handler, path: str, body: dict):
    m = re.fullmatch(r"/v1/dashboard/agents/(\w+)/integrate", path)
    if not m:
        return _err(handler, 404, "not found")
    from .agents.model import AgentError
    resolve = body.get("resolve") if isinstance(body.get("resolve"), dict) else None
    if resolve and any(v not in ("mine", "theirs") for v in resolve.values()):
        return _err(handler, 400, "resolve values must be 'mine' or 'theirs'")
    try:
        return _ok(handler, srv.h.agents.integrate(m.group(1), resolve))
    except AgentError as e:
        return _err(handler, 409, str(e))
    except Exception as e:
        return _err(handler, 409, f"integration failed: {e}")
