"""Hybrid task router: deterministic features first, an inexpensive model classification only when the
features are inconclusive, explicit user overrides always win.

Modes:
  chat           immediate conversational reply, streamed, no tools
  standard       single reasoned generation + text-level checks
  tools          tool-assisted loop, no verification plan
  verify_first   verification plan frozen before solving; structured solution required
  research       web/doc retrieval tools, evidence tracking, citations required
  software       repository tools, read-before-write, tests run, test-integrity checks
  autonomous     durable background job (task graph), returns a job id
  multi_agent    planner decomposes into a task graph executed in the foreground by role-specific models
  workflow       user-defined workflow file
"""
from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field

from .router import KIND_PATTERNS, classify_kind

MODES = ("chat", "standard", "tools", "verify_first", "research", "software", "autonomous", "multi_agent", "workflow")

R_CONSTRAINT = r"\b(must|exactly|at (most|least)|no more than|only|without|never|always|each|every|minimum|maximum|optimal|unique)\b"
R_RISK = (r"\b(delete|remove|rm -rf|drop table|format|wipe|send|email|post|publish|deploy|production|pay|purchase|"
          r"transfer|credential|password|secret|sudo|registry|overwrite)\b")
R_VERIFIABLE = (r"\b(prove|calculate|compute|solve|how many|count|find (the )?(smallest|largest|minimum|maximum|shortest)|"
                r"puzzle|weighing|schedule|shortest path|optimal|constraint|satisf|exactly|equation|integral|probability|"
                r"decision tree|every case|all cases|test cases?|unit tests?|function|algorithm)\b")
R_TOOLS = r"\b(file|folder|directory|path|run|execute|workspace|repo|repository|csv|json|spreadsheet|log|script)\b|[\w./\\-]+\.\w{1,5}\b"
R_RESEARCH = r"\b(latest|current|today|news|sources?|cite|citations?|references?|look up|search|web|online|according to|evidence)\b"
R_SOFTWARE = (r"\b(repo|repository|codebase|refactor|bug|stack ?trace|failing tests?|pull request|commit|diff|lint|"
              r"compile|build|module|package|traceback)\b")
R_LONG = r"\b(overnight|in the background|every (day|hour|week|morning)|monitor|keep (checking|watching)|entire project|end-to-end|multi-?step project)\b"
R_FOLLOWUP = r"^\s*(and|also|now|then|but|ok(ay)?|fix|again|same|that|it|this|those|redo|try again|continue)\b"
R_VAGUE = r"\b(something|stuff|things?|whatever|somehow|etc|make it better|improve it)\b"
R_SIMPLE_ARITH = r"^\s*(what('?s| is)\s+)?-?\d+(\.\d+)?\s*[-+*/x×÷^]\s*-?\d+(\.\d+)?\s*\??\s*$"
GREETING = r"^\s*(hi|hello|hey|yo|thanks|thank you|ty|ok|okay|cool|nice|great|good (morning|night|evening|afternoon))\b[\s!.?]*$"

CLASSIFIER_SCHEMA = {
    "type": "object",
    "properties": {"mode": {"type": "string", "enum": list(MODES[:6])}, "difficulty": {"type": "number"},
                   "needs_tools": {"type": "boolean"}, "verifiable": {"type": "boolean"}, "ambiguous": {"type": "boolean"},
                   "risk": {"type": "string", "enum": ["low", "medium", "high"]}, "reason": {"type": "string"}},
    "required": ["mode", "difficulty", "needs_tools", "verifiable", "ambiguous", "risk"],
}
CLASSIFIER_PROMPT = """Classify the user's request for an execution harness. Do not answer it.
mode: chat (small talk / trivial), standard (needs thought, no tools, nothing mechanically checkable),
tools (needs files/code execution/calculation but no formal verification), verify_first (has a checkable correct
answer: math, puzzles, constraints, algorithms, schedules), research (needs external sources), software (work in a code repository).
difficulty: 0.0 (trivial) to 1.0 (expert, many constraints, easy to get subtly wrong). Short requests can be very hard.
Return JSON only."""


@dataclass
class Decision:
    mode: str
    task_kind: str
    difficulty: float
    confidence: float
    reason: str
    risk: str = "low"
    ambiguous: bool = False
    verifiable: bool = False
    needs_tools: bool = False
    profile: str | None = None
    source: str = "heuristic"     # heuristic | model | override
    features: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return asdict(self)


def features(text: str, history: list[dict]) -> dict:
    low = text.lower()
    return {
        "chars": len(text),
        "kind": classify_kind(text),
        "kind_hits": {k: len(re.findall(p, low)) for k, p in KIND_PATTERNS.items()},
        "constraints": len(re.findall(R_CONSTRAINT, low)),
        "numbers": len(re.findall(r"\d+(?:\.\d+)?", text)),
        "code_block": "```" in text,
        "risk_hits": re.findall(R_RISK, low)[:5],
        "verifiable_hits": len(re.findall(R_VERIFIABLE, low)),
        "tool_hits": len(re.findall(R_TOOLS, low)),
        "research_hits": len(re.findall(R_RESEARCH, low)),
        "software_hits": len(re.findall(R_SOFTWARE, low)),
        "long_running": bool(re.search(R_LONG, low)),
        "followup": bool(re.search(R_FOLLOWUP, low)) and bool(history),
        "vague": len(re.findall(R_VAGUE, low)),
        "steps": len(re.findall(r"(?m)^\s*(\d+[.)]|[-*])\s+", text)) + len(re.findall(r"\b(then|after that|finally)\b", low)),
        "simple_arith": bool(re.match(R_SIMPLE_ARITH, low)),
        "greeting": bool(re.match(GREETING, low)),
        "question": text.strip().endswith("?"),
        "text": text[:500],
    }


def heuristic(text: str, history: list[dict], prev_mode: str | None = None) -> Decision:
    f = features(text, history)
    kind = f["kind"]
    risk = "high" if len(f["risk_hits"]) >= 2 else "medium" if f["risk_hits"] else "low"
    difficulty = min(1.0, 0.08 * f["constraints"] + 0.15 * min(f["verifiable_hits"], 3) + 0.02 * min(f["numbers"], 10)
                     + 0.05 * min(f["steps"], 6) + (0.15 if f["code_block"] else 0) + min(f["chars"], 4000) / 20000)
    ambiguous = f["vague"] >= 2 or (f["chars"] < 25 and not f["greeting"] and not history and not f["simple_arith"])
    d = lambda mode, conf, reason, **kw: Decision(mode, kind, difficulty, conf, reason, risk, ambiguous,
                                                  f["verifiable_hits"] > 0, f["tool_hits"] > 0, features=f, **kw)
    if f["greeting"]:
        return d("chat", 0.95, "greeting/acknowledgement")
    if f["simple_arith"]:
        return d("tools", 0.9, "simple arithmetic: calculator, no planning")
    if f["followup"] and prev_mode and prev_mode not in ("chat",):
        return d(prev_mode, 0.7, f"follow-up to a {prev_mode} turn")
    if f["long_running"]:
        return d("autonomous", 0.75, "long-running or recurring work")
    if f["software_hits"] >= 2 or (f["software_hits"] and f["tool_hits"]):
        return d("software", 0.8, "repository/software engineering request")
    if f["research_hits"] >= 2 and kind not in ("code", "math"):
        return d("research", 0.75, "needs external sources")
    if kind in ("math", "code") or f["verifiable_hits"] >= 2:
        conf = 0.85 if f["verifiable_hits"] >= 2 else 0.65
        if kind == "code" and not f["verifiable_hits"] and f["tool_hits"]:
            return d("tools", 0.6, "code with files but no checkable spec")
        return d("verify_first", conf, "mechanically checkable answer exists")
    if f["tool_hits"] >= 2 or f["code_block"]:
        return d("tools", 0.7, "needs files or execution")
    if kind in ("writing", "planning", "research") or f["chars"] > 400:
        return d("standard", 0.6, f"{kind} request without checkable output")
    if f["chars"] < 160 and f["question"] and not f["verifiable_hits"]:
        return d("chat", 0.7, "short question, no constraints") if difficulty < 0.15 and not f["constraints"] and not f["numbers"] else d("standard", 0.55, "short question")
    return d("standard", 0.45, "default")


def parse_override(text: str) -> tuple[str | None, str | None, str]:
    """'/mode research …', '/profile max …', legacy '/direct' '/agent'. Returns (mode, profile, remaining text)."""
    mode = profile = None
    t = text.strip()
    changed = True
    while changed:
        changed = False
        m = re.match(r"^/(mode)\s+(\w+)\s*", t)
        if m and m.group(2) in MODES:
            mode, t, changed = m.group(2), t[m.end():], True
        m = re.match(r"^/(profile)\s+(speed|balanced|high|max)\s*", t)
        if m:
            profile, t, changed = m.group(2), t[m.end():], True
        if t.lower().startswith("/direct"):
            mode, t, changed = "chat", t[7:].strip(), True
        if t.lower().startswith("/agent"):
            mode, t, changed = "verify_first", t[6:].strip(), True
        for name in MODES:
            if t.lower().startswith(f"/{name} ") or t.lower() == f"/{name}":
                mode, t, changed = name, t[len(name) + 1:].strip(), True
    return mode, profile, t


class HybridRouter:
    def __init__(self, classify_fn=None, threshold: float = 0.6):
        """classify_fn(text, history) -> dict per CLASSIFIER_SCHEMA, or None. Used only below `threshold` confidence."""
        self.classify_fn = classify_fn
        self.threshold = threshold

    def decide(self, text: str, history: list[dict], prev_mode: str | None = None,
               forced_mode: str | None = None, forced_profile: str | None = None) -> Decision:
        if forced_mode:
            dec = heuristic(text, history, prev_mode)
            dec.mode, dec.source, dec.confidence, dec.reason = forced_mode, "override", 1.0, "explicit user override"
            dec.profile = forced_profile
            return dec
        dec = heuristic(text, history, prev_mode)
        dec.profile = forced_profile
        if dec.confidence < self.threshold and self.classify_fn is not None:
            try:
                m = self.classify_fn(text, history)
            except Exception as e:  # classifier failure must never block a turn
                dec.reason += f" (model classifier failed: {e})"
                return dec
            if m and m.get("mode") in MODES:
                dec.features["heuristic_mode"] = dec.mode
                dec.mode = m["mode"]
                dec.difficulty = max(dec.difficulty, float(m.get("difficulty", dec.difficulty)))
                dec.ambiguous = bool(m.get("ambiguous", dec.ambiguous))
                dec.verifiable = bool(m.get("verifiable", dec.verifiable))
                dec.needs_tools = bool(m.get("needs_tools", dec.needs_tools))
                if m.get("risk") in ("low", "medium", "high"):
                    dec.risk = max(dec.risk, m["risk"], key=["low", "medium", "high"].index)
                dec.source, dec.confidence = "model", 0.75
                dec.reason = "model classification: " + str(m.get("reason", ""))[:200]
        return dec


def default_profile(dec: Decision, configured: str) -> str:
    if dec.profile:
        return dec.profile
    if dec.mode == "chat":
        return "speed"
    if configured == "auto":
        if dec.difficulty >= 0.6 or dec.risk == "high":
            return "high"
        if dec.difficulty < 0.15 and dec.mode in ("tools", "standard"):
            return "speed"
        return "balanced"
    return configured


# ------------------------------------------------------------------------------ SS8 adaptive computation allocation
EXECUTION_MODES = ("direct", "lightweight_reasoning", "tool_assisted", "structured_planning", "deterministic_verification",
                   "search_based", "multi_candidate", "independent_review", "iterative_repair", "autonomous_development",
                   "long_running_research")


@dataclass
class Allocation:
    """What computation a task is worth. Everything not listed here costs nothing: no contract call, no verification plan, no
    reviewer, no second candidate."""
    execution_mode: str
    compile_contract: bool
    plan_verification: bool
    review: str                     # never | conditional | always
    candidates: int
    deterministic_tool: dict | None = None
    trivial: bool = False
    reasons: list = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)


def is_trivial(dec: Decision) -> bool:
    """Simple requests must incur minimal harness overhead: no constraints, no checkable structure, low risk, low difficulty."""
    f = dec.features or {}
    if dec.mode not in ("chat", "standard", "tools") or dec.risk != "low" or dec.ambiguous:
        return False
    if f.get("simple_arith") or f.get("greeting"):
        return True
    return (dec.difficulty < 0.12 and not f.get("constraints") and not f.get("verifiable_hits") and not f.get("code_block")
            and not f.get("steps") and not f.get("research_hits") and not f.get("software_hits"))


def deterministic_tool_for(text: str) -> dict | None:
    """A deterministic tool that can replace model reasoning for this request, or None. Cheaper and exact."""
    t = (text or "").strip()
    if re.match(R_SIMPLE_ARITH, t.lower()):
        expr = re.sub(r"(?i)^\s*what('?s| is)\s+", "", t).rstrip("? ")
        expr = re.sub(r"[xX]", "*", expr)
        return {"tool": "calculator", "arguments": {"expression": expr}, "reason": "exact arithmetic"}
    low = t.lower()
    if re.search(r"\b(how many|count|smallest|largest|shortest|minimum|maximum|prime|mod(ulo)?|factorial|sum of|permutations?|"
                 r"combinations?)\b", low) and len(re.findall(r"\d+", t)) >= 2:
        return {"tool": "python_exec", "reason": "bounded counting/search is cheaper and exact when computed"}
    return None


def allocate(dec: Decision, params: dict | None = None, flags: dict | None = None) -> Allocation:
    """Decide the amount of planning/verification/review for a routed task from complexity, risk and uncertainty."""
    params, flags = params or {}, flags or {}
    max_c = int(params.get("max_candidates", 1))
    why = []
    tool = deterministic_tool_for(dec.features.get("text", "")) if dec.features else None
    if is_trivial(dec):
        mode = "direct" if dec.mode in ("chat", "standard") else "tool_assisted"
        return Allocation(mode, False, False, "never", 1, tool, True, ["trivial request: zero planning/review overhead"])
    if dec.mode == "chat":
        return Allocation("direct", False, False, "never", 1, None, False, ["conversational"])
    if dec.mode == "standard":
        review = "conditional" if dec.risk != "low" or dec.difficulty >= 0.6 else "never"
        if dec.difficulty >= 0.65 or dec.features.get("steps", 0) >= 3:
            return Allocation("structured_planning", False, False, review, 1, None, False,
                              ["complex non-executable objective benefits from an explicit execution plan"])
        return Allocation("lightweight_reasoning", False, False, review, 1, None, False, ["no checkable structure"])
    if dec.mode == "research":
        return Allocation("long_running_research", True, False, "conditional", 1, None, False, ["needs evidence"])
    if dec.mode in ("software", "autonomous", "multi_agent", "workflow"):
        return Allocation("autonomous_development", True, bool(params.get("plan_verification")), "conditional",
                          max_c if dec.difficulty >= 0.5 else 1, None, False, [f"{dec.mode} work"])
    if dec.mode == "tools":
        plan = bool(dec.verifiable and params.get("plan_verification"))
        execution = "structured_planning" if not plan and (dec.difficulty >= 0.65 or dec.features.get("steps", 0) >= 3) else "tool_assisted"
        return Allocation(execution, True, plan, "conditional" if dec.risk != "low" or dec.features.get("constraints") else "never",
                          1, tool, False, ["tools needed; contract compiled because constraints/risk are present"])
    # verify_first
    review = "always" if dec.risk == "high" else "conditional"
    if (flags.get("adaptive", True) and max_c >= 3 and dec.risk == "low" and dec.difficulty >= 0.5
            and dec.task_kind in ("math", "planning") and not dec.features.get("software_hits")
            and dec.features.get("research_hits", 0) <= 1 and re.search(
                r"\b(decision tree|enumerat\w*|search space|shortest path|optimal|combinatorial|constraint satisfaction)\b",
                dec.features.get("text", ""), re.I)):
        return Allocation("search_based", True, True, review, max_c, tool, False,
                          ["bounded verifier-guided tree search for a difficult checkable objective"])
    why.append("checkable answer: verification plan frozen before solving")
    return Allocation("deterministic_verification", True, True, review, max_c if dec.difficulty >= 0.5 else 1, tool, False, why)


def estimate_uncertainty(status: str, coverage_fraction: float | None = None, risk: str = "low") -> float:
    """0 (certain) .. 1 (no idea). Derived from the verification outcome, never from token counts or elapsed time."""
    from .verification import base as vb
    base = {vb.DETERMINISTIC: 0.05, vb.PARTIAL: 0.45, vb.EVIDENCE: 0.4, vb.REVIEWED: 0.6, vb.INCONCLUSIVE: 0.75,
            vb.UNVERIFIED: 0.8, vb.UNAVAILABLE: 0.85, vb.FAILED: 0.9}.get(status, 0.8)
    if coverage_fraction is not None:
        base = max(base, 1.0 - coverage_fraction) if status != vb.DETERMINISTIC else base
    return min(1.0, base + {"low": 0.0, "medium": 0.05, "high": 0.1}.get(risk, 0.0))


def second_candidate_worthwhile(status: str, *, candidates_so_far: int, max_candidates: int, uncertainty: float,
                                budget_left: bool = True, repair_abandoned: bool = False) -> tuple[bool, str]:
    """A second candidate costs a full solve. Only buy it when verification is inconclusive/uncertain, or a repair line was
    abandoned; never when the first candidate is proved or simply failed in a repairable way."""
    from .verification import base as vb
    if not budget_left or candidates_so_far >= max_candidates:
        return False, "no candidate budget"
    if status == vb.DETERMINISTIC:
        return False, "first candidate is proved"
    if repair_abandoned:
        return True, "repair line abandoned; an independent attempt is the alternative"
    if status == vb.FAILED:
        return False, "failure is concrete: repair instead of re-rolling"
    if status in (vb.UNAVAILABLE, vb.UNVERIFIED):
        return False, "a second candidate cannot be judged better when the verifier is down or nothing is checkable"
    if status == vb.INCONCLUSIVE or uncertainty >= 0.6:
        return True, f"verification {status} (uncertainty {uncertainty:.2f}); an independent candidate adds evidence"
    return False, "uncertainty low enough"


def reviewer_needed(dec_risk: str, *, ambiguous: bool, has_constraints: bool, status: str, independent_model: bool,
                    policy: str = "conditional") -> tuple[bool, str]:
    """An independent model review is expensive judgement, not proof. Use it when risk/uncertainty warrant it and no
    deterministic proof already covers the objective."""
    from .verification import base as vb
    if policy == "never":
        return False, "disabled for this task"
    if status == vb.DETERMINISTIC:
        return False, "deterministic proof already covers the objective"
    if policy == "always":
        return True, "high-risk task"
    if dec_risk != "low" or ambiguous:
        return True, "risk/ambiguity"
    if has_constraints and status in (vb.UNVERIFIED, vb.INCONCLUSIVE, vb.PARTIAL, vb.REVIEWED, vb.UNAVAILABLE):
        return True, "hard constraints that no executable check covers"
    return False, "low risk and nothing to judge"


def repair_or_abandon(failure_counts: list[int], repairs_left: int, *, signals: list[str] | None = None) -> tuple[str, str]:
    """Repair while failures shrink; change approach when they do not; stop when nothing is left."""
    signals = signals or []
    if repairs_left <= 0:
        return "abandon", "repair budget spent"
    if len(failure_counts) < 2:
        return "repair", "first failure: a concrete counterexample is available"
    shrinking = failure_counts[-1] < failure_counts[-2]
    if shrinking:
        return "repair", f"failures shrank {failure_counts[-2]} -> {failure_counts[-1]}"
    if any(s in ("oscillation", "revising_correct_work") for s in signals):
        return "escalate", "repairs undo earlier correct work"
    if len(failure_counts) >= 3 and failure_counts[-1] >= failure_counts[-3]:
        return "abandon", "failures did not shrink over two repairs: abandon this approach"
    return "repair", "failures did not shrink yet; one more targeted repair"


def more_reasoning_likely_helps(failure_counts: list[int], signals: list[str]) -> bool:
    """Extra reasoning helps while it produces measurable progress; repetition signals mean it will only restate itself."""
    if any(s in ("circular", "circular_planning", "repetitive_reasoning", "excessive_reconsideration",
                 "deliberation_without_action", "no_progress") for s in signals):
        return False
    return len(failure_counts) < 2 or failure_counts[-1] < failure_counts[-2]


def more_evidence_needed(report) -> bool:
    """True when the verdict is limited by missing evidence (ungrounded numbers, unquoted citations) rather than by defects."""
    return any(c.status == "unverifiable" and (c.check_id.startswith("grounded:") or c.check_id.startswith("citations"))
               for c in getattr(report, "checks", []))
