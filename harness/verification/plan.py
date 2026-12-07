"""Frozen verification plans: freezing, requirement-to-verifier traceability, verifier-coverage measurement, and the only
sanctioned way for a plan to evolve (an explicit, audited amendment that cannot drop an original requirement).

The plan lives in the harness store (outside the solver-writable workspace) and is hash-checked on every read; files in the
workspace that a plan wants protected are hash-pinned at freeze time and re-checked before every verdict (gaming.check_pins).
"""
from __future__ import annotations

import copy
import hashlib
import json
import time

from .base import DET, EXECUTED
from .gaming import pin_files

# Providers that do not establish semantic correctness of the answer to a requirement.
NON_SEMANTIC = {"citations", "test_integrity", "prose_consistency"}


class PlanAmendmentError(ValueError):
    pass


def requirements(contract: dict) -> dict[str, str]:
    """Stable requirement ids -> text, from the compiled task contract."""
    result = {}
    for group in ("deliverables", "hard_constraints", "acceptance_tests"):
        for text in (contract or {}).get(group, []) or []:
            if isinstance(text, str) and text.strip():
                result[group + ":" + hashlib.sha256(text.strip().encode()).hexdigest()[:12]] = text.strip()
    return result


def plan_sha(plan: dict) -> str:
    body = {k: v for k, v in (plan or {}).items() if k not in ("_id", "_frozen_sha")}
    return hashlib.sha256(json.dumps(body, sort_keys=True, default=str).encode()).hexdigest()


def freeze(plan: dict, contract: dict, workspace=None) -> dict:
    """Record, inside the plan itself, everything that must not drift after the solver starts: the requirements the plan
    answers to, hashes of protected workspace files, and an empty amendment log."""
    plan.setdefault("_requirements", requirements(contract))
    if "_pins" not in plan:
        paths = [p for p in (plan.get("protected_files") or []) if isinstance(p, str)]
        plan["_pins"] = pin_files(workspace, paths) if paths else {}
    plan.setdefault("_amendments", [])
    return plan


def _is_executable(chk: dict) -> bool:
    from .providers import REGISTRY
    if not isinstance(chk, dict) or not chk.get("valid", True):
        return False
    prov = REGISTRY.get(chk.get("provider"))
    return prov is not None and prov.kind in (EXECUTED, DET) and chk.get("provider") not in NON_SEMANTIC


def trace(plan: dict | None, reqs: dict[str, str]) -> dict[str, list[str]]:
    """requirement id -> ids of valid executable plan checks that claim to verify it (static traceability matrix)."""
    out: dict[str, list[str]] = {rid: [] for rid in reqs}
    for i, chk in enumerate((plan or {}).get("checks", []) or []):
        if not _is_executable(chk):
            continue
        ids = chk.get("requirement_ids")
        ids = ids if isinstance(ids, list) else []
        for rid, text in reqs.items():
            if rid in ids or chk.get("criterion") == text:
                out[rid].append(f"{chk.get('provider')}:{i}")
    return out


def verifier_coverage(plan: dict | None, reqs: dict[str, str]) -> dict:
    """Fraction of requirements/constraints with at least one executable check. Uncovered requirements cap the outcome at
    partially_verified (enforced in VerificationEngine.verify)."""
    tr = trace(plan, reqs)
    covered = [r for r, c in tr.items() if c]
    uncovered = [r for r in reqs if r not in covered]
    return {"total": len(reqs), "covered": len(covered), "fraction": (len(covered) / len(reqs)) if reqs else 1.0,
            "uncovered": uncovered, "uncovered_text": [reqs[r] for r in uncovered], "trace": tr}


# ------------------------------------------------------------------------------ amendments
def amend(plan: dict, *, reason: str, actor: str, add_checks=(), remove_checks=(), replace_checks: dict | None = None,
          add_requirements: dict | None = None) -> dict:
    """Return a NEW plan = `plan` + an audited amendment. Never mutates `plan`.

    Rules (violations raise PlanAmendmentError):
    - a reason and an actor are mandatory (the audit trail);
    - every original requirement stays in `_requirements` with identical text (cannot be reworded into something easier);
    - every requirement that was covered by an executable check before must still be covered after;
    - the solver is not an actor: actor 'solver' / 'model:solver' is refused.
    """
    if not (isinstance(reason, str) and reason.strip()) or not (isinstance(actor, str) and actor.strip()):
        raise PlanAmendmentError("an amendment needs a reason and an actor")
    if actor.strip().lower() in ("solver", "model:solver", "candidate"):
        raise PlanAmendmentError("the solver cannot amend its own verification plan")
    original = plan.get("_requirements")
    if original is None:
        raise PlanAmendmentError("plan was never frozen (no _requirements); freeze() before amending")
    new = copy.deepcopy(plan)
    checks = list(new.get("checks", []))
    removed = []
    for idx in sorted(set(remove_checks), reverse=True):
        if not 0 <= idx < len(checks):
            raise PlanAmendmentError(f"no check at index {idx}")
        removed.append(checks[idx].get("provider"))
        checks[idx] = {"provider": "removed", "spec": {}, "valid": False, "removed_by_amendment": True}
    for idx, chk in (replace_checks or {}).items():
        if not 0 <= int(idx) < len(checks):
            raise PlanAmendmentError(f"no check at index {idx}")
        checks[int(idx)] = chk
    checks.extend(add_checks)
    new["checks"] = checks
    reqs = dict(original)
    for rid, text in (add_requirements or {}).items():
        if rid in original and original[rid] != text:
            raise PlanAmendmentError(f"requirement {rid} cannot be reworded by an amendment")
        reqs[rid] = text
    for rid, text in original.items():
        if reqs.get(rid) != text:
            raise PlanAmendmentError(f"original requirement {rid} would be dropped")
    before = trace(plan, original)
    after = trace(new, original)
    lost = [r for r in original if before[r] and not after[r]]
    if lost:
        raise PlanAmendmentError("amendment would leave previously verified requirements uncovered: "
                                 + "; ".join(original[r] for r in lost))
    new["_requirements"] = reqs
    log = list(new.get("_amendments", []))
    log.append({"n": len(log) + 1, "reason": reason.strip(), "actor": actor.strip(), "ts": time.time(),
                "parent_sha": plan_sha(plan), "added": len(list(add_checks)) + len(replace_checks or {}),
                "removed": removed})
    new["_amendments"] = log
    new.pop("_id", None)
    return new


def save_amendment(store, task_id: str, amended: dict) -> str:
    """Persist an amended plan under its own immutable record and write an audit event. The original stays untouched."""
    n = len(amended.get("_amendments", []))
    vid = store.save_verifier(f"{task_id}#amend{n}", amended, {"amendment": amended["_amendments"][-1]})
    store.event(None, task_id, "plan_amendment", {"n": n, "plan_id": vid, **{k: v for k, v in amended["_amendments"][-1].items()
                                                                              if k != "ts"}})
    return vid


def load_effective(store, task_id: str, original: dict | None = None) -> dict | None:
    """The plan in force: the original, or its latest audited amendment. Verifies the parent-hash chain."""
    row = store.verifier(task_id)
    if row is None:
        return None
    plan = {**row["plan"], "_id": row["id"]}
    n = 1
    while True:
        nxt = store.verifier(f"{task_id}#amend{n}")
        if nxt is None:
            return plan
        am = nxt["plan"]
        log = am.get("_amendments") or []
        if not log or log[-1].get("parent_sha") != plan_sha(plan) or len(log) != n:
            raise RuntimeError("verification plan amendment chain is broken (parent hash mismatch)")
        plan = {**am, "_id": nxt["id"]}
        n += 1
