"""Native Windows isolation primitives (ctypes only, no third-party dependency).

Two distinct things live here and must never be conflated:

  * SECURITY ISOLATION  - an AppContainer token (``AppContainer``).  The process runs as a package SID with NO
    capabilities: the kernel denies it every file the container SID was not explicitly granted, and Windows
    Filtering Platform drops all of its network traffic (including loopback).  Registry/objects/desktop are
    likewise AppContainer-scoped.  Grants are made ONLY to that container SID, are recorded in a ledger, and are
    revocable (``revoke_all``).
  * RESOURCE CONTAINMENT - a Job Object (``WinJob``): kill-on-close, active-process cap, memory cap, CPU-time cap
    and UI restrictions.  This stops runaway code; by itself it is NOT a security boundary.

Nothing here reports a guarantee: ``sandbox.WindowsAppContainerProvider`` only claims "strong" after a real
self-test on this machine proved each guarantee.
"""
from __future__ import annotations

import ctypes
import hashlib
import json
import msvcrt
import os
import subprocess
import sys
import threading
import time
from ctypes import wintypes as wt
from pathlib import Path

if os.name != "nt":                                                 # pragma: no cover
    raise ImportError("win_isolation is Windows-only")

k32 = ctypes.WinDLL("kernel32", use_last_error=True)
adv = ctypes.WinDLL("advapi32", use_last_error=True)
userenv = ctypes.WinDLL("userenv", use_last_error=True)
ntdll = ctypes.WinDLL("ntdll")

PVOID = ctypes.c_void_p
HRESULT = ctypes.c_long
ERROR_ALREADY_EXISTS_HR = 0x800700B7

# ---------------------------------------------------------------------------------------------- signatures
k32.CreateJobObjectW.argtypes = [PVOID, wt.LPCWSTR]
k32.CreateJobObjectW.restype = wt.HANDLE
k32.SetInformationJobObject.argtypes = [wt.HANDLE, ctypes.c_int, PVOID, wt.DWORD]
k32.SetInformationJobObject.restype = wt.BOOL
k32.QueryInformationJobObject.argtypes = [wt.HANDLE, ctypes.c_int, PVOID, wt.DWORD, PVOID]
k32.QueryInformationJobObject.restype = wt.BOOL
k32.AssignProcessToJobObject.argtypes = [wt.HANDLE, wt.HANDLE]
k32.AssignProcessToJobObject.restype = wt.BOOL
k32.TerminateJobObject.argtypes = [wt.HANDLE, wt.UINT]
k32.TerminateJobObject.restype = wt.BOOL
k32.CloseHandle.argtypes = [wt.HANDLE]
k32.CloseHandle.restype = wt.BOOL
k32.CreatePipe.argtypes = [ctypes.POINTER(wt.HANDLE), ctypes.POINTER(wt.HANDLE), PVOID, wt.DWORD]
k32.CreatePipe.restype = wt.BOOL
k32.SetHandleInformation.argtypes = [wt.HANDLE, wt.DWORD, wt.DWORD]
k32.SetHandleInformation.restype = wt.BOOL
k32.CreateFileW.argtypes = [wt.LPCWSTR, wt.DWORD, wt.DWORD, PVOID, wt.DWORD, wt.DWORD, wt.HANDLE]
k32.CreateFileW.restype = wt.HANDLE
k32.InitializeProcThreadAttributeList.argtypes = [PVOID, wt.DWORD, wt.DWORD, ctypes.POINTER(ctypes.c_size_t)]
k32.InitializeProcThreadAttributeList.restype = wt.BOOL
k32.UpdateProcThreadAttribute.argtypes = [PVOID, wt.DWORD, ctypes.c_size_t, PVOID, ctypes.c_size_t, PVOID, PVOID]
k32.UpdateProcThreadAttribute.restype = wt.BOOL
k32.DeleteProcThreadAttributeList.argtypes = [PVOID]
k32.DeleteProcThreadAttributeList.restype = None
k32.ResumeThread.argtypes = [wt.HANDLE]
k32.ResumeThread.restype = wt.DWORD
k32.WaitForSingleObject.argtypes = [wt.HANDLE, wt.DWORD]
k32.WaitForSingleObject.restype = wt.DWORD
k32.GetExitCodeProcess.argtypes = [wt.HANDLE, ctypes.POINTER(wt.DWORD)]
k32.GetExitCodeProcess.restype = wt.BOOL
k32.TerminateProcess.argtypes = [wt.HANDLE, wt.UINT]
k32.TerminateProcess.restype = wt.BOOL
k32.LocalFree.argtypes = [PVOID]
k32.LocalFree.restype = PVOID
ntdll.NtResumeProcess.argtypes = [wt.HANDLE]
ntdll.NtResumeProcess.restype = ctypes.c_long
userenv.CreateAppContainerProfile.argtypes = [wt.LPCWSTR, wt.LPCWSTR, wt.LPCWSTR, PVOID, wt.DWORD, ctypes.POINTER(PVOID)]
userenv.CreateAppContainerProfile.restype = HRESULT
userenv.DeriveAppContainerSidFromAppContainerName.argtypes = [wt.LPCWSTR, ctypes.POINTER(PVOID)]
userenv.DeriveAppContainerSidFromAppContainerName.restype = HRESULT
userenv.DeleteAppContainerProfile.argtypes = [wt.LPCWSTR]
userenv.DeleteAppContainerProfile.restype = HRESULT
adv.ConvertSidToStringSidW.argtypes = [PVOID, ctypes.POINTER(wt.LPWSTR)]
adv.ConvertSidToStringSidW.restype = wt.BOOL
adv.ConvertStringSidToSidW.argtypes = [wt.LPCWSTR, ctypes.POINTER(PVOID)]
adv.ConvertStringSidToSidW.restype = wt.BOOL
adv.FreeSid.argtypes = [PVOID]
adv.FreeSid.restype = PVOID

# ---------------------------------------------------------------------------------------------- constants
CREATE_SUSPENDED = 0x4
EXTENDED_STARTUPINFO_PRESENT = 0x80000
CREATE_UNICODE_ENVIRONMENT = 0x400
CREATE_NO_WINDOW = 0x08000000
CREATE_NEW_PROCESS_GROUP = 0x200
STARTF_USESTDHANDLES = 0x100
HANDLE_FLAG_INHERIT = 0x1
PROC_THREAD_ATTRIBUTE_HANDLE_LIST = 0x00020002
PROC_THREAD_ATTRIBUTE_SECURITY_CAPABILITIES = 0x00020009
PROC_THREAD_ATTRIBUTE_ALL_APPLICATION_PACKAGES_POLICY = 0x0002000F
INTERNET_CLIENT_SID = "S-1-15-3-1"

# JOBOBJECT limit flags
JOB_LIMIT_PROCESS_TIME = 0x2
JOB_LIMIT_JOB_TIME = 0x4
JOB_LIMIT_ACTIVE_PROCESS = 0x8
JOB_LIMIT_PROCESS_MEMORY = 0x100
JOB_LIMIT_JOB_MEMORY = 0x200
JOB_LIMIT_DIE_ON_UNHANDLED = 0x400
JOB_LIMIT_KILL_ON_CLOSE = 0x2000
UI_ALL = 0xFF       # handles, clipboard r/w, system params, display settings, global atoms, desktop, exit windows


class SID_AND_ATTRIBUTES(ctypes.Structure):
    _fields_ = [("Sid", PVOID), ("Attributes", wt.DWORD)]


class SECURITY_CAPABILITIES(ctypes.Structure):
    _fields_ = [("AppContainerSid", PVOID), ("Capabilities", PVOID), ("CapabilityCount", wt.DWORD), ("Reserved", wt.DWORD)]


class SECURITY_ATTRIBUTES(ctypes.Structure):
    _fields_ = [("nLength", wt.DWORD), ("lpSecurityDescriptor", PVOID), ("bInheritHandle", wt.BOOL)]


class STARTUPINFOW(ctypes.Structure):
    _fields_ = [("cb", wt.DWORD), ("lpReserved", wt.LPWSTR), ("lpDesktop", wt.LPWSTR), ("lpTitle", wt.LPWSTR),
                ("dwX", wt.DWORD), ("dwY", wt.DWORD), ("dwXSize", wt.DWORD), ("dwYSize", wt.DWORD),
                ("dwXCountChars", wt.DWORD), ("dwYCountChars", wt.DWORD), ("dwFillAttribute", wt.DWORD),
                ("dwFlags", wt.DWORD), ("wShowWindow", wt.WORD), ("cbReserved2", wt.WORD), ("lpReserved2", PVOID),
                ("hStdInput", wt.HANDLE), ("hStdOutput", wt.HANDLE), ("hStdError", wt.HANDLE)]


class STARTUPINFOEXW(ctypes.Structure):
    _fields_ = [("StartupInfo", STARTUPINFOW), ("lpAttributeList", PVOID)]


class PROCESS_INFORMATION(ctypes.Structure):
    _fields_ = [("hProcess", wt.HANDLE), ("hThread", wt.HANDLE), ("dwProcessId", wt.DWORD), ("dwThreadId", wt.DWORD)]


k32.CreateProcessW.argtypes = [wt.LPCWSTR, wt.LPWSTR, PVOID, PVOID, wt.BOOL, wt.DWORD, PVOID, wt.LPCWSTR,
                               ctypes.POINTER(STARTUPINFOEXW), ctypes.POINTER(PROCESS_INFORMATION)]
k32.CreateProcessW.restype = wt.BOOL


class _BASIC(ctypes.Structure):
    _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                ("LimitFlags", wt.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wt.DWORD),
                ("Affinity", ctypes.c_size_t), ("PriorityClass", wt.DWORD), ("SchedulingClass", wt.DWORD)]


class _IO(ctypes.Structure):
    _fields_ = [(n, ctypes.c_ulonglong) for n in ("r", "w", "o", "rb", "wb", "ob")]


class _EXT(ctypes.Structure):
    _fields_ = [("Basic", _BASIC), ("Io", _IO), ("ProcessMemoryLimit", ctypes.c_size_t),
                ("JobMemoryLimit", ctypes.c_size_t), ("PeakProcessMemoryUsed", ctypes.c_size_t),
                ("PeakJobMemoryUsed", ctypes.c_size_t)]


class _ACCOUNTING(ctypes.Structure):
    _fields_ = [("TotalUserTime", ctypes.c_int64), ("TotalKernelTime", ctypes.c_int64),
                ("ThisPeriodTotalUserTime", ctypes.c_int64), ("ThisPeriodTotalKernelTime", ctypes.c_int64),
                ("TotalPageFaultCount", wt.DWORD), ("TotalProcesses", wt.DWORD), ("ActiveProcesses", wt.DWORD),
                ("TotalTerminatedProcesses", wt.DWORD)]


# ---------------------------------------------------------------------------------------------- Job Object
class WinJob:
    """Resource containment (NOT a security boundary): kill-on-close, process/memory/CPU caps, UI restrictions."""

    def __init__(self, memory_mb: int, max_processes: int, cpu_s: float | None = None, ui_restrict: bool = True):
        self.job = k32.CreateJobObjectW(None, None)
        if not self.job:
            raise OSError(f"CreateJobObjectW failed: {ctypes.get_last_error()}")
        info = _EXT()
        flags = JOB_LIMIT_ACTIVE_PROCESS | JOB_LIMIT_JOB_MEMORY | JOB_LIMIT_PROCESS_MEMORY | JOB_LIMIT_KILL_ON_CLOSE \
            | JOB_LIMIT_DIE_ON_UNHANDLED
        info.Basic.ActiveProcessLimit = max(1, int(max_processes))
        info.JobMemoryLimit = info.ProcessMemoryLimit = int(memory_mb) * 2**20
        if cpu_s:
            flags |= JOB_LIMIT_JOB_TIME
            info.Basic.PerJobUserTimeLimit = int(cpu_s * 10_000_000)      # 100 ns units
        info.Basic.LimitFlags = flags
        self.limits = {"active_processes": info.Basic.ActiveProcessLimit, "memory_mb": int(memory_mb),
                       "cpu_s": cpu_s, "kill_on_close": True, "ui_restrictions": bool(ui_restrict)}
        if not k32.SetInformationJobObject(self.job, 9, ctypes.byref(info), ctypes.sizeof(info)):
            err = ctypes.get_last_error()
            self.close()
            raise OSError(f"SetInformationJobObject(limits) failed: {err}")
        if ui_restrict:
            ui = wt.DWORD(UI_ALL)
            if not k32.SetInformationJobObject(self.job, 4, ctypes.byref(ui), ctypes.sizeof(ui)):
                err = ctypes.get_last_error()
                self.close()
                raise OSError(f"SetInformationJobObject(ui) failed: {err}")

    def assign(self, process_handle) -> None:
        if not k32.AssignProcessToJobObject(self.job, wt.HANDLE(int(process_handle))):
            raise OSError(f"AssignProcessToJobObject failed: {ctypes.get_last_error()}")

    def assign_and_resume(self, proc) -> None:     # for subprocess.Popen(CREATE_SUSPENDED)
        h = int(proc._handle)
        if not k32.AssignProcessToJobObject(self.job, h):
            err = ctypes.get_last_error()
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True, timeout=10)
            raise OSError(f"AssignProcessToJobObject failed: {err}")
        if ntdll.NtResumeProcess(h) != 0:
            self.terminate()
            raise OSError("NtResumeProcess failed")

    def active_processes(self) -> int:
        acc = _ACCOUNTING()
        if self.job and k32.QueryInformationJobObject(self.job, 1, ctypes.byref(acc), ctypes.sizeof(acc), None):
            return int(acc.ActiveProcesses)
        return -1

    def terminate(self, _proc=None) -> None:
        if self.job:
            k32.TerminateJobObject(self.job, 1)

    def close(self) -> None:
        if self.job:
            k32.CloseHandle(self.job)
            self.job = None


# ---------------------------------------------------------------------------------------------- child process
class _WinProc:
    """Minimal subprocess.Popen look-alike for a process created with CreateProcessW."""

    def __init__(self, hproc, hthread, pid, stdout, stderr):
        self._handle, self._hthread, self.pid = hproc, hthread, pid
        self.stdout, self.stderr, self.stdin = stdout, stderr, None
        self.returncode = None

    def poll(self):
        if self.returncode is None:
            if k32.WaitForSingleObject(self._handle, 0) == 0:
                code = wt.DWORD()
                k32.GetExitCodeProcess(self._handle, ctypes.byref(code))
                self.returncode = int(ctypes.c_int32(code.value).value)
                self._release()
        return self.returncode

    def wait(self, timeout=None):
        end = None if timeout is None else time.monotonic() + timeout
        while self.poll() is None:
            if end is not None and time.monotonic() > end:
                raise subprocess.TimeoutExpired("appcontainer-process", timeout)
            time.sleep(0.02)
        return self.returncode

    def kill(self):
        if self.returncode is None and self._handle:
            k32.TerminateProcess(self._handle, 1)

    terminate = kill

    def _release(self):
        for h in (self._handle, self._hthread):
            if h:
                k32.CloseHandle(h)
        self._handle = self._hthread = None


def _sid_to_string(psid) -> str:
    out = wt.LPWSTR()
    if not adv.ConvertSidToStringSidW(psid, ctypes.byref(out)):
        raise OSError(f"ConvertSidToStringSidW failed: {ctypes.get_last_error()}")
    try:
        return out.value
    finally:
        k32.LocalFree(ctypes.cast(out, PVOID))


def _env_block(env: dict) -> ctypes.Array:
    text = "".join(f"{k}={v}\0" for k, v in sorted(env.items(), key=lambda kv: kv[0].upper())) + "\0"
    return (ctypes.c_wchar * len(text))(*text)        # NOT create_unicode_buffer: it stops at the first NUL


def quote_arg(a: str) -> str:
    return subprocess.list2cmdline([a])


# ---------------------------------------------------------------------------------------------- AppContainer
class AppContainer:
    """An AppContainer profile + the ledger of ACL grants made to its SID."""

    def __init__(self, name: str, ledger: Path):
        self.name = name
        self.ledger = Path(ledger)
        self._sid = PVOID()
        self._lock = threading.RLock()
        hr = userenv.CreateAppContainerProfile(name, "Basalt Harness sandbox", "Basalt Harness code sandbox",
                                               None, 0, ctypes.byref(self._sid))
        if (hr & 0xFFFFFFFF) == ERROR_ALREADY_EXISTS_HR:
            hr = userenv.DeriveAppContainerSidFromAppContainerName(name, ctypes.byref(self._sid))
        if hr != 0:
            raise OSError(f"AppContainer profile unavailable: HRESULT 0x{hr & 0xFFFFFFFF:08X}")
        self.sid = _sid_to_string(self._sid)
        self._net_sid = PVOID()
        if not adv.ConvertStringSidToSidW(INTERNET_CLIENT_SID, ctypes.byref(self._net_sid)):
            raise OSError("ConvertStringSidToSidW failed")

    # ---- ACL grants (recorded, revocable, container SID only)
    def _ledger_read(self) -> list:
        try:
            return json.loads(self.ledger.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []

    def _ledger_write(self, rows: list) -> None:
        self.ledger.parent.mkdir(parents=True, exist_ok=True)
        self.ledger.write_text(json.dumps(rows, indent=1), encoding="utf-8")

    def grant(self, path, rights: str, inherit: bool = True) -> None:
        """rights: 'R' (read), 'RX' (read+execute) or 'M' (modify).  Inheritable to children of a directory."""
        if rights not in ("R", "RX", "M"):
            raise ValueError("rights must be R, RX or M")
        p = str(Path(path).resolve())
        flags = "(OI)(CI)" if (inherit and os.path.isdir(p)) else ""
        r = subprocess.run(["icacls", p, "/grant", f"*{self.sid}:{flags}{rights}", "/Q"],
                           capture_output=True, text=True, timeout=600)
        if r.returncode != 0:
            raise OSError(f"icacls grant failed for {p}: {(r.stdout + r.stderr).strip()[-300:]}")
        with self._lock:
            rows = [x for x in self._ledger_read() if not (x["path"] == p and x["sid"] == self.sid)]
            rows.append({"path": p, "sid": self.sid, "rights": rights, "profile": self.name, "time": time.time()})
            self._ledger_write(rows)

    def revoke(self, path) -> bool:
        p = str(Path(path).resolve())
        r = subprocess.run(["icacls", p, "/remove", f"*{self.sid}", "/Q"], capture_output=True, text=True, timeout=600)
        with self._lock:
            self._ledger_write([x for x in self._ledger_read() if not (x["path"] == p and x["sid"] == self.sid)])
        return r.returncode == 0

    def grants(self) -> list:
        return [x for x in self._ledger_read() if x["sid"] == self.sid]

    def revoke_all(self) -> int:
        n = 0
        for row in list(self.grants()):
            if not os.path.exists(row["path"]) or self.revoke(row["path"]):
                n += 1
        return n

    def delete_profile(self) -> None:
        self.revoke_all()
        userenv.DeleteAppContainerProfile(self.name)

    def has_ace(self, path) -> bool:
        r = subprocess.run(["icacls", str(path)], capture_output=True, text=True, timeout=120)
        return self.sid in r.stdout

    # ---- process creation
    def spawn(self, application: str, cmdline: str, cwd, env: dict, job: WinJob | None = None,
              allow_network: bool = False) -> _WinProc:
        """CreateProcessW in the AppContainer (STARTUPINFOEX + SECURITY_CAPABILITIES), suspended; assign to
        `job`; resume.  Only the three std handles are inherited (PROC_THREAD_ATTRIBUTE_HANDLE_LIST)."""
        sa = SECURITY_ATTRIBUTES(ctypes.sizeof(SECURITY_ATTRIBUTES), None, True)
        handles = []

        def pipe():
            r, w = wt.HANDLE(), wt.HANDLE()
            if not k32.CreatePipe(ctypes.byref(r), ctypes.byref(w), ctypes.byref(sa), 0):
                raise OSError(f"CreatePipe failed: {ctypes.get_last_error()}")
            return r, w

        out_r, out_w = pipe()
        err_r, err_w = pipe()
        handles += [out_r, out_w, err_r, err_w]
        k32.SetHandleInformation(out_r, HANDLE_FLAG_INHERIT, 0)
        k32.SetHandleInformation(err_r, HANDLE_FLAG_INHERIT, 0)
        nul = k32.CreateFileW("NUL", 0x80000000, 3, ctypes.byref(sa), 3, 0x80, None)
        handles.append(nul)
        al_size = ctypes.c_size_t(0)
        k32.InitializeProcThreadAttributeList(None, 2, 0, ctypes.byref(al_size))
        al = ctypes.create_string_buffer(al_size.value)
        created = False
        try:
            if not k32.InitializeProcThreadAttributeList(al, 2, 0, ctypes.byref(al_size)):
                raise OSError(f"InitializeProcThreadAttributeList failed: {ctypes.get_last_error()}")
            created = True
            caps = (SID_AND_ATTRIBUTES * 1)()
            sc = SECURITY_CAPABILITIES(self._sid, None, 0, 0)
            if allow_network:
                caps[0].Sid, caps[0].Attributes = self._net_sid, 4          # SE_GROUP_ENABLED
                sc.Capabilities, sc.CapabilityCount = ctypes.cast(caps, PVOID), 1
            if not k32.UpdateProcThreadAttribute(al, 0, PROC_THREAD_ATTRIBUTE_SECURITY_CAPABILITIES,
                                                 ctypes.byref(sc), ctypes.sizeof(sc), None, None):
                raise OSError(f"UpdateProcThreadAttribute(SECURITY_CAPABILITIES) failed: {ctypes.get_last_error()}")
            inherit = (wt.HANDLE * 3)(nul, out_w, err_w)
            if not k32.UpdateProcThreadAttribute(al, 0, PROC_THREAD_ATTRIBUTE_HANDLE_LIST, inherit,
                                                 ctypes.sizeof(inherit), None, None):
                raise OSError(f"UpdateProcThreadAttribute(HANDLE_LIST) failed: {ctypes.get_last_error()}")
            si = STARTUPINFOEXW()
            si.StartupInfo.cb = ctypes.sizeof(si)
            si.StartupInfo.dwFlags = STARTF_USESTDHANDLES
            si.StartupInfo.hStdInput, si.StartupInfo.hStdOutput, si.StartupInfo.hStdError = nul, out_w, err_w
            si.lpAttributeList = ctypes.cast(al, PVOID)
            pi = PROCESS_INFORMATION()
            cmd = ctypes.create_unicode_buffer(cmdline, len(cmdline) + 1)
            # CreateProcess fails with ERROR_ENVVAR_NOT_FOUND (203) for an AppContainer unless LOCALAPPDATA is
            # present (the system rewrites it to the package's private location).
            env_buf = _env_block({"LOCALAPPDATA": str(cwd), **env})
            flags = (CREATE_SUSPENDED | EXTENDED_STARTUPINFO_PRESENT | CREATE_UNICODE_ENVIRONMENT | CREATE_NO_WINDOW
                     | CREATE_NEW_PROCESS_GROUP)
            if not k32.CreateProcessW(application, cmd, None, None, True, flags, ctypes.cast(env_buf, PVOID),
                                      str(cwd), ctypes.byref(si), ctypes.byref(pi)):
                raise OSError(f"CreateProcessW(AppContainer) failed: {ctypes.get_last_error()}")
            try:
                if job is not None:
                    job.assign(pi.hProcess)
                if k32.ResumeThread(pi.hThread) == 0xFFFFFFFF:
                    raise OSError("ResumeThread failed")
            except BaseException:
                k32.TerminateProcess(pi.hProcess, 1)
                k32.CloseHandle(pi.hProcess)
                k32.CloseHandle(pi.hThread)
                raise
        finally:
            if created:
                k32.DeleteProcThreadAttributeList(al)
            for h in (out_w, err_w, nul):            # the parent must not keep the child's ends open (EOF)
                k32.CloseHandle(h)
        o = os.fdopen(msvcrt.open_osfhandle(out_r.value, os.O_RDONLY), "rb")
        e = os.fdopen(msvcrt.open_osfhandle(err_r.value, os.O_RDONLY), "rb")
        return _WinProc(pi.hProcess, pi.hThread, pi.dwProcessId, o, e)


def container_name(data_dir) -> str:
    return "basalt.harness." + hashlib.sha256(str(Path(data_dir).resolve()).lower().encode()).hexdigest()[:20]


def system_dirs_readable_by_packages() -> tuple:
    """Directories that ALL APPLICATION PACKAGES can already read (no grant needed)."""
    roots = [os.environ.get("SystemRoot", r"C:\Windows"), os.environ.get("ProgramFiles", r"C:\Program Files"),
             os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")]
    return tuple(os.path.normcase(os.path.abspath(r)) for r in roots if r)


def under(path, roots) -> bool:
    p = os.path.normcase(os.path.abspath(str(path)))
    return any(p == r or p.startswith(r.rstrip("\\") + "\\") for r in roots)
