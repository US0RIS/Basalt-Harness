"""Model-facing tools of the visual loop: visual_app (host provider, explicitly authorised), visual_judge (independent
vision judge), and the evidence wrapper that gives container browser_render calls the same structured report."""
from __future__ import annotations

import hashlib
import json
import uuid
from pathlib import Path

from .tools import Tool, ToolContext, ToolResult, _obj, safe_path

HERE = Path(__file__).parent


def worker_assets() -> dict:
    """Host-trusted scripts handed to the container worker (overriding anything a model might pass)."""
    return {"probe_js": (HERE / "webgl_probe.js").read_text(encoding="utf-8"),
            "diag_js": (HERE / "page_diag.js").read_text(encoding="utf-8"),
            "imgcore_src": (HERE / "imgcore.py").read_text(encoding="utf-8"),
            "checks_js": (HERE / "browser_checks.js").read_text(encoding="utf-8")}


def with_visual_evidence(impl):
    """Wrap browser_render: inject trusted probe scripts, then attach provenance['visual'] for the verifier."""
    def run(ctx: ToolContext, a: dict) -> ToolResult:
        a2 = {k: v for k, v in a.items() if k not in ("probe_js", "diag_js", "imgcore_src", "checks_js")}
        a2.update(worker_assets())
        res = impl(ctx, a2)
        try:
            vis = (res.provenance.get("profile") or {}).get("visual")
            if res.status == "ok" and vis:
                from .visual_eval import build_visual_evidence, normalize_worker
                from .visual_session import findings_from
                sha = None
                for art in res.artifacts:
                    if art.get("kind") == "browser_screenshot":
                        sha = hashlib.sha256(Path(art["path"]).read_bytes()).hexdigest()
                        break
                findings = findings_from({**{"dialogs": []}, **normalize_worker(vis)})
                res.provenance["visual"] = build_visual_evidence(findings, viewport=vis.get("viewport") or (0, 0), session=a.get("session"),
                                                                 screenshot_sha=sha, status=None, diagnosed=bool(vis.get("diagnosed")))
        except Exception as e:  # noqa: BLE001 - evidence is best effort; never break the tool result
            res.provenance["visual_error"] = f"{type(e).__name__}: {e}"
        return res
    return run


# ------------------------------------------------------------------------------ visual_app (host provider)
def _manager(ctx):
    h = ctx.svc.h
    if getattr(h, "visual_sessions", None) is None:
        from .visual_session import VisualSessions
        h.visual_sessions = VisualSessions(int(ctx.svc.cfg.web.get("max_visual_sessions", 3)))
    return h.visual_sessions


def _save_shot(ctx, png: bytes) -> dict:
    p = ctx.data_dir / "artifacts" / f"shot-{uuid.uuid4().hex}.png"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(png)
    return {"path": str(p), "mime": "image/png", "kind": "browser_screenshot"}


def t_visual_app(ctx: ToolContext, a: dict) -> ToolResult:
    cfg = ctx.svc.cfg.web if ctx.svc else {}
    if not cfg.get("enable_browser", False) or cfg.get("browser_provider", "docker") != "host":
        return ToolResult("denied", "visual_app uses the HOST browser, which is off by default. Operator opt-in: web.enable_browser=true and "
                          "web.browser_provider=\"host\" (agent-hosted local apps only). Under the default container provider use browser_render "
                          "with session/server_argv/diagnose instead.")
    if a.get("command") and a.get("op") == "start":
        # The dev server is a HOST process (the host browser must reach it), so it is never "sandboxed": it needs the
        # explicit weak-execution authorization (action class exec_unsandboxed, resolved by the approval path).
        pol = (getattr(ctx.svc.cfg, "policy", {}) or {}).get("exec_unsandboxed", "ask") if ctx.svc else "ask"
        if pol == "deny":
            return ToolResult("denied", "running a project command as an unsandboxed host process is denied by policy "
                              "(exec_unsandboxed=deny); use browser_render with server_argv (container) instead")
    from .visual_session import Baselines, VisualSession, findings_from, summarize
    mgr, name, op = _manager(ctx), a.get("session", "app"), a["op"]
    if op == "close":
        mgr.close(ctx.task_id, name)
        return ToolResult("ok", "visual session closed; dev server stopped")
    try:
        if op == "start":
            root = safe_path(ctx.workspace, a.get("project", "."))
            if not root.is_dir():
                return ToolResult("error", "project must be a directory inside the workspace")

            def factory():
                from .devserver import DevServer
                srv = DevServer(root, argv=a.get("command"), port=a.get("port"), allow_command=bool(a.get("command")),
                                ready_timeout=float(a.get("ready_timeout_s", 30)))
                srv.start()
                try:
                    s = VisualSession(executable=cfg.get("chromium_executable"), viewport=tuple(a.get("viewport", (1280, 720))))
                    s.open(srv.url + a.get("entry", "").lstrip("/"), timeout_s=float(a.get("timeout_s", 30)))
                except BaseException:
                    srv.stop()
                    raise
                return s, srv
            s = mgr.start(ctx.task_id, name, factory)
            srv = mgr.get(ctx.task_id, name)[1]
            return ToolResult("ok", f"visual session '{name}' started: {srv.url} (mode={'command' if a.get('command') else 'static'}). "
                              "Call op=step with actions/observe options; close when finished.")
        s, srv = mgr.get(ctx.task_id, name)
        out, arts, evidence = [], [], []
        if a.get("restart_server") and srv is not None and srv.argv:
            srv.stop(); srv.start()
            s.open(srv.url + a.get("entry", "").lstrip("/"))
        elif a.get("reload"):
            s.act([{"kind": "reload"}])
        if a.get("actions"):
            res = s.act(a["actions"], timeout_s=float(a.get("timeout_s", 10)))
            out.append("actions: " + json.dumps(res)[:3000])
        d = s.diagnose(canvas=True, aria=bool(a.get("aria"))) if a.get("diagnose", True) else None
        findings = d["findings"] if d else []
        shots = []
        if a.get("viewports"):
            for r in s.responsive(a["viewports"], diag=True, screenshots=a.get("screenshot", True)):
                lay = [{"id": i["rule"], "category": "layout", "severity": i["severity"], "detail": f"{i['selector']}: {i['detail']}"} for i in r["layout"]]
                shots.append((r["name"], tuple(r["viewport"]), r.get("png"), lay))
            out.append("responsive: " + "; ".join(f"{n}: {sum(1 for f in l if f['severity'] == 'error')} layout error(s)" for n, _, _, l in shots))
        elif a.get("screenshot", True):
            shots.append(("current", s.viewport, s.screenshot(full_page=bool(a.get("full_page")), selector=a.get("selector")), []))
        base = Baselines(ctx.data_dir / "visual-baselines" / ctx.task_id) if a.get("baseline") else None
        for label, vp, png, lay in shots:
            if png:
                arts.append(_save_shot(ctx, png))
                if base:
                    b = a["baseline"]
                    r = base.check(b["name"], vp, png, accept=bool(b.get("accept")), tolerance=int(b.get("tolerance", 8)),
                                   masks=b.get("masks", []), region=b.get("region"))
                    out.append(f"baseline[{label} {vp[0]}x{vp[1]}]: {r['verdict']}"
                               + (f" changed={r.get('changed_fraction', 0):.4f} ssim={r.get('ssim', 0):.4f} bbox={r.get('bbox')} (a difference is not automatically a defect: compare against the intended change)" if "ssim" in r else ""))
            evidence.append({"rendered": bool(png), "screenshot_sha": hashlib.sha256(png).hexdigest() if png else None, "viewport": list(vp),
                             "session": name, "diagnosed": d is not None, "findings": (findings + lay)[:60], "status": 200,
                             "summary": summarize(findings + lay)})
        p = None
        if a.get("profile_ms"):
            p = s.profile(int(a["profile_ms"]))
            out.append("profile: " + json.dumps({"fps": p["page"]["fps"], "frame_ms": p["page"]["frame_ms"], "long_tasks": p["page"]["long_tasks"],
                                                 "heap": p["page"]["js_heap"], "load": p["page"]["load"], "webgl": p["page"]["webgl"],
                                                 "cdp": p["cdp_delta"]}, default=str)[:2500])
        if d:
            err = [f for f in findings if f["severity"] == "error"]
            out.insert(0, f"{d['url']} viewport={d['viewport']} findings: {len(err)} error(s), {sum(1 for f in findings if f['severity'] == 'warn')} warning(s)")
            for f in findings[:25]:
                out.append(f"  [{f['severity']}] {f['category']}/{f['id']}: {f['detail']}")
            if d["webgl"]:
                w = d["webgl"]
                out.append(f"webgl: contexts={w['webgl_contexts']} lost={w['context_lost']} gl={w['gl_counters']} live={w['live_objects']} three={w['three_revision']} renderers={w['three_renderers']}")
            if d["canvas"]:
                out.append("canvas: " + json.dumps([{k: c[k] for k in ("index", "blank", "luma_std") if k in c} for c in d["canvas"]]))
        if srv is not None and not srv.alive():
            out.append("DEV SERVER EXITED: " + srv.logs()[-800:])
        elif srv is not None and srv.argv and d and d["findings"]:
            out.append("server log tail: " + srv.logs()[-300:])
        if a.get("text"):
            out.append("page text: " + s.text(3000))
        if a.get("aria") and d:
            out.append("accessibility tree:\n" + d.get("aria_tree", "")[:4000])
        from .development_evidence import browser_observation
        observed = browser_observation("host-app",(d or {}).get("console",{}).get("tail"),
                                      [e.get("message","") for e in (d or {}).get("exceptions",[])],
                                      p,viewport=s.viewport,session=name,duration_ms=a.get("profile_ms"),
                                      scenario=a.get("scenario"))
        return ToolResult("ok", "\n".join(out), artifacts=arts, untrusted=True,
                          provenance={"visual": evidence, "profile":p, "browser_observation":observed,
                                      "browser_isolation": "host chromium; origin-confined; operator-authorised"})
    except Exception as e:  # noqa: BLE001
        return ToolResult("error", f"visual_app {op} failed: {type(e).__name__}: {e}")


# ------------------------------------------------------------------------------ visual_judge
def t_visual_judge(ctx: ToolContext, a: dict) -> ToolResult:
    from .visual import read_screenshot
    from .visual_eval import judge
    h = ctx.svc.h
    row = ctx.store.task(ctx.task_id)
    objective = (row["request"] if row else "") or ""
    imgs = []
    try:
        for aid in a["images"][:4]:
            imgs.append((f"screenshot {aid}", read_screenshot(ctx.store, ctx.task_id, aid)))
    except (ValueError, OSError) as e:
        return ToolResult("error", f"screenshot unavailable: {e}")
    role = next((h.roles[n] for n in ("vision", "verification", "reviewer", "solver") if n in h.roles and h.roles[n].adapter.supports_vision()), None)
    if role is None:
        return ToolResult("denied", "no role advertises image support; configure roles.vision (e.g. a local vision model with vision:true)")

    def chat(messages):
        r = h.inference_gate.chat(role.adapter, messages, cancel=ctx.cancel, role=role.name, owner=ctx.task_id,
                                  sampling=role.sampling, think=False, model=role.model, max_tokens=1500)
        return r.content
    try:
        j = judge(chat, objective, imgs)
    except Exception as e:  # noqa: BLE001
        return ToolResult("error", f"judge failed: {type(e).__name__}: {e}")
    j["judge_role"] = role.name
    j["independence"] = "separate-role" if role.name != "solver" else "same-model-fresh-context"
    lines = [f"independent visual judge ({role.name}, {j['independence']}): overall {j['overall']:.2f}/5 passed={j['passed']}",
             "scores: " + json.dumps(j["scores"])]
    lines += [f"defect [{d.get('severity')}]: {d.get('description')} ({d.get('where', '')})" for d in j["defects"][:8]]
    return ToolResult("ok", "\n".join(lines) + "\nThis is model judgement, not proof; fix defects and re-render.", untrusted=True,
                      provenance={"visual_judge": j})


def t_visual_perf_compare(ctx, a):
    """Read two already-recorded observations from the same task."""
    from .development_evidence import compare_profiles
    try:
        rows = {r["id"]: r for r in ctx.store.task_tool_calls(ctx.task_id)}
        before, after = rows.get(a["before_call"]), rows.get(a["after_call"])
        if not before or not after or before["status"]!="ok" or after["status"]!="ok":
            raise ValueError("both observations must be successful tool calls in this task")
        if before["id"]==after["id"] or before["started"]>=after["started"]:
            raise ValueError("select distinct observations in chronological order")
        def observation(r):
            return json.loads(r["provenance"] or "{}").get("browser_observation") or {}
        result=compare_profiles(observation(before),observation(after),a["metric"],a.get("minimum_improvement_pct",0))
        return ToolResult("ok" if result["status"]=="compared" else "partial",json.dumps(result),untrusted=True,
                          provenance={"performance_comparison":result})
    except (ValueError,KeyError,TypeError) as e:
        return ToolResult("error",str(e))


def visual_tools() -> list[Tool]:
    S = {"type": "string"}
    act = {"type": "array", "items": {"type": "object", "properties": {"kind": S, "selector": S, "value": {}, "x": {"type": "number"}, "y": {"type": "number"},
                                                                       "to": S, "text": S, "ms": {"type": "integer"}, "expression": S, "path": {"type": "array"}},
                                     "required": ["kind"]}}
    return [
        Tool("visual_app", "Host-browser development loop for an app in the workspace (operator opt-in). op=start launches the project (static server, or your "
             "own command with PORT/HOST env) and opens it; op=step performs actions (click/dblclick/type/fill/press/key_down/key_up/hold_key/scroll/hover/drag/"
             "wait_for/evaluate/select/navigate/reload/viewport/new_tab...) then observes: screenshot (delivered as an image), console errors, exceptions, failed "
             "requests, layout/overflow/overlap/contrast/accessibility findings, canvas blank detection, WebGL/Three.js stats, optional responsive viewports "
             "(mobile/tablet/desktop), profile_ms (FPS, long tasks, heap, load), baseline regression. op=close stops everything.",
             _obj({"op": {"type": "string", "enum": ["start", "step", "close"]}, "session": S, "project": S, "entry": S, "command": {"type": "array", "items": S},
                   "port": {"type": "integer"}, "viewport": {"type": "array"}, "ready_timeout_s": {"type": "number"}, "timeout_s": {"type": "number"},
                   "actions": act, "reload": {"type": "boolean"}, "restart_server": {"type": "boolean"}, "screenshot": {"type": "boolean"}, "full_page": {"type": "boolean"},
                   "selector": S, "viewports": {"type": "array", "items": S}, "diagnose": {"type": "boolean"}, "aria": {"type": "boolean"}, "text": {"type": "boolean"},
                   "profile_ms": {"type": "integer", "minimum": 200, "maximum": 8000},
                   "scenario": {"type":"string","maxLength":200},
                   "baseline": {"type": "object", "properties": {"name": S, "accept": {"type": "boolean"}, "tolerance": {"type": "integer"}, "masks": {"type": "array"},
                                                                  "region": {"type": "array"}}, "required": ["name"]}}, ["op"]),
             t_visual_app, lambda c, a: "exec_unsandboxed" if a.get("command") else "network"),
        Tool("visual_perf_compare", "Compare two successful browser-profile tool-call IDs from this task. Capture matched provider, viewport, sample duration and explicit scenario before/after. Page measurements are not proof of visual correctness.",
             _obj({"before_call":S,"after_call":S,"metric":S,"minimum_improvement_pct":{"type":"number","minimum":0,"maximum":100}},
                  ["before_call","after_call","metric"]), t_visual_perf_compare, lambda c,a:"read"),
        Tool("visual_judge", "Ask an INDEPENDENT vision judge (fresh context; sees only the task objective and the screenshots, never your claims) to score "
             "screenshots by artifact ID against a rubric. Use after rendering; treat defects as work items. Model judgement, not proof.",
             _obj({"images": {"type": "array", "items": S}}, ["images"]), t_visual_judge, lambda c, a: "read"),
    ]
