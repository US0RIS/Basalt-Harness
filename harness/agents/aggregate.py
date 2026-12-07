"""Result aggregation, independent verification, disagreement detection and evidence-based arbitration.

Rules (never relaxed):
* The verifier is a fresh agent in a fresh session. It is given only the frozen objective, acceptance criteria and the
  produced artifacts (paths + digests) - never a worker's transcript, reasoning or self-assessment.
* Disagreement is settled only by executable/tool evidence. A majority is never evidence. If the evidence does not
  single out exactly one candidate, the outcome is `inconclusive`.
"""
from __future__ import annotations

import json
import re
import shutil
import uuid
from pathlib import Path

from .model import AgentBudget, AgentError, AgentSpec, TERMINAL

VERIFIER_INSTRUCTIONS = """You are an INDEPENDENT VERIFIER. You did not produce the work you are checking and you have not
seen how it was produced. You receive only a frozen objective, acceptance criteria and the produced files. Your job is to
find out whether the criteria are actually met: read the files, run code or tests with the tools you have, and try to break
the result. Do not assume anything works because it looks plausible. Do not modify files.
Finish with ONE json block:
```json
{"verdict": "pass" | "fail" | "inconclusive",
 "criteria": [{"criterion": "...", "status": "pass" | "fail" | "unverifiable", "evidence": "what you ran/read and saw"}],
 "summary": "one or two sentences"}
```
Use "pass" only if every criterion has concrete evidence you gathered. Use "inconclusive" if you could not check."""
VERIFIER_TOOLS = ["fs_read", "fs_list", "fs_search", "python_exec", "run_tests", "calculator", "lint", "repo_map",
                  "symbol_search", "git", "artifact_read", "update_state", "submit_solution"]
VERIFIER_POLICY = {"write": "deny", "overwrite": "deny", "shell": "deny", "external": "deny", "test_modify": "deny"}


# ------------------------------------------------------------------ aggregation / disagreement
def normalize(answer: str) -> str:
    """Canonical form for comparing answers: last JSON block if any, else lowercase alphanumerics/numbers."""
    t = str(answer or "")
    blocks = re.findall(r"```json\s*(.*?)```", t, re.S)
    for b in reversed(blocks):
        try:
            return "json:" + json.dumps(json.loads(b), sort_keys=True)
        except json.JSONDecodeError:
            continue
    nums = re.findall(r"-?\d+(?:\.\d+)?", t)
    words = re.findall(r"[a-z0-9]+", t.lower())
    if len(words) <= 12 and nums:
        return "num:" + ",".join(nums)
    return "txt:" + " ".join(words)


def detect_disagreement(candidates: list[dict]) -> dict:
    """candidates: [{agent_id, answer}] answering the same question. Returns groups of equal normalized answers."""
    groups: dict[str, list[str]] = {}
    for c in candidates:
        groups.setdefault(normalize(c["answer"]), []).append(c["agent_id"])
    return {"agree": len(groups) <= 1, "groups": list(groups.values())}


def aggregate(rt, aids: list[str]) -> dict:
    recs = [rt.record(a) for a in aids]
    items, artifacts = [], []
    for r in recs:
        res = r.result or {}
        items.append({"agent_id": r.id, "name": r.name, "status": r.status, "answer": res.get("answer", ""),
                      "verification_status": res.get("verification_status"), "evidence": res.get("evidence", {}),
                      "error": r.error})
        artifacts += [{"agent_id": r.id, **a} for a in res.get("artifacts", [])]
    done = [i for i in items if i["status"] == "completed"]
    return {"agents": items, "completed": len(done), "failed": [i["agent_id"] for i in items if i["status"] != "completed"],
            "artifacts": artifacts, "disagreement": detect_disagreement(done) if len(done) > 1 else {"agree": True, "groups": []}}


# ------------------------------------------------------------------ evidence
def run_command(rt, command: str, workspace: Path, timeout: float = 120.0) -> dict:
    """Run a check command against a workspace. Fails closed (inconclusive) when no strong isolation is available;
    `rt.check_runner` may be set by trusted embedders/tests to supply their own executor."""
    runner = getattr(rt, "check_runner", None)
    try:
        if runner is not None:
            r = runner(command, Path(workspace), timeout)
        else:
            from ..sandbox import ExecSpec
            prov = rt.h.sandbox_provider()
            if prov.iso.level != "strong" or not prov.iso.verified:
                return {"command": command, "status": "unavailable", "exit_code": None, "conclusive": False,
                        "output": "running agent-produced code for verification requires self-tested strong isolation"}
            rd = rt.cfg.data_path / "verify" / f"agent-{uuid.uuid4().hex[:8]}"
            try:
                r = prov.run(ExecSpec("command", command, rd, Path(workspace), timeout_s=timeout, max_processes=16,
                                      memory_mb=int(rt.cfg.sandbox.get("memory_mb", 4096)),
                                      workspace_cwd="."))      # check commands run IN the project (live: an empty cwd found 0 tests)
            finally:
                shutil.rmtree(rd, ignore_errors=True)
    except Exception as e:
        return {"command": command, "status": "unavailable", "exit_code": None, "conclusive": False,
                "output": f"check could not run: {type(e).__name__}: {e}"}
    ok = r.status == "ok" and r.exit_code == 0
    conclusive = r.status in ("ok", "error") and r.exit_code is not None
    text = (r.stdout or "") + (r.stderr or "")
    if re.search(r"Ran 0 tests|NO TESTS RAN|collected 0 items|no tests ran", text):
        ok, conclusive = False, False             # nothing was exercised: inconclusive, never a pass or a fail
    return {"command": command, "status": "pass" if ok else ("fail" if conclusive else "unavailable"),
            "exit_code": r.exit_code, "conclusive": conclusive, "output": ((r.stdout or "") + (r.stderr or ""))[-1500:]}


def engine_check(rt, task_id: str | None, objective: str, criteria: list[str], answer: str, workspace: Path) -> dict:
    """Run the deterministic VerificationEngine text/tool-evidence checks on an answer."""
    from ..state import TaskState
    from ..verification import base as vb
    tid = task_id or "agent-" + uuid.uuid4().hex[:8]
    st = TaskState(tid, "", objective, "tools", "balanced")
    contract = {"original_request": objective, "objective": objective, "acceptance_tests": list(criteria),
                "hard_constraints": [], "deliverables": [], "task_kind": "code", "output_format": "text"}
    calls = rt.h.store.task_tool_calls(task_id) if task_id else []
    try:
        eng = rt.h.engine(st)
        ctx = vb.VerifyContext(tid, contract, answer, None, calls, rt.h.store, eng.execute, Path(workspace), "tools")
        rep = eng.verify(ctx, 1, None)
    except Exception as e:
        return {"status": vb.UNAVAILABLE, "hard_failures": 0, "failing": [], "error": str(e)[:200]}
    return {"status": rep.status, "hard_failures": len(rep.hard_failures),
            "failing": [c.check_id for c in rep.failures][:8]}


def candidate_evidence(rt, cand: dict, objective: str, criteria: list[str], commands: list[str]) -> dict:
    from ..verification import base as vb
    rec = rt.a.get(cand["agent_id"])
    ws = Path(rec.workspace.get("path")) if rec else rt.cfg.workspace_path
    eng = engine_check(rt, rec.task_id if rec else None, objective, criteria, cand["answer"], ws)
    cmds = [run_command(rt, c, ws) for c in commands]
    passes = sum(1 for c in cmds if c["status"] == "pass")
    fails = sum(1 for c in cmds if c["status"] == "fail")
    engine_ok = eng["status"] in (vb.DETERMINISTIC, vb.EVIDENCE) and eng["hard_failures"] == 0
    losing = fails > 0 or eng["hard_failures"] > 0 or eng["status"] == vb.FAILED
    strong = not losing and (passes > 0 or engine_ok) and (passes == len([c for c in cmds if c["conclusive"]]))
    return {"agent_id": cand["agent_id"], "commands": cmds, "engine": eng, "losing": losing, "strong": strong}


def arbitrate(rt, candidates: list[dict], objective: str, criteria: list[str] | None = None,
              commands: list[str] | None = None) -> dict:
    """Evidence-based arbitration between candidates answering the same item. Never a majority vote.
    Outcome: agreement | resolved (winner) | inconclusive."""
    criteria, commands = criteria or [], commands or []
    if len(candidates) < 2:
        return {"outcome": "agreement", "winner": candidates[0]["agent_id"] if candidates else None, "groups": [],
                "candidates": [], "basis": "single candidate"}
    dis = detect_disagreement(candidates)
    if dis["agree"]:
        return {"outcome": "agreement", "winner": candidates[0]["agent_id"], "groups": dis["groups"], "candidates": [],
                "basis": "normalized answers are identical (agreement is not proof of correctness)"}
    ev = [candidate_evidence(rt, c, objective, criteria, commands) for c in candidates]
    strong = [e for e in ev if e["strong"]]
    if len(strong) == 1:
        return {"outcome": "resolved", "winner": strong[0]["agent_id"], "groups": dis["groups"], "candidates": ev,
                "basis": "only this candidate is supported by executed evidence; the others failed or lack evidence"}
    why = ("several candidates are supported by evidence but give different answers" if len(strong) > 1 else
           "no candidate is supported by conclusive executable evidence")
    return {"outcome": "inconclusive", "winner": None, "groups": dis["groups"], "candidates": ev,
            "basis": why + "; not decided by majority"}


# ------------------------------------------------------------------ independent verification
def _parse_verdict(text: str) -> dict | None:
    blocks = re.findall(r"```(?:json)?\s*(\{.*?\})\s*```", text or "", re.S) or re.findall(r"(\{.*\})", text or "", re.S)
    for b in reversed(blocks):
        try:
            d = json.loads(b)
        except json.JSONDecodeError:
            continue
        if isinstance(d, dict) and d.get("verdict") in ("pass", "fail", "inconclusive"):
            return d
    return None


def verify_independently(rt, parent_id: str, objective: str, criteria: list[str], *, artifacts: list[dict] | None = None,
                         commands: list[str] | None = None, answer: str = "", model_role: str | None = None,
                         budget: AgentBudget | None = None) -> dict:
    """Spawn a fresh verifier agent and combine its verdict with deterministic evidence. Fails closed."""
    parent = rt.record(parent_id)
    ws = rt.workspace_path(parent_id)
    commands = commands or []
    arts = artifacts or []
    out = {"verdict": "inconclusive", "evidence_level": "none", "verifier_agent": None, "criteria": [], "commands": [],
           "engine": {}, "summary": ""}
    # 1. deterministic evidence (engine over the final answer + executable commands in the integrated workspace)
    out["engine"] = engine_check(rt, parent.task_id, objective, criteria, answer, ws)
    out["commands"] = [run_command(rt, c, ws) for c in commands]
    cmd_fail = any(c["status"] == "fail" for c in out["commands"])
    cmd_pass = any(c["status"] == "pass" for c in out["commands"]) and not cmd_fail
    # 2. independent verifier agent (fresh session, objective + criteria + artifacts only)
    role = model_role or ("verification" if "verification" in rt.h.roles else "reviewer")
    listing = "\n".join(f"- {a['path']} (sha256 {a.get('sha', '')[:12]})" for a in arts) or "(no file artifacts were produced)"
    task = (f"FROZEN OBJECTIVE:\n{objective}\n\nACCEPTANCE CRITERIA:\n" + ("\n".join(f"- {c}" for c in criteria) or "- the objective is met")
            + f"\n\nPRODUCED ARTIFACTS (in your working directory):\n{listing}\n\nVerify now and return the json verdict.")
    verdict = None
    try:
        vid = rt.spawn(AgentSpec(objective=task, instructions=VERIFIER_INSTRUCTIONS, parent_id=parent_id, name="verifier",
                                 model_role=role, tools=VERIFIER_TOOLS, policy=dict(VERIFIER_POLICY), workspace="shared",
                                 mode="sync", capabilities=["verification"], task_mode="tools", budget=budget,
                                 profile="balanced"), actor=parent_id)
        out["verifier_agent"] = vid
        rec = rt.record(vid)
        verdict = _parse_verdict((rec.result or {}).get("answer", ""))
        if verdict is None and rec.task_id:        # a later repair round may have replaced the verdict text
            with rt.h.store.lock:
                rows = rt.h.store.db.execute("SELECT content FROM candidates WHERE task_id=? ORDER BY version DESC",
                                             (rec.task_id,)).fetchall()
            for r in rows:
                verdict = _parse_verdict(r["content"])
                if verdict:
                    break
        if verdict is None:
            out["summary"] = f"verifier ended {rec.status} without a parsable verdict"
    except AgentError as e:
        out["summary"] = f"verifier could not run: {e}"
    if verdict:
        out["criteria"] = verdict.get("criteria", [])
        out["summary"] = str(verdict.get("summary", ""))[:500]
    v = verdict["verdict"] if verdict else "inconclusive"
    eng_fail = out["engine"].get("hard_failures", 0) > 0
    if cmd_fail or eng_fail or v == "fail":
        out["verdict"] = "fail"
    elif v == "pass":
        out["verdict"] = "pass"
    else:
        out["verdict"] = "inconclusive"
    if out["verdict"] == "pass":
        out["evidence_level"] = "executed" if cmd_pass else "model-review"
    elif out["verdict"] == "fail":
        out["evidence_level"] = "executed" if cmd_fail else "model-review"
    rt.audit("agent_verify", parent_id, out["verdict"], json.dumps({k: out[k] for k in ("evidence_level", "verifier_agent")}))
    return out
