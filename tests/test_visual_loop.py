"""Visual development loop: real Chromium on generated pages (skipped when Playwright/Chromium is unavailable),
pure-python image analysis, adapter payloads that carry real screenshot bytes, and verification integration."""
import base64
import json
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from harness import imgcore
from harness.devserver import DevServer

try:
    from harness.visual_session import Baselines, VisualSession, findings_from, summarize
    with VisualSession() as _s:
        pass
    HAVE_CHROMIUM = True
    CHROMIUM_WHY = ""
except Exception as _e:  # noqa: BLE001
    HAVE_CHROMIUM, CHROMIUM_WHY = False, f"{type(_e).__name__}: {_e}"

APP = """<!doctype html><html lang="en"><head><meta charset="utf-8"><title>App</title>
<meta name="viewport" content="width=device-width,initial-scale=1"><link rel="stylesheet" href="style.css"></head>
<body><main><h1>Counter</h1><button id="btn">Increment</button><p id="out">count=0</p>
<input id="name" aria-label="Your name"><img src="missing.png" alt="gone"></main>
<script>let n=0;document.getElementById('btn').onclick=()=>{n++;document.getElementById('out').textContent='count='+n;
if(n==2){console.error('second click failed');}if(n==3){setTimeout(()=>{throw new Error('boom '+n)},0)}};
document.addEventListener('keydown',e=>{if(e.key==='k')document.title='key-'+e.key});</script></body></html>"""
CSS = "body{font-family:sans-serif;background:#fff;color:#111} h1{color:#036} #btn{padding:12px 24px;background:#06c;color:#fff}"
WEBGL = """<!doctype html><html lang="en"><head><meta charset="utf-8"><title>GL</title></head><body style="margin:0;background:#222">
<canvas id="c" width="400" height="300" style="display:block"></canvas><script>
const gl=document.getElementById('c').getContext('webgl');
const DRAW=%s;
if(DRAW){const vs=gl.createShader(gl.VERTEX_SHADER);gl.shaderSource(vs,'attribute vec2 p;varying vec2 v;void main(){v=p;gl_Position=vec4(p,0.,1.);}');gl.compileShader(vs);
const fs=gl.createShader(gl.FRAGMENT_SHADER);gl.shaderSource(fs,'precision mediump float;varying vec2 v;void main(){gl_FragColor=vec4(v*.5+.5,1.,1.);}');gl.compileShader(fs);
const pr=gl.createProgram();gl.attachShader(pr,vs);gl.attachShader(pr,fs);gl.linkProgram(pr);gl.useProgram(pr);
const b=gl.createBuffer();gl.bindBuffer(gl.ARRAY_BUFFER,b);gl.bufferData(gl.ARRAY_BUFFER,new Float32Array([-.8,-.8,.8,-.8,0,.8]),gl.STATIC_DRAW);
const l=gl.getAttribLocation(pr,'p');gl.enableVertexAttribArray(l);gl.vertexAttribPointer(l,2,gl.FLOAT,false,0,0);
gl.clearColor(0,.2,0,1);function f(){gl.clear(gl.COLOR_BUFFER_BIT);gl.drawArrays(gl.TRIANGLES,0,3);requestAnimationFrame(f)}f();}
else{gl.clearColor(0,0,0,1);gl.clear(gl.COLOR_BUFFER_BIT);}
</script></body></html>"""
WIDE = """<!doctype html><html lang="en"><head><meta charset="utf-8"><title>R</title>
<meta name="viewport" content="width=device-width,initial-scale=1"></head><body><main><h1>Wide</h1>
<div style="width:700px;height:40px;background:#c60">fixed 700px box</div></main></body></html>"""


def write_site(root: Path, css=CSS):
    (root / "index.html").write_text(APP, encoding="utf-8")
    (root / "style.css").write_text(css, encoding="utf-8")
    (root / "gl.html").write_text(WEBGL % "true", encoding="utf-8")
    (root / "blank.html").write_text(WEBGL % "false", encoding="utf-8")
    (root / "wide.html").write_text(WIDE, encoding="utf-8")


@unittest.skipUnless(HAVE_CHROMIUM, "Chromium via Playwright unavailable: " + CHROMIUM_WHY)
class RealBrowserLoop(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls.tmp.name)
        write_site(cls.root)
        cls.srv = DevServer(cls.root).start()
        cls.s = VisualSession()

    @classmethod
    def tearDownClass(cls):
        cls.s.close()
        cls.srv.stop()
        cls.tmp.cleanup()

    def open(self, page="index.html", **kw):
        return self.s.open(self.srv.url + page, **kw)

    def test_render_and_screenshot_is_real_png(self):
        r = self.open()
        self.assertEqual(r["status"], 200)
        png = self.s.screenshot()
        w, h, rgb = imgcore.decode_png(png)
        self.assertEqual((w, h), (1280, 720))
        self.assertGreater(imgcore.pixel_stats(png)["distinct_colors"], 3)
        self.assertIn("Counter", self.s.text())

    def test_interaction_changes_dom_and_console_and_exception_detected(self):
        self.open()
        res = self.s.act([{"kind": "click", "selector": "#btn"}])
        self.assertTrue(res[0]["ok"], res)
        self.assertEqual(self.s.evaluate("document.getElementById('out').textContent")["result"], "count=1")
        self.s.act([{"kind": "click", "selector": "#btn"}, {"kind": "click", "selector": "#btn"}, {"kind": "wait_for", "ms": 150}])
        d = self.s.diagnose(canvas=False)
        ids = {f["id"] for f in d["findings"]}
        self.assertIn("console-error", ids)
        self.assertIn("uncaught-exception", ids)
        self.assertIn("http-error", ids)               # missing.png -> 404
        self.assertGreaterEqual(summarize(d["findings"])["error_count"], 3)
        self.s.act([{"kind": "press", "value": "k"}])
        self.assertEqual(self.s.evaluate("document.title")["result"], "key-k")
        bad = self.s.act([{"kind": "click", "selector": "#does-not-exist"}], timeout_s=1)
        self.assertFalse(bad[0]["ok"])

    def test_a11y_and_layout_checks(self):
        self.open()
        d = self.s.diagnose(canvas=False)
        rules = {i["rule"] for i in d["page"]["issues"]}
        self.assertNotIn("label", rules)               # input has aria-label
        self.assertNotIn("html-has-lang", rules)
        (self.root / "bad.html").write_text("<!doctype html><title></title><body><input><button></button>"
                                            "<p style='color:#bbb'>pale text</p><img src='data:image/gif;base64,R0lGODlhAQABAAAAACw='></body>", encoding="utf-8")
        self.open("bad.html")
        rules = {i["rule"] for i in self.s.diagnose(canvas=False)["page"]["issues"]}
        for expected in ("label", "button-name", "html-has-lang", "document-title", "low-contrast", "image-alt"):
            self.assertIn(expected, rules)
        self.assertTrue(self.s.aria_tree())

    def test_blank_canvas_detection_with_and_without_drawing(self):
        self.open("gl.html"); self.s.act([{"kind": "wait_for", "frames": 3}])
        good = self.s.diagnose()
        self.assertFalse(good["canvas"][0]["blank"], good["canvas"])
        self.assertNotIn("blank-canvas", {f["id"] for f in good["findings"]})
        self.assertGreater(good["webgl"]["gl_counters"]["draw_calls"], 0)
        self.assertGreaterEqual(good["webgl"]["gl_counters"]["triangles"], 1)
        self.assertGreaterEqual(good["webgl"]["live_objects"]["programs"], 1)
        self.open("blank.html"); self.s.act([{"kind": "wait_for", "frames": 2}])
        bad = self.s.diagnose()
        self.assertTrue(bad["canvas"][0]["blank"])
        self.assertIn("blank-canvas", {f["id"] for f in bad["findings"]})
        self.assertEqual(bad["webgl"]["gl_counters"]["draw_calls"], 0)

    def test_webgl_context_loss_reported(self):
        self.open("gl.html")
        self.s.act([{"kind": "evaluate", "expression": "(()=>{const g=document.getElementById('c').getContext('webgl');g.getExtension('WEBGL_lose_context').loseContext();return 1})()"},
                    {"kind": "wait_for", "ms": 200}])
        d = self.s.diagnose()
        self.assertTrue(d["webgl"]["context_lost"])
        self.assertIn("webgl-context-lost", {f["id"] for f in d["findings"]})

    def test_regression_diff_detects_css_change(self):
        with tempfile.TemporaryDirectory() as bd:
            bl = Baselines(bd)
            self.open(); a = self.s.screenshot()
            self.assertEqual(bl.check("app", (1280, 720), a)["verdict"], "baseline_created")
            self.open(); same = bl.check("app", (1280, 720), self.s.screenshot())
            self.assertEqual(same["verdict"], "same", same)
            (self.root / "style.css").write_text(CSS.replace("#06c", "#c00").replace("#036", "#a30"), encoding="utf-8")
            try:
                self.open(); chg = bl.check("app", (1280, 720), self.s.screenshot())
            finally:
                (self.root / "style.css").write_text(CSS, encoding="utf-8")
            self.assertEqual(chg["verdict"], "changed", chg)
            self.assertGreater(chg["changed_pixels"], 100)
            self.assertLess(chg["ssim"], 1.0)
            self.assertTrue(Path(chg["report"]).exists() and Path(chg["diff"]).exists())
            # masking the changed region (the button and heading) removes the difference
            (self.root / "style.css").write_text(CSS.replace("#06c", "#c00").replace("#036", "#a30"), encoding="utf-8")
            try:
                self.open(); shot = self.s.screenshot()
            finally:
                (self.root / "style.css").write_text(CSS, encoding="utf-8")
            masked = bl.check("app", (1280, 720), shot, masks=[tuple(chg["bbox"])], tolerance=8)
            self.assertEqual(masked["verdict"], "same", masked)

    def test_responsive_viewports_find_overflow_only_on_mobile(self):
        self.open("wide.html")
        res = {r["name"]: r for r in self.s.responsive(["mobile", "desktop"])}
        mobile_rules = {i["rule"] for i in res["mobile"]["layout"]}
        desktop_rules = {i["rule"] for i in res["desktop"]["layout"]}
        self.assertIn("horizontal-overflow", mobile_rules)
        self.assertNotIn("horizontal-overflow", desktop_rules)
        self.assertEqual(imgcore.decode_png(res["mobile"]["png"])[:2], (375, 667))
        self.assertEqual(imgcore.decode_png(res["desktop"]["png"])[:2], (1280, 720))
        self.assertEqual(self.s.viewport, (1280, 720))

    def test_profiling_returns_numbers(self):
        self.open("gl.html")
        p = self.s.profile(700)
        pg = p["page"]
        self.assertGreater(pg["frames"], 3)
        self.assertGreater(pg["fps"], 1)
        self.assertIsNotNone(pg["frame_ms"]["p95"])
        self.assertIsNotNone(pg["load"]["load_ms"])
        self.assertGreaterEqual(pg["webgl"]["draw_calls_per_frame_p50"], 1)
        self.assertIn("ScriptDuration", p["cdp_delta"])
        self.assertGreater(p["cdp"]["JSHeapUsedSize"], 0)

    def test_origin_confinement(self):
        self.open()
        r = self.s.act([{"kind": "navigate", "value": "http://example.invalid/"}])
        self.assertFalse(r[0]["ok"])
        self.s.act([{"kind": "evaluate", "expression": "fetch('http://203.0.113.9/x').catch(()=>0)"}, {"kind": "wait_for", "ms": 200}])
        self.assertTrue(any("203.0.113.9" in b["url"] for b in self.s.blocked))


class DevServerLifecycle(unittest.TestCase):
    def test_static_port_readiness_logs_teardown(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "index.html").write_text("hi")
            srv = DevServer(d).start()
            import urllib.request
            self.assertEqual(urllib.request.urlopen(srv.url).read(), b"hi")
            self.assertTrue(srv.alive())
            port = srv.port
            srv.stop()
            self.assertFalse(srv.alive())
            with self.assertRaises(OSError):
                urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=1)

    def test_command_requires_authorization_and_reports_crash(self):
        import sys
        with tempfile.TemporaryDirectory() as d:
            with self.assertRaises(PermissionError):
                DevServer(d, argv=[sys.executable, "-c", "pass"])
            with self.assertRaises(RuntimeError) as cm:
                DevServer(d, argv=[sys.executable, "-c", "print('bad config');raise SystemExit(3)"], allow_command=True, ready_timeout=5).start()
            self.assertIn("bad config", str(cm.exception))

    def test_command_mode_serves_with_port_env(self):
        import sys
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "index.html").write_text("cmd")
            code = "import os,http.server,socket;socket.getfqdn=lambda name: name;http.server.ThreadingHTTPServer(('127.0.0.1',int(os.environ['PORT'])),http.server.SimpleHTTPRequestHandler).serve_forever()"
            with DevServer(d, argv=[sys.executable, "-c", code], allow_command=True) as srv:
                import urllib.request
                self.assertEqual(urllib.request.urlopen(srv.url).read(), b"cmd")
            self.assertFalse(srv.alive())


class ImageAnalysis(unittest.TestCase):
    def _img(self, w, h, fn):
        return imgcore.encode_png(w, h, bytes(c for y in range(h) for x in range(w) for c in fn(x, y)))

    def test_pure_python_fallback_matches_and_detects(self):
        a = self._img(64, 48, lambda x, y: (200, 30, 30) if x < 32 else (20, 20, 120))
        b = self._img(64, 48, lambda x, y: (200, 30, 30) if x < 40 else (20, 20, 120))
        flat = self._img(64, 48, lambda x, y: (9, 9, 9))
        self.assertEqual(imgcore.decode_png(a, force_pure=True), imgcore.decode_png_pure(a))
        m = imgcore.compare(a, b, force_pure=True)
        self.assertGreater(m["changed_fraction"], 0.1)
        self.assertLess(m["ssim"], 0.98)
        self.assertEqual(m["bbox"], [32, 0, 40, 48])
        self.assertEqual(imgcore.compare(a, a, force_pure=True)["changed_pixels"], 0)
        self.assertAlmostEqual(imgcore.compare(a, a, force_pure=True)["ssim"], 1.0)
        masked = imgcore.compare(a, b, masks=[(32, 0, 40, 48)], force_pure=True)
        self.assertEqual(masked["changed_pixels"], 0)
        self.assertTrue(imgcore.blank_verdict(imgcore.pixel_stats(flat, force_pure=True))["blank"])
        self.assertFalse(imgcore.blank_verdict(imgcore.pixel_stats(a, force_pure=True))["blank"])
        self.assertEqual(imgcore.compare(a, self._img(10, 10, lambda x, y: (0, 0, 0)))["comparable"], False)

    def test_pillow_and_pure_paths_agree(self):
        a = self._img(40, 40, lambda x, y: (x * 6, y * 6, 128))
        b = self._img(40, 40, lambda x, y: (x * 6, y * 6, 140))
        fast, slow = imgcore.compare(a, b, tolerance=5), imgcore.compare(a, b, tolerance=5, force_pure=True)
        self.assertEqual(fast["changed_pixels"], slow["changed_pixels"])


class _Capture(BaseHTTPRequestHandler):
    bodies = []

    def log_message(self, *a):
        pass

    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0))
        _Capture.bodies.append((self.path, json.loads(self.rfile.read(n))))
        self.send_response(200)
        if "/api/chat" in self.path:
            self.send_header("Content-Type", "application/x-ndjson"); self.end_headers()
            self.wfile.write((json.dumps({"model": "m", "message": {"role": "assistant", "content": "ok"}, "done": True, "done_reason": "stop",
                                          "prompt_eval_count": 3, "eval_count": 1}) + "\n").encode())
        else:
            self.send_header("Content-Type", "text/event-stream"); self.end_headers()
            self.wfile.write(b'data: {"choices":[{"delta":{"content":"ok"},"finish_reason":"stop"}],"usage":{"prompt_tokens":3,"completion_tokens":1}}\n\ndata: [DONE]\n\n')


class AdapterPayloadCarriesPixels(unittest.TestCase):
    """The screenshot BYTES (not a path) must be inside the outgoing HTTP request for both adapter families."""

    def setUp(self):
        _Capture.bodies = []
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), _Capture)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.srv.server_address[1]}"
        self.png = imgcore.encode_png(16, 16, bytes((i * 7) % 256 for i in range(16 * 16 * 3)))
        self.b64 = base64.b64encode(self.png).decode()

    def tearDown(self):
        self.srv.shutdown(); self.srv.server_close()

    def _messages(self):
        from harness.store import Store
        from harness.vision import hydrate, screenshot_ref
        d = tempfile.TemporaryDirectory(); self.addCleanup(d.cleanup)
        store = Store(Path(d.name)); self.addCleanup(store.close)
        tid = store.create_task(store.new_session(), "t", "t", {})
        p = store.dir / "artifacts" / "shot-x.png"; p.parent.mkdir(exist_ok=True); p.write_bytes(self.png)
        ref = screenshot_ref(store, tid, p)
        return hydrate(store, tid, [{"role": "user", "content": "what is shown?", "image_refs": [ref]}])

    def test_openai_compatible_request_contains_image_bytes(self):
        from harness.adapters import OpenAICompatAdapter
        from harness.config import Config
        ad = OpenAICompatAdapter(Config(backend="openai", base_url=self.base + "/v1", model="m", vision=True))
        ad.chat(self._messages())
        path, body = next(b for b in _Capture.bodies if "chat/completions" in b[0])
        parts = body["messages"][-1]["content"]
        url = next(p["image_url"]["url"] for p in parts if p["type"] == "image_url")
        self.assertEqual(base64.b64decode(url.split(",", 1)[1]), self.png)
        self.assertNotIn("shot-x.png", json.dumps(body))

    def test_ollama_request_contains_image_bytes(self):
        from harness.adapters import OllamaAdapter
        from harness.config import Config
        ad = OllamaAdapter(Config(backend="ollama", base_url=self.base, model="m", vision=True))
        ad.chat(self._messages())
        path, body = next(b for b in _Capture.bodies if "/api/chat" in b[0])
        self.assertEqual(base64.b64decode(body["messages"][-1]["images"][0]), self.png)
        self.assertNotIn("shot-x.png", json.dumps(body))



def _row(tool, started, ended, prov=None, status="ok"):
    return {"tool": tool, "status": status, "started": started, "ended": ended, "provenance": json.dumps(prov or {}), "artifacts": "[]", "output": "", "args": "{}"}


def _vis(findings=(), viewport=(1280, 720), rendered=True):
    return {"visual": {"rendered": rendered, "screenshot_sha": "ab" * 32, "viewport": list(viewport), "session": "s", "diagnosed": True,
                       "findings": list(findings), "status": 200}}


class VisualProviderGate(unittest.TestCase):
    def run_provider(self, rows, spec=None):
        from types import SimpleNamespace
        from harness.verification.providers import REGISTRY
        return REGISTRY["visual_render"].run(spec or {}, None, SimpleNamespace(tool_calls=rows), "v")

    def test_no_render_is_a_failure_not_a_pass(self):
        c = self.run_provider([_row("fs_write", 1, 2)])
        self.assertEqual(c[0].status, "fail")
        self.assertIn("no successful browser render", c[0].detail)

    def test_clean_fresh_render_passes_and_is_deterministic_method(self):
        c = self.run_provider([_row("fs_write", 1, 2), _row("visual_app", 3, 4, _vis())])
        self.assertEqual((c[0].status, c[0].method), ("pass", "deterministic"))

    def test_gated_findings_fail_but_a11y_warn_does_not(self):
        err = {"id": "console-error", "category": "runtime", "severity": "error", "detail": "x is not defined"}
        a11y = {"id": "label", "category": "a11y", "severity": "error", "detail": "input"}
        self.assertEqual(self.run_provider([_row("browser_render", 1, 2, _vis([err]))])[0].status, "fail")
        self.assertEqual(self.run_provider([_row("browser_render", 1, 2, _vis([a11y]))])[0].status, "pass")
        self.assertEqual(self.run_provider([_row("browser_render", 1, 2, _vis([a11y]))], {"gate": ["a11y"]})[0].status, "fail")

    def test_edit_after_last_render_makes_it_stale(self):
        c = self.run_provider([_row("visual_app", 1, 2, _vis()), _row("fs_write", 3, 4)])
        self.assertEqual(c[0].status, "fail")
        self.assertIn("after the last render", c[0].detail)
        # a fix followed by a clean re-render supersedes the earlier failing report
        err = {"id": "uncaught-exception", "category": "runtime", "severity": "error", "detail": "boom"}
        rows = [_row("visual_app", 1, 2, _vis([err])), _row("fs_write", 3, 4), _row("visual_app", 5, 6, _vis())]
        self.assertEqual(self.run_provider(rows)[0].status, "pass")

    def test_min_viewports_and_judge_is_review_only(self):
        rows = [_row("visual_app", 1, 2, _vis())]
        self.assertEqual(self.run_provider(rows, {"min_viewports": 2})[0].status, "fail")
        j = {"overall": 1.5, "passed": False, "defects": [{"description": "blank sky"}]}
        c = self.run_provider(rows + [_row("visual_judge", 3, 4, {"visual_judge": j})])
        self.assertEqual((c[1].status, c[1].method), ("fail", "model-review"))

    def test_engine_autoruns_gate_when_visual_tools_were_used(self):
        from types import SimpleNamespace
        from harness.verification.engine import VerificationEngine
        eng = VerificationEngine(store=None, execute=None)
        ctx = SimpleNamespace(task_id="t", contract={}, answer_text="Looks great.", solution=None, workspace=None, mode="standard",
                              tool_calls=[_row("visual_app", 1, 2, _vis([{"id": "blank-canvas", "category": "render", "severity": "error", "detail": "c0"}]))])
        rep = eng.verify(ctx, 1, None)
        bad = [c for c in rep.checks if c.check_id == "visual:render"]
        self.assertEqual(bad[0].status, "fail")
        self.assertEqual(rep.status, "verification_failed")


class JudgeIndependence(unittest.TestCase):
    GOOD = json.dumps({"scores": {k: 4 for k in __import__("harness.visual_eval", fromlist=["RUBRIC"]).RUBRIC}, "defects": [], "observations": ["red square"], "verdict": "pass"})

    def test_prompt_has_objective_and_pixels_only(self):
        from harness.visual_eval import judge
        seen = []
        png = imgcore.encode_png(4, 4, bytes(48))
        res = judge(lambda m: (seen.append(m), self.GOOD)[1], "Draw a castle", [("shot", png)])
        self.assertTrue(res["passed"])
        flat = json.dumps(seen[0])
        self.assertIn("Draw a castle", flat)
        self.assertEqual(base64.b64decode(seen[0][1]["images"][0]), png)
        import inspect
        self.assertEqual(list(inspect.signature(judge).parameters), ["chat", "objective", "images", "min_overall", "min_dimension"])  # no solver-text input exists

    def test_blocker_defect_and_garbage_replies(self):
        from harness.visual_eval import judge, RUBRIC
        png = imgcore.encode_png(4, 4, bytes(48))
        bad = json.dumps({"scores": {k: 5 for k in RUBRIC}, "defects": [{"description": "all black", "severity": "blocker"}]})
        self.assertFalse(judge(lambda m: bad, "o", [("s", png)])["passed"])
        with self.assertRaises(ValueError):
            judge(lambda m: "looks nice!", "o", [("s", png)])
        with self.assertRaises(ValueError):
            judge(lambda m: json.dumps({"scores": {k: 9 for k in RUBRIC}}), "o", [("s", png)])


@unittest.skipUnless(HAVE_CHROMIUM, "Chromium unavailable")
class WorkerAndToolEndToEnd(unittest.TestCase):
    def test_container_worker_logic_with_diagnostics_on_host_chromium(self):
        """Runs browser_worker.main (the code the container executes) against a temp workspace root."""
        import harness.browser_worker as bw
        from harness.visual_tools import worker_assets
        with tempfile.TemporaryDirectory() as d:
            write_site(Path(d))
            bw.ROOT = Path(d).resolve()
            args = {"timeout_s": 40, "entry": "blank.html", "screenshot": True, "diagnose": True, "perf_ms": 400, "width": 800, "height": 600,
                    "actions": [{"kind": "wait_for", "value": 200}, {"kind": "evaluate", "value": "1+1"}], **worker_assets()}
            r = bw.main(args)
            v = r["profile"]["visual"]
            self.assertTrue(v["diagnosed"])
            self.assertTrue(v["canvas"][0]["blank"])
            self.assertEqual(v["viewport"], [800, 600])
            self.assertEqual(r["evals"], ["2"])
            self.assertIn("frames", r["profile"]["perf"])
            r2 = bw.main({**args, "entry": "gl.html"})
            self.assertFalse(r2["profile"]["visual"]["canvas"][0]["blank"])
            self.assertGreater(r2["profile"]["visual"]["webgl"]["gl_counters"]["draw_calls"], 0)
            json.dumps(r2)

    def test_visual_app_tool_full_loop_and_gate(self):
        from types import SimpleNamespace
        from harness.visual_tools import t_visual_app
        from harness.visual_session import VisualSessions
        from harness.verification.providers import REGISTRY
        with tempfile.TemporaryDirectory() as d:
            ws, data = Path(d) / "ws", Path(d) / "data"
            (ws / "site").mkdir(parents=True); data.mkdir()
            write_site(ws / "site")
            cfg = SimpleNamespace(web={"enable_browser": True, "browser_provider": "host"})
            h = SimpleNamespace(visual_sessions=VisualSessions())
            ctx = SimpleNamespace(workspace=ws, data_dir=data, task_id="T1", svc=SimpleNamespace(cfg=cfg, h=h))
            denied = t_visual_app(SimpleNamespace(**{**ctx.__dict__, "svc": SimpleNamespace(cfg=SimpleNamespace(web={}), h=h)}), {"op": "start"})
            self.assertEqual(denied.status, "denied")
            try:
                self.assertEqual(t_visual_app(ctx, {"op": "start", "project": "site", "entry": "index.html"}).status, "ok")
                r = t_visual_app(ctx, {"op": "step", "actions": [{"kind": "click", "selector": "#btn"}, {"kind": "click", "selector": "#btn"}],
                                       "viewports": ["mobile", "desktop"], "profile_ms": 300, "baseline": {"name": "home"}})
                self.assertEqual(r.status, "ok", r.output)
                self.assertEqual(len(r.artifacts), 2)
                for art in r.artifacts:
                    self.assertEqual(imgcore.decode_png(Path(art["path"]).read_bytes())[0] in (375, 1280), True)
                self.assertIn("console-error", r.output)
                self.assertIn("baseline[mobile", r.output)
                rows = [_row("visual_app", 1, 2, r.provenance)]
                chk = REGISTRY["visual_render"].run({"min_viewports": 2}, None, SimpleNamespace(tool_calls=rows), "v")[0]
                self.assertEqual(chk.status, "fail")             # console error from the second click is a gated finding
                self.assertIn("console-error", " ".join(chk.failures))
                r2 = t_visual_app(ctx, {"op": "step", "actions": [{"kind": "navigate", "value": "wide.html"}], "diagnose": True})
                self.assertIn("layout/", r2.output) if "horizontal" in r2.output else None
                rows.append(_row("visual_app", 3, 4, r2.provenance))
            finally:
                t_visual_app(ctx, {"op": "close"})
            self.assertEqual(len(h.visual_sessions.items), 0)


if __name__ == "__main__":
    unittest.main()
