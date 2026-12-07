"""Exact arithmetic over rationals. No eval(); a whitelisted AST walker."""
from __future__ import annotations

import ast
import math
import re
from decimal import Decimal, getcontext
from fractions import Fraction

MAX_INT_DIGITS = 20_000
MAX_EXPONENT = 100_000


class CalcError(Exception):
    pass


def _num(x) -> Fraction:
    if isinstance(x, bool) or not isinstance(x, (int, Fraction)):
        raise CalcError(f"expected a number, got {x!r}")
    return Fraction(x)


def _int(x: Fraction, fn: str) -> int:
    if x.denominator != 1:
        raise CalcError(f"{fn} requires an integer argument")
    return x.numerator


def _sqrt(x: Fraction):
    if x < 0:
        raise CalcError("sqrt of negative number")
    n, d = x.numerator, x.denominator
    rn, rd = math.isqrt(n), math.isqrt(d)
    if rn * rn == n and rd * rd == d:
        return Fraction(rn, rd), True
    getcontext().prec = 60
    return Fraction(Decimal(n).sqrt() / Decimal(d).sqrt()), False


def _factorial(a: Fraction) -> Fraction:
    n = _int(a, "factorial")
    if n < 0 or n > 5000:
        raise CalcError("factorial argument must be in 0..5000")
    return Fraction(math.factorial(n))


FUNCS = {
    "abs": lambda a: abs(a),
    "min": lambda *a: min(a),
    "max": lambda *a: max(a),
    "gcd": lambda a, b: Fraction(math.gcd(_int(a, "gcd"), _int(b, "gcd"))),
    "lcm": lambda a, b: Fraction(math.lcm(_int(a, "lcm"), _int(b, "lcm"))),
    "factorial": lambda a: _factorial(a),
    "comb": lambda a, b: Fraction(math.comb(_int(a, "comb"), _int(b, "comb"))),
    "perm": lambda a, b: Fraction(math.perm(_int(a, "perm"), _int(b, "perm"))),
    "isqrt": lambda a: Fraction(math.isqrt(_int(a, "isqrt"))),
    "floor": lambda a: Fraction(math.floor(a)),
    "ceil": lambda a: Fraction(math.ceil(a)),
    "mod": lambda a, b: a % b,
    "powmod": lambda a, b, m: Fraction(pow(_int(a, "powmod"), _int(b, "powmod"), _int(m, "powmod"))),
}


class _Eval:
    def __init__(self):
        self.approximate = False

    def run(self, node):
        m = getattr(self, "n_" + type(node).__name__, None)
        if m is None:
            raise CalcError(f"unsupported syntax: {type(node).__name__}")
        return m(node)

    def n_Expression(self, n):
        return self.run(n.body)

    def n_Constant(self, n):
        v = n.value
        if isinstance(v, bool):
            raise CalcError("booleans not supported")
        if isinstance(v, int):
            return Fraction(v)
        if isinstance(v, float):
            # Use the literal's decimal text, not binary float.
            raise CalcError("internal: floats should be pre-converted")
        raise CalcError(f"unsupported constant {v!r}")

    def n_Name(self, n):
        if n.id == "pi" or n.id == "e":
            self.approximate = True
            getcontext().prec = 60
            return Fraction(Decimal(str(math.pi if n.id == "pi" else math.e)))
        raise CalcError(f"unknown name {n.id!r}")

    def n_UnaryOp(self, n):
        v = self.run(n.operand)
        if isinstance(n.op, ast.USub):
            return -v
        if isinstance(n.op, ast.UAdd):
            return v
        raise CalcError("unsupported unary operator")

    def n_BinOp(self, n):
        a, b = _num(self.run(n.left)), _num(self.run(n.right))
        op = n.op
        if isinstance(op, ast.Add):
            r = a + b
        elif isinstance(op, ast.Sub):
            r = a - b
        elif isinstance(op, ast.Mult):
            r = a * b
        elif isinstance(op, ast.Div):
            if b == 0:
                raise CalcError("division by zero")
            r = a / b
        elif isinstance(op, ast.FloorDiv):
            if b == 0:
                raise CalcError("division by zero")
            r = Fraction(a // b)
        elif isinstance(op, ast.Mod):
            if b == 0:
                raise CalcError("modulo by zero")
            r = a % b
        elif isinstance(op, ast.Pow):
            if b.denominator != 1:
                if b == Fraction(1, 2):
                    r, exact = _sqrt(a)
                    self.approximate |= not exact
                    return r
                raise CalcError("non-integer exponents are not exact; use python_exec")
            e = b.numerator
            if abs(e) > MAX_EXPONENT:
                raise CalcError("exponent too large")
            if a == 0 and e < 0:
                raise CalcError("division by zero")
            r = a ** e
        else:
            raise CalcError("unsupported operator")
        if len(str(abs(r.numerator))) > MAX_INT_DIGITS:
            raise CalcError("result too large")
        return r

    def n_Compare(self, n):
        left = self.run(n.left)
        for op, comp in zip(n.ops, n.comparators):
            right = self.run(comp)
            ok = {ast.Lt: left < right, ast.LtE: left <= right, ast.Gt: left > right, ast.GtE: left >= right,
                  ast.Eq: left == right, ast.NotEq: left != right}.get(type(op))
            if ok is None:
                raise CalcError("unsupported comparison")
            if not ok:
                return False
            left = right
        return True

    def n_Call(self, n):
        if not isinstance(n.func, ast.Name) or n.func.id not in FUNCS:
            raise CalcError(f"unknown function; allowed: {', '.join(sorted(FUNCS))}, sqrt")
        if n.keywords:
            raise CalcError("keyword arguments not supported")
        args = [_num(self.run(a)) for a in n.args]
        return FUNCS[n.func.id](*args)

    def n_Tuple(self, n):
        raise CalcError("tuples not supported")


def _preconvert_floats(expr: str) -> str:
    """Rewrite decimal literals like 1.25 or 3e-4 as Fraction-safe '(125/100)' text via tokenize."""
    import io
    import tokenize
    out = []
    for tok in tokenize.generate_tokens(io.StringIO(expr).readline):
        if tok.type == tokenize.NUMBER and any(c in tok.string.lower() for c in ".e") and not tok.string.lower().startswith("0x"):
            f = Fraction(Decimal(tok.string.replace("_", "")))
            out.append((tokenize.OP, "("))
            out.append((tokenize.NUMBER, str(f.numerator)))
            out.append((tokenize.OP, "/"))
            out.append((tokenize.NUMBER, str(f.denominator)))
            out.append((tokenize.OP, ")"))
        else:
            out.append((tok.type, tok.string))
    return tokenize.untokenize(out)


def evaluate(expression: str) -> dict:
    expr = expression.strip().replace("^", "**").replace("×", "*").replace("÷", "/").replace("−", "-")
    if len(expr) > 2000:
        raise CalcError("expression too long")
    expr = re.sub(r"\bsqrt\(", "_SQRT(", expr)   # sqrt(x) -> x ** (1/2), exact when a perfect square
    try:
        expr = _preconvert_floats(expr)
        tree = ast.parse(expr, mode="eval")
    except (SyntaxError, Exception) as e:
        raise CalcError(f"syntax error: {getattr(e, 'msg', e)}") from None
    tree = _SqrtRewriter().visit(tree)
    ev = _Eval()
    val = ev.run(tree)
    if isinstance(val, bool):
        return {"expression": expression, "result": str(val), "exact": True}
    frac = _num(val)
    getcontext().prec = 40
    dec = Decimal(frac.numerator) / Decimal(frac.denominator)
    out = {"expression": expression, "exact": not ev.approximate}
    if frac.denominator == 1:
        out["result"] = str(frac.numerator)
    else:
        out["result"] = f"{frac.numerator}/{frac.denominator}"
        out["decimal"] = format(dec, "f") if abs(dec) < Decimal("1e30") else str(dec)
    if ev.approximate:
        out["note"] = "approximate (irrational value involved; 40 significant digits)"
        out["result"] = str(dec)
    return out


class _SqrtRewriter(ast.NodeTransformer):
    def visit_Call(self, node):
        self.generic_visit(node)
        if isinstance(node.func, ast.Name) and node.func.id == "_SQRT":
            if len(node.args) != 1:
                raise CalcError("sqrt takes one argument")
            return ast.BinOp(left=node.args[0], op=ast.Pow(),
                             right=ast.BinOp(left=ast.Constant(1), op=ast.Div(), right=ast.Constant(2)))
        return node
