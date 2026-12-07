"""Child-side launcher for the Linux 'landlock' execution provider.

Usage: python -I _landlock_launcher.py CONFIG.json
Applies (in order): resource limits, no_new_privs, Landlock filesystem/network/scope
rules, then execv()s the target. Runs inside `unshare --user --map-root-user --net`
when available, so the network namespace has no interfaces at all.

Self-contained (stdlib only) because it executes before any sandbox exists.
If Landlock cannot be applied, it exits with code 97 rather than running unsandboxed.
"""
import ctypes
import json
import os
import resource
import sys

SYS_CREATE, SYS_ADD_RULE, SYS_RESTRICT = 444, 445, 446  # identical on all Linux architectures
PR_SET_NO_NEW_PRIVS = 38
RULE_PATH_BENEATH = 1

EXECUTE, WRITE_FILE, READ_FILE, READ_DIR = 1 << 0, 1 << 1, 1 << 2, 1 << 3
REMOVE_DIR, REMOVE_FILE, MAKE_CHAR, MAKE_DIR, MAKE_REG = 1 << 4, 1 << 5, 1 << 6, 1 << 7, 1 << 8
MAKE_SOCK, MAKE_FIFO, MAKE_BLOCK, MAKE_SYM = 1 << 9, 1 << 10, 1 << 11, 1 << 12
REFER, TRUNCATE, IOCTL_DEV = 1 << 13, 1 << 14, 1 << 15
FILE_ONLY = EXECUTE | WRITE_FILE | READ_FILE | TRUNCATE | IOCTL_DEV
NET_BIND_TCP, NET_CONNECT_TCP = 1 << 0, 1 << 1
SCOPE_ABSTRACT_UNIX, SCOPE_SIGNAL = 1 << 0, 1 << 1


class PathBeneath(ctypes.Structure):
    _pack_ = 1
    _layout_ = "ms"       # explicit, silences the Python 3.14 deprecation; packed layout is what the kernel expects
    _fields_ = [("allowed_access", ctypes.c_uint64), ("parent_fd", ctypes.c_int32)]


def die(msg, code=97):
    sys.stderr.write(f"[sandbox] {msg}\n")
    sys.stderr.flush()
    os._exit(code)


def main():
    cfg = json.load(open(sys.argv[1]))
    libc = ctypes.CDLL(None, use_errno=True)
    libc.syscall.restype = ctypes.c_long

    lim = cfg.get("limits", {})
    for name, key in (("RLIMIT_CPU", "cpu_s"), ("RLIMIT_AS", "memory_bytes"), ("RLIMIT_FSIZE", "file_bytes"),
                      ("RLIMIT_NPROC", "processes"), ("RLIMIT_NOFILE", "open_files")):
        v = lim.get(key)
        if v:
            try:
                resource.setrlimit(getattr(resource, name), (int(v), int(v)))
            except (ValueError, OSError) as e:
                if cfg.get("require_limits"):
                    die(f"could not set {name}: {e}")
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))

    if libc.prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0:
        die("prctl(NO_NEW_PRIVS) failed")

    abi = libc.syscall(SYS_CREATE, None, ctypes.c_size_t(0), ctypes.c_uint32(1))
    if abi < 1:
        die("Landlock unavailable on this kernel")
    fs = (1 << 13) - 1
    if abi >= 2:
        fs |= REFER
    if abi >= 3:
        fs |= TRUNCATE
    if abi >= 5:
        fs |= IOCTL_DEV
    fields = [fs]
    if abi >= 4:
        fields.append(0 if cfg.get("allow_tcp") else (NET_BIND_TCP | NET_CONNECT_TCP))
    if abi >= 6:
        fields.append(SCOPE_ABSTRACT_UNIX | SCOPE_SIGNAL)
    attr = (ctypes.c_uint64 * len(fields))(*fields)
    rfd = libc.syscall(SYS_CREATE, ctypes.byref(attr), ctypes.c_size_t(ctypes.sizeof(attr)), ctypes.c_uint32(0))
    if rfd < 0:
        die(f"landlock_create_ruleset failed errno={ctypes.get_errno()}")

    read_rights = EXECUTE | READ_FILE | READ_DIR
    write_rights = fs

    def allow(path, rights):
        try:
            fd = os.open(path, os.O_PATH | os.O_CLOEXEC)
        except OSError:
            return  # nonexistent paths are simply not granted
        try:
            if not os.path.isdir(path):
                rights &= FILE_ONLY
            pb = PathBeneath(rights & fs, fd)
            if libc.syscall(SYS_ADD_RULE, rfd, RULE_PATH_BENEATH, ctypes.byref(pb), 0) != 0:
                die(f"landlock_add_rule({path}) failed errno={ctypes.get_errno()}")
        finally:
            os.close(fd)

    for p in cfg.get("read", []):
        allow(p, read_rights)
    for p in cfg.get("write", []):
        allow(p, write_rights)
    if libc.syscall(SYS_RESTRICT, rfd, 0) != 0:
        die(f"landlock_restrict_self failed errno={ctypes.get_errno()}")
    os.close(rfd)

    os.chdir(cfg["cwd"])
    argv = cfg["argv"]
    try:
        os.execve(argv[0], argv, cfg.get("env", {}))
    except OSError as e:
        die(f"exec failed: {e}", 127)


if __name__ == "__main__":
    main()
