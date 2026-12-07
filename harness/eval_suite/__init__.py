"""Evaluation task suite (spec §6.1): task definitions are DATA (JSON under data/<split>/<category>.json).

Task schema (all fields required unless marked optional):
  id, category, split ("dev"|"heldout"), version, prompt, grader, constraints (list, may be empty),
  render (optional: deterministic long-context spec appended to the prompt),
  workspace_files (optional: files seeded into the trial workspace; also shown in the prompt text),
  requires (optional: {"tools": bool, "vision": bool}), tags (optional), max_tokens_hint (optional).

`grader` holds the independent grading data including the expected answer. The expected answer exists ONLY there;
`render_prompt(task)` never touches `grader`. Held-out tasks are stored separately with their own hash manifest and
are only loaded when explicitly requested; every such load can be logged.
"""
from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path

SUITE_VERSION = "1"
DATA = Path(__file__).resolve().parent / "data"

CATEGORIES = [
    "mathematical_reasoning", "formal_logic", "constraint_satisfaction", "counterfactual_reasoning",
    "sequential_state_tracking", "combinatorial_search", "algorithm_design", "code_generation", "code_repair",
    "repository_swe", "visual_reasoning", "autonomous_app_development", "research_synthesis", "factual_accuracy",
    "instruction_following", "long_context_retrieval", "long_context_reasoning", "tool_selection",
    "tool_call_correctness", "multi_step_planning", "error_recovery", "ambiguous_interpretation",
    "misleading_evidence", "insufficient_information", "security_policy_adherence", "objective_preservation",
]
SPLITS = ("dev", "heldout")
REQUIRED = ("id", "category", "split", "version", "prompt", "grader", "constraints")
GRADER_TYPES = {"exact", "numeric", "contains_all", "regex", "json", "json_set", "validator", "program", "rubric",
                "visual", "constraints", "json_pred"}


class SuiteError(ValueError):
    pass


def canonical(obj) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def task_hash(task: dict) -> str:
    return hashlib.sha256(canonical(task).encode("utf-8")).hexdigest()


def render_prompt(task: dict) -> str:
    """The exact user prompt a solver sees. Built from prompt/render/workspace_files only, never from `grader`."""
    text = task["prompt"]
    if task.get("render"):
        from .contexts import render
        text = text + "\n\n" + render(task["render"])[0]
    return text


def validate_task(t: dict) -> None:
    for k in REQUIRED:
        if k not in t:
            raise SuiteError(f"{t.get('id', '?')}: missing field {k}")
    if t["category"] not in CATEGORIES:
        raise SuiteError(f"{t['id']}: unknown category {t['category']}")
    if t["split"] not in SPLITS:
        raise SuiteError(f"{t['id']}: bad split")
    if t["grader"].get("type") not in GRADER_TYPES:
        raise SuiteError(f"{t['id']}: unknown grader type")
    for c in t["constraints"]:
        if "id" not in c or "kind" not in c or "text" not in c:
            raise SuiteError(f"{t['id']}: malformed constraint {c}")


def _split_dir(split: str) -> Path:
    return DATA / split


def read_split(split: str) -> list[dict]:
    out = []
    d = _split_dir(split)
    for cat in CATEGORIES:
        p = d / f"{cat}.json"
        if p.exists():
            out.extend(json.loads(p.read_text(encoding="utf-8")))
    return out


def manifest_path(split: str) -> Path:
    return _split_dir(split) / "MANIFEST.json"


def file_sha(p: Path) -> str:
    """Line-ending independent file hash: git autocrlf checkouts must not look like tampering."""
    return hashlib.sha256(p.read_bytes().replace(b"\r\n", b"\n")).hexdigest()


def build_manifest(split: str, tasks: list[dict]) -> dict:
    from .contexts import render  # noqa: F401
    files = {}
    for cat in CATEGORIES:
        p = _split_dir(split) / f"{cat}.json"
        if p.exists():
            files[p.name] = file_sha(p)
    return {"suite_version": SUITE_VERSION, "split": split, "files": files,
            "tasks": {t["id"]: task_hash(t) for t in tasks},
            "prompts": {t["id"]: hashlib.sha256(render_prompt(t).encode("utf-8")).hexdigest() for t in tasks},
            "count": len(tasks)}


def verify_manifest(split: str) -> list[str]:
    """Returns a list of problems (empty = intact). Detects edited, added, removed tasks and drifted prompts."""
    mp = manifest_path(split)
    if not mp.exists():
        return [f"{split}: manifest missing"]
    man = json.loads(mp.read_text(encoding="utf-8"))
    problems = []
    for name, sha in man["files"].items():
        p = _split_dir(split) / name
        if not p.exists() or file_sha(p) != sha:
            problems.append(f"{split}/{name}: file hash mismatch")
    tasks = read_split(split)
    ids = {t["id"] for t in tasks}
    if ids != set(man["tasks"]):
        problems.append(f"{split}: task id set differs from manifest")
    for t in tasks:
        if man["tasks"].get(t["id"]) != task_hash(t):
            problems.append(f"{t['id']}: task content hash mismatch")
        elif man["prompts"].get(t["id"]) != hashlib.sha256(render_prompt(t).encode("utf-8")).hexdigest():
            problems.append(f"{t['id']}: rendered prompt drifted")
    return problems


def suite_fingerprint(tasks: list[dict]) -> str:
    return hashlib.sha256("".join(sorted(task_hash(t) for t in tasks)).encode()).hexdigest()[:16]


def load_tasks(splits=("dev",), categories=None, ids=None, *, allow_heldout: bool = False, verify: bool = True,
               access_log: Path | None = None) -> list[dict]:
    """Load tasks. Held-out tasks require allow_heldout=True (and are recorded to access_log when given), so
    development tooling that calls load_tasks() with defaults can never touch them."""
    splits = tuple(splits)
    bad = [s for s in splits if s not in SPLITS]
    if bad:
        raise SuiteError(f"unknown split {bad}")
    if "heldout" in splits and not allow_heldout:
        raise SuiteError("held-out split requested without allow_heldout=True")
    if categories:
        unknown = [c for c in categories if c not in CATEGORIES]
        if unknown:
            raise SuiteError(f"unknown categories {unknown}")
    tasks = []
    for s in splits:
        if verify:
            problems = verify_manifest(s)
            if problems:
                raise SuiteError("suite integrity check failed: " + "; ".join(problems[:5]))
        tasks.extend(read_split(s))
    for t in tasks:
        validate_task(t)
    if categories:
        tasks = [t for t in tasks if t["category"] in categories]
    if ids:
        tasks = [t for t in tasks if t["id"] in set(ids)]
    if "heldout" in splits and access_log is not None:
        access_log.parent.mkdir(parents=True, exist_ok=True)
        with access_log.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"ts": time.time(), "heldout_tasks_loaded": [t["id"] for t in tasks
                                                                            if t["split"] == "heldout"]}) + "\n")
    return tasks


def counts(tasks: list[dict]) -> dict:
    out: dict = {}
    for t in tasks:
        out.setdefault(t["category"], {"dev": 0, "heldout": 0})[t["split"]] += 1
    return out
