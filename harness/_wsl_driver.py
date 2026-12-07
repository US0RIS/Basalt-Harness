"""Trusted WSL-side driver for the 'wsl' execution provider.  Linux only; stdlib only.

Landlock cannot confine files that live on the Windows drives (/mnt/<drive> is a 9p/drvfs mount: rules attached
there never match), so nothing from the Windows side is ever granted to the sandboxed process.  Instead this
driver (which is trusted, and runs OUTSIDE the sandbox):

  1. stages a private copy of the workspace (symlinks preserved, never followed) and the run directory into a
     WSL-native 0700 directory under /tmp,
  2. runs the target through the Landlock launcher inside user+net+pid namespaces, with filesystem rules that name
     ONLY the staged copies,
  3. copies regular files (never links/devices, bounded count and size) from the staged scratch dir back into the
     Windows run directory, and removes the stage.

Usage: python3 -I _wsl_driver.py CONFIG.json
"""
import json
import os
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time

MAX_FILES, MAX_BYTES = 2000, 128 * 2**20
MAX_STAGE = 512 * 2**20
_staged = [0]


def copy_tree_in(src, dst):
    """Copy src (a directory or file) to dst without ever following a symlink."""
    st = os.lstat(src)
    if stat.S_ISLNK(st.st_mode):
        os.symlink(os.readlink(src), dst)           # preserved as a link; useless/denied inside the sandbox
    elif stat.S_ISDIR(st.st_mode):
        os.makedirs(dst, exist_ok=True)
        for name in os.listdir(src):
            copy_tree_in(os.path.join(src, name), os.path.join(dst, name))
    elif stat.S_ISREG(st.st_mode):
        _staged[0] += st.st_size
        if _staged[0] > MAX_STAGE:
            raise SystemExit("[sandbox] workspace too large to stage into WSL (limit 512 MB)")
        shutil.copyfile(src, dst, follow_symlinks=False)
        os.chmod(dst, 0o644 if not st.st_mode & 0o100 else 0o755)


def copy_out(work, dst_root):
    n = total = 0
    for base, dirs, files in os.walk(work, followlinks=False):
        dirs[:] = [d for d in dirs if not os.path.islink(os.path.join(base, d))]
        for name in files:
            p = os.path.join(base, name)
            rel = os.path.relpath(p, work)
            if rel == "main.py":
                continue
            st = os.lstat(p)
            if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or n >= MAX_FILES or total + st.st_size > MAX_BYTES:
                continue
            dst = os.path.realpath(os.path.join(dst_root, rel))
            if os.path.commonpath([os.path.realpath(dst_root), dst]) != os.path.realpath(dst_root):
                continue
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            shutil.copyfile(p, dst, follow_symlinks=False)
            n += 1
            total += st.st_size


def main():
    cfg = json.load(open(sys.argv[1]))
    now = time.time()
    for old in os.listdir("/tmp"):                      # reap stages leaked by killed runs
        p = os.path.join("/tmp", old)
        if old.startswith("basalt-wsl-") and now - os.lstat(p).st_mtime > 6 * 3600:
            shutil.rmtree(p, ignore_errors=True)
    stage = tempfile.mkdtemp(prefix="basalt-wsl-", dir="/tmp")
    ws, work = os.path.join(stage, "ws"), os.path.join(stage, "work")
    os.makedirs(ws)
    os.makedirs(work)
    child = None
    code = 125

    def stop(*_):
        if child is not None and child.poll() is None:
            try:
                os.killpg(child.pid, signal.SIGKILL)
            except OSError:
                pass
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGHUP, stop)
    try:
        for root in cfg["ws_roots"]:
            copy_tree_in(root, os.path.join(ws, os.path.relpath(root, cfg["ws_base"])))
        for name in os.listdir(cfg["run_src"]):
            copy_tree_in(os.path.join(cfg["run_src"], name), os.path.join(work, name))
        sub = lambda v: v.replace("@WS@", ws).replace("@WORK@", work) if isinstance(v, str) else v
        env = {k: sub(v) for k, v in cfg["env"].items()}
        cwd = os.path.join(ws, cfg["cwd_rel"]) if cfg.get("cwd_rel") is not None else work
        if not os.path.isdir(cwd):
            cwd = work
        lcfg = {"read": cfg["read"] + [ws], "write": [work, "/dev/null"], "cwd": cwd,
                "argv": [sub(a) for a in cfg["argv"]], "env": env, "allow_tcp": cfg["allow_tcp"], "limits": cfg["limits"]}
        cp = os.path.join(stage, "launcher.json")
        with open(cp, "w") as f:
            json.dump(lcfg, f)
        os.chmod(stage, 0o711)
        argv = ["unshare"] + cfg["ns"] + [sys.executable, "-I", "-W", "ignore", cfg["launcher"], cp]
        child = subprocess.Popen(argv, cwd="/", start_new_session=True)
        code = child.wait()
    finally:
        stop()
        try:
            copy_out(work, cfg["run_dst"])
        finally:
            shutil.rmtree(stage, ignore_errors=True)
    sys.exit(code if code >= 0 else 128 - code)


if __name__ == "__main__":
    main()
