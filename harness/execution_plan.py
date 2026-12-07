"""Validate bounded, advisory execution plans separately from frozen verification plans."""
from __future__ import annotations

import re

MAX_STEPS = 8
PLAN_SCHEMA = {"type": "object", "properties": {"nodes": {"type": "array", "minItems": 1, "maxItems": MAX_STEPS,
    "items": {"type": "object", "properties": {"id": {"type": "string"}, "objective": {"type": "string"},
              "depends_on": {"type": "array", "items": {"type": "string"}}, "evidence": {"type": "string"}},
              "required": ["id", "objective", "depends_on", "evidence"]}}}, "required": ["nodes"]}
SYSTEM = """Decompose the objective into a bounded execution plan of 1–8 steps. Return JSON {"nodes":[{"id":"step1","objective":"...","depends_on":[],"evidence":"..."}]}.
Preserve every original requirement and dependency. Describe the evidence needed to decide each step is complete. Do not solve the request, change requirements, grant permissions, or invent observed evidence. IDs must be unique; dependencies must refer to other step IDs. Acyclic dependencies only."""


def validate(data):
    """Return a dependency-ordered plan or raise ValueError; never silently drop steps."""
    if not isinstance(data, dict) or not isinstance(data.get("nodes"), list) or not 1 <= len(data["nodes"]) <= MAX_STEPS:
        raise ValueError("expected 1–8 plan nodes")
    by_id = {}
    for node in data["nodes"]:
        if not isinstance(node, dict):
            raise ValueError("invalid plan node")
        ident, objective, deps, evidence = (node.get(k) for k in ("id", "objective", "depends_on", "evidence"))
        if not isinstance(ident, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,31}", ident) or ident in by_id:
            raise ValueError("invalid or duplicate step ID")
        if not all(isinstance(t, str) and 0 < len(t.strip()) <= 1000 for t in (objective, evidence)):
            raise ValueError("missing or oversized objective/evidence")
        if not isinstance(deps, list) or len(deps) > MAX_STEPS or any(not isinstance(d, str) for d in deps) or len(deps) != len(set(deps)) or ident in deps:
            raise ValueError("invalid dependencies")
        by_id[ident] = {"id": ident, "objective": objective, "depends_on": deps, "evidence": evidence}
    if any(d not in by_id for node in by_id.values() for d in node["depends_on"]):
        raise ValueError("dependency references unknown step")
    ordered, done = [], set()
    while len(done) < len(by_id):
        ready = [n for i, n in by_id.items() if i not in done and set(n["depends_on"]) <= done]
        if not ready:
            raise ValueError("cyclic dependencies")
        ordered.extend(ready)
        done.update(n["id"] for n in ready)
    return {"nodes": ordered, "status": "planned"}
