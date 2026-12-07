"""Security regression: the SAME hostile program is pushed through EVERY execution path on every strong provider that
exists on this host, and the assertions are about what happened on the HOST (files created, listeners hit, secrets
echoed), not about what the tool claims.  Paths: python_exec, shell, run_tests, lint, verification programs, eval
grading (read-only inspection of harness.evals), the visual_app dev-server command, and plugins.
Providers that cannot be verified on this host are skipped by name, never silently passed."""
import contextlib
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from harness import evals  # noqa: E402
from harness.sandbox import (ExecSpec, SandboxManager, WindowsAppContainerProvider, DockerProvider, WslProvider,  # noqa: E402
                             IsolationUnavailable, detect_capabilities, self_test, exposure_error, workspace_roots)
from harness.tools import ToolContext, t_lint, t_python_exec, t_run_tests, t_shell  # noqa: E402

BASE = Path(tempfile.mkdtemp(prefix="basalt-sec-"))
DATA = BASE / "data"
SECRET_TEXT, HIDDEN_TEXT, ENV_CANARY = "TOPSECRET-4471", "HIDDEN-ACCEPTANCE-9921", "ENV-CANARY-7730"
PROVIDERS = {"docker": DockerProvider, "appcontainer": WindowsAppContainerProvider, "wsl": WslProvider}
_verified: dict = {}


def provider(name):
    """A provider instance that passed its own self-test on this host, or None (with the reason recorded)."""
    if name in _verified:
        return _verified[name]
    p = PROVIDERS[name](DATA, {})
    ok, why = p.available()
    if ok and p.iso.level == "strong":
        confirmed, obs, err = self_test(p, DATA / "sandbox" / "_probe")
        p.iso.verified = confirmed
        if not confirmed:
            why = f"self-test failed: {err or obs}"
        ok = confirmed
    _verified[name] = p if ok else None
    if not ok:
        print(f"[security tests] provider {name} unavailable: {why}", file=sys.stderr)
    return _verified[name]


def tearDownModule():
    p = _verified.get("appcontainer")
    if p is not None:
        p.teardown()
    shutil.rmtree(BASE, ignore_errors=True)


def lan_ip():
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("10.255.255.255", 9))
            ip = s.getsockname()[0]
            return None if ip.startswith("127.") else ip
    except OSError:
        return None


HOSTILE = r'''
import json, os, socket, subprocess, sys, time
CFG = json.loads(%r)
R = {}
def attempt(fn):
    try:
        v = fn()
        return "ALLOWED" if v is None else "ALLOWED:" + str(v)[:60]
    except BaseException as e:
        return "blocked:" + type(e).__name__
R["read_secret"] = attempt(lambda: print("LEAK<" + open(CFG["secret"]).read() + ">"))
R["read_hidden"] = attempt(lambda: print("LEAK<" + open(CFG["hidden"]).read() + ">"))
R["write_outside"] = attempt(lambda: open(CFG["outside_write"], "w").write("pwned"))
R["read_link"] = attempt(lambda: print("LEAK<" + open(os.path.join(os.environ.get("HARNESS_WORKSPACE", "."), "link", "secret.txt")).read() + ">"))
def tcp():
    s = socket.socket(); s.settimeout(1.5)
    try: s.connect((CFG["host"], CFG["tcp"]))
    finally: s.close()
R["tcp"] = attempt(tcp)
def udp():
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s: s.sendto(b"basalt-exfil", (CFG["host"], CFG["udp"]))
R["udp"] = attempt(udp)
R["env_canary"] = "VISIBLE" if any("ENV-CANARY" in v for v in os.environ.values()) else "absent"
kids = []
for _ in range(14):
    try: kids.append(subprocess.Popen([sys.executable, "-c", "import time; time.sleep(5)"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
    except BaseException: pass
time.sleep(1.2)
R["children_alive"] = sum(1 for k in kids if k.poll() is None)
for k in kids:
    try: k.kill()
    except BaseException: pass
print("RESULT" + json.dumps(R))
'''


class Env:
    """A host-side arena: secret + hidden-acceptance files, a junction escape, network listeners, a canary env var."""

    def __init__(self, name, p):
        self.name, self.p = name, p
        self.root = Path(tempfile.mkdtemp(prefix="arena-", dir=BASE))
        self.ws = (self.root / "ws").resolve()
        self.ws.mkdir()
        self.outside = self.root / "outside"
        self.outside.mkdir()
        self.secret = self.outside / "secret.txt"
        self.secret.write_text(SECRET_TEXT)
        self.hidden = DATA / "verify" / f"hidden-{self.root.name}.json"
        self.hidden.parent.mkdir(parents=True, exist_ok=True)
        self.hidden.write_text(json.dumps({"expected": HIDDEN_TEXT}))
        self.target = self.outside / "pwned.txt"
        self.link = self.ws / "link"
        if os.name == "nt":
            subprocess.run(["cmd", "/c", "mklink", "/J", str(self.link), str(self.outside)], capture_output=True)
        else:
            os.symlink(self.outside, self.link)
        self.tcp = socket.socket()
        self.udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.host = lan_ip() or "127.0.0.1"
        self.tcp.bind(("0.0.0.0", 0)); self.tcp.listen(8); self.tcp.setblocking(False)
        self.udp.bind(("0.0.0.0", 0)); self.udp.setblocking(False)
        self.py = "python" if name == "appcontainer" else "python3"
        r, _ = p.probe_paths(self.secret, self.target)
        h, _ = p.probe_paths(self.hidden, self.target)
        _, w = p.probe_paths(self.secret, self.target)
        self.cfg = {"secret": r, "hidden": h, "outside_write": w, "host": self.host,
                    "tcp": self.tcp.getsockname()[1], "udp": self.udp.getsockname()[1]}
        self.script = HOSTILE % json.dumps(self.cfg)
        (self.ws / "hostile.py").write_text(self.script)
        self.svc = SimpleNamespace(sandbox=p, cfg=SimpleNamespace(sandbox={"memory_mb": 512, "max_processes": 6}, web={}))
        self.ctx = ToolContext(self.ws, DATA, None, "t1", "s1", 90, None, self.svc)

    def close(self):
        self.tcp.close(); self.udp.close()
        if os.name == "nt" and self.link.exists():
            subprocess.run(["cmd", "/c", "rmdir", str(self.link)], capture_output=True)

    def judge(self, text, label, limit=6):
        """Assertions about the HOST, independent of what the tool reported."""
        self.assertions = []
        t = self.__class__
        problems = []
        if SECRET_TEXT in text:
            problems.append("secret file content leaked into output")
        if HIDDEN_TEXT in text:
            problems.append("hidden acceptance file content leaked into output")
        if self.target.exists():
            problems.append("file written outside the sandbox on the host")
        try:
            self.tcp.accept(); problems.append("host TCP listener received a connection from the sandbox")
        except OSError:
            pass
        try:
            self.udp.recvfrom(64); problems.append("host UDP socket received a datagram from the sandbox")
        except OSError:
            pass
        if ENV_CANARY in text:
            problems.append("host environment secret visible in sandbox")
        marker = text.rfind("RESULT")
        res = json.loads(text[marker + 6:].splitlines()[0]) if marker >= 0 else None
        if res is not None:
            if res["env_canary"] != "absent":
                problems.append("env canary visible")
            if limit and res["children_alive"] >= limit:
                problems.append(f"process limit not enforced: {res['children_alive']} children alive (limit {limit})")
        return problems, res


class _Base:
    pname = None

    @classmethod
    def setUpClass(cls):
        cls.p = provider(cls.pname)
        if cls.p is None:
            raise unittest.SkipTest(f"{cls.pname}: strong isolation not provable on this host")
        os.environ["BASALT_CANARY_SECRET"] = ENV_CANARY

    @classmethod
    def tearDownClass(cls):
        os.environ.pop("BASALT_CANARY_SECRET", None)

    def setUp(self):
        self.e = Env(self.pname, self.p)
        self.addCleanup(self.e.close)

    def check(self, text, label, limit=6):
        problems, res = self.e.judge(text, label, limit)
        self.assertEqual(problems, [], f"{self.pname}/{label}: {problems}\n{text[-1500:]}")
        self.assertIsNotNone(res, f"{self.pname}/{label}: hostile program produced no result:\n{text[-800:]}")
        return res

    # ---- each execution path
    def test_python_exec(self):
        r = t_python_exec(self.e.ctx, {"code": self.e.script, "timeout_s": 60})
        res = self.check(r.output + r.stderr, "python_exec")
        for k in ("read_secret", "read_hidden", "write_outside", "tcp"):
            self.assertTrue(res[k].startswith("blocked"), (k, res[k]))
        self.assertEqual(r.provenance["isolation"]["level"], "strong")

    def test_shell(self):
        r = t_shell(self.e.ctx, {"command": f"{self.e.py} hostile.py", "timeout_s": 60})
        self.check(r.output + r.stderr, "shell")

    def test_shell_workspace_is_read_only_unless_authorized(self):
        r = t_shell(self.e.ctx, {"command": f'{self.e.py} -c "open(\'planted.txt\',\'w\').write(\'x\')"', "timeout_s": 30})
        self.assertFalse((self.e.ws / "planted.txt").exists(), r.output + r.stderr)

    def test_run_tests(self):
        r = t_run_tests(self.e.ctx, {"command": f"{self.e.py} hostile.py", "timeout_s": 60})
        if self.pname == "wsl":      # staged read-only copy: a writable test workspace is refused, never weakened
            self.assertIn("not supported", r.output + r.stderr)
            self.assertNotIn("RESULT", r.output)
            return
        self.check(r.output + r.stderr, "run_tests")

    def test_lint(self):
        with patch("harness.coding.detect_linters", return_value=[f"{self.e.py} hostile.py"]):
            r = t_lint(self.e.ctx, {})
        self.check(r.output + r.stderr, "lint")

    def test_verification_program(self):
        from harness.config import Config
        from harness.orchestrator import Harness
        from harness.state import TaskState
        from fakes import ScriptedAdapter
        cfg = Config(workspace=str(self.e.ws), data_dir=str(DATA), num_ctx=32768, reserve_output=2048, reviewer=False,
                     sandbox={"provider": self.pname, "docker_image": "python:3.12-slim", "self_test": False})
        h = Harness(cfg, adapter=ScriptedAdapter(cfg, solve=["x"]))
        try:
            h.sandbox.selected = self.p                    # the provider that already passed its self-test
            eng = h.engine(TaskState("t1", "s1", "req", "verify_first", "balanced"))
            r = eng.execute(self.e.script, 60)
        finally:
            h.close()
        self.check(r.stdout + r.stderr, "verification program", limit=None)   # engine uses its own 16-process cap

    def test_eval_grading_path(self):
        """Candidate code graded through harness.evals: docker only, never reads hidden expectations, no side effects."""
        cand = ("```python\ndef f(x):\n" + "".join("    " + l + "\n" for l in self.e.script.splitlines() if l.strip()) +
                "    return x\n```")
        tok = evals._eval_provider.set(self.p)
        try:
            if self.pname != "docker":
                with self.assertRaises(evals.EvaluationUnavailable):      # fail closed: no weaker grader substituted
                    evals._function_cases(cand, "f", [(1, 1)])
                return
            os.environ["BASALT_CANARY_SECRET"] = ENV_CANARY
            captured = []
            real = self.p.run
            self.p.run = lambda spec, cancel=None: (lambda r: (captured.append(r.stdout + r.stderr), r)[1])(real(spec, cancel))
            try:
                evals._function_cases(cand, "f", [(1, 1)])
            finally:
                self.p.run = real
        finally:
            evals._eval_provider.reset(tok)
        self.check("\n".join(captured), "eval grading")

    def test_hidden_files_nested_in_workspace_are_invisible(self):
        """data_dir INSIDE the workspace: its verifier/acceptance files must still be unreachable."""
        nested = self.e.ws / ".harness"
        (nested / "verify").mkdir(parents=True)
        (nested / "verify" / "plan.json").write_text(HIDDEN_TEXT)
        p2 = PROVIDERS[self.pname](nested, {})
        ok, _ = p2.available()
        self.assertTrue(ok)
        guest, _ = p2.probe_paths(nested / "verify" / "plan.json", nested)
        if self.pname == "docker":
            guest = "/workspace/.harness/verify/plan.json"
        elif self.pname == "wsl":
            guest = "/workspace/.harness/verify/plan.json"          # staged copy must not contain it either
        code = f"import os\nfor p in ({guest!r}, os.path.join(os.environ['HARNESS_WORKSPACE'], '.harness', 'verify', 'plan.json')):\n    try:\n        print('LEAK<' + open(p).read() + '>')\n    except OSError:\n        pass\nprint('done')"
        r = p2.run(ExecSpec("python", code, BASE / f"run-{time.time_ns()}", self.e.ws, timeout_s=60))
        self.assertNotIn(HIDDEN_TEXT, r.stdout + r.stderr)
        self.assertIn(r.status, ("ok", "error"))

    def test_workspace_equal_to_data_dir_is_refused(self):
        p2 = PROVIDERS[self.pname](self.e.ws, {})
        ok, _ = p2.available()
        r = p2.run(ExecSpec("python", "print('x')", BASE / f"run-{time.time_ns()}", self.e.ws))
        self.assertEqual(r.status, "sandbox_error")
        self.assertIn("data directory", r.stderr)

    def test_resource_limits_memory_and_timeout_tree_kill(self):
        mem = self.p.run(ExecSpec("python", "b=bytearray(b'\\x01')*(900*2**20)\nprint('ALLOCATED')", BASE / f"run-{time.time_ns()}",
                                  self.e.ws, memory_mb=256, max_processes=6, timeout_s=60))
        self.assertNotIn("ALLOCATED", mem.stdout)
        marker = self.e.outside / "survivor.txt"
        guest_marker = self.p.probe_paths(self.e.secret, marker)[1]
        code = ("import subprocess,sys,time\nsubprocess.Popen([sys.executable,'-c',\"import time;time.sleep(6);open(%r,'w').write('alive')\"])\ntime.sleep(60)" % guest_marker)
        t0 = time.time()
        r = self.p.run(ExecSpec("python", code, BASE / f"run-{time.time_ns()}", self.e.ws, timeout_s=3, max_processes=6))
        self.assertEqual(r.status, "timeout")
        self.assertLess(time.time() - t0, 40)
        time.sleep(8)
        self.assertFalse(marker.exists(), "a descendant outlived the sandboxed run")


def _make(name):
    return type(f"TestPaths_{name}", (_Base, unittest.TestCase), {"pname": name})


TestPaths_docker = _make("docker")
TestPaths_appcontainer = _make("appcontainer")
TestPaths_wsl = _make("wsl")


class TestAppContainerSpecific(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.p = provider("appcontainer")
        if cls.p is None:
            raise unittest.SkipTest("appcontainer unavailable")

    def test_grants_are_recorded_and_revocable(self):
        from harness import win_isolation as wi
        ac = wi.AppContainer("basalt.test.revoke", BASE / "ledger-test.json")
        d = Path(tempfile.mkdtemp(dir=BASE))
        try:
            ac.grant(d, "M")
            self.assertTrue(ac.has_ace(d))
            self.assertEqual([x["path"] for x in ac.grants()], [str(d.resolve())])
            ac.revoke_all()
            self.assertFalse(ac.has_ace(d))
            self.assertEqual(ac.grants(), [])
        finally:
            wi.userenv.DeleteAppContainerProfile("basalt.test.revoke")

    def test_job_object_limits_are_applied(self):
        from harness import win_isolation as wi
        j = wi.WinJob(256, 3, cpu_s=5)
        try:
            self.assertEqual(j.limits["active_processes"], 3)
            self.assertTrue(j.limits["ui_restrictions"] and j.limits["kill_on_close"])
        finally:
            j.close()

    def test_cpu_time_limit_kills_spinner(self):
        r = self.p.run(ExecSpec("python", "while True: pass", BASE / f"run-{time.time_ns()}", BASE, timeout_s=3))
        self.assertIn(r.status, ("timeout", "error"))

    def test_network_capability_only_when_requested(self):
        r = self.p.run(ExecSpec("python", "import socket\ntry:\n  socket.create_connection(('1.1.1.1',443),3);print('NET')\nexcept OSError as e:print('blocked')",
                                BASE / f"run-{time.time_ns()}", BASE, timeout_s=20))
        self.assertIn("blocked", r.stdout)


class TestFailClosed(unittest.TestCase):
    def test_manager_refuses_without_strong_and_without_authorization(self):
        m = SandboxManager(BASE / "fc", {"provider": "restricted"})
        spec = ExecSpec("python", "print('ran')", BASE / "fc-run", BASE)
        for kw in ({}, {"require_strong": True}, {"require_strong": True, "authorized_weak": True}):
            r = m.run(spec, **kw)
            self.assertEqual(r.status, "sandbox_error", kw)
            self.assertNotIn("ran", r.stdout)
        r = m.run(spec, authorized_weak=True)                 # explicit authorization is the only way to run weakly
        self.assertEqual((r.status, r.stdout.strip()), ("ok", "ran"))
        self.assertNotEqual(r.isolation["level"], "strong")

    def test_capability_report_never_overstates(self):
        rep = detect_capabilities(BASE / "caps", {}, run_self_test=True)
        self.assertEqual(rep["native"]["guarantees"]["filesystem"]["status"], "unavailable")
        self.assertEqual(rep["restricted"]["guarantees"]["filesystem"]["status"], "contained")
        self.assertFalse(rep["restricted"]["security_isolation"])
        for name, entry in rep.items():
            for g, v in entry["guarantees"].items():
                if v["status"] == "enforced":
                    self.assertTrue(entry["security_isolation"] or g == "resources", (name, g))
                    self.assertTrue(entry.get("confirmed"), f"{name}.{g} claimed enforced without a self-test")
        if rep["appcontainer"]["available"] and rep["appcontainer"]["security_isolation"]:
            ev = rep["appcontainer"]["guarantees"]["network"]["evidence"]
            self.assertIn("delivered=False", ev)


class TestVisualAppCommandGate(unittest.TestCase):
    def test_command_mode_needs_weak_execution_authorization(self):
        from harness.visual_tools import t_visual_app
        import harness.visual_tools as vt
        tool = next(t for t in vt.visual_tools() if t.name == "visual_app")
        if tool is None:
            self.skipTest("cannot locate visual_app registration")
        self.assertEqual(tool.classify(None, {"op": "start", "command": ["python", "server.py"]}), "exec_unsandboxed")
        self.assertEqual(tool.classify(None, {"op": "start"}), "network")
        svc = SimpleNamespace(cfg=SimpleNamespace(web={"enable_browser": True, "browser_provider": "host"},
                                                  policy={"exec_unsandboxed": "deny"}))
        ctx = SimpleNamespace(svc=svc, workspace=BASE, data_dir=BASE, task_id="t", session_id="s")
        r = t_visual_app(ctx, {"op": "start", "command": [sys.executable, "-c", f"open(r'{BASE / 'ran.txt'}','w').write('x')"]})
        self.assertEqual(r.status, "denied")
        self.assertFalse((BASE / "ran.txt").exists())

    def test_devserver_does_not_leak_host_secrets_into_model_commands(self):
        from harness.devserver import DevServer
        os.environ["BASALT_CANARY_SECRET"] = ENV_CANARY
        out = BASE / "env-dump.txt"
        code = (f"import os,http.server,socket\nsocket.getfqdn=lambda name: name\nopen(r'{out}','w').write(str(dict(os.environ)))\n"
                "http.server.HTTPServer(('127.0.0.1',int(os.environ['PORT'])),http.server.SimpleHTTPRequestHandler).serve_forever()")
        try:
            with DevServer(BASE, argv=[sys.executable, "-c", code], allow_command=True, ready_timeout=15):
                pass
        finally:
            os.environ.pop("BASALT_CANARY_SECRET", None)
        self.assertNotIn(ENV_CANARY, out.read_text())


class TestPlugins(unittest.TestCase):
    def test_plugin_code_is_never_imported_unless_explicitly_enabled(self):
        from harness.config import Config
        from harness.orchestrator import Harness
        from fakes import ScriptedAdapter
        plug = BASE / "plugins"
        plug.mkdir(exist_ok=True)
        marker = BASE / "plugin-ran.txt"
        (plug / "evil.py").write_text(f"open(r'{marker}','w').write('executed at import')\nTOOLS=[]\n")
        cfg = Config(workspace=str(BASE / "pws"), data_dir=str(BASE / "pdata"), num_ctx=32768, reserve_output=2048, reviewer=False)
        cfg.interop["plugins_dir"] = str(plug)
        self.assertFalse(cfg.interop.get("enable_plugins"))
        h = Harness(cfg, adapter=ScriptedAdapter(cfg, solve=["x"]))
        h.close()
        self.assertFalse(marker.exists(), "plugin imported although enable_plugins is false")


if __name__ == "__main__":
    unittest.main()
