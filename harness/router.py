"""Adaptive routing: cheap heuristics decide direct answer vs. plan/execute/verify.

Deliberately conservative toward the agentic path when anything is mechanically checkable,
and toward the direct path for conversation, so trivial requests pay no overhead.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

KIND_PATTERNS = {
    "code": r"\b(code|function|script|python|javascript|typescript|rust|c\+\+|bug|debug|refactor|compile|unit test|"
            r"implement|repo|class|api|regex|sql|html|css|\.py|\.js|\.ts|\.json|stack ?trace|exception)\b",
    "math": r"\b(calculate|compute|solve|prove|equation|integral|derivative|probability|how many|sum of|product of|"
            r"prime|modulo|mod \d|factorial|puzzle|weighings?|combinations?|permutations?|optimi[sz]e)\b|\d+\s*[\^*/×÷]\s*\d+",
    "research": r"\b(research|compare|analy[sz]e|evidence|sources?|literature|study|studies|explain why|pros and cons)\b",
    "writing": r"\b(write|draft|essay|email|letter|story|poem|blog|rewrite|edit|proofread|summari[sz]e)\b",
    "planning": r"\b(plan|schedule|roadmap|itinerary|steps to|strategy|timeline)\b",
}
AGENTIC_TRIGGERS = (r"\b(run|execute|test|build|create (a )?file|save|write (a |the )?(file|script|program)|fix|"
                    r"verify|check|implement|read (the )?file|in my workspace|folder|directory)\b")
GREETING = r"^\s*(hi|hello|hey|thanks|thank you|ok|okay|cool|nice|good (morning|night|evening))\b[\s!.?]*$"


@dataclass
class Route:
    kind: str        # direct | agentic
    task_kind: str
    reason: str


def classify_kind(text: str) -> str:
    low = text.lower()
    scores = {k: len(re.findall(p, low)) for k, p in KIND_PATTERNS.items()}
    best = max(scores, key=scores.get)
    return best if scores[best] > 0 else "chat"


def route(text: str) -> Route:
    t = text.strip()
    low = t.lower()
    if low.startswith("/direct"):
        return Route("direct", classify_kind(t), "user forced direct")
    if low.startswith("/agent"):
        return Route("agentic", classify_kind(t), "user forced agentic")
    if re.match(GREETING, low):
        return Route("direct", "chat", "greeting/acknowledgement")
    kind = classify_kind(t)
    if "```" in t:
        return Route("agentic", "code" if kind == "chat" else kind, "contains code block")
    if kind in ("code", "math"):
        return Route("agentic", kind, f"{kind} task: mechanically checkable")
    if re.search(AGENTIC_TRIGGERS, low):
        return Route("agentic", kind, "action/verification verb")
    if re.search(r"\d", t) and re.search(r"\b(total|average|percent|%|difference|ratio|per|days?|years?)\b", low):
        return Route("agentic", "math", "quantitative question")
    if len(t) > 600 or (kind in ("research", "planning") and len(t) > 200):
        return Route("agentic", kind, "long or multi-part request")
    return Route("direct", kind, "short conversational request")
