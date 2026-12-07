"""Agent data model: specs, records, budgets, limits and the status machine."""
from __future__ import annotations

import json
import time
from dataclasses import asdict, dataclass, field
from typing import Any

PENDING, RUNNING, PAUSED = "pending", "running", "paused"
COMPLETED, FAILED, CANCELLED, TERMINATED = "completed", "failed", "cancelled", "terminated"
BUDGET_EXHAUSTED, INTERRUPTED = "budget_exhausted", "interrupted"
STATUSES = (PENDING, RUNNING, PAUSED, COMPLETED, FAILED, CANCELLED, TERMINATED, BUDGET_EXHAUSTED, INTERRUPTED)
# Finished for good (cannot resume). paused/interrupted are suspended, not terminal.
TERMINAL = frozenset({COMPLETED, FAILED, CANCELLED, TERMINATED, BUDGET_EXHAUSTED})
LIVE = frozenset({PENDING, RUNNING, PAUSED, INTERRUPTED})

BUDGET_KEYS = ("tokens", "wall_s", "tool_calls", "inferences", "context_tokens")
# Dimensions that add up across children (carved from the parent's remaining budget). wall_s and context_tokens are
# ceilings: children run concurrently, so they may each use up to the parent's remaining wall time / context cap.
SUMMED_KEYS = ("tokens", "tool_calls", "inferences")


class AgentError(Exception):
    """Raised for refused operations; the message is shown to the model/user verbatim."""


from ..adapters import BackendError  # noqa: E402


class BudgetExhausted(BackendError):
    """An agent's own budget ran out. Subclasses BackendError so the orchestrator's existing handlers end the task cleanly."""

    def __init__(self, reason: str):
        super().__init__("context", f"agent budget exhausted: {reason}")
        self.reason = reason


@dataclass
class AgentBudget:
    tokens: int | None = None            # generated (completion) tokens across all of the agent's inferences
    wall_s: float | None = None          # wall-clock seconds the agent may spend running
    tool_calls: int | None = None
    inferences: int | None = None
    context_tokens: int | None = None    # per-agent num_ctx cap (prompt window), enforced by the context manager

    def to_dict(self) -> dict:
        return {k: getattr(self, k) for k in BUDGET_KEYS if getattr(self, k) is not None}

    @classmethod
    def from_dict(cls, d: dict | None) -> "AgentBudget":
        d = d or {}
        return cls(**{k: d[k] for k in BUDGET_KEYS if d.get(k) is not None})


@dataclass
class AgentLimits:
    enabled: bool = True
    max_depth: int = 3
    max_children: int = 6
    max_total: int = 24
    max_running: int = 4
    autonomous_delegation: bool = True
    verify_results: bool = True
    workspace: str = "isolated"
    delegation_min_difficulty: float = 0.3
    default_budget: AgentBudget = field(default_factory=lambda: AgentBudget(60000, 1800, 40, 30))

    @classmethod
    def from_config(cls, cfg: dict) -> "AgentLimits":
        c = dict(cfg or {})
        d = cls()
        for k in ("enabled", "max_depth", "max_children", "max_total", "max_running", "autonomous_delegation",
                  "verify_results", "workspace", "delegation_min_difficulty"):
            if k in c:
                setattr(d, k, c[k])
        if "default_budget" in c:
            d.default_budget = AgentBudget.from_dict(c["default_budget"])
        return d


@dataclass
class AgentSpec:
    objective: str
    instructions: str = ""
    parent_id: str | None = None
    name: str = ""
    model_role: str = "solver"
    model: str | None = None
    tools: list[str] | None = None            # allowlist; None = inherit from parent / harness defaults
    budget: AgentBudget | None = None
    workspace: str | None = None              # "shared" | "isolated" | None = config default
    mode: str = "background"                  # sync | background (how spawn() executes it)
    capabilities: list[str] = field(default_factory=list)
    policy: dict = field(default_factory=dict)  # per-agent action policy; can only tighten the harness policy
    task_mode: str = "tools"                  # harness mode the agent runs in (tools|software|research|verify_first)
    criteria: list[str] = field(default_factory=list)   # acceptance criteria (frozen objective for the verifier)
    board_item: str | None = None             # board item this agent was spawned to work on
    board_managed: bool = False               # a coordinator completes the item (after integrating the work)
    profile: str | None = None


@dataclass
class AgentRecord:
    id: str
    parent_id: str | None
    root_id: str
    depth: int
    name: str
    objective: str
    instructions: str
    capabilities: list
    model_role: str
    model: str | None
    tools: list | None
    policy: dict
    budget: dict
    usage: dict
    status: str
    task_id: str | None
    session_id: str | None
    workspace: dict
    result: dict | None
    error: str | None
    created: float
    updated: float
    checkpoint: dict | None = None

    @classmethod
    def from_row(cls, r) -> "AgentRecord":
        j = lambda k, dflt: (json.loads(r[k]) if r[k] else dflt)  # noqa: E731
        return cls(r["id"], r["parent_id"], r["root_id"], r["depth"] or 0, r["name"] or "", r["objective"] or "",
                   r["instructions"] or "", j("capabilities", []), r["model_role"] or "solver", r["model"], j("tools", None),
                   j("policy", {}), j("budget", {}), j("usage", {}), r["status"], r["task_id"], r["session_id"],
                   j("workspace", {}), j("result", None), r["error"], r["created"], r["updated"], j("checkpoint", None))

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @property
    def terminal(self) -> bool:
        return self.status in TERMINAL

    def remaining(self, key: str):
        cap = self.budget.get(key)
        if cap is None:
            return None
        return max(0, cap - float(self.usage.get(key, 0)))


def new_usage() -> dict:
    return {"tokens": 0, "prompt_tokens": 0, "tool_calls": 0, "inferences": 0, "wall_s": 0.0, "max_context": 0}


def now() -> float:
    return time.time()
