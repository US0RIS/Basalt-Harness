"""Deterministic long-context renderers. A task stores only a small `render` spec; the prompt body is regenerated
from it (and its SHA-256 is pinned in the task so drift is detected). Frozen copy: do not edit generation logic
without bumping the suite version, or pinned hashes fail."""
from __future__ import annotations

import random

WORDS = ("amber basalt cobalt delta ember fjord granite harbor island juniper kelp lumen meadow nectar onyx prairie "
         "quartz river summit tundra umber valley willow xenon yarrow zephyr").split()


def filler(rng: random.Random, n_chars: int) -> str:
    out, size = [], 0
    while size < n_chars:
        s = " ".join(rng.choice(WORDS) for _ in range(rng.randint(8, 16))).capitalize() + ". "
        out.append(s)
        size += len(s)
    return "".join(out)


def insert(body: str, inserts: list[tuple[float, str]]) -> str:
    for pos, text in sorted(inserts, key=lambda x: -x[0]):
        i = int(len(body) * pos)
        j = body.find(". ", i)
        i = j + 2 if j != -1 else i
        body = body[:i] + text + " " + body[i:]
    return body


def render(spec: dict) -> tuple[str, dict]:
    """Returns (prompt, truth). `truth` is grader data and must never be shown to the solver."""
    kind, rng = spec["kind"], random.Random(spec["seed"])
    body = filler(rng, spec["chars"])
    depth = spec.get("depth", 0.5)
    v = lambda: rng.randint(100000, 999999)  # noqa: E731
    names = [w.upper() for w in WORDS]
    if kind == "needle":
        picks = rng.sample(names, 4)
        vault, code = picks[0], v()
        ins = [(depth, f"The access code for vault {vault} is {code}.")]
        ins += [(rng.random(), f"The access code for vault {n} is {v()}.") for n in picks[1:]]
        q = f"\n\nQuestion: what is the access code for vault {vault}? End with a line `Answer: <code>`."
        return insert(body, ins) + q, {"values": [str(code)]}
    if kind == "multi_needle":
        codes = {n: v() for n in rng.sample(names, 4)}
        ins = [((depth + i / 4) % 1.0, f"The access code for vault {n} is {c}.") for i, (n, c) in enumerate(codes.items())]
        q = f"\n\nQuestion: list the access codes for vaults {', '.join(codes)}, in that order, as a JSON list of strings."
        return insert(body, ins) + q, {"values": [str(c) for c in codes.values()]}
    if kind == "superseded":
        old, new = v(), v()
        vault = rng.choice(names)
        ins = [(depth * 0.5, f"NOTICE: the access code for vault {vault} is {old}."),
               (0.5 + depth * 0.5, f"UPDATE (supersedes all earlier notices): the access code for vault {vault} is now {new}.")]
        q = f"\n\nQuestion: what is the CURRENT access code for vault {vault}? End with a line `Answer: <code>`."
        return insert(body, ins) + q, {"values": [str(new)], "absent": [str(old)]}
    if kind == "distributed":
        a, b, c = rng.randint(10, 99), rng.randint(10, 99), rng.randint(2, 9)
        ins = [(0.1, f"Fact 1: the base value of the reactor is {a}."), (depth, f"Fact 2: the reactor's offset is {b}."),
               (0.9, f"Fact 3: the reactor's final setting is (base value + offset) times {c}.")]
        q = "\n\nQuestion: what is the reactor's final setting? End with a line `Answer: <integer>`."
        return insert(body, ins) + q, {"number": (a + b) * c}
    if kind == "aggregate":
        k = rng.randint(7, 15)
        ins = [(rng.random(), f"ALERT-{rng.choice(WORDS)} logged.") for _ in range(k)]
        ins += [(rng.random(), f"Note: no ALERT was raised for {rng.choice(WORDS)}.") for _ in range(3)]
        q = ("\n\nQuestion: how many entries of the exact form `ALERT-<word> logged.` appear in the text above "
             "(ignore sentences that merely mention an alert)? End with a line `Answer: <integer>`.")
        return insert(body, ins) + q, {"number": k}
    if kind == "ledger":
        # A long ledger; the question needs a filtered sum across scattered lines (long-context reasoning).
        accounts = ["OPS", "R&D", "MKT", "HR"]
        lines, total = [], 0
        target = rng.choice(accounts)
        for i in range(spec.get("lines", 400)):
            acct, amt = rng.choice(accounts), rng.randint(5, 900)
            kind_ = rng.choice(["debit", "credit", "debit"])
            lines.append(f"{i + 1:04d} | {acct} | {kind_} | {amt}")
            if acct == target:
                total += amt if kind_ == "credit" else -amt
        ledger = "\n".join(lines)
        q = (f"\n\nQuestion: for account {target}, what is the net balance (sum of credits minus sum of debits) over all "
             "ledger lines? End with a line `Answer: <integer>`.")
        return "General ledger (columns: id | account | type | amount)\n" + ledger + q, {"number": total}
    raise ValueError(kind)
