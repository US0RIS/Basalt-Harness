"""The authoritative structured state of a task. Persisted in every checkpoint; the working-state summary
shown to the model and the final rendering are both derived from it."""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from typing import Any

from .adapters import ToolCall


@dataclass
class TaskState:
    task_id: str
    session_id: str
    request: str
    mode: str
    profile: str
    contract: dict = field(default_factory=dict)
    contract_version: int = 0
    operator_acceptance: list = field(default_factory=list)
    plan: dict | None = None
    plan_validation: dict | None = None
    execution_plan: dict | None = None                 # advisory dependency-ordered steps; never a substitute for the original objective
    variables: dict = field(default_factory=dict)
    assumptions: list = field(default_factory=list)
    notes: list = field(default_factory=list)
    solution: Any = None
    solution_version: int = 0
    candidates: list = field(default_factory=list)       # [{version, solution, answer, status, failures}]
    files_read: list = field(default_factory=list)
    written_files: dict = field(default_factory=dict)    # path -> sha256 at write time (for stale-state detection)
    code_changes: list = field(default_factory=list)     # exact-diff artifact handles and before/after content hashes
    strategies_used: list = field(default_factory=list)
    active_tools: list = field(default_factory=list)
    loop: list = field(default_factory=list)              # serialized loop items
    budget: dict = field(default_factory=dict)
    cand_version: int = 0
    phase: str = "start"
    app_instructions: str = ""
    history: list = field(default_factory=list)
    ledger: dict = field(default_factory=dict)            # TaskLedger.to_dict(): canonical facts kept outside model context
    error_fingerprints: dict = field(default_factory=dict)  # fingerprint -> {count, tool, error, blocked}: deterministic-failure guard
    progress: dict = field(default_factory=dict)          # last evidence-backed progress snapshot (durable.progress)

    def to_dict(self) -> dict:
        return json.loads(json.dumps(asdict(self), default=_ser))

    @classmethod
    def from_dict(cls, d: dict) -> "TaskState":
        known = {f for f in cls.__dataclass_fields__}
        st = cls(**{k: v for k, v in d.items() if k in known})
        return st

    def working_summary(self, limit: int = 6000) -> str:
        """Compact authoritative state the model sees each turn (never dropped from context)."""
        parts = []
        if self.variables:
            parts.append("variables: " + json.dumps(self.variables)[:2000])
        if self.assumptions:
            parts.append("assumptions: " + "; ".join(map(str, self.assumptions))[:1000])
        if self.candidates:
            last = self.candidates[-1]
            parts.append(f"last candidate v{last['version']}: verification={last['status']}"
                         + (f"; failing: {'; '.join(last['failures'][:5])}" if last.get("failures") else ""))
        if self.notes:
            parts.append("notes: " + " | ".join(map(str, self.notes[-5:])))
        if not parts:
            return ""
        header = "WORKING STATE (authoritative, maintained by the harness; update it with update_state):\nFull durable state is available via context_read(id=state); this is a selective summary.\n"
        return header + "\n".join(parts)[:max(0, limit-len(header))]


def _ser(o):
    if isinstance(o, ToolCall):
        return {"__toolcall__": True, "id": o.id, "name": o.name, "arguments": o.arguments, "raw": o.raw,
                "parse_error": o.parse_error}
    return str(o)


def serialize_message(m: dict) -> dict:
    d = dict(m)
    if d.get("tool_calls"):
        d["tool_calls"] = [_ser(t) for t in d["tool_calls"]]
    return d


def deserialize_message(d: dict) -> dict:
    m = dict(d)
    if m.get("tool_calls"):
        m["tool_calls"] = [ToolCall(t["id"], t["name"], t.get("arguments"), t.get("raw", ""), t.get("parse_error"))
                           for t in m["tool_calls"]]
    return m


import re as _re
import time as _time

_NUM_RE = _re.compile(r"(?<![\w.])[-+]?\d[\d,_]*(?:\.\d+)?\s?(?:%|[A-Za-z]{1,6}\b)?")
_SECURITY_RE = _re.compile(r"\b(secret|credential|password|token|api[ _-]?key|permission|sandbox|never|must not|do not|forbidden|read-only|exfiltrat|private)\b", _re.I)


class TaskLedger:
    """Canonical task facts kept OUTSIDE the model context and re-injected verbatim after every compaction.

    Sections keep exact original text (never paraphrased or truncated) except the two growth-prone logs
    (verification_failures, rejected), which render the newest entries. The objective is set once and never replaced.
    """
    SECTIONS = ("constraints", "requirements", "decisions", "unresolved", "verification_failures", "rejected",
                "key_numbers", "security", "code_changes")
    KEEP_NEWEST = {"verification_failures": 12, "rejected": 12}
    TITLES = {"constraints": "Exact constraints", "requirements": "Requirements / deliverables", "decisions": "Decisions",
              "unresolved": "Unresolved questions", "verification_failures": "Verification failures",
              "rejected": "Rejected approaches (with reasons)", "key_numbers": "Key numbers",
              "security": "Security restrictions", "code_changes": "Code changes (exact diffs in artifacts)"}

    def __init__(self, d: dict | None = None):
        d = d or {}
        self.objective: str = d.get("objective", "")
        self.data: dict[str, list] = {k: list(d.get("data", {}).get(k, [])) for k in self.SECTIONS}
        self.spans: dict[str, dict] = dict(d.get("spans", {}))        # handle -> {ids, sha, chars, level, ts}
        self.recovered: dict[str, int] = dict(d.get("recovered", {}))  # handle -> times auto-recovered

    def add(self, section: str, text) -> bool:
        text = (text if isinstance(text, str) else json.dumps(text, default=str, ensure_ascii=False)).strip()
        if section not in self.data or not text or text in self.data[section]:
            return False
        self.data[section].append(text)
        return True

    def resolve(self, text: str) -> None:
        if text in self.data["unresolved"]:
            self.data["unresolved"].remove(text)

    def set_objective(self, text: str) -> None:
        if not self.objective and text:
            self.objective = text   # the original objective is immutable

    def sync(self, state: "TaskState", facts: list | None = None) -> "TaskLedger":
        """Fold harness state into the ledger (cheap, idempotent, order-stable)."""
        self.set_objective(state.request)
        c = state.contract or {}
        for t in c.get("hard_constraints") or []:
            self.add("constraints", t)
            if _SECURITY_RE.search(str(t)):
                self.add("security", t)
        for t in (c.get("deliverables") or []) + (c.get("acceptance_tests") or []):
            self.add("requirements", t)
        for t in c.get("security") or []:
            self.add("security", t)
        for t in (c.get("assumptions") or []) + (state.assumptions or []):
            self.add("decisions", "assumption: " + str(t))
        for f in facts or []:
            try:
                v = f["value"]
            except (KeyError, IndexError, TypeError):
                v = str(f)
            self.add("decisions", v)
        for cand in state.candidates or []:
            if cand.get("status") not in (None, "passed", "pass", "ok"):
                fails = [str(x) for x in cand.get("failures") or []]
                for x in fails:
                    self.add("verification_failures", f"v{cand.get('version')}: {x}")
                if fails:
                    self.add("rejected", f"candidate v{cand.get('version')} rejected: " + "; ".join(fails[:3]))
        for q in c.get("open_questions") or []:
            self.add("unresolved", q)
        for change in state.code_changes:
            self.add("code_changes", change)
        for src in [state.request] + [str(x) for x in c.get("hard_constraints") or []]:
            for m in _NUM_RE.findall(src)[:40]:
                m = m.strip()
                if len(m) > 1 and any(ch.isdigit() for ch in m):
                    self.add("key_numbers", m)
        return self

    def note_span(self, handle: str, ids: list, sha: str, chars: int, level: int) -> None:
        self.spans[handle] = {"ids": list(ids), "sha": sha, "chars": chars, "level": level, "ts": _time.time()}

    def render(self) -> str:
        """Deterministic: identical ledger -> identical bytes (keeps the engine prefix cache valid)."""
        out = ["TASK LEDGER (canonical, kept outside your context by the harness; verbatim; authoritative over any summary):",
               "Original objective: " + (self.objective or "(none)")]
        for k in self.SECTIONS:
            items = self.data[k][-self.KEEP_NEWEST[k]:] if k in self.KEEP_NEWEST else self.data[k]
            if items:
                out.append(f"{self.TITLES[k]}:")
                out.extend("- " + t for t in items)
        return "\n".join(out)

    def to_dict(self) -> dict:
        return {"objective": self.objective, "data": {k: list(v) for k, v in self.data.items()},
                "spans": self.spans, "recovered": self.recovered}
