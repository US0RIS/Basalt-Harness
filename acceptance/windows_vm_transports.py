"""Operator-invoked benign transport smoke, not an isolation certification."""
from __future__ import annotations
import argparse
import json
import os
import tempfile
import uuid
from pathlib import Path

from harness.config import Config
from harness.sandbox import SandboxManager, ExecSpec


def main(argv=None):
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--config",required=True)
    ap.add_argument("--provider",choices=["windows_sandbox","hyperv"],required=True)
    ap.add_argument("--out",required=True)
    ap.add_argument("--execute",action="store_true",help="authorize creation of disposable VM/container sessions")
    args=ap.parse_args(argv)
    cfg=Config.load(args.config)
    settings=dict(cfg.sandbox)
    settings["provider"]=args.provider
    report={"provider":args.provider,"status":"blocked","isolation_certified":False,"checks":[]}
    if os.name!="nt" or not args.execute:
        report["reason"]="Windows and explicit --execute are required"
    else:
        # Use a fresh staging root, not the operator's existing workspace or data store.
        # Preserve it on failed cleanup so the operator can inspect it.
        root=Path(tempfile.mkdtemp(prefix="basalt-vm-smoke-"))
        ws=root/"workspace"; ws.mkdir()
        marker=uuid.uuid4().hex
        (ws/"fixture.txt").write_text(marker,encoding="utf-8")
        manager=SandboxManager(root/"private",settings)
        provider=manager.detect()
        report["probe"]=manager.describe()
        report["staging_root"]=str(root)
        if not provider.available()[0]:
            report["reason"]=provider.available()[1]
        else:
            code="import os,pathlib; print((pathlib.Path(os.environ['HARNESS_WORKSPACE'])/'fixture.txt').read_text())"
            for kind,source,expected in [("python",code,marker),("command","echo BASALT_VM_SMOKE","BASALT_VM_SMOKE")]:
                spec=ExecSpec(kind,source,root/("run-"+kind),ws,timeout_s=90,memory_mb=4096,max_output_bytes=65536)
                result=manager.run(spec,authorized_weak=True)
                report["checks"].append({"kind":kind,"status":result.status,"exit_code":result.exit_code,
                    "matched":result.status=="ok" and expected in result.stdout and not result.truncated,
                    "stderr":result.stderr[-1000:],"duration_s":result.duration_s})
            report["status"]="pass" if all(x["matched"] for x in report["checks"]) else "fail"
            report["reason"]="transport smoke only; no independent filesystem/network/process/disk isolation test"
    out=Path(args.out)
    out.parent.mkdir(parents=True,exist_ok=True)
    out.write_text(json.dumps(report,indent=2),encoding="utf-8")
    print(json.dumps(report,indent=2))
    return 0 if report["status"]=="pass" else 1

if __name__=="__main__":
    raise SystemExit(main())
