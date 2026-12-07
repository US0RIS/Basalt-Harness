"""Mutation operators for candidate solutions.

A verifier that cannot tell a mutated candidate from the original is not evidence of correctness. Code mutants are produced
with AST operators (relational/arithmetic/boolean operator swaps, constant perturbation, condition negation); data mutants
(swap/drop/perturb) live in engine.mutate. Nothing here executes code.
"""
from __future__ import annotations

import ast
import copy
import random

MIN_SCORE = 0.5            # fraction of mutants a sufficient verifier must kill
MIN_MUTANTS = 2            # below this there is no strength evidence either way

_CMP = {ast.Lt: ast.LtE, ast.LtE: ast.Lt, ast.Gt: ast.GtE, ast.GtE: ast.Gt, ast.Eq: ast.NotEq, ast.NotEq: ast.Eq,
        ast.Is: ast.IsNot, ast.IsNot: ast.Is, ast.In: ast.NotIn, ast.NotIn: ast.In}
_BIN = {ast.Add: ast.Sub, ast.Sub: ast.Add, ast.Mult: ast.Add, ast.Div: ast.Mult, ast.FloorDiv: ast.Mult, ast.Mod: ast.Mult,
        ast.Pow: ast.Mult, ast.BitAnd: ast.BitOr, ast.BitOr: ast.BitAnd}


def _sites(tree: ast.AST) -> list[tuple[int, str, int]]:
    """(node index in ast.walk order, kind, sub-index)"""
    out = []
    for i, n in enumerate(ast.walk(tree)):
        if isinstance(n, ast.Compare):
            for j, op in enumerate(n.ops):
                if type(op) in _CMP:
                    out.append((i, "cmp", j))
        elif isinstance(n, (ast.BinOp, ast.AugAssign)) and type(n.op) in _BIN:
            out.append((i, "bin", 0))
        elif isinstance(n, ast.BoolOp):
            out.append((i, "bool", 0))
        elif isinstance(n, ast.UnaryOp) and isinstance(n.op, ast.Not):
            out.append((i, "not", 0))
        elif isinstance(n, ast.Constant) and isinstance(n.value, (int, float)) and not isinstance(n.value, bool):
            out.append((i, "const", 0))
        elif isinstance(n, ast.Constant) and isinstance(n.value, bool):
            out.append((i, "flip", 0))
        elif isinstance(n, (ast.If, ast.While)):
            out.append((i, "negate", 0))
    return out


def _apply(tree: ast.AST, idx: int, kind: str, sub: int) -> None:
    node = list(ast.walk(tree))[idx]
    if kind == "cmp":
        node.ops[sub] = _CMP[type(node.ops[sub])]()
    elif kind == "bin":
        node.op = _BIN[type(node.op)]()
    elif kind == "bool":
        node.op = ast.Or() if isinstance(node.op, ast.And) else ast.And()
    elif kind == "not":
        node.op = ast.UAdd()          # `not x` -> `+x` : truthiness of x preserved, negation removed
    elif kind == "const":
        node.value = node.value + 1
    elif kind == "flip":
        node.value = not node.value
    elif kind == "negate":
        node.test = ast.UnaryOp(op=ast.Not(), operand=node.test)


def mutate_code(code: str, k: int = 6, seed: int = 7) -> list[str]:
    """Up to k distinct, compilable single-point mutants of `code` (empty if the code does not parse)."""
    try:
        tree = ast.parse(code)
    except (SyntaxError, ValueError):
        return []
    sites = _sites(tree)
    rng = random.Random(seed)
    rng.shuffle(sites)
    original = ast.unparse(tree)
    out, seen = [], {original}
    for idx, kind, sub in sites:
        if len(out) >= k:
            break
        t = copy.deepcopy(tree)
        try:
            _apply(t, idx, kind, sub)
            ast.fix_missing_locations(t)
            src = ast.unparse(t)
            compile(src, "<mutant>", "exec")
        except Exception:
            continue
        if src not in seen:
            seen.add(src)
            out.append(src)
    return out


def score(killed: int, total: int) -> dict:
    s = (killed / total) if total else None
    return {"killed": killed, "total": total, "score": s,
            "sufficient": True if total < MIN_MUTANTS else (s >= MIN_SCORE), "judged": total >= MIN_MUTANTS}
