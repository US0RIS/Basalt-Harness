"""Tiny safe expression evaluator for acceptance criteria stored as data (no attribute access, no dunders, no imports).

Criteria are evaluated against the JSON measurements of an evidence file: top-level keys are variables, and a few
helpers are provided (len, all, any, min, max, sum, abs, isnum, nonempty, ci_ok, exists).
"""
from __future__ import annotations

import ast
from pathlib import Path

_ALLOWED = (
    ast.Expression, ast.BoolOp, ast.And, ast.Or, ast.BinOp, ast.UnaryOp, ast.Not, ast.USub, ast.UAdd,
    ast.Add, ast.Sub, ast.Mult, ast.Div, ast.FloorDiv, ast.Mod, ast.Compare, ast.Eq, ast.NotEq, ast.Lt, ast.LtE,
    ast.Gt, ast.GtE, ast.In, ast.NotIn, ast.Is, ast.IsNot, ast.Constant, ast.Name, ast.Load, ast.Subscript,
    ast.Slice, ast.Tuple, ast.List, ast.Dict, ast.Set, ast.GeneratorExp, ast.ListComp, ast.SetComp,
    ast.comprehension, ast.Store, ast.IfExp, ast.Call,
)


class CriterionError(Exception):
    pass


def isnum(x) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool) and x == x


def nonempty(x) -> bool:
    return x is not None and x != "" and x != [] and x != {}


def ci_ok(m) -> bool:
    """A reported interval: numeric mean with ci_low <= mean <= ci_high."""
    try:
        return isnum(m["mean"]) and isnum(m["ci_low"]) and isnum(m["ci_high"]) and m["ci_low"] <= m["mean"] <= m["ci_high"]
    except (KeyError, TypeError):
        return False


def _validate(tree: ast.AST, funcs: set[str]) -> None:
    for node in ast.walk(tree):
        if not isinstance(node, _ALLOWED):
            raise CriterionError(f"disallowed syntax: {type(node).__name__}")
        if isinstance(node, ast.Name) and node.id.startswith("_"):
            raise CriterionError(f"disallowed name: {node.id}")
        if isinstance(node, ast.Call):
            if not isinstance(node.func, ast.Name) or node.func.id not in funcs:
                raise CriterionError("only whitelisted helper functions may be called")
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and "__" in node.value:
            raise CriterionError("dunder strings are not allowed")


def evaluate(expr: str, data: dict, root: Path | None = None):
    funcs = {"len": len, "all": all, "any": any, "min": min, "max": max, "sum": sum, "abs": abs, "isnum": isnum,
             "nonempty": nonempty, "ci_ok": ci_ok, "str": str, "sorted": sorted, "set": set,
             "exists": (lambda p: bool(root) and isinstance(p, str) and ".." not in Path(p).parts
                        and (Path(root) / p).exists())}
    try:
        tree = ast.parse(expr, mode="eval")
        _validate(tree, set(funcs))
        env = {"__builtins__": {}, **{k: v for k, v in data.items() if isinstance(k, str) and not k.startswith("_")}, **funcs}
        return eval(compile(tree, "<criterion>", "eval"), env)  # noqa: S307 - AST whitelisted above
    except CriterionError:
        raise
    except Exception as e:  # noqa: BLE001 - any evaluation failure is a failed criterion
        raise CriterionError(f"{type(e).__name__}: {e}") from e
