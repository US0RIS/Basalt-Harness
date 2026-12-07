"""Evaluation conditions (spec §6): the five original conditions, component ablations of `full`, and `multi_agent`.

A condition is None (raw backend call) or {"mode", "profile", "flags", ["expect_mode"]} passed to Harness.ask().
Ablations are expressed as orchestrator flags. A flag only ablates something if the orchestrator reads it, so
`unenforced_flags()` inspects the orchestrator source; the runner refuses unenforced ablations unless explicitly
allowed (and then labels every row), because an ablation that changes nothing would silently report "full" twice.
"""
from __future__ import annotations

import re
from pathlib import Path

NO_ADAPT = {"adaptive": False}


def _full(**flags):
    return {"mode": None, "profile": None, "flags": dict(flags)}


CONDITIONS: dict = {
    "raw": None,
    "prompt": {"mode": "standard", "profile": "balanced",
               "flags": {"plan": False, "repairs": False, "reviewer": False, "adaptive": False}},
    "tools": {"mode": "tools", "profile": "balanced",
              "flags": {"plan": False, "repairs": False, "reviewer": False, "adaptive": False}},
    "tools_verify": {"mode": "verify_first", "profile": "balanced",
                     "flags": {"plan": True, "repairs": True, "reviewer": False, "adaptive": False}},
    "full": _full(),
    # --- component ablations: full minus exactly one component
    "full_no_planning": _full(plan=False),
    "full_no_verification": _full(verify=False),
    "full_no_repair": _full(repairs=False),
    "full_no_reviewer": _full(reviewer=False),
    "full_no_retrieval": _full(retrieval=False),
    "full_no_adaptive": {"mode": None, "profile": "balanced", "flags": {"adaptive": False}},
    "full_no_compaction": _full(compaction=False),
    # --- dynamic-subagent runtime (built separately; guarded at run time)
    "multi_agent": {"mode": "multi_agent", "profile": None, "flags": {}, "expect_mode": "multi_agent"},
    # --- legacy names kept for existing scripts and dashboards
    "full_no_review": _full(reviewer=False),
    "full_fixed_profile": {"mode": None, "profile": "balanced", "flags": {"adaptive": False}},
}
BASE_CONDITIONS = ("raw", "prompt", "tools", "tools_verify", "full")
ABLATIONS = tuple(c for c in CONDITIONS if c.startswith("full_") and c not in ("full_no_review", "full_fixed_profile"))
ARMS = ("unrestricted", "fixed")


def _orchestrator_source() -> str:
    try:
        return (Path(__file__).resolve().parents[1] / "orchestrator.py").read_text(encoding="utf-8")
    except OSError:
        return ""


def flag_enforced(flag: str, source: str | None = None) -> bool:
    """True if the orchestrator source reads flags['flag'] / flags.get('flag')."""
    src = _orchestrator_source() if source is None else source
    return re.search(rf"flags\[['\"]{re.escape(flag)}['\"]\]|flags\.get\(\s*['\"]{re.escape(flag)}['\"]", src) is not None


def unenforced_flags(condition: str, source: str | None = None) -> list[str]:
    spec = CONDITIONS[condition]
    if not spec:
        return []
    return [f for f, v in spec["flags"].items() if v is False and not flag_enforced(f, source)]


def describe(source: str | None = None) -> dict:
    out = {}
    for name, spec in CONDITIONS.items():
        out[name] = {"spec": spec, "unenforced_flags": unenforced_flags(name, source)}
    return out
