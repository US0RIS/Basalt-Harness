"""Permission policy and approval gates — enforced by the harness, never by the model."""
from __future__ import annotations

import json
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Callable

SIDE_EFFECT_CLASSES = ("write", "overwrite", "exec", "exec_unsandboxed", "shell", "external", "test_modify")
# Taint (the task read untrusted content) escalates actions whose effects can leave a verified sandbox. "exec" is only
# ever assigned to python_exec/run_tests/lint running under a VERIFIED strong provider (kernel/container-enforced fs
# confinement, read-only workspace, network blocked, no secrets): an injected program there can only print text, which
# is itself treated as untrusted. Escalating it bought no security and, live, left every worker that read a file unable
# to test its code. Unsandboxed exec, shell (may write the workspace), writes and external access still escalate.
TAINT_ESCALATED_CLASSES = tuple(c for c in SIDE_EFFECT_CLASSES if c != "exec")


@dataclass
class ApprovalRequest:
    id: str
    task_id: str
    tool: str
    action_class: str
    args: dict
    reason: str
    created: float = field(default_factory=time.time)

    def summary(self) -> str:
        args = json.dumps(self.args, indent=2)
        if len(args) > 3000:
            args = args[:3000] + "\n…(truncated for display)"
        return f"[{self.action_class}] {self.tool}\nreason: {self.reason}\n{args}"


Approver = Callable[[ApprovalRequest], bool]


def deny_all(req: ApprovalRequest) -> bool:
    return False


def cli_approver(req: ApprovalRequest) -> bool:
    print("\n" + "=" * 70 + "\nAPPROVAL REQUIRED\n" + req.summary() + "\n" + "=" * 70)
    try:
        ans = input("Approve? [y/N] ").strip().lower()
    except EOFError:
        return False
    return ans in ("y", "yes")


class ApprovalQueue:
    """Used by the HTTP server: requests wait here until approved/denied via /approvals or they time out."""

    def __init__(self, timeout_s: float):
        self.timeout_s = timeout_s
        self.pending: dict[str, ApprovalRequest] = {}
        self.decisions: dict[str, bool] = {}
        self.cv = threading.Condition()
        self.token = uuid.uuid4().hex

    def __call__(self, req: ApprovalRequest) -> bool:
        with self.cv:
            self.pending[req.id] = req
            ok = self.cv.wait_for(lambda: req.id in self.decisions, timeout=self.timeout_s)
            self.pending.pop(req.id, None)
            return bool(ok and self.decisions.pop(req.id))

    def decide(self, req_id: str, approve: bool) -> bool:
        with self.cv:
            if req_id not in self.pending:
                return False
            self.decisions[req_id] = approve
            self.cv.notify_all()
            return True

    def list(self) -> list[ApprovalRequest]:
        with self.cv:
            return list(self.pending.values())


class Policy:
    def __init__(self, rules: dict, taint_escalation: bool, approver: Approver):
        self.rules = rules
        self.taint_escalation = taint_escalation
        self.approver = approver

    def decide(self, action_class: str, tainted: bool) -> tuple[str, str]:
        """Returns (decision, reason) where decision is allow|ask|deny."""
        d = self.rules.get(action_class, "ask")
        reason = f"policy[{action_class}]={d}"
        if d == "allow" and tainted and self.taint_escalation and action_class in TAINT_ESCALATED_CLASSES:
            return "ask", reason + "; escalated to ask because this task has read untrusted content"
        return d, reason

    def request(self, req: ApprovalRequest) -> bool:
        try:
            return bool(self.approver(req))
        except Exception:
            return False
