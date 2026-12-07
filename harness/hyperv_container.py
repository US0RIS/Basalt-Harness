"""Explicit Hyper-V-isolated Windows container transport.

Uses the local Windows Docker engine only, with a preinstalled trusted image.
No automatic strong claim, image pull, service restart, VM management, or
workspace writeback. Checks container configuration before running code.
"""
from __future__ import annotations
import json
import os
import re
import shutil
import time
import uuid
from pathlib import Path, PureWindowsPath

from .windows_sandbox import stage_files

LOCAL_ENGINE = "npipe:////./pipe/docker_engine"
GUEST_INPUT = r"C:\BasaltInput"


def local_cli(executable):
    return [executable, "--host", LOCAL_ENGINE]


def local_env():
    return {k:v for k,v in os.environ.items() if k.upper() not in
            {"DOCKER_HOST","DOCKER_CONTEXT","DOCKER_TLS_VERIFY","DOCKER_CERT_PATH"}}


def create_args(name, image_id, staging, spec, cwd):
    if not re.fullmatch(r"sha256:[0-9a-f]{64}",image_id):
        raise ValueError("trusted local image ID required")
    if not 256 <= spec.memory_mb <= 65536:
        raise ValueError("unsupported memory budget")
    if "," in str(staging):
        raise ValueError("comma in staging path is unsupported by Docker mount syntax")
    workdir = r"C:\Windows\Temp" if cwd is None else str(PureWindowsPath(GUEST_INPUT)/"workspace"/cwd)
    args = ["create","--name",name,"--pull=never","--isolation=hyperv","--network=none",
            "--memory",f"{spec.memory_mb}m","--user","ContainerUser",
            "--mount",f"type=bind,src={staging},dst={GUEST_INPUT},readonly",
            "--workdir",workdir,"--env",r"HARNESS_WORKSPACE=C:\BasaltInput\workspace",
            "--env","PYTHONIOENCODING=utf-8","--env","PYTHONDONTWRITEBYTECODE=1"]
    for key,value in spec.env.items():
        if not isinstance(key,str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*",key) or key.upper() in {
                "PATH","HARNESS_WORKSPACE","SYSTEMROOT","WINDIR","COMSPEC","PYTHONPATH","PYTHONHOME"}:
            raise ValueError("unsupported guest environment override")
        if not isinstance(value,str) or "\0" in value:
            raise ValueError("invalid guest environment value")
        args += ["--env",key+"="+value]
    if spec.kind == "python":
        args += ["--entrypoint","python.exe",image_id,"-I","-B",GUEST_INPUT+r"\main.py"]
    else:
        args += ["--entrypoint","cmd.exe",image_id,"/d","/s","/c",spec.code]
    return args


def validate_container(info, name, image_id, staging):
    """Verify effective configuration while the container is still stopped."""
    host=info.get("HostConfig") or {}
    if (info.get("Name","").lstrip("/") != name or info.get("Image") != image_id
            or host.get("Isolation","").lower()!="hyperv" or host.get("NetworkMode")!="none"
            or host.get("Privileged") or info.get("State",{}).get("Running") is not False
            or info.get("Config",{}).get("User","").lower()!="containeruser"):
        raise ValueError("container configuration differs from requested isolation")
    mounts=info.get("Mounts") or []
    if len(mounts)!=1:
        raise ValueError("unexpected image volume or host mount")
    m=mounts[0]
    norm=lambda p:str(PureWindowsPath(p)).casefold()
    if (m.get("Type")!="bind" or m.get("RW") is not False
            or norm(m.get("Source",""))!=norm(staging)
            or norm(m.get("Destination",""))!=norm(GUEST_INPUT)):
        raise ValueError("staged read-only bind mount not confirmed")


def run_container(provider, spec, cancel=None):
    from .sandbox import ExecResult, run_capped
    started=time.monotonic()
    def result(status, stderr="", stdout="", code=None, truncated=False):
        return ExecResult(status,code,stdout,stderr,time.monotonic()-started,provider.iso.to_dict(),truncated)
    ok,why=provider.available()
    if not ok:
        return result("sandbox_error",why)
    if spec.kind not in ("python","command") or spec.workspace_writable or spec.allow_network or spec.extra_read or spec.extra_write:
        return result("sandbox_error","Hyper-V transport supports offline read-only workspace snapshots only")
    if cancel is not None and cancel.is_set():
        return result("cancelled")
    name="basalt-hyperv-"+uuid.uuid4().hex
    private=provider.data_dir.resolve()
    root=private/"hyperv-containers"/name
    attempted=False
    cleaned=False
    def cli(args,timeout=30,cancel_event=None,cap=65536):
        return run_capped(local_cli(provider.executable)+args,cwd=root,env=local_env(),
                          timeout=timeout,cancel=cancel_event,max_output=cap)
    try:
        root.mkdir(parents=True,exist_ok=False)
        ws=Path(spec.workspace).resolve(strict=True)
        stage_files(ws,root/"workspace",excluded=(private,),max_bytes=256_000_000)
        if spec.kind=="python":
            (root/"main.py").write_text(spec.code,encoding="utf-8")
        cwd=None if spec.workspace_cwd is None else str(spec.cwd().relative_to(ws))
        code,out,err,status,*_=cli(["image","inspect",provider.settings["hyperv_image"]])
        if status!="ok" or code!=0:
            return result("sandbox_error","trusted local Windows image not available")
        image=json.loads(out)[0]
        if image.get("Os")!="windows":
            return result("sandbox_error","selected image is not Windows")
        image_id=image.get("Id","")
        args=create_args(name,image_id,root,spec,cwd)
        attempted=True
        code,out,err,status,*_=cli(args,60,cancel)
        if status!="ok" or code!=0:
            return result("cancelled" if status=="cancelled" else "sandbox_error","container creation failed: "+err[:1000])
        code,out,err,status,*_=cli(["container","inspect",name])
        if status!="ok" or code!=0:
            return result("sandbox_error","cannot confirm container configuration")
        validate_container(json.loads(out)[0],name,image_id,root)
        code,out,err,status,_,truncated=cli(["start","-a",name],spec.timeout_s,cancel,spec.max_output_bytes)
        if status!="ok":
            return result(status,err,out,None,truncated)
        rc,raw,_,state_status,*_=cli(["container","inspect",name])
        if state_status!="ok" or rc!=0:
            return result("sandbox_error","cannot confirm container exit",out,None,truncated)
        state=json.loads(raw)[0].get("State") or {}
        exit_code=state.get("ExitCode")
        if state.get("Running") is not False or type(exit_code) is not int or code!=exit_code:
            return result("sandbox_error","container exit does not match observed process status",out,None,truncated)
        final=result("ok" if exit_code==0 else "error",err,out,exit_code,truncated)
        rc,_,_,cleanup_status,*_=cli(["rm","-f",name],45)
        cleaned=cleanup_status=="ok" and rc==0
        return final if cleaned else result("sandbox_error","container cleanup unconfirmed; staging preserved")
    except (OSError,ValueError,RuntimeError,IndexError,KeyError,TypeError) as exc:
        return result("sandbox_error",str(exc))
    finally:
        if attempted and not cleaned:
            try:
                rc,_,_,status,*_=cli(["rm","-f",name],45)
                cleaned=status=="ok" and rc==0
            except Exception:
                pass
        if not attempted or cleaned:
            shutil.rmtree(root,ignore_errors=True)
