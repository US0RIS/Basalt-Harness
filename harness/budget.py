"""Effort profiles, adaptive budgets and stagnation detection.

Budgets scale with estimated difficulty and with measured progress (fewer verification failures than the
previous candidate earns more repair rounds; no progress triggers a strategy change instead of more of the same).
"""
from __future__ import annotations

import hashlib
import json
import math
import re
import time
from collections import Counter
from dataclasses import dataclass, field

PROFILES = {
    #            iters tools repairs gen_tokens wall_s  think  plan  review cands mutants output_tokens
    "speed":    dict(iterations=6, tool_calls=10, repairs=1, gen_tokens=30_000, wall_s=300, think=False,
                     plan_verification=False, reviewer=False, max_candidates=1, mutation_tests=0, output_tokens=4096),
    "balanced": dict(iterations=12, tool_calls=24, repairs=2, gen_tokens=100_000, wall_s=1200, think=True,
                     plan_verification=True, reviewer=True, max_candidates=2, mutation_tests=4, output_tokens=16384),
    "high":     dict(iterations=20, tool_calls=40, repairs=3, gen_tokens=250_000, wall_s=3600, think=True,
                     plan_verification=True, reviewer=True, max_candidates=3, mutation_tests=6, output_tokens=32768),
    "max":      dict(iterations=40, tool_calls=80, repairs=5, gen_tokens=600_000, wall_s=10800, think=True,
                     plan_verification=True, reviewer=True, max_candidates=5, mutation_tests=8, output_tokens=32768),
}


class AdaptiveBudget:
    def __init__(self, profile: str, difficulty: float, overrides: dict | None = None):
        if profile not in PROFILES:
            raise ValueError(f"profile must be one of {list(PROFILES)}")
        p = dict(PROFILES[profile])
        p.update({k: v for k, v in (overrides or {}).items() if v is not None})
        scale = 0.6 + 0.8 * max(0.0, min(1.0, difficulty))     # 0.6x for trivial .. 1.4x for very hard
        self.profile, self.difficulty, self.p = profile, difficulty, p
        self.max_iterations = max(3, round(p["iterations"] * scale))
        self.max_tool_calls = max(4, round(p["tool_calls"] * scale))
        self.max_repairs = p["repairs"]
        self.repair_cap = p["repairs"] * 2
        self.max_gen_tokens = int(p["gen_tokens"] * scale)
        self.wall_s = p["wall_s"] * scale
        # Explicit operator overrides are ceilings, never expanded by difficulty.
        for k, attr in (("iterations","max_iterations"),("tool_calls","max_tool_calls"),("gen_tokens","max_gen_tokens"),("wall_s","wall_s")):
            if k in (overrides or {}):setattr(self,attr,min(getattr(self,attr),(overrides or {})[k]))
        self.iteration_ceiling=(overrides or {}).get("iterations")
        self.iterations = self.tool_calls = self.repairs = self.gen_tokens = self.verifications = 0
        self.start = time.monotonic()
        self.extensions: list[str] = []
        self.control_revision = 0

    force_stop: str | None = None     # set by durability guards (stagnation, deterministic failure): explicit stop reason

    @classmethod
    def restore(cls, profile, snapshot, overrides=None):
        """Restore consumed work and every ceiling; elapsed time excludes downtime."""
        b = cls(profile, float(snapshot.get("difficulty",.5)), overrides)
        for key in ("iterations","tool_calls","repairs","verifications"):
            setattr(b,key,int(snapshot.get(key,0)))
        b.gen_tokens = int(snapshot.get("generated_tokens",0))
        for key,attr,override in (("max_iterations","max_iterations","iterations"),("max_tool_calls","max_tool_calls","tool_calls"),
                                  ("max_repairs","max_repairs","repairs"),("max_generated_tokens","max_gen_tokens","gen_tokens"),
                                  ("wall_s","wall_s","wall_s")):
            value = snapshot.get(key,getattr(b,attr))
            # Explicit current configuration remains a ceiling, including after
            # a task is reopened under stricter operator configuration.
            if override in (overrides or {}):
                value = min(value,overrides[override])
            setattr(b,attr,value)
        b.iteration_ceiling = snapshot.get("iteration_ceiling",b.iteration_ceiling)
        if "iterations" in (overrides or {}):
            limit = overrides["iterations"]
            b.iteration_ceiling = min(limit,b.iteration_ceiling) if b.iteration_ceiling is not None else limit
        b.repair_cap = int(snapshot.get("repair_cap",b.repair_cap))
        if "repairs" in (overrides or {}):
            b.repair_cap = min(b.repair_cap,overrides["repairs"])
        b.extensions = list(snapshot.get("extensions") or [])
        b.control_revision = int(snapshot.get("control_revision",0))
        b.start -= max(0.,float(snapshot.get("elapsed_s",0)))
        return b

    def exhausted(self) -> str | None:
        if self.force_stop:
            return self.force_stop
        if self.iterations >= self.max_iterations:
            return f"iteration budget ({self.max_iterations}) exhausted"
        if self.gen_tokens >= self.max_gen_tokens:
            return f"generated-token budget ({self.max_gen_tokens}) exhausted"
        if time.monotonic() - self.start > self.wall_s:
            return f"wall-clock budget ({self.wall_s:.0f}s) exhausted"
        return None

    def can_repair(self) -> bool:
        return self.repairs < self.max_repairs

    def reward_progress(self, reason: str) -> None:
        """Measured progress (fewer failures) buys one more repair round and a few iterations, up to a cap."""
        if self.max_repairs < self.repair_cap:
            self.max_repairs += 1
            self.max_iterations += 3
            if self.iteration_ceiling is not None:self.max_iterations=min(self.max_iterations,self.iteration_ceiling)
            self.extensions.append(reason)

    def to_dict(self) -> dict:
        return {"profile": self.profile, "difficulty": round(self.difficulty, 2), "iterations": self.iterations,
                "max_iterations": self.max_iterations, "tool_calls": self.tool_calls, "max_tool_calls": self.max_tool_calls,
                "repairs": self.repairs, "max_repairs": self.max_repairs, "generated_tokens": self.gen_tokens, "max_generated_tokens": self.max_gen_tokens, "wall_s": self.wall_s,
                "verifications": self.verifications, "elapsed_s": round(time.monotonic() - self.start, 2),
                "extensions": list(self.extensions), "control_revision": self.control_revision,
                "iteration_ceiling": self.iteration_ceiling, "repair_cap": self.repair_cap}


@dataclass
class Signal:
    kind: str
    detail: str


@dataclass
class StagnationDetector:
    """Detects every SS8.3 loop pattern. Each detection is a Signal; strategy_for() maps signals to a concrete change in how the
    task is executed (not an exhortation to try harder)."""
    call_counts: Counter = field(default_factory=Counter)
    tool_fail_streak: Counter = field(default_factory=Counter)
    content_hashes: list = field(default_factory=list)
    failure_sigs: list = field(default_factory=list)
    var_history: dict = field(default_factory=dict)
    signals: list = field(default_factory=list)
    edit_counts: Counter = field(default_factory=Counter)
    plan_shingles: list = field(default_factory=list)
    cand_fps: list = field(default_factory=list)
    pass_sigs: list = field(default_factory=list)
    idle_turns: int = 0
    result_cache: dict = field(default_factory=dict)
    output_seen: dict = field(default_factory=dict)
    file_states: dict = field(default_factory=dict)

    def _emit(self, kind, detail) -> Signal:
        s = Signal(kind, detail)
        self.signals.append(s)
        return s

    # ---- repeated arguments / repeated failed tool calls
    @staticmethod
    def call_key(name: str, args: dict) -> str:
        return name + hashlib.sha1(json.dumps(args, sort_keys=True, default=str).encode()).hexdigest()

    def is_repeat(self, name: str, args: dict) -> bool:
        """True when this exact call has already been made twice and its result is known: the harness answers from cache
        instead of executing it a third time."""
        k = self.call_key(name, args)
        return self.call_counts[k] >= 2 and k in self.result_cache

    def tool_call(self, name: str, args: dict, status: str, output: str | None = None, *,
                  program_failure: bool = False) -> list[Signal]:
        """program_failure: an execution tool ran the model's program and it exited non-zero. That is evidence about
        the program, not about the tool, so it must not trigger the switch-tool strategy (observed live: dropping
        python_exec left a worker unable to test its code)."""
        out = []
        key = self.call_key(name, args)
        self.call_counts[key] += 1
        if output is not None and status in ("ok", "empty", "partial"):
            self.result_cache[key] = output
        if self.call_counts[key] == 3:
            out.append(self._emit("repeated_call", f"{name} called 3 times with identical arguments"))
        if status in ("error", "timeout", "denied") and not program_failure:
            self.tool_fail_streak[name] += 1
            if self.tool_fail_streak[name] == 3:
                out.append(self._emit("failing_tool", f"{name} failed 3 times in a row"))
        else:
            self.tool_fail_streak[name] = 0
        return out

    # ---- identical code changes
    def edit(self, path: str, content: str) -> list[Signal]:
        """Signals when the model writes the same content to the same file again (nothing changed, so nothing can improve)."""
        h = hashlib.sha1(content.encode("utf-8", "replace")).hexdigest()
        self.edit_counts[(path, h)] += 1
        if self.edit_counts[(path, h)] == 2:
            return [self._emit("identical_edit", f"{path} was written again with byte-identical content")]
        return []

    def file_state(self, path: str, sha: str) -> list[Signal]:
        """A file that returns to an earlier content after a different one (A -> B -> A) is oscillating between
        incompatible edits; observed live with patch add/remove loops."""
        hist = self.file_states.setdefault(path, [])
        if hist and hist[-1] == sha:
            return []
        osc = sha in hist
        hist.append(sha)
        if osc and hist.count(sha) == 2:
            return [self._emit("oscillation", f"{path} returned to an earlier content ({sha[:12]}) after other edits")]
        return []

    # ---- circular planning
    @staticmethod
    def _shingles(text: str, n: int = 3) -> set:
        w = re.findall(r"[a-z0-9']+", text.lower())
        return {tuple(w[i:i + n]) for i in range(max(0, len(w) - n + 1))}

    def planning(self, text: str) -> list[Signal]:
        """A planning turn (numbered steps / 'I will' / 'first ... then') that restates an earlier plan is circular."""
        if not re.search(r"(?im)^\s*(\d+[.)]|[-*])\s+\S|\b(my plan|the plan|i will|i'll|first,|step 1|next,? i)\b", text or ""):
            return []
        sh = self._shingles(text)
        if len(sh) < 6:
            return []
        for prev in self.plan_shingles:
            if len(sh & prev) / max(1, len(sh | prev)) >= 0.7:
                self.plan_shingles.append(sh)
                return [self._emit("circular_planning", "the model re-stated a plan it already made, without acting on it")]
        self.plan_shingles.append(sh)
        return []

    def generation(self, content: str, thinking: str) -> list[Signal]:
        out = []
        h = hashlib.sha1(" ".join(content.split()).encode()).hexdigest()
        if content.strip() and h in self.content_hashes:
            out.append(self._emit("circular", "the model produced the same message as an earlier turn"))
        self.content_hashes.append(h)
        if thinking and len(thinking) > 4000:
            lines = [l.strip() for l in thinking.splitlines() if len(l.strip()) > 30]
            if lines:
                dup = 1 - len(set(lines)) / len(lines)
                if dup > 0.3:
                    out.append(self._emit("repetitive_reasoning", f"{dup:.0%} of reasoning lines are repeats"))
            flips = len(re.findall(r"(?i)\b(wait|actually|hmm|no,|let me re-?check|on second thought)\b", thinking))
            if flips > 25:
                out.append(self._emit("excessive_reconsideration", f"{flips} self-reversals in reasoning"))
        out += self.planning(content)
        return out

    # ---- deliberation without action
    def turn(self, *, tool_calls: int, thinking_chars: int, content_chars: int = 0, final: bool = False) -> list[Signal]:
        """Track consecutive non-final turns that spent tokens thinking/talking but acted on nothing."""
        if tool_calls or final:
            self.idle_turns = 0
            return []
        if thinking_chars + content_chars >= 1500:
            self.idle_turns += 1
            if self.idle_turns == 2:
                return [self._emit("deliberation_without_action", f"{self.idle_turns} consecutive turns of reasoning produced "
                                                                   "no tool call and no answer")]
        return []

    # ---- rediscovering established facts
    def observation(self, tool: str, args: dict, output: str) -> list[Signal]:
        """Signals when a tool returns exactly what an EARLIER, differently-parameterised call already returned."""
        if not output or len(output) < 40:
            return []
        h = hashlib.sha1(" ".join(output.split()).encode()).hexdigest()
        key = self.call_key(tool, args)
        prev = self.output_seen.get(h)
        if prev is None:
            self.output_seen[h] = key
            return []
        if prev != key:
            return [self._emit("rediscovered_fact", f"{tool} returned information that an earlier call already established")]
        return []

    def candidate(self, failure_ids: set[str], passed_ids: set[str] | None = None, fingerprint: str | None = None
                  ) -> tuple[list[Signal], bool]:
        """Returns (signals, progressed). Progress = strictly fewer failures than the previous candidate.
        passed_ids / fingerprint additionally detect regressions of correct work and A->B->A oscillation."""
        out, progressed = [], False
        if self.failure_sigs:
            prev = self.failure_sigs[-1]
            if failure_ids and failure_ids == prev:
                out.append(self._emit("no_progress", "the revision fails exactly the same checks as before"))
            elif len(failure_ids) < len(prev):
                progressed = True
            if len(self.failure_sigs) >= 2 and len(failure_ids) >= len(self.failure_sigs[-2]) and not progressed:
                out.append(self._emit("stagnating", "failures have not decreased over two revisions"))
        if passed_ids is not None:
            if self.pass_sigs:
                regressed = sorted(self.pass_sigs[-1] & failure_ids)
                if regressed:
                    out.append(self._emit("revising_correct_work", "previously passing checks now fail: " + ", ".join(regressed[:4])))
            self.pass_sigs.append(set(passed_ids))
        if fingerprint is not None:
            if len(self.cand_fps) >= 2 and fingerprint == self.cand_fps[-2] and fingerprint != self.cand_fps[-1]:
                out.append(self._emit("oscillation", "the solution flipped back to an earlier candidate (A -> B -> A)"))
            self.cand_fps.append(fingerprint)
        self.failure_sigs.append(set(failure_ids))
        return out, progressed

    def confidence(self, answer_text: str, status: str) -> list[Signal]:
        """Premature confidence: the answer claims verification/completeness that the verdict does not support."""
        from .verification.base import DETERMINISTIC, overclaims
        claim = overclaims(answer_text or "")
        if claim and status != DETERMINISTIC:
            return [self._emit("premature_confidence", f'answer asserts "{claim}" but verification status is {status}')]
        return []

    def variables(self, values: dict) -> list[Signal]:
        out = []
        for k, v in values.items():
            hist = self.var_history.setdefault(k, [])
            sv = json.dumps(v, sort_keys=True, default=str)
            if len(hist) >= 2 and hist[-2] == sv and hist[-1] != sv:
                out.append(self._emit("oscillation", f"working variable {k!r} flipped back to an earlier value"))
            hist.append(sv)
        return out


# ------------------------------------------------------------------------------ strategy selection
STRATEGIES = ["reframe", "fresh_restart", "diverse_candidates", "stop"]     # legacy escalation ladder

# What each signal changes. Every strategy maps to a concrete effect the orchestrator applies (tool set, thinking mode,
# context, verification depth, candidate source); none of them is "try harder".
SIGNAL_PREFERENCE = {
    "repeated_call": ["use_cached_result", "enumerate"],
    "failing_tool": ["switch_tool", "enumerate"],
    "identical_edit": ["inject_counterexample", "fresh_restart"],
    "circular": ["reframe", "fresh_restart", "diverse_candidates"],
    "circular_planning": ["force_action", "fresh_restart", "diverse_candidates"],
    "repetitive_reasoning": ["force_action", "enumerate", "fresh_restart"],
    "excessive_reconsideration": ["force_action", "enumerate", "fresh_restart"],
    "deliberation_without_action": ["force_action", "enumerate"],
    "oscillation": ["enumerate", "diverse_candidates", "fresh_restart"],
    "rediscovered_fact": ["pin_facts"],
    "revising_correct_work": ["freeze_correct"],
    "premature_confidence": ["escalate_verification"],
    "no_progress": ["inject_counterexample", "reframe", "enumerate", "fresh_restart", "diverse_candidates"],
    "stagnating": ["inject_counterexample", "enumerate", "fresh_restart", "diverse_candidates"],
}
SIGNAL_PRIORITY = ["premature_confidence", "revising_correct_work", "oscillation", "failing_tool", "repeated_call", "identical_edit",
                   "circular_planning", "circular", "deliberation_without_action", "repetitive_reasoning",
                   "excessive_reconsideration", "rediscovered_fact", "no_progress", "stagnating"]
DETERMINISTIC_TOOLS = ("python_exec", "calculator")
REPEATABLE = ("use_cached_result", "pin_facts", "escalate_verification", "freeze_correct")
# Signals the solve loop answers immediately (inside the attempt); the rest are answered when choosing the repair strategy.
IMMEDIATE_SIGNALS = frozenset({"repeated_call", "failing_tool", "rediscovered_fact", "identical_edit"})
# Read-only tools whose third identical call may be served from the harness cache (any other tool call clears the cache).
CACHEABLE_TOOLS = frozenset({"calculator", "fs_list", "fs_read", "fs_search", "history_get", "context_read", "artifact_read",
                             "tool_search", "symbol_search", "repo_map"})


@dataclass
class Strategy:
    name: str
    reason: str = ""
    effect: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {"strategy": self.name, "reason": self.reason, "effect": self.effect}


def strategy_effect(name: str, *, available_tools: list[str] | None = None, failing_tool: str | None = None) -> dict:
    """The concrete change a strategy makes. Keys the orchestrator applies:
    active_tools (restrict the callable set), think (override thinking mode), require_tool, clear_loop, temp_boost, use_cache,
    pin_facts, restore_candidate, escalate (run reviewer + adversarial generation + extra mutation), counterexample (lead the
    repair message with the minimal failing input), message (instruction paired with the mechanical change)."""
    tools = list(available_tools or [])
    det = [t for t in DETERMINISTIC_TOOLS if (not tools or t in tools)]
    if name == "use_cached_result":
        return {"use_cache": True, "message": "Identical calls are now answered from the harness cache; use the result you already have."}
    if name == "switch_tool":
        keep = [t for t in tools if t != failing_tool] or list(det)
        for t in det:
            if t not in keep:
                keep.append(t)
        return {"active_tools": keep, "drop_tools": [failing_tool] if failing_tool else [],
                "message": f"{failing_tool or 'The failing tool'} is disabled for this task; achieve the result with the remaining tools."}
    if name == "enumerate":
        return {"active_tools": det, "think": False, "require_tool": True,
                "message": "Stop reasoning about it. Decide by computation: write a brute-force/exhaustive check in python_exec "
                           "(or calculator) and report what it prints."}
    if name == "force_action":
        return {"think": False, "require_tool": True,
                "message": "Act now: call a tool or submit the answer. Further deliberation without action is not allowed this turn."}
    if name == "inject_counterexample":
        return {"counterexample": True, "think": False,
                "message": "Work from the concrete counterexample below, not from your previous reasoning."}
    if name == "freeze_correct":
        return {"restore_candidate": True, "freeze_passing": True,
                "message": "Your previous candidate passed these checks; they are frozen. Revert to it and change ONLY what fails."}
    if name == "pin_facts":
        return {"pin_facts": True, "message": "Established facts are pinned in the working state; do not re-derive them."}
    if name == "escalate_verification":
        return {"escalate": True, "message": "The claim of correctness is not supported by the verification result."}
    if name == "reframe":
        return {"temp_boost": 0.25, "message": "Use a fundamentally different method."}
    if name == "fresh_restart":
        return {"clear_loop": True, "message": "Start over with a fresh approach."}
    if name == "diverse_candidates":
        return {"fresh_context_candidates": True}
    return {}


def strategy_for(signals: list, used: list[str], max_candidates: int = 2, *, available_tools: list[str] | None = None,
                 failing_tool: str | None = None) -> Strategy:
    """Choose the next strategy for the strongest signal that still has an unused strategy; fall back to the legacy ladder."""
    kinds = [getattr(s, "kind", s) for s in signals]
    for kind in SIGNAL_PRIORITY:
        if kind not in kinds:
            continue
        for name in SIGNAL_PREFERENCE.get(kind, []):
            if name in used and name not in REPEATABLE:
                continue
            if name == "diverse_candidates" and max_candidates < 2:
                continue
            return Strategy(name, f"signal {kind}", strategy_effect(name, available_tools=available_tools, failing_tool=failing_tool))
    name = next_strategy(used, max_candidates)
    return Strategy(name, "escalation ladder", strategy_effect(name, available_tools=available_tools))


def next_strategy(used: list[str], max_candidates: int) -> str:
    for s in STRATEGIES:
        if s in used:
            continue
        if s == "diverse_candidates" and max_candidates < 2:
            continue
        return s
    return "stop"


# ------------------------------------------------------------------------------ SS9.2 progress measurement
@dataclass
class ProgressTracker:
    """Measures progress toward the user's objective from VERIFIED REQUIREMENTS only. Token counts, elapsed time and
    tool-call counts are deliberately not inputs."""
    requirements: dict
    status: dict = field(default_factory=dict)       # rid -> open | verified | failing | unverified
    evidence: dict = field(default_factory=dict)     # rid -> [check ids]
    history: list = field(default_factory=list)      # [{version, verified, failing, unverified}]

    def __post_init__(self):
        for rid in self.requirements:
            self.status.setdefault(rid, "open")
            self.evidence.setdefault(rid, [])

    def update(self, report, version: int) -> None:
        trace = getattr(report, "traceability", {}) or {}
        for rid in self.requirements:
            res = (getattr(report, "coverage", {}) or {}).get(rid)
            self.status[rid] = {"pass": "verified", "fail": "failing"}.get(res, "unverified")
            self.evidence[rid] = list(trace.get(rid, []))
            if self.status[rid] == "verified" and not self.evidence[rid]:
                self.status[rid] = "unverified"            # no evidence, no milestone
        self.history.append({"version": version, **self.counts()})

    def counts(self) -> dict:
        c = Counter(self.status.values())
        return {"verified": c["verified"], "failing": c["failing"], "unverified": c["unverified"] + c["open"]}

    def objective_coverage(self) -> float | None:
        if not self.requirements:
            return None
        return self.counts()["verified"] / len(self.requirements)

    def stagnating(self) -> bool:
        h = self.history
        return len(h) >= 3 and h[-1]["verified"] <= h[-3]["verified"] and h[-1]["failing"] >= h[-3]["failing"]

    def remaining_work(self) -> dict:
        remaining = len(self.requirements) - self.counts()["verified"]
        rate = None
        if len(self.history) >= 2:
            rate = (self.history[-1]["verified"] - self.history[0]["verified"]) / (len(self.history) - 1)
        rounds = (math.ceil(remaining / rate) if rate and rate > 0 else (0 if remaining == 0 else None))
        return {"requirements_remaining": remaining, "estimated_rounds": rounds,
                "basis": "verified-requirement gain per candidate" if rate else "no measured gain yet"}

    def stop_condition(self, *, budget_reason: str | None = None, cancelled: bool = False, no_strategy: bool = False,
                       ledger_violations: int = 0) -> dict:
        if cancelled:
            return {"stop": True, "reason": "cancelled", "detail": "stopped by the user"}
        if ledger_violations:
            return {"stop": False, "reason": "constraint_violated", "detail": f"{ledger_violations} hard constraint(s) violated"}
        if self.requirements and all(v == "verified" for v in self.status.values()):
            return {"stop": True, "reason": "all_requirements_verified", "detail": "every requirement has executable evidence"}
        if budget_reason:
            return {"stop": True, "reason": "budget_exhausted", "detail": budget_reason}
        if no_strategy:
            return {"stop": True, "reason": "no_strategy_left", "detail": "repeated non-progress and every strategy was tried"}
        if self.stagnating():
            return {"stop": False, "reason": "stagnating", "detail": "verified requirements have not increased over 3 candidates"}
        return {"stop": False, "reason": "in_progress", "detail": ""}

    def to_dict(self, **stop_kw) -> dict:
        return {"requirements": {rid: {"text": self.requirements[rid], "status": self.status[rid], "evidence": self.evidence[rid]}
                                 for rid in self.requirements},
                "objective_coverage": self.objective_coverage(), "counts": self.counts(),
                "remaining_work": self.remaining_work(), "stagnating": self.stagnating(),
                "stop_condition": self.stop_condition(**stop_kw), "history": self.history[-12:]}
