"""SS17H objective preservation.

A task's explicit hard constraints are tracked from the user's own words (not only from the model-compiled contract), so a
model that "forgets" a difficult constraint cannot make it disappear: the harness re-adds it, the verification plan's
frozen requirement set keeps it, and the final outcome lists every constraint as satisfied / violated / unverified.
Success is never reported while a constraint is violated, and never as fully verified while one is unverified.
"""
from __future__ import annotations

import hashlib
import re

from .base import FAILED, PARTIAL, REVIEW, STATUS_LABELS

SATISFIED, VIOLATED, UNVERIFIED = "satisfied", "violated", "unverified"

MODAL = re.compile(r"(?i)\b(must|exactly|at most|at least|no more than|no fewer than|without|never|do not|don't|cannot|can't|"
                   r"required|mandatory|not allowed|forbidden|only)\b")
_STOP = set("the a an of to in and or for with on at by is are be it this that as from into than then".split())


def _words(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9]+", text.lower()) if w not in _STOP and len(w) > 1}


def _overlap(a: str, b: str) -> float:
    wa, wb = _words(a), _words(b)
    return len(wa & wb) / len(wa) if wa else 1.0        # share of `a`'s content words found in `b`


def constraint_id(text: str) -> str:
    return "hard_constraints:" + hashlib.sha256(text.strip().encode()).hexdigest()[:12]


def request_constraints(request: str) -> list[str]:
    """Deterministic extraction of explicit constraints from the user's own words (strong modal clauses only)."""
    parts = re.split(r"(?<=[.!?;])\s+|\n+|(?m:^\s*[-*]\s+)", request or "")
    out = []
    for p in parts:
        p = p.strip(" 	-*").rstrip(".!;,")
        if len(p) >= 8 and MODAL.search(p) and not p.endswith("?"):
            out.append(p)
    return out[:12]


def reconcile_constraints(request: str, contract: dict, prior: list[str] | None = None) -> dict:
    """Re-add any user constraint (from this request or earlier in the session) the compiled contract dropped or weakened.
    Mutates and returns `contract`; every addition is recorded in contract['harness_added_constraints']."""
    existing = list(contract.get("hard_constraints") or [])
    pool = existing + list(contract.get("deliverables") or []) + list(contract.get("acceptance_tests") or [])
    added = []
    for text in [*request_constraints(request), *(prior or [])]:
        if any(_overlap(text, e) >= 0.6 for e in pool):
            continue
        existing.append(text)
        pool.append(text)
        added.append(text)
    contract["hard_constraints"] = existing
    if added:
        contract.setdefault("harness_added_constraints", []).extend(added)
    return contract


def build_ledger(contract: dict, report, extra: list[str] | None = None) -> list[dict]:
    """Per-constraint status from the verification report. `report` may be None (nothing ran)."""
    texts = [t for t in (contract.get("hard_constraints") or []) if isinstance(t, str) and t.strip()]
    for t in extra or []:
        if t not in texts:
            texts.append(t)
    added = set(contract.get("harness_added_constraints") or [])
    ledger = []
    for t in texts:
        rid = constraint_id(t)
        status, evidence = UNVERIFIED, []
        if report is not None:
            res = (getattr(report, "coverage", {}) or {}).get(rid)
            evidence = list((getattr(report, "traceability", {}) or {}).get(rid, []))
            if res == "fail":
                status = VIOLATED
            elif res == "pass":
                status = SATISFIED
            for c in getattr(report, "checks", []):
                if c.method == REVIEW and c.status in ("fail", "pass") and _overlap(t, c.check_id + " " + c.detail) >= 0.6:
                    if c.status == "fail":
                        status = VIOLATED
                        evidence.append(f"{c.check_id} (model review)")
                    elif status == UNVERIFIED:
                        evidence.append(f"{c.check_id} (model review pass: judgement, not proof)")
        ledger.append({"id": rid, "text": t, "status": status, "evidence": evidence,
                       "source": "request/session (re-added by the harness)" if t in added else "contract"})
    return ledger


def enforce(status: str, verification_status: str, ledger: list[dict]) -> tuple[str, str, list[str]]:
    """Apply the preservation rule to an outcome. Returns (task status, verification status, notes)."""
    notes = []
    violated = [c for c in ledger if c["status"] == VIOLATED]
    unverified = [c for c in ledger if c["status"] == UNVERIFIED]
    if violated:
        notes.append("hard constraint(s) VIOLATED: " + "; ".join(c["text"][:120] for c in violated))
        return "failed_verification", FAILED, notes
    if unverified:
        notes.append(f"{len(unverified)} hard constraint(s) could not be verified: " + "; ".join(c["text"][:120] for c in unverified[:5]))
        if status == "completed":
            status = "completed_unverified"
        if verification_status == "deterministically_verified":
            verification_status = PARTIAL
    return status, verification_status, notes


def render_ledger(ledger: list[dict]) -> list[str]:
    mark = {SATISFIED: "OK ", VIOLATED: "XX ", UNVERIFIED: "?? "}
    return [f"{mark[c['status']]}{c['status']}: {c['text'][:200]}" for c in ledger]


__all__ = ["request_constraints", "reconcile_constraints", "build_ledger", "enforce", "render_ledger", "constraint_id",
           "SATISFIED", "VIOLATED", "UNVERIFIED", "STATUS_LABELS"]
