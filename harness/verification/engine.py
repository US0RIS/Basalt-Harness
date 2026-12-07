"""Verification engine: plan -> validate verifier -> (solve) -> verify -> mutation-test -> aggregate.

Independence rules enforced here:
- The plan (checks, tests, reference code, examples) is produced from the task contract only, before any
  candidate exists, then frozen (hash-stored). The solver sees only the solution format, never the checks.
- Repairs cannot touch the plan. Every revision is re-verified against the same frozen plan.
- A plan check that rejects a known-correct example or accepts no known-wrong example is excluded.
- After a candidate passes, mutated copies must be rejected; a verifier that accepts every mutant is
  reported as too weak to count as proof.
"""
from __future__ import annotations

import copy
import hashlib
import json
import random
import re
from pathlib import Path
from typing import Any

from ..verify import deterministic_checks
from . import gaming, mutation, plan as planlib
from .base import (DET, EXECUTED, FAILED, REVIEW, Check, Report, VerifyContext, overclaims)
from .plan import requirements  # noqa: F401  (re-exported: the orchestrator imports it from here)
from .providers import REGISTRY, ExecutedProvider, catalog

CODE_PROVIDERS = ("property_based", "differential", "metamorphic", "exhaustive")

PLAN_SCHEMA = {
    "type": "object",
    "properties": {
        "solution_schema": {"type": "object"},
        "solution_instructions": {"type": "string"},
        "checks": {"type": "array", "items": {"type": "object", "properties": {
            "provider": {"type": "string"}, "spec": {"type": "object"}, "criterion": {"type": "string"},
            "covers_objective": {"type": "boolean"}, "requirement_ids":{"type":"array","items":{"type":"string"}}}, "required": ["provider", "spec"]}},
        "protected_files": {"type": "array", "items": {"type": "string"}},
        "positive_examples": {"type": "array"},
        "negative_examples": {"type": "array"},
        "notes": {"type": "string"},
    },
    "required": ["solution_schema", "solution_instructions", "checks"],
}

PLANNER_INSTRUCTIONS = """You design VERIFICATION for a task before anyone attempts it. You never solve the task in prose.
Your output is a JSON verification plan:
- solution_schema: a JSON Schema for the structured solution the solver must submit (keep it simple).
- solution_instructions: 1-4 sentences telling the solver exactly what structure to submit.
- checks: one or more verifiers from the catalog below, each with provider, spec, criterion and covers_objective
  (true only when that check alone establishes the main objective). Include requirement_ids copied from the contract requirements list for every criterion actually verified. Do not map unrelated requirements.
- positive_examples: solutions you KNOW are correct (only if you can compute them with certainty; else []).
- negative_examples: 1-3 solutions that are definitely WRONG in typical ways (wrong value, a violated constraint,
  a swapped branch, an off-by-one). Each must be rejected by at least one check.

Rules:
- Derive every check from the task statement alone. Compute expected values with code, not by guessing.
- Prefer exhaustive or exact checks (exact_answer, decision_tree, constraint_satisfaction, graph_path, schedule,
  code_tests) over weak ones. Write tests that cover edge cases and the exact requirements.
- Code in specs runs in a sandbox: pure Python 3 standard library (sympy may be unavailable). No I/O, no network.
- If the task is open-ended (essay, advice) and nothing meaningful can be checked, return checks: [] and say why in notes.

VERIFIER CATALOG:
{catalog}"""


def mutate(solution: Any, k: int = 6, seed: int = 7) -> list[Any]:
    """Generic structure-aware mutations: swap sibling branches, alter leaves/numbers, drop/permute list items."""
    rng = random.Random(seed)
    sites: list[tuple[str, list]] = []

    def walk(node, path):
        if isinstance(node, dict):
            br = node.get("branches")
            if isinstance(br, dict) and len(br) >= 2:
                sites.append(("swap_branches", path + ["branches"]))
            if "conclusion" in node:
                sites.append(("change_conclusion", path))
            for key, val in node.items():
                if isinstance(val, bool):
                    continue
                if isinstance(val, (int, float)):
                    sites.append(("perturb", path + [key]))
                elif isinstance(val, str) and key in ("answer", "code") and val:
                    sites.append(("string", path + [key]))
                else:
                    walk(val, path + [key])
        elif isinstance(node, list):
            if len(node) >= 2:
                sites.append(("swap_items", path))
                sites.append(("drop_item", path))
            for i, v in enumerate(node):
                if isinstance(v, (int, float)) and not isinstance(v, bool):
                    sites.append(("perturb", path + [i]))
                else:
                    walk(v, path + [i])

    walk(solution, [])
    code_sites: list[list] = []

    def find_code(node, path):
        if isinstance(node, dict):
            for key, val in node.items():
                if key == "code" and isinstance(val, str) and val.strip():
                    code_sites.append(path + [key])
                else:
                    find_code(val, path + [key])
        elif isinstance(node, list):
            for i, v in enumerate(node):
                find_code(v, path + [i])
    find_code(solution, [])
    sites = [(kd, pt) for kd, pt in sites if not (kd == "string" and pt in code_sites)]
    code_mutants = []
    for pt in code_sites:
        node = solution
        for q in pt:
            node = node[q]
        for src in mutation.mutate_code(node, k, seed):
            m = copy.deepcopy(solution)
            par = m
            for q in pt[:-1]:
                par = par[q]
            par[pt[-1]] = src
            code_mutants.append(m)
    leaves = []

    def collect(node):
        if isinstance(node, dict):
            if "conclusion" in node:
                leaves.append(node["conclusion"])
            for v in node.values():
                collect(v)
        elif isinstance(node, list):
            for v in node:
                collect(v)
    collect(solution)
    rng.shuffle(sites)
    out = code_mutants[:k]
    for kind, path in sites:
        if len(out) >= k:
            break
        m = copy.deepcopy(solution)
        parent = m
        for p in path[:-1]:
            parent = parent[p]
        last = path[-1] if path else None
        target = parent[last] if path else m
        if kind == "swap_branches":
            keys = list(target)
            a, b = rng.sample(keys, 2)
            target[a], target[b] = target[b], target[a]
        elif kind == "change_conclusion":
            others = [l for l in leaves if l != target.get("conclusion")]
            if not others:
                continue
            target["conclusion"] = rng.choice(others)
        elif kind == "perturb":
            parent[last] = target + rng.choice([-1, 1]) if isinstance(target, int) else target * 1.1 + 1
        elif kind == "string":
            if last == "code":
                lines = target.splitlines()
                cand = [i for i, l in enumerate(lines) if re.search(r"\breturn\b|[<>]=?|==|\+|-", l)]
                if not cand:
                    continue
                i = rng.choice(cand)
                l = lines[i]
                for a, b in (("<=", "<"), (">=", ">"), ("==", "!="), (" + ", " - "), ("return ", "return None and ")):
                    if a in l:
                        lines[i] = l.replace(a, b, 1)
                        break
                parent[last] = "\n".join(lines)
            else:
                parent[last] = target + "x"
        elif kind == "swap_items":
            i, j = rng.sample(range(len(target)), 2)
            if target[i] == target[j]:
                continue
            target[i], target[j] = target[j], target[i]
        elif kind == "drop_item":
            target.pop(rng.randrange(len(target)))
        if m != solution:
            out.append(m)
    return out


class VerificationEngine:
    def __init__(self, store, execute, workspace=None, mutation_tests: int = 6):
        self.store = store
        self.execute = execute
        self.workspace = workspace
        self.mutation_tests = mutation_tests

    # ------------------------------------------------------------ planning
    @staticmethod
    def planner_prompt() -> str:
        return PLANNER_INSTRUCTIONS.replace("{catalog}", catalog())

    def validate_plan(self, plan: dict, contract: dict, task_id: str) -> dict:
        """Run every check against the plan's own examples. Returns a validation report and marks checks."""
        report = {"checks": [], "negatives_uncaught": [], "valid_checks": 0}
        positives = plan.get("positive_examples") or []
        negatives = plan.get("negative_examples") or []
        ctx = VerifyContext(task_id, contract, "", None, [], self.store, self.execute, self.workspace)
        caught = [False] * len(negatives)
        for i, chk in enumerate(plan.get("checks", [])):
            if not isinstance(chk,dict):
                chk={"provider":"invalid","spec":{},"valid":False};plan["checks"][i]=chk
            name=chk.get("provider", "")
            prov = REGISTRY.get(name) if isinstance(name,str) else None
            entry = {"index": i, "provider": chk.get("provider"), "valid": True, "reasons": []}
            if prov is None or not isinstance(chk.get("spec"),dict):
                entry.update(valid=False, reasons=[f"unknown provider or malformed spec {chk.get('provider')!r}"])
            else:
                for j, ex in enumerate(positives):
                    st = self._status_on(prov, chk["spec"], ex, ctx, f"val{i}p{j}")
                    if st in ("unavailable", "unverifiable"):
                        entry.update(valid=False, reasons=[f"verifier could not run on positive example {j}"])
                        break
                    if st == "fail":
                        entry.update(valid=False, reasons=[f"rejected KNOWN-CORRECT example {j}"])
                        break
                if entry["valid"]:
                    for j, ex in enumerate(negatives):
                        st = self._status_on(prov, chk["spec"], ex, ctx, f"val{i}n{j}")
                        if st == "fail":
                            caught[j] = True
                        elif st == "unavailable":
                            entry["reasons"].append(f"could not run on negative example {j}")
            chk["valid"] = entry["valid"]
            chk["validation_reasons"] = entry["reasons"]
            report["checks"].append(entry)
            report["valid_checks"] += int(entry["valid"])
        report["negatives_uncaught"] = [j for j, c in enumerate(caught) if not c]
        report["positives"], report["negatives"] = len(positives), len(negatives)
        planlib.freeze(plan, contract, self.workspace)
        return report

    def _status_on(self, prov, spec, solution, ctx, cid) -> str:
        try:checks = prov.run(spec, solution, ctx, cid)
        except Exception:return "unavailable"
        if any(c.status == "fail" for c in checks):
            return "fail"
        if any(c.status == "unavailable" for c in checks):
            return "unavailable"
        if not checks or any(c.status != "pass" for c in checks):
            return "unverifiable"
        return "pass"

    # ------------------------------------------------------------ verification
    def verify(self, ctx: VerifyContext, version: int, plan: dict | None, reviewer=None, adversarial: list | None = None,
               *, skip_review_when_proved: bool = True) -> Report:
        rep = Report(version, plan_id=(plan or {}).get("_id"))
        text = ctx.answer_text or ""
        rep.checks += [_tag(c, "text") for c in deterministic_checks(text, ctx.contract, ctx.tool_calls, ctx.workspace)]
        rep.checks += REGISTRY["test_integrity"].run({}, None, ctx, "tests:integrity")
        rep.checks += self._gaming(ctx, plan)
        if ctx.mode in ("research",) or re.search(r"\[E[0-9a-f]{6}\]", text):
            rep.checks += REGISTRY["citations"].run({"require_citations": ctx.mode == "research"}, None, ctx, "citations")
        if any(t["tool"] in ("browser_render", "visual_app") for t in ctx.tool_calls) and not any(c.get("provider") == "visual_render" for c in (plan or {}).get("checks", [])):
            rep.checks += REGISTRY["visual_render"].run({}, None, ctx, "visual:render")   # rendered evidence gate
        mutation_ok: dict[str, bool] = {}
        seeds: dict[str, Any] = {}
        if plan:
            if plan.get("checks") and ctx.solution is None and _needs_solution(plan):
                rep.checks.append(Check("solution:missing", DET, "fail",
                                        "no structured solution was submitted; call submit_solution with: "
                                        + plan.get("solution_instructions", ""), covers_objective=True))
            else:
                for i, chk in enumerate(plan.get("checks", [])):
                    if not isinstance(chk, dict) or not chk.get("valid", True):
                        d = chk if isinstance(chk, dict) else {}
                        rep.checks.append(Check(f"{d.get('provider', 'unknown')}:{i}", EXECUTED, "unavailable",
                                                "; ".join(d.get("validation_reasons", [])) or "plan validation failed",
                                                covers_objective=bool(d.get("covers_objective"))))
                        continue
                    name = chk.get("provider")
                    prov = REGISTRY.get(name) if isinstance(name, str) else None
                    cid = f"{name}:{i}"
                    spec = chk["spec"]
                    if adversarial and name in CODE_PROVIDERS:
                        spec = {**spec, "extra_cases": adversarial}
                    try:got = prov.run(spec, ctx.solution, ctx, cid) if prov else [Check(cid,DET,"unavailable","unknown provider")]
                    except Exception as e:got=[Check(cid,DET,"unavailable",f"verifier infrastructure error: {type(e).__name__}")]
                    for c in got:
                        # The candidate must never share an interpreter with the oracle. Providers that run it in a child
                        # process report evidence["isolated"]; code_tests exec()s tests in-process and never counts as proof.
                        c.covers_objective = (bool(chk.get("covers_objective")) and c.check_id == cid and name != "code_tests"
                                              and c.evidence.get("isolated", True) is not False)
                        if isinstance(chk.get("criterion"),str):
                            c.detail = f"[{chk['criterion'][:120]}] {c.detail}"
                    rep.checks += got
                    main = next((c for c in got if c.check_id == cid), None)
                    if main is not None:
                        seeds[cid] = main.evidence.get("seed")
                    if main and main.status == "pass" and main.covers_objective and self.mutation_tests and prov:
                        mutation_ok[cid] = self._mutation_test(prov, spec, ctx, cid, rep)
                if ctx.solution is not None:
                    rep.checks += REGISTRY["prose_consistency"].run({}, ctx.solution, ctx, "prose:answer")
                if adversarial:
                    rep.notes.append(f"adversarial: {len(adversarial)} model-proposed edge case(s) "
                                     f"(sha {hashlib.sha256(json.dumps(adversarial, sort_keys=True, default=str).encode()).hexdigest()[:12]}) "
                                     "were added to the code-level verifiers; they cannot alter the frozen plan")
        # ---- requirement traceability + verifier coverage (frozen originals are never forgotten)
        reqs = {**((plan or {}).get("_requirements") or {}), **requirements(ctx.contract)}
        if reqs:
            cov = planlib.verifier_coverage(plan, reqs)
            rep.traceability = cov["trace"]
            rep.verifier_coverage = {k: cov[k] for k in ("total", "covered", "fraction", "uncovered", "uncovered_text")}
            for rid in reqs:
                mapped = [c for c in rep.checks if c.check_id in cov["trace"].get(rid, [])]
                rep.coverage[rid] = ('fail' if any(c.status == 'fail' for c in mapped) else
                                     'pass' if any(c.status == 'pass' and c.method in (DET, EXECUTED) and mutation_ok.get(c.check_id, True)
                                                   and c.provider != 'code_tests' and c.evidence.get("isolated", True) is not False
                                                   for c in mapped) else 'unverified')
        if reviewer is not None:
            preview = Report(version, checks=list(rep.checks))
            preview.aggregate(mutation_ok)
            proved = (preview.status == "deterministically_verified" and all(v == "pass" for v in rep.coverage.values())
                      and not (reqs and rep.verifier_coverage.get("uncovered")))
            if proved and skip_review_when_proved:
                rep.notes.append("model review skipped: deterministic checks cover every requirement (adaptive allocation)")
            else:
                rep.checks += reviewer(ctx)
        # Asserting verified success is a defect when checks failed, or when nothing (no objective check, no
        # successful execution) supports the claim.
        oc = overclaims(text)
        if oc:
            hard_fail = any(c.status == "fail" and c.method in (DET, EXECUTED) for c in rep.checks)
            objective_pass = any(c.status == "pass" and c.covers_objective for c in rep.checks)
            executed = any(t["tool"] in ("python_exec", "shell", "run_tests") and t["status"] in ("ok", "empty")
                           for t in ctx.tool_calls)
            if hard_fail:
                rep.checks.append(Check("claim:overclaim", DET, "fail",
                                        f"the answer asserts success (\"{oc}\") but verification found failures"))
            elif not objective_pass and not executed:
                rep.checks.append(Check("claim:overclaim", DET, "fail",
                                        f"the answer asserts verification (\"{oc}\") but no check or execution in this "
                                        "task supports it; remove the claim or actually verify"))
        rep.aggregate(mutation_ok)
        if reqs:
            rep.notes.append('Requirement coverage maps the compiled contract to frozen verifier checks; the mapping does not prove the natural-language translation is complete.')
            uncovered = rep.verifier_coverage.get("uncovered") or []
            if uncovered:
                rep.notes.append(f"verifier coverage {rep.verifier_coverage['covered']}/{rep.verifier_coverage['total']}: no executable "
                                 "check covers: " + "; ".join(rep.verifier_coverage.get("uncovered_text", [])[:5]))
            if rep.status == 'deterministically_verified' and any(v != 'pass' for v in rep.coverage.values()):
                rep.status = 'partially_verified'
        rep.reproducibility = {"plan_sha": planlib.plan_sha(plan) if plan else None,
                               "solution_sha": hashlib.sha256(json.dumps(ctx.solution, sort_keys=True, default=str).encode()).hexdigest()
                               if ctx.solution is not None else None,
                               "seeds": seeds, "verdict_sha": verdict_fingerprint(rep)}
        return rep

    def verify_reproducible(self, ctx: VerifyContext, version: int, plan: dict | None, runs: int = 2,
                            adversarial: list | None = None) -> tuple[bool, list[str]]:
        """Re-run verification (no model review) and confirm the verdict is bit-for-bit the same."""
        prints = [self.verify(ctx, version, plan, None, adversarial).reproducibility["verdict_sha"] for _ in range(max(2, runs))]
        return len(set(prints)) == 1, prints

    def amend_plan(self, task_id: str, amendment_kwargs: dict, *, expected_plan_id=None, contract=None,
                   strict=False, before_save=None) -> dict:
        """Explicit, audited plan evolution (never reachable by the solver)."""
        current = planlib.load_effective(self.store, task_id)
        if current is None:
            raise planlib.PlanAmendmentError("no frozen plan exists for this task")
        if expected_plan_id is not None and current["_id"] != expected_plan_id:
            raise planlib.PlanAmendmentError("stale verification plan revision")
        amended = planlib.amend(current, **amendment_kwargs)
        validation = self.validate_plan(amended, contract or {}, task_id)
        # Check coverage AFTER validation, which may invalidate a replacement.
        reqs = current["_requirements"]
        before = planlib.trace(current, reqs)
        after = planlib.trace(amended, reqs)
        if any(before[r] and not after[r] for r in reqs):
            raise planlib.PlanAmendmentError("validated amendment would lose existing requirement coverage")
        if strict:
            new_checks = validation["checks"][len(current.get("checks", [])):]
            if any(not c["valid"] for c in new_checks) or validation["negatives_uncaught"]:
                raise planlib.PlanAmendmentError("amended verification plan failed example validation")
            if not validation["positives"] or not validation["negatives"]:
                raise planlib.PlanAmendmentError("operator amendment requires frozen positive and negative examples")
            if any(not amended["checks"][i].get("valid", False) and c.get("valid", True)
                   for i, c in enumerate(current.get("checks", []))):
                raise planlib.PlanAmendmentError("amendment invalidated an existing check")
        with self.store.lock:
            latest = planlib.load_effective(self.store, task_id)
            if latest is None or latest["_id"] != current["_id"]:
                raise planlib.PlanAmendmentError("verification plan changed during validation")
            if before_save is not None:
                before_save()
            vid = planlib.save_amendment(self.store, task_id, amended)
        return {**amended, "_id": vid}

    # ------------------------------------------------------------ anti-gaming (SS7.1)
    def _gaming(self, ctx: VerifyContext, plan: dict | None) -> list[Check]:
        checks: list[Check] = []
        calls = [t if isinstance(t, dict) else dict(t) for t in ctx.tool_calls or []]
        checks += gaming.check_pins((plan or {}).get("_pins") or {}, ctx.workspace)
        sources = []
        sol = ctx.solution
        if isinstance(sol, dict) and isinstance(sol.get("code"), str):
            sources.append(("solution", sol["code"]))
        for i, m in enumerate(re.finditer(r"```(?:python|py)[^\n]*\n(.*?)```", ctx.answer_text or "", re.S), 1):
            sources.append((f"answer-block{i}", m.group(1)))
        for name, src in sources:
            for f in gaming.scan_source(src, name, is_test=False):
                checks.append(f.to_check(f"gaming:{name}"))
        first_backup: dict[str, str] = {}
        written: list[str] = []
        for t in calls:
            if t.get("tool") not in ("fs_write", "apply_patch") or t.get("status") != "ok":
                continue
            try:
                prov = json.loads(t.get("provenance") or "{}")
                arts = json.loads(t.get("artifacts") or "[]")
            except ValueError:
                continue
            for a in arts:
                if a["path"] not in written:
                    written.append(a["path"])
                if t.get("tool") == "fs_write" and prov.get("backup"):
                    first_backup.setdefault(a["path"], prov["backup"])
        for path in written:
            nm = Path(path).name.lower()
            if not (re.match(r"(test_.*|.*_test)\.py$", nm) or nm in ("conftest.py", "sitecustomize.py", "usercustomize.py")
                    or "tests" in Path(path).parts):
                continue
            try:
                if ctx.workspace is not None:
                    from ..secure_fs import read_bytes
                    after = read_bytes(ctx.workspace, Path(path), 2_000_000).decode("utf-8", "replace")
                else:
                    after = Path(path).read_text(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                continue
            found = gaming.scan_source(after, path, is_test=True)
            bk = first_backup.get(path)
            if bk:
                try:
                    before = Path(bk).read_text(encoding="utf-8", errors="replace")
                    keys = {(f.kind, f.line, f.detail) for f in found}
                    found += [f for f in gaming.compare_tests(before, after, path) if (f.kind, f.line, f.detail) not in keys]
                except OSError:
                    pass
            for f in found:
                checks.append(f.to_check(f"gaming:{Path(path).name}"))
        for f in gaming.exit_code_only(calls, ctx.answer_text or ""):
            checks.append(f.to_check("gaming:exit-code"))
        return checks

    def _mutation_test(self, prov, spec, ctx, cid, rep: Report) -> bool:
        mutants = mutate(ctx.solution, self.mutation_tests)
        if not mutants:
            rep.notes.append(f"{cid}: no mutations applicable; verifier strength not measured")
            rep.mutation[cid] = mutation.score(0, 0)
            return True
        killed = 0
        if isinstance(prov, ExecutedProvider):
            try:res, err = prov.evaluate(spec, mutants, ctx)
            except Exception as e:res,err=None,str(e)
            if res is None:
                rep.notes.append(f"{cid}: mutation test could not run ({err[:120]})")
                return False
            killed = sum(1 for r in res if r.get("failures") or r.get("error"))
        else:
            for j, m in enumerate(mutants):
                try:
                    if any(c.status == "fail" for c in prov.run(spec, m, ctx, f"{cid}:mut{j}")):killed += 1
                except Exception:pass
        sc = mutation.score(killed, len(mutants))
        rep.mutation[cid] = sc
        rep.notes.append(f"{cid}: mutation test killed {killed}/{len(mutants)} mutants (score {sc['score']:.2f})")
        if not sc["sufficient"]:
            rep.notes.append(f"{cid}: verifier insufficient: mutation score {sc['score']:.2f} is below {mutation.MIN_SCORE}")
        return sc["sufficient"]


def verdict_fingerprint(rep: Report) -> str:
    """Deterministic hash of the machine verdict (status + per-check outcome + counterexamples); model review excluded."""
    rows = sorted((c.check_id, c.method, c.status, json.dumps(c.counterexample, sort_keys=True, default=str))
                  for c in rep.checks if c.method != REVIEW)
    return hashlib.sha256(json.dumps([rep.status, rows], default=str).encode()).hexdigest()


def _needs_solution(plan: dict) -> bool:
    return any(REGISTRY.get(c.get("provider", "")) is not None and c.get("valid", True)
               and c.get("provider") not in ("citations", "test_integrity", "visual_render") for c in plan.get("checks", []))


def _tag(c: Check, provider: str) -> Check:
    c.provider = c.provider or provider
    return c


# ------------------------------------------------------------------------------ rendering from validated state
def render_solution(plan: dict | None, solution: Any) -> str:
    """Human-readable rendering generated FROM the validated structure (so prose cannot drift from it)."""
    if solution is None or not plan:
        return ""
    provs = {c.get("provider") for c in plan.get("checks", []) if c.get("valid", True)}
    if "decision_tree" in provs and isinstance(solution, dict) and "tree" in solution:
        lines: list[str] = []

        def walk(node, depth, label):
            ind = "  " * depth
            if isinstance(node, dict) and "test" in node:
                lines.append(f"{ind}{label}Test {json.dumps(node['test'])}:")
                for o, child in (node.get("branches") or {}).items():
                    walk(child, depth + 1, f"if {o} → ")
            elif isinstance(node, dict) and node.get("impossible"):
                lines.append(f"{ind}{label}(cannot occur)")
            elif isinstance(node, dict):
                lines.append(f"{ind}{label}{json.dumps(node.get('conclusion'))}")
        walk(solution["tree"], 0, "")
        return "\n".join(lines)
    if "graph_path" in provs and isinstance(solution, dict) and solution.get("path"):
        return " → ".join(map(str, solution["path"])) + (f"  (cost {solution['cost']})" if "cost" in solution else "")
    if "schedule" in provs and isinstance(solution, dict) and solution.get("start"):
        return "\n".join(f"{k}: starts at {v}" for k, v in sorted(solution["start"].items(), key=lambda kv: kv[1]))
    if "constraint_satisfaction" in provs and isinstance(solution, dict) and solution.get("assignment"):
        return ", ".join(f"{k} = {v}" for k, v in solution["assignment"].items())
    if isinstance(solution, dict) and "answer" in solution and not isinstance(solution["answer"], (dict, list)):
        return f"{solution['answer']}"
    return ""


__all__ = ["VerificationEngine", "PLAN_SCHEMA", "mutate", "render_solution", "FAILED", "REVIEW"]
