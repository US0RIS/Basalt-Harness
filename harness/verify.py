"""Verification of the actual candidate answer, versioned per candidate.

Deterministic checks run first (they are authoritative). The model reviewer is a separate,
fresh call that sees the task contract, the candidate and observed evidence — not the
solver's reasoning — and its verdict is labelled as model judgement, not proof.
"""
from __future__ import annotations

import ast
import json
import re
from decimal import Decimal
from fractions import Fraction
from pathlib import Path

from .store import sha256


from .verification.base import Check, Report

__all__ = ["Check", "Report", "check_claims", "check_artifacts", "check_code_blocks",
           "check_arithmetic", "check_format", "check_grounding", "deterministic_checks", "evidence_summary"]


# --------------------------------------------------------------------------- claims vs. tool log
EXEC_TOOLS = ("python_exec", "shell")
CLAIM_RULES = [
    ("claim:executed", re.compile(r"\b(i|i've|i have|we|we've)\s+(just\s+)?(ran|run|executed|tested|verified it by running)\b", re.I)),
    ("claim:tests-passed", re.compile(r"\b(all\s+)?(the\s+)?(unit\s+)?tests?\s+(now\s+)?(pass(ed|es)?|succeed(ed|s)?|are passing|were successful)\b", re.I)),
    ("claim:output-observed", re.compile(r"\b(the\s+)?(script|code|program)\s+(prints?|printed|outputs?|outputted|returned)\b", re.I)),
]
FILE_CLAIM = re.compile(r"\b(?:i|i've|i have|we've)\s+(?:created|written|wrote|saved|updated|modified)\s+(?:the\s+|a\s+|new\s+)?"
                        r"(?:file\s+)?[`'\"]?([\w./\\-]+\.[A-Za-z0-9]{1,6})[`'\"]?", re.I)
NEGATION = re.compile(r"\b(not|n't|cannot|can't|unable|haven't|didn't|wasn't|without)\b", re.I)


def _sentence_of(text: str, idx: int) -> str:
    start = max(text.rfind(".", 0, idx), text.rfind("\n", 0, idx)) + 1
    end_candidates = [i for i in (text.find(".", idx), text.find("\n", idx)) if i != -1]
    end = min(end_candidates) if end_candidates else len(text)
    return text[start:end]


def check_claims(answer: str, tool_calls: list) -> list[Check]:
    checks = []
    execs = [t for t in tool_calls if t["tool"] in EXEC_TOOLS]
    ok_execs = [t for t in execs if t["status"] in ("ok", "empty")]
    for cid, rx in CLAIM_RULES:
        m = rx.search(answer)
        if not m or NEGATION.search(_sentence_of(answer, m.start())):
            continue
        if cid == "claim:tests-passed":
            if not ok_execs:
                checks.append(Check(cid, "deterministic", "fail",
                                    f"The answer says tests passed ('{m.group(0)}') but no code-execution tool call "
                                    f"succeeded in this task ({len(execs)} attempted).", "a successful python_exec/shell run", "none"))
            else:
                checks.append(Check(cid, "deterministic", "pass", f"{len(ok_execs)} successful execution(s) logged"))
        else:
            if not execs:
                checks.append(Check(cid, "deterministic", "fail",
                                    f"The answer claims execution ('{m.group(0)}') but no code-execution tool was called.",
                                    "a logged python_exec/shell call", "none"))
            else:
                checks.append(Check(cid, "deterministic", "pass", f"{len(execs)} execution(s) logged"))
    writes = {}
    for t in tool_calls:
        if t["tool"] in ("fs_write","apply_patch") and t["status"] == "ok":
            for a in json.loads(t["artifacts"] or "[]"):
                writes[Path(a["path"]).name] = a
    for m in FILE_CLAIM.finditer(answer):
        name = Path(m.group(1).replace("\\", "/")).name
        if NEGATION.search(_sentence_of(answer, m.start())):
            continue
        if name in writes:
            checks.append(Check(f"claim:file:{name}", "deterministic", "pass", "matching fs_write logged"))
        else:
            checks.append(Check(f"claim:file:{name}", "deterministic", "fail",
                                f"The answer says it created/saved '{m.group(1)}' but no successful fs_write of that file is logged. "
                                "Code shown in the answer is not a file on disk.", "fs_write of " + name, "none"))
    return checks


# --------------------------------------------------------------------------- artifacts on disk
def check_artifacts(tool_calls: list, workspace=None) -> list[Check]:
    checks = []
    latest: dict[str, dict] = {}
    for t in tool_calls:
        if t["tool"] == "fs_write" and t["status"] == "ok":
            for a in json.loads(t["artifacts"] or "[]"):
                latest[a["path"]] = a
    for path, a in latest.items():
        p = Path(path)
        cid = f"artifact:{p.name}"
        if not p.exists():
            checks.append(Check(cid, "deterministic", "fail", f"{p} was written but no longer exists"))
            continue
        try:
            import stat
            st=p.lstat()
            if p.is_symlink() or getattr(p,"is_junction",lambda:False)() or not stat.S_ISREG(st.st_mode) or st.st_nlink!=1 or st.st_size>16_000_000:
                raise OSError("unsafe or oversized artifact")
            if p.resolve()!=p.absolute(): raise OSError("artifact path traverses a symlink")
            if workspace is not None:
                from .secure_fs import read_bytes
                data=read_bytes(workspace,p,16_000_000)
            else:data = p.read_bytes()
        except (OSError,ValueError) as e:
            checks.append(Check(cid,"deterministic","fail",f"artifact cannot be read safely: {e}"));continue
        if sha256(data) != a["sha256"]:
            checks.append(Check(cid, "deterministic", "fail", f"{p.name} changed after it was written (hash mismatch)",
                                a["sha256"][:12], sha256(data)[:12]))
            continue
        err = _parse_check(p, data)
        if err:
            checks.append(Check(cid, "deterministic", "fail", f"{p.name} does not parse as {p.suffix}: {err}"))
        else:
            checks.append(Check(cid, "deterministic", "pass", f"exists, hash matches, parses ({len(data)} B)"))
    return checks


def _parse_check(p: Path, data: bytes) -> str | None:
    text = data.decode("utf-8", "replace")
    suf = p.suffix.lower()
    try:
        if suf == ".py":
            ast.parse(text)
        elif suf == ".json":
            json.loads(text)
        elif suf in (".html", ".htm"):
            if "<" not in text:
                return "no markup found"
        elif suf in (".toml",):
            try:
                import tomllib
            except ImportError:      # Python 3.10: no stdlib TOML parser; skip rather than false-fail
                return None
            tomllib.loads(text)
    except SyntaxError as e:
        return f"line {e.lineno}: {e.msg}"
    except Exception as e:
        return str(e)[:300]
    return None


# --------------------------------------------------------------------------- code blocks in the answer
FENCE = re.compile(r"```([\w+-]*)[^\n]*\n(.*?)```", re.S)


def check_code_blocks(answer: str) -> list[Check]:
    checks = []
    for i, m in enumerate(FENCE.finditer(answer), 1):
        lang, body = m.group(1).lower(), m.group(2)
        if lang in ("python", "py", "python3"):
            if re.search(r"^\s*(>>>|\$ )", body, re.M):
                continue  # REPL transcript, not a program
            try:
                ast.parse(body)
                checks.append(Check(f"code:block{i}:python", "deterministic", "pass", "compiles"))
            except SyntaxError as e:
                checks.append(Check(f"code:block{i}:python", "deterministic", "fail",
                                    f"python block {i} has a syntax error at line {e.lineno}: {e.msg}"))
        elif lang == "json":
            try:
                json.loads(body)
                checks.append(Check(f"code:block{i}:json", "deterministic", "pass", "parses"))
            except json.JSONDecodeError as e:
                checks.append(Check(f"code:block{i}:json", "deterministic", "fail", f"json block {i} is invalid: {e}"))
    return checks


# --------------------------------------------------------------------------- arithmetic statements
NUM = r"-?\d[\d,]*(?:\.\d+)?"
ARITH = re.compile(rf"(?<![\w.^])({NUM})\s*([+\-*/×÷]|\sx\s)\s*({NUM})\s*=\s*({NUM})(?![\w.]|\.\d)")


def _to_frac(s: str) -> Fraction:
    return Fraction(Decimal(s.replace(",", "")))


def check_arithmetic(answer: str) -> list[Check]:
    checks = []
    stripped = FENCE.sub(" ", answer)   # code is checked by execution, not here
    for m in ARITH.finditer(stripped):
        before = stripped[:m.start()].rstrip()[-1:]
        after = stripped[m.end():].lstrip()[:1]
        if before and before in "+-*/×÷^(x%" or after and after in "+-*/×÷^%)":
            continue  # fragment of a longer expression; precedence would make the check meaningless
        a, op, b, c = m.group(1), m.group(2).strip(), m.group(3), m.group(4)
        try:
            x, y, z = _to_frac(a), _to_frac(b), _to_frac(c)
        except Exception:
            continue
        if op == "+":
            r = x + y
        elif op == "-":
            r = x - y
        elif op in ("*", "×", "x"):
            r = x * y
        else:
            if y == 0:
                continue
            r = x / y
        decimals = len(c.split(".")[1]) if "." in c else 0
        q = Fraction(round(Decimal(r.numerator) / Decimal(r.denominator), decimals)) if r.denominator != 1 or decimals else r
        ok = (z == r) or (z == q)
        stmt = m.group(0).strip()
        if ok:
            checks.append(Check(f"arith:{stmt[:40]}", "deterministic", "pass", "exact"))
        else:
            exact = r.numerator if r.denominator == 1 else f"{r.numerator}/{r.denominator} ≈ {float(r):.10g}"
            checks.append(Check(f"arith:{stmt[:40]}", "deterministic", "fail",
                                f"Arithmetic statement '{stmt}' is wrong.", str(exact), c))
    return checks


# --------------------------------------------------------------------------- format
def check_format(answer: str, contract: dict) -> list[Check]:
    if contract.get("output_format") == "json":
        body = answer.strip()
        m = FENCE.search(body)
        if m:
            body = m.group(2)
        try:
            json.loads(body)
            return [Check("format:json", "deterministic", "pass", "answer parses as JSON")]
        except json.JSONDecodeError as e:
            return [Check("format:json", "deterministic", "fail", f"contract requires JSON output; answer does not parse: {e}")]
    return []


BIGNUM = re.compile(r"(?<![\w.])-?\d[\d,]{3,}(?:\.\d+)?(?![\w])")


def check_grounding(answer: str, request: str, tool_calls: list) -> list[Check]:
    """Large numbers in the answer should come from tool evidence (or the request), not from thin air."""
    outputs = " ".join((t["output"] or "") for t in tool_calls if t["status"] in ("ok", "empty", "partial"))
    if not tool_calls:
        return []
    norm = lambda s: s.replace(",", "")
    out_norm = norm(outputs)
    req_norm = norm(request or "")
    checks, seen = [], set()
    for m in BIGNUM.finditer(FENCE.sub(" ", answer)):
        n = norm(m.group(0))
        digits = n.lstrip("-").split(".")[0]
        if n in seen or len(digits) < 4 or re.fullmatch(r"(19|20)\d\d", digits):
            continue   # skip years
        seen.add(n)
        if n in req_norm:
            continue
        if n in out_norm:
            checks.append(Check(f"grounded:{n[:24]}", "deterministic", "pass", "number appears in tool output"))
        else:
            checks.append(Check(f"grounded:{n[:24]}", "deterministic", "unverifiable",
                                f"number {m.group(0)} in the answer does not appear in any tool output"))
    return checks


def deterministic_checks(answer: str, contract: dict, tool_calls: list, workspace=None) -> list[Check]:
    """Every text-level deterministic check in one call; VerificationEngine.verify uses this aggregate."""
    return (check_claims(answer, tool_calls) + check_artifacts(tool_calls, workspace) + check_code_blocks(answer)
            + check_arithmetic(answer) + check_format(answer, contract)
            + check_grounding(answer, contract.get("original_request", ""), tool_calls))


def evidence_summary(tool_calls: list, limit: int = 12000) -> str:
    parts = []
    for t in tool_calls:
        args = t["args"] or "{}"
        if len(args) > 1500:
            args = args[:1500] + "…"
        out = (t["output"] or "")
        if len(out) > 1500:
            out = out[:700] + "\n…\n" + out[-700:]
        parts.append(f"- {t['tool']} {args}\n  status={t['status']} exit={t['exit_code']}\n  output: {out}")
    s = "\n".join(parts) or "(no tool calls were made)"
    return s[:limit]
