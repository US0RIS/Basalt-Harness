"""P2 extensions with honest status reporting.

Status values:
  functional            implemented and exercised by this repository's tests on the build machine
  functional-unverified implemented against the library/service API but not exercised here (dependency absent)
  interface-only        an extension point exists; the capability itself is NOT implemented
  unavailable           implemented, but a required library/service is missing on this host (reason given)
"""
from __future__ import annotations

import importlib.util
import json
import time
import urllib.parse

from .tools import Tool, ToolContext, ToolResult, _obj, safe_path


def _has(mod: str) -> bool:
    return importlib.util.find_spec(mod) is not None


# ------------------------------------------------------------------------------ browser automation (Playwright)
def _t_browser_render_impl(ctx: ToolContext, a: dict) -> ToolResult:
    """Fresh, explicitly authorized browser session; all HTTP(S) requests use pinned transport."""
    import shutil
    import uuid
    from pathlib import Path
    from .web import FetchError, injection_flags, resolve_safe
    from .browser_transport import fetch_resource
    cfg = ctx.svc.cfg.web if ctx.svc else {}
    allow = cfg.get("allow_hosts", [])
    if a.get("session_action") in ("continue","close"):
        if not cfg.get("enable_browser",False) or cfg.get("browser_provider","docker")!="docker":return ToolResult("denied","Persistent sessions require the enabled container browser provider")
        from .browser_container import render_container
        return render_container(ctx,a,None,cfg)
    if a.get("session_action") and cfg.get("browser_provider","docker")!="docker":return ToolResult("denied","Persistent sessions require the container browser provider")
    preview = a.get("project")
    preview_root = None
    if preview is not None:
        from .visual import PREVIEW_HOST, preview_resource
        if not cfg.get("enable_browser", False):
            return ToolResult("denied", "Workspace browser preview requires explicit web.enable_browser=true")
        preview_root = safe_path(ctx.workspace, preview)
        if preview_root == ctx.workspace.resolve() or not preview_root.is_dir():
            return ToolResult("error", "Choose a dedicated project subdirectory, not the workspace root")
        if cfg.get("browser_provider", "docker") == "docker":
            from .browser_container import render_container
            return render_container(ctx,a,preview_root,cfg)
        if cfg.get("browser_provider") != "host":
            return ToolResult("denied", "Unknown browser provider")
        from urllib.parse import quote
        url = 'https://' + PREVIEW_HOST + '/' + quote(a.get('entry', 'index.html'), safe='/')
    else:
        url = a.get("url", "")
        if ctx.svc and cfg.get("browser_provider", "docker") == "docker":
            if not cfg.get("enable_browser", False):
                return ToolResult("denied", "Browser requires explicit web.enable_browser=true")
            from .browser_container import render_container
            return render_container(ctx,a,None,cfg)
        if ctx.svc and cfg.get("browser_provider") != "host":
            return ToolResult("denied", "Unknown browser provider")
    if a.get("server_argv"):
        return ToolResult("denied", "Application server launch requires networkless browser container")
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        return ToolResult("error", "host browser automation needs Playwright and Chromium")
    u = urllib.parse.urlsplit(url)
    if u.scheme not in ("http", "https") or not u.hostname or u.username or u.password:
        return ToolResult("error", "only credential-free http/https URLs")
    try:
        if preview_root is None: resolve_safe(u.hostname, u.port or (443 if u.scheme == "https" else 80), allow)
    except (FetchError, OSError, ValueError) as e:
        return ToolResult("error", str(e))
    if not cfg.get("enable_browser", False) and u.hostname.lower() not in [h.lower() for h in allow]:
        return ToolResult("denied", "Browser requires explicit operator opt-in: web.enable_browser=true; not OS-isolated")
    # Local inspection is separately authorized by exact origin. Legacy allow_hosts permits the initial host only.
    local_origin = (u.scheme, u.hostname.lower(), u.port or (443 if u.scheme == "https" else 80))
    local = u.hostname.lower() in [h.lower() for h in allow]
    blocked, errors, console, requests = [], [], [], []
    total = 0
    deadline = time.monotonic() + min(float(a.get("timeout_s", 20)), ctx.timeout_s)
    def guard(route):
        nonlocal total
        rq = route.request
        try:
            target = urllib.parse.urlsplit(rq.url)
            origin = (target.scheme, (target.hostname or "").lower(), target.port or (443 if target.scheme == "https" else 80))
            if time.monotonic() >= deadline or len(requests) >= 200 or total >= 32_000_000:
                raise FetchError("browser request budget exhausted")
            # The initial explicit private origin cannot be used to authorize a different private origin or port.
            permitted = [u.hostname] if local and origin == local_origin else []
            if preview_root is not None:
                status, headers, body = preview_resource(preview_root, rq.url, rq.method)
            else:
                status, headers, body = fetch_resource(rq.url, rq.method, rq.headers, permitted,
                                                   timeout=max(0.1, min(10, deadline-time.monotonic())),
                                                   max_bytes=min(8_000_000, 32_000_000-total))
            total += len(body)
            requests.append({"url": rq.url, "status": status, "bytes": len(body)})
            route.fulfill(status=status, headers=headers, body=body)
        except Exception as e:
            blocked.append(f"{rq.url}: {e}")
            route.abort()
    shot = None
    profile = {}
    try:
        with sync_playwright() as p:
            executable = cfg.get("chromium_executable") or (None if Path(p.chromium.executable_path).exists() else shutil.which("chromium"))
            # Defense in depth only. A browser exploit is outside these guarantees.
            b = p.chromium.launch(headless=True, executable_path=executable, proxy={"server":"http://127.0.0.1:1", "bypass":"<-loopback>"},
                                  args=["--disable-quic", "--disable-background-networking", "--force-webrtc-ip-handling-policy=disable_non_proxied_udp"])
            try:
                bc = b.new_context(java_script_enabled=True, accept_downloads=False, service_workers="block",
                                   viewport={"width": min(1920, max(320, int(a.get("width", 1280)))),
                                             "height": min(1200, max(240, int(a.get("height", 720))))})
                bc.route("**/*", guard)
                if not hasattr(bc, "route_web_socket"):
                    return ToolResult("error", "Playwright >=1.48 required to block WebSockets")
                bc.route_web_socket("**/*", lambda ws: ws.close())
                page = bc.new_page()
                page.on("console", lambda msg: console.append(msg.text[:500]) if len(console)<100 else None)
                page.on("pageerror", lambda exc: errors.append(str(exc)[:500]) if len(errors)<100 else None)
                page.set_default_timeout(max(100, min(10000, (deadline-time.monotonic())*1000)))
                page.goto(url, timeout=max(100, (deadline-time.monotonic())*1000), wait_until="domcontentloaded")
                for action in a.get("actions", [])[:20]:
                    if time.monotonic() >= deadline:
                        raise TimeoutError("browser action budget exhausted")
                    page.set_default_timeout(max(100, min(10000, (deadline-time.monotonic())*1000)))
                    kind = action.get("kind")
                    if kind == "click": page.locator(action["selector"]).click()
                    elif kind == "fill": page.locator(action["selector"]).fill(action["value"])
                    elif kind == "press": page.keyboard.press(action["value"])
                    elif kind == "scroll": page.mouse.wheel(0, int(action["value"]))
                    elif kind == "hover": page.locator(action["selector"]).hover()
                    elif kind == "drag": page.locator(action["selector"]).drag_to(page.locator(action["value"]))
                    else: raise ValueError(f"unsupported browser action: {kind}")
                if a.get("wait_ms"):
                    page.wait_for_timeout(min(int(a["wait_ms"]), 10000, max(0,(deadline-time.monotonic())*1000)))
                title, text = page.title(), page.inner_text("body")
                if a.get("profile"):
                    profile = page.evaluate("""async () => {
                        const frames=[]; let prev=performance.now();
                        for(let i=0;i<30;i++) {await new Promise(r=>requestAnimationFrame(r)); const n=performance.now(); frames.push(n-prev); prev=n;}
                        frames.sort((a,b)=>a-b);
                        const nav=performance.getEntriesByType('navigation')[0];
                        const renderer=window.__basaltRenderer;
                        return {frame_ms:frames, median_frame_ms:frames[15], p95_frame_ms:frames[28],
                          sample_fps:1000*30/frames.reduce((a,b)=>a+b,0),
                          navigation_ms:nav?.domContentLoadedEventEnd??null,
                          resources:performance.getEntriesByType('resource').length,
                          viewport:{w:innerWidth,h:innerHeight}, document:{w:document.documentElement.scrollWidth,h:document.documentElement.scrollHeight},
                          renderer:renderer?.info?{render:renderer.info.render,memory:renderer.info.memory}:null};
                    }""")
                if a.get("checks"):
                    profile["checks"] = []
                    for check in a["checks"][:40]:
                        kind = check["kind"]
                        if kind in ("color", "spacing"):
                            profile["checks"].append(page.evaluate(a["checks_js"], check))
                            continue
                        loc = page.locator(check["selector"])
                        if kind == "visible": actual = loc.first.is_visible()
                        elif kind == "count": actual = loc.count()
                        elif kind == "text": actual = loc.first.inner_text()
                        elif kind == "value": actual = loc.first.input_value()
                        elif kind == "attribute": actual = loc.first.get_attribute(check["attribute"])
                        else: raise ValueError(f"unknown browser check {kind}")
                        profile["checks"].append({"kind": kind, "selector": check["selector"], "actual": actual,
                                                  "expected": check["expected"], "pass": actual == check["expected"]})
                if a.get("accessibility"):
                    profile['accessibility_snapshot'] = page.locator('body').aria_snapshot(timeout=3000)[:16000]
                if a.get("screenshot"):
                    out = ctx.data_dir / "artifacts" / f"shot-{uuid.uuid4().hex}.png"
                    out.parent.mkdir(parents=True, exist_ok=True)
                    if a.get("selector"):
                        page.locator(a["selector"]).screenshot(path=str(out), timeout=max(100,(deadline-time.monotonic())*1000))
                    else:
                        page.screenshot(path=str(out), full_page=bool(a.get("full_page")), timeout=max(100,(deadline-time.monotonic())*1000))
                    shot = str(out)
            finally:
                b.close()
    except Exception as e:
        return ToolResult("error", f"browser unavailable or render failed: {type(e).__name__}: {e}; blocked={blocked[:3]}")
    eid = ctx.store.add_evidence(ctx.task_id, "web-rendered", url, text, "untrusted")
    flags = injection_flags(text)
    head = f"[evidence {eid}] {title}\nurl: {url} (rendered with JavaScript)" + (f"\nscreenshot: {shot}" if shot else "")
    if blocked: head += f"\nblocked {len(blocked)} request(s): {blocked[:3]}"
    if errors: head += f"\nJavaScript errors: {errors[:20]}"
    if console: head += f"\nConsole: {console[:20]}"
    if profile: head += "\nBrowser measurements (page-reported, not trusted verification): " + json.dumps(profile)
    if flags: head += f"\nWARNING: possible prompt-injection text: {flags}"
    from .development_evidence import browser_observation
    observed = browser_observation("host-render",console,errors,profile,
                                   viewport=(profile.get("viewport",{}).get("w"),profile.get("viewport",{}).get("h")),
                                   duration_ms=None,scenario=a.get("scenario"))
    return ToolResult("ok", head + "\n\n" + text[:int(a.get("max_chars",12000))], untrusted=True,
                      artifacts=[{"path":shot,"mime":"image/png","kind":"browser_screenshot"}] if shot else [],
                      provenance={"url":url,"evidence":eid,"requests":requests,"profile":profile,"browser_observation":observed,"browser_isolation":"pinned transport; not OS isolated"})


# ------------------------------------------------------------------------------ documents
def t_doc_create(ctx: ToolContext, a: dict) -> ToolResult:
    """Create md/html/txt/csv/json natively, docx via python-docx, xlsx via openpyxl. Re-opens the file to validate."""
    p = safe_path(ctx.workspace, a["path"])
    fmt = a.get("format") or p.suffix.lstrip(".").lower()
    if p.exists():
        return ToolResult("error", f"{a['path']} exists; choose a new name (documents are never silently overwritten)")
    p.parent.mkdir(parents=True, exist_ok=True)
    content = a.get("content", "")
    rows = a.get("rows")
    try:
        if fmt in ("md", "txt"):
            p.write_text(content, encoding="utf-8")
        elif fmt == "html":
            import html as _h
            body = content if a.get("raw_html") else "".join(
                f"<h{min(6, len(l) - len(l.lstrip('#')))}>{_h.escape(l.lstrip('# '))}</h{min(6, len(l) - len(l.lstrip('#')))}>"
                if l.startswith("#") else f"<p>{_h.escape(l)}</p>" for l in content.splitlines() if l.strip())
            p.write_text(f"<!doctype html><html><head><meta charset='utf-8'><title>{_h.escape(a.get('title', p.stem))}"
                         f"</title></head><body>{body}</body></html>", encoding="utf-8")
        elif fmt == "csv":
            import csv
            with open(p, "w", newline="", encoding="utf-8") as f:
                csv.writer(f).writerows(rows or [])
        elif fmt == "json":
            p.write_text(json.dumps(a.get("data", rows), indent=2), encoding="utf-8")
        elif fmt == "docx":
            import docx
            d = docx.Document()
            for line in content.splitlines():
                if line.startswith("#"):
                    lvl = len(line) - len(line.lstrip("#"))
                    d.add_heading(line.lstrip("# "), level=min(lvl, 4))
                elif line.startswith(("- ", "* ")):
                    d.add_paragraph(line[2:], style="List Bullet")
                elif line.strip():
                    d.add_paragraph(line)
            d.save(str(p))
            check = docx.Document(str(p))
            n = len(check.paragraphs)
        elif fmt == "xlsx":
            import openpyxl
            wb = openpyxl.Workbook()
            ws = wb.active
            for r in rows or []:
                ws.append(r)
            wb.save(str(p))
            n = openpyxl.load_workbook(str(p)).active.max_row
        else:
            return ToolResult("error", f"unsupported format {fmt!r} (md, txt, html, csv, json, docx, xlsx)")
    except ImportError as e:
        return ToolResult("error", f"{fmt} support needs an optional package: {e}")
    from .store import sha256
    data = p.read_bytes()
    h = sha256(data)
    ctx.store.record_file_artifact(ctx.task_id, p, h, len(data))
    extra = f", {n} paragraphs/rows re-read" if fmt in ("docx", "xlsx") else ""
    return ToolResult("ok", f"created {a['path']} ({len(data)} bytes, sha256 {h[:12]}{extra})",
                      artifacts=[{"path": str(p), "size": len(data), "sha256": h}])


# ------------------------------------------------------------------------------ speech
def t_transcribe(ctx: ToolContext, a: dict) -> ToolResult:
    p = safe_path(ctx.workspace, a["path"])
    try:
        from faster_whisper import WhisperModel
    except ImportError:
        return ToolResult("error", "speech recognition needs `pip install faster-whisper`")
    model = WhisperModel(a.get("model", "small"), device=a.get("device", "auto"))
    segs, info = model.transcribe(str(p), language=a.get("language"))
    lines = [f"[{s.start:7.2f}-{s.end:7.2f}] {s.text.strip()}" for s in segs]
    return ToolResult("ok", f"language={info.language} p={info.language_probability:.2f}\n" + "\n".join(lines), untrusted=True)


# ------------------------------------------------------------------------------ image generation (ComfyUI)
def t_comfyui(ctx: ToolContext, a: dict) -> ToolResult:
    """Queue a ComfyUI API-format workflow and wait for outputs. ComfyUI must be running (default 127.0.0.1:8188)."""
    from .web import FetchError, safe_fetch
    base = a.get("base_url", "http://127.0.0.1:8188").rstrip("/")
    host = urllib.parse.urlsplit(base).hostname or ""
    try:
        wf = json.loads(safe_path(ctx.workspace, a["workflow_path"]).read_text(encoding="utf-8"))
        r = safe_fetch(base + "/prompt", method="POST", body=json.dumps({"prompt": wf}).encode(),
                       headers={"Content-Type": "application/json"}, allow_hosts=[host])
        pid = json.loads(r.body)["prompt_id"]
        deadline = time.time() + float(a.get("timeout_s", 300))
        while time.time() < deadline:
            hist = json.loads(safe_fetch(f"{base}/history/{pid}", allow_hosts=[host]).body)
            if pid in hist:
                outs = [img["filename"] for node in hist[pid]["outputs"].values() for img in node.get("images", [])]
                return ToolResult("ok", f"ComfyUI produced: {outs} (in ComfyUI's output folder)")
            time.sleep(1.5)
        return ToolResult("timeout", f"ComfyUI prompt {pid} did not finish in time")
    except (FetchError, KeyError, json.JSONDecodeError, OSError) as e:
        return ToolResult("error", f"ComfyUI call failed: {e}")


def t_browser_render(ctx: ToolContext, a: dict) -> ToolResult:
    from .visual_tools import with_visual_evidence
    return with_visual_evidence(_t_browser_render_impl)(ctx, a)


def t_visual_compare(ctx, a):
    import uuid
    from .visual import compare_png, read_screenshot
    try:
        metrics, diff = compare_png(read_screenshot(ctx.store,ctx.task_id,a['before']),read_screenshot(ctx.store,ctx.task_id,a['after']),tolerance=a.get('tolerance',0),masks=a.get('masks',[]),region=a.get('region'))
        artifacts=[]
        if diff:
            p=ctx.data_dir/'artifacts'/('shot-'+uuid.uuid4().hex+'.png'); p.write_bytes(diff)
            artifacts=[{'path':str(p),'mime':'image/png','kind':'browser_screenshot'}]
        return ToolResult('ok',json.dumps(metrics)+"; differences are not automatically defects",artifacts=artifacts)
    except Exception as e: return ToolResult('error',str(e))


def t_visual_crop(ctx,a):
    import uuid
    from .visual import read_screenshot, transform_png
    try:
        data=transform_png(read_screenshot(ctx.store,ctx.task_id,a['image']),region=a.get('region'),max_side=a.get('max_side'))
        p=ctx.data_dir/'artifacts'/('shot-'+uuid.uuid4().hex+'.png'); p.write_bytes(data)
        return ToolResult('ok','Transformed screenshot',artifacts=[{'path':str(p),'mime':'image/png','kind':'browser_screenshot'}])
    except Exception as e: return ToolResult('error',str(e))


def t_visual_tile(ctx, a):
    import uuid
    from .visual import read_screenshot, tile_png
    try:
        tiles = tile_png(read_screenshot(ctx.store, ctx.task_id, a["image"]),
                         columns=a.get("columns", 2), rows=a.get("rows", 2),
                         overlap=a.get("overlap", 0), max_side=a.get("max_side"))
        artifacts, labels = [], []
        root = ctx.data_dir / "artifacts"
        root.mkdir(parents=True, exist_ok=True)
        for index, (box, png) in enumerate(tiles, 1):
            path = root / ("shot-" + uuid.uuid4().hex + ".png")
            path.write_bytes(png)
            artifacts.append({"path": str(path), "mime": "image/png", "kind": "browser_screenshot",
                              "region": list(box)})
            labels.append(f"Tile {index}: source region {list(box)}")
        return ToolResult("ok", "\n".join(labels), artifacts=artifacts)
    except Exception as e:
        return ToolResult("error", str(e))


def extension_tools() -> list[Tool]:
    S = {"type": "string"}
    out = [Tool("doc_create", "Create a document: md, txt, html, csv, json, docx or xlsx (rows = list of lists). "
                "Validated by re-opening it.", _obj({"path": S, "format": S, "content": S, "title": S,
                                                     "rows": {"type": "array"}, "data": {}, "raw_html": {"type": "boolean"}},
                                                    ["path"]), t_doc_create, lambda c, a: "write", side_effect=True)]
    if _has("PIL"):
        out.extend([Tool("visual_compare", "Compare task screenshot artifact IDs; optional masks and tolerance; returns pixel diff image", _obj({"before":S,"after":S,"tolerance":{"type":"integer"},"masks":{"type":"array"},"region":{"type":"array"}},["before","after"]),t_visual_compare,lambda c,a:"read"), Tool("visual_crop", "Crop or resize a task screenshot artifact by ID",_obj({"image":S,"region":{"type":"array"},"max_side":{"type":"integer"}},["image"]),t_visual_crop,lambda c,a:"read")])
        out.append(Tool("visual_tile", "Split a task screenshot into up to four ordered image tiles, with source coordinates and optional overlap or resizing.",
                        _obj({"image": S, "columns": {"type": "integer", "minimum": 1, "maximum": 4},
                              "rows": {"type": "integer", "minimum": 1, "maximum": 4},
                              "overlap": {"type": "integer", "minimum": 0},
                              "max_side": {"type": "integer", "minimum": 16, "maximum": 4096}}, ["image"]),
                        t_visual_tile, lambda c, a: "read"))
    # Docker preview does not require Playwright on the host.
    out.append(Tool("browser_render", "Render a JavaScript page in a headless browser and return its visible text "
                        "(pinned HTTP transport). Or specify project and entry for offline workspace preview (no external requests). Use screenshot=true for visual model input; profile=true for frame timing. Start a persistent container context with session=name, session_action=start; continue with the same name and actions only; close explicitly. Local checks assert DOM text/value/visibility/count/attribute, computed CSS color (property), and uniform pixel spacing (axis, tolerance). diagnose=true adds console/exception/failed-request/layout/accessibility/canvas-blank/WebGL findings; perf_ms samples FPS and long tasks. Actions also support type, wait_for, evaluate, click_at, drag_xy, key_down, key_up.",
                        _obj({"scenario": {"type": "string", "maxLength": 200}, "url": S, "project":S, "entry":S, "session":S, "session_action":{"type":"string","enum":["start","continue","close"]}, "reload":{"type":"boolean"}, "checks":{"type":"array","items":{"type":"object","properties":{"selector":S,"kind":{"type":"string","enum":["visible","count","text","value","attribute","color","spacing"]},"attribute":S,"property":S,"axis":{"type":"string","enum":["x","y"]},"tolerance":{"type":"number","minimum":0},"expected":{}},"required":["selector","kind","expected"]}}, "profile":{"type":"boolean"}, "diagnose":{"type":"boolean"}, "perf_ms":{"type":"integer","minimum":200,"maximum":8000}, "accessibility":{"type":"boolean"}, "dom":{"type":"boolean"}, "server_argv":{"type":"array","items":S}, "server_port":{"type":"integer","minimum":1024,"maximum":65535}, "screenshot": {"type": "boolean"}, "wait_ms": {"type": "integer", "minimum": 0},
                              "timeout_s": {"type": "number", "minimum": 1, "maximum": 120},
                              "max_chars": {"type": "integer", "minimum": 500, "maximum": 200000},
                              "width": {"type":"integer"}, "height":{"type":"integer"},
                              "full_page":{"type":"boolean"}, "selector":S,
                              "actions":{"type":"array", "items":{"type":"object", "properties":{"kind":S,"selector":S,"value":{}},"required":["kind"]}}}, []),
                        t_browser_render, lambda c, a: "exec" if a.get("server_argv") else "network"))
    from .visual_tools import visual_tools
    out.extend(visual_tools())
    if _has("faster_whisper"):
        out.append(Tool("transcribe", "Transcribe a workspace audio/video file with faster-whisper (local).",
                        _obj({"path": S, "model": S, "language": S, "device": S}, ["path"]), t_transcribe,
                        lambda c, a: "read"))
    out.append(Tool("comfyui_generate", "Run a ComfyUI API-format workflow JSON from the workspace on a local ComfyUI.",
                    _obj({"workflow_path": S, "base_url": S, "timeout_s": {"type": "number"}}, ["workflow_path"]),
                    t_comfyui, lambda c, a: "external", side_effect=True))
    return out


CATALOG = [
    ("browser automation", "browser_render (Playwright)", lambda: "functional-unverified (Chromium and operator opt-in required)" if _has("playwright") else
     "unavailable: pip install playwright && playwright install chromium"),
    ("document generation", "doc_create md/html/csv/json/docx/xlsx", lambda: "functional" if _has("docx") and _has("openpyxl")
     else "functional for md/html/csv/json; docx/xlsx need python-docx/openpyxl"),
    ("PDF/document ingestion", "doc_ingest/web_fetch via pypdf", lambda: "functional" if _has("pypdf") else
     "unavailable: pip install pypdf"),
    ("speech recognition", "transcribe (faster-whisper)", lambda: "functional-unverified" if _has("faster_whisper") else
     "unavailable: pip install faster-whisper (code path not exercised on the build machine)"),
    ("image generation", "comfyui_generate (ComfyUI HTTP API)", lambda: "functional-unverified (needs a running ComfyUI)"),
    ("knowledge graph", "kg_add / kg_query (SQLite triples)", lambda: "functional (basic triple store, no reasoning)"),
    ("specialized model routing", "roles (solver/planner/reviewer/summarizer/classifier per backend)", lambda: "functional"),
    ("distributed inference", "remote backends per role over HTTP", lambda: "functional-unverified (any reachable "
     "OpenAI/Ollama endpoint; no sharding or KV transfer)"),
    ("multi-machine execution", "job queue", lambda: "interface-only: workers must share one SQLite file on one machine"),
    ("multimodal models", "native screenshot payloads and optional vision specialist", lambda: "implemented; live-model validation required"),
    ("desktop computer control", "-", lambda: "interface-only: not implemented (needs per-app permission design)"),
    ("speech synthesis", "-", lambda: "interface-only: not implemented"),
    ("interactive artifacts", "doc_create html", lambda: "partial: static HTML only"),
    ("compressed knowledge library", "-", lambda: "interface-only: retrieval stores plain text"),
    ("automated scientific experimentation", "-", lambda: "interface-only"),
    ("fine-tuning / adapters / distillation", "-", lambda: "interface-only: out of scope for an inference harness so far"),
    ("prompt optimization", "-", lambda: "interface-only: eval harness exists, no optimizer loop"),
    ("automated benchmark generation", "evals.GENERATORS (seeded task generators)", lambda: "functional (9 families)"),
    ("model comparison", "eval --model / raw vs harness conditions", lambda: "functional"),
    ("experimental reasoning architectures", "strategies (reframe/restart/best-of-N)", lambda: "partial"),
]


def status() -> list[dict]:
    return [{"category": c, "implementation": impl, "status": f()} for c, impl, f in CATALOG]
