"""Basalt engine discovery, launch validation and managed-server lifecycle.

Everything here is derived from the installed engine (v0.6.2 verified):
  * flags come from BOTH layers: `basalt.exe --list-flags` (engine, C++) and
    `basalt.exe serve --help` (server, python argparse). An unknown flag fails before launch.
  * `.basalt` model packages are discovered by reading the 64 KiB header + the `meta` JSON section.
  * a managed server has an ownership record (PID + process start time) in the data dir; the
    harness only ever terminates a process whose PID *and* start time match that record. A
    process that merely listens on the port is "external" and is never touched.
  * crashes (process exit, CUDA OOM in the log tail, repeated /health failure) trigger an
    automatic restart with backoff inside a restart budget. A KV-pool exhaustion HTTP 500 is a
    capacity condition, not a crash, and does not restart the server.
"""
from __future__ import annotations

import difflib
import json
import os
import re
import socket
import struct
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

MAGIC = b"BASALTMF"
_HEADER = struct.Struct("<8sIIQ40s")
_ENTRY = struct.Struct("<64sQQ32s16s")
HEADER_BYTES = 64 << 10

# Exact texts the engine uses (serve/service.py:2024-2026, docs/running.md).
KV_POOL_MESSAGE = "the kv pool had no room"
OOM_LOG_PATTERNS = re.compile(
    r"out of memory|cudaerrormemoryallocation|cuda error|cudamalloc\w*\s+failed|failed to allocate|"
    r"cuda_error_out_of_memory|not enough (?:vram|memory)", re.I)


class LaunchConfigError(ValueError):
    """Launch configuration refused before any process is started."""


def _psutil():
    try:
        import psutil
        return psutil
    except ImportError as e:  # pragma: no cover - psutil is a documented optional dependency
        raise RuntimeError("managed Basalt lifecycle needs psutil (pip install psutil) to verify process ownership") from e


# --------------------------------------------------------------------------- flag discovery
_FLAG_RE = re.compile(r"(?<![\w-])--[a-z][a-z0-9]*(?:-[a-z0-9]+)*")


def parse_list_flags(text: str) -> list[str]:
    """`basalt.exe --list-flags` prints one flag per line."""
    return sorted({ln.strip() for ln in text.splitlines() if re.fullmatch(r"--[a-z][a-z0-9-]*", ln.strip())})


def parse_serve_help(text: str) -> list[str]:
    """Flags named in `basalt serve --help` (the server's argparse layer)."""
    return sorted(set(_FLAG_RE.findall(text)))


def classify_flags(engine: list[str], server: list[str]) -> dict:
    return {"engine_flags": sorted(engine), "server_flags": sorted(server), "flags": sorted(set(engine) | set(server))}


def validate_options(options: dict, known: set[str] | list[str], reserved=("host", "bind", "address", "port", "model", "config")) -> list[str]:
    """Return a CLI fragment for `options`, raising LaunchConfigError for any unknown/reserved flag.
    Values: None/False skip the flag; True is a bare switch; everything else is str()'d."""
    known = set(known)
    bad, out = [], []
    for key, value in sorted(options.items(), key=lambda kv: str(kv[0])):
        k = str(key).removeprefix("--")
        flag = "--" + k
        if k in reserved:
            raise LaunchConfigError(f"reserved launch option {flag}: the harness derives it from base_url/model_path")
        if flag not in known:
            near = difflib.get_close_matches(flag, sorted(known), n=3, cutoff=0.6)
            bad.append(flag + (f" (did you mean {', '.join(near)}?)" if near else ""))
            continue
        if value is None or value is False:
            continue
        if not isinstance(value, (str, int, float, bool)) or isinstance(value, str) and ("\0" in value or len(value) > 8192):
            raise LaunchConfigError(f"invalid value for {flag}")
        out.append(flag)
        if value is not True:
            out.append(str(value))
    if bad:
        raise LaunchConfigError("unknown Basalt flag(s) not in `basalt --list-flags` or `basalt serve --help`: " + "; ".join(bad))
    return out


def find_argv_flag(argv: list[str], name: str):
    for i, a in enumerate(argv):
        if a == name and i + 1 < len(argv):
            return argv[i + 1]
        if a.startswith(name + "="):
            return a.split("=", 1)[1]
    return None


# --------------------------------------------------------------------------- model discovery
def read_model_header(path: str | os.PathLike) -> dict:
    """Read a .basalt package header and `meta` section (read-only). Never loads tensors."""
    p = Path(path)
    out = {"path": str(p), "size_bytes": p.stat().st_size}
    with p.open("rb") as f:
        head = f.read(HEADER_BYTES)
        magic, version, n, file_bytes, _ = _HEADER.unpack_from(head, 0)
        if magic != MAGIC:
            raise ValueError("not a .basalt model file")
        out.update(format_version=version, declared_bytes=file_bytes, truncated=p.stat().st_size < file_bytes)
        sections = {}
        for i in range(min(n, (HEADER_BYTES - _HEADER.size) // _ENTRY.size)):
            name, off, size, _, _ = _ENTRY.unpack_from(head, _HEADER.size + i * _ENTRY.size)
            sections[name.rstrip(b"\0").decode("utf-8", "replace")] = (off, size)
        out["sections"] = {k: v[1] for k, v in sections.items()}
        out["has_vision"] = "vision/mmproj" in sections
        out["has_dflash2"] = "dflash2" in sections
        out["has_mtp"] = "mtp/dense" in sections
        meta = sections.get("meta")
        if meta and meta[1] <= 64 << 20:
            f.seek(meta[0])
            try:
                m = json.loads(f.read(meta[1]).decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                m = None
            if isinstance(m, dict):
                kv = m.get("gguf_kv") if isinstance(m.get("gguf_kv"), dict) else {}
                arch = kv.get("general.architecture")
                out["name"] = m.get("name")
                out["architecture"] = arch
                out["context_length"] = kv.get(f"{arch}.context_length") if arch else None
                out["block_count"] = kv.get(f"{arch}.block_count") if arch else None
                out["sampling_defaults"] = {k.rsplit(".", 1)[-1]: v for k, v in kv.items() if k.startswith("general.sampling.")}
                out["license"] = (m.get("license") or {}).get("name") if isinstance(m.get("license"), dict) else None
    return out


def discover_models(models_dir: str | os.PathLike) -> list[dict]:
    d = Path(models_dir)
    res = []
    for p in sorted(d.glob("*.basalt")) if d.is_dir() else []:
        try:
            res.append(read_model_header(p))
        except (OSError, ValueError, struct.error) as e:
            res.append({"path": str(p), "error": str(e)})
    return res


# --------------------------------------------------------------------------- ports / ownership
def port_free(host: str, port: int) -> bool:
    fam = socket.AF_INET6 if ":" in host else socket.AF_INET
    with socket.socket(fam) as s:
        try:
            s.bind((host, port))
            return True
        except OSError:
            return False


def listener_pid(port: int) -> int | None:
    try:
        ps = _psutil()
        for c in ps.net_connections(kind="tcp"):
            if c.status == "LISTEN" and c.laddr and c.laddr.port == port and c.pid:
                return c.pid
    except Exception:
        return None
    return None


def _create_time(pid: int) -> float | None:
    try:
        return _psutil().Process(pid).create_time()
    except Exception:
        return None


def process_matches(pid: int | None, create_time: float | None, tol: float = 2.0) -> bool:
    """True only when `pid` is alive AND started at the recorded time (guards against PID reuse)."""
    if not pid or create_time is None:
        return False
    ct = _create_time(pid)
    return ct is not None and abs(ct - create_time) <= tol


def kill_tree(pid: int, grace_s: float = 8.0) -> list[int]:
    ps = _psutil()
    try:
        root = ps.Process(pid)
    except ps.NoSuchProcess:
        return []
    procs = [root] + root.children(recursive=True)
    for p in reversed(procs):
        try:
            p.terminate()
        except ps.Error:
            pass
    gone, alive = ps.wait_procs(procs, timeout=grace_s)
    for p in alive:
        try:
            p.kill()
        except ps.Error:
            pass
    ps.wait_procs(alive, timeout=grace_s)
    return [p.pid for p in procs]


def _http_json(url: str, *, payload=None, timeout=5.0, headers=None):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json", **(headers or {})})
    try:
        # Managed engine lifecycle talks directly to the configured local server.
        # macOS system proxy settings can otherwise intercept readiness probes.
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(req, timeout=timeout) as r:
            return r.status, json.loads(r.read(1_000_000).decode("utf-8", "replace") or "null")
    except urllib.error.HTTPError as e:
        try:
            body = json.loads(e.read(100_000).decode("utf-8", "replace"))
        except Exception:
            body = None
        finally:
            e.close()
        return e.code, body


def tail_text(path: Path, nbytes: int = 65536) -> str:
    try:
        with path.open("rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - nbytes))
            return f.read().decode("utf-8", "replace")
    except OSError:
        return ""


def classify_failure_text(text: str) -> str | None:
    low = (text or "").lower()
    if KV_POOL_MESSAGE in low:
        return "kv_pool_exhausted"
    if OOM_LOG_PATTERNS.search(text or ""):
        return "cuda_oom"
    return None


# --------------------------------------------------------------------------- managed server
class ManagedServer:
    """One harness-owned Basalt server process tree plus its monitor."""

    def __init__(self, argv, base_url, data_dir, *, startup_timeout_s=300.0, health_interval_s=5.0,
                 max_restarts=3, backoff_s=(2.0, 5.0, 15.0), unhealthy_after=3, detach=False,
                 log_name="basalt-server.log", record_name="basalt-managed.json", api_key="", stable_reset_s=600.0):
        u = urlsplit(base_url)
        if u.scheme != "http" or u.hostname not in ("127.0.0.1", "::1", "localhost") or not u.port:
            raise LaunchConfigError("managed server must use an explicit loopback HTTP port")
        self.argv = [str(a) for a in argv]
        self.host = "127.0.0.1" if u.hostname == "localhost" else u.hostname
        self.port = u.port
        self.root = f"http://{'[::1]' if self.host == '::1' else self.host}:{self.port}"
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.log_path = self.data_dir / log_name
        self.record_path = self.data_dir / record_name
        self.startup_timeout_s, self.health_interval_s = float(startup_timeout_s), float(health_interval_s)
        self.max_restarts, self.backoff_s, self.unhealthy_after = int(max_restarts), tuple(backoff_s), int(unhealthy_after)
        self.detach, self.api_key, self.stable_reset_s = detach, api_key, stable_reset_s
        self.supervisor = False        # True when this process is the detached supervisor (recorded for `down`)
        self.proc: subprocess.Popen | None = None
        self.pid: int | None = None
        self.create_time: float | None = None
        self.restarts = 0
        self.state = "stopped"          # stopped|starting|running|restarting|failed
        self.events: list[dict] = []
        self.last_failure: str | None = None
        self._log = None
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._started_mono = 0.0

    # ------------------------------------------------------------ records
    def _event(self, kind, **kw):
        ev = {"ts": time.time(), "kind": kind, **kw}
        self.events.append(ev)
        del self.events[:-200]
        try:
            with (self.data_dir / "basalt-events.jsonl").open("a", encoding="utf-8") as f:
                f.write(json.dumps(ev) + "\n")
        except OSError:
            pass
        return ev

    def read_record(self) -> dict | None:
        try:
            return json.loads(self.record_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None

    def _write_record(self):
        rec = {"server_pid": self.pid, "server_create_time": self.create_time, "port": self.port, "host": self.host,
               "argv": self.argv, "started_at": time.time(), "restarts": self.restarts, "state": self.state,
               "harness_pid": os.getpid(), "harness_create_time": _create_time(os.getpid()), "log": str(self.log_path),
               "supervisor_pid": os.getpid() if self.supervisor else None,
               "supervisor_create_time": _create_time(os.getpid()) if self.supervisor else None}
        tmp = self.record_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(rec, indent=2), encoding="utf-8")
        os.replace(tmp, self.record_path)

    def ownership(self) -> dict:
        """Who is on the port: 'free' | 'managed' (our record, PID+start time verified) | 'external'."""
        if port_free(self.host, self.port):
            return {"owner": "free", "pid": None}
        rec = self.read_record()
        lp = listener_pid(self.port)
        if rec and process_matches(rec.get("server_pid"), rec.get("server_create_time")):
            tree = {rec["server_pid"]}
            try:
                tree |= {c.pid for c in _psutil().Process(rec["server_pid"]).children(recursive=True)}
            except Exception:
                pass
            if lp is None or lp in tree:
                return {"owner": "managed", "pid": rec["server_pid"], "listener_pid": lp, "record": rec}
        return {"owner": "external", "pid": lp, "note": "port is held by a process this harness did not start; it will not be signalled"}

    # ------------------------------------------------------------ http
    def _hdr(self):
        return {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}

    def health(self, timeout=3.0) -> dict | None:
        try:
            code, body = _http_json(self.root + "/health", timeout=timeout, headers=self._hdr())
        except (OSError, ValueError):
            return None
        return {"http": code, **(body if isinstance(body, dict) else {})}

    def ready(self) -> bool:
        h = self.health()
        return bool(h and h["http"] == 200 and h.get("loaded") is not False and not h.get("loading"))

    def alive(self) -> bool:
        if self.proc is not None:
            return self.proc.poll() is None
        return process_matches(self.pid, self.create_time)

    # ------------------------------------------------------------ lifecycle
    def _spawn(self):
        exe = Path(self.argv[0])
        if not exe.is_absolute() or not exe.is_file():
            raise LaunchConfigError("launch argv[0] must be an existing absolute executable")
        if self._log:
            self._log.close()
        self._log = open(self.log_path, "ab")
        self._log.write(f"\n--- harness launch {time.strftime('%Y-%m-%d %H:%M:%S')}: {' '.join(self.argv)}\n".encode())
        self._log.flush()
        flags = 0
        if os.name == "nt":
            flags = subprocess.CREATE_NEW_PROCESS_GROUP | getattr(subprocess, "CREATE_NO_WINDOW", 0)
            if self.detach:
                flags |= subprocess.DETACHED_PROCESS
        self.proc = subprocess.Popen(self.argv, cwd=str(exe.parent), stdin=subprocess.DEVNULL, stdout=self._log,
                                     stderr=subprocess.STDOUT, shell=False, creationflags=flags)
        self.pid, self.create_time = self.proc.pid, _create_time(self.proc.pid)
        self._started_mono = time.monotonic()
        self._write_record()
        self._event("spawned", pid=self.pid)

    def _wait_ready(self):
        end = time.monotonic() + self.startup_timeout_s
        while time.monotonic() < end:
            if self.proc is not None and self.proc.poll() is not None:
                reason = classify_failure_text(tail_text(self.log_path)) or "exit"
                raise RuntimeError(f"Basalt exited during startup (code {self.proc.returncode}, {reason}); see {self.log_path}")
            if self.ready():
                return
            time.sleep(0.5)
        raise TimeoutError(f"Basalt not ready after {self.startup_timeout_s:.0f}s (pid={self.pid}, alive={self.alive()}, "
                           f"port={self.port}); see {self.log_path}")

    def start(self):
        """Launch a new managed server. Refuses when anything already holds the port."""
        with self._lock:
            own = self.ownership()
            if own["owner"] == "managed":
                raise LaunchConfigError(f"a managed Basalt server (pid {own['pid']}) already runs on this port; use adopt()")
            if own["owner"] == "external":
                raise LaunchConfigError(f"port {self.port} is occupied by an external process (pid {own.get('pid')}); "
                                        "refusing to launch or terminate anything")
            self.state = "starting"
            self._spawn()
            try:
                self._wait_ready()
            except Exception:
                self.stop(graceful=False)
                self.state = "failed"
                raise
            self.state = "running"
            self._write_record()
            self._event("ready", pid=self.pid)
            return self.status()

    def adopt(self) -> bool:
        """Take over monitoring of a previously started managed server (verified by PID + start time)."""
        with self._lock:
            own = self.ownership()
            if own["owner"] != "managed":
                return False
            rec = own["record"]
            self.pid, self.create_time, self.proc = rec["server_pid"], rec["server_create_time"], None
            self.restarts = int(rec.get("restarts", 0))
            self.state = "running"
            self._started_mono = time.monotonic()
            self._event("adopted", pid=self.pid)
            return True

    def stop(self, graceful=True, grace_s=20.0) -> dict:
        """Stop only a process verified as ours. POST /v1/unload first (engine's own clean teardown), then terminate the tree."""
        with self._lock:
            self._stop.set()
            t = self._thread
            if t and t is not threading.current_thread():
                t.join(timeout=self.health_interval_s + 5)
            res = {"stopped": False, "pids": []}
            ours = self.proc is not None or process_matches(self.pid, self.create_time)
            if self.proc is not None and self.proc.poll() is None or (self.proc is None and process_matches(self.pid, self.create_time)):
                if graceful:
                    try:
                        _http_json(self.root + "/v1/unload", payload={}, timeout=grace_s, headers=self._hdr())
                        res["unload"] = True
                    except Exception as e:
                        res["unload"] = f"skipped: {e}"
                res["pids"] = kill_tree(self.pid)
                res["stopped"] = True
            elif ours:
                res["note"] = "process already gone"
            if self.proc is not None:
                try:
                    self.proc.wait(timeout=5)
                except Exception:
                    pass
            self.proc = None
            if self._log:
                self._log.close()
                self._log = None
            self.state = "stopped"
            self._event("stopped", **{k: v for k, v in res.items() if k != "pids"})
            try:
                rec = self.read_record()
                if rec and rec.get("server_pid") == self.pid:
                    self.record_path.unlink()
            except OSError:
                pass
            return res

    # ------------------------------------------------------------ monitor / restart
    def start_monitor(self):
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._monitor, name="basalt-health", daemon=True)
        self._thread.start()

    def _failure_reason(self) -> str | None:
        if not self.alive():
            code = self.proc.returncode if self.proc is not None else None
            return classify_failure_text(tail_text(self.log_path)) or f"process_exit({code})"
        return None

    def _monitor(self):
        bad = 0
        while not self._stop.wait(self.health_interval_s):
            reason = self._failure_reason()
            if reason is None:
                h = self.health()
                if h and h["http"] == 200:
                    bad = 0
                    if self.restarts and time.monotonic() - self._started_mono > self.stable_reset_s:
                        self.restarts = 0
                    if h.get("loaded") is False and not h.get("loading"):
                        self._event("engine_unloaded", note="server up, model not loaded (the next request reloads it)")
                    continue
                if h and h["http"] == 503:   # loading / starting
                    continue
                bad += 1
                if bad < self.unhealthy_after:
                    continue
                reason = "unhealthy"
            bad = 0
            self.last_failure = reason
            self._event("crash_detected", reason=reason, restarts_used=self.restarts)
            if self.restarts >= self.max_restarts:
                self.state = "failed"
                self._event("restart_budget_exhausted", max_restarts=self.max_restarts)
                with self._lock:
                    if self.alive():
                        kill_tree(self.pid)
                return
            delay = self.backoff_s[min(self.restarts, len(self.backoff_s) - 1)] if self.backoff_s else 0
            self.state = "restarting"
            if self._stop.wait(delay):
                return
            with self._lock:
                try:
                    if self.alive():      # unhealthy-but-alive: take it down first
                        kill_tree(self.pid)
                    self.restarts += 1
                    self._spawn()
                    self._wait_ready()
                    self.state = "running"
                    self._write_record()
                    self._event("restarted", pid=self.pid, restarts_used=self.restarts)
                except Exception as e:
                    self._event("restart_failed", error=str(e))
                    if self.alive():
                        kill_tree(self.pid)
                    self.last_failure = str(e)

    def status(self) -> dict:
        return {"state": self.state, "pid": self.pid, "alive": self.alive(), "restarts": self.restarts,
                "max_restarts": self.max_restarts, "last_failure": self.last_failure, "log": str(self.log_path),
                "events": list(self.events[-10:])}


# --------------------------------------------------------------------------- stop-by-record (no live object)
def stop_recorded(data_dir, *, grace_s=20.0) -> dict:
    """Stop the server named by the ownership record, only if PID and start time match. Never signals externals."""
    rec_path = Path(data_dir) / "basalt-managed.json"
    try:
        rec = json.loads(rec_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"stopped": False, "reason": "no ownership record"}
    out = {"stopped": False, "pids": []}
    sup = rec.get("supervisor_pid")
    if sup and process_matches(sup, rec.get("supervisor_create_time")):
        try:      # supervisor only (not its children): the server gets a graceful unload below
            _psutil().Process(sup).kill()
            out["supervisor_killed"] = sup
        except Exception as e:
            out["supervisor_killed"] = f"failed: {e}"
    if process_matches(rec.get("server_pid"), rec.get("server_create_time")):
        try:
            _http_json(f"http://{rec.get('host','127.0.0.1')}:{rec['port']}/v1/unload", payload={}, timeout=grace_s)
            out["unload"] = True
        except Exception as e:
            out["unload"] = f"skipped: {e}"
        out["pids"] = kill_tree(rec["server_pid"])
        out["stopped"] = True
    else:
        out["reason"] = "recorded process is not running (or PID was reused): nothing signalled"
    try:
        rec_path.unlink()
    except OSError:
        pass
    return out
