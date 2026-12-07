"""visual_eval.grade_app: the eval suite's visual grader, exercised against real Chromium and the real task specs."""
import json
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from harness import visual_eval as VE  # noqa: E402
from harness.config import Config  # noqa: E402
from harness.eval_suite import graders as G  # noqa: E402

try:
    from harness.visual_session import VisualSession
    with VisualSession():
        pass
    HAVE_CHROMIUM, WHY = True, ""
except Exception as _e:  # noqa: BLE001
    HAVE_CHROMIUM, WHY = False, f"{type(_e).__name__}: {_e}"

DATA = Path(__file__).resolve().parents[1] / "harness" / "eval_suite" / "data"


def task_spec(task_id):
    for f in DATA.glob("*/autonomous_app_development.json"):
        d = json.loads(f.read_text(encoding="utf-8"))
        for t in (d if isinstance(d, list) else d.get("tasks", d)):
            if t["id"] == task_id:
                return t["grader"]
    raise KeyError(task_id)


COUNTER = """<!doctype html><html><head><meta charset="utf-8"><title>Counter</title></head><body>
<h1>Counter</h1><span id="count">0</span><button id="inc">+</button><button id="dec">-</button><button id="reset">reset</button>
<script>let n=0;const o=document.getElementById('count');
document.getElementById('inc').onclick=()=>{n++;o.textContent=n};
document.getElementById('dec').onclick=()=>{n=Math.max(0,n-1);o.textContent=n};
document.getElementById('reset').onclick=()=>{n=0;o.textContent=n};</script></body></html>"""
BROKEN_INC = COUNTER.replace("n++;o.textContent=n", "n+=2;o.textContent=n")
NO_RESET = COUNTER.replace('<button id="reset">reset</button>', "")
THROWS = COUNTER.replace("<script>", "<script>setTimeout(()=>{throw new Error('boom')},0);")
BLANK = "<!doctype html><html><head><meta charset='utf-8'></head><body></body></html>"
TIP = """<!doctype html><html><body><input id="bill"><input id="pct"><input id="people"><div id="each"></div>
<script>function u(){const b=+bill.value,p=+pct.value,n=+people.value;each.textContent=(n>0)?(b*(1+p/100)/n).toFixed(2):'Invalid'}
for(const e of [bill,pct,people])e.addEventListener('input',u)</script></body></html>"""


def host_cfg(**web):
    c = Config()
    c.web = {**c.web, "enable_browser": True, "browser_provider": "host", **web}
    return c


class TestMatching(unittest.TestCase):
    def test_numeric_tokens_are_not_substrings(self):
        self.assertTrue(VE._text_matches("2", "2"))
        self.assertTrue(VE._text_matches("Total: $46.00 each", "46.00"))
        self.assertFalse(VE._text_matches("12", "2"))
        self.assertFalse(VE._text_matches("2.5", "2"))
        self.assertTrue(VE._text_matches("Invalid people", "invalid"))

    def test_unsafe_file_names_are_rejected(self):
        with tempfile.TemporaryDirectory() as d:
            for bad in ("../x.html", "/etc/x", "C:/x.html"):
                with self.assertRaises(ValueError):
                    VE._safe_write(Path(d), {bad: "x"})

    def test_browser_not_authorised_is_ungraded_never_passed(self):
        r = VE.grade_app({"index.html": COUNTER}, task_spec("autonomous_app_development.d1")["spec"], config=Config())
        self.assertIsNone(r["passed"])


@unittest.skipUnless(HAVE_CHROMIUM, "Chromium via Playwright unavailable: " + WHY)
class TestHostChromium(unittest.TestCase):
    def grade(self, html, task="autonomous_app_development.d1", **kw):
        return VE.grade_app({"index.html": html}, task_spec(task)["spec"], config=host_cfg(), **kw)

    def ids(self, r):
        return {c["id"]: c["passed"] for c in r["checks"]}

    def test_correct_counter_passes_every_check(self):
        r = self.grade(COUNTER)
        self.assertTrue(r["passed"], r["checks"])
        self.assertTrue(all(c["passed"] for c in r["checks"]))
        self.assertIn("step2_expect_text:#count", self.ids(r))

    def test_wrong_behaviour_fails_the_specific_check(self):
        r = self.grade(BROKEN_INC)
        self.assertFalse(r["passed"])
        self.assertFalse(self.ids(r)["step2_expect_text:#count"])

    def test_missing_required_selector_fails(self):
        r = self.grade(NO_RESET)
        self.assertFalse(r["passed"])
        self.assertFalse(self.ids(r)["selector:#reset"])

    def test_console_exception_fails(self):
        r = self.grade(THROWS)
        self.assertFalse(r["passed"])
        self.assertFalse(self.ids(r)["no_console_errors"])

    def test_blank_page_fails(self):
        r = self.grade(BLANK)
        self.assertFalse(r["passed"])
        self.assertFalse(self.ids(r)["page_not_blank"])

    def test_blank_canvas_fails(self):
        html = "<!doctype html><html><body><canvas id=c width=200 height=100></canvas><p>x</p></body></html>"
        r = VE.grade_app({"index.html": html}, {"steps": []}, config=host_cfg())
        self.assertFalse(r["passed"])
        self.assertFalse(self.ids(r)["canvas_not_blank"])

    def test_computed_color_and_uniform_spacing_checks(self):
        html = """<!doctype html><style>.row{display:flex;gap:12px}.tile{width:40px;height:40px;background:#008000}</style>
                  <div class=row><div class=tile>A</div><div class=tile>B</div><div class=tile>C</div></div>"""
        spec = {"steps": [{"expect_color": {"selector": ".tile", "property": "background-color", "expected": "#008000"}},
                          {"expect_spacing": {"selector": ".tile", "axis": "x", "expected": 12, "tolerance": .1}}]}
        ok = VE.grade_app({"index.html": html}, spec, config=host_cfg())
        self.assertTrue(ok["passed"], ok["checks"])
        wrong = html.replace("#008000", "#ff0000").replace("gap:12px", "gap:16px")
        bad = VE.grade_app({"index.html": wrong}, spec, config=host_cfg())
        self.assertFalse(bad["passed"])
        self.assertFalse(self.ids(bad)["step0_expect_color:.tile"])
        self.assertFalse(self.ids(bad)["step1_expect_spacing:.tile"])

    def test_type_replaces_value_and_select_task_spec(self):
        r = self.grade(TIP, "autonomous_app_development.d3")
        self.assertTrue(r["passed"], r["checks"])

    def test_vision_judge_is_recorded_and_gates_only_when_asked(self):
        def chat(messages):
            assert any(m.get("images") for m in messages)
            scores = {k: 5 for k in VE.RUBRIC}
            return json.dumps({"scores": scores, "defects": [], "observations": [], "verdict": "pass"})
        r = self.grade(COUNTER, chat=chat)
        self.assertTrue(r["passed"])
        self.assertTrue(self.ids(r)["vision_judge"])

        def bad(messages):
            return json.dumps({"scores": {k: 0 for k in VE.RUBRIC}, "defects": [], "observations": [], "verdict": "fail"})
        spec = {**task_spec("autonomous_app_development.d1")["spec"], "judge": "gate"}
        r = VE.grade_app({"index.html": COUNTER}, spec, config=host_cfg(), chat=bad)
        self.assertFalse(r["passed"])
        r = self.grade(COUNTER, chat=bad)                     # advisory by default
        self.assertTrue(r["passed"])
        self.assertFalse(self.ids(r)["vision_judge"])

    def test_through_the_eval_grader_guard(self):
        task = {"id": "autonomous_app_development.d1", "prompt": "build a counter", "grader": task_spec("autonomous_app_development.d1")}
        ctx = G.GradeContext(visual=lambda files, spec: VE.grade_app(files, spec, config=host_cfg()), condition="raw")
        g = G.grade(task, "```html\n" + COUNTER + "\n```", ctx)
        self.assertTrue(g.correct, g.detail)
        g = G.grade(task, "```html\n" + BROKEN_INC + "\n```", ctx)
        self.assertFalse(g.correct)

    def test_default_resolution_in_graders_finds_grade_app(self):
        self.assertTrue(callable(getattr(VE, "grade_app")))


class TestContainerSelection(unittest.TestCase):
    def test_docker_provider_uses_the_container_not_the_host(self):
        calls = []

        class Res:
            status = "ok"

            def __init__(self, out):
                self.output = out

        def render(args):
            calls.append(args)
            checks = [{"selector": c["selector"], "kind": c["kind"], "actual": 1 if c["kind"] == "count" else "2",
                       "expected": c.get("expected"), "pass": False} for c in args.get("checks", [])]
            m = {"profile": {"checks": checks, "visual": {"console_errors": [], "exceptions": [], "canvas": []}}}
            return Res("[evidence E0] t\nhello\nBrowser measurements (untrusted page evidence): " + json.dumps(m) + "\nInjection flags: []")
        cfg = Config()
        cfg.web = {**cfg.web, "enable_browser": True, "browser_provider": "docker"}
        spec = {"steps": [{"do": "click", "selector": "#inc"}, {"expect_text": ["#count", "2"]}]}
        r = VE.grade_app({"index.html": COUNTER}, spec, config=cfg, container_render=render)
        self.assertTrue(r["passed"], r["checks"])
        self.assertEqual(calls[1]["actions"], [{"kind": "click", "selector": "#inc"}])      # replayed before the expectation
        self.assertEqual(calls[0]["project"], ".")


def _docker_browser_ready():
    if not shutil.which("docker"):
        return False
    try:
        r = subprocess.run(["docker", "image", "inspect", "basalt-browser:1.51.0"], capture_output=True, timeout=20)
        return r.returncode == 0
    except Exception:  # noqa: BLE001
        return False


@unittest.skipUnless(HAVE_CHROMIUM and _docker_browser_ready(), "docker browser image unavailable")
class TestRealContainer(unittest.TestCase):
    def test_container_provider_grades_a_real_app(self):
        cfg = Config()
        cfg.web = {**cfg.web, "enable_browser": True, "browser_provider": "docker"}
        spec = task_spec("autonomous_app_development.d1")["spec"]
        ok = VE.grade_app({"index.html": COUNTER}, spec, config=cfg)
        if ok["passed"] is None:
            self.skipTest("container unavailable: " + ok.get("detail", ""))
        self.assertTrue(ok["passed"], ok["checks"])
        bad = VE.grade_app({"index.html": BROKEN_INC}, spec, config=cfg)
        self.assertFalse(bad["passed"])


if __name__ == "__main__":
    unittest.main()
