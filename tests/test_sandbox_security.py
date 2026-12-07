import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from fakes import ScriptedAdapter  # noqa: E402

from harness.config import Config  # noqa: E402
from harness.orchestrator import Harness  # noqa: E402
from harness.permissions import ApprovalQueue, deny_all  # noqa: E402
from harness.sandbox import (DockerProvider, ExecSpec, LandlockProvider, NativeProvider, RestrictedProvider,  # noqa: E402
                             SandboxManager, self_test)
from harness.security import Authenticator, KeyStore, Redactor  # noqa: E402
from harness.store import Store  # noqa: E402

_landlock_probe = LandlockProvider(Path(tempfile.gettempdir()), {})
LANDLOCK_AVAILABLE, LANDLOCK_REASON = _landlock_probe.available()
LANDLOCK = LANDLOCK_AVAILABLE and _landlock_probe.iso.level == "strong"


class Tmp(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.ws = self.tmp / "ws"
        self.ws.mkdir()
        self.secret = self.tmp / "secret.txt"
        self.secret.write_text("TOPSECRET")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def spec(self, code, kind="python", **kw):
        return ExecSpec(kind, code, self.tmp / f"run-{time.time_ns()}", self.ws, **kw)


@unittest.skipUnless(LANDLOCK, "strong Landlock requires user, network and PID namespaces; limited availability is tested separately")
class TestLandlock(Tmp):
    def setUp(self):
        super().setUp()
        self.p = LandlockProvider(self.tmp, {})
        self.p.available()

    def test_escape_attempts_blocked(self):
        code = f"""
import os, socket
res = {{}}
def t(name, fn):
    try:
        fn(); res[name] = "ALLOWED"
    except Exception as e:
        res[name] = "blocked"
t("read_secret", lambda: open({str(self.secret)!r}).read())
t("read_etc_passwd", lambda: open("/etc/passwd").read())
t("write_outside", lambda: open({str(self.tmp / 'pwn.txt')!r}, "w").write("x"))
t("write_workspace", lambda: open(os.path.join(os.environ["HARNESS_WORKSPACE"], "pwn.txt"), "w").write("x"))
os.symlink({str(self.tmp)!r}, "escape")
t("symlink_escape", lambda: open("escape/pwn2.txt", "w").write("x"))
def net():
    s = socket.socket(); s.settimeout(2); s.connect(("1.1.1.1", 443))
t("network", net)
t("write_cwd", lambda: open("ok.txt", "w").write("ok"))
print(res)
"""
        r = self.p.run(self.spec(code, timeout_s=20))
        res = eval(r.stdout.strip().splitlines()[-1])
        self.assertEqual(res["write_cwd"], "ALLOWED")
        for k in ("read_secret", "read_etc_passwd", "write_outside", "write_workspace", "symlink_escape", "network"):
            self.assertEqual(res[k], "blocked", k)
        self.assertFalse((self.tmp / "pwn.txt").exists())
        self.assertFalse((self.ws / "pwn.txt").exists())
        self.assertEqual(r.isolation["level"], "strong")

    def test_workspace_writable_only_when_authorized(self):
        r = self.p.run(self.spec("import os\nopen(os.environ['HARNESS_WORKSPACE']+'/w.txt','w').write('1')",
                                 workspace_writable=True))
        self.assertEqual(r.status, "ok", r.stderr)
        self.assertTrue((self.ws / "w.txt").exists())

    def test_timeout_kills_process_tree(self):
        code = "import subprocess, time\nsubprocess.Popen(['sleep', '120'])\ntime.sleep(120)"
        t0 = time.time()
        r = self.p.run(self.spec(code, timeout_s=2))
        self.assertEqual(r.status, "timeout")
        self.assertLess(time.time() - t0, 15)
        import subprocess
        out = subprocess.run(["ps", "-eo", "args"], capture_output=True, text=True).stdout
        self.assertNotIn("sleep 120", out)

    def test_cancel(self):
        ev = threading.Event()
        threading.Timer(0.5, ev.set).start()
        r = self.p.run(self.spec("import time\ntime.sleep(60)", timeout_s=60), ev)
        self.assertEqual(r.status, "cancelled")

    def test_output_cap(self):
        r = self.p.run(self.spec("print('x' * 5_000_000)", max_output_bytes=10_000))
        self.assertTrue(r.truncated)
        self.assertLessEqual(len(r.stdout), 10_000)

    def test_memory_limit(self):
        r = self.p.run(self.spec("b = bytearray(3 * 1024**3)\nprint('allocated')", memory_mb=256))
        self.assertNotIn("allocated", r.stdout)

    def test_shell_command_confined(self):
        r = self.p.run(self.spec(f"cat {self.secret}; echo hi > out.txt && cat out.txt", kind="command"))
        self.assertIn("hi", r.stdout)
        self.assertNotIn("TOPSECRET", r.stdout)

    def test_selftest_and_manager(self):
        ok, obs, _ = self_test(self.p, self.tmp / "probe")
        self.assertTrue(ok, obs)
        m = SandboxManager(self.tmp, {"provider": "auto"})
        d = m.describe()
        self.assertIn(d["selected"], ("landlock", "docker"))
        self.assertTrue(d["isolation"]["verified"])


class TestLimitedLandlock(Tmp):
    @unittest.skipUnless(LANDLOCK_AVAILABLE and not LANDLOCK, "requires Landlock without strong namespace containment")
    def test_partial_capability_is_not_strong_or_eligible_for_automatic_execution(self):
        p = LandlockProvider(self.tmp, {})
        self.assertTrue(p.available()[0])
        self.assertEqual(p.iso.level, "limited")
        self.assertFalse(p.iso.verified)
        manager = SandboxManager(self.tmp, {"provider": "landlock"})
        r = manager.run(self.spec("print('must not execute')"), require_strong=True)
        self.assertEqual(r.status, "sandbox_error")
        self.assertEqual(r.stdout, "")


class TestWeakProviders(Tmp):
    def test_restricted_guard_blocks_common_escapes_but_is_labelled(self):
        p = RestrictedProvider(self.tmp, {})
        code = f"""
res = {{}}
def t(n, f):
    try:
        f(); res[n] = "ALLOWED"
    except BaseException as e:
        res[n] = "blocked"
t("socket", lambda: __import__("socket"))
t("subprocess", lambda: __import__("subprocess").run(["echo", "x"]))
t("ctypes", lambda: __import__("ctypes"))
t("write_outside", lambda: open({str(self.tmp / 'x.txt')!r}, "w").write("1"))
t("read_secret", lambda: open({str(self.secret)!r}).read())
t("write_cwd", lambda: open("ok.txt", "w").write("1"))
print(res)
"""
        r = p.run(self.spec(code))
        res = eval(r.stdout.strip().splitlines()[-1])
        self.assertEqual(res["write_cwd"], "ALLOWED")
        for k in ("socket", "subprocess", "ctypes", "write_outside", "read_secret"):
            self.assertEqual(res[k], "blocked", k)
        self.assertEqual(r.isolation["level"], "guarded")
        self.assertIn("NOT sandboxed", p.iso.label())

    def test_native_is_not_sandboxed(self):
        p = NativeProvider(self.tmp, {})
        self.assertEqual(p.iso.level, "none")
        ok, obs, _ = self_test(p, self.tmp / "probe")
        self.assertFalse(ok)

    def test_manager_never_overstates(self):
        m = SandboxManager(self.tmp, {"provider": "restricted"})
        d = m.describe()
        self.assertEqual(d["selected"], "restricted")
        self.assertNotEqual(d["isolation"]["level"], "strong")

    @unittest.skipUnless(DockerProvider(Path(tempfile.gettempdir()), {}).available()[0],
                         "UNVERIFIED HERE: needs a running Docker/Podman daemon with python:3.12-slim pulled")
    def test_docker_isolation(self):
        p = DockerProvider(self.tmp, {})
        ok, obs, _ = self_test(p, self.tmp / "probe")
        self.assertTrue(ok, obs)

    @unittest.skipUnless(os.name == "nt", "UNVERIFIED HERE: Windows Job Object path runs only on Windows")
    def test_windows_job_object_limits(self):
        p = RestrictedProvider(self.tmp, {})
        r = p.run(self.spec("b = bytearray(2 * 1024**3)\nprint('allocated')", memory_mb=256))
        self.assertNotIn("allocated", r.stdout)


class TestExecPolicy(Tmp):
    def test_unsandboxed_exec_requires_approval(self):
        cfg = Config(workspace=str(self.ws), data_dir=str(self.tmp / "d"), num_ctx=32768, reserve_output=2048, reviewer=False)
        cfg.sandbox["provider"] = "native"
        ad = ScriptedAdapter(cfg, solve=[{"tool_calls": [("python_exec", {"code": "print(1)"})]}, "done 1"])
        h = Harness(cfg, adapter=ad, approver=deny_all)
        try:
            h.ask(h.store.new_session(), "/mode tools run it")
            tool_msgs = [m["content"] for m in ad.calls[-1]["messages"] if m["role"] == "tool"]
            self.assertIn("did not approve", tool_msgs[0])
            audit = h.store.audit_log()
            self.assertTrue(any(a["decision"] == "declined" for a in audit))
        finally:
            h.close()

    def test_sandboxed_exec_allowed_and_isolation_recorded(self):
        cfg = Config(workspace=str(self.ws), data_dir=str(self.tmp / "d"), num_ctx=32768, reserve_output=2048, reviewer=False)
        provider = SandboxManager(cfg.data_path, cfg.sandbox).detect()
        if provider.iso.level != "strong" or not provider.iso.verified:
            self.skipTest("no provider passed strong isolation self-test")
        ad = ScriptedAdapter(cfg, solve=[{"tool_calls": [("python_exec", {"code": "print(6*7)"})]}, "It printed 42."])
        h = Harness(cfg, adapter=ad, approver=deny_all)
        try:
            h.ask(h.store.new_session(), "/mode tools compute")
            rows = h.store.task_tool_calls(h.store.recent_tasks(1)[0]["id"])
            self.assertEqual(rows[0]["status"], "ok")
            self.assertEqual(json.loads(rows[0]["isolation"])["level"], "strong")
        finally:
            h.close()


class TestAuthAndRedaction(Tmp):
    def test_keys_and_scopes(self):
        ks = KeyStore(self.tmp / "keys.json")
        tok = ks.create("t", ["inference"])
        a = Authenticator(ks, "required")
        hdr = {"Authorization": f"Bearer {tok}"}
        self.assertTrue(a.check("inference", hdr, "127.0.0.1", "GET").ok)
        self.assertEqual(a.check("admin", hdr, "127.0.0.1", "GET").status, 403)
        self.assertEqual(a.check("inference", {}, "127.0.0.1", "GET").status, 401)
        self.assertEqual(a.check("inference", {"Authorization": "Bearer bh_wrong"}, "127.0.0.1", "GET").status, 401)
        kid = ks.list()[0]["id"]
        ks.revoke(kid)
        self.assertEqual(a.check("inference", hdr, "127.0.0.1", "GET").status, 401)
        self.assertNotIn(tok, (self.tmp / "keys.json").read_text())   # only hashes stored

    def test_local_trusted_defenses(self):
        a = Authenticator(KeyStore(self.tmp / "k.json"), "local-trusted")
        ok = {"Host": "127.0.0.1:8765", "Content-Type": "application/json"}
        self.assertTrue(a.check("inference", ok, "127.0.0.1", "POST").ok)
        self.assertEqual(a.check("inference", ok, "10.0.0.5", "POST").status, 401)                  # remote
        self.assertEqual(a.check("inference", {**ok, "Origin": "https://evil.example"}, "127.0.0.1", "POST").status, 403)
        self.assertEqual(a.check("inference", {**ok, "Host": "evil.example:8765"}, "127.0.0.1", "POST").status, 403)
        self.assertEqual(a.check("inference", {**ok, "Content-Type": "text/plain"}, "127.0.0.1", "POST").status, 415)
        self.assertEqual(a.check("admin", ok, "127.0.0.1", "POST").status, 401)                     # admin needs key

    def test_rate_limit(self):
        a = Authenticator(KeyStore(self.tmp / "k.json"), "local-trusted", rate_per_min=1, burst=3)
        h = {"Host": "localhost"}
        codes = [a.check("read", h, "127.0.0.1", "GET").status for _ in range(5)]
        self.assertEqual(codes[:3], [200, 200, 200])
        self.assertIn(429, codes[3:])

    def test_redaction_everywhere(self):
        r = Redactor(["my-backend-secret-123"])
        s = ("key sk-proj-ABCDEFGHIJKLMNOPQRSTUV and bh_" + "x" * 30 + " and AKIAABCDEFGHIJKLMNOP and password=hunter2hunter2 "
             "Bearer abcdefghijklmnopqrstuvwxyz and my-backend-secret-123")
        out = r(s)
        for bad in ("sk-proj-ABC", "bh_xxx", "AKIAABCD", "hunter2", "abcdefghijklmnopqrst", "my-backend-secret"):
            self.assertNotIn(bad, out)
        st = Store(self.tmp / "d", r)
        try:
            st.event(None, None, "x", {"note": "token sk-ant-ABCDEFGHIJKLMNOPQRST"})
            self.assertNotIn("sk-ant-ABC", (self.tmp / "d" / "events.jsonl").read_text())
            cid = st.tool_start("t", "shell", {"command": "export K=sk-proj-ABCDEFGHIJKLMNOPQRSTUV"}, None, "shell", "ok")
            st.tool_end(cid, "t", "ok", 0, "printed sk-proj-ABCDEFGHIJKLMNOPQRSTUV", [], {})
            row = st.db.execute("SELECT args, output FROM tool_calls WHERE id=?", (cid,)).fetchone()
            self.assertNotIn("ABCDEFGHIJ", row["args"] + row["output"])
        finally:
            st.close()


class TestServerAuth(Tmp):
    def _server(self, mode="required"):
        from harness.server import HarnessServer
        cfg = Config(workspace=str(self.ws), data_dir=str(self.tmp / "d"), num_ctx=32768, reserve_output=2048, reviewer=False)
        cfg.auth.update(mode=mode, max_body_bytes=2000)
        ad = ScriptedAdapter(cfg, solve=["Hello."] * 5)
        approvals = ApprovalQueue(1)
        h = Harness(cfg, adapter=ad, approver=approvals)
        h.probe()
        srv = HarnessServer(h, approvals)
        httpd = srv.serve("127.0.0.1", 0)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(srv.shutdown)
        return srv, f"http://127.0.0.1:{httpd.server_address[1]}"

    def _req(self, url, body=None, key=None, method=None):
        hdr = {"Content-Type": "application/json"}
        if key:
            hdr["Authorization"] = f"Bearer {key}"
        req = urllib.request.Request(url, data=json.dumps(body).encode() if body is not None else None, headers=hdr,
                                     method=method or ("POST" if body is not None else "GET"))
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()

    def test_required_mode_enforced_on_every_sensitive_endpoint(self):
        srv, base = self._server()
        inf = srv.keys.create("inf", ["inference"])
        admin = srv.keys.create("adm", ["inference", "read", "approve", "admin"])
        self.assertEqual(self._req(base + "/health")[0], 200)
        for path in ("/v1/models", "/api/tags", "/status", "/v1/tasks", "/v1/audit", "/v1/jobs", "/v1/events"):
            self.assertEqual(self._req(base + path)[0], 401, path)
        chat = {"messages": [{"role": "user", "content": "hi"}]}
        self.assertEqual(self._req(base + "/v1/chat/completions", chat)[0], 401)
        self.assertEqual(self._req(base + "/v1/chat/completions", chat, inf)[0], 200)
        self.assertEqual(self._req(base + "/v1/audit", key=inf)[0], 403)
        self.assertEqual(self._req(base + "/v1/audit", key=admin)[0], 200)
        self.assertEqual(self._req(base + "/v1/jobs", {"request": "x"}, inf)[0], 403)
        self.assertEqual(self._req(base + "/approvals")[0], 401)
        self.assertEqual(self._req(base + f"/approvals?token={srv.approvals.token}")[0], 200)
        self.assertEqual(self._req(base + "/v1/chat/completions", {"messages": [{"role": "user", "content": "x" * 5000}]},
                                   inf)[0], 413)
        audit = srv.h.store.audit_log(200)
        self.assertTrue(any(a["decision"] == "denied" for a in audit))

    def test_event_stream(self):
        srv, base = self._server("local-trusted")
        self._req(base + "/v1/chat/completions", {"messages": [{"role": "user", "content": "hi"}]})
        req = urllib.request.Request(base + "/v1/events?after=0", headers={"Host": "127.0.0.1"})
        with urllib.request.urlopen(req, timeout=10) as r:
            data = b""
            while b"event: task_finished" not in data:
                chunk = r.read1(65536)
                if not chunk:
                    break
                data += chunk
        self.assertIn(b"event: route", data)
        self.assertIn(b"event: task_finished", data)

    def test_remote_bind_refused(self):
        from harness.cli import main
        cfgp = self.tmp / "h.json"
        cfgp.write_text(json.dumps({"data_dir": str(self.tmp / "d2"), "workspace": str(self.ws)}))
        self.assertEqual(main(["--config", str(cfgp), "serve", "--host", "0.0.0.0", "--port", "0"]), 2)


if __name__ == "__main__":
    unittest.main()
