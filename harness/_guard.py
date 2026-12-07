"""Best-effort in-process guard for Python code when no kernel/container isolation exists.

Usage: python -I _guard.py CONFIG.json SCRIPT.py
Installs a PEP 578 audit hook that refuses: network access, subprocess/exec/fork, ctypes/FFI,
and file writes/deletes outside the allowed write roots (and reads outside read roots).

THIS IS NOT A SECURITY BOUNDARY. Audit hooks run inside the same process as the untrusted
code; determined code can find bypasses. The harness labels this level 'guarded' and never
reports it as sandboxed. It stops accidents and casual misuse, not adversaries.
"""
import json
import os
import runpy
import sys

cfg = json.load(open(sys.argv[1]))
script = sys.argv[2]
READ = [os.path.realpath(p) for p in cfg.get("read", [])]
WRITE = [os.path.realpath(p) for p in cfg.get("write", [])]
BLOCK_EVENTS = {
    "socket.connect", "socket.bind", "socket.sendto", "socket.sendmsg", "socket.getaddrinfo", "socket.gethostbyname",
    "subprocess.Popen", "os.system", "os.exec", "os.posix_spawn", "os.spawn", "os.fork", "os.forkpty", "os.startfile",
    "ctypes.dlopen", "ctypes.dlsym", "ctypes.cdata", "ctypes.call_function", "winreg.OpenKey", "winreg.CreateKey",
    "_winapi.CreateProcess", "os.kill", "os.killpg", "signal.pthread_kill",
}
BLOCK_IMPORTS = {"ctypes", "_ctypes", "cffi", "_posixsubprocess", "_winapi", "winreg", "_socket", "socket", "ssl",
                 "_ssl", "mmap", "multiprocessing"}
if cfg.get("allow_network"):
    BLOCK_EVENTS -= {e for e in BLOCK_EVENTS if e.startswith("socket.")}
    BLOCK_IMPORTS -= {"_socket", "socket", "ssl", "_ssl"}
PATH_WRITE_EVENTS = {"os.remove", "os.rename", "os.rmdir", "os.mkdir", "os.chmod", "os.chown", "os.truncate",
                     "os.symlink", "os.link", "shutil.rmtree", "shutil.move", "os.utime"}


def _within(path, roots):
    try:
        p = os.path.realpath(os.fsdecode(path))
    except Exception:
        return False
    return any(p == r or p.startswith(r.rstrip(os.sep) + os.sep) for r in roots)


def _hook(event, args):
    if event in BLOCK_EVENTS:
        raise PermissionError(f"[guard] blocked: {event}")
    if event == "import" and args and str(args[0]).split(".")[0] in BLOCK_IMPORTS:
        raise PermissionError(f"[guard] blocked import: {args[0]}")
    if event == "open" and args:
        path, mode, flags = args[0], args[1], args[2] if len(args) > 2 else 0
        if isinstance(path, int) or path is None:
            return
        writing = (mode and any(c in str(mode) for c in "wax+")) or (flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT))
        if writing and not _within(path, WRITE):
            raise PermissionError(f"[guard] write outside sandbox blocked: {path}")
        if not writing and not _within(path, READ + WRITE):
            raise PermissionError(f"[guard] read outside allowed roots blocked: {path}")
    if event in PATH_WRITE_EVENTS and args:
        for a in args[:2]:
            if isinstance(a, (str, bytes, os.PathLike)) and not _within(a, WRITE):
                raise PermissionError(f"[guard] {event} outside sandbox blocked: {a}")
    if event in ("os.listdir", "os.scandir") and args and args[0] is not None:
        if isinstance(args[0], (str, bytes, os.PathLike)) and not _within(args[0], READ + WRITE):
            raise PermissionError(f"[guard] listing outside allowed roots blocked: {args[0]}")


sys.argv = [script]
sys.addaudithook(_hook)
# An audit import event is not emitted for modules already in sys.modules (e.g. site startup).
# This wrapper improves accidental-misuse protection; it is NOT a security boundary.
import builtins
_original_import = builtins.__import__
def _guarded_import(name, *args, **kwargs):
    if name.split(".")[0] in BLOCK_IMPORTS:
        raise PermissionError(f"[guard] blocked import: {name}")
    return _original_import(name, *args, **kwargs)
builtins.__import__ = _guarded_import
runpy.run_path(script, run_name="__main__")
