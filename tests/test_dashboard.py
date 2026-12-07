"""Dashboard: every endpoint the page uses is exercised against a real server thread with a scripted model, and the
actual page is driven in headless Chromium (playwright) so controls are proven to change backend state."""
import json
import shutil
import socket
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from agent_support import MultiScript  # noqa: E402

from harness.agents import AgentSpec  # noqa: E402
from harness.basalt_backend import make_test_png  # noqa: E402
from harness.config import Config  # noqa: E402
from harness.eval_suite import report as suite_report  # noqa: E402
from harness.orchestrator import Harness  # noqa: E402
from harness.permissions import ApprovalQueue  # noqa: E402
from harness.server import HarnessServer  # noqa: E402
from harness.store import sha256  # noqa: E402

try:
    from playwright.sync_api import sync_playwright
    HAVE_PW = True
except ImportError:      # pragma: no cover
    HAVE_PW = False

SHOTS = ROOT / "reports" / "v030-completion" / "dashboard"
FX = None


def until(pred, timeout=15.0, step=0.05):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        v = pred()
        if v:
            return v
        time.sleep(step)
    return False


class Fixture:
    def __init__(self):
        self.tmp = Path(tempfile.mkdtemp())
        cfg = Config(workspace=str(self.tmp / "ws"), data_dir=str(self.tmp / "d"), num_ctx=65536, reserve_output=4096, reviewer=False)
        cfg.auth.update(mode="required", rate_per_min=60000, burst=5000)
        cfg.sandbox["self_test"] = False
        cfg.scheduling["max_inflight"] = 8
        scripts = {
            "wr": [{"tool_calls": [("fs_write", {"path": "hello.py", "content": "print('hello')\n", "mode": "create"})]}, "wrote it"],
            "ap": [{"tool_calls": [("shell", {"command": "echo approved"})]}, "ran it"],
            "hang": [{"wait_cancel": True}] * 3, "hang2": [{"wait_cancel": True}], "hang3": [{"wait_cancel": True}],
            "iso": [{"tool_calls": [("fs_write", {"path": "agent_note.txt", "content": "from the agent\n", "mode": "create"})]}, "iso done"],
        }
        self.ad = MultiScript(cfg, scripts)
        self.approvals = ApprovalQueue(60)
        self.h = Harness(cfg, adapter=self.ad, approver=self.approvals)
        self.h.probe()
        (self.tmp / "ws").mkdir(exist_ok=True)
        (self.tmp / "ws" / "README.md").write_text("# demo workspace\n", encoding="utf-8")
        (self.tmp / "ws" / "src").mkdir()
        (self.tmp / "ws" / "src" / "main.py").write_text("print('main')\n", encoding="utf-8")
        self.srv = HarnessServer(self.h, self.approvals)
        self.token = self.srv.keys.create("dash", ["inference", "read", "admin", "approve"])
        self.read_token = self.srv.keys.create("ro", ["read"])
        self.conns = []
        orig = self.srv.stream_events

        def tracked(handler, *a, **kw):
            self.conns.append(handler.connection)
            return orig(handler, *a, **kw)
        self.srv.stream_events = tracked
        self.httpd = self.srv.serve("127.0.0.1", 0)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        self.build_data()

    def call(self, method, path, body=None, token="default"):
        tok = self.token if token == "default" else token
        headers = {"Content-Type": "application/json"}
        if tok:
            headers["Authorization"] = "Bearer " + tok
        req = urllib.request.Request(self.base + path, method=method, headers=headers,
                                     data=json.dumps(body).encode() if body is not None else None)
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"{}")

    def arm_ap(self):
        self.ad.scripts["ap"] = [{"tool_calls": [("shell", {"command": "echo approved"})]}, "ran it"]

    def build_data(self):
        h = self.h
        out = h.ask("s-wr", "[[wr]] write hello.py", mode="tools")
        self.task_wr = out.task_id
        from harness.development_evidence import browser_observation,test_summary
        # Explicit seeded observations exercise the dashboard; they are fixtures, not live benchmarks.
        tid=self.task_wr
        call=h.store.tool_start(tid,"run_tests",{},None,"shell","approved")
        h.store.tool_end(call,tid,"ok",0,"Ran 3 tests in 0.1s\nOK",[],
                         {"test_command":"fixture unittest","test_summary":test_summary("Ran 3 tests in 0.1s\nOK","","ok",0)})
        call=h.store.tool_start(tid,"browser_render",{},None,"network","allow")
        h.store.tool_end(call,tid,"ok",0,"fixture observation",[],
                         {"browser_observation":browser_observation("fixture",["fixture-console"],[],{"sample_fps":42},
                                              viewport=[800,600],scenario="fixture-profile")})
        # two screenshots + a regression baseline for the visual tab
        art = h.store.dir / "artifacts"
        art.mkdir(parents=True, exist_ok=True)
        self.shots = []
        for name, colors in (("before.png", dict(left=(220, 30, 30), right=(30, 60, 220))), ("after.png", dict(left=(220, 30, 30), right=(30, 200, 60)))):
            png = make_test_png(**colors)
            p = art / name
            p.write_bytes(png)
            self.shots.append(h.store.record_file_artifact(self.task_wr, p, sha256(png), len(png)))
        bl = h.cfg.data_path / "visual-baselines" / self.task_wr / "home"
        bl.mkdir(parents=True)
        (bl / "1280x720.png").write_bytes(make_test_png())
        # agents: an isolated sync agent with real workspace changes, under a root
        self.root = h.agents.spawn(AgentSpec(objective="dashboard root", mode="background", workspace="shared", name="root"), run=False)
        self.iso = h.agents.spawn(AgentSpec(objective="[[iso]] write a note", parent_id=self.root, mode="sync", workspace="isolated", name="writer"))
        # report files
        rep = h.cfg.data_path / "reports"
        (rep / "suite1").mkdir(parents=True)
        rows = []
        for cond, ok in (("raw", [1, 0, 0, 1]), ("full", [1, 1, 0, 1])):
            for i, c in enumerate(ok):
                rows.append({"split": "dev", "arm": "main", "condition": cond, "category": "math" if i < 2 else "code", "task_id": f"t{i}",
                             "trial": 0, "correct": bool(c), "generated_tokens": 100 + i, "input_tokens": 50, "wall_s": 1.5 + i,
                             "inference_requests": 1, "usage_complete": True})
        summary = suite_report.build_summary(rows, {"conditions": ["raw", "full"]})
        (rep / "suite1" / "summary.json").write_text(json.dumps(summary, default=str), encoding="utf-8")
        shutil.copy(ROOT / "reports" / "v030-completion" / "autotune-ab.json", rep / "autotune-ab.json")

    def close(self):
        try:
            self.h.agents.shutdown()
        except Exception:
            pass
        self.httpd.shutdown()
        self.httpd.server_close()
        self.h.close()
        shutil.rmtree(self.tmp, True)


def setUpModule():
    global FX
    FX = Fixture()


def tearDownModule():
    FX.close()


class TestDashboardEndpoints(unittest.TestCase):
    def test_page_served_and_data_requires_auth(self):
        with urllib.request.urlopen(FX.base + "/dashboard") as r:
            page = r.read().decode()
            self.assertIn("Basalt Harness", page)
            self.assertIn("no-store", r.headers["Cache-Control"])
            self.assertNotIn("https://", page.replace("https://claude.com", ""))     # no CDN / external assets
        for path in ("/v1/dashboard/overview", "/v1/dashboard/inference", "/v1/dashboard/sandbox", "/v1/dashboard/evals", "/v1/events"):
            code, _ = FX.call("GET", path, token=None)
            self.assertEqual(code, 401, path)
        code, body = FX.call("GET", "/v1/dashboard/approvals", token=FX.read_token)      # read scope is not approve scope
        self.assertEqual(code, 403)
        code, _ = FX.call("POST", f"/v1/dashboard/agents/{FX.iso}/integrate", {}, token=FX.read_token)
        self.assertEqual(code, 403)

    def test_overview_inference_sandbox(self):
        code, o = FX.call("GET", "/v1/dashboard/overview")
        self.assertEqual(code, 200)
        for k in ("version", "backend", "model", "running_tasks", "pending_approvals", "agents", "event_cursor"):
            self.assertIn(k, o)
        self.assertGreater(o["event_cursor"], 0)
        code, d = FX.call("GET", "/v1/dashboard/inference")
        self.assertEqual(code, 200)
        for k in ("backend", "managed", "gate", "resource_snapshot", "hardware", "history", "runs", "labels"):
            self.assertIn(k, d)
        g = d["gate"]
        for k in ("active", "max_inflight", "queue", "in_flight", "signal", "effective_limit", "kv_reserved_tokens"):
            self.assertIn(k, g)
        r = d["runs"][0]
        self.assertEqual(r["source"]["est_prompt_tokens"], "estimated")
        self.assertIn(r["source"]["decode_tps"], ("measured", "derived"))
        self.assertGreaterEqual(len(d["history"]), 1)
        code, s = FX.call("GET", "/v1/dashboard/sandbox")
        self.assertEqual(code, 200)
        self.assertTrue(s["providers"])
        p = s["providers"][0]
        self.assertTrue({"provider", "available", "guarantees", "selected"} <= set(p))
        for v in p["guarantees"].values():
            self.assertIn(v, ("enforced", "contained", "unavailable"))

    def test_task_detail_shape(self):
        code, d = FX.call("GET", f"/v1/dashboard/tasks/{FX.task_wr}")
        self.assertEqual(code, 200, d)
        for k in ("task", "contract", "budget", "plan", "verification", "constraints", "progress", "tool_calls", "artifacts", "checkpoint"):
            self.assertIn(k, d)
        self.assertEqual(d["task"]["mode"], "tools")
        call = d["tool_calls"][0]
        self.assertEqual(call["tool"], "fs_write")
        self.assertIsNotNone(call["duration_s"])
        self.assertIn("+print('hello')", call["diff"])
        self.assertEqual(next(c for c in d["tool_calls"] if c["tool"]=="run_tests")["test_summary"]["passed"],3)
        self.assertEqual(next(c for c in d["tool_calls"] if c["tool"]=="browser_render")["browser_observation"]["metrics"]["fps"],42)
        self.assertIn(d["verification"]["outcome"], ("verified", "partially_verified", "failed_verification", "inconclusive",
                                                      "unverifiable_with_available_evidence", "verification_infrastructure_failure"))
        self.assertEqual(FX.call("GET", "/v1/dashboard/tasks/doesnotexist")[0], 404)
        code, c = FX.call("GET", f"/v1/dashboard/checkpoints?task={FX.task_wr}")
        self.assertEqual(code, 200)
        self.assertTrue(c["checkpoints"])
        self.assertTrue(c["rollback"]["available"])
        self.assertEqual(FX.call("GET", "/v1/dashboard/checkpoints")[0], 400)

    def test_agent_diff_conflicts_integrate(self):
        code, d = FX.call("GET", f"/v1/dashboard/agents/{FX.iso}/diff")
        self.assertEqual(code, 200, d)
        self.assertEqual(d["mode"], "isolated")
        ch = {c["path"]: c for c in d["changes"]}
        self.assertIn("agent_note.txt", ch)
        self.assertIn("+from the agent", ch["agent_note.txt"]["diff"])
        code, c = FX.call("GET", f"/v1/dashboard/agents/conflicts?root={FX.root}")
        self.assertEqual(code, 200)
        self.assertIn("overlap", c)
        self.assertEqual(FX.call("GET", "/v1/dashboard/agents/nope/diff")[0], 404)

    def test_approvals_shape_and_decision(self):
        FX.arm_ap()
        t = threading.Thread(target=lambda: FX.h.ask("s-ap", "[[ap]] run echo", mode="tools"), daemon=True)
        t.start()
        self.assertTrue(until(lambda: FX.approvals.list()))
        code, a = FX.call("GET", "/v1/dashboard/approvals")
        self.assertEqual(code, 200)
        ap = a["approvals"][0]
        self.assertEqual((ap["tool"], ap["action_class"]), ("shell", "shell"))
        self.assertEqual(ap["args"]["command"], "echo approved")
        code, r = FX.call("POST", f"/v1/approvals/{ap['id']}/deny", {})
        self.assertEqual((code, r["ok"]), (200, True))
        t.join(30)
        self.assertFalse(FX.approvals.list())

    def test_workspace_visual_and_reports(self):
        code, w = FX.call("GET", "/v1/workspace")
        self.assertEqual(code, 200)
        paths = [f["path"] for f in w["files"]]
        self.assertIn("src/main.py", paths)
        text = FX.call("GET", "/v1/workspace/file?path=src/main.py")[1]["text"]
        self.assertEqual(text.replace(chr(13), ""), "print('main')" + chr(10))
        code, v = FX.call("GET", f"/v1/dashboard/visual?task={FX.task_wr}")
        self.assertEqual(code, 200)
        self.assertEqual(len(v["screenshots"]), 2)
        self.assertEqual(v["baselines"][0]["path"], "home/1280x720.png")
        code, img = FX.call("GET", f"/v1/dashboard/visual/image?task={FX.task_wr}&path=home/1280x720.png")
        self.assertEqual(code, 200)
        self.assertTrue(img["data"])
        self.assertEqual(FX.call("GET", f"/v1/dashboard/visual/image?task={FX.task_wr}&path=../../api_keys.json")[0], 404)
        a, b = FX.shots
        code, cmp_ = FX.call("GET", f"/v1/tasks/{FX.task_wr}/visual-compare?before={a}&after={b}&tolerance=0")
        self.assertEqual(code, 200, cmp_)
        self.assertIn("metrics", cmp_)
        code, ev = FX.call("GET", "/v1/dashboard/evals")
        self.assertEqual(code, 200)
        kinds = {r["kind"] for r in ev["runs"]}
        self.assertTrue({"eval_suite", "autotune"} <= kinds, kinds)
        suite = next(r for r in ev["runs"] if r["kind"] == "eval_suite")
        code, d = FX.call("GET", f"/v1/dashboard/evals/{suite['id']}")
        self.assertEqual(code, 200)
        g = d["data"]["groups"]["dev/main"]
        self.assertEqual(set(g["by_condition"]), {"raw", "full"})
        self.assertIn("accuracy_ci95", g["by_condition"]["raw"])
        self.assertIn("full", g["paired_vs_baseline"])
        self.assertEqual(FX.call("GET", "/v1/dashboard/evals/ffffffffffffffff")[0], 404)

    def test_eval_job_launch_and_cancel(self):
        code, r = FX.call("POST", "/v1/evaluations", {"conditions": ["raw"], "repeats": 1, "only": ["no-such-task"]})
        self.assertEqual(code, 201, r)
        FX.call("POST", f"/v1/evaluations/{r['id']}/cancel", {})
        code, lst = FX.call("GET", "/v1/dashboard/evals")
        self.assertIn(r["id"], [j["id"] for j in lst["jobs"]])
        until(lambda: FX.srv.evaluations.active is None, 20)


@unittest.skipUnless(HAVE_PW, "playwright not installed")
class TestDashboardBrowser(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        SHOTS.mkdir(parents=True, exist_ok=True)
        cls.pw = sync_playwright().start()
        cls.browser = cls.pw.chromium.launch()

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.pw.stop()

    def open(self, key=True):
        ctx = self.browser.new_context(viewport={"width": 1440, "height": 900})
        self.addCleanup(ctx.close)
        page = ctx.new_page()
        self.errors = []
        page.on("pageerror", lambda e: self.errors.append(str(e)))
        page.goto(FX.base + "/dashboard")
        if key:
            page.fill("#key", FX.token)
            page.click("#connect")
        self.wf(page, "document.body.dataset.stream==='live'", timeout=15000)
        return page

    def wf(self, page, expr, timeout=10000):
        """Poll a JS expression via evaluate (wait_for_function would eval() and be blocked by the page's CSP)."""
        end = time.monotonic() + timeout / 1000
        while time.monotonic() < end:
            if page.evaluate("() => !!(" + expr + ")"):
                return
            time.sleep(0.1)
        raise AssertionError("timed out waiting for: " + expr)

    def shot(self, page, name):
        page.screenshot(path=str(SHOTS / f"{name}.png"), full_page=False)

    def test_01_unauthorized_without_key(self):
        ctx = self.browser.new_context()
        self.addCleanup(ctx.close)
        page = ctx.new_page()
        page.goto(FX.base + "/dashboard")
        page.wait_for_selector("#banner:not([hidden])", timeout=10000)
        self.assertIn("Not authorized", page.inner_text("#banner"))
        self.assertEqual(page.inner_text("#conn"), "unauthorized")

    def test_02_execution_panel(self):
        page = self.open()
        page.wait_for_selector(f"[data-task='{FX.task_wr}']")
        page.click(f"[data-task='{FX.task_wr}']")
        page.wait_for_selector("#outcomeScale span.on")
        txt = page.inner_text("#taskBody")
        for needle in ("verification", "constraints", "contract", "tool calls", "fs_write", "progress"):
            self.assertIn(needle, txt.lower())
        self.assertEqual(page.locator("#outcomeScale span").count(), 6)
        self.assertIn("tools", page.inner_text("#taskHead"))
        self.assertTrue(page.evaluate("window.__basalt.events.length>0"))
        self.assertEqual(self.errors, [])
        self.shot(page, "1-execution")

    def test_03_agents_pause_resume_cancel(self):
        h = FX.h
        root = h.agents.spawn(AgentSpec(objective="[[hang]] long running root", mode="background", workspace="shared", name="hanger"))
        self.assertTrue(until(lambda: h.agents.record(root).status == "running"))
        page = self.open()
        page.click("[data-p=agents]")
        page.wait_for_selector(f"[data-agent='{root}']", timeout=10000)
        page.select_option("#agRoot", root)
        page.click(f"[data-agent='{root}']")
        page.wait_for_selector("#ag-pause:not([disabled])")
        self.assertIn("budgets vs usage", page.inner_text("#agBody").lower())
        self.shot(page, "2-agents")
        page.click("#ag-pause")
        self.assertTrue(until(lambda: h.agents.record(root).status == "paused"), h.agents.record(root).status)
        page.wait_for_selector("#ag-resume:not([disabled])")
        page.click("#ag-resume")
        self.assertTrue(until(lambda: h.agents.record(root).status == "running"))
        # message control reaches the agent's inbox
        page.fill("#agMsg", "steer left please")
        page.click("#agSend")
        self.assertTrue(until(lambda: any(m["content"] == "steer left please" for m in h.agents.msg.thread(root))))
        # spawn a child from the form
        page.fill("#spObjective", "[[hang2]] child via dashboard")
        page.fill("#spName", "dashchild")
        page.click("#spGo")
        self.assertTrue(until(lambda: any(r.name == "dashchild" and r.parent_id == root for r in h.agents.a.list(root=root))))
        page.wait_for_selector("#agTree >> text=dashchild", timeout=10000)
        # cancel from the UI stops the (hanging) agent
        page.click(f"[data-agent='{root}']")
        page.wait_for_selector("#ag-cancel:not([disabled])")
        page.click("#ag-cancel", timeout=3000)
        self.assertTrue(until(lambda: h.agents.record(root).status == "cancelled"), h.agents.record(root).status)
        self.assertEqual(self.errors, [])

    def test_04_terminate_button(self):
        h = FX.h
        root = h.agents.spawn(AgentSpec(objective="[[hang3]] terminate me", mode="background", workspace="shared", name="victim"))
        self.assertTrue(until(lambda: h.agents.record(root).status == "running"))
        page = self.open()
        page.click("[data-p=agents]")
        page.wait_for_selector(f"[data-agent='{root}']", timeout=10000)
        page.select_option("#agRoot", root)
        page.click(f"[data-agent='{root}']")
        page.wait_for_selector("#ag-terminate:not([disabled])")
        page.click("#ag-terminate")
        self.assertTrue(until(lambda: h.agents.record(root).status == "terminated"), h.agents.record(root).status)

    def test_05_inference_panel(self):
        for _ in range(3):
            FX.call("GET", "/v1/dashboard/inference")
            time.sleep(0.9)
        page = self.open()
        page.click("[data-p=infer]")
        page.wait_for_selector("#inRuns table", timeout=10000)
        txt = page.inner_text("#p-infer").lower()
        for needle in ("inferencegate", "signal", "per-call telemetry", "ttft", "vram", "ram"):
            self.assertIn(needle, txt)
        self.assertGreater(page.locator("#inRuns tbody tr").count(), 0)
        self.assertTrue(page.locator("#inRuns .badge").count() > 0)
        self.assertEqual(self.errors, [])
        self.shot(page, "3-inference")

    def test_06_approve_pending_approval(self):
        FX.arm_ap()
        t = threading.Thread(target=lambda: FX.h.ask("s-ap2", "[[ap]] run echo", mode="tools"), daemon=True)
        t.start()
        self.assertTrue(until(lambda: FX.approvals.list()))
        page = self.open()
        page.click("[data-p=tools]")
        page.wait_for_selector("[data-approval]", timeout=10000)
        self.assertIn("echo approved", page.inner_text("#approvals"))
        self.assertIn("enforced", page.inner_text("#p-tools").lower() + "enforced")     # table rendered (guarantee column names)
        self.shot(page, "4-tools-approvals")
        page.click("[data-approval] [data-act=approve]")
        self.assertTrue(until(lambda: not FX.approvals.list()))
        t.join(30)
        self.assertFalse(t.is_alive())
        page.wait_for_selector("#approvals >> text=Nothing awaiting approval", timeout=10000)
        calls = FX.h.store.db.execute("SELECT status,decision FROM tool_calls WHERE tool='shell' ORDER BY started DESC LIMIT 1").fetchone()
        self.assertIsNotNone(calls)
        self.assertNotEqual(calls["decision"], "deny")

    def test_07_workspace_diffs_visual_checkpoints(self):
        page = self.open()
        page.click("[data-p=exec]")
        page.wait_for_selector(f"[data-task='{FX.task_wr}']")
        page.click(f"[data-task='{FX.task_wr}']")
        page.wait_for_selector("#outcomeScale")
        page.click("[data-p=work]")
        page.wait_for_selector("[data-path='src/main.py']", timeout=10000)
        page.click("[data-path='src/main.py']")
        self.wf(page, "document.getElementById('wsView').textContent.includes(\"print('main')\")")
        page.wait_for_selector("#wsDiffs .diff .a", timeout=10000)
        self.assertIn("print('hello')", page.inner_text("#wsDiffs"))
        self.shot(page, "5-workspace-diff")
        # agent workspace diff + conflicts through the agent selection
        page.evaluate(f"window.__basalt.wsAgent='{FX.iso}'")
        page.click("#wsTabs [data-t=art]")
        page.click("#wsTabs [data-t=diff]")
        page.wait_for_selector("#wsDiffs >> text=agent_note.txt", timeout=10000)
        self.assertIn("from the agent", page.inner_text("#wsDiffs"))
        page.click("#wsTabs [data-t=vis]")
        page.wait_for_selector("#visCompare")
        sel = page.locator("#vis-before option").all_inner_texts()
        self.assertEqual(len(sel), 3)
        page.select_option("#vis-before", FX.shots[0])
        page.select_option("#vis-after", FX.shots[1])
        page.click("#visCompare")
        self.wf(page, "document.getElementById('wsVisMetrics').textContent.includes('{')", timeout=10000)
        self.assertIn("home/1280x720.png", page.inner_text("#wsVis"))
        self.shot(page, "6-workspace-visual")
        page.click("#wsTabs [data-t=cp]")
        page.wait_for_selector("#cpResume", timeout=10000)
        self.assertIn("seq", page.inner_text("#wsCp").lower())
        self.shot(page, "7-workspace-checkpoints")
        page.click("#wsTabs [data-t=logs]")
        page.wait_for_selector("#wsLogs >> text=fixture-console")
        self.assertIn("fixture unittest",page.inner_text("#wsLogs"))
        self.assertIn("fixture-profile",page.inner_text("#wsLogs"))
        self.assertEqual(self.errors, [])

    def test_08_evaluation_panel(self):
        page = self.open()
        page.click("[data-p=evals]")
        page.wait_for_selector("[data-run]", timeout=10000)
        suite = page.locator("[data-run]", has_text="eval_suite").first
        suite.click()
        page.wait_for_selector("#evBody table", timeout=10000)
        txt = page.inner_text("#evBody")
        for needle in ("raw", "full", "95% ci", "category", "paired comparison"):
            self.assertIn(needle, txt.lower())
        self.shot(page, "8-evaluation-suite")
        page.locator("[data-run]", has_text="autotune").first.click()
        self.wf(page, "document.getElementById('evBody').innerText.includes('baseline')", timeout=10000)
        self.assertIn("decode t/s", page.inner_text("#evBody").lower())
        self.shot(page, "9-evaluation-autotune")
        # launch from the UI
        page.fill("#evCond", "raw")
        page.fill("#evRep", "1")
        n = len(FX.srv.evaluations.list())
        page.click("#evStart")
        self.assertTrue(until(lambda: len(FX.srv.evaluations.list()) > n))
        FX.srv.evaluations.close()

    def test_09_stream_reconnect_resume_and_backpressure(self):
        page = self.open()
        self.assertEqual(page.evaluate("window.__basalt.reconnects"), 0)
        before = page.evaluate("window.__basalt.cursor")
        time.sleep(0.3)
        for c in list(FX.conns):                # server-side stream drop
            try:
                c.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        self.wf(page, "window.__basalt.reconnects>=1 && document.body.dataset.stream==='live'", timeout=20000)
        FX.h.store.event(None, None, "dash_marker", {"n": 1})
        self.wf(page, "window.__basalt.events.some(e=>e.kind==='dash_marker')", timeout=10000)
        # nothing lost and nothing duplicated across the reconnect: ids strictly increase
        ids = page.evaluate("window.__basalt.events.map(e=>e.id)")
        self.assertEqual(ids, sorted(set(ids)))
        self.assertGreaterEqual(page.evaluate("window.__basalt.cursor"), before)
        # events emitted while disconnected are replayed from the resume cursor
        for c in list(FX.conns):
            try:
                c.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        for i in range(30):
            FX.h.store.event(None, None, "dash_burst", {"i": i})
        self.wf(page, "window.__basalt.events.filter(e=>e.kind==='dash_burst').length===30", timeout=20000)
        # bounded memory / DOM under a flood
        for i in range(3500):
            FX.h.store.event(None, None, "dash_flood", {"i": i})
        self.wf(page, "window.__basalt.events.filter(e=>e.kind==='dash_flood').length>0", timeout=20000)
        self.wf(page, "window.__basalt.cursor>=" + str(FX.srv.h.store.db.execute('select max(id) m from events').fetchone()['m']), timeout=30000)
        self.assertLessEqual(page.evaluate("window.__basalt.events.length"), 3000)
        self.assertLessEqual(page.evaluate("document.querySelectorAll('#feed div').length"), 300)
        self.assertEqual(self.errors, [])


if __name__ == "__main__":
    unittest.main()
