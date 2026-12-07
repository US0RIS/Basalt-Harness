"""Verification primitives: checks, statuses, reports, and the context providers receive."""
from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field
from typing import Any, Callable

# Machine-readable statuses (user-visible labels in STATUS_LABELS).
DETERMINISTIC = "deterministically_verified"
PARTIAL = "partially_verified"
REVIEWED = "independently_reviewed"
EVIDENCE = "supported_by_evidence"
UNVERIFIED = "unverified"
FAILED = "verification_failed"
UNAVAILABLE = "verification_unavailable"
INCONCLUSIVE = "inconclusive"
STATUS_LABELS = {
    INCONCLUSIVE: "Inconclusive (checks ran but could not decide; not success)",
    DETERMINISTIC: "Deterministically verified",
    PARTIAL: "Partially verified",
    REVIEWED: "Independently reviewed (model judgement, not proof)",
    EVIDENCE: "Supported by external evidence",
    UNVERIFIED: "Unverified",
    FAILED: "Verification failed",
    UNAVAILABLE: "Verification unavailable",
}

# Canonical SS7.2 outcomes. Internal statuses keep their finer detail; every status maps onto exactly one of six
# outcomes and none of the non-"verified" outcomes may be reported as success.
OUTCOME_VERIFIED = "verified"
OUTCOME_PARTIAL = "partially_verified"
OUTCOME_FAILED = "failed_verification"
OUTCOME_INCONCLUSIVE = "inconclusive"
OUTCOME_UNVERIFIABLE = "unverifiable_with_available_evidence"
OUTCOME_INFRA = "verification_infrastructure_failure"
OUTCOMES = (OUTCOME_VERIFIED, OUTCOME_PARTIAL, OUTCOME_FAILED, OUTCOME_INCONCLUSIVE, OUTCOME_UNVERIFIABLE, OUTCOME_INFRA)
_OUTCOME_OF = {DETERMINISTIC: OUTCOME_VERIFIED, PARTIAL: OUTCOME_PARTIAL, EVIDENCE: OUTCOME_PARTIAL,
               REVIEWED: OUTCOME_INCONCLUSIVE, INCONCLUSIVE: OUTCOME_INCONCLUSIVE, FAILED: OUTCOME_FAILED,
               UNVERIFIED: OUTCOME_UNVERIFIABLE, UNAVAILABLE: OUTCOME_INFRA}


def canonical_outcome(status: str) -> str:
    """Map an internal verification status onto one of the six SS7.2 outcomes. Unknown statuses are never 'verified'."""
    return _OUTCOME_OF.get(status, OUTCOME_UNVERIFIABLE)


# Check methods, strongest first.
EXECUTED = "executed"          # model-authored verifier code run in the sandbox against the solution
DET = "deterministic"          # harness-internal deterministic code
EVID = "evidence"              # quote/citation matched against retrieved evidence
REVIEW = "model-review"        # independent model judgement


@dataclass
class Check:
    check_id: str
    method: str
    status: str                 # pass | fail | unverifiable | unavailable | skip
    detail: str = ""
    expected: str = ""
    actual: str = ""
    provider: str = ""
    covers_objective: bool = False
    failures: list = field(default_factory=list)   # concrete counterexamples / failing cases
    counterexample: Any = None                      # minimal failing input (shrunk), fed back into repair
    evidence: dict = field(default_factory=dict)    # provider stats: seed, cases, isolated, backend, ...

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class Report:
    candidate_version: int
    checks: list[Check] = field(default_factory=list)
    status: str = UNVERIFIED
    plan_id: str | None = None
    notes: list[str] = field(default_factory=list)
    coverage: dict[str,str] = field(default_factory=dict)
    traceability: dict = field(default_factory=dict)       # requirement id -> [check ids] (static, from the frozen plan)
    verifier_coverage: dict = field(default_factory=dict)  # fraction of requirements with >=1 executable check
    mutation: dict = field(default_factory=dict)           # check id -> {killed, total, score, sufficient}
    reproducibility: dict = field(default_factory=dict)    # plan/solution hashes, seeds, verdict hash
    constraints: list = field(default_factory=list)        # SS17H ledger: [{id,text,status,evidence}]

    @property
    def failures(self) -> list[Check]:
        return [c for c in self.checks if c.status == "fail"]

    @property
    def hard_failures(self) -> list[Check]:
        return [c for c in self.failures if c.method != REVIEW]

    @property
    def passed(self) -> bool:
        return not self.failures

    def counts(self) -> dict:
        out = {"pass": 0, "fail": 0, "unverifiable": 0, "unavailable": 0, "skip": 0}
        for c in self.checks:
            out[c.status] = out.get(c.status, 0) + 1
        return out

    def to_dict(self) -> dict:
        return {"candidate_version": self.candidate_version, "status": self.status, "label": STATUS_LABELS[self.status],
                "counts": self.counts(), "plan_id": self.plan_id, "notes": self.notes,
                "checks": [c.to_dict() for c in self.checks], "coverage": self.coverage,
                "outcome": canonical_outcome(self.status), "traceability": self.traceability,
                "verifier_coverage": self.verifier_coverage, "mutation": self.mutation,
                "reproducibility": self.reproducibility, "constraints": self.constraints}

    def aggregate(self, mutation_ok: dict[str, bool] | None = None) -> str:
        """Decide the overall status from the individual checks. Never upgrades model review to proof."""
        mutation_ok = mutation_ok or {}
        if self.hard_failures:
            self.status = FAILED
            return self.status
        if any(c.status == "fail" for c in self.checks):          # only reviewer-reported defects remain
            self.status = FAILED
            self.notes.append("failure reported by model review only (not deterministic)")
            return self.status
        objective = [c for c in self.checks if c.covers_objective and c.method in (EXECUTED, DET)]
        objective_ok = [c for c in objective if c.status == "pass" and mutation_ok.get(c.check_id, True)]
        weak = [c for c in objective if c.status == "pass" and not mutation_ok.get(c.check_id, True)]
        for c in weak:
            self.notes.append(f"{c.check_id}: verifier accepted too many mutated solutions (mutation score below threshold), so it is too weak to count as proof")
        hard_pass = [c for c in self.checks if c.status == "pass" and c.method in (EXECUTED, DET)]
        unresolved = [c for c in self.checks if c.status in ("unverifiable", "unavailable") and c.method != REVIEW]
        if objective and len(objective_ok) == len(objective) and not unresolved:
            self.status = DETERMINISTIC
        elif objective_ok or (hard_pass and objective):
            self.status = PARTIAL
        elif any(c.method == EVID and c.status == "pass" for c in self.checks):
            self.status = EVIDENCE
        elif any(c.method == REVIEW and c.status == "pass" for c in self.checks):
            self.status = REVIEWED if not hard_pass else PARTIAL
        elif hard_pass:
            self.status = PARTIAL
        elif any(c.status == "unverifiable" and (c.method == EXECUTED or (c.method == DET and c.provider not in ("", "text")))
                 for c in self.checks):
            self.status = INCONCLUSIVE          # a real verifier ran and could not decide: never success
        elif any(c.status == "unavailable" for c in self.checks):
            self.status = UNAVAILABLE
        else:
            self.status = UNVERIFIED
        return self.status


@dataclass
class VerifyContext:
    task_id: str
    contract: dict
    answer_text: str
    solution: Any
    tool_calls: list
    store: Any
    execute: Callable[[str, float], Any] | None   # (python program, timeout) -> sandbox ExecResult
    workspace: Any = None
    mode: str = "standard"


# ------------------------------------------------------------------------------ helpers
OVERCLAIM = re.compile(
    r"(?i)\b(all|every|each)\s+(\d+\s+)?(states?|cases?|tests?|scenarios?|possibilities|outcomes?|constraints?)\b"
    r"[^.\n]{0,60}\b(verified|resolved|correct(ly)?|pass(ed|es)?|satisf(ied|y)|handled|identified)\b"
    r"|\b(i|we)\s+(have\s+)?(verified|confirmed|checked)\b|\bfully\s+verified\b|\bverified\s+(exhaustively|correct)\b")


def overclaims(text: str) -> str | None:
    m = OVERCLAIM.search(text or "")
    return m.group(0) if m else None


def jnorm(x):
    """JSON-normalise (tuples -> lists etc.) so values compare the way they serialise."""
    return json.loads(json.dumps(x, default=str))
