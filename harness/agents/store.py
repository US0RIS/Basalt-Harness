"""Persistence helpers for agents over the main Store (migration 3 tables)."""
from __future__ import annotations

import json
import time
import uuid
from typing import Any

from .model import AgentRecord

JSON_COLS = {"capabilities", "tools", "policy", "budget", "usage", "workspace", "result", "checkpoint"}
ITEM_JSON = {"deps", "result"}


def _enc(k: str, v: Any, cols: set) -> Any:
    return json.dumps(v, default=str) if k in cols and v is not None else v


class AgentStore:
    def __init__(self, store):
        self.s = store

    @property
    def lock(self):
        return self.s.lock

    @property
    def db(self):
        return self.s.db

    # ------------------------------------------------------------------ agents
    def insert(self, **f) -> str:
        aid = f.setdefault("id", uuid.uuid4().hex[:12])
        t = time.time()
        f.setdefault("created", t)
        f.setdefault("updated", t)
        cols = list(f)
        with self.lock:
            self.db.execute(f"INSERT INTO agents({','.join(cols)}) VALUES({','.join('?' * len(cols))})",
                            [_enc(k, f[k], JSON_COLS) for k in cols])
        return aid

    def update(self, aid: str, **f) -> None:
        f["updated"] = time.time()
        with self.lock:
            self.db.execute(f"UPDATE agents SET {', '.join(f'{k}=?' for k in f)} WHERE id=?",
                            [*(_enc(k, v, JSON_COLS) for k, v in f.items()), aid])

    def cas_status(self, aid: str, allowed: tuple | set, new: str, **f) -> bool:
        """Atomic status transition: only if the current status is in `allowed`."""
        f["status"] = new
        f["updated"] = time.time()
        marks = ",".join("?" * len(allowed))
        with self.lock:
            n = self.db.execute(f"UPDATE agents SET {', '.join(f'{k}=?' for k in f)} WHERE id=? AND status IN ({marks})",
                                [*(_enc(k, v, JSON_COLS) for k, v in f.items()), aid, *allowed]).rowcount
        return n > 0

    def get(self, aid: str) -> AgentRecord | None:
        with self.lock:
            r = self.db.execute("SELECT * FROM agents WHERE id=?", (aid,)).fetchone()
        return AgentRecord.from_row(r) if r else None

    def list(self, root: str | None = None, parent: str | None = None, status: str | None = None,
             limit: int = 500) -> list[AgentRecord]:
        q, a = "SELECT * FROM agents WHERE 1=1", []
        if root:
            q += " AND root_id=?"
            a.append(root)
        if parent:
            q += " AND parent_id=?"
            a.append(parent)
        if status:
            q += " AND status=?"
            a.append(status)
        with self.lock:
            rows = self.db.execute(q + " ORDER BY created, rowid LIMIT ?", (*a, limit)).fetchall()
        return [AgentRecord.from_row(r) for r in rows]

    def children(self, aid: str) -> list[AgentRecord]:
        return self.list(parent=aid)

    def descendants(self, aid: str) -> list[AgentRecord]:
        out, stack = [], [aid]
        while stack:
            for c in self.children(stack.pop()):
                out.append(c)
                stack.append(c.id)
        return out

    def count(self, root: str | None = None, parent: str | None = None) -> int:
        q, a = "SELECT COUNT(*) FROM agents WHERE 1=1", []
        if root:
            q += " AND root_id=?"
            a.append(root)
        if parent:
            q += " AND parent_id=?"
            a.append(parent)
        with self.lock:
            return self.db.execute(q, a).fetchone()[0]

    def by_task(self, task_id: str) -> AgentRecord | None:
        with self.lock:
            r = self.db.execute("SELECT * FROM agents WHERE task_id=? ORDER BY created DESC LIMIT 1", (task_id,)).fetchone()
        return AgentRecord.from_row(r) if r else None

    def add_usage(self, aid: str, **delta) -> dict:
        """Atomic read-modify-write of the usage counters (persisted on every call)."""
        with self.lock:
            r = self.db.execute("SELECT usage FROM agents WHERE id=?", (aid,)).fetchone()
            u = json.loads(r["usage"]) if r and r["usage"] else {}
            for k, v in delta.items():
                if k == "max_context":
                    u[k] = max(u.get(k, 0), v)
                else:
                    u[k] = u.get(k, 0) + v
            self.db.execute("UPDATE agents SET usage=?, updated=? WHERE id=?", (json.dumps(u), time.time(), aid))
        return u

    # ------------------------------------------------------------------ messages
    def add_message(self, root_id: str, sender: str, recipient: str, kind: str, content: str) -> int:
        with self.lock:
            cur = self.db.execute("INSERT INTO agent_messages(root_id,sender,recipient,kind,content,ts) VALUES(?,?,?,?,?,?)",
                                  (root_id, sender, recipient, kind, content, time.time()))
        return cur.lastrowid

    def messages(self, recipient: str | None = None, root: str | None = None, unread_only: bool = False,
                 sender: str | None = None, limit: int = 500) -> list[dict]:
        q, a = "SELECT * FROM agent_messages WHERE 1=1", []
        for col, v in (("recipient", recipient), ("root_id", root), ("sender", sender)):
            if v:
                q += f" AND {col}=?"
                a.append(v)
        if unread_only:
            q += " AND read_at IS NULL"
        with self.lock:
            rows = self.db.execute(q + " ORDER BY id LIMIT ?", (*a, limit)).fetchall()
        return [dict(r) for r in rows]

    def mark_read(self, ids: list[int]) -> None:
        if not ids:
            return
        with self.lock:
            self.db.execute(f"UPDATE agent_messages SET read_at=? WHERE id IN ({','.join('?' * len(ids))})",
                            (time.time(), *ids))

    # ------------------------------------------------------------------ board
    def item_insert(self, **f) -> str:
        iid = f.setdefault("id", uuid.uuid4().hex[:10])
        t = time.time()
        f.setdefault("created", t)
        f.setdefault("updated", t)
        cols = list(f)
        with self.lock:
            self.db.execute(f"INSERT INTO board_items({','.join(cols)}) VALUES({','.join('?' * len(cols))})",
                            [_enc(k, f[k], ITEM_JSON) for k in cols])
        return iid

    def item_update(self, iid: str, where_status: tuple | None = None, **f) -> bool:
        f["updated"] = time.time()
        q = f"UPDATE board_items SET {', '.join(f'{k}=?' for k in f)} WHERE id=?"
        a = [*(_enc(k, v, ITEM_JSON) for k, v in f.items()), iid]
        if where_status:
            q += f" AND status IN ({','.join('?' * len(where_status))})"
            a += list(where_status)
        with self.lock:
            return self.db.execute(q, a).rowcount > 0

    def item(self, iid: str) -> dict | None:
        with self.lock:
            r = self.db.execute("SELECT * FROM board_items WHERE id=?", (iid,)).fetchone()
        return self._item(r) if r else None

    def items(self, root: str) -> list[dict]:
        with self.lock:
            rows = self.db.execute("SELECT * FROM board_items WHERE root_id=? ORDER BY created, rowid", (root,)).fetchall()
        return [self._item(r) for r in rows]

    @staticmethod
    def _item(r) -> dict:
        d = dict(r)
        d["deps"] = json.loads(d["deps"]) if d.get("deps") else []
        d["result"] = json.loads(d["result"]) if d.get("result") else None
        return d

    # ------------------------------------------------------------------ artifacts
    def artifact_insert(self, agent_id: str, root_id: str, path: str, sha: str, kind: str, provenance: dict) -> str:
        aid = uuid.uuid4().hex[:12]
        with self.lock:
            self.db.execute("INSERT INTO agent_artifacts(id,agent_id,root_id,path,sha,kind,provenance,created) "
                            "VALUES(?,?,?,?,?,?,?,?)", (aid, agent_id, root_id, path, sha, kind, json.dumps(provenance), time.time()))
        return aid

    def artifacts(self, agent_id: str | None = None, root: str | None = None) -> list[dict]:
        q, a = "SELECT * FROM agent_artifacts WHERE 1=1", []
        if agent_id:
            q += " AND agent_id=?"
            a.append(agent_id)
        if root:
            q += " AND root_id=?"
            a.append(root)
        with self.lock:
            rows = self.db.execute(q + " ORDER BY created, rowid", a).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["provenance"] = json.loads(d["provenance"] or "{}")
            out.append(d)
        return out
