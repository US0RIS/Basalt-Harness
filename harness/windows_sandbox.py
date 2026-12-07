"""Opt-in Windows Sandbox transport (Windows 11 24H2+ CLI).

No automatic selection or strong-isolation claim. A fresh sandbox receives
copies of inputs and a narrow writable result directory. Guest output is
untrusted. Workspace changes never propagate to the host.
"""
from __future__ import annotations

import json
import os
import shutil
import stat
import threading
import time
import uuid
from pathlib import Path
from xml.etree import ElementTree as ET

from .secure_fs import read_bytes

GUEST_INPUT = r"C:\BasaltInput"
GUEST_OUTPUT = r"C:\BasaltOutput"
GUEST_COMMAND = r"C:\BasaltInput\runtime\python.exe C:\BasaltInput\runner.py"


def sandbox_xml(inputs: Path, outputs: Path, memory_mb: int) -> str:
    if not 2048 <= memory_mb <= 65536:
        raise ValueError("Windows Sandbox VM memory must be 2048..65536 MB")
    root = ET.Element("Configuration")
    for key in ("Networking", "vGPU", "AudioInput", "VideoInput", "PrinterRedirection", "ClipboardRedirection"):
        ET.SubElement(root, key).text = "Disable"
    ET.SubElement(root, "ProtectedClient").text = "Enable"
    ET.SubElement(root, "MemoryInMB").text = str(memory_mb)
    maps = ET.SubElement(root, "MappedFolders")
    for host, guest, ro in ((inputs, GUEST_INPUT, True), (outputs, GUEST_OUTPUT, False)):
        node = ET.SubElement(maps, "MappedFolder")
        ET.SubElement(node, "HostFolder").text = str(host.absolute())
        ET.SubElement(node, "SandboxFolder").text = guest
        ET.SubElement(node, "ReadOnly").text = str(ro).lower()
    return ET.tostring(root, encoding="unicode")


def stage_files(source: Path, target: Path, *, excluded=(), max_bytes=512_000_000, max_files=20000):
    """Bounded snapshot of regular files. No symlinks, junctions, or hardlinks."""
    source = source.resolve(strict=True)
    excludes = tuple(Path(p).resolve() for p in excluded)
    if any(source == p or p in source.parents for p in excludes):
        raise ValueError("input overlaps excluded private directory")
    target.mkdir(parents=True, exist_ok=True)
    remaining, count = max_bytes, 0
    def visit(path, dest):
        nonlocal remaining, count
        if path in excludes:
            return
        st = path.lstat()
        if path.is_symlink() or getattr(st, "st_file_attributes", 0) & 0x400:
            raise ValueError("linked input is not supported by the VM snapshot provider")
        if stat.S_ISDIR(st.st_mode):
            dest.mkdir(exist_ok=True)
            for child in path.iterdir():
                visit(child, dest / child.name)
        elif stat.S_ISREG(st.st_mode):
            count += 1
            if count > max_files or st.st_size > remaining:
                raise ValueError("VM input snapshot exceeds configured budget")
            data = read_bytes(source, path, remaining)
            dest.write_bytes(data)
            remaining -= len(data)
        else:
            raise ValueError("special input files are not supported")
    visit(source, target)


# Fixed guest script. Model source/command is data in request.json; never
# interpolated into the host CLI, XML or trusted runner.
GUEST_RUNNER = r'''
import json, os, subprocess, sys, tempfile, threading
from pathlib import Path
root = Path(r"C:\BasaltInput")
output = Path(r"C:\BasaltOutput")
req = json.loads((root / "request.json").read_text(encoding="utf-8"))
scratch = Path(tempfile.mkdtemp(prefix="basalt-"))
workspace = root / "workspace"
cwd = workspace / req["cwd"] if req["cwd"] is not None else scratch
system = os.environ.get("SystemRoot", r"C:\Windows")
env = {"SystemRoot":system, "WINDIR":system, "COMSPEC":system+r"\System32\cmd.exe",
       "PATH":system+r"\System32;"+str(root/"runtime"), "TEMP":str(scratch), "TMP":str(scratch),
       "HOME":str(scratch), "USERPROFILE":str(scratch), "HARNESS_WORKSPACE":str(workspace),
       "PYTHONIOENCODING":"utf-8", "PYTHONDONTWRITEBYTECODE":"1"}
env.update(req["env"])
if req["kind"] == "python":
    code = scratch / "main.py"
    code.write_text(req["code"],encoding="utf-8")
    argv = [sys.executable,"-I","-B",str(code)]
else:
    argv = [system+r"\System32\cmd.exe","/d","/s","/c",req["code"]]
p = subprocess.Popen(argv, cwd=str(cwd),env=env,stdin=subprocess.DEVNULL,
                     stdout=subprocess.PIPE,stderr=subprocess.PIPE)
buffers = [bytearray(),bytearray()]
truncated = [False,False]
def drain(i, stream, cap):
    while True:
        chunk = stream.read(65536)
        if not chunk:
            break
        left = max(0,cap-len(buffers[i]))
        buffers[i].extend(chunk[:left])
        truncated[i] |= len(chunk)>left
threads = [threading.Thread(target=drain,args=(0,p.stdout,req["cap"]),daemon=True),
           threading.Thread(target=drain,args=(1,p.stderr,max(1,req["cap"]//4)),daemon=True)]
for t in threads:t.start()
code=p.wait()
for t in threads:t.join(2)
(output/"stdout").write_bytes(buffers[0])
(output/"stderr").write_bytes(buffers[1])
(output/"result.tmp").write_text(json.dumps({"exit_code":code,"truncated":any(truncated) or any(t.is_alive() for t in threads)}),encoding="utf-8")
os.replace(output/"result.tmp",output/"result.json")
'''


def run_vm(provider, spec, cancel=None):
    # Import lazily to keep the platform-specific transport independent of
    # provider discovery and to avoid circular module initialization.
    from .sandbox import ExecResult, run_capped
    started = time.monotonic()
    def result(status, stderr="", stdout="", code=None, truncated=False):
        return ExecResult(status, code, stdout, stderr, time.monotonic()-started,
                          provider.iso.to_dict(), truncated)
    ok, why = provider.available()
    if not ok:
        return result("sandbox_error", why)
    if spec.kind not in ("python","command") or spec.workspace_writable or spec.allow_network or spec.extra_read or spec.extra_write:
        return result("sandbox_error","Windows Sandbox supports offline read-only workspace snapshots; writable workspaces and extra mounts are unsupported")
    if not 2048 <= spec.memory_mb <= 65536 or not 1 <= spec.max_output_bytes <= 8_000_000:
        return result("sandbox_error","VM memory or output budget is outside supported limits")
    if cancel is not None and cancel.is_set():
        return result("cancelled")
    vmid = str(uuid.uuid4())
    private = provider.data_dir.resolve()
    root = private / "windows-sandbox" / vmid
    inputs, outputs = root/"input", root/"output"
    attempted, stopped = False, False
    def cli(args, timeout, cancel_event=None):
        return run_capped([provider.executable, *args],cwd=root,env=os.environ.copy(),
                          timeout=timeout,cancel=cancel_event,max_output=65536)
    try:
        inputs.mkdir(parents=True,exist_ok=False)
        outputs.mkdir()
        ws=Path(spec.workspace).resolve(strict=True)
        runtime=Path(provider.settings["windows_sandbox_python_dir"]).resolve(strict=True)
        # Never stage the harness database, API keys, or any parent containing
        # the newly created VM staging directory.
        if runtime == private or runtime in private.parents or private in runtime.parents:
            raise ValueError("guest Python must be a separate trusted runtime directory")
        stage_files(runtime,inputs/"runtime")
        stage_files(ws,inputs/"workspace",excluded=(private,),max_bytes=256_000_000)
        cwd=None
        if spec.workspace_cwd is not None:
            cwd=str(spec.cwd().relative_to(ws))
        (inputs/"runner.py").write_text(GUEST_RUNNER,encoding="utf-8")
        (inputs/"request.json").write_text(json.dumps({"kind":spec.kind,"code":spec.code,"env":spec.env,"cwd":cwd,
                                                      "cap":spec.max_output_bytes}),encoding="utf-8")
        xml=sandbox_xml(inputs,outputs,spec.memory_mb)
        # The UUID belongs only to this request. Never stop all sessions or
        # fall back to host execution if an operation fails.
        attempted=True
        code,out,err,status,*_=cli(["start","--id",vmid,"--config",xml],120,cancel)
        if status!="ok" or code!=0:
            return result("cancelled" if status=="cancelled" else "sandbox_error","VM start failed: "+err[:1000])
        code,out,err,status,*_=cli(["exec","--id",vmid,"-c",GUEST_COMMAND,"-r","System"],spec.timeout_s,cancel)
        if status!="ok" or code!=0:
            return result(status if status in ("timeout","cancelled") else "sandbox_error","VM execution failed: "+err[:1000])
        code,out,err,status,*_=cli(["stop","--id",vmid],45)
        stopped=status=="ok" and code==0
        if not stopped:
            return result("sandbox_error","VM stop could not be confirmed; staging preserved at "+str(root))
        meta=json.loads(read_bytes(outputs,"result.json",4096))
        exit_code=meta.get("exit_code")
        if type(exit_code) is not int or type(meta.get("truncated")) is not bool:
            return result("sandbox_error","invalid guest result")
        stdout=read_bytes(outputs,"stdout",spec.max_output_bytes).decode("utf-8","replace")
        stderr=read_bytes(outputs,"stderr",max(1,spec.max_output_bytes//4)).decode("utf-8","replace")
        return result("ok" if exit_code==0 else "error",stderr,stdout,exit_code,meta["truncated"])
    except (OSError,ValueError,RuntimeError) as exc:
        return result("sandbox_error",str(exc))
    finally:
        if attempted and not stopped:
            try:
                code,_,_,status,*_=cli(["stop","--id",vmid],45)
                stopped=status=="ok" and code==0
            except Exception:
                pass
        if not attempted or stopped:
            shutil.rmtree(root,ignore_errors=True)
