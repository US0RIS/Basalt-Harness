"""Persistent browser session for the render -> inspect -> interact -> diagnose loop (host Chromium).

SECURITY: this is the HOST provider. It is only reachable through tools when the operator set
web.browser_provider="host" (explicit authorization for agent-hosted local apps). The default provider remains the
networkless container (browser_container.py / browser_worker.py, which run the same probe + diagnostics scripts).
Even on the host, requests are confined to the app origin(s) given to open(); every other http(s)/ws request is
aborted and reported, and the browser is started with a dead proxy for non-loopback traffic.

Playwright's sync API is thread-affine, so a session owns one thread and marshals every call onto it.
"""
from __future__ import annotations

import json
import queue
import threading
import time
import urllib.parse
from pathlib import Path

from . import imgcore
from .vision import MAX_BYTES, MAX_PIXELS, png_info

HERE = Path(__file__).parent
PROBE_JS = (HERE / "webgl_probe.js").read_text(encoding="utf-8")
DIAG_JS = (HERE / "page_diag.js").read_text(encoding="utf-8")

VIEWPORTS = {"mobile": (375, 667), "tablet": (768, 1024), "desktop": (1280, 720), "wide": (1920, 1080)}
MAX_EVAL_CHARS = 20_000


def _clamp_viewport(w, h):
    return max(200, min(3840, int(w))), max(200, min(2400, int(h)))


class SessionError(Exception):
    pass


class VisualSession:
    def __init__(self, *, executable: str | None = None, headless: bool = True, viewport=(1280, 720),
                 max_tabs: int = 6, probe: bool = True):
        self.executable, self.headless, self.viewport = executable, headless, _clamp_viewport(*viewport)
        self.max_tabs, self.probe = max_tabs, probe
        self.allowed: set = set()
        self.console: list = []
        self.exceptions: list = []
        self.failed: list = []
        self.http_errors: list = []
        self.blocked: list = []
        self.dialogs: list = []
        self.crashes: list = []
        self.requests = 0
        self.closed = False
        self.last_used = time.monotonic()
        self._q: queue.Queue = queue.Queue()
        self._ready = threading.Event()
        self._boot_error = None
        self._thread = threading.Thread(target=self._loop, daemon=True, name="visual-session")
        self._thread.start()
        if not self._ready.wait(60) or self._boot_error:
            raise SessionError(f"browser failed to start: {self._boot_error}")

    # ------------------------------------------------------------------ thread plumbing
    def _loop(self):
        try:
            from playwright.sync_api import sync_playwright
            self._pw = sync_playwright().start()
            self._browser = self._pw.chromium.launch(
                headless=self.headless, executable_path=self.executable,
                proxy={"server": "http://127.0.0.1:1", "bypass": "127.0.0.1,localhost"},
                args=["--disable-quic", "--disable-background-networking", "--enable-unsafe-swiftshader",
                      "--use-angle=swiftshader", "--ignore-gpu-blocklist", "--force-webrtc-ip-handling-policy=disable_non_proxied_udp"])
            self._ctx = None
            self._new_context()
        except BaseException as e:  # noqa: BLE001
            self._boot_error = f"{type(e).__name__}: {e}"
            self._ready.set()
            return
        self._ready.set()
        while True:
            item = self._q.get()
            if item is None:
                break
            fn, box, done = item
            try:
                box.append((True, fn()))
            except BaseException as e:  # noqa: BLE001
                box.append((False, e))
            done.set()
        try:
            self._browser.close()
            self._pw.stop()
        except Exception:  # noqa: BLE001
            pass

    def _run(self, fn, timeout=60):
        if self.closed:
            raise SessionError("session closed")
        self.last_used = time.monotonic()
        box, done = [], threading.Event()
        self._q.put((fn, box, done))
        if not done.wait(timeout):
            raise TimeoutError("browser operation timed out")
        ok, val = box[0]
        if not ok:
            raise val
        return val

    def close(self):
        if self.closed:
            return
        self.closed = True
        self._q.put(None)
        self._thread.join(15)

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()

    # ------------------------------------------------------------------ context / events
    def _new_context(self):
        if self._ctx is not None:
            self._ctx.close()
        w, h = self.viewport
        self._ctx = self._browser.new_context(viewport={"width": w, "height": h}, accept_downloads=False,
                                              service_workers="block", java_script_enabled=True)
        if self.probe:
            self._ctx.add_init_script(PROBE_JS)
        self._ctx.route("**/*", self._guard)
        self._ctx.route_web_socket("**/*", self._ws_guard)
        self._ctx.on("page", self._attach)
        self._page = self._ctx.new_page()

    def _origin(self, url):
        u = urllib.parse.urlsplit(url)
        return (u.scheme, u.netloc.lower())

    def _guard(self, route):
        rq = route.request
        u = urllib.parse.urlsplit(rq.url)
        if u.scheme in ("data", "blob", "about"):
            return route.continue_()
        if self._origin(rq.url) in self.allowed and u.scheme in ("http", "https"):
            self.requests += 1
            if self.requests > 5000:
                self.blocked.append({"url": rq.url[:200], "reason": "request budget"})
                return route.abort()
            return route.continue_()
        if len(self.blocked) < 100:
            self.blocked.append({"url": rq.url[:200], "reason": "origin not authorized for this session"})
        route.abort()

    def _ws_guard(self, ws):
        u = urllib.parse.urlsplit(ws.url)
        if (("http" if u.scheme == "ws" else "https"), u.netloc.lower()) in self.allowed:
            ws.connect_to_server()
        else:
            ws.close()

    def _attach(self, page):
        def cap(lst, item, n=300):
            if len(lst) < n:
                lst.append(item)
        page.on("console", lambda m: cap(self.console, {"type": m.type, "text": m.text[:600], "at": (m.location or {}).get("url", "")[-80:],
                                                        "line": (m.location or {}).get("lineNumber")}))
        page.on("pageerror", lambda e: cap(self.exceptions, {"message": str(e)[:600], "stack": (getattr(e, "stack", "") or "")[:600]}))
        page.on("requestfailed", lambda r: cap(self.failed, {"url": r.url[:200], "failure": (r.failure or "")[:120]}))
        page.on("response", lambda r: cap(self.http_errors, {"url": r.url[:200], "status": r.status}) if r.status >= 400 else None)
        page.on("crash", lambda p: self.crashes.append(p.url))

        def on_dialog(d):
            cap(self.dialogs, {"type": d.type, "message": d.message[:200]}, 50)
            d.dismiss()
        page.on("dialog", on_dialog)

    def clear_events(self):
        for lst in (self.console, self.exceptions, self.failed, self.http_errors, self.blocked, self.dialogs):
            lst.clear()

    # ------------------------------------------------------------------ navigation
    def open(self, url: str, *, allow_origins=(), viewport=None, wait_until="load", timeout_s=30) -> dict:
        """Navigate. The URL's origin (plus allow_origins) becomes the only reachable origin set."""
        u = urllib.parse.urlsplit(url)
        if u.scheme not in ("http", "https") or u.username or u.password:
            raise ValueError("only credential-free http(s) URLs")
        self.allowed = {self._origin(url)} | {self._origin(o) for o in allow_origins}
        if viewport:
            self.viewport = _clamp_viewport(*viewport)
            self._run(lambda: self._page.set_viewport_size({"width": self.viewport[0], "height": self.viewport[1]}))
        self.clear_events()

        def go():
            resp = self._page.goto(url, wait_until=wait_until, timeout=timeout_s * 1000)
            return {"status": resp.status if resp else None, "url": self._page.url, "title": self._page.title()}
        return self._run(go, timeout_s + 10)

    def set_viewport(self, w, h):
        self.viewport = _clamp_viewport(w, h)
        self._run(lambda: self._page.set_viewport_size({"width": self.viewport[0], "height": self.viewport[1]}))
        self.settle()

    def settle(self, frames=3):
        """Let layout/animation frames run after a viewport or DOM change."""
        self._run(lambda: self._page.evaluate("n=>new Promise(r=>{let i=0;const f=()=>++i>=n?r():requestAnimationFrame(f);requestAnimationFrame(f)})", frames), 15)

    def reset(self):
        """Browser state reset: new context (cookies/storage/cache gone); reopen url afterwards."""
        self._run(self._new_context)
        self.clear_events()

    # ------------------------------------------------------------------ interaction
    def act(self, actions: list[dict], *, timeout_s: float = 10) -> list[dict]:
        out = []
        for a in actions[:40]:
            try:
                res = self._run(lambda a=a: self._do(a, int(timeout_s * 1000)), timeout_s + 15)
                out.append({"kind": a.get("kind"), "ok": True, **({"result": res} if res is not None else {})})
            except Exception as e:  # noqa: BLE001
                out.append({"kind": a.get("kind"), "ok": False, "error": f"{type(e).__name__}: {str(e)[:300]}"})
                break
        return out

    def _do(self, a: dict, ms: int):
        pg, k = self._page, a.get("kind")
        sel, val = a.get("selector"), a.get("value")
        pg.set_default_timeout(ms)
        pos = (a.get("x"), a.get("y"))
        if k == "click":
            if sel:
                pg.locator(sel).first.click(button=a.get("button", "left"), click_count=int(a.get("count", 1)))
            else:
                pg.mouse.click(float(pos[0]), float(pos[1]), button=a.get("button", "left"), click_count=int(a.get("count", 1)))
        elif k == "dblclick":
            pg.locator(sel).first.dblclick() if sel else pg.mouse.dblclick(float(pos[0]), float(pos[1]))
        elif k == "hover":
            pg.locator(sel).first.hover() if sel else pg.mouse.move(float(pos[0]), float(pos[1]))
        elif k == "move":
            pg.mouse.move(float(pos[0]), float(pos[1]), steps=int(a.get("steps", 1)))
        elif k == "type":
            if sel:
                pg.locator(sel).first.click()
            pg.keyboard.type(str(val), delay=int(a.get("delay", 0)))
        elif k == "fill":
            pg.locator(sel).first.fill(str(val))
        elif k == "press":
            pg.keyboard.press(str(val))
        elif k == "key_down":
            pg.keyboard.down(str(val))
        elif k == "key_up":
            pg.keyboard.up(str(val))
        elif k == "hold_key":  # held key for continuous-input apps (games/cameras)
            pg.keyboard.down(str(val)); pg.wait_for_timeout(min(int(a.get("ms", 300)), 5000)); pg.keyboard.up(str(val))
        elif k == "scroll":
            if sel:
                pg.locator(sel).first.scroll_into_view_if_needed()
            if a.get("x") is not None or a.get("y") is not None or val is not None:
                pg.mouse.wheel(float(a.get("dx", 0)), float(val if val is not None else a.get("y", 0)))
        elif k == "drag":
            if sel and a.get("to"):
                pg.locator(sel).first.drag_to(pg.locator(a["to"]).first)
            else:
                x0, y0, x1, y1 = [float(v) for v in a["path"][:4]] if a.get("path") else (float(a["x"]), float(a["y"]), float(a["to_x"]), float(a["to_y"]))
                pg.mouse.move(x0, y0); pg.mouse.down(); pg.mouse.move(x1, y1, steps=int(a.get("steps", 12))); pg.mouse.up()
        elif k == "select":
            pg.locator(sel).first.select_option(val)
        elif k == "check":
            pg.locator(sel).first.set_checked(bool(a.get("checked", True)))
        elif k == "focus":
            pg.locator(sel).first.focus()
        elif k == "wait_for":
            if sel:
                pg.locator(sel).first.wait_for(state=a.get("state", "visible"))
            elif a.get("text"):
                pg.get_by_text(a["text"]).first.wait_for(state="visible")
            elif a.get("function"):
                pg.wait_for_function(a["function"], timeout=ms)
            elif a.get("frames"):
                self.settle(int(a["frames"]))
            else:
                pg.wait_for_timeout(min(int(a.get("ms", 100)), 10000))
        elif k == "evaluate":
            r = pg.evaluate(str(a["expression"]))
            s = json.dumps(r, default=str)
            return json.loads(s) if len(s) <= MAX_EVAL_CHARS else {"truncated": s[:MAX_EVAL_CHARS]}
        elif k == "navigate":
            target = urllib.parse.urljoin(pg.url, str(val))
            if self._origin(target) not in self.allowed:
                raise ValueError("navigation outside authorized origin")
            pg.goto(target, wait_until="load")
        elif k == "reload":
            pg.reload(wait_until="load")
        elif k == "back":
            pg.go_back()
        elif k == "forward":
            pg.go_forward()
        elif k == "viewport":
            self.viewport = _clamp_viewport(val[0], val[1]); pg.set_viewport_size({"width": self.viewport[0], "height": self.viewport[1]})
        elif k == "new_tab":
            if len(self._ctx.pages) >= self.max_tabs:
                raise ValueError("tab budget")
            target = urllib.parse.urljoin(pg.url, str(val or pg.url))
            if self._origin(target) not in self.allowed:
                raise ValueError("navigation outside authorized origin")
            self._page = self._ctx.new_page(); self._page.goto(target, wait_until="load")
        elif k == "switch_tab":
            self._page = self._ctx.pages[int(val)]
        elif k == "close_tab":
            if len(self._ctx.pages) < 2:
                raise ValueError("cannot close sole tab")
            pg.close(); self._page = self._ctx.pages[-1]
        else:
            raise ValueError(f"unsupported action {k!r}")
        return None

    def evaluate(self, expression: str):
        return self.act([{"kind": "evaluate", "expression": expression}])[0]

    # ------------------------------------------------------------------ observation
    def screenshot(self, *, full_page=False, selector=None, clip=None) -> bytes:
        def shot():
            if selector:
                raw = self._page.locator(selector).first.screenshot()
            else:
                kw = {"full_page": full_page}
                if clip:
                    kw = {"clip": dict(zip(("x", "y", "width", "height"), clip))}
                raw = self._page.screenshot(**kw)
            return raw
        raw = self._run(shot, 30)
        try:
            png_info(raw)
        except ValueError:
            # oversized full-page capture: fall back to the viewport rather than send nothing
            raw = self._run(lambda: self._page.screenshot(), 30)
            png_info(raw)
        return raw

    def text(self, limit=12000) -> str:
        return self._run(lambda: self._page.inner_text("body"))[:limit]

    def aria_tree(self, limit=16000) -> str:
        return self._run(lambda: self._page.locator("body").aria_snapshot())[:limit]

    def dom_summary(self, limit=200) -> list:
        return self._run(lambda: self._page.evaluate(
            """n=>Array.from(document.querySelectorAll('body *')).slice(0,n).map(e=>{const r=e.getBoundingClientRect(),s=getComputedStyle(e);
            return {tag:e.tagName.toLowerCase(),id:e.id||null,cls:(e.getAttribute('class')||'').slice(0,40),text:(e.childNodes.length===1&&e.firstChild.nodeType===3?e.textContent.trim().slice(0,60):null),
            rect:[r.x,r.y,r.width,r.height].map(Math.round),visible:s.display!=='none'&&s.visibility!=='hidden'}})""", limit))

    def canvases(self) -> list:
        return self._run(lambda: self._page.evaluate("()=>window.__basaltProbe?window.__basaltProbe.canvases():[]"))

    def webgl(self) -> dict:
        return self._run(lambda: self._page.evaluate("()=>window.__basaltProbe?window.__basaltProbe.webgl():null"))

    def canvas_check(self, selector="canvas", *, min_std=2.0) -> list[dict]:
        """Independent blank-canvas detection: pixels of the composited element, not page-reported state."""
        results = []
        n = self._run(lambda: self._page.locator(selector).count())
        for i in range(min(n, 6)):
            def shot(i=i):
                loc = self._page.locator(selector).nth(i)
                return loc.screenshot() if loc.is_visible() else None
            raw = self._run(shot, 30)
            if raw is None:
                results.append({"index": i, "visible": False, "blank": True, "reason": "canvas not visible"})
                continue
            v = imgcore.blank_verdict(imgcore.pixel_stats(raw), std_threshold=min_std)
            results.append({"index": i, "visible": True, **v})
        return results

    # ------------------------------------------------------------------ diagnosis
    def diagnose(self, *, canvas=True, aria=False) -> dict:
        """Everything observable without opinions: events, layout/a11y issues, canvas/WebGL state."""
        page_diag = self._run(lambda: self._page.evaluate(DIAG_JS))
        webgl = self.webgl() if self.probe else None
        canv = self.canvas_check() if canvas and self._run(lambda: self._page.locator("canvas").count()) else []
        d = {"url": self._page.url, "viewport": list(self.viewport),
             "console": {"errors": [c for c in self.console if c["type"] == "error"],
                         "warnings": [c for c in self.console if c["type"] == "warning"], "total": len(self.console),
                         "tail": [f"{c['type']}: {c['text']}"[:200] for c in self.console[-10:]]},
             "exceptions": list(self.exceptions), "failed_requests": list(self.failed), "http_errors": list(self.http_errors),
             "blocked_requests": list(self.blocked), "dialogs": list(self.dialogs), "crashes": list(self.crashes),
             "page": page_diag, "canvas": canv, "webgl": webgl}
        if aria:
            d["aria_tree"] = self.aria_tree()
        d["findings"] = findings_from(d)
        return d

    def profile(self, ms: int = 1500) -> dict:
        """Frame pacing + load timing + long tasks (page side) and Chromium's own CPU/layout counters (CDP)."""
        def cdp_metrics():
            c = self._cdp = getattr(self, "_cdp", None) or self._ctx.new_cdp_session(self._page)
            c.send("Performance.enable")
            return {m["name"]: m["value"] for m in c.send("Performance.getMetrics")["metrics"]}
        before = self._run(cdp_metrics)
        page = self._run(lambda: self._page.evaluate("ms=>window.__basaltProbe?window.__basaltProbe.perf(ms):null", ms), ms / 1000 + 20)
        after = self._run(cdp_metrics)
        delta = {k: after[k] - before.get(k, 0) for k in ("ScriptDuration", "LayoutDuration", "RecalcStyleDuration", "TaskDuration", "LayoutCount", "RecalcStyleCount") if k in after}
        out = {"page": page, "cdp_delta": delta, "cdp": {k: after.get(k) for k in ("JSHeapUsedSize", "JSHeapTotalSize", "Nodes", "Documents", "JSEventListeners")}}
        wall = (page or {}).get("duration_ms")
        if wall and "ScriptDuration" in delta:
            out["main_thread_busy_fraction"] = min(1.0, delta.get("TaskDuration", 0) * 1000 / wall)
        return out

    def responsive(self, viewports=None, *, diag=True, screenshots=True) -> list[dict]:
        """Render at several viewports; layout problems that only appear at some sizes are reported per size."""
        viewports = viewports or ["mobile", "tablet", "desktop"]
        orig = self.viewport
        out = []
        try:
            for v in viewports:
                w, h = VIEWPORTS[v] if isinstance(v, str) else v
                self.set_viewport(w, h)
                rec = {"name": v if isinstance(v, str) else f"{w}x{h}", "viewport": [w, h]}
                if screenshots:
                    rec["png"] = self.screenshot()
                if diag:
                    d = self._run(lambda: self._page.evaluate(DIAG_JS))
                    rec["layout"] = [i for i in d["issues"] if i["kind"] == "layout"]
                    rec["summary"] = d["summary"]
                out.append(rec)
        finally:
            self.set_viewport(*orig)
        return out


# ------------------------------------------------------------------------------ findings (normalised, verifier-facing)
def findings_from(d: dict) -> list[dict]:
    """Flat, stable list: {id, category, severity, detail}. Verification gates on these, never on prose."""
    f = []

    def add(i, cat, sev, detail):
        f.append({"id": i, "category": cat, "severity": sev, "detail": str(detail)[:300]})
    for c in d["console"]["errors"]:
        add("console-error", "runtime", "error", c["text"])
    for e in d["exceptions"]:
        add("uncaught-exception", "runtime", "error", e["message"])
    for r in d["failed_requests"]:
        add("request-failed", "network", "error", f"{r['url']} {r['failure']}")
    for r in d["http_errors"]:
        add("http-error", "network", "error", f"{r['status']} {r['url']}")
    for r in d["blocked_requests"]:
        add("request-blocked", "network", "warn", f"{r['url']} ({r['reason']})")
    for c in d["crashes"]:
        add("page-crash", "runtime", "error", c)
    for c in d["canvas"]:
        if c.get("blank"):
            add("blank-canvas", "render", "error", f"canvas #{c['index']} luma_std={c.get('luma_std')} dominant={c.get('dominant_fraction')}")
    wg = d.get("webgl") or {}
    if wg.get("context_lost"):
        add("webgl-context-lost", "render", "error", f"{wg.get('context_loss_events')} loss events")
    for e in wg.get("errors", []):
        add("webgl-error", "render", "error", e)
    for i in (d.get("page") or {}).get("issues", []):
        add(i["rule"], i["kind"], i["severity"], f"{i['selector']}: {i['detail']}")
    return f


def summarize(findings: list[dict]) -> dict:
    cats: dict = {}
    for x in findings:
        if x["severity"] == "error":
            cats[x["category"]] = cats.get(x["category"], 0) + 1
    return {"errors_by_category": cats, "error_count": sum(cats.values()), "warn_count": sum(1 for x in findings if x["severity"] == "warn")}


# ------------------------------------------------------------------------------ regression baselines
class Baselines:
    """Per-viewport golden screenshots on disk: root/<name>/<WxH>.png. Differences are reported, not auto-failed."""

    def __init__(self, root):
        self.root = Path(root)

    def path(self, name, viewport):
        safe = "".join(c for c in name if c.isalnum() or c in "-_") or "default"
        return self.root / safe / f"{viewport[0]}x{viewport[1]}.png"

    def check(self, name, viewport, png, *, accept=False, tolerance=8, masks=(), region=None, max_changed_fraction=0.001,
              min_ssim=0.99, force_pure=False) -> dict:
        p = self.path(name, viewport)
        if not p.exists() or accept:
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(png)
            return {"verdict": "baseline_created" if not accept else "baseline_updated", "path": str(p)}
        base = p.read_bytes()
        m = imgcore.compare(base, png, tolerance=tolerance, masks=masks, region=region, force_pure=force_pure)
        j = imgcore.judge_regression(m, max_changed_fraction=max_changed_fraction, min_ssim=min_ssim)
        diff = m.pop("diff_png", None)
        out = {**m, **j, "baseline": str(p)}
        if diff and j["verdict"] != "same":
            dp = p.with_name(p.stem + ".diff.png")
            dp.write_bytes(diff)
            out["diff"] = str(dp)
            rp = p.with_name(p.stem + ".report.html")
            rp.write_text(imgcore.regression_report_html(f"{name} {viewport[0]}x{viewport[1]}", [
                {"label": f"{viewport[0]}x{viewport[1]}", "before": base, "after": png, "metrics": {**m, "diff_png": diff}, "verdict": j["verdict"]}]),
                encoding="utf-8")
            out["report"] = str(rp)
        return out


# ------------------------------------------------------------------------------ task-scoped registry
class VisualSessions:
    """Task-owned sessions with bounded capacity and idle expiry. A session name cannot cross tasks."""

    def __init__(self, maximum=3, idle_s=900):
        self.maximum, self.idle_s, self.lock, self.items = maximum, idle_s, threading.RLock(), {}

    def _reap(self):
        for key, (s, srv) in list(self.items.items()):
            if s.closed or time.monotonic() - s.last_used > self.idle_s:
                self.close(*key)

    def start(self, task_id, name, factory):
        with self.lock:
            self._reap()
            if (task_id, name) in self.items:
                raise ValueError("visual session already exists; close it first")
            if len(self.items) >= self.maximum:
                raise ValueError("visual session capacity exhausted")
            s, srv = factory()
            self.items[(task_id, name)] = (s, srv)
            return s

    def get(self, task_id, name):
        with self.lock:
            self._reap()
            e = self.items.get((task_id, name))
        if not e:
            raise ValueError("no active visual session for this task; start one")
        return e

    def close(self, task_id, name):
        with self.lock:
            e = self.items.pop((task_id, name), None)
        if e:
            s, srv = e
            try:
                s.close()
            finally:
                if srv is not None:
                    srv.stop()

    def close_task(self, task_id):
        for t, n in [k for k in list(self.items) if k[0] == task_id]:
            self.close(t, n)

    def close_all(self):
        for t, n in list(self.items):
            self.close(t, n)
