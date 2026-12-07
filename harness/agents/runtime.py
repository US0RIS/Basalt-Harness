"""AgentRuntime: first-class dynamic subagents.

Every agent is a durable row (agents table) that executes through the normal production path
(Harness.ask -> router -> tool loop -> verification) with its own session and task. The runtime owns the lifecycle
(spawn/run/wait/pause/resume/cancel/terminate with cascade), recursion and resource limits, budget carving and
accounting, workspaces, messaging, the board and crash recovery. Limits fail closed with an explicit error and an
audit entry.
"""
from __future__ import annotations

import hashlib
import json
import threading
import time
import uuid
from pathlib import Path

from . import model as M
from .board import Board
from .messaging import Messaging
from .model import (AgentBudget, AgentError, AgentLimits, AgentRecord, AgentSpec, BUDGET_KEYS, SUMMED_KEYS, TERMINAL)
from .registry import CapabilityRegistry
from .store import AgentStore

POLICY_RANK = {"allow": 0, "ask": 1, "deny": 2}
AGENT_PROMPT = """AGENT IDENTITY: you are agent '{name}' (id {aid}, depth {depth}) working for {parent}. You have your own
objective, context, memory and budget; you were created to do one job. Work only on your objective, then give a concise
final answer: what you did, the result, and the exact paths of files you created or changed. Your final answer is
returned to your parent verbatim, so make it self-contained. Budget: {budget}.{workspace}{delegation}"""
DELEGATION_HINT = """
DELEGATION: you may spawn sub-agents (spawn_agent) when - and only when - the work splits into independent, sizeable
parts that benefit from separate context or parallel execution. Do small or sequential work yourself."""
FINAL_STATES = TERMINAL


def _stricter(a: str | None, b: str | None) -> str | None:
    if a is None:
        return b
    if b is None:
        return a
    return a if POLICY_RANK.get(a, 1) >= POLICY_RANK.get(b, 1) else b


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class AgentRuntime:
    def __init__(self, harness):
        self.h = harness
        self.cfg = harness.cfg
        self.a = AgentStore(harness.store)
        self.msg = Messaging(self.a)
        self.board = Board(self.a, stall_s=float((harness.cfg.agents or {}).get("stall_s", 300)))
        self.registry = CapabilityRegistry(self.a)
        self.lock = threading.RLock()
        self.cond = threading.Condition(self.lock)
        self.threads: dict[str, threading.Thread] = {}
        self.cancels: dict[str, threading.Event] = {}
        self.stop_reason: dict[str, str] = {}
        self.exhausted: dict[str, str] = {}
        self.start_mono: dict[str, float] = {}
        self.slots: set[str] = set()
        self.task_agent: dict[str, str] = {}
        self.integrate_lock = threading.Lock()
        self._ws = None
        self.closing = False

    # ------------------------------------------------------------------ config / helpers
    @property
    def limits(self) -> AgentLimits:
        return AgentLimits.from_config(self.cfg.agents)

    def workspaces(self):
        if self._ws is None:
            try:
                from .workspace import AgentWorkspaces
            except ImportError as e:
                raise AgentError("isolated agent workspaces are unavailable (harness.agents.workspace missing); "
                                 "use workspace='shared'") from e
            self._ws = AgentWorkspaces(self.cfg.workspace_path, self.cfg.data_path)
        return self._ws

    def audit(self, action: str, target: str, decision: str, detail="", actor: str = "agent") -> None:
        try:
            self.h.store.audit(actor, action, target, decision, detail)
        except Exception:
            pass

    def event(self, aid: str, kind: str, data: dict) -> None:
        try:
            rec = self.a.get(aid)
            self.h.store.event(rec.session_id if rec else None, rec.task_id if rec else None, kind, {"agent": aid, **data})
        except Exception:
            pass

    def record(self, aid: str) -> AgentRecord:
        rec = self.a.get(aid)
        if rec is None:
            raise AgentError(f"unknown agent {aid!r}")
        return rec

    def elapsed(self, rec: AgentRecord) -> float:
        base = float(rec.usage.get("wall_s", 0.0))
        t0 = self.start_mono.get(rec.id)
        return base + (time.monotonic() - t0 if t0 else 0.0)

    def is_implicit(self, rec: AgentRecord) -> bool:
        return bool((rec.checkpoint or {}).get("implicit"))

    def _refuse(self, actor: str, what: str, reason: str) -> AgentError:
        self.audit("agent_spawn_refused", what[:200], "denied", reason, actor=actor)
        return AgentError(f"spawn refused: {reason}")

    # ------------------------------------------------------------------ budgets
    def _carve(self, parent: AgentRecord | None, req: AgentBudget | None, actor: str, what: str) -> dict:
        L = self.limits
        want = {**L.default_budget.to_dict(), **(req.to_dict() if req else {})}
        if parent is None:
            return want
        kids = self.a.children(parent.id)
        out = {}
        for k in BUDGET_KEYS:
            cap = parent.budget.get(k)
            val = want.get(k)
            if cap is None:
                if val is not None:
                    out[k] = val
                continue
            if k in SUMMED_KEYS:
                reserved = sum((c.usage.get(k, 0) if c.status in TERMINAL else c.budget.get(k, 0)) for c in kids)
                avail = cap - parent.usage.get(k, 0) - reserved
            elif k == "wall_s":
                avail = cap - self.elapsed(parent)
            else:
                avail = cap
            if avail <= 0:
                raise self._refuse(actor, what, f"parent has no remaining {k} budget to carve a child budget from")
            if val is None:
                out[k] = avail
            elif k in SUMMED_KEYS and k not in (req.to_dict() if req else {}):
                # unspecified: a share of what is left (never the whole remainder), so a parent can have several children
                out[k] = max(1, min(val, -(-avail // 2))) if avail >= 1 else avail
            else:
                out[k] = min(val, avail)
            if val is not None and k in (req.to_dict() if req else {}) and val > avail:
                self.audit("agent_budget_clamped", what[:100], "allowed", f"{k}: requested {val}, granted {avail}", actor=actor)
        return out

    def _child_tools(self, parent: AgentRecord | None, req: list[str] | None, actor: str, what: str) -> list[str] | None:
        pt = parent.tools if parent else None
        if req is None:
            return list(pt) if pt is not None else None
        req = list(dict.fromkeys(req))
        if pt is None:
            return req
        allowed = [t for t in req if t in pt]
        if not allowed:
            raise self._refuse(actor, what, f"requested tools {req} are not permitted for the parent (allowed: {pt})")
        return allowed

    def _merge_policy(self, parent: AgentRecord | None, spec_policy: dict) -> dict:
        out = dict(parent.policy) if parent else {}
        for k, v in (spec_policy or {}).items():
            if v not in POLICY_RANK:
                raise AgentError(f"policy[{k}] must be allow|ask|deny")
            out[k] = _stricter(out.get(k), v) if k in out else v
        return out

    def policy_override(self, aid: str) -> dict:
        rec = self.a.get(aid)
        return dict(rec.policy) if rec else {}

    # ------------------------------------------------------------------ spawn
    def spawn(self, spec: AgentSpec, *, actor: str | None = None, run: bool = True) -> str:
        """Create an agent (and start it unless run=False). Raises AgentError when a limit refuses it."""
        L = self.limits
        actor = actor or spec.parent_id or "user"
        what = f"{spec.name or 'agent'}: {spec.objective[:120]}"
        if not L.enabled:
            raise self._refuse(actor, what, "agents are disabled (agents.enabled=false)")
        if not str(spec.objective).strip():
            raise AgentError("spawn refused: objective is empty")
        if spec.model_role not in self.h.roles:
            raise self._refuse(actor, what, f"unknown model role {spec.model_role!r} (available: {sorted(self.h.roles)})")
        ws_mode = spec.workspace or L.workspace
        if ws_mode not in ("isolated", "shared"):
            raise AgentError("workspace must be 'isolated' or 'shared'")
        aid = uuid.uuid4().hex[:12]
        with self.lock:
            parent = self.a.get(spec.parent_id) if spec.parent_id else None
            if spec.parent_id and parent is None:
                raise AgentError(f"spawn refused: unknown parent agent {spec.parent_id!r}")
            if parent is not None and parent.status in TERMINAL:
                raise self._refuse(actor, what, f"parent {parent.id} is {parent.status}")
            depth = parent.depth + 1 if parent else 0
            root = parent.root_id if parent else aid
            if depth > L.max_depth:
                raise self._refuse(actor, what, f"max_depth {L.max_depth} reached (this agent would be at depth {depth})")
            if parent is not None and self.a.count(parent=parent.id) >= L.max_children:
                raise self._refuse(actor, what, f"max_children {L.max_children} reached for agent {parent.id}")
            if self.a.count(root=root) >= L.max_total:
                raise self._refuse(actor, what, f"max_total {L.max_total} agents per task tree reached")
            if run:
                held = len(self.slots - ({parent.id} if parent and spec.mode == "sync" else set()))
                if held >= L.max_running:
                    raise self._refuse(actor, what, f"max_running {L.max_running} concurrently running agents reached; "
                                                    "wait for one to finish or retry later")
            budget = self._carve(parent, spec.budget, actor, what)
            tools = self._child_tools(parent, spec.tools, actor, what)
            policy = self._merge_policy(parent, spec.policy)
            if parent is not None and ws_mode == "shared" and parent.workspace.get("mode") == "isolated":
                ws = {"mode": "shared", "path": parent.workspace["path"], "owner": parent.id}
            elif ws_mode == "shared":
                ws = {"mode": "shared", "path": str(self.cfg.workspace_path)}
            else:
                h = self.workspaces().create(aid, mode="isolated")
                ws = {"mode": "isolated", "path": str(h.path)}
            session = self.h.store.new_session(f"agent {spec.name or aid}")
            ck = {"spec": {"task_mode": spec.task_mode, "criteria": spec.criteria, "board_item": spec.board_item,
                           "board_managed": spec.board_managed, "profile": spec.profile}}
            try:
                self.a.insert(id=aid, parent_id=parent.id if parent else None, root_id=root, depth=depth,
                              name=spec.name or f"agent-{aid[:4]}", objective=spec.objective,
                              instructions=spec.instructions, capabilities=sorted({str(c).strip().lower()
                                                                                    for c in spec.capabilities if str(c).strip()}),
                              model_role=spec.model_role, model=spec.model, tools=tools, policy=policy, budget=budget,
                              usage=M.new_usage(), status=M.PENDING, session_id=session, workspace=ws, checkpoint=ck)
            except Exception:
                if ws["mode"] == "isolated":
                    self._discard_ws(aid)
                raise
            if run:
                self.slots.add(aid)
        self.audit("agent_spawn", aid, "allowed", json.dumps({"parent": spec.parent_id, "depth": depth, "budget": budget,
                                                               "workspace": ws["mode"], "role": spec.model_role})[:500],
                   actor=actor)
        self.event(aid, "agent_spawned", {"parent": spec.parent_id, "depth": depth, "name": spec.name, "budget": budget})
        if spec.board_item:
            try:
                it = self.a.item(spec.board_item)
                if it and it["status"] == "open":
                    self.board.assign(spec.board_item, aid, actor)
                elif it and it["assignee"] != aid:
                    self.board.reassign(spec.board_item, aid, actor)
            except AgentError:
                pass
        if run:
            if spec.mode == "sync":
                self._run_sync(aid, parent.id if parent else None)
            else:
                self.start(aid)
        return aid

    def _run_sync(self, aid: str, parent_id: str | None) -> None:
        with self.cond:
            had = parent_id in self.slots if parent_id else False
            if had:
                self.slots.discard(parent_id)
        try:
            self._execute(aid, False)
        finally:
            with self.cond:
                if had:
                    self.slots.add(parent_id)

    # ------------------------------------------------------------------ execution
    def start(self, aid: str, resume: bool = False) -> bool:
        """Run an agent on its own thread. Returns False if it is already running or cannot run."""
        with self.lock:
            t = self.threads.get(aid)
            if t is not None and t.is_alive():
                return False
            rec = self.a.get(aid)
            if rec is None or rec.status in TERMINAL or rec.status == M.RUNNING and aid in self.cancels:
                return False
            self.slots.add(aid)
            th = threading.Thread(target=self._thread_main, args=(aid, resume), daemon=True, name=f"agent-{aid}")
            self.threads[aid] = th
        th.start()
        return True

    def _thread_main(self, aid: str, resume: bool) -> None:
        try:
            self._execute(aid, resume)
        except Exception as e:   # never lose an agent silently
            try:
                if not self.closing:
                    self.a.cas_status(aid, (M.PENDING, M.RUNNING), M.FAILED, error=f"runtime error: {type(e).__name__}: {e}")
            except Exception:
                pass
        finally:
            with self.cond:
                self.slots.discard(aid)
                self.cond.notify_all()

    def run(self, aid: str) -> AgentRecord:
        """Run an agent to completion on the calling thread (sync execution)."""
        rec = self.record(aid)
        if rec.status in TERMINAL:
            return rec
        t = self.threads.get(aid)
        if t is not None and t.is_alive():
            return self.wait([aid])[aid]
        self._execute(aid, rec.status in (M.INTERRUPTED, M.PAUSED) and bool(rec.task_id))
        return self.record(aid)

    def prompt_for(self, rec: AgentRecord) -> str:
        spec = (rec.checkpoint or {}).get("spec", {})
        parts = [f"AGENT OBJECTIVE:\n{rec.objective}"]
        if spec.get("criteria"):
            parts.append("ACCEPTANCE CRITERIA (your result will be independently verified against these):\n"
                         + "\n".join(f"- {c}" for c in spec["criteria"]))
        if spec.get("board_item"):
            it = self.a.item(spec["board_item"])
            if it:
                parts.append(f"BOARD ITEM {it['id']}: {it['title']}\n{it['detail']}")
                ctx = self.board.context_for(it["id"])
                if ctx:
                    parts.append("RESULTS OF THE ITEMS YOU DEPEND ON:\n" + ctx)
        inbox = self.msg.inbox(rec.id)
        if inbox:
            parts.append("MESSAGES ALREADY WAITING FOR YOU:\n" + "\n".join(
                f"- from {m['sender']} [{m['kind']}]: {m['content']}" for m in inbox))
        mem = self.h.store.memory_search(rec.objective[:200], 5, scope=f"agent:{rec.id}")
        if mem:
            parts.append("YOUR PRIVATE MEMORY:\n" + "\n".join(f"- {r['content']}" for r in mem))
        return "\n\n".join(parts)

    def instructions_for(self, rec: AgentRecord) -> str:
        L = self.limits
        parent = f"agent {rec.parent_id}" if rec.parent_id else "the user"
        ws = ""
        if rec.workspace.get("mode") == "isolated":
            ws = ("\nWORKSPACE: you work in an isolated copy of the project; your parent integrates your changes after "
                  "you finish. Files you do not write are untouched.")
        elif rec.parent_id:
            ws = "\nWORKSPACE: shared with your parent and siblings; avoid editing files other agents own."
        deleg = DELEGATION_HINT if (L.autonomous_delegation and rec.depth < L.max_depth
                                    and (rec.tools is None or "spawn_agent" in rec.tools)) else ""
        text = AGENT_PROMPT.format(name=rec.name, aid=rec.id, depth=rec.depth, parent=parent,
                                   budget=json.dumps(rec.budget), workspace=ws, delegation=deleg)
        if rec.instructions.strip():
            text += "\n\nROLE INSTRUCTIONS:\n" + rec.instructions.strip()
        return text

    def flags_for(self, rec: AgentRecord) -> dict:
        spec = (rec.checkpoint or {}).get("spec", {})
        f = {"agent_id": rec.id, "workspace": rec.workspace.get("path"), "agent_policy": dict(rec.policy),
             "agent_depth": rec.depth, "agent_role": rec.model_role, "agent_model": rec.model,
             "agent_isolated": rec.workspace.get("mode") == "isolated"}
        if rec.tools is not None:
            f["tool_allowlist"] = list(rec.tools)
        if spec.get("task_mode") in ("research", "software", "verify_first", "tools"):
            f["agent_task_mode"] = spec["task_mode"]
        return f

    def _execute(self, aid: str, resume: bool) -> None:
        rec = self.record(aid)
        if rec.status in TERMINAL:
            return
        if not self.cas_start(aid):
            return
        ev = threading.Event()
        with self.lock:
            self.cancels[aid] = ev
            self.slots.add(aid)
            self.start_mono[aid] = time.monotonic()
            reason = self.stop_reason.get(aid)
        if reason:       # a pause/cancel arrived between spawn and start
            ev.set()
        if self.h.caps is None:
            with self.lock:
                if self.h.caps is None:
                    self.h.probe()
        rec = self.record(aid)
        spec = (rec.checkpoint or {}).get("spec", {})
        flags = self.flags_for(rec)
        out, err = None, None
        try:
            if resume and rec.task_id and self.h.store.latest_checkpoint(rec.task_id):
                out = self.h.resume(rec.task_id, cancel=ev, flags=flags)
            else:
                out = self.h.ask(rec.session_id, self.prompt_for(rec), cancel=ev, history=[],
                                 app_instructions=self.instructions_for(rec), mode=spec.get("task_mode") or "tools",
                                 profile=spec.get("profile"), flags=flags)
        except Exception as e:
            err = f"{type(e).__name__}: {e}"
        finally:
            seg = time.monotonic() - self.start_mono.pop(aid, time.monotonic())
            with self.lock:
                self.cancels.pop(aid, None)
        if self.closing:
            return
        try:
            self.a.add_usage(aid, wall_s=seg)
            self._finish(aid, out, err)
        except Exception as e:
            if not self.closing:
                raise
            _ = e
        finally:
            with self.cond:
                self.slots.discard(aid)
                self.cond.notify_all()

    def cas_start(self, aid: str) -> bool:
        return self.a.cas_status(aid, (M.PENDING, M.PAUSED, M.INTERRUPTED), M.RUNNING, error=None)

    def _result(self, rec: AgentRecord, out) -> dict:
        res = {"answer": out.answer if out is not None else "", "status": out.status if out is not None else "error",
               "verification_status": out.verification_status if out is not None else "unverified",
               "artifacts": [], "evidence": {}, "task_id": rec.task_id}
        if out is not None:
            res["notes"] = list(out.notes)[:10]
            if out.report is not None:
                c = out.report.counts()
                res["evidence"] = {"checks": c, "failing": [x.check_id for x in out.report.failures][:10]}
        return res

    def _finish(self, aid: str, out, err: str | None) -> None:
        rec = self.record(aid)
        with self.lock:
            reason = self.stop_reason.pop(aid, None)
            exhausted = self.exhausted.get(aid)
        error = err
        if out is not None and out.status in ("completed", "completed_unverified"):
            status = M.COMPLETED
        elif reason == "pause":
            status = M.PAUSED
        elif reason == "cancel":
            status = M.CANCELLED
        elif reason == "terminate":
            status = M.TERMINATED
        elif exhausted:
            status, error = M.BUDGET_EXHAUSTED, exhausted
        elif out is not None and out.status == "partial":
            status, error = M.BUDGET_EXHAUSTED, "; ".join(out.notes)[:300] or "task budget exhausted"
        elif out is not None and out.status == "cancelled":
            status = M.INTERRUPTED        # harness shutdown: resumable
        else:
            status = M.FAILED
            error = error or (out.answer[:300] if out is not None else "no outcome")
        result = self._result(rec, out)
        if status in (M.PAUSED, M.INTERRUPTED):
            self.a.update(aid, status=status, result=result)
            self.event(aid, "agent_status", {"status": status})
            with self.cond:
                self.cond.notify_all()
            return
        try:
            result["artifacts"] = self.collect_artifacts(aid)
        except Exception as e:
            result["notes"] = [*result.get("notes", []), f"artifact collection failed: {e}"]
        if status in (M.CANCELLED, M.TERMINATED):
            self._release_work(rec)          # release claims before the terminal status becomes observable
        self.a.update(aid, status=status, result=result, error=error)
        self.event(aid, "agent_status", {"status": status, "verification": result["verification_status"]})
        self._finish_board_item(rec, status, result)
        if rec.parent_id:
            try:
                head = f"agent {rec.name} ({aid}) {status}"
                self.msg.send(aid, "parent", f"{head}: {result['answer'][:1500]}", kind="result")
            except AgentError:
                pass
        with self.cond:
            self.cond.notify_all()

    def _finish_board_item(self, rec: AgentRecord, status: str, result: dict) -> None:
        sp = (rec.checkpoint or {}).get("spec") or {}
        iid = sp.get("board_item")
        if not iid or sp.get("board_managed"):
            return
        it = self.a.item(iid)
        if it and it["status"] == "claimed" and it["assignee"] == rec.id and status == M.COMPLETED:
            self.board.complete(iid, rec.id, {"answer": result["answer"], "agent": rec.id,
                                              "verification": result["verification_status"]}, ok=True)

    # ------------------------------------------------------------------ wait
    def wait(self, aids: list[str], timeout: float | None = None, caller: str | None = None,
             cancel: threading.Event | None = None) -> dict[str, AgentRecord]:
        """Block until every agent is terminal (or timeout/cancel). A waiting caller does not hold a run slot."""
        deadline = time.monotonic() + timeout if timeout else None
        for a in aids:
            self.record(a)
        held = False
        with self.cond:
            if caller and caller in self.slots:
                self.slots.discard(caller)
                held = True
        try:
            with self.cond:
                while True:
                    recs = {a: self.record(a) for a in aids}
                    if all(r.status in TERMINAL for r in recs.values()):
                        return recs
                    if cancel is not None and cancel.is_set():
                        return recs
                    if deadline is not None and time.monotonic() >= deadline:
                        return recs
                    self.cond.wait(0.1)
        finally:
            if held:
                with self.cond:
                    self.slots.add(caller)

    # ------------------------------------------------------------------ pause / resume / cancel / terminate
    def _subtree(self, aid: str) -> list[AgentRecord]:
        return [self.record(aid)] + self.a.descendants(aid)

    def _stop(self, aid: str, reason: str) -> list[str]:
        affected = []
        for rec in self._subtree(aid):
            if rec.status in TERMINAL:
                continue
            if reason == "pause" and rec.status in (M.PAUSED,):
                continue
            with self.lock:
                self.stop_reason[rec.id] = reason
                ev = self.cancels.get(rec.id)
                running = rec.id in self.cancels
            if ev is not None:
                ev.set()
            if not running:
                final = {"pause": M.PAUSED, "cancel": M.CANCELLED, "terminate": M.TERMINATED}[reason]
                if self.a.cas_status(rec.id, (M.PENDING, M.PAUSED, M.INTERRUPTED, M.RUNNING), final):
                    with self.lock:
                        self.stop_reason.pop(rec.id, None)
                    if final != M.PAUSED:
                        self._release_work(rec)
            elif reason != "pause":
                pass
            affected.append(rec.id)
            self.event(rec.id, "agent_control", {"action": reason})
        self.audit(f"agent_{reason}", aid, "allowed", f"affected {affected}", actor="user")
        with self.cond:
            self.cond.notify_all()
        return affected

    def _release_work(self, rec: AgentRecord) -> None:
        for it in self.a.items(rec.root_id):
            if it["assignee"] == rec.id and it["status"] == "claimed":
                self.a.item_update(it["id"], where_status=("claimed",), status="open", assignee=None)

    def pause(self, aid: str) -> list[str]:
        return self._stop(aid, "pause")

    def cancel(self, aid: str) -> list[str]:
        out = self._stop(aid, "cancel")
        self._after_stop(aid)
        return out

    def terminate(self, aid: str) -> list[str]:
        out = self._stop(aid, "terminate")
        for rec in self._subtree(aid):
            if rec.workspace.get("mode") == "isolated":
                self._discard_ws(rec.id)
        self._after_stop(aid)
        return out

    def _after_stop(self, aid: str) -> None:
        for rec in self._subtree(aid):
            if rec.status in (M.CANCELLED, M.TERMINATED):
                self._release_work(rec)

    def _discard_ws(self, aid: str) -> None:
        try:
            self.workspaces().discard(aid)
        except Exception as e:
            self.audit("agent_workspace_discard", aid, "error", str(e))

    def resume(self, aid: str, cascade: bool = True) -> list[str]:
        """Resume a paused/interrupted agent from its task checkpoint (and, with cascade, its suspended descendants)."""
        started = []
        recs = self._subtree(aid) if cascade else [self.record(aid)]
        for rec in recs:
            if rec.status not in (M.PAUSED, M.INTERRUPTED, M.PENDING):
                continue
            with self.lock:
                self.stop_reason.pop(rec.id, None)
            if self.start(rec.id, resume=bool(rec.task_id)):
                started.append(rec.id)
        self.audit("agent_resume", aid, "allowed", f"started {started}", actor="user")
        return started

    def recover_all(self) -> list[str]:
        """After a crash/restart: resume every interrupted agent (root tasks continue via Harness.resume)."""
        started = []
        for rec in self.a.list(status=M.INTERRUPTED):
            task_row = self.h.store.task(rec.task_id) if rec.task_id else None
            if self.is_implicit(rec):
                # implicit roots (multi_agent / delegating user tasks) are continued through their task
                if task_row is not None and self.h.store.latest_checkpoint(rec.task_id) and rec.task_id not in self.h.running:
                    th = threading.Thread(target=self._resume_task, args=(rec.id, rec.task_id), daemon=True)
                    th.start()
                    started.append(rec.id)
                continue
            if self.start(rec.id, resume=bool(rec.task_id)):
                started.append(rec.id)
        return started

    def _resume_task(self, aid: str, task_id: str) -> None:
        try:
            self.h.resume(task_id)
        except Exception as e:
            self.audit("agent_recover", aid, "error", str(e))

    def shutdown(self, timeout: float = 5.0) -> None:
        self.closing = True
        with self.lock:
            for ev in self.cancels.values():
                ev.set()
            threads = list(self.threads.values())
        with self.cond:
            self.cond.notify_all()
        end = time.monotonic() + timeout
        for t in threads:
            t.join(max(0.0, end - time.monotonic()))

    # ------------------------------------------------------------------ accounting hooks (called by the orchestrator)
    def bind_task(self, aid: str, task_id: str) -> None:
        """The agent's harness task now exists: persist it, and inherit taint from the delegating parent."""
        rec = self.a.get(aid)
        if rec is None:
            return
        self.task_agent[task_id] = aid
        self.a.update(aid, task_id=task_id)
        if rec.parent_id:
            parent = self.a.get(rec.parent_id)
            if parent and parent.task_id and self.h.store.is_tainted(parent.task_id):
                self.h.store.set_tainted(task_id)     # prompt-injection must not launder through a child

    def _exhausted_reason(self, rec: AgentRecord) -> str | None:
        for k in ("tokens", "inferences", "tool_calls"):
            cap = rec.budget.get(k)
            if cap is not None and rec.usage.get(k, 0) >= cap:
                return f"{k} budget ({cap}) exhausted"
        cap = rec.budget.get("wall_s")
        if cap is not None and self.elapsed(rec) >= cap:
            return f"wall-clock budget ({cap:.0f}s) exhausted"
        return None

    def admit_inference(self, aid: str) -> dict:
        """Called before every model call of an agent. Raises BudgetExhausted; returns per-call caps."""
        from .model import BudgetExhausted
        rec = self.record(aid)
        reason = self.exhausted.get(aid) or self._exhausted_reason(rec)
        if reason:
            self.exhausted[aid] = reason
            self.audit("agent_budget_exhausted", aid, "denied", reason)
            raise BudgetExhausted(reason)
        self.a.add_usage(aid, inferences=1)
        rem = rec.remaining("tokens")
        return {"max_tokens": int(rem) if rem is not None else None, "context_tokens": rec.budget.get("context_tokens")}

    def charge_inference(self, aid: str, prompt_tokens: int | None, completion_tokens: int, context_used: int = 0) -> None:
        self.a.add_usage(aid, tokens=int(completion_tokens or 0), prompt_tokens=int(prompt_tokens or 0),
                         max_context=int(context_used or 0))

    def admit_tool(self, aid: str) -> str | None:
        """Returns an error string when the agent's tool-call/wall budget is exhausted, else counts the call."""
        rec = self.record(aid)
        for k in ("tool_calls",):
            cap = rec.budget.get(k)
            if cap is not None and rec.usage.get(k, 0) >= cap:
                self.exhausted[aid] = f"{k} budget ({cap}) exhausted"
                self.audit("agent_budget_exhausted", aid, "denied", self.exhausted[aid])
                return f"agent {k} budget ({cap}) exhausted; finish with what you have"
        cap = rec.budget.get("wall_s")
        if cap is not None and self.elapsed(rec) >= cap:
            self.exhausted[aid] = f"wall-clock budget ({cap:.0f}s) exhausted"
            return "agent wall-clock budget exhausted; finish with what you have"
        self.a.add_usage(aid, tool_calls=1)
        return None

    # ------------------------------------------------------------------ implicit roots (user tasks that delegate)
    def ensure_task_agent(self, task_id: str, session_id: str, objective: str = "", name: str = "root",
                          budget_multiplier: float | None = None) -> AgentRecord:
        """The agent that represents a user-level harness task (created on first delegation)."""
        with self.lock:
            rec = self.a.by_task(task_id)
            if rec is not None:
                if rec.status in (M.INTERRUPTED, M.PENDING, M.PAUSED):
                    self.a.update(rec.id, status=M.RUNNING)
                    rec = self.a.get(rec.id)
                return rec
            L = self.limits
            mult = budget_multiplier or float((self.cfg.agents or {}).get("root_budget_multiplier", 4))
            base = L.default_budget
            budget = {k: (v * mult if k in SUMMED_KEYS else v) for k, v in base.to_dict().items()}
            aid = uuid.uuid4().hex[:12]
            self.a.insert(id=aid, parent_id=None, root_id=aid, depth=0, name=name, objective=objective[:4000],
                          instructions="", capabilities=[], model_role="solver", model=None, tools=None, policy={},
                          budget=budget, usage=M.new_usage(), status=M.RUNNING, task_id=task_id, session_id=session_id,
                          workspace={"mode": "shared", "path": str(self.cfg.workspace_path)},
                          checkpoint={"implicit": True, "spec": {}})
            self.task_agent[task_id] = aid
        self.audit("agent_root", aid, "allowed", f"implicit root for task {task_id}")
        return self.a.get(aid)

    def caller_for(self, task_id: str, session_id: str = "", objective: str = "") -> AgentRecord:
        aid = self.task_agent.get(task_id)
        rec = self.a.get(aid) if aid else self.a.by_task(task_id)
        if rec is None:
            rec = self.ensure_task_agent(task_id, session_id, objective)
        return rec

    def on_task_finished(self, task_id: str, out) -> None:
        """Implicit roots end with their task; explicit agents are finished by the runtime itself."""
        rec = self.a.by_task(task_id)
        if rec is None or not self.is_implicit(rec) or rec.status in TERMINAL:
            return
        ok = out.status in ("completed", "completed_unverified")
        cancelled = out.status == "cancelled"
        # A cancelled user task stays resumable (Harness.resume), so its root agent is suspended, not finished.
        self.a.update(rec.id, status=M.COMPLETED if ok else (M.INTERRUPTED if cancelled else M.FAILED),
                      result=self._result(rec, out), error=None if ok else out.status)
        with self.cond:
            self.cond.notify_all()

    # ------------------------------------------------------------------ messaging passthrough
    def send(self, sender: str, recipient: str, content: str, kind: str = "message", root_id: str | None = None) -> list[int]:
        return self.msg.send(sender, recipient, content, kind, root_id)

    def inbox(self, aid: str, unread_only: bool = True) -> list[dict]:
        return self.msg.inbox(aid, unread_only)

    # ------------------------------------------------------------------ memory
    def remember(self, aid: str, text: str, kind: str = "note") -> int:
        return self.h.store.memory_add(text, kind, {"agent": aid}, "active", scope=f"agent:{aid}", store="working",
                                       confidence=0.6)

    def recall(self, aid: str, query: str, limit: int = 8) -> list[str]:
        return [r["content"] for r in self.h.store.memory_search(query, limit, scope=f"agent:{aid}")]

    # ------------------------------------------------------------------ workspaces / artifacts / integration
    def workspace_path(self, aid: str) -> Path:
        return Path(self.record(aid).workspace.get("path") or self.cfg.workspace_path)

    def collect_artifacts(self, aid: str) -> list[dict]:
        """Register files the agent produced (from its recorded tool calls and the workspace diff) with provenance."""
        rec = self.record(aid)
        root = self.workspace_path(aid).resolve()
        touched: dict[str, dict] = {}
        if rec.task_id:
            for row in self.h.store.task_tool_calls(rec.task_id):
                if row["tool"] not in ("fs_write", "apply_patch", "rollback_file") or row["status"] != "ok":
                    continue
                try:
                    args = json.loads(row["args"] or "{}")
                except json.JSONDecodeError:
                    continue
                paths = [args["path"]] if args.get("path") else []
                if row["tool"] == "apply_patch":
                    import re
                    paths = re.findall(r"^\+\+\+ b/(\S+)", args.get("patch", ""), re.M)
                for p in paths:
                    touched[str(p).replace("\\", "/")] = {"tool": row["tool"], "tool_call_id": row["id"],
                                                          "task_id": rec.task_id}
        if rec.workspace.get("mode") == "isolated":
            try:
                for ch in self.workspaces().changes(aid):
                    touched.setdefault(ch["path"], {"source": "workspace-diff", "status": ch.get("status")})
            except Exception:
                pass
        out = []
        existing = {a["path"]: a for a in self.a.artifacts(agent_id=aid)}
        for rel, prov in sorted(touched.items()):
            p = (root / rel)
            try:
                if root not in p.resolve().parents or not p.is_file():
                    continue
                data = p.read_bytes()
            except OSError:
                continue
            sha = _sha(data)
            if rel in existing and existing[rel]["sha"] == sha:
                out.append({"path": rel, "sha": sha, "id": existing[rel]["id"]})
                continue
            aid_art = self.a.artifact_insert(aid, rec.root_id, rel, sha, "file", {"agent": aid, **prov})
            out.append({"path": rel, "sha": sha, "id": aid_art})
        return out

    def integrate(self, child_id: str, resolve: dict | None = None) -> dict:
        """Merge a finished child's isolated workspace into its parent's (or the base) workspace. `resolve` maps a
        conflicting path to 'mine' (keep the target's version) or 'theirs' (take the child's version)."""
        child = self.record(child_id)
        if child.status not in TERMINAL:
            raise AgentError(f"agent {child_id} is {child.status}; wait for it to finish before integrating")
        if child.workspace.get("mode") != "isolated":
            return {"applied": [], "conflicts": [], "ok": True, "note": "shared workspace: nothing to integrate"}
        parent = self.a.get(child.parent_id) if child.parent_id else None
        target = parent.id if parent and parent.workspace.get("mode") == "isolated" else None
        with self.integrate_lock:
            res = self.workspaces().integrate(child_id, target_agent_id=target)
            res = dict(res)
            resolved = []
            if resolve and res.get("conflicts"):
                target_root = Path(parent.workspace["path"]) if target else self.cfg.workspace_path
                child_root = Path(child.workspace["path"])
                left = []
                for c in res["conflicts"]:
                    choice = resolve.get(c["path"])
                    if choice == "mine":
                        resolved.append({"path": c["path"], "choice": "mine"})
                    elif choice == "theirs":
                        self._copy_over(child_root, target_root, c["path"])
                        resolved.append({"path": c["path"], "choice": "theirs"})
                    else:
                        left.append(c)
                res["conflicts"] = left
                res["applied"] = list(res.get("applied", [])) + [r["path"] for r in resolved if r["choice"] == "theirs"]
                res["ok"] = not left
            res["resolved"] = resolved
        if res.get("applied") and parent and parent.task_id and self._subtree_tainted(child):
            self.h.store.set_tainted(parent.task_id)   # untrusted-content taint must not launder through integration
        self.audit("agent_integrate", child_id, "allowed" if res.get("ok") else "conflict", json.dumps(res)[:500])
        self.event(child_id, "agent_integrated", {"applied": res.get("applied"), "conflicts": res.get("conflicts"),
                                                  "ok": res.get("ok")})
        return res

    def _subtree_tainted(self, rec) -> bool:
        return any(r.task_id and self.h.store.is_tainted(r.task_id) for r in [rec, *self.a.descendants(rec.id)])

    @staticmethod
    def _copy_over(src_root: Path, dst_root: Path, rel: str) -> None:
        sr, dr = src_root.resolve(), dst_root.resolve()
        s, d = (sr / rel).resolve(), (dr / rel).resolve()
        if sr not in s.parents or dr not in d.parents:
            raise AgentError(f"path escapes the workspace: {rel}")
        d.parent.mkdir(parents=True, exist_ok=True)
        d.write_bytes(s.read_bytes())

    def read_agent_file(self, aid: str, rel: str, max_bytes: int = 200_000) -> str:
        root = self.workspace_path(aid).resolve()
        p = (root / rel).resolve()
        if root not in p.parents or not p.is_file():
            raise AgentError(f"no such file in agent {aid}'s workspace: {rel}")
        return p.read_bytes()[:max_bytes].decode("utf-8", errors="replace")

    # ------------------------------------------------------------------ views
    def summary(self, rec: AgentRecord, with_result: bool = False) -> dict:
        d = {"id": rec.id, "parent_id": rec.parent_id, "root_id": rec.root_id, "depth": rec.depth, "name": rec.name,
             "status": rec.status, "objective": rec.objective[:300], "model_role": rec.model_role, "model": rec.model,
             "capabilities": rec.capabilities, "budget": rec.budget, "usage": rec.usage,
             "workspace": rec.workspace.get("mode"), "task_id": rec.task_id, "session_id": rec.session_id,
             "error": rec.error, "updated": rec.updated, "created": rec.created}
        if rec.result:
            d["verification_status"] = rec.result.get("verification_status")
            d["answer"] = (rec.result.get("answer") or "")[:300]
            if with_result:
                d["result"] = rec.result
        return d

    def tree(self, root_id: str) -> dict | None:
        recs = self.a.list(root=root_id)
        by_parent: dict[str | None, list] = {}
        for r in recs:
            by_parent.setdefault(r.parent_id, []).append(r)

        def build(r: AgentRecord) -> dict:
            return {**self.summary(r), "children": [build(c) for c in by_parent.get(r.id, [])]}
        root = next((r for r in recs if r.id == root_id), None)
        return build(root) if root else None

    def roots(self) -> list[AgentRecord]:
        return [r for r in self.a.list() if r.parent_id is None]
