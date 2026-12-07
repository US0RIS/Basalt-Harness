"""Reproducible reasoning, executable-code and image inference benchmarks.

Expected values never enter model prompts. The code grader uses only a
self-tested isolation provider; absence of that provider is not a wrong answer.
"""
from __future__ import annotations

import base64
import random

from .eval_suite import load_tasks, render_prompt
from .eval_suite.graders import GradeContext, grade
from .imgcore import encode_png


def evaluation_items(which):
    groups = {"mathematics": "mathematical_reasoning", "coding": "code_generation"}
    items = []
    for kind, category in groups.items():
        if kind not in which:
            continue
        for task in load_tasks(("dev",), categories=[category]):
            items.append({"kind": kind, "id": task["id"], "messages": [{"role": "user", "content": render_prompt(task)}],
                          "task": task, "needs_grader": task["grader"]["type"] == "program",
                          "max_tokens": task.get("max_tokens_hint") or (3072 if kind == "coding" else 1536),
                          "check": lambda c, r, t=task: grade(t, c).correct})
    return items


def image_item(seed):
    """A color/position grid created from pixels, not a textual description."""
    rng = random.Random(seed)
    colors = [("red", (210, 35, 35)), ("blue", (35, 80, 220)), ("green", (30, 155, 55)),
              ("yellow", (235, 200, 20)), ("purple", (145, 55, 185)), ("orange", (230, 115, 20))]
    rng.shuffle(colors)
    size, cell = 192, 64
    grid = [rng.choice(colors) for _ in range(9)]
    rgb = bytearray()
    for y in range(size):
        for x in range(size):
            if x % cell < 3 or y % cell < 3 or x % cell >= cell - 3 or y % cell >= cell - 3:
                rgb.extend((255, 255, 255))
            else:
                rgb.extend(grid[(y // cell) * 3 + x // cell][1])
    image = base64.b64encode(encode_png(size, size, bytes(rgb))).decode("ascii")
    index = rng.randrange(9)
    row, col = divmod(index, 3)
    expected = grid[index][0]
    prompt = f"Inspect the attached 3-by-3 colored grid. What color is the cell in row {row+1}, column {col+1} (top-left is row 1, column 1)? Reply with only the color name."
    return {"kind": "multimodal", "id": "image-grid", "messages": [{"role": "user", "content": prompt, "images": [image]}],
            "max_tokens": 64, "needs_vision": True, "check": lambda c, r: c.strip().casefold().rstrip(".") == expected}


def grade_item(item, content, result, provider=None):
    if "task" in item:
        g = grade(item["task"], content, GradeContext(provider=provider))
        return g.correct, g.to_dict()
    correct = item["check"](content, result)
    return (None if correct is None else bool(correct)), {}


def grading_provider(adapter):
    from .sandbox import SandboxManager, select_grading_provider
    config = adapter.config
    return select_grading_provider(SandboxManager(config.data_path, config.sandbox))
