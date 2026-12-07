"""Shared task board with dependency graph, claim/assign/reassign and work stealing.

Item status: open (unassigned) -> claimed (assignee set) -> done | failed. `ready` = open and every dependency done.
All transitions are atomic compare-and-set updates, so two agents can never both hold the same item.
"""
from __future__ import annotations

import time

from .model import AgentError, TERMINAL

DONE, FAILED, OPEN, CLAIMED = "done", "failed", "open", "claimed"


class Board:
    def __init__(self, astore, stall_s: float = 300.0):
        self.a = astore
        self.stall_s = stall_s

    # ------------------------------------------------------------------ graph
    def _check_dag(self, root: str, extra: dict | None = None) -> None:
        from ..jobs import validate_dag
        nodes = {i["id"]: {"id": i["id"], "deps": i["deps"]} for i in self.a.items(root)}
        for k, v in (extra or {}).items():
            nodes[k] = v
        try:
            validate_dag(list(nodes.values()))        # raises ValueError / CycleError
        except ValueError as e:
            raise AgentError(f"invalid dependency graph: {e}") from e

    def post(self, root: str, title: str, detail: str = "", deps: list[str] | None = None, created_by: str = "user",
             assignee: str | None = None, item_id: str | None = None) -> dict:
        deps = list(dict.fromkeys(deps or []))
        if not str(title).strip():
            raise AgentError("board item needs a title")
        known = {i["id"] for i in self.a.items(root)}
        missing = [d for d in deps if d not in known]
        if missing:
            raise AgentError(f"unknown dependencies: {missing}")
        iid = item_id or None
        if iid and iid in known:
            raise AgentError(f"board item {iid} already exists")
        tmp = iid or "__new__"
        self._check_dag(root, {tmp: {"id": tmp, "deps": deps}})
        fields = dict(root_id=root, title=title[:300], detail=detail[:20000], deps=deps, status=OPEN, assignee=None,
                      created_by=created_by, attempts=0)
        if iid:
            fields["id"] = iid
        new = self.a.item_insert(**fields)
        if assignee:
            self.assign(new, assignee, created_by)
        return self.a.item(new)

    def set_deps(self, item_id: str, deps: list[str]) -> dict:
        it = self._get(item_id)
        deps = list(dict.fromkeys(deps))
        if item_id in deps:
            raise AgentError("an item cannot depend on itself")
        self._check_dag(it["root_id"], {item_id: {"id": item_id, "deps": deps}})
        self.a.item_update(item_id, deps=deps)
        return self.a.item(item_id)

    def _get(self, item_id: str) -> dict:
        it = self.a.item(item_id)
        if it is None:
            raise AgentError(f"unknown board item {item_id!r}")
        return it

    def list(self, root: str) -> list[dict]:
        items = self.a.items(root)
        done = {i["id"] for i in items if i["status"] == DONE}
        for i in items:
            i["ready"] = i["status"] == OPEN and set(i["deps"]) <= done
            i["blocked_by"] = [d for d in i["deps"] if d not in done]
        return items

    def ready(self, root: str) -> list[dict]:
        return [i for i in self.list(root) if i["ready"]]

    # ------------------------------------------------------------------ claim / assign
    def claim(self, root: str, agent_id: str, item_id: str | None = None) -> dict | None:
        """Claim a specific ready item, or the oldest ready unassigned one. Returns the item or None."""
        for it in self.ready(root):
            if item_id and it["id"] != item_id:
                continue
            if self.a.item_update(it["id"], where_status=(OPEN,), status=CLAIMED, assignee=agent_id,
                                  attempts=it["attempts"] + 1):
                return self.a.item(it["id"])
            if item_id:
                return None
        if item_id:
            it = self._get(item_id)
            why = "not ready (dependencies unfinished)" if it["status"] == OPEN else f"is {it['status']}"
            raise AgentError(f"cannot claim {item_id}: {why}")
        return None

    def assign(self, item_id: str, agent_id: str, by: str = "user") -> dict:
        it = self._get(item_id)
        if it["status"] != OPEN:
            raise AgentError(f"item {item_id} is {it['status']}; use reassign")
        if self.a.get(agent_id) is None:
            raise AgentError(f"unknown agent {agent_id!r}")
        if not self.a.item_update(item_id, where_status=(OPEN,), status=CLAIMED, assignee=agent_id,
                                  attempts=it["attempts"] + 1):
            raise AgentError(f"item {item_id} changed concurrently")
        return self.a.item(item_id)

    def reassign(self, item_id: str, agent_id: str, by: str = "user") -> dict:
        it = self._get(item_id)
        if it["status"] == DONE:
            raise AgentError("a finished item cannot be reassigned")
        if self.a.get(agent_id) is None:
            raise AgentError(f"unknown agent {agent_id!r}")
        self.a.item_update(item_id, status=CLAIMED, assignee=agent_id, attempts=it["attempts"] + 1)
        return self.a.item(item_id)

    def release(self, item_id: str, agent_id: str) -> bool:
        it = self._get(item_id)
        if it["assignee"] != agent_id or it["status"] != CLAIMED:
            return False
        return self.a.item_update(item_id, where_status=(CLAIMED,), status=OPEN, assignee=None)

    def complete(self, item_id: str, agent_id: str, result: dict | str, ok: bool = True) -> dict:
        it = self._get(item_id)
        if it["status"] != CLAIMED or it["assignee"] != agent_id:
            raise AgentError(f"item {item_id} is not claimed by {agent_id} (status {it['status']}, "
                             f"assignee {it['assignee']})")
        res = result if isinstance(result, dict) else {"answer": str(result)}
        if not self.a.item_update(item_id, where_status=(CLAIMED,), status=DONE if ok else FAILED, result=res):
            raise AgentError(f"item {item_id} changed concurrently")
        return self.a.item(item_id)

    # ------------------------------------------------------------------ work stealing
    def steal(self, root: str, agent_id: str, now: float | None = None) -> dict | None:
        """An idle agent takes work: first a ready unassigned item; otherwise an item held by an agent that failed /
        was cancelled / is stalled (paused or silent longer than stall_s). Returns the item taken, or None."""
        got = self.claim(root, agent_id)
        if got:
            got["stolen_from"] = None
            return got
        now = now or time.time()
        items = self.list(root)
        done = {i["id"] for i in items if i["status"] == DONE}
        for it in items:
            if it["status"] != CLAIMED or it["assignee"] in (None, agent_id) or not set(it["deps"]) <= done:
                continue
            holder = self.a.get(it["assignee"])
            dead = holder is None or holder.status in TERMINAL - {"completed"}
            finished_without_result = holder is not None and holder.status == "completed"
            stalled = holder is not None and holder.status in ("paused", "interrupted") or (
                holder is not None and holder.status == "running" and now - holder.updated > self.stall_s)
            if dead or stalled or finished_without_result:
                prev = it["assignee"]
                if self.a.item_update(it["id"], where_status=(CLAIMED,), assignee=agent_id, attempts=it["attempts"] + 1):
                    taken = self.a.item(it["id"])
                    taken["stolen_from"] = prev
                    return taken
        return None

    def context_for(self, item_id: str) -> str:
        """Dependency results for the agent working on `item_id`."""
        it = self._get(item_id)
        parts = []
        for d in it["deps"]:
            dep = self.a.item(d)
            if dep and dep["result"]:
                parts.append(f"### {dep['title']} ({d}) -> {dep['status']}\n{str(dep['result'].get('answer', dep['result']))[:6000]}")
        return "\n\n".join(parts)
