"""Persisted per-agent mailboxes. Messages survive restarts; read state is per recipient."""
from __future__ import annotations

from .model import AgentError, TERMINAL

KINDS = ("message", "result", "question", "instruction", "status")
MAX_CONTENT = 20_000


class Messaging:
    def __init__(self, astore):
        self.a = astore

    def send(self, sender: str, recipient: str, content: str, kind: str = "message", root_id: str | None = None) -> list[int]:
        """recipient: an agent id | 'parent' | 'children' | 'siblings' | 'broadcast' (everyone else in the tree) | 'user'.
        Returns the ids of the delivered messages (one per recipient)."""
        content = str(content or "")[:MAX_CONTENT]
        if not content.strip():
            raise AgentError("message content is empty")
        if kind not in KINDS:
            raise AgentError(f"message kind must be one of {KINDS}")
        src = self.a.get(sender) if sender not in ("user", "system") else None
        if sender not in ("user", "system") and src is None:
            raise AgentError(f"unknown sender agent {sender!r}")
        targets: list[str] = []
        if recipient == "user":
            root = src.root_id if src else root_id
            if not root:
                raise AgentError("root_id required for a message to the user")
            return [self.a.add_message(root, sender, "user", kind, content)]
        if recipient == "parent":
            if not src or not src.parent_id:
                raise AgentError("this agent has no parent; use recipient 'user' to address the user")
            targets = [src.parent_id]
        elif recipient == "children":
            if not src:
                raise AgentError("'children' needs an agent sender")
            targets = [c.id for c in self.a.children(src.id)]
        elif recipient == "siblings":
            if not src or not src.parent_id:
                raise AgentError("this agent has no siblings")
            targets = [c.id for c in self.a.children(src.parent_id) if c.id != src.id]
        elif recipient == "broadcast":
            root = src.root_id if src else root_id
            if not root:
                raise AgentError("root_id required for broadcast from the user")
            targets = [r.id for r in self.a.list(root=root) if r.id != sender and r.status not in TERMINAL]
        else:
            dst = self.a.get(recipient)
            if dst is None:
                raise AgentError(f"unknown recipient agent {recipient!r}")
            if src and dst.root_id != src.root_id:
                raise AgentError("agents can only message agents in their own tree")
            targets = [dst.id]
        out = []
        for t in targets:
            rec = self.a.get(t)
            if rec is not None:
                out.append(self.a.add_message(rec.root_id, sender, t, kind, content))
        return out

    def inbox(self, agent_id: str, unread_only: bool = True, mark_read: bool = True) -> list[dict]:
        msgs = self.a.messages(recipient=agent_id, unread_only=unread_only)
        if mark_read:
            self.a.mark_read([m["id"] for m in msgs])
        return msgs

    def thread(self, agent_id: str) -> list[dict]:
        """Everything sent to or from an agent (for the API/dashboard)."""
        got = self.a.messages(recipient=agent_id)
        sent = self.a.messages(sender=agent_id)
        return sorted({m["id"]: m for m in got + sent}.values(), key=lambda m: m["id"])
