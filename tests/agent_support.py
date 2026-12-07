"""Test support for the dynamic-subagent runtime: a thread-safe scripted adapter that routes by agent, and a minimal
workspace implementation used ONLY when harness.agents.workspace (written by another workstream) is not present."""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from harness.adapters import Adapter, Capabilities, GenResult, ToolCall, _finish  # noqa: E402

try:
    from harness.agents.workspace import AgentWorkspaces as RealWorkspaces  # noqa: F401
    HAVE_WORKSPACE = True
except ImportError:
    HAVE_WORKSPACE = False

DEFAULT_CONTRACT = {"objective": "do it", "deliverables": [], "hard_constraints": [], "acceptance_tests": [],
                    "assumptions": [], "task_kind": "math", "complexity": "standard", "output_format": "text"}


class MultiScript(Adapter):
    """Scripted adapter whose solve responses are queued PER AGENT. An agent is identified by a `[[key]]` marker in its
    request text, or by a phrase in its system prompt (verifier / resolver / synthesizer). Queue items: str, dict(content,
    tool_calls=[(name, args)]), callable(messages, kw)->item, {"wait_cancel": True} (blocks until cancelled/released),
    {"barrier": Barrier, "then": item}. Exhausted queues answer 'done'."""
    name = "multiscript"
    SPECIAL = (("INDEPENDENT VERIFIER", "verifier"), ("integration resolver", "resolver"),
               ("write the final answer for the user's objective", "synth"))

    def __init__(self, config, scripts=None, dag=None):
        super().__init__(config)
        self.scripts = {k: list(v) for k, v in (scripts or {}).items()}
        self.dag = list(dag or [])
        self.lock = threading.Lock()
        self.calls: list[dict] = []
        self.waiting = 0
        self.release = threading.Event()

    def probe(self):
        self.caps = Capabilities(reachable=True, backend="scripted", model="m", model_present=True, tools=True, thinking=True)
        return self.caps

    def route(self, messages):
        sys_text = messages[0]["content"] if messages and messages[0]["role"] == "system" else ""
        for needle, purpose in (("structured task contract", "contract"), ("independent reviewer", "review"),
                                ("You design VERIFICATION", "plan"), ("Classify the user's request", "classify"),
                                ("Decompose the objective", "dag"), ("Summarize this earlier conversation", "summary")):
            if needle in sys_text:
                return purpose, None
        for needle, key in self.SPECIAL:
            if needle in sys_text:
                return "solve", key
        req = next((m["content"] for m in messages if m["role"] == "user"), "")
        for k in self.scripts:
            if f"[[{k}]]" in req:
                return "solve", k
        return "solve", None

    def chat(self, messages, *, tools=None, sampling=None, think=None, json_schema=None, on_token=None, cancel=None,
             model=None, max_tokens=None):
        purpose, key = self.route(messages)
        with self.lock:
            self.calls.append({"purpose": purpose, "key": key, "messages": messages, "tools": tools, "model": model,
                               "max_tokens": max_tokens})
            if purpose == "solve":
                q = self.scripts.get(key) if key else None
                item = q.pop(0) if q else "done"
            elif purpose == "dag":
                item = self.dag.pop(0) if self.dag else json.dumps({"nodes": []})
            elif purpose == "plan":
                item = json.dumps({"solution_schema": {}, "solution_instructions": "", "checks": [], "notes": "nothing"})
            elif purpose == "contract":
                item = json.dumps(DEFAULT_CONTRACT)
            elif purpose == "review":
                item = json.dumps({"criteria": [], "defects": []})
            elif purpose == "summary":
                item = "summary"
            else:
                item = "not json"
            n = len(self.calls)
        if callable(item):
            item = item(messages, {"tools": tools})
        res = GenResult(model="m", finish_reason="stop", prompt_tokens=100, completion_tokens=20, ttft_s=0.01, total_s=0.02)
        if isinstance(item, dict) and item.get("barrier") is not None:
            try:
                item["barrier"].wait(5)
            except threading.BrokenBarrierError:
                pass
            item = item.get("then", "done")
        if isinstance(item, dict) and item.get("wait_cancel"):
            with self.lock:
                self.waiting += 1
            try:
                while not (cancel is not None and cancel.is_set()) and not self.release.is_set():
                    time.sleep(0.01)
            finally:
                with self.lock:
                    self.waiting -= 1
            if cancel is not None and cancel.is_set():
                res.finish_reason = "cancelled"
                _finish(res, "", "", bool(tools))
                return res
            item = "released"
        if isinstance(item, str):
            content = item
        else:
            content = item.get("content", "")
            for i, (name, args) in enumerate(item.get("tool_calls", [])):
                res.tool_calls.append(ToolCall(id=f"c{n}_{i}", name=name, arguments=args))
            res.finish_reason = item.get("finish_reason", "stop")
        _finish(res, content, "", bool(tools))
        return res

    def solve_calls(self, key):
        return [c for c in self.calls if c["purpose"] == "solve" and c["key"] == key]


class ShimWorkspaces:
    """Copy-based stand-in implementing the AgentWorkspaces interface for tests (3-way file-level integration)."""

    def __init__(self, base_dir: Path, data_dir: Path):
        self.base = Path(base_dir)
        self.root = Path(data_dir) / "agent_ws_shim"
        self.snap: dict[str, dict[str, bytes]] = {}

    @staticmethod
    def _files(root: Path) -> dict[str, bytes]:
        return {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*") if p.is_file()}

    def _path(self, aid):
        return self.root / aid

    def create(self, agent_id, mode="isolated"):
        p = self._path(agent_id)
        shutil.copytree(self.base, p)
        self.snap[agent_id] = self._files(p)
        return SimpleNamespace(path=p, mode=mode)

    def changes(self, agent_id):
        cur, old = self._files(self._path(agent_id)), self.snap[agent_id]
        out = [{"path": k, "status": "added" if k not in old else "modified"} for k, v in cur.items() if old.get(k) != v]
        return sorted(out + [{"path": k, "status": "deleted"} for k in old if k not in cur], key=lambda c: c["path"])

    def integrate(self, agent_id, target_agent_id=None):
        troot = self._path(target_agent_id) if target_agent_id else self.base
        mine, base = self._files(self._path(agent_id)), self.snap[agent_id]
        applied, conflicts = [], []
        for ch in self.changes(agent_id):
            rel = ch["path"]
            tgt = troot / rel
            tcur = tgt.read_bytes() if tgt.exists() else None
            if ch["status"] == "deleted":
                continue
            if tcur == mine[rel]:
                continue
            if tcur is None or tcur == base.get(rel):
                tgt.parent.mkdir(parents=True, exist_ok=True)
                tgt.write_bytes(mine[rel])
                applied.append(rel)
            else:
                conflicts.append({"path": rel, "reason": "modified in both the target and the agent workspace"})
        return {"applied": applied, "conflicts": conflicts, "ok": not conflicts}

    def discard(self, agent_id):
        shutil.rmtree(self._path(agent_id), ignore_errors=True)


def native_runner(command: str, workspace: Path, timeout: float):
    """Trusted-fixture command runner (tests only): run a check command directly. Production uses the strong sandbox."""
    r = subprocess.run(command, shell=True, cwd=str(workspace), capture_output=True, text=True, timeout=timeout)
    return SimpleNamespace(status="ok" if r.returncode == 0 else "error", exit_code=r.returncode, stdout=r.stdout,
                           stderr=r.stderr)
