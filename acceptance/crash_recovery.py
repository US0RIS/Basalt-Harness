"""Acceptance D (SPEC 17): crash recovery.

Starts a REAL job in a child process, hard-kills the process mid-run (TerminateProcess / SIGKILL, no cleanup handlers run),
starts a new process on the same state directory and verifies that the job resumed from its checkpoint:

  * the original objective is intact and the SAME task continued (no new task was started),
  * every tool call completed before the kill is still recorded unchanged and was NOT executed again,
  * the workspace files written before the kill are byte-identical (same sha) and were not rewritten,
  * the job reached `succeeded` and the remaining work was completed.

Backends
  default  scripted fake model (deterministic, CI-safe, no network):  python -m acceptance.crash_recovery
  --live   the configured real backend (the principal runs this):     python -m acceptance.crash_recovery --live --config harness.json
           With a live model the kill happens as soon as the first tool call has completed; if the model finishes before
           the kill can land the run is reported `inconclusive` (exit 3), never as a pass.

Exit code: 0 pass, 1 fail, 3 inconclusive. A JSON report is written to <out>/crash-recovery.json.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

OBJECTIVE = ("Create three files in the workspace using the fs_write tool, one tool call per file: alpha.txt containing "
             "'alpha-1', beta.txt containing 'beta-1', gamma.txt containing 'gamma-1'. Then reply with the single word DONE.")
FAKE_FILES = {"alpha.txt": "alpha-1", "beta.txt": "beta-1", "gamma.txt": "gamma-1"}


# --------------------------------------------------------------------------- child process
def _make_config(root: Path, live_cfg: str | None):
    from harness.config import Config
    if live_cfg:
        cfg = Config.load(live_cfg)
    else:
        cfg = Config(num_ctx=65536, reserve_output=4096, reviewer=False)
    cfg.workspace, cfg.data_dir = str(root / "ws"), str(root / "data")
    cfg.policy.update(write="allow", overwrite="allow", exec_unsandboxed="deny", shell="deny", external="deny")
    cfg.jobs = {"workers": 1, "lease_s": 300, "poll_s": 0.2}
    cfg.durability = {"backend_wait": {"initial_s": 1.0, "max_s": 10.0}}
    return cfg


def _fake_adapter(cfg, phase: str, root: Path):
    from tests.fakes import ScriptedAdapter

    def write(name):
        return {"tool_calls": [("fs_write", {"path": name, "content": FAKE_FILES[name]})]}

    def die_here(messages, kw):
        (root / "READY").write_text(str(os.getpid()))
        time.sleep(3600)                      # the parent kills this process while it is "thinking"
        return "unreachable"
    if phase == "first":
        solve = [write("alpha.txt"), write("beta.txt"), die_here]
    else:
        # After the restart the model, having lost nothing but its own memory, re-issues the completed call; it must be
        # deduplicated, then continues with the remaining work.
        solve = [write("beta.txt"), write("gamma.txt"), "DONE"]
    return ScriptedAdapter(cfg, solve=solve)


def child(args) -> int:
    from harness.jobs import JobRunner
    from harness.orchestrator import Harness
    from harness.permissions import deny_all
    root = Path(args.root)
    cfg = _make_config(root, args.config if args.live else None)
    adapter = None if args.live else _fake_adapter(cfg, "first" if args.child == "run" else "second", root)
    h = Harness(cfg, adapter=adapter, approver=deny_all)
    jr = JobRunner(h)
    h.jobs = jr
    if args.child == "run":
        jid = jr.submit(OBJECTIVE, mode="tools", profile="high", max_attempts=3)
        (root / "JOB").write_text(jid)
    else:
        jid = (root / "JOB").read_text()
    jr.start(1)                                # start() runs recovery: orphaned jobs are requeued and resume from checkpoints
    deadline = time.time() + args.timeout
    while time.time() < deadline:
        j = jr.job(jid)
        if j["status"] in ("succeeded", "failed", "cancelled"):
            break
        time.sleep(0.3)
    j = jr.job(jid)
    (root / f"child-{args.child}.json").write_text(json.dumps({"status": j["status"], "result": j["result"], "error": j["error"]}))
    jr.stop()
    h.close()
    return 0 if j["status"] == "succeeded" else 1


# --------------------------------------------------------------------------- parent
def _db(root: Path):
    c = sqlite3.connect((root / "data" / "harness.db").as_uri() + "?mode=ro", uri=True, timeout=10)
    c.row_factory = sqlite3.Row
    return c


def _sha(p: Path) -> str | None:
    return hashlib.sha256(p.read_bytes()).hexdigest() if p.exists() else None


def _spawn(root: Path, which: str, args) -> subprocess.Popen:
    cmd = [sys.executable, "-m", "acceptance.crash_recovery", "--child", which, "--root", str(root), "--timeout", str(args.timeout)]
    if args.live:
        cmd += ["--live", "--config", str(Path(args.config).resolve())]
    env = dict(os.environ, PYTHONPATH=str(ROOT), PYTHONUNBUFFERED="1")
    return subprocess.Popen(cmd, cwd=str(ROOT), env=env, stdout=open(root / f"{which}.log", "wb"), stderr=subprocess.STDOUT)


def _wait_kill_point(root: Path, proc: subprocess.Popen, live: bool, timeout: float) -> str:
    t0 = time.time()
    while time.time() - t0 < timeout:
        if proc.poll() is not None:
            return "exited-before-kill"
        if not live and (root / "READY").exists():
            return "kill-ready"
        if live and (root / "data" / "harness.db").exists():
            try:
                with _db(root) as c:
                    n = c.execute("SELECT COUNT(*) FROM tool_calls WHERE status='ok' AND tool='fs_write'").fetchone()[0]
                    st = c.execute("SELECT status FROM jobs LIMIT 1").fetchone()
                if n >= 1 and st and st[0] == "running":
                    return "kill-ready"
            except sqlite3.Error:
                pass
        time.sleep(0.1)
    return "timeout"


def parent(args) -> int:
    out = Path(args.out or tempfile.mkdtemp(prefix="crash-recovery-")).resolve()
    out.mkdir(parents=True, exist_ok=True)
    root = out
    report: dict = {"backend": "live" if args.live else "scripted-fake", "out": str(out), "checks": [], "started": time.time()}

    def check(name, ok, detail=""):
        report["checks"].append({"name": name, "ok": bool(ok), "detail": str(detail)[:500]})
        print(("PASS " if ok else "FAIL ") + name + (f"  [{detail}]" if detail and not ok else ""), flush=True)
        return bool(ok)

    p1 = _spawn(root, "run", args)
    state = _wait_kill_point(root, p1, args.live, args.kill_wait)
    if state != "kill-ready":
        report["result"] = "inconclusive" if state == "exited-before-kill" else "fail"
        report["detail"] = f"could not reach a kill point: {state}"
        if p1.poll() is None:
            p1.kill()
        (out / "crash-recovery.json").write_text(json.dumps(report, indent=2))
        print(report["detail"])
        return 3 if state == "exited-before-kill" else 1
    p1.kill()                                   # hard kill: no handlers, no cleanup, no graceful shutdown
    p1.wait(timeout=30)
    check("child process was hard-killed mid-run", p1.returncode != 0, p1.returncode)
    time.sleep(0.5)

    with _db(root) as c:
        jid = (root / "JOB").read_text()
        task = c.execute("SELECT * FROM tasks WHERE job_id=?", (jid,)).fetchone()
        before_calls = {r["id"]: dict(r) for r in c.execute("SELECT * FROM tool_calls WHERE task_id=? AND status='ok'", (task["id"],))}
        job_before = dict(c.execute("SELECT status,lease_owner FROM jobs WHERE id=?", (jid,)).fetchone())
        ncp_before = c.execute("SELECT COUNT(*) FROM checkpoints WHERE task_id=?", (task["id"],)).fetchone()[0]
    ws = root / "ws"
    files_before = {p.name: _sha(p) for p in ws.glob("*.txt")}
    mtimes_before = {p.name: p.stat().st_mtime_ns for p in ws.glob("*.txt")}
    report["before_kill"] = {"job": jid, "task": task["id"], "job_status": job_before["status"], "completed_tool_calls": len(before_calls),
                             "files": files_before, "checkpoints": ncp_before}
    check("a checkpoint and at least one completed tool call existed before the kill", ncp_before >= 1 and len(before_calls) >= 1,
          f"checkpoints={ncp_before} calls={len(before_calls)}")
    check("job was mid-run (not finished) at the kill", job_before["status"] in ("running", "waiting_backend"), job_before)

    p2 = _spawn(root, "resume", args)
    try:
        p2.wait(timeout=args.timeout + 60)
    except subprocess.TimeoutExpired:
        p2.kill()
    res = json.loads((root / "child-resume.json").read_text()) if (root / "child-resume.json").exists() else {"status": "no-result"}
    check("restarted process completed the job", res["status"] == "succeeded", res)

    with _db(root) as c:
        tasks = c.execute("SELECT * FROM tasks WHERE job_id=? ORDER BY created", (jid,)).fetchall()
        after = {r["id"]: dict(r) for r in c.execute("SELECT * FROM tool_calls WHERE task_id=?", (task["id"],))}
        events = [r["kind"] for r in c.execute("SELECT kind FROM events WHERE task_id=? OR task_id IS NULL", (task["id"],))]
        idem_dupes = c.execute("SELECT idem_key, COUNT(*) n FROM tool_calls WHERE task_id=? AND idem_key IS NOT NULL AND status='ok' "
                               "GROUP BY idem_key HAVING n>1", (task["id"],)).fetchall()
        final_task = dict(c.execute("SELECT status,request FROM tasks WHERE id=?", (task["id"],)).fetchone())
    check("the SAME task continued (no new task was started)", len(tasks) == 1 and tasks[0]["id"] == task["id"], [t["id"] for t in tasks])
    check("original objective preserved verbatim", final_task["request"] == task["request"] and OBJECTIVE in task["request"])
    check("recovery was recorded (job_recovered, task resumed)", "job_recovered" in events and ("resumed" in events or "job_task_resumed" in events),
          sorted(set(events))[-12:])
    same = all(cid in after and after[cid]["ended"] == row["ended"] and after[cid]["output"] == row["output"] for cid, row in before_calls.items())
    check("completed tool calls were not re-executed (rows unchanged)", same)
    check("no side-effecting call executed twice (one ok row per idempotency key)", not idem_dupes, [dict(d) for d in idem_dupes])
    files_after = {p.name: _sha(p) for p in ws.glob("*.txt")}
    untouched = all(files_after.get(n) == s and (ws / n).stat().st_mtime_ns == mtimes_before[n] for n, s in files_before.items())
    check("files written before the kill are byte-identical and were not rewritten", untouched)
    if not args.live:
        expect = {n: hashlib.sha256(t.encode()).hexdigest() for n, t in FAKE_FILES.items()}
        check("remaining work completed (all deliverables present with exact content)", files_after == expect, files_after)
    else:
        check("remaining work completed (3 deliverable files exist)", len(files_after) >= 3, sorted(files_after))
    ok = all(c["ok"] for c in report["checks"])
    report.update(result="pass" if ok else "fail", finished=time.time(), after_kill={"task_status": final_task["status"], "files": files_after})
    (out / "crash-recovery.json").write_text(json.dumps(report, indent=2))
    print(f"\nAcceptance D (crash recovery, {report['backend']}): {'PASS' if ok else 'FAIL'} -> {out / 'crash-recovery.json'}")
    return 0 if ok else 1


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--live", action="store_true", help="use the configured real backend instead of the scripted fake")
    ap.add_argument("--config", default="harness.json", help="harness config for --live")
    ap.add_argument("--out", default=None, help="output/state directory (default: a fresh temp dir)")
    ap.add_argument("--timeout", type=float, default=120.0, help="seconds the resumed run may take (live: use 1800)")
    ap.add_argument("--kill-wait", type=float, default=120.0, help="seconds to wait for the kill point (live: use 900)")
    ap.add_argument("--child", choices=["run", "resume"], help=argparse.SUPPRESS)
    ap.add_argument("--root", help=argparse.SUPPRESS)
    a = ap.parse_args(argv)
    return child(a) if a.child else parent(a)


if __name__ == "__main__":
    sys.exit(main())
