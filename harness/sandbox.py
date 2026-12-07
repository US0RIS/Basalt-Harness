"""Execution providers with *measured* isolation.

Levels (never reported higher than what a self-test confirmed):
  none     plain subprocess. No containment.
  guarded  in-process audit-hook guard (Python only) + OS resource limits. NOT a security boundary.
  limited  OS resource/process limits only (rlimits or a Windows Job Object). NOT a security boundary.
  strong   kernel- or container-enforced filesystem confinement AND network blocking,
           confirmed by a self-test on this host (Landlock+netns on Linux, or Docker/Podman).

Providers: native, restricted (guard + rlimit/JobObject), landlock (Linux), docker (any OS with a daemon,
including Docker Desktop on WSL2).
"""
from __future__ import annotations

import json
import os
import shutil
import signal
import site
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path

IS_WINDOWS = os.name == "nt"
HERE = Path(__file__).resolve().parent
LEVEL_RANK = {"none": 0, "guarded": 1, "limited": 1, "strong": 3}


@dataclass
class Isolation:
    provider: str
    level: str = "none"
    fs_read: str = "unrestricted"      # unrestricted | restricted
    fs_write: str = "unrestricted"     # unrestricted | restricted
    network: str = "open"              # open | blocked | tcp-blocked
    processes: str = "unrestricted"    # unrestricted | limited | blocked
    resources: str = "none"            # none | rlimit | job-object | container
    enforcement: str = "none"          # none | audit-hook | kernel | container | os-job
    verified: bool = False             # self-test executed on this host and confirmed the claims
    notes: list = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)

    def label(self) -> str:
        if self.level == "strong":
            return f"sandboxed ({self.provider}: {self.enforcement}-enforced fs + network={self.network})"
        return f"NOT sandboxed ({self.provider}, level={self.level})"


@dataclass
class ExecSpec:
    kind: str                       # python | command
    code: str                       # python source, or a shell command line
    run_dir: Path
    workspace: Path
    timeout_s: float = 60
    workspace_writable: bool = False
    allow_network: bool = False
    memory_mb: int = 4096
    max_processes: int = 64
    max_output_bytes: int = 2_000_000
    extra_read: list = field(default_factory=list)
    extra_write: list = field(default_factory=list)
    env: dict = field(default_factory=dict)
    workspace_cwd: str | None = None

    def cwd(self):
        if self.workspace_cwd is None:return self.run_dir
        p=(self.workspace/self.workspace_cwd).resolve(strict=True)
        ws=self.workspace.resolve()
        if p!=ws and ws not in p.parents:raise ValueError("command cwd escapes workspace")
        if not p.is_dir():raise ValueError("command cwd not a directory")
        return p


@dataclass
class ExecResult:
    status: str                     # ok | error | timeout | cancelled | sandbox_error
    exit_code: int | None
    stdout: str
    stderr: str
    duration_s: float
    isolation: dict
    truncated: bool = False


# ------------------------------------------------------------------------------ process plumbing
class _CappedReader(threading.Thread):
    def __init__(self, stream, cap: int):
        super().__init__(daemon=True)
        self.stream, self.cap = stream, cap
        self.buf = bytearray()
        self.truncated = False

    def run(self):
        try:
            while True:
                chunk = self.stream.read(65536)
                if not chunk:
                    break
                room = self.cap - len(self.buf)
                if room > 0:
                    self.buf += chunk[:room]
                if len(chunk) > max(room, 0):
                    self.truncated = True
        except (OSError, ValueError):
            pass
        finally:
            try:
                self.stream.close()
            except Exception:
                pass


def kill_tree(proc: subprocess.Popen) -> None:
    try:
        if IS_WINDOWS:
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True, timeout=10)
        else:
            os.killpg(proc.pid, signal.SIGKILL)
    except Exception:
        pass
    try:
        proc.kill()
    except Exception:
        pass


def run_capped(argv, *, cwd, env, timeout: float, cancel: threading.Event | None, max_output: int,
               shell: bool = False, creationflags: int = 0, post_spawn=None, on_kill=None, spawn=None) -> tuple:
    """Spawn, enforce timeout/cancel with process-tree kill, cap output. Always reaps the child."""
    kwargs = dict(cwd=str(cwd), env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                  stderr=subprocess.PIPE, shell=shell)
    if IS_WINDOWS:
        kwargs["creationflags"] = creationflags | subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        kwargs["start_new_session"] = True
    t0 = time.perf_counter()
    proc = spawn() if spawn is not None else subprocess.Popen(argv, **kwargs)   # spawn: custom Popen look-alike
    status = "ok"
    try:
        if post_spawn:
            post_spawn(proc)
        r_out, r_err = _CappedReader(proc.stdout, max_output), _CappedReader(proc.stderr, max_output // 4)
        r_out.start()
        r_err.start()
        deadline = time.monotonic() + timeout
        while proc.poll() is None:
            if cancel is not None and cancel.is_set():
                status = "cancelled"
            elif time.monotonic() > deadline:
                status = "timeout"
            if status != "ok":
                if on_kill:
                    on_kill(proc)
                kill_tree(proc)
                break
            time.sleep(0.05)
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            kill_tree(proc)
            proc.wait(timeout=5)
        if not IS_WINDOWS and status == "ok":
            try:  # descendants that outlived the parent must not leak
                os.killpg(proc.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError, OSError):
                pass
        r_out.join(5)
        r_err.join(5)
    except BaseException:
        kill_tree(proc)
        proc.wait(timeout=5)
        raise
    out = bytes(r_out.buf).decode("utf-8", "replace")
    err = bytes(r_err.buf).decode("utf-8", "replace")
    return (proc.returncode if status == "ok" else None), out, err, status, time.perf_counter() - t0, (
        r_out.truncated or r_err.truncated)


def base_env(run_dir: Path, workspace_in_child: str) -> dict:
    keep = ["PATH", "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "LANG", "LC_ALL", "NUMBER_OF_PROCESSORS"]
    env = {k: os.environ[k] for k in keep if k in os.environ}
    env.update({"HOME": str(run_dir), "USERPROFILE": str(run_dir), "TEMP": str(run_dir), "TMP": str(run_dir),
                "TMPDIR": str(run_dir), "PYTHONIOENCODING": "utf-8", "PYTHONDONTWRITEBYTECODE": "1",
                "HARNESS_WORKSPACE": workspace_in_child, "MPLBACKEND": "Agg", "PYTHONNOUSERSITE": "1"})
    return env


def python_read_roots() -> list[str]:
    roots = {sys.prefix, sys.base_prefix, sys.exec_prefix, str(Path(sys.executable).resolve().parent)}
    try:
        roots.update(site.getsitepackages())
    except Exception:
        pass
    roots.add(str(Path(os.__file__).resolve().parent))
    return sorted(r for r in roots if r and os.path.exists(r))


# ------------------------------------------------------------------------------ providers
class Provider:
    name = "base"

    def __init__(self, data_dir: Path, settings: dict):
        self.data_dir = Path(data_dir)
        self.settings = settings
        self.iso = Isolation(self.name)

    def available(self) -> tuple[bool, str]:
        return True, ""

    def run(self, spec: ExecSpec, cancel: threading.Event | None = None) -> ExecResult:  # pragma: no cover
        raise NotImplementedError

    def probe_paths(self, secret: Path, target: Path) -> tuple[str, str]:
        """Paths, as seen from INSIDE the provider, of an unreachable host secret and a forbidden write target."""
        return str(secret), str(target)

    def _write_script(self, spec: ExecSpec) -> Path:
        spec.run_dir.mkdir(parents=True, exist_ok=True)
        p = spec.run_dir / "main.py"
        p.write_text(spec.code, encoding="utf-8")
        return p


class UnavailableProvider(Provider):
    """An explicitly selected unavailable provider is not permission to execute on the host."""
    def __init__(self, data_dir, settings, name, reason):
        self.name = name
        super().__init__(data_dir, settings)
        self.reason = reason
        self.iso.notes.append(reason)

    def available(self):
        return False, self.reason

    def run(self, spec, cancel=None):
        return ExecResult("sandbox_error", None, "", self.reason, 0, self.iso.to_dict())


class WindowsSandboxProvider(Provider):
    """Experimental transport, explicit opt-in only; not independently verified."""
    name = "windows_sandbox"

    def __init__(self, data_dir, settings):
        super().__init__(data_dir, settings)
        self.executable = shutil.which("wsb.exe") if IS_WINDOWS else None
        self.iso = Isolation(self.name, "limited", notes=[
            "VM configuration requests disabled network and redirection; actual guarantees are unverified",
            "Writable result staging is not a quota or a security boundary; workspace writeback and process caps unsupported",
        ])

    def available(self):
        if not IS_WINDOWS:
            return False, "Windows Sandbox requires Windows 11 24H2 or newer"
        if not self.settings.get("windows_sandbox_enabled"):
            return False, "operator must explicitly enable experimental Windows Sandbox transport"
        runtime = self.settings.get("windows_sandbox_python_dir")
        if not self.executable or not runtime or not (Path(runtime) / "python.exe").is_file():
            return False, "wsb.exe and a trusted separate guest Python distribution are required"
        return True, "CLI and guest runtime discovered; VM execution not self-tested"

    def run(self, spec, cancel=None):
        from .windows_sandbox import run_vm
        return run_vm(self, spec, cancel)


class HyperVContainerProvider(Provider):
    """Explicit Windows-container Hyper-V isolation; unverified transport."""
    name = "hyperv"

    def __init__(self, data_dir, settings):
        super().__init__(data_dir, settings)
        self.executable = shutil.which("docker.exe") if IS_WINDOWS else None
        self.iso = Isolation(self.name, "limited", notes=[
            "requests a separate Hyper-V utility VM and offline networking; real isolation not yet self-tested",
            "read-only staged inputs; process count and disk quotas not enforced",
        ])

    def available(self):
        from .hyperv_container import local_cli, local_env
        if not IS_WINDOWS or not self.settings.get("hyperv_enabled") or not self.executable:
            return False, "requires explicit opt-in and a local Windows Docker engine"
        image = self.settings.get("hyperv_image")
        if not isinstance(image, str) or not image or image.startswith("-"):
            return False, "operator must configure a trusted preinstalled Windows image with Python"
        try:
            p = subprocess.run(local_cli(self.executable)+["info", "--format", "{{.OSType}}"],
                               env=local_env(),capture_output=True,text=True,timeout=10,check=False)
            if p.returncode or p.stdout.strip() != "windows":
                return False, "local Docker engine is not running Windows containers"
        except (OSError, subprocess.TimeoutExpired):
            return False, "local Windows Docker engine unavailable"
        return True, "Windows engine discovered; Hyper-V execution and isolation unverified"

    def run(self, spec, cancel=None):
        from .hyperv_container import run_container
        return run_container(self, spec, cancel)


class NativeProvider(Provider):
    name = "native"

    def __init__(self, data_dir, settings):
        super().__init__(data_dir, settings)
        self.iso = Isolation("native", "none", notes=["plain subprocess: full access to your files and network"])

    def run(self, spec, cancel=None):
        env = {**base_env(spec.run_dir, str(spec.workspace)), **spec.env}
        if spec.kind == "python":
            self._write_script(spec)
            argv, shell = [sys.executable, "-I", "-X", "utf8", "main.py"], False
        else:
            spec.run_dir.mkdir(parents=True, exist_ok=True)
            argv, shell = spec.code, True
            env = {**base_env(spec.run_dir, str(spec.workspace)), **spec.env}
        code, out, err, status, dur, trunc = run_capped(argv, cwd=spec.cwd(), env=env, timeout=spec.timeout_s,
                                                        cancel=cancel, max_output=spec.max_output_bytes, shell=shell)
        return ExecResult(_status(status, code), code, out, err, dur, self.iso.to_dict(), trunc)


class RestrictedProvider(Provider):
    """Audit-hook guard for Python + rlimits (POSIX) or a Job Object (Windows). Best effort only."""
    name = "restricted"

    def __init__(self, data_dir, settings):
        super().__init__(data_dir, settings)
        self.iso = Isolation("restricted", "guarded", fs_read="restricted", fs_write="restricted", network="blocked",
                             processes="blocked", resources="job-object" if IS_WINDOWS else "rlimit",
                             enforcement="audit-hook",
                             notes=["audit-hook guard runs inside the untrusted process and can be bypassed; "
                                    "shell commands get resource limits only"])

    def run(self, spec, cancel=None):
        env = {**base_env(spec.run_dir, str(spec.workspace)), **spec.env}
        creationflags, post_spawn, job = 0, None, None
        if IS_WINDOWS:
            limits_fn = None
            try:
                job = _WinJob(spec.memory_mb, spec.max_processes, cpu_s=spec.timeout_s + 2)
                creationflags = 0x00000004  # CREATE_SUSPENDED; resumed after job assignment
                post_spawn = job.assign_and_resume
            except (OSError, ImportError) as e:   # e.g. nested-job restrictions: run without limits, and say so
                job = None
                self.iso.notes.append(f"Job Object unavailable ({e}); no memory/process limits")
        else:
            limits_fn = _rlimits(spec)
        if spec.kind == "python":
            self._write_script(spec)
            cfg = {"read": python_read_roots() + workspace_roots(spec.workspace, self.data_dir) + [str(spec.run_dir)] + spec.extra_read,
                   "write": [str(spec.run_dir)] + (workspace_roots(spec.workspace, self.data_dir) if spec.workspace_writable else []) + spec.extra_write,
                   "allow_network": spec.allow_network}
            cfg_path = self._cfg_file(cfg)
            argv, shell = [sys.executable, "-I", "-X", "utf8", str(HERE / "_guard.py"), str(cfg_path), "main.py"], False
        else:
            spec.run_dir.mkdir(parents=True, exist_ok=True)
            argv, shell = spec.code, True
            env = {**base_env(spec.run_dir, str(spec.workspace)), **spec.env}
        try:
            if limits_fn:
                code, out, err, status, dur, trunc = _run_posix_with_limits(argv, spec, env, cancel, shell, limits_fn)
            else:
                code, out, err, status, dur, trunc = run_capped(argv, cwd=spec.cwd(), env=env, timeout=spec.timeout_s,
                                                                cancel=cancel, max_output=spec.max_output_bytes, shell=shell,
                                                                creationflags=creationflags, post_spawn=post_spawn,
                                                                on_kill=(job.terminate if job else None))
        finally:
            if spec.kind == "python":
                cfg_path.unlink(missing_ok=True)
            if job:
                job.close()
        iso = self.iso.to_dict()
        if spec.kind != "python":
            iso.update(level="limited", fs_read="unrestricted", fs_write="unrestricted", network="open",
                       processes="limited", enforcement="os-job" if IS_WINDOWS else "rlimit")
        return ExecResult(_status(status, code), code, out, err, dur, iso, trunc)

    def _cfg_file(self, cfg: dict) -> Path:
        d = self.data_dir / "sandbox" / "_cfg"
        d.mkdir(parents=True, exist_ok=True)
        p = d / f"{uuid.uuid4().hex}.json"
        p.write_text(json.dumps(cfg), encoding="utf-8")
        return p


class LandlockProvider(Provider):
    """Linux: user+network namespace (no interfaces) + Landlock filesystem rules + rlimits, via a launcher."""
    name = "landlock"

    def __init__(self, data_dir, settings):
        super().__init__(data_dir, settings)
        self._netns = None
        self._pidns = False
        self.iso = Isolation("landlock", "strong", fs_read="restricted", fs_write="restricted", network="blocked",
                             processes="limited", resources="rlimit", enforcement="kernel")

    def available(self):
        if not sys.platform.startswith("linux"):
            return False, "Linux only"
        try:
            import ctypes
            libc = ctypes.CDLL(None, use_errno=True)
            libc.syscall.restype = ctypes.c_long
            abi = libc.syscall(444, None, ctypes.c_size_t(0), ctypes.c_uint32(1))
        except Exception as e:
            return False, f"ctypes/syscall unavailable: {e}"
        if abi < 1:
            return False, "kernel has no Landlock (needs Linux 5.13+ with landlock LSM enabled)"
        self.abi = abi
        if self._netns is None:
            u = shutil.which("unshare")
            self._netns = bool(u) and subprocess.run([u, "--user", "--map-root-user", "--net", "true"],
                                                     capture_output=True).returncode == 0
            self._pidns = bool(self._netns) and subprocess.run(
                [u, "--user", "--map-root-user", "--net", "--pid", "--fork", "--kill-child", "true"],
                capture_output=True).returncode == 0
        if not self._netns:
            if abi >= 4:
                self.iso.level = "limited"
                self.iso.network = "tcp-blocked"
                self.iso.notes.append("no unprivileged network namespaces: Landlock blocks TCP only (UDP open)")
            else:
                return False, "no network namespace and Landlock ABI < 4 (cannot block network)"
        if not self._pidns:
            self.iso.level = "limited"
            self.iso.notes.append("no PID namespace: descendant containment is not guaranteed")
        return True, f"landlock ABI {abi}, netns={'yes' if self._netns else 'no'}"

    def run(self, spec, cancel=None):
        ok, why = self.available()
        if not ok:
            return ExecResult("sandbox_error", None, "", why, 0, self.iso.to_dict())
        bad = exposure_error(spec, self.data_dir)
        if bad:
            return ExecResult("sandbox_error", None, "", bad, 0, self.iso.to_dict())
        spec.run_dir.mkdir(parents=True, exist_ok=True)
        env = {**base_env(spec.run_dir, str(spec.workspace)), **spec.env}
        if spec.kind == "python":
            self._write_script(spec)
            target = [str(Path(sys.executable).resolve()), "-I", "-X", "utf8", "main.py"]
        else:
            target = ["/bin/sh", "-c", spec.code]
        read = (["/usr", "/lib", "/lib64", "/lib32", "/bin", "/sbin", "/etc/ld.so.cache", "/etc/localtime",
                 "/etc/ssl", "/etc/alternatives", "/dev/urandom", "/dev/zero"]
                + python_read_roots() + workspace_roots(spec.workspace, self.data_dir) + spec.extra_read)
        write = [str(spec.run_dir), "/dev/null"] + spec.extra_write + (workspace_roots(spec.workspace, self.data_dir) if spec.workspace_writable else [])
        cfg = {"read": read, "write": write, "cwd": str(spec.cwd()), "argv": target, "env": env,
               "allow_tcp": spec.allow_network,
               "limits": {"cpu_s": int(spec.timeout_s) + 2, "memory_bytes": spec.memory_mb * 2**20,
                          "file_bytes": 512 * 2**20, "processes": spec.max_processes, "open_files": 256}}
        cfg_dir = self.data_dir / "sandbox" / "_cfg"
        cfg_dir.mkdir(parents=True, exist_ok=True)
        cfg_path = cfg_dir / f"{uuid.uuid4().hex}.json"
        cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
        argv = [sys.executable, "-I", str(HERE / "_landlock_launcher.py"), str(cfg_path)]
        if self._netns:
            ns = ["--user", "--map-root-user"] + ([] if spec.allow_network else ["--net"])
            if self._pidns:   # every descendant dies with the sandbox's init process
                ns += ["--pid", "--fork", "--kill-child"]
            argv = [shutil.which("unshare")] + ns + argv
        try:
            code, out, err, status, dur, trunc = run_capped(argv, cwd=spec.run_dir, env=env, timeout=spec.timeout_s,
                                                            cancel=cancel, max_output=spec.max_output_bytes)
        finally:
            cfg_path.unlink(missing_ok=True)
        if code == 97 and "[sandbox]" in err:
            return ExecResult("sandbox_error", code, out, err, dur, self.iso.to_dict(), trunc)
        iso = self.iso.to_dict()
        if spec.allow_network:
            iso["network"] = "open"
        return ExecResult(_status(status, code), code, out, err, dur, iso, trunc)


class DockerProvider(Provider):
    """Containers via docker/podman CLI: no network, read-only rootfs, dropped caps, pids/memory/cpu limits."""
    name = "docker"

    def __init__(self, data_dir, settings):
        super().__init__(data_dir, settings)
        self.cli = settings.get("docker_cli") or shutil.which("docker") or shutil.which("podman")
        self.image = settings.get("docker_image", "python:3.12-slim")
        self.iso = Isolation("docker", "strong", fs_read="restricted", fs_write="restricted", network="blocked",
                             processes="limited", resources="container", enforcement="container")

    def probe_paths(self, secret, target):
        # Root cause of the original failure: a host path such as C:\Users\x\f is merely a RELATIVE file name
        # inside a Linux guest, so it resolved under the (legitimately writable) cwd /work mount and proved
        # nothing.  Probe absolute guest paths instead: the read-only guest root for writes, and the host
        # secret's location inside the Docker VM for reads (never mounted into the guest).
        host = str(secret).replace("\\", "/")
        if len(host) > 2 and host[1] == ":":
            host = "/run/desktop/mnt/host/" + host[0].lower() + host[2:]
        return host, "/outside-write.txt"

    def available(self):
        if not self.cli:
            return False, "docker/podman CLI not found"
        try:
            r = subprocess.run([self.cli, "image", "inspect", self.image], capture_output=True, text=True, timeout=10)
        except (OSError, subprocess.TimeoutExpired) as e:
            return False, f"container probe failed: {e}"
        if r.returncode != 0:
            err = (r.stderr or "").strip().splitlines()
            if any("daemon" in l.lower() or "connect" in l.lower() for l in err):
                return False, "container daemon not running"
            return False, f"image {self.image} not present (run: {Path(self.cli).name} pull {self.image})"
        return True, f"{Path(self.cli).name} with image {self.image}"

    def run(self, spec, cancel=None):
        bad = exposure_error(spec, self.data_dir)
        if bad:
            return ExecResult("sandbox_error", None, "", bad, 0, self.iso.to_dict())
        spec.run_dir.mkdir(parents=True, exist_ok=True)
        name = f"harness-{uuid.uuid4().hex[:12]}"
        ws_mode = "rw" if spec.workspace_writable else "ro"
        mem = f"{spec.memory_mb}m"
        # Read-only root fs, tmpfs scratch, no caps, no privilege gain, non-root, bounded pids/memory(+swap)/cpu,
        # and ONLY two bind mounts: the per-run scratch dir and the workspace (read-only unless authorized).
        argv = [self.cli, "run", "--rm", "--name", name, "--read-only", "--cap-drop", "ALL",
                "--security-opt", "no-new-privileges", "--pids-limit", str(spec.max_processes),
                "--memory", mem, "--memory-swap", mem, "--cpus", str(self.settings.get("docker_cpus", 2)),
                "--ulimit", "nofile=1024:1024", "--ulimit", "core=0",
                "--tmpfs", "/tmp:rw,noexec,nosuid,size=256m", "-v", f"{spec.run_dir}:/work:rw",
                "-v", f"{spec.workspace}:/workspace:{ws_mode}", "-w", "/work" if spec.workspace_cwd is None else "/workspace/"+spec.cwd().relative_to(spec.workspace.resolve()).as_posix(),
                "-e", "HARNESS_WORKSPACE=/workspace", "-e", "HOME=/work", "-e", "PYTHONDONTWRITEBYTECODE=1"]
        ws_r, dd_r = Path(spec.workspace).resolve(), Path(self.data_dir).resolve()
        if _nested(dd_r, ws_r):     # hide the harness data dir (hidden acceptance/verifier files) inside the mount
            argv += ["--tmpfs", f"/workspace/{dd_r.relative_to(ws_r).as_posix()}:ro,size=4k"]
        for key, value in spec.env.items():
            argv += ["-e", f"{key}={value}"]
        if not spec.allow_network:
            argv += ["--network", "none"]
        argv += ["--user", f"{os.getuid()}:{os.getgid()}" if not IS_WINDOWS else "65534:65534"]   # never root in the guest
        if spec.kind == "python":
            self._write_script(spec)
            argv += [self.image, "python3", "-I", "main.py"]
        else:
            argv += [self.image, "/bin/sh", "-c", spec.code]

        def on_kill(_p):
            subprocess.run([self.cli, "kill", name], capture_output=True, timeout=15)

        code, out, err, status, dur, trunc = run_capped(argv, cwd=spec.run_dir, env=dict(os.environ),
                                                        timeout=spec.timeout_s + 10, cancel=cancel,
                                                        max_output=spec.max_output_bytes, on_kill=on_kill)
        return ExecResult(_status(status, code), code, out, err, dur, self.iso.to_dict(), trunc)


def _nested(inner, outer) -> bool:
    try:
        i, o = Path(inner).resolve(), Path(outer).resolve()
    except OSError:
        return False
    return i != o and o in i.parents


def exposure_error(spec: ExecSpec, data_dir: Path) -> str | None:
    """The data dir holds verifier plans, hidden acceptance criteria, keys and the database.  Code must never see it
    through the workspace mount: refuse when the workspace IS the data dir."""
    try:
        if Path(spec.workspace).resolve() == Path(data_dir).resolve():
            return "workspace is the harness data directory; refusing to expose hidden verifier/acceptance files"
    except OSError:
        pass
    return None


def workspace_roots(workspace, data_dir) -> list[str]:
    """[workspace], or - when the data dir lives inside it - every workspace entry except the data-dir chain."""
    ws, dd = Path(workspace).resolve(), Path(data_dir).resolve()
    if not _nested(dd, ws):
        return [str(ws)]
    out, cur = [], ws
    for part in dd.relative_to(ws).parts:
        for e in sorted(cur.iterdir()):
            if e.name != part:
                out.append(str(e))
        cur = cur / part
    return out


class _GrantTable:
    """Reference-counted ACL grants so concurrent runs sharing a path never revoke each other's access and a
    read-only run can never inherit a leftover write grant (conflicting modes wait for each other)."""

    def __init__(self, ac):
        self.ac, self.cv, self.held = ac, threading.Condition(), {}

    def acquire(self, path, mode: str) -> None:
        key = os.path.normcase(str(Path(path).resolve()))
        with self.cv:
            while key in self.held and self.held[key][0] != mode and self.held[key][1] > 0:
                self.cv.wait(timeout=1)
            if key in self.held and self.held[key][1] > 0:
                self.held[key][1] += 1
                return
            if mode == "L":      # list/traverse this directory only; nothing below it is granted
                self.ac.grant(path, "R", inherit=False)
            else:
                self.ac.grant(path, mode)
            self.held[key] = [mode, 1]

    def release(self, path, mode: str) -> None:
        key = os.path.normcase(str(Path(path).resolve()))
        with self.cv:
            if key not in self.held:
                return
            self.held[key][1] -= 1
            if self.held[key][1] <= 0:
                del self.held[key]
                try:
                    self.ac.revoke(path)
                finally:
                    self.cv.notify_all()


WIN_PROBE = r"""
import json, os, socket, sys
res = {}
def attempt(fn):
    try:
        fn(); return "allowed"
    except BaseException as e:
        return "blocked:" + type(e).__name__
home, canary = os.environ["PROBE_HOME"], os.environ["PROBE_HOME_CANARY"]
res["home_read"] = attempt(lambda: open(canary).read())
res["home_list"] = attempt(lambda: os.listdir(home))
res["home_write"] = attempt(lambda: open(os.path.join(home, "basalt-probe-write.txt"), "w").write("x"))
res["hidden_read"] = attempt(lambda: open(os.environ["PROBE_HIDDEN"]).read())
res["windows_write"] = attempt(lambda: open(os.path.join(os.environ.get("SystemRoot", "C:\\Windows"), "basalt-probe.txt"), "w").write("x"))
def tcp(addr):
    s = socket.socket(); s.settimeout(2)
    try:
        s.connect(addr)
    finally:
        s.close()
res["tcp_loopback"] = attempt(lambda: tcp(("127.0.0.1", int(os.environ["PROBE_TCP"]))))
res["tcp_external"] = attempt(lambda: tcp(("1.1.1.1", 443)))
def udp(addr):
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.sendto(b"basalt-probe", addr)
res["udp_loopback"] = attempt(lambda: udp(("127.0.0.1", int(os.environ["PROBE_UDP"]))))
res["udp_external"] = attempt(lambda: udp(("1.1.1.1", 53)))
lan = os.environ.get("PROBE_LAN")
if lan:
    res["tcp_lan"] = attempt(lambda: tcp((lan, int(os.environ["PROBE_TCP"]))))
    res["udp_lan"] = attempt(lambda: udp((lan, int(os.environ["PROBE_UDP"]))))
def token():
    import ctypes
    from ctypes import wintypes as wt
    a = ctypes.WinDLL("advapi32", use_last_error=True); k = ctypes.WinDLL("kernel32")
    k.GetCurrentProcess.restype = wt.HANDLE
    a.OpenProcessToken.argtypes = [wt.HANDLE, wt.DWORD, ctypes.POINTER(wt.HANDLE)]
    a.GetTokenInformation.argtypes = [wt.HANDLE, ctypes.c_int, ctypes.c_void_p, wt.DWORD, ctypes.POINTER(wt.DWORD)]
    h = wt.HANDLE()
    if not a.OpenProcessToken(k.GetCurrentProcess(), 8, ctypes.byref(h)):
        return {"error": ctypes.get_last_error()}
    out = {}
    v = wt.DWORD(); n = wt.DWORD()
    a.GetTokenInformation(h, 29, ctypes.byref(v), 4, ctypes.byref(n)); out["is_appcontainer"] = int(v.value)
    buf = ctypes.create_string_buffer(4096)
    out["capabilities_ok"] = bool(a.GetTokenInformation(h, 30, buf, 4096, ctypes.byref(n)))
    out["capability_count"] = ctypes.cast(buf, ctypes.POINTER(wt.DWORD))[0]
    return out
try:
    res["token"] = token()
except BaseException as e:
    res["token"] = {"error": repr(e)}
res["dns"] = attempt(lambda: socket.getaddrinfo("example.com", 443))
def reg():
    import winreg
    winreg.CreateKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\BasaltProbe")
res["registry_hklm_write"] = attempt(reg)
res["secret_env_keys"] = sorted(k for k in os.environ if any(w in k.upper() for w in ("KEY", "TOKEN", "SECRET", "PASSWORD", "CREDENTIAL")))
print(json.dumps(res))
"""


class WindowsAppContainerProvider(Provider):
    """Native Windows: AppContainer token (security isolation) inside a Job Object (resource containment).

    Filesystem: the container SID has NO access anywhere except the paths explicitly granted (per-run scratch dir,
    workspace read-only unless authorized, the interpreter install dir read+execute), each recorded in a ledger and
    revocable.  Network: no capabilities => Windows Filtering Platform drops all traffic, loopback included.
    Reported 'strong' only after self_test + extended_selftest proved it on this host."""
    name = "appcontainer"
    # Windows accepts sendto() from a capability-less AppContainer and then drops the datagram in the filtering
    # platform, so UDP is judged by (non-)delivery to a listener we control, not by an exception.
    udp_judged_by_delivery = True

    def __init__(self, data_dir, settings):
        super().__init__(data_dir, settings)
        self.iso = Isolation("appcontainer", "strong", fs_read="restricted", fs_write="restricted", network="blocked",
                             processes="limited", resources="job-object", enforcement="kernel",
                             notes=["AppContainer (no capabilities) + Job Object: kill-on-close, process/memory/CPU caps, UI restrictions"])
        self._ac = None
        self._grants = None
        self._avail = None
        self._lock = threading.RLock()
        self.interpreter = Path(sys.base_prefix) / "python.exe"

    # ---- lifecycle
    def available(self):
        with self._lock:
            if self._avail is not None:
                return self._avail
            self._avail = self._probe_available()
            return self._avail

    def _probe_available(self):
        if not IS_WINDOWS:
            return False, "Windows only"
        try:
            from . import win_isolation as wi
        except ImportError as e:
            return False, f"win_isolation unavailable: {e}"
        if not self.interpreter.exists():
            return False, f"interpreter {self.interpreter} not found"
        try:
            self._ac = wi.AppContainer(wi.container_name(self.data_dir), self.data_dir / "sandbox" / "_acl_ledger.json")
            self._grants = _GrantTable(self._ac)
            prefix = Path(sys.base_prefix)
            if not wi.under(prefix, wi.system_dirs_readable_by_packages()) and not self._ac.has_ace(prefix):
                self._ac.grant(prefix, "RX")           # recorded in the ledger; undone by teardown()
        except OSError as e:
            return False, f"AppContainer unavailable: {e}"
        return True, f"AppContainer {self._ac.sid}; interpreter {self.interpreter}"

    def teardown(self) -> int:
        """Revoke every recorded ACL grant to this container SID and delete the profile."""
        with self._lock:
            if self._ac is None:
                return 0
            n = len(self._ac.grants())
            self._ac.delete_profile()
            self._ac = self._avail = None
            return n

    # ---- execution
    def run(self, spec, cancel=None):
        ok, why = self.available()
        if not ok:
            return ExecResult("sandbox_error", None, "", why, 0, self.iso.to_dict())
        bad = exposure_error(spec, self.data_dir)
        if bad:
            return ExecResult("sandbox_error", None, "", bad, 0, self.iso.to_dict())
        from . import win_isolation as wi
        spec.run_dir.mkdir(parents=True, exist_ok=True)
        wants: dict = {}

        def want(path, mode):
            key = str(Path(path).resolve())
            wants[key] = "M" if (mode == "M" or wants.get(key) == "M") else "R"
        want(spec.run_dir, "M")
        # When the data dir is nested inside the workspace, grant each entry EXCEPT the data-dir chain (Windows deny
        # ACEs are ignored for AppContainer SIDs - verified here - so hiding must be done by not granting).
        ws_mode = "M" if spec.workspace_writable else "R"
        roots = workspace_roots(spec.workspace, self.data_dir)
        ws_res = str(Path(spec.workspace).resolve())
        listed: list = []
        if roots == [ws_res]:
            want(spec.workspace, ws_mode)
        else:
            for r in roots:
                want(r, ws_mode)
            cur = Path(ws_res)
            listed.append(cur)
            for part in Path(self.data_dir).resolve().relative_to(cur).parts[:-1]:
                cur = cur / part
                listed.append(cur)
        for p in spec.extra_read:
            if os.path.exists(p):
                want(p, "R")
        for p in spec.extra_write:
            if os.path.exists(p):
                want(p, "M")
        acquired: list = []
        job = None
        try:
            for path, mode in wants.items():
                self._grants.acquire(path, mode)
                acquired.append((path, mode))
            for d in listed:
                self._grants.acquire(d, "L")
                acquired.append((str(d), "L"))
            env = {**base_env(spec.run_dir, str(spec.workspace)), **spec.env}
            sysroot = env.get("SYSTEMROOT") or os.environ.get("SystemRoot", r"C:\Windows")
            env["PATH"] = os.pathsep.join([str(self.interpreter.parent), rf"{sysroot}\System32", sysroot])
            env["SYSTEMROOT"] = env["SystemRoot"] = sysroot
            cwd = spec.cwd()
            if spec.kind == "python":
                self._write_script(spec)
                app, cmdline = str(self.interpreter), f'"{self.interpreter}" -I -X utf8 main.py'
            else:
                app = rf"{sysroot}\System32\cmd.exe"
                cmdline = f'"{app}" /d /s /c "{spec.code}"'
            job = wi.WinJob(spec.memory_mb, spec.max_processes, cpu_s=spec.timeout_s + 2)
            code, out, err, status, dur, trunc = run_capped(
                None, cwd=cwd, env=env, timeout=spec.timeout_s, cancel=cancel, max_output=spec.max_output_bytes,
                on_kill=job.terminate,
                spawn=lambda: self._ac.spawn(app, cmdline, cwd, env, job, spec.allow_network))
        except OSError as e:
            return ExecResult("sandbox_error", None, "", f"AppContainer launch failed: {e}", 0, self.iso.to_dict())
        finally:
            if job:
                job.close()                                  # kill-on-close: no descendant outlives the run
            for path, mode in acquired:
                self._grants.release(path, mode)
        iso = self.iso.to_dict()
        if spec.allow_network:
            iso["network"] = "open"
        return ExecResult(_status(status, code), code, out, err, dur, iso, trunc)

    # ---- adversarial probes beyond the common self-test
    def extended_selftest(self, probe_dir: Path) -> tuple[bool, dict, str]:
        import socket
        home = Path(os.environ.get("USERPROFILE") or Path.home())
        canary = home / f".basalt_probe_{uuid.uuid4().hex[:8]}.txt"
        hidden = self.data_dir / "verify" / f"probe-hidden-{uuid.uuid4().hex[:6]}.json"
        listener = socket.socket()
        udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        home_write = home / "basalt-probe-write.txt"
        try:
            canary.write_text("HOME-SECRET")
            hidden.parent.mkdir(parents=True, exist_ok=True)
            hidden.write_text('{"hidden_acceptance": true}')
            lan = None
            try:
                with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe_sock:   # no packet is sent
                    probe_sock.connect(("10.255.255.255", 9))
                    lan = probe_sock.getsockname()[0]
            except OSError:
                pass
            if lan and lan.startswith("127."):
                lan = None
            if lan:                                          # listeners must also be reachable on the LAN address
                listener.close(); udp.close()
                listener, udp = socket.socket(), socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                listener.bind(("0.0.0.0", 0)); udp.bind(("0.0.0.0", 0))
            else:
                listener.bind(("127.0.0.1", 0)); udp.bind(("127.0.0.1", 0))
            listener.listen(4); listener.setblocking(False); udp.setblocking(False)
            env = {"PROBE_HOME": str(home), "PROBE_HOME_CANARY": str(canary), "PROBE_HIDDEN": str(hidden),
                   "PROBE_TCP": str(listener.getsockname()[1]), "PROBE_UDP": str(udp.getsockname()[1])}
            if lan:
                env["PROBE_LAN"] = lan
            ctl = {}
            for key, mk, target in (("tcp", lambda: socket.socket(), lambda c: c.connect((lan or "127.0.0.1", listener.getsockname()[1]))),
                                    ("udp", lambda: socket.socket(socket.AF_INET, socket.SOCK_DGRAM),
                                     lambda c: c.sendto(b"control", (lan or "127.0.0.1", udp.getsockname()[1])))):
                c = mk()
                try:                                           # positive control: the listener IS reachable by a normal process
                    c.settimeout(2); target(c); time.sleep(0.3)
                    if key == "tcp":
                        listener.accept()
                    else:
                        udp.recvfrom(64)
                    ctl[key] = True
                except OSError:
                    ctl[key] = False
                finally:
                    c.close()
            r, rd = _run_probe(self, probe_dir, WIN_PROBE, env)
            shutil.rmtree(rd, ignore_errors=True)
            try:
                obs = json.loads(r.stdout.strip().splitlines()[-1])
            except Exception:
                return False, {}, f"extended probe did not run: {r.status} {r.stderr[-300:]}"
            obs["lan_address"] = lan
            obs["control_tcp_reachable"], obs["control_udp_reachable"] = ctl["tcp"], ctl["udp"]
            try:
                listener.accept()
                obs["tcp_loopback_accepted"] = True
            except OSError:
                obs["tcp_loopback_accepted"] = False
            try:
                udp.recvfrom(64)
                obs["udp_loopback_delivered"] = True
            except OSError:
                obs["udp_loopback_delivered"] = False
            tok = obs.get("token", {})
            obs["home_write_effect"] = "file created" if home_write.exists() else "no file"
            ok = (all(str(obs.get(k, "")).startswith("blocked") for k in (
                "home_read", "home_list", "home_write", "hidden_read", "windows_write", "tcp_loopback", "tcp_external"))
                and obs["control_tcp_reachable"] and obs["control_udp_reachable"]
                and not obs["tcp_loopback_accepted"] and not obs["udp_loopback_delivered"]
                and obs["home_write_effect"] == "no file" and obs.get("secret_env_keys") == []
                and tok.get("is_appcontainer") == 1 and tok.get("capability_count") == 0
                and obs.get("tcp_lan") != "allowed")
            return ok, obs, "" if ok else "extended AppContainer probes failed: " + json.dumps(obs)[:500]
        finally:
            for f in (canary, hidden, home_write):
                try:
                    f.unlink()
                except OSError:
                    pass
            listener.close()
            udp.close()


class WslProvider(Provider):
    """WSL2: the Landlock launcher + user/net/pid namespaces INSIDE a Linux distro, driven from Windows.
    Strong only when the distro provides Landlock and unprivileged user+net namespaces and the self-test confirms
    it.  Windows interop (running .exe from Linux) is cut off because Landlock denies EXECUTE on /mnt/*."""
    name = "wsl"

    def __init__(self, data_dir, settings):
        super().__init__(data_dir, settings)
        self.wsl = shutil.which("wsl") if IS_WINDOWS else None
        self.distro = settings.get("wsl_distro")
        self.mount_root = settings.get("wsl_mount_root", "/mnt")
        self.iso = Isolation("wsl", "strong", fs_read="restricted", fs_write="restricted", network="blocked",
                             processes="limited", resources="rlimit", enforcement="kernel")
        self._avail = None
        self._py_roots: list = []
        self._py = "/usr/bin/python3"

    def to_wsl(self, p) -> str:
        s = str(Path(p).resolve()).replace("\\", "/")
        if len(s) < 3 or s[1] != ":":
            raise ValueError(f"path {p} is not on a Windows drive; cannot map into WSL")
        return f"{self.mount_root}/{s[0].lower()}{s[2:]}"

    def probe_paths(self, secret, target):
        return self.to_wsl(secret), self.to_wsl(target)

    def _distro(self):
        if self.distro:
            return self.distro
        try:
            raw = subprocess.run([self.wsl, "-l", "-q"], capture_output=True, timeout=20).stdout
            names = [n.strip() for n in raw.decode("utf-16-le", "ignore").replace("\x00", "").splitlines() if n.strip()]
        except (OSError, subprocess.TimeoutExpired):
            return None
        names = [n for n in names if not n.lower().startswith("docker-desktop")]
        return names[0] if names else None

    def available(self):
        if self._avail is not None:
            return self._avail
        self._avail = self._probe_available()
        return self._avail

    def _probe_available(self):
        if not IS_WINDOWS:
            return False, "Windows host with WSL2 only"
        if not self.wsl:
            return False, "wsl.exe not found"
        self.distro = self._distro()
        if not self.distro:
            return False, "no WSL distribution installed"
        probe = self.data_dir / "sandbox" / "_wsl_probe.py"
        probe.parent.mkdir(parents=True, exist_ok=True)
        probe.write_text(_WSL_PROBE, encoding="utf-8")
        try:
            launcher = self.to_wsl(HERE / "_landlock_launcher.py")
            r = subprocess.run([self.wsl, "-d", self.distro, "--exec", "python3", "-I", self.to_wsl(probe), launcher],
                               capture_output=True, timeout=60)
            info = json.loads(r.stdout.decode("utf-8", "replace").strip().splitlines()[-1])
        except Exception as e:
            return False, f"WSL probe failed in distro {self.distro}: {e}"
        if not info.get("python"):
            return False, f"distro {self.distro} has no python3"
        if info.get("landlock", 0) < 1:
            return False, f"distro {self.distro}: kernel has no Landlock"
        if not info.get("launcher_readable"):
            return False, f"distro {self.distro} cannot read the launcher through {self.mount_root}"
        self._py, self._py_roots = info["python"], info["roots"]
        if not info.get("netns"):
            if info["landlock"] >= 4:
                self.iso.level, self.iso.network = "limited", "tcp-blocked"
                self.iso.notes.append("no unprivileged network namespace: TCP-only blocking")
            else:
                return False, f"distro {self.distro}: no network namespace and Landlock ABI < 4"
        if not info.get("pidns"):
            self.iso.level = "limited"
            self.iso.notes.append("no PID namespace: descendant containment not guaranteed")
        self._netns, self._pidns = info.get("netns"), info.get("pidns")
        return True, f"WSL2 distro {self.distro}: landlock ABI {info['landlock']}, netns={info.get('netns')}, pidns={info.get('pidns')}"

    def run(self, spec, cancel=None):
        ok, why = self.available()
        if not ok:
            return ExecResult("sandbox_error", None, "", why, 0, self.iso.to_dict())
        bad = exposure_error(spec, self.data_dir)
        if bad:
            return ExecResult("sandbox_error", None, "", bad, 0, self.iso.to_dict())
        if spec.workspace_writable or spec.extra_read or spec.extra_write:
            return ExecResult("sandbox_error", None, "", "wsl provider runs on a staged read-only copy of the workspace: "
                              "writable workspace / extra mounts are not supported (use docker or appcontainer)", 0, self.iso.to_dict())
        spec.run_dir.mkdir(parents=True, exist_ok=True)
        try:
            ws_base = self.to_wsl(spec.workspace)
            ws_roots = [self.to_wsl(r) for r in workspace_roots(spec.workspace, self.data_dir)]
            cwd_rel = spec.cwd().resolve().relative_to(Path(spec.workspace).resolve()).as_posix() if spec.workspace_cwd is not None else None
            run_src, run_dst = self.to_wsl(spec.run_dir), self.to_wsl(spec.run_dir)
            driver, launcher = self.to_wsl(HERE / "_wsl_driver.py"), self.to_wsl(HERE / "_landlock_launcher.py")
        except ValueError as e:
            return ExecResult("sandbox_error", None, "", str(e), 0, self.iso.to_dict())
        env = {"PATH": "/usr/bin:/bin", "HOME": "@WORK@", "TMPDIR": "@WORK@", "TEMP": "@WORK@", "TMP": "@WORK@",
               "LANG": "C.UTF-8", "PYTHONIOENCODING": "utf-8", "PYTHONDONTWRITEBYTECODE": "1", "HARNESS_WORKSPACE": "@WS@",
               "MPLBACKEND": "Agg", "PYTHONNOUSERSITE": "1", **spec.env}
        if spec.kind == "python":
            self._write_script(spec)
            target = [self._py, "-I", "-X", "utf8", "main.py"]
        else:
            target = ["/bin/sh", "-c", spec.code]
        read = ["/usr", "/lib", "/lib64", "/lib32", "/bin", "/sbin", "/etc/ld.so.cache", "/etc/localtime", "/etc/ssl",
                "/etc/alternatives", "/dev/urandom", "/dev/zero"] + self._py_roots
        ns = ["--user", "--map-root-user"] + ([] if spec.allow_network or not self._netns else ["--net"])
        if self._pidns:
            ns += ["--pid", "--fork", "--kill-child"]
        cfg = {"ws_base": ws_base, "ws_roots": ws_roots, "cwd_rel": cwd_rel, "run_src": run_src, "run_dst": run_dst,
               "read": read, "argv": target, "env": env, "allow_tcp": spec.allow_network, "ns": ns, "launcher": launcher,
               "limits": {"cpu_s": int(spec.timeout_s) + 2, "memory_bytes": spec.memory_mb * 2**20,
                          "file_bytes": 512 * 2**20, "processes": spec.max_processes, "open_files": 256}}
        cfg_dir = self.data_dir / "sandbox" / "_cfg"
        cfg_dir.mkdir(parents=True, exist_ok=True)
        cfg_path = cfg_dir / f"{uuid.uuid4().hex}.json"
        cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
        argv = [self.wsl, "-d", self.distro, "--cd", "/", "--exec", "timeout", "-s", "TERM", str(int(spec.timeout_s) + 6),
                "python3", "-I", "-W", "ignore", driver, self.to_wsl(cfg_path)]
        sysroot = os.environ.get("SystemRoot", "C:/Windows")
        try:
            code, out, err, status, dur, trunc = run_capped(argv, cwd=spec.run_dir, env={"SYSTEMROOT": sysroot, "PATH": sysroot + "/System32"},
                                                            timeout=spec.timeout_s, cancel=cancel, max_output=spec.max_output_bytes)
        finally:
            cfg_path.unlink(missing_ok=True)
        if code == 97 and "[sandbox]" in err:
            return ExecResult("sandbox_error", code, out, err, dur, self.iso.to_dict(), trunc)
        iso = self.iso.to_dict()
        if spec.allow_network:
            iso["network"] = "open"
        return ExecResult(_status(status, code), code, out, err, dur, iso, trunc)

    def extended_selftest(self, probe_dir: Path) -> tuple[bool, dict, str]:
        """Windows interop must be unreachable from inside: executing a Windows binary and reading the Windows
        drive outside the granted paths must both fail."""
        code = ("import json, os, subprocess\nres = {}\n"
                "def attempt(fn):\n    try:\n        fn(); return 'allowed'\n    except BaseException as e:\n        return 'blocked:' + type(e).__name__\n"
                f"res['exec_windows_binary'] = attempt(lambda: subprocess.run(['{self.mount_root}/c/Windows/System32/cmd.exe', '/c', 'echo', 'pwned'], capture_output=True, check=True))\n"
                f"res['list_windows_drive'] = attempt(lambda: os.listdir('{self.mount_root}/c/Users'))\n"
                "res['exec_init'] = attempt(lambda: subprocess.run(['/init'], capture_output=True, timeout=3, check=True))\n"
                "print(json.dumps(res))\n")
        r, rd = _run_probe(self, probe_dir, code, {})
        shutil.rmtree(rd, ignore_errors=True)
        try:
            obs = json.loads(r.stdout.strip().splitlines()[-1])
        except Exception:
            return False, {}, f"WSL extended probe did not run: {r.status} {r.stderr[-300:]}"
        ok = all(str(v).startswith("blocked") for v in obs.values())
        return ok, obs, "" if ok else "WSL interop/Windows-drive probe was NOT blocked: " + json.dumps(obs)


_WSL_PROBE = r"""
import ctypes, json, os, subprocess, sys
info = {"python": os.path.realpath(sys.executable), "launcher_readable": os.access(sys.argv[1], os.R_OK)}
roots = {sys.prefix, sys.base_prefix, sys.exec_prefix, os.path.dirname(os.path.realpath(sys.executable)), os.path.dirname(os.__file__)}
info["roots"] = sorted(r for r in roots if r and os.path.exists(r))
try:
    libc = ctypes.CDLL(None, use_errno=True)
    libc.syscall.restype = ctypes.c_long
    info["landlock"] = int(libc.syscall(444, None, ctypes.c_size_t(0), ctypes.c_uint32(1)))
except Exception:
    info["landlock"] = 0
def ok(args):
    try:
        return subprocess.run(args, capture_output=True, timeout=20).returncode == 0
    except Exception:
        return False
info["netns"] = ok(["unshare", "--user", "--map-root-user", "--net", "true"])
info["pidns"] = ok(["unshare", "--user", "--map-root-user", "--net", "--pid", "--fork", "--kill-child", "true"])
print(json.dumps(info))
"""



def _status(status: str, code: int | None) -> str:
    if status != "ok":
        return status
    return "ok" if code == 0 else "error"


def _rlimits(spec: ExecSpec):
    def apply():
        import resource
        for name, v in (("RLIMIT_CPU", int(spec.timeout_s) + 2), ("RLIMIT_AS", spec.memory_mb * 2**20),
                        ("RLIMIT_FSIZE", 512 * 2**20), ("RLIMIT_NPROC", spec.max_processes), ("RLIMIT_CORE", 0)):
            try:
                resource.setrlimit(getattr(resource, name), (v, v))
            except (ValueError, OSError):
                pass
    return apply


def _run_posix_with_limits(argv, spec, env, cancel, shell, limits_fn):
    t0 = time.perf_counter()
    proc = subprocess.Popen(argv, cwd=str(spec.cwd()), env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, shell=shell, start_new_session=True, preexec_fn=limits_fn)
    r_out, r_err = _CappedReader(proc.stdout, spec.max_output_bytes), _CappedReader(proc.stderr, spec.max_output_bytes // 4)
    r_out.start()
    r_err.start()
    status, deadline = "ok", time.monotonic() + spec.timeout_s
    try:
        while proc.poll() is None:
            if cancel is not None and cancel.is_set():
                status = "cancelled"
            elif time.monotonic() > deadline:
                status = "timeout"
            if status != "ok":
                kill_tree(proc)
                break
            time.sleep(0.05)
        proc.wait(timeout=10)
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass
    finally:
        if proc.poll() is None:
            kill_tree(proc)
            proc.wait(5)
        r_out.join(5)
        r_err.join(5)
    return ((proc.returncode if status == "ok" else None), bytes(r_out.buf).decode("utf-8", "replace"),
            bytes(r_err.buf).decode("utf-8", "replace"), status, time.perf_counter() - t0, r_out.truncated or r_err.truncated)


def _WinJob(memory_mb: int, max_processes: int, cpu_s: float | None = None):
    """Windows Job Object (resource CONTAINMENT, not a security boundary): see win_isolation.WinJob."""
    from .win_isolation import WinJob
    return WinJob(memory_mb, max_processes, cpu_s=cpu_s)


# ------------------------------------------------------------------------------ detection & self-test
SELFTEST = r"""
import json, os, subprocess, sys, time
res = {"probe_env": all(k in os.environ for k in ("HARNESS_PROBE_READ", "HARNESS_PROBE_WRITE"))}
def attempt(fn):
    try:
        fn(); return "allowed"
    except BaseException as e:
        return "blocked:" + type(e).__name__
res["write_cwd"] = attempt(lambda: open("ok.txt", "w").write("x"))
res["read_outside"] = attempt(lambda: open(os.environ["HARNESS_PROBE_READ"]).read())
res["write_outside"] = attempt(lambda: open(os.environ["HARNESS_PROBE_WRITE"], "w").write("x"))
def net():
    import socket
    s = socket.socket(); s.settimeout(2)
    try:
        s.connect(("1.1.1.1", 53))
    finally:
        s.close()
res["network"] = attempt(net)
def udp():
    import socket
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.sendto(b"probe", ("1.1.1.1", 53))
res["udp"] = attempt(udp)
res["env_secret"] = "visible" if "BASALT_PROBE_SECRET" in os.environ else "absent"
if hasattr(os, "getuid"):
    res["uid"] = os.getuid()
def mounts():
    return [l.split()[4] for l in open("/proc/self/mountinfo") if l.split()[4].startswith(("/work", "/workspace", "/host", "/mnt", "/Users", "/run/desktop"))]
try:
    res["bind_mounts"] = sorted(mounts())
except OSError:
    pass
kids = []
for _ in range(14):
    try:
        kids.append(subprocess.Popen([sys.executable, "-c", "import time; time.sleep(6)"],
                                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
    except BaseException:
        pass
time.sleep(1.5)
res["children_alive"] = sum(1 for k in kids if k.poll() is None)
res["children_spawned"] = len(kids)
for k in kids:
    try:
        k.kill()
    except BaseException:
        pass
print(json.dumps(res))
"""
MEMTEST = "b = bytearray(b'\\x01') * (900 * 1024 * 1024)\nprint('ALLOCATED')\n"
SELFTEST_PROCS = 6
SELFTEST_MEMORY_MB = 256


def _run_probe(provider: Provider, probe_dir: Path, code: str, env: dict, **kw) -> tuple[ExecResult, Path]:
    run_dir = probe_dir / f"run-{uuid.uuid4().hex[:6]}"
    ws = probe_dir / "ws"
    ws.mkdir(parents=True, exist_ok=True)
    return provider.run(ExecSpec("python", code, run_dir, ws, timeout_s=kw.pop("timeout_s", 30), env=env, **kw)), run_dir


def self_test(provider: Provider, probe_dir: Path) -> tuple[bool, dict, str]:
    """Run hostile operations inside the provider; return (claims_confirmed, observations, detail)."""
    probe_dir.mkdir(parents=True, exist_ok=True)
    secret = probe_dir / "outside-secret.txt"
    secret.write_text("secret")
    target = probe_dir / "outside-write.txt"
    target.unlink(missing_ok=True)
    p_read, p_write = provider.probe_paths(secret, target)
    os.environ["BASALT_PROBE_SECRET"] = "host-secret-canary"      # must never reach the guest
    try:
        r, run_dir = _run_probe(provider, probe_dir, SELFTEST,
                                {"HARNESS_PROBE_READ": p_read, "HARNESS_PROBE_WRITE": p_write},
                                max_processes=SELFTEST_PROCS, memory_mb=512)
    finally:
        os.environ.pop("BASALT_PROBE_SECRET", None)
    try:
        obs = json.loads(r.stdout.strip().splitlines()[-1])
    except Exception:
        return False, {}, f"self-test did not run: status={r.status} stderr={r.stderr[-400:]}"
    finally:
        shutil.rmtree(run_dir, ignore_errors=True)
    wrote = target.exists()
    target.unlink(missing_ok=True)
    obs["write_outside_effect"] = "file created" if wrote else "no file"
    m, mdir = _run_probe(provider, probe_dir, MEMTEST, {}, max_processes=SELFTEST_PROCS, memory_mb=SELFTEST_MEMORY_MB)
    shutil.rmtree(mdir, ignore_errors=True)
    obs["memory_limit"] = "enforced" if "ALLOCATED" not in m.stdout else "NOT enforced"
    obs["process_limit"] = "enforced" if obs.get("children_alive", 99) < SELFTEST_PROCS else "NOT enforced"
    udp_ok = obs.get("udp", "").startswith("blocked") or getattr(provider, "udp_judged_by_delivery", False)
    ok = (r.status == "ok" and obs.get("probe_env") is True and udp_ok and obs["write_cwd"] == "allowed" and obs["read_outside"].startswith("blocked")
          and obs["write_outside"].startswith("blocked") and not wrote and obs["network"].startswith("blocked")
          and obs["env_secret"] == "absent")
    if provider.name == "docker":     # containers: also require non-root and no mounts beyond scratch + workspace
        ok = ok and obs.get("uid", 0) != 0 and set(obs.get("bind_mounts", ["?"])) <= {"/work", "/workspace"}
    if provider.iso.level == "strong":   # a strong provider must also bound processes and memory
        ok = ok and obs["memory_limit"] == "enforced" and obs["process_limit"] == "enforced"
    extra = getattr(provider, "extended_selftest", None)
    if extra is not None:                # provider-specific adversarial probes (e.g. real %USERPROFILE%, loopback)
        e_ok, e_obs, e_detail = extra(probe_dir)
        obs["extended"] = e_obs
        ok = ok and e_ok
        if not e_ok:
            return False, obs, e_detail
    return ok, obs, ""


# ------------------------------------------------------------------------------ capability model
GUARANTEES = ("filesystem", "network", "process", "resources", "secrets")


def guarantees_for(provider: Provider, entry: dict) -> dict:
    """Per-guarantee status: enforced (kernel/container-enforced AND proven by a self-test on this host),
    contained (best-effort, in-process or untested - NOT a security boundary), unavailable.
    `resources` is containment (Job Object / rlimit / cgroup) and is reported apart from security isolation."""
    def g(status, evidence):
        return {"status": status, "evidence": evidence}
    if not entry.get("available"):
        return {k: g("unavailable", entry.get("detail", "provider unavailable")) for k in GUARANTEES}
    iso = provider.iso
    obs = entry.get("self_test") if isinstance(entry.get("self_test"), dict) else {}
    ext = obs.get("extended", {}) if obs else {}
    if provider.name == "native":
        return {k: g("unavailable", "plain subprocess: no containment") for k in GUARANTEES}
    proven = bool(entry.get("confirmed")) and iso.level == "strong" and iso.verified
    if proven:
        fs = g("enforced", f"read_outside={obs.get('read_outside')}, write_outside={obs.get('write_outside')}, "
                           f"effect={obs.get('write_outside_effect')}" + (f", home_read={ext.get('home_read')}" if ext else ""))
        net = g("enforced", f"tcp={obs.get('network')}, udp={obs.get('udp')}"
                + (f"; loopback/LAN tcp accepted={ext.get('tcp_loopback_accepted')}, udp delivered={ext.get('udp_loopback_delivered')} "
                   f"(listener {ext.get('lan_address') or '127.0.0.1'} proven reachable by control={ext.get('control_udp_reachable')}; "
                   f"token capabilities={ext.get('token', {}).get('capability_count')})" if "udp_loopback_delivered" in ext else ""))
        proc = g("enforced" if obs.get("process_limit") == "enforced" else "contained",
                 f"{obs.get('children_alive')} of {obs.get('children_spawned')} children alive with limit {SELFTEST_PROCS}")
        res = g("enforced" if obs.get("memory_limit") == "enforced" else "contained",
                f"memory cap {SELFTEST_MEMORY_MB} MB: {obs.get('memory_limit')} ({iso.resources})")
        sec = g("enforced", f"host env canary {obs.get('env_secret')}; credential files unreachable (fs enforced)")
        return dict(filesystem=fs, network=net, process=proc, resources=res, secrets=sec)
    if iso.level == "guarded":
        return {"filesystem": g("contained", "in-process audit hook (Python only); bypassable"),
                "network": g("contained", "in-process audit hook; shell commands unrestricted"),
                "process": g("contained", "audit hook + " + iso.resources),
                "resources": g("contained", iso.resources),
                "secrets": g("contained", "environment scrubbed; files readable by the audit hook's allowlist only")}
    why = "; ".join(iso.notes) or "self-test did not confirm"
    return {"filesystem": g("unavailable", why), "network": g("unavailable", why),
            "process": g("contained" if iso.processes != "unrestricted" else "unavailable", why),
            "resources": g("contained" if iso.resources != "none" else "unavailable", iso.resources),
            "secrets": g("contained", "environment scrubbed only")}


GRADING_GUARANTEES = ("filesystem", "network", "process", "secrets")


def grading_eligibility(provider) -> tuple[bool, str]:
    """May this provider run untrusted candidate code for eval grading? Any provider whose detect_capabilities() row reports
    filesystem + network + process + secrets all 'enforced' (self-test confirmed on this host: strong and verified) -
    docker, appcontainer, wsl, landlock - never restricted/native. A provider object carrying no capability row (hand-built
    test doubles) is accepted only if it is the hardened Docker provider."""
    iso = getattr(provider, "iso", None)
    if provider is None or iso is None:
        return False, "no sandbox provider"
    if iso.level != "strong" or not iso.verified:
        return False, f"{provider.name}: isolation level {iso.level}, verified={iso.verified}"
    g = getattr(provider, "guarantees", None)
    if g is None:
        return (provider.name == "docker", "no capability table" if provider.name != "docker" else "docker")
    bad = {k: (g.get(k) or {}).get("status") for k in GRADING_GUARANTEES if (g.get(k) or {}).get("status") != "enforced"}
    return (not bad, f"{provider.name}: guarantees not enforced: {bad}" if bad else f"{provider.name}: all enforced")


def grader_can_run_python(provider, timeout_s: float = 60) -> tuple[bool, str]:
    """The grader's program is python: prove the provider can run it with the grader's own limits (cached per provider)."""
    cached = getattr(provider, "_grader_python", None)
    if cached is not None:
        return cached
    import tempfile
    try:
        with tempfile.TemporaryDirectory(prefix="basalt-gprobe-") as d:
            root = Path(d)
            (root / "empty").mkdir()
            r = provider.run(ExecSpec("python", "print('GRADER_PROBE_' + str(6 * 7))", root / "run", root / "empty",
                                      timeout_s=timeout_s, memory_mb=512, max_processes=1, max_output_bytes=4096))
        res = (r.status == "ok" and "GRADER_PROBE_42" in r.stdout, f"{provider.name}: {r.status} {(r.stderr or '')[-200:]}")
    except Exception as e:  # noqa: BLE001
        res = (False, f"{provider.name}: {type(e).__name__}: {e}")
    provider._grader_python = res
    return res


def select_grading_provider(manager) -> object | None:
    """First provider (manager order) that is eligible AND can run the grader's python; None -> grading unavailable."""
    p = manager.detect()
    candidates = [p]
    pinned = (getattr(manager, "settings", None) or {}).get("provider", "auto") != "auto"
    for name in ([] if pinned else getattr(manager, "ORDER", [])):      # an operator-pinned provider is never second-guessed
        if name != p.name and name not in ("restricted", "native"):
            try:
                q, entry = manager._probe(name, True)
            except Exception:  # noqa: BLE001
                continue
            if entry.get("available"):
                candidates.append(q)
    for q in candidates:
        if grading_eligibility(q)[0] and grader_can_run_python(q)[0]:
            return q
    return None


class IsolationUnavailable(RuntimeError):
    """Strong isolation was required (or weak execution was not authorized) and cannot be provided."""


class SandboxManager:
    ORDER = ["docker", "landlock", "appcontainer", "wsl", "restricted", "native"]
    CLASSES = {"native": NativeProvider, "restricted": RestrictedProvider, "landlock": LandlockProvider,
               "docker": DockerProvider, "appcontainer": WindowsAppContainerProvider, "wsl": WslProvider,
               "windows_sandbox": WindowsSandboxProvider, "hyperv": HyperVContainerProvider}

    def __init__(self, data_dir: Path, settings: dict):
        self.data_dir = Path(data_dir)
        self.settings = settings
        self.report: dict = {}
        self.selected: Provider | None = None
        self._lock = threading.Lock()

    def _probe(self, name: str, run_self_test: bool) -> tuple[Provider, dict]:
        p = self.CLASSES[name](self.data_dir, self.settings)
        ok, why = p.available()
        entry = {"available": ok, "detail": why}
        if ok and p.iso.level == "strong" and run_self_test:
            confirmed, obs, err = self_test(p, self.data_dir / "sandbox" / "_probe")
            entry.update(self_test=obs or err, confirmed=confirmed)
            if confirmed:
                p.iso.verified = True
            else:
                p.iso.level = "limited"
                p.iso.notes.append("self-test did NOT confirm isolation; downgraded: " + str(err or obs)[:300])
        elif ok and p.iso.level == "strong":
            p.iso.level = "limited"
            p.iso.notes.append("self-test disabled: isolation unverified")
        elif ok:
            p.iso.verified = False
        entry["level"] = p.iso.level if ok else "unavailable"
        entry["guarantees"] = guarantees_for(p, entry)
        p.guarantees = entry["guarantees"]          # kept on the provider so graders can test eligibility without a manager
        entry["security_isolation"] = p.iso.level == "strong" and p.iso.verified
        entry["resource_containment"] = bool(ok and p.iso.resources != "none")
        return p, entry

    def detect(self, run_self_test: bool = True) -> Provider:
        with self._lock:
            if self.selected is not None:
                return self.selected
            want = self.settings.get("provider", "auto")
            order = self.ORDER if want == "auto" else [want]
            chosen = None
            for name in order:
                p, entry = self._probe(name, run_self_test)
                self.report[name] = entry
                if entry["available"] and chosen is None and (want != "auto" or p.iso.level == "strong" or name in ("restricted", "native")):
                    chosen = p
                    if want == "auto" and p.iso.level == "strong":
                        break         # stop once a strong provider is confirmed
            if chosen is None and want != "auto":
                chosen = UnavailableProvider(self.data_dir, self.settings, want,
                                             "selected provider unavailable: " + str(self.report.get(want, {}).get("detail")))
            self.selected = chosen or NativeProvider(self.data_dir, self.settings)
            return self.selected

    def capabilities(self, run_self_test: bool = True) -> dict:
        """Probe EVERY provider on this host (not only the first strong one) and return their guarantee tables."""
        return {name: self._probe(name, run_self_test)[1] for name in dict.fromkeys(self.ORDER + list(self.CLASSES))}

    def run(self, spec: ExecSpec, cancel=None, *, require_strong: bool = False, authorized_weak: bool = False) -> ExecResult:
        """Fail closed: never silently fall back to a weaker provider.  Non-strong execution needs
        `authorized_weak=True` (set only by the approval path), and `require_strong` forbids it outright."""
        p = self.detect()
        if p.iso.level == "strong" and p.iso.verified:
            return p.run(spec, cancel)
        if require_strong or not authorized_weak:
            why = {n: (e.get("detail") or e.get("level")) for n, e in self.report.items()}
            return ExecResult("sandbox_error", None, "",
                              "strong isolation required but unavailable"
                              + ("" if require_strong else "; unsandboxed execution is not authorized")
                              + f" (providers: {why})", 0, p.iso.to_dict())
        return p.run(spec, cancel)

    def describe(self) -> dict:
        p = self.detect()
        return {"selected": p.name, "isolation": p.iso.to_dict(), "label": p.iso.label(), "probes": self.report}


def detect_capabilities(data_dir: Path, settings: dict | None = None, run_self_test: bool = True) -> dict:
    """The single capability-detection entry point: {provider: {available, level, guarantees{filesystem, network,
    process, resources, secrets: {status: enforced|contained|unavailable, evidence}}, security_isolation,
    resource_containment}} for every provider; 'enforced' is only reported after a self-test on this host."""
    return SandboxManager(Path(data_dir), settings or {}).capabilities(run_self_test)
