"""Authoring tool: regenerate data/<split>/<category>.json and the hash manifests.

    python -m harness.eval_suite.authoring.build

Each category yields 4 tasks: the first three are `dev`, the last is `heldout`. Generation is fully deterministic. Held-out
tasks are written to a separate directory with their own manifest and must not be inspected while tuning the harness.
Regenerating changes hashes: only do so deliberately, and bump SUITE_VERSION if task content changes.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

from .. import CATEGORIES, DATA, SUITE_VERSION, build_manifest, validate_task
from . import gen_a, gen_b, gen_c
from .refcheck import host_eval

SOURCES = {}
for mod in (gen_a, gen_b, gen_c):
    for name in dir(mod):
        if name.startswith("tasks_"):
            SOURCES[name[6:]] = getattr(mod, name)


def build_all() -> dict[str, list[dict]]:
    out = {"dev": [], "heldout": []}
    for cat in CATEGORIES:
        gen = SOURCES[cat]()
        if len(gen) != 4:
            raise SystemExit(f"{cat}: expected 4 tasks, got {len(gen)}")
        for i, t in enumerate(gen):
            split = "heldout" if i == 3 else "dev"
            task = {"id": f"{cat}.{split[0]}{i + 1}", "category": cat, "split": split, "version": SUITE_VERSION, **t}
            task.setdefault("tags", [])
            validate_task(task)
            out[split].append(task)
    return out


def selfcheck_repos(tasks) -> None:
    """Every repository task: reference passes all hidden cases (asserted at generation) and the original fails at least one."""
    repo = [t for t in tasks if t["grader"].get("kind") == "repo"]
    assert len(repo) == len(gen_b.REPO_REFS), "reference/task mismatch"
    for t, ref in zip(repo, gen_b.REPO_REFS):
        g = t["grader"]
        failing = 0
        for c in g["cases"]:
            try:
                got = host_eval(g["files"], g["prelude"], c["call"])
                failing += got != c["expected"]
            except Exception:
                failing += 1
        if failing == 0:
            raise SystemExit(f"{t['id']}: original repository already passes every hidden test")
        print(f"  {t['id']}: original fails {failing}/{len(g['cases'])} hidden cases; reference passes all")


def main() -> int:
    built = build_all()
    for split, tasks in built.items():
        d = DATA / split
        d.mkdir(parents=True, exist_ok=True)
        for old in d.glob("*.json"):
            old.unlink()
        for cat in CATEGORIES:
            rows = [t for t in tasks if t["category"] == cat]
            (d / f"{cat}.json").write_text(json.dumps(rows, indent=1, ensure_ascii=False, sort_keys=True) + "\n", encoding="utf-8")
        (d / "MANIFEST.json").write_text(json.dumps(build_manifest(split, tasks), indent=1, sort_keys=True) + "\n", encoding="utf-8")
        print(f"{split}: {len(tasks)} tasks")
    selfcheck_repos(built["dev"] + built["heldout"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
