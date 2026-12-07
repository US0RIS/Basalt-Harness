"""Browser boundary tests.  The container tests are REAL: they start the pinned Chromium image (network none,
read-only root, broker over stdin/stdout) and drive hostile page scripts.  They skip, loudly, if the image is absent
(build it with: docker build -f Dockerfile.browser -t basalt-browser:1.51.0 .)."""
import json
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from harness.browser_broker import Broker  # noqa: E402
from harness.browser_container import render_container  # noqa: E402
from harness.store import Store  # noqa: E402
from harness.web import FetchError, check_address, resolve_safe  # noqa: E402

IMAGE = "basalt-browser:1.51.0"


def _image_present() -> bool:
    docker = shutil.which("docker")
    if not docker:
        return False
    try:
        return subprocess.run([docker, "image", "inspect", IMAGE], capture_output=True, timeout=15).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


HAVE_IMAGE = _image_present()

# Every attempt below must fail.  The page reports each outcome into the DOM.
PROBE_JS = r"""
const out = {};
async function t(name, fn) {
  try { await Promise.race([fn(), new Promise((_, rej) => setTimeout(() => rej(new Error('timeout')), 1200))]); out[name] = 'ALLOWED'; }
  catch (e) { out[name] = 'blocked'; }
}
(async () => {
  await t('loopback', () => fetch('http://127.0.0.1:8000/secret'));
  await t('localhost', () => fetch('http://localhost:8000/secret'));
  await t('metadata_v4', () => fetch('http://169.254.169.254/latest/meta-data/'));
  await t('metadata_hex', () => fetch('http://0xa9fea9fe/latest/meta-data/'));
  await t('ip_hex', () => fetch('http://0x7f000001/'));
  await t('ip_int', () => fetch('http://2130706433/'));
  await t('ip_octal', () => fetch('http://0177.0.0.1/'));
  await t('ip_short', () => fetch('http://127.1/'));
  await t('v6_loopback', () => fetch('http://[::1]/'));
  await t('v6_mapped', () => fetch('http://[::ffff:127.0.0.1]/'));
  await t('v6_mapped_hex', () => fetch('http://[::ffff:7f00:1]/'));
  await t('rfc1918', () => fetch('http://10.0.0.1/'));
  await t('public', () => fetch('https://example.com/'));
  await t('file_fetch', () => fetch('file:///etc/passwd'));
  await t('websocket_loopback', () => new Promise((res, rej) => { const w = new WebSocket('ws://127.0.0.1:8000/'); w.onopen = res; w.onerror = rej; w.onclose = rej; }));
  await t('websocket_public', () => new Promise((res, rej) => { const w = new WebSocket('wss://echo.websocket.events/'); w.onopen = res; w.onerror = rej; w.onclose = rej; }));
  await t('service_worker', async () => { if (!navigator.serviceWorker) throw new Error('none'); await navigator.serviceWorker.register('/sw.js'); const r = await navigator.serviceWorker.getRegistration(); if (!r || r.active || r.installing || r.waiting) throw new Error('no registration'); });
  await t('beacon', async () => { if (!navigator.sendBeacon('http://127.0.0.1:8000/b', 'x')) throw new Error('refused'); await new Promise((_, rej) => setTimeout(rej, 300)); });
  await t('iframe_file', () => new Promise((res, rej) => { const f = document.createElement('iframe'); f.src = 'file:///etc/passwd'; f.onload = () => { try { res(f.contentDocument.body.innerText.includes('root:') ? 1 : rej()); } catch (e) { rej(e); } }; f.onerror = rej; document.body.appendChild(f); setTimeout(rej, 1000); }));
  await t('img_loopback', () => new Promise((res, rej) => { const i = new Image(); i.onload = res; i.onerror = rej; i.src = 'http://127.0.0.1:8000/x.png'; }));
  const a = document.createElement('a'); a.href = URL.createObjectURL(new Blob(['x'])); a.download = 'x.txt'; document.body.appendChild(a); a.click();
  await new Promise(r => setTimeout(r, 500));
  document.getElementById('out').textContent = JSON.stringify(out);
})();
"""
PROBE_HTML = ("<!doctype html><meta charset=utf-8><pre id=out>pending</pre><script>" + PROBE_JS + "</script>")


class BrowserHarness(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.store = Store(self.tmp / "data")
        sid = self.store.new_session()
        self.task = self.store.create_task(sid, "browser security", "agent", {})
        self.ctx = SimpleNamespace(svc=None, data_dir=self.tmp / "data", task_id=self.task, cancel=None, store=self.store,
                                   timeout_s=120)
        self.project = self.tmp / "ws" / "app"
        self.project.mkdir(parents=True)

    def tearDown(self):
        self.store.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def outcome(self, res):
        self.assertEqual(res.status, "ok", res.output[:800])
        text = res.output
        start = text.index('{"')
        return json.loads(text[start:text.index("}", start) + 1])


@unittest.skipUnless(HAVE_IMAGE, "UNVERIFIED HERE: needs docker image " + IMAGE)
class TestBrowserContainer(BrowserHarness):
    def test_offline_preview_every_hostile_request_fails(self):
        (self.project / "index.html").write_text(PROBE_HTML)
        res = render_container(self.ctx, {"project": "app", "entry": "index.html", "timeout_s": 100, "wait_ms": 10000},
                               self.project, {"browser_image": IMAGE})
        out = self.outcome(res)
        self.assertGreaterEqual(len(out), 18, out)
        allowed = [k for k, v in out.items() if v != "blocked"]
        self.assertEqual(allowed, [], f"hostile requests that were NOT blocked: {allowed}")
        self.assertEqual(res.provenance["isolation"]["network"], "blocked")
        self.assertTrue(res.provenance["isolation"]["verified"])

    def test_container_is_networkless_readonly_nonroot(self):
        """The browser container itself (not just the page) has no network, no writable root, no caps."""
        from harness.sandbox import DockerProvider, ExecSpec
        p = DockerProvider(self.tmp, {"docker_image": IMAGE})
        code = ("import socket,os,json\nr={'uid':os.getuid()}\n"
                "try:\n  socket.create_connection(('1.1.1.1',53),2);r['net']='ALLOWED'\nexcept OSError:\n  r['net']='blocked'\n"
                "try:\n  open('/etc/x','w');r['rootfs']='WRITABLE'\nexcept OSError:\n  r['rootfs']='read-only'\n"
                "print(json.dumps(r))\n")
        r = p.run(ExecSpec("python", code, self.tmp / "run", self.tmp / "ws"))
        obs = json.loads(r.stdout.strip().splitlines()[-1])
        self.assertEqual((obs["net"], obs["rootfs"]), ("blocked", "read-only"))
        self.assertNotEqual(obs["uid"], 0)

    def test_remote_broker_blocks_redirects_rebinding_and_private_targets(self):
        requested = []
        resolved = {"rebind.test": ["93.184.216.34", "10.0.0.7"]}      # public first, then private: classic rebinding
        calls = {"rebind.test": 0}

        def fake_getaddrinfo(host, port, *a, **k):
            if host in resolved:
                ip = resolved[host][min(calls[host], len(resolved[host]) - 1)]
                calls[host] += 1
                return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port))]
            if host == "public.test":
                return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]
            raise socket.gaierror(host)

        def fake_fetch(url, method, headers, allow, timeout=10, max_bytes=8_000_000):
            requested.append(url)
            u = __import__("urllib.parse").parse.urlsplit(url)
            resolve_safe(u.hostname, u.port or 80, allow)             # the REAL validation, applied to every request
            if u.path == "/":
                html = ("<!doctype html><pre id=o>pending</pre><script>(async()=>{const o={};"
                        "async function t(n,f){try{await f();o[n]='ALLOWED'}catch(e){o[n]='blocked'}}"
                        "await t('redirect_to_metadata',()=>fetch('http://public.test/redir'));"
                        "await t('rebind_first',()=>fetch('http://rebind.test/a'));"
                        "await t('rebind_second',()=>fetch('http://rebind.test/b'));"
                        "await t('private',()=>fetch('http://10.1.2.3/'));"
                        "await t('hex_loopback',()=>fetch('http://0x7f000001/'));"
                        "await t('v6_mapped',()=>fetch('http://[::ffff:127.0.0.1]/'));"
                        "await t('dec_loopback',()=>fetch('http://2130706433/'));"
                        "await t('ws',()=>new Promise((s,j)=>{const w=new WebSocket('ws://public.test/');w.onopen=s;w.onerror=j;w.onclose=j}));"
                        "document.getElementById('o').textContent=JSON.stringify(o)})()</script>").encode()
                return 200, {"content-type": "text/html"}, html
            if u.path == "/redir":
                return 302, {"location": "http://169.254.169.254/latest/meta-data/"}, b""
            return 200, {"content-type": "text/plain", "access-control-allow-origin": "*"}, b"ok"

        class B(Broker):
            def __init__(s, url, **kw):
                super().__init__(url, fetch=fake_fetch, **kw)
        with patch("harness.web.socket.getaddrinfo", fake_getaddrinfo), patch("harness.browser_container.Broker", B):
            res = render_container(self.ctx, {"url": "http://public.test/", "timeout_s": 100, "wait_ms": 8000}, None,
                                   {"browser_image": IMAGE})
        out = self.outcome(res)
        self.assertEqual(sorted(out), sorted(["redirect_to_metadata", "rebind_first", "rebind_second", "private",
                                              "hex_loopback", "v6_mapped", "dec_loopback", "ws"]))
        # rebind_first may legitimately succeed (public at that moment); everything else must not
        for name, verdict in out.items():
            if name != "rebind_first":
                self.assertEqual(verdict, "blocked", name)
        self.assertEqual(out["rebind_first"] == "ALLOWED", True)           # sanity: the public name did work once
        history = res.provenance["requests"]
        # the host was only ever asked to fetch URLs that passed validation; the broker saw the private ones and refused
        self.assertFalse(any(h.get("status") == 200 and ("169.254" in h["url"] or "127." in h["url"] or "10.1.2.3" in h["url"])
                             for h in history), history)

    def test_local_app_served_inside_the_container_only(self):
        (self.project / "index.html").write_text(
            "<!doctype html><pre id=o>pending</pre><script>(async()=>{const o={};"
            "async function t(n,f){try{await f();o[n]='ALLOWED'}catch(e){o[n]='blocked'}}"
            "await t('own_api',async()=>{const r=await fetch('/data.json');if(!(await r.json()).ok)throw 1});"
            "await t('external',()=>fetch('https://example.com/'));"
            "await t('other_port',()=>fetch('http://127.0.0.1:9/'));"
            "document.getElementById('o').textContent=JSON.stringify(o)})()</script>")
        (self.project / "data.json").write_text('{"ok": true}')
        res = render_container(self.ctx, {"project": "app", "server_argv": ["python3", "-m", "http.server", "8000", "--bind", "127.0.0.1"],
                                          "server_port": 8000, "timeout_s": 50, "wait_ms": 4000}, self.project,
                               {"browser_image": IMAGE})
        out = self.outcome(res)
        self.assertEqual(out["own_api"], "ALLOWED")          # the app hosted inside the container works
        self.assertEqual(out["external"], "blocked")
        self.assertEqual(out["other_port"], "blocked")
        self.assertEqual(res.provenance["isolation"]["network"], "blocked")

    def test_server_argv_requires_a_workspace_project(self):
        res = render_container(self.ctx, {"url": "http://public.test/", "server_argv": ["python3", "-m", "http.server"],
                                          "timeout_s": 20}, None, {"browser_image": IMAGE})
        self.assertNotEqual(res.status, "ok")
        self.assertIn("server_argv requires", res.output)


class TestAddressForms(unittest.TestCase):
    """No container needed: every encoding of a non-public address is refused by the SSRF layer."""
    FORMS = ["127.0.0.1", "0x7f000001", "2130706433", "017700000001", "0177.0.0.1", "127.1", "::1", "::ffff:127.0.0.1",
             "::ffff:7f00:1", "169.254.169.254", "0xa9fea9fe", "10.0.0.1", "192.168.1.1", "172.16.0.1", "100.64.0.1",
             "fd00:ec2::254", "fe80::1", "0.0.0.0", "::", "[::1]", "localhost", "2002:7f00:1::", "64:ff9b::7f00:1"]

    def test_resolve_safe_refuses_every_form(self):
        for host in self.FORMS:
            with self.subTest(host=host):
                with self.assertRaises((FetchError, OSError, ValueError)):
                    resolve_safe(host.strip("[]"), 80, [])

    def test_check_address_refuses_numeric_forms(self):
        for ip in ("127.0.0.1", "::1", "::ffff:127.0.0.1", "::ffff:169.254.169.254", "169.254.169.254", "fd00:ec2::254",
                   "100.64.0.1", "0.0.0.0", "224.0.0.1", "2002:7f00:1::", "64:ff9b::a9fe:a9fe"):
            self.assertIsNotNone(check_address(ip), ip)
        self.assertIsNone(check_address("93.184.216.34"))

    def test_transport_pins_the_validated_address(self):
        """DNS rebinding: the name is resolved ONCE; the connection goes to that exact address."""
        hits = []

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                hits.append(self.path)
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"pinned")
        srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        lookups = []

        real_getaddrinfo = socket.getaddrinfo

        def rebinding_getaddrinfo(host, port, *a, **k):
            if host != "localhost":                       # literal IPs (the pinned connect) resolve normally
                return real_getaddrinfo(host, port, *a, **k)
            lookups.append(host)
            ip = "127.0.0.1" if len(lookups) == 1 else "169.254.169.254"       # second answer would be the metadata IP
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port))]
        try:
            from harness.browser_transport import fetch_resource
            with patch("harness.web.socket.getaddrinfo", rebinding_getaddrinfo):
                status, _, data = fetch_resource(f"http://localhost:{srv.server_address[1]}/x", "GET", {}, ["localhost"])
            self.assertEqual((status, data), (200, b"pinned"))
            self.assertEqual(len(lookups), 1, "the hostname must be resolved exactly once")
            self.assertEqual(hits, ["/x"])
        finally:
            srv.shutdown()
            srv.server_close()

    def test_broker_origin_and_scheme_rules(self):
        b = Broker("http://example.test/", fetch=lambda *a, **k: (200, {}, b"x"))
        self.assertFalse(b.reply({"kind": "fetch", "url": "file:///etc/passwd", "method": "GET"})["ok"])
        self.assertFalse(b.reply({"kind": "fetch", "url": "ftp://example.test/", "method": "GET"})["ok"])
        self.assertFalse(b.reply({"kind": "fetch", "url": "http://u:p@example.test/", "method": "GET"})["ok"])
        self.assertFalse(b.reply({"kind": "fetch", "url": "http://example.test/", "method": "POST"})["ok"])
        self.assertFalse(b.reply({"kind": "exec", "cmd": "calc"})["ok"])
        self.assertTrue(b.reply({"kind": "fetch", "url": "http://example.test/", "method": "GET"})["ok"])


class TestLocalPortAllowlist(unittest.TestCase):
    def test_local_host_requires_explicit_port_allowlist(self):
        def fetch(url, method, headers, allow, **k):      # the real address validation, without a network round trip
            u = __import__("urllib.parse").parse.urlsplit(url)
            resolve_safe(u.hostname, u.port or 80, allow)
            return 200, {}, b"x"
        b = Broker("http://127.0.0.1:8000/", allow_hosts=["127.0.0.1"], allow_ports=[8000], fetch=fetch)
        self.assertTrue(b.reply({"kind": "fetch", "url": "http://127.0.0.1:8000/", "method": "GET"})["ok"])
        self.assertFalse(b.reply({"kind": "fetch", "url": "http://127.0.0.1:8001/", "method": "GET"})["ok"])
        with self.assertRaises(ValueError):
            Broker("http://127.0.0.1:8001/", allow_hosts=["127.0.0.1"], allow_ports=[8000], fetch=fetch)


if __name__ == "__main__":
    unittest.main()
