"""Dev-server lifecycle for the visual loop: port allocation, launch, readiness, bounded logs, teardown.

Two modes:
  * static  - an in-process loopback HTTP server confined to one directory (no command execution at all).
  * command - the project's own command (argv list, no shell) with HOST/PORT in the environment. Running a
              model-supplied command on the host is a code-execution decision: callers must opt in explicitly
              (`allow_command=True`) after their permission check, or run it in the sandbox/browser container
              (browser_worker's server_argv path), which this class does not replace.
"""
from __future__ import annotations

import contextlib
import functools
import http.server
import os
import signal
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

LOG_CAP = 64_000


def free_port(host: str = "127.0.0.1") -> int:
    with contextlib.closing(socket.socket()) as s:
        s.bind((host, 0))
        return s.getsockname()[1]


class _QuietHandler(http.server.SimpleHTTPRequestHandler):
    log_lines: list

    def log_message(self, fmt, *args):
        if len(self.log_lines) < 500:
            self.log_lines.append(fmt % args)

    def end_headers(self):
        self.send_header("Cache-Control", "no-store")
        super().end_headers()


class DevServer:
    def __init__(self, root, *, argv=None, port=None, host="127.0.0.1", ready_path="/", ready_timeout=20.0,
                 allow_command=False, env=None):
        self.root = Path(root).resolve(strict=True)
        if not self.root.is_dir():
            raise ValueError("dev server root must be a directory")
        if argv is not None:
            if not allow_command:
                raise PermissionError("launching a project command requires explicit authorization (allow_command=True)")
            if not isinstance(argv, (list, tuple)) or not argv or not all(isinstance(x, str) for x in argv):
                raise ValueError("argv must be a non-empty list of strings (no shell)")
        self.argv, self.host, self.port = list(argv) if argv else None, host, port or free_port(host)
        self.ready_path, self.ready_timeout, self.env = ready_path, ready_timeout, env or {}
        self.proc = self.httpd = self.thread = self._pump_thread = None
        self._log = bytearray()
        self.http_log: list = []
        self.started_at = None

    # -- lifecycle
    @property
    def url(self) -> str:
        return f"http://{self.host}:{self.port}/"

    def start(self) -> "DevServer":
        if self.argv:
            self._start_command()
        else:
            handler = type("H", (_QuietHandler,), {"log_lines": self.http_log})
            handler = functools.partial(handler, directory=str(self.root))
            self.httpd = http.server.ThreadingHTTPServer((self.host, self.port), handler)
            self.thread = threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": .1}, daemon=True)
            self.thread.start()
        self.started_at = time.monotonic()
        try:
            self.wait_ready()
        except BaseException:
            self.stop()
            raise
        return self

    def _start_command(self):
        keep = ("PATH", "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "LANG", "LC_ALL", "TEMP", "TMP", "TMPDIR", "HOME", "USERPROFILE")
        env = {**{k: os.environ[k] for k in keep if k in os.environ},   # never inherit API keys / tokens from the host
               **self.env, "HOST": self.host, "PORT": str(self.port), "BROWSER": "none"}
        flags = {}
        if os.name == "nt":
            flags["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            flags["start_new_session"] = True
        self.proc = subprocess.Popen(self.argv, cwd=self.root, env=env, stdin=subprocess.DEVNULL,
                                     stdout=subprocess.PIPE, stderr=subprocess.STDOUT, **flags)

        def pump():
            for chunk in iter(lambda: self.proc.stdout.read1(4096), b""):
                if len(self._log) < LOG_CAP:
                    self._log += chunk[:LOG_CAP - len(self._log)]
        self._pump_thread = threading.Thread(target=pump, daemon=True)
        self._pump_thread.start()

    def wait_ready(self):
        deadline = time.monotonic() + self.ready_timeout
        last = None
        # A locally started server must be probed directly, not through the
        # operating system's HTTP proxy configuration.
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        while time.monotonic() < deadline:
            if self.proc is not None and self.proc.poll() is not None:
                raise RuntimeError(f"dev server exited with {self.proc.returncode}: {self.logs()[-1500:]}")
            try:
                with opener.open(self.url.rstrip("/") + self.ready_path, timeout=1) as r:
                    r.read(1)
                    return
            except urllib.error.HTTPError:
                return  # server answered (even 404): it is up
            except (OSError, urllib.error.URLError) as e:
                last = e
                time.sleep(.1)
        raise TimeoutError(f"dev server not ready after {self.ready_timeout}s ({last}); log: {self.logs()[-800:]}")

    def alive(self) -> bool:
        if self.proc is not None:
            return self.proc.poll() is None
        return self.thread is not None and self.thread.is_alive()

    def logs(self) -> str:
        if self.proc is not None:
            return bytes(self._log).decode("utf-8", "replace")
        return "\n".join(self.http_log[-100:])

    def stop(self):
        if self.httpd is not None:
            self.httpd.shutdown()
            self.httpd.server_close()
            self.httpd = None
        if self.proc is not None and self.proc.poll() is None:
            try:
                if os.name == "nt":
                    subprocess.run(["taskkill", "/F", "/T", "/PID", str(self.proc.pid)], capture_output=True, timeout=10)
                else:
                    os.killpg(self.proc.pid, signal.SIGTERM)
                    try:
                        self.proc.wait(3)
                    except subprocess.TimeoutExpired:
                        os.killpg(self.proc.pid, signal.SIGKILL)
            except (OSError, subprocess.TimeoutExpired):
                self.proc.kill()
            with contextlib.suppress(Exception):
                self.proc.wait(5)
        if self.proc is not None and self.proc.poll() is not None:
            if self._pump_thread is not None:
                self._pump_thread.join(timeout=2)
            if self.proc.stdout is not None and (self._pump_thread is None or not self._pump_thread.is_alive()):
                self.proc.stdout.close()

    def __enter__(self):
        return self.start()

    def __exit__(self, *exc):
        self.stop()
