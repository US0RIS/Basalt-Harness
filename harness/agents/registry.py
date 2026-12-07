"""Capability registration and discovery. Agents advertise capabilities when spawned (or later); parents query."""
from __future__ import annotations

import re

from .model import AgentError, TERMINAL


def _norm(c: str) -> str:
    return re.sub(r"\s+", "-", str(c).strip().lower())


class CapabilityRegistry:
    def __init__(self, astore):
        self.a = astore

    def register(self, agent_id: str, capabilities: list[str]) -> list[str]:
        rec = self.a.get(agent_id)
        if rec is None:
            raise AgentError(f"unknown agent {agent_id!r}")
        caps = sorted({_norm(c) for c in list(rec.capabilities) + list(capabilities) if str(c).strip()})
        self.a.update(agent_id, capabilities=caps)
        return caps

    def discover(self, root_id: str, capability: str = "", query: str = "", live_only: bool = True) -> list[dict]:
        """Agents in a tree matching an exact capability and/or free-text query (words vs capabilities/name/objective)."""
        cap = _norm(capability) if capability else ""
        words = set(re.findall(r"[a-z0-9]{3,}", (query or "").lower()))
        out = []
        for r in self.a.list(root=root_id):
            if live_only and r.status in TERMINAL:
                continue
            score = 0
            if cap:
                if cap not in r.capabilities:
                    continue
                score += 10
            if words:
                doc = set(re.findall(r"[a-z0-9]{3,}", " ".join(r.capabilities + [r.name, r.objective]).lower()))
                score += len(words & doc)
                if not score:
                    continue
            out.append((score, {"id": r.id, "name": r.name, "capabilities": r.capabilities, "status": r.status,
                                "model_role": r.model_role, "model": r.model, "depth": r.depth, "parent_id": r.parent_id}))
        out.sort(key=lambda x: -x[0])
        return [d for _, d in out]
