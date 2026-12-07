"""Counterfeit-coin decision trees: exhaustive validation and rendering from the validated tree.

Tree format (JSON):
  internal: {"weigh": [[left coins], [right coins]],
             "left_heavy": node, "balanced": node, "right_heavy": node}
  leaf:     {"coin": 7, "kind": "heavy"|"light"}   or   {"impossible": true}
"""
from __future__ import annotations

OUTCOMES = ("left_heavy", "balanced", "right_heavy")


def validate_tree(tree: dict, n: int = 12, max_weighings: int = 3) -> tuple[bool, list[str]]:
    """Simulate every (coin, heavy/light) state through the exact tree. Returns (ok, errors)."""
    errors: list[str] = []
    structural = _check_structure(tree, n, path="root")
    if structural:
        return False, structural
    for coin in range(1, n + 1):
        for kind in ("heavy", "light"):
            node, depth, trail = tree, 0, []
            while "weigh" in node:
                left, right = node["weigh"]
                w = lambda pan: sum(1 + ((0.1 if kind == "heavy" else -0.1) if c == coin else 0) for c in pan)
                wl, wr = w(left), w(right)
                outcome = "left_heavy" if wl > wr + 1e-9 else "right_heavy" if wr > wl + 1e-9 else "balanced"
                trail.append(outcome)
                node = node[outcome]
                depth += 1
            if depth > max_weighings:
                errors.append(f"coin {coin} {kind}: needed {depth} weighings (> {max_weighings})")
            if node.get("impossible"):
                errors.append(f"coin {coin} {kind}: reached an 'impossible' leaf via {trail}")
            elif node.get("coin") != coin or node.get("kind") != kind:
                errors.append(f"coin {coin} {kind}: tree concludes coin {node.get('coin')} {node.get('kind')} via {trail}")
    return not errors, errors


def _check_structure(node, n, path) -> list[str]:
    if not isinstance(node, dict):
        return [f"{path}: node is not an object"]
    if "weigh" in node:
        errs = []
        w = node["weigh"]
        if not (isinstance(w, list) and len(w) == 2 and all(isinstance(p, list) for p in w)):
            return [f"{path}: 'weigh' must be [[left], [right]]"]
        left, right = w
        allc = left + right
        if any(not isinstance(c, int) or not 1 <= c <= n for c in allc):
            errs.append(f"{path}: coin ids must be integers 1..{n}")
        if len(set(allc)) != len(allc):
            errs.append(f"{path}: a coin appears more than once in one weighing")
        if len(left) != len(right) or not left:
            errs.append(f"{path}: pans must hold the same, nonzero number of coins")
        for o in OUTCOMES:
            if o not in node:
                errs.append(f"{path}: missing branch '{o}'")
            else:
                errs += _check_structure(node[o], n, f"{path}.{o}")
        return errs
    if node.get("impossible") is True:
        return []
    if isinstance(node.get("coin"), int) and node.get("kind") in ("heavy", "light"):
        return []
    return [f"{path}: leaf must be {{coin, kind}} or {{impossible: true}}"]


def render_tree(tree: dict) -> str:
    """Prose generated FROM the validated tree, so explanation and procedure cannot diverge."""
    lines: list[str] = []

    def fmt(c):
        return ", ".join(map(str, c))

    def walk(node, depth, label):
        ind = "  " * depth
        if "weigh" in node:
            l, r = node["weigh"]
            lines.append(f"{ind}{label}Weigh {{{fmt(l)}}} vs {{{fmt(r)}}}:")
            for o, name in zip(OUTCOMES, ("Left side heavier", "Balanced", "Right side heavier")):
                walk(node[o], depth + 1, f"{name} → ")
        elif node.get("impossible"):
            lines.append(f"{ind}{label}(cannot happen)")
        else:
            lines.append(f"{ind}{label}coin {node['coin']} is {node['kind']}")

    walk(tree, 0, "")
    return "\n".join(lines)


def leaf(c, k):
    return {"coin": c, "kind": k}


IMP = {"impossible": True}


def reference_tree() -> dict:
    """A known-correct 12-coin, 3-weighing solution (validated in tests)."""
    def w3(a, b, lh, bal, rh):
        return {"weigh": [[a], [b]], "left_heavy": lh, "balanced": bal, "right_heavy": rh}
    balanced_first = {"weigh": [[9, 10, 11], [1, 2, 3]],
                      "left_heavy": w3(9, 10, leaf(9, "heavy"), leaf(11, "heavy"), leaf(10, "heavy")),
                      "balanced": w3(12, 1, leaf(12, "heavy"), IMP, leaf(12, "light")),
                      "right_heavy": w3(9, 10, leaf(10, "light"), leaf(11, "light"), leaf(9, "light"))}
    left_first = {"weigh": [[1, 2, 5], [3, 6, 9]],
                  "left_heavy": w3(1, 2, leaf(1, "heavy"), leaf(6, "light"), leaf(2, "heavy")),
                  "balanced": w3(7, 8, leaf(8, "light"), leaf(4, "heavy"), leaf(7, "light")),
                  "right_heavy": w3(3, 9, leaf(3, "heavy"), leaf(5, "light"), IMP)}
    right_first = {"weigh": [[1, 2, 5], [3, 6, 9]],
                   "left_heavy": w3(3, 9, IMP, leaf(5, "heavy"), leaf(3, "light")),
                   "balanced": w3(7, 8, leaf(7, "heavy"), leaf(4, "light"), leaf(8, "heavy")),
                   "right_heavy": w3(1, 2, leaf(2, "light"), leaf(6, "heavy"), leaf(1, "light"))}
    return {"weigh": [[1, 2, 3, 4], [5, 6, 7, 8]], "left_heavy": left_first, "balanced": balanced_first,
            "right_heavy": right_first}
