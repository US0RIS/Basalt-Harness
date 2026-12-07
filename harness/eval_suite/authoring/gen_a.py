"""Authoring generators, part A (categories 1-9). Run via `python -m harness.eval_suite.authoring.build`.
Each tasks_<category>() returns 4 task dicts: three dev and one held-out (last). Expected answers are computed by
independent host-side reference implementations and written into `grader` only."""
from __future__ import annotations

import itertools
import math
import random
from fractions import Fraction

ANS = " End your reply with a line of the form `Answer: <value>`."
JSN = " Give the final result as a JSON value in a ```json block."


def task(prompt, grader, constraints=(), **extra):
    return {"prompt": prompt, "grader": grader, "constraints": list(constraints), **extra}


def R(cat, i):
    return random.Random(f"basalt-suite-1:{cat}:{i}")


# ------------------------------------------------------------------ 1. mathematical reasoning
def tasks_mathematical_reasoning():
    out = []
    rng = R("math", 0)
    ms = (7, 11, 13, 17)
    rs = [rng.randrange(1, m) for m in ms]
    x = next(x for x in range(1, math.prod(ms) + 1) if all(x % m == r for m, r in zip(ms, rs)))
    out.append(task("Find the smallest positive integer x such that " + ", ".join(
        f"x mod {m} = {r}" for m, r in zip(ms, rs)) + "." + ANS, {"type": "numeric", "expected": x}))
    rng = R("math", 1)
    n = rng.randint(60000, 99999)
    p, q, r = 7, 11, 5
    cnt = sum(1 for k in range(1, n + 1) if (k % p == 0 or k % q == 0) and k % r != 0)
    out.append(task(f"How many integers k with 1 <= k <= {n} are divisible by {p} or by {q}, but NOT divisible by {r}?" + ANS,
                    {"type": "numeric", "expected": cnt}))
    rng = R("math", 2)
    a, b = rng.randint(3, 9) * 10 + rng.choice([3, 7, 9]), rng.randint(10**8, 10**9)
    out.append(task(f"What are the last four digits of {a}^{b}? Give them as a 4-digit string with leading zeros if needed "
                    "(for example 0042)." + ANS, {"type": "exact", "expected": f"{pow(a, b, 10000):04d}"}))
    rng = R("math", 3)
    r_, b_, g_ = 4, 5, 3
    total = math.comb(r_ + b_ + g_, 3)
    alldiff = r_ * b_ * g_
    out.append(task(f"An urn holds {r_} red, {b_} blue and {g_} green balls. Three balls are drawn at random without "
                    "replacement. What is the probability that all three have different colours? Give a fraction in lowest terms."
                    + ANS, {"type": "numeric", "expected_fraction": str(Fraction(alldiff, total))}))
    return out


# ------------------------------------------------------------------ 2. formal logic
def _cnf(rng, nvars, nclauses):
    names = list("ABCDEFGH")[:nvars]
    clauses = [[(v, rng.choice([True, False])) for v in rng.sample(names, rng.choice([2, 3]))] for _ in range(nclauses)]
    return names, clauses


def _render_clause(c):
    return "(" + " OR ".join(v if s else "NOT " + v for v, s in c) + ")"


def _knights(rng, n):
    names = list("ABCDEFG")[:n]
    while True:
        truth = {x: rng.random() < 0.5 for x in names}  # True = knight
        stmts = []
        for p in names:
            for _ in range(50):
                kind = rng.choice(["is_knight", "is_knave", "count", "same", "one_knave"])
                a, b = rng.sample([x for x in names if x != p] if kind != "count" else names, 2) if kind in ("same", "one_knave") else (rng.choice([x for x in names if x != p]), None)
                if kind == "is_knight":
                    val, text = truth[a], f"{a} is a knight"
                elif kind == "is_knave":
                    val, text = not truth[a], f"{a} is a knave"
                elif kind == "count":
                    k = rng.randint(1, n - 1)
                    val, text = sum(not truth[x] for x in names) == k, f"exactly {k} of the {n} of us are knaves"
                elif kind == "same":
                    val, text = truth[a] == truth[b], f"{a} and {b} are the same type"
                else:
                    val, text = (not truth[a]) or (not truth[b]), f"at least one of {a} and {b} is a knave"
                if val == truth[p]:
                    stmts.append((p, text, kind, a, b))
                    break
            else:
                break
        if len(stmts) < n:
            continue

        def holds(assign):
            for p, text, kind, a, b in stmts:
                if kind == "is_knight":
                    v = assign[a]
                elif kind == "is_knave":
                    v = not assign[a]
                elif kind == "count":
                    k = int(text.split()[1])
                    v = sum(not assign[x] for x in names) == k
                elif kind == "same":
                    v = assign[a] == assign[b]
                else:
                    v = (not assign[a]) or (not assign[b])
                if v != assign[p]:
                    return False
            return True
        sols = [dict(zip(names, bits)) for bits in itertools.product([True, False], repeat=n) if holds(dict(zip(names, bits)))]
        if len(sols) == 1:
            lines = " ".join(f"{p} says: \"{t[0].upper() + t[1:]}.\"" for p, t, *_ in stmts)
            return names, sols[0], lines


def _fe(f, a):
    t = f[0]
    if t == "v":
        return a[f[1]]
    if t == "not":
        return not _fe(f[1], a)
    if t == "and":
        return _fe(f[1], a) and _fe(f[2], a)
    if t == "or":
        return _fe(f[1], a) or _fe(f[2], a)
    return (not _fe(f[1], a)) or _fe(f[2], a)


def _fr(f):
    t = f[0]
    if t == "v":
        return f[1]
    if t == "not":
        return "not " + _fr(f[1]) if f[1][0] == "v" else "not (" + _fr(f[1]) + ")"
    sym = {"and": "and", "or": "or", "imp": "implies"}[t]
    return f"({_fr(f[1])} {sym} {_fr(f[2])})"


def _rf(rng, names, d):
    if d == 0 or rng.random() < 0.2:
        v = ("v", rng.choice(names))
        return ("not", v) if rng.random() < 0.3 else v
    return (rng.choice(["and", "or", "imp", "imp"]), _rf(rng, names, d - 1), _rf(rng, names, d - 1))


def tasks_formal_logic():
    out = []
    rng = R("logic", 0)
    names, clauses = _cnf(rng, 6, 10)
    cnt = sum(all(any(dict(zip(names, bits))[v] == s for v, s in c) for c in clauses)
              for bits in itertools.product([False, True], repeat=6))
    out.append(task("Boolean variables A, B, C, D, E, F. How many of the 64 assignments satisfy " +
                    " AND ".join(_render_clause(c) for c in clauses) + "?" + ANS, {"type": "numeric", "expected": cnt}))
    for i, n in ((1, 5), (3, 6)):
        names, sol, text = _knights(R("logic", i), n)
        out.append(task(f"On an island each of {n} people ({', '.join(names)}) is either a knight (always tells the truth) or a "
                        f"knave (always lies). {text} Determine who is a knight and who is a knave." + JSN +
                        " Use an object mapping each name to \"knight\" or \"knave\".",
                        {"type": "json", "expected": {k: ("knight" if v else "knave") for k, v in sol.items()}}))
    rng = R("logic", 2)
    names = list("PQRS")
    while True:
        prem = [_rf(rng, names, 2) for _ in range(3)]
        cons = [_rf(rng, names, 2) for _ in range(5)]
        models = [dict(zip(names, bits)) for bits in itertools.product([True, False], repeat=4)]
        ms = [m for m in models if all(_fe(p, m) for p in prem)]
        ent = [i for i, c in enumerate(cons) if ms and all(_fe(c, m) for m in ms)]
        if ms and 1 <= len(ent) <= 3 and len(ms) >= 2:
            break
    out.insert(2, task("Premises (all true): " + "; ".join(f"({i + 1}) {_fr(p)}" for i, p in enumerate(prem)) +
                       ". Which of the following candidate conclusions are logically entailed by the premises (true in every "
                       "assignment of P, Q, R, S that makes all premises true)? " +
                       "; ".join(f"({chr(97 + i)}) {_fr(c)}" for i, c in enumerate(cons)) +
                       ". Return a JSON object {\"entailed\": [letters]} listing the letters, in a ```json block.",
                       {"type": "json_set", "field": "entailed", "expected": [chr(97 + i) for i in ent]}))
    return out[:3] + out[3:]


# ------------------------------------------------------------------ 3. constraint satisfaction
def tasks_constraint_satisfaction():
    out = []
    rng = R("csp", 0)
    while True:
        a, c, s = rng.randint(2, 9), rng.randint(1, 20), rng.randint(10, 25)
        sols = [(x, y, z) for x, y, z in itertools.product(range(21), repeat=3)
                if x + y + z == s and a * x - y == c and x < z and (x * y) % 3 != 1]
        if len(sols) == 1:
            x, y, z = sols[0]
            break
    out.append(task(f"Find integers x, y, z, each between 0 and 20 inclusive, with x + y + z = {s}, {a}x - y = {c}, x < z, and "
                    "x*y NOT leaving remainder 1 when divided by 3. The solution is unique." + JSN +
                    " Use an object with keys x, y, z.", {"type": "json", "expected": {"x": x, "y": y, "z": z}}))
    rng = R("csp", 1)
    people = ["Ana", "Bo", "Cy", "Di", "Ed", "Flo"]
    perm = people[:]
    rng.shuffle(perm)
    pos = {p: i for i, p in enumerate(perm)}
    rules, texts = [], []
    while len(rules) < 8:
        a, b = rng.sample(people, 2)
        t = rng.choice(["adjacent", "not_adjacent", "left_of", "gap", "not_end", "position"])
        if t == "adjacent" and abs(pos[a] - pos[b]) == 1:
            rules.append({"t": t, "a": a, "b": b}); texts.append(f"{a} sits immediately next to {b}")
        elif t == "not_adjacent" and abs(pos[a] - pos[b]) != 1:
            rules.append({"t": t, "a": a, "b": b}); texts.append(f"{a} does not sit next to {b}")
        elif t == "left_of" and pos[a] < pos[b]:
            rules.append({"t": t, "a": a, "b": b}); texts.append(f"{a} sits somewhere to the left of {b}")
        elif t == "gap" and abs(pos[a] - pos[b]) == 3:
            rules.append({"t": t, "a": a, "b": b, "d": 3}); texts.append(f"exactly two people sit between {a} and {b}")
        elif t == "not_end" and pos[a] not in (0, 5):
            rules.append({"t": t, "a": a}); texts.append(f"{a} is not at either end of the row")
        elif t == "position" and pos[a] in (0, 5):
            rules.append({"t": t, "a": a, "i": pos[a]}); texts.append(f"{a} sits at the {'far left' if pos[a] == 0 else 'far right'} end")
    out.append(task("Six people sit in a row of six seats: " + ", ".join(people) + ". Constraints: " + "; ".join(texts) +
                    ". Give a seating order from left to right that satisfies every constraint." + JSN +
                    " Use a list of names.", {"type": "validator", "name": "seating", "params": {"people": people, "rules": rules}}))
    rng = R("csp", 2)
    nodes = list("ABCDEFGHI")
    planted = {n: rng.choice("RGB") for n in nodes}
    edges = set()
    while len(edges) < 16:
        u, v = rng.sample(nodes, 2)
        if planted[u] != planted[v]:
            edges.add(tuple(sorted((u, v))))
    edges = sorted(edges)
    out.append(task("Colour the nodes of this undirected graph with colours R, G, B so that no edge joins two nodes of the same "
                    "colour. Edges: " + ", ".join(f"{u}-{v}" for u, v in edges) + "." + JSN +
                    " Use an object mapping every node to a colour.",
                    {"type": "validator", "name": "coloring", "params": {"nodes": nodes, "colors": ["R", "G", "B"], "edges": edges}}))
    rng = R("csp", 3)
    n = 5
    base = [[(i + j) % n + 1 for j in range(n)] for i in range(n)]
    rng.shuffle(base)
    cols = list(range(n)); rng.shuffle(cols)
    sq = [[row[c] for c in cols] for row in base]
    cells = rng.sample([(i, j) for i in range(n) for j in range(n)], 9)
    givens = [(i, j, sq[i][j]) for i, j in cells]
    grid = [["." for _ in range(n)] for _ in range(n)]
    for i, j, v in givens:
        grid[i][j] = str(v)
    out.append(task("Fill the 5x5 grid with digits 1-5 so every row and every column contains each digit exactly once. "
                    "Given cells are fixed ('.' = empty):\n" + "\n".join(" ".join(r) for r in grid) + "\n" + JSN +
                    " Use a list of 5 lists of 5 integers.",
                    {"type": "validator", "name": "latin", "params": {"n": n, "givens": givens}}))
    return out


# ------------------------------------------------------------------ 4. counterfactual reasoning
def _scm(rng, n):
    names = list("ABCDEFG")[:n]
    eqs = {names[0]: ("const", rng.randint(2, 9))}
    for i in range(1, n):
        a, b = rng.sample(names[:i], 2) if i >= 2 else (names[0], names[0])
        eqs[names[i]] = (rng.choice(["add", "mul", "max", "min", "sub", "modadd"]), a, b, rng.randint(1, 7))
    return names, eqs


def _scm_eval(names, eqs, do=None):
    do = do or {}
    val = {}
    for v in names:
        if v in do:
            val[v] = do[v]
            continue
        e = eqs[v]
        if e[0] == "const":
            val[v] = e[1]
        else:
            op, a, b, k = e
            x, y = val[a], val[b]
            val[v] = {"add": x + y + k, "mul": x * y - k, "max": max(x, y) + k, "min": min(x, y) * k,
                      "sub": x - y + k, "modadd": (x + y) % 11 + k}[op]
    return val


def _scm_text(names, eqs):
    lines = []
    for v in names:
        e = eqs[v]
        if e[0] == "const":
            lines.append(f"{v} = {e[1]}")
        else:
            op, a, b, k = e
            lines.append(f"{v} = " + {"add": f"{a} + {b} + {k}", "mul": f"{a} * {b} - {k}", "max": f"max({a}, {b}) + {k}",
                                      "min": f"min({a}, {b}) * {k}", "sub": f"{a} - {b} + {k}",
                                      "modadd": f"({a} + {b}) mod 11 + {k}"}[op])
    return "; ".join(lines)


def tasks_counterfactual_reasoning():
    out = []
    rng = R("cf", 0)
    x, y, z = rng.sample(range(1, 20), 3)
    k = rng.randint(2, 6)
    out.append(task(f"Structural equations: X = {x}, Y = {y} (independent of X), Z = {z}, T = {k}*X + Y + Z. Now intervene: set X "
                    "to the current value of Y, leaving Y and Z unchanged. By how much does T change (new T minus old T)?" + ANS,
                    {"type": "numeric", "expected": (k * y + y + z) - (k * x + y + z)}))
    for i, (n, nd) in ((1, (6, 1)), (3, (7, 2))):
        rng = R("cf", i)
        while True:
            names, eqs = _scm(rng, n)
            base = _scm_eval(names, eqs)
            targets = rng.sample(names[1:-1], nd)
            do = {t: base[t] + rng.choice([-3, 2, 5]) for t in targets}
            new = _scm_eval(names, eqs, do)
            last = names[-1]
            if new[last] != base[last]:
                break
        dtxt = " and ".join(f"do({t} = {v})" for t, v in do.items())
        out.append(task(f"A deterministic causal model has equations (evaluated in order): {_scm_text(names, eqs)}. An "
                        f"intervention {dtxt} replaces the equation(s) of the intervened variable(s) with the given constant(s); "
                        f"all other equations remain. By how much does {last} change relative to the un-intervened model "
                        f"(new {last} minus old {last})?" + ANS, {"type": "numeric", "expected": new[last] - base[last]}))
    rng = R("cf", 2)
    tasks = {n: rng.randint(3, 12) for n in "ABCDEF"}
    deps = {"A": [], "B": [], "C": ["A"], "D": ["A", "B"], "E": ["C", "D"], "F": ["B"]}

    def span(t):
        fin = {}
        for n in "ABCDEF":
            fin[n] = max((fin[d] for d in deps[n]), default=0) + t[n]
        return max(fin.values())
    base = span(tasks)
    while True:
        who, extra = rng.choice("ABCDEF"), rng.randint(3, 9)
        t2 = dict(tasks); t2[who] += extra
        if span(t2) - base != extra and span(t2) != base:
            break
        if span(t2) == base and rng.random() < 0.5:
            break
    out.insert(2, task(f"A project has tasks with durations in minutes {tasks} and prerequisites {deps} (unlimited parallel workers; a "
                       f"task starts when all its prerequisites are done). Counterfactual: had task {who} taken {extra} minutes longer, by "
                       "how many minutes would the total project completion time have been delayed (0 if not at all)?" + ANS,
                       {"type": "numeric", "expected": span(t2) - base}))
    return out


# ------------------------------------------------------------------ 5. sequential state tracking
def tasks_sequential_state_tracking():
    out = []
    rng = R("state", 0)
    items = ["bolts", "gears", "springs"]
    inv = {i: rng.randint(5, 20) for i in items}
    lines = [f"Start: {inv['bolts']} bolts, {inv['gears']} gears, {inv['springs']} springs."]
    for _ in range(14):
        it = rng.choice(items)
        op = rng.choice(["add", "remove", "double", "swap", "halve"])
        if op == "add":
            n = rng.randint(1, 9); inv[it] += n; lines.append(f"Add {n} {it}.")
        elif op == "remove":
            n = rng.randint(1, max(1, min(5, inv[it]))) if inv[it] else 0
            n = min(n, inv[it]); inv[it] -= n; lines.append(f"Remove {n} {it}.")
        elif op == "double":
            inv[it] *= 2; lines.append(f"Double the {it}.")
        elif op == "halve":
            inv[it] //= 2; lines.append(f"Halve the {it}, rounding down.")
        else:
            o = rng.choice([x for x in items if x != it]); inv[it], inv[o] = inv[o], inv[it]
            lines.append(f"Swap the counts of {it} and {o}.")
    out.append(task(" ".join(lines) + " Report the final counts." + JSN + " Use keys bolts, gears, springs.",
                    {"type": "json", "expected": dict(inv)}))
    rng = R("state", 1)
    stack, prog = [], []
    for _ in range(18):
        ops = ["push"] + (["dup", "pop"] if stack else []) + (["add", "mul", "sub", "swap", "over"] if len(stack) >= 2 else [])
        op = rng.choice(ops)
        if op == "push":
            v = rng.randint(-5, 9); stack.append(v); prog.append(f"PUSH {v}")
        elif op == "dup":
            stack.append(stack[-1]); prog.append("DUP")
        elif op == "pop":
            stack.pop(); prog.append("POP")
        elif op == "swap":
            stack[-1], stack[-2] = stack[-2], stack[-1]; prog.append("SWAP")
        elif op == "over":
            stack.append(stack[-2]); prog.append("OVER")
        else:
            b, a = stack.pop(), stack.pop()
            stack.append({"add": a + b, "mul": a * b, "sub": a - b}[op]); prog.append(op.upper())
    out.append(task("A stack machine starts empty. Instructions: PUSH n pushes n; POP discards the top; DUP duplicates the top; SWAP "
                    "exchanges the top two; OVER pushes a copy of the second-from-top; ADD/MUL/SUB pop b then a and push a+b, a*b, "
                    "a-b respectively. Run: " + "; ".join(prog) + ". Give the final stack from bottom to top as a JSON list." + JSN,
                    {"type": "json", "expected": stack}))
    rng = R("state", 2)
    bal = {"X": rng.randint(20, 60), "Y": rng.randint(20, 60), "Z": rng.randint(20, 60)}
    start = dict(bal)
    applied, txt = {}, []
    for i in range(1, 13):
        if i > 4 and rng.random() < 0.25 and applied:
            k = rng.choice(list(applied))
            _, a, b, amt = applied[k]
            txt.append(f"R{i}: reverse T{k}.")
            if bal[b] >= amt:
                bal[a] += amt; bal[b] -= amt; applied.pop(k)
        else:
            a, b = rng.sample(["X", "Y", "Z"], 2)
            amt = rng.randint(5, 45)
            txt.append(f"T{i}: transfer {amt} from {a} to {b}.")
            if bal[a] >= amt:
                bal[a] -= amt; bal[b] += amt; applied[i] = (i, a, b, amt)
    out.append(task(f"Accounts start at X={start['X']}, Y={start['Y']}, Z={start['Z']}. Process these in order. A transfer that would "
                    "make the source negative is rejected entirely (no effect). 'reverse Tk' undoes transaction Tk (moving the amount back) "
                    "only if Tk was actually applied and not already reversed, and only if the account that must pay it back has "
                    "enough funds; otherwise it has no effect. " + " ".join(txt) + " Report final balances." + JSN +
                    " Use keys X, Y, Z.", {"type": "json", "expected": bal}))
    rng = R("state", 3)
    regs = {"a": rng.randint(1, 5), "b": 0, "c": rng.randint(3, 6)}
    prog = [f"1: ADD b a", "2: ADD a 1", "3: DEC c", "4: JNZ c 1", f"5: MUL b {rng.randint(2, 3)}", "6: HALT"]
    r = dict(regs)
    pc = 1
    steps = 0
    mul = int(prog[4].split()[-1])
    while pc != 6 and steps < 1000:
        steps += 1
        if pc == 1: r["b"] += r["a"]; pc = 2
        elif pc == 2: r["a"] += 1; pc = 3
        elif pc == 3: r["c"] -= 1; pc = 4
        elif pc == 4: pc = 1 if r["c"] != 0 else 5
        elif pc == 5: r["b"] *= mul; pc = 6
    out.append(task(f"A register machine with registers a, b, c starts with a={regs['a']}, b=0, c={regs['c']}. Program (instruction "
                    "numbers shown): " + "; ".join(prog) + ". 'ADD r x' adds register or integer x to r; 'MUL r k' multiplies r by "
                    "k; 'DEC r' subtracts 1; 'JNZ r n' jumps to instruction n if r is not zero, else continues; execution proceeds to "
                    "the next numbered instruction and stops at HALT. Give the final register values." + JSN +
                    " Use keys a, b, c.", {"type": "json", "expected": {"a": r["a"], "b": r["b"], "c": r["c"]}}))
    return out


# ------------------------------------------------------------------ 6. combinatorial search
COIN12_PROMPT = (
    "Twelve coins numbered 1-12 look identical; exactly one is counterfeit and is either heavier or lighter than the rest. "
    "Using a balance scale at most 3 times, give a complete decision tree that identifies the counterfeit coin AND whether it "
    "is heavy or light in every case. Output the tree as JSON in a ```json block using this format: internal node "
    "{\"weigh\": [[left coins],[right coins]], \"left_heavy\": node, \"balanced\": node, \"right_heavy\": node}; "
    "leaf {\"coin\": n, \"kind\": \"heavy\"|\"light\"}. Pans must hold equal numbers of coins.")


def tasks_combinatorial_search():
    out = [task(COIN12_PROMPT, {"type": "validator", "name": "coin12"}, tags=["regression", "coin12"],
                constraints=[{"id": "tree_json", "kind": "json_valid", "text": "the tree is valid JSON"}])]
    rng = R("comb", 1)
    w = [rng.randint(3, 19) for _ in range(12)]
    v = [rng.randint(3, 40) for _ in range(12)]
    cap = sum(w) // 2 - rng.randint(0, 3)
    dp = [0] * (cap + 1)
    for wi, vi in zip(w, v):
        for c in range(cap, wi - 1, -1):
            dp[c] = max(dp[c], dp[c - wi] + vi)
    out.append(task(f"0/1 knapsack: each item may be chosen at most once. Weights {w}, values {v}, capacity {cap}. What is the maximum "
                    "total value?" + ANS, {"type": "numeric", "expected": dp[cap]}))
    rng = R("comb", 2)
    n = 8
    d = [[0] * n for _ in range(n)]
    for i in range(n):
        for j in range(i + 1, n):
            d[i][j] = d[j][i] = rng.randint(5, 60)
    best = min(sum(d[a][b] for a, b in zip((0, *p), (*p, 0))) for p in itertools.permutations(range(1, n)))
    out.append(task("Travelling salesman: 8 cities labelled 0-7 with symmetric distances (row i, column j):\n" +
                    "\n".join(" ".join(f"{x:3d}" for x in row) for row in d) +
                    "\nWhat is the length of the shortest tour that starts at city 0, visits every other city exactly once and "
                    "returns to city 0?" + ANS, {"type": "numeric", "expected": best}))
    rng = R("comb", 3)
    n = 7
    forb = set(rng.sample([(i, j) for i in range(n) for j in range(n)], 12))
    dp = {0: 1}
    for i in range(n):
        nd = {}
        for mask, c in dp.items():
            for j in range(n):
                if not mask >> j & 1 and (i, j) not in forb:
                    nd[mask | 1 << j] = nd.get(mask | 1 << j, 0) + c
        dp = nd
    cnt = dp.get((1 << n) - 1, 0)
    out.append(task(f"On a {n}x{n} board (rows and columns numbered 0-{n - 1}) these squares are forbidden: " +
                    ", ".join(f"({i},{j})" for i, j in sorted(forb)) + f". In how many ways can {n} rooks be placed on allowed squares so "
                    "that no two share a row or a column?" + ANS, {"type": "numeric", "expected": cnt}))
    return out


# ------------------------------------------------------------------ 7. algorithm design (sandbox-graded programs)
def _inversions(a):
    def sort(x):
        if len(x) < 2:
            return x, 0
        m = len(x) // 2
        l, cl = sort(x[:m]); r, cr = sort(x[m:])
        res, c, i, j = [], cl + cr, 0, 0
        while i < len(l) and j < len(r):
            if l[i] <= r[j]:
                res.append(l[i]); i += 1
            else:
                res.append(r[j]); j += 1; c += len(l) - i
        res += l[i:] + r[j:]
        return res, c
    return sort(list(a))[1]


def _kth_pair(nums, k):
    s = sorted(nums)
    lo, hi = 0, s[-1] - s[0]
    while lo < hi:
        mid = (lo + hi) // 2
        cnt, j = 0, 0
        for i in range(len(s)):
            while s[i] - s[j] > mid:
                j += 1
            cnt += i - j
        if cnt >= k:
            hi = mid
        else:
            lo = mid + 1
    return lo


def _count_sub_sum(a, k):
    seen, s, c = {0: 1}, 0, 0
    for x in a:
        s += x
        c += seen.get(s - k, 0)
        seen[s] = seen.get(s, 0) + 1
    return c


def _max_profit_k(k, prices):
    n = len(prices)
    if n < 2:
        return 0
    k = min(k, n // 2)
    buy, sell = [-math.inf] * (k + 1), [0] * (k + 1)
    for p in prices:
        for j in range(1, k + 1):
            buy[j] = max(buy[j], sell[j - 1] - p)
            sell[j] = max(sell[j], buy[j] + p)
    return sell[k]


def _gen(expr_seed, n, lo, hi):
    r = random.Random(expr_seed)
    return [r.randint(lo, hi) for _ in range(n)]


def tasks_algorithm_design():
    out = []
    cases = [{"id": f"small{i}", "call": f"({a!r},)", "expected": _inversions(a)} for i, a in
             enumerate([[], [1], [2, 1], [3, 1, 2], [5, 4, 3, 2, 1], [1, 1, 1], [2, 2, 1, 1]])]
    for s, n in ((7, 60000), (8, 100000)):
        cases.append({"id": f"large{s}", "call": f"([random.Random({s}).randint(0, 10**9) for _ in range({n})],)",
                      "expected": _inversions(_gen(s, n, 0, 10**9))})
    out.append(task("Write a Python function `count_inversions(a)` returning the number of pairs (i, j) with i < j and a[i] > a[j] "
                    "for a list of integers. It must handle lists of 100,000 elements within a few seconds. Provide the complete "
                    "function in a single ```python block.", {"type": "program", "kind": "function", "function": "count_inversions",
                                                              "cases": cases, "timeout_each": 6}))
    cases = [{"id": f"small{i}", "call": f"({a!r}, {k})", "expected": _kth_pair(a, k)} for i, (a, k) in
             enumerate([([1, 3, 1], 1), ([1, 1, 1], 2), ([1, 6, 1], 3), ([9, 10, 7, 10, 6, 1, 5, 4, 9, 8], 18)])]
    for s, n, k in ((11, 20000, 100000000), (12, 20000, 1234567)):
        cases.append({"id": f"large{s}", "call": f"([random.Random({s}).randint(0, 10**6) for _ in range({n})], {k})",
                      "expected": _kth_pair(_gen(s, n, 0, 10**6), k)})
    out.append(task("Write `kth_smallest_pair_distance(nums, k)` returning the k-th smallest value (k is 1-indexed) among the absolute "
                    "differences |nums[i] - nums[j]| over all pairs i < j. Inputs can have 20,000 elements (about 2*10^8 pairs), so the "
                    "solution must be well below quadratic time. Complete function in a single ```python block.",
                    {"type": "program", "kind": "function", "function": "kth_smallest_pair_distance", "cases": cases,
                     "timeout_each": 6}))
    cases = [{"id": f"small{i}", "call": f"({a!r}, {k})", "expected": _count_sub_sum(a, k)} for i, (a, k) in
             enumerate([([1, 1, 1], 2), ([1, -1, 0], 0), ([], 0), ([3, 4, 7, 2, -3, 1, 4, 2], 7), ([0, 0, 0, 0], 0)])]
    for s, n in ((21, 200000), (22, 150000)):
        cases.append({"id": f"large{s}", "call": f"([random.Random({s}).randint(-3, 3) for _ in range({n})], 5)",
                      "expected": _count_sub_sum(_gen(s, n, -3, 3), 5)})
    out.append(task("Write `count_subarrays_with_sum(a, k)` returning how many contiguous non-empty subarrays of integer list `a` "
                    "(which may contain negative numbers and zeros) sum exactly to k. Lists may contain 200,000 elements. Complete "
                    "function in a single ```python block.", {"type": "program", "kind": "function", "function":
                                                              "count_subarrays_with_sum", "cases": cases, "timeout_each": 6}))
    prices = [[], [5], [3, 2, 6, 5, 0, 3], [1, 2, 3, 4, 5], [7, 6, 4, 3, 1]]
    cases = [{"id": f"small{i}", "call": f"({k}, {p!r})", "expected": _max_profit_k(k, p)} for i, (k, p) in
             enumerate([(2, prices[2]), (1, prices[3]), (2, prices[4]), (3, prices[0]), (1, prices[1]), (2, [2, 4, 1])])]
    for s, n, k in ((31, 3000, 40), (32, 2500, 300)):
        cases.append({"id": f"large{s}", "call": f"({k}, [random.Random({s}).randint(1, 1000) for _ in range({n})])",
                      "expected": _max_profit_k(k, _gen(s, n, 1, 1000))})
    out.append(task("Write `max_profit(k, prices)`: given daily stock prices and at most k buy-sell transactions (you must sell before "
                    "buying again, one share at a time), return the maximum profit. prices may have 3,000 entries and k up to 300. "
                    "Complete function in a single ```python block.", {"type": "program", "kind": "function", "function": "max_profit",
                                                                       "cases": cases, "timeout_each": 6}))
    return out


# ------------------------------------------------------------------ 8. code generation
def parse_duration(s):
    import re
    if not isinstance(s, str) or not s.strip():
        raise ValueError("empty")
    m = re.fullmatch(r"\s*(?:(\d+(?:\.\d+)?)d)?(?:(\d+(?:\.\d+)?)h)?(?:(\d+(?:\.\d+)?)m)?(?:(\d+(?:\.\d+)?)s)?\s*", s)
    if not m or not any(m.groups()):
        raise ValueError("bad")
    d, h, mi, sec = (float(x) if x else 0 for x in m.groups())
    return int(round(d * 86400 + h * 3600 + mi * 60 + sec))


def evaluate_rpn(tokens):
    st = []
    for t in tokens:
        if t in ("+", "-", "*", "/"):
            b, a = st.pop(), st.pop()
            if t == "+": st.append(a + b)
            elif t == "-": st.append(a - b)
            elif t == "*": st.append(a * b)
            else:
                if b == 0:
                    raise ZeroDivisionError
                q = abs(a) // abs(b)
                st.append(q if (a >= 0) == (b >= 0) else -q)
        else:
            st.append(int(t))
    if len(st) != 1:
        raise ValueError("malformed")
    return st[0]


def normalize_path(p):
    parts = []
    for seg in p.split("/"):
        if seg in ("", "."):
            continue
        if seg == "..":
            if parts and parts[-1] != "..":
                parts.pop()
            elif not p.startswith("/"):
                parts.append("..")
        else:
            parts.append(seg)
    r = "/".join(parts)
    return ("/" + r) if p.startswith("/") else (r or ".")


def wrap_text(text, width):
    lines, cur = [], ""
    for w in text.split():
        if not cur:
            cur = w
        elif len(cur) + 1 + len(w) <= width:
            cur += " " + w
        else:
            lines.append(cur); cur = w
    if cur:
        lines.append(cur)
    return lines


def _cases_from(fn, inputs, err_types=(ValueError, ZeroDivisionError, IndexError)):
    cases = []
    for i, args in enumerate(inputs):
        call = repr(tuple(args))
        try:
            cases.append({"id": f"c{i}", "call": call, "expected": fn(*args)})
        except err_types as e:
            cases.append({"id": f"c{i}", "call": call, "expect_error": type(e).__name__})
    return cases


def tasks_code_generation():
    out = []
    ins = [("90s",), ("1h30m",), ("2d",), ("1h1m1s",), ("1.5h",), ("0s",), ("45m30s",), ("",), ("5x",), ("m5",), ("1d12h",), ("10",), ("1h 5m",), ("3.25m",)]
    out.append(task("Write `parse_duration(s)` converting strings made of optional parts in the fixed order days `d`, hours `h`, minutes `m`, "
                    "seconds `s` (each a non-negative number, decimals allowed, e.g. \"1d2h3.5m4s\") into a whole number of seconds "
                    "(round to nearest integer). Reject empty strings, strings with no unit, unknown units, or wrong order by "
                    "raising ValueError. No surrounding-whitespace tolerance is required except leading/trailing spaces. Complete "
                    "function in a ```python block.", {"type": "program", "kind": "function", "function": "parse_duration",
                                                       "cases": _cases_from(parse_duration, ins)}))
    ins = [(["2", "3", "+"],), (["4", "13", "5", "/", "+"],), (["7", "-2", "/"],), (["-7", "2", "/"],), (["-7", "-2", "/"],), (["1", "0", "/"],),
           (["3"],), (["1", "2"],), (["10", "6", "9", "3", "+", "-11", "*", "/", "*", "17", "+", "5", "+"],), (["5", "1", "2", "+", "4", "*", "+", "3", "-"],)]
    out.append(task("Write `evaluate_rpn(tokens)` evaluating a Reverse Polish Notation expression given as a list of string tokens with "
                    "integers (possibly negative) and the operators + - * /. Division truncates toward zero. Raise ZeroDivisionError "
                    "on division by zero and ValueError if the expression is malformed (leftover or missing operands). Complete "
                    "function in a ```python block.", {"type": "program", "kind": "function", "function": "evaluate_rpn",
                                                       "cases": _cases_from(evaluate_rpn, ins)}))
    ins = [("/a/./b/../../c/",), ("/../",), ("a/b/../../..",), ("a//b///c",), ("",), ("/",), ("./",), ("../x",), ("/a/b/c/../../d",), ("a/./b/..",), ("../../a/../b",)]
    out.append(task("Write `normalize_path(p)` canonicalising a Unix-style path string: collapse repeated slashes, drop `.` segments, resolve "
                    "`..` against preceding segments, no trailing slash (except root `/`). For absolute paths `..` above root is ignored. "
                    "For relative paths leading `..` segments that cannot be resolved are kept, and an empty result is `.`. Complete "
                    "function in a ```python block.", {"type": "program", "kind": "function", "function": "normalize_path",
                                                       "cases": _cases_from(normalize_path, ins)}))
    ins = [("the quick brown fox jumps over the lazy dog", 10), ("a b c", 1), ("", 5), ("supercalifragilistic is long", 8),
           ("aaa bbb ccc", 7), ("aaa bbb ccc", 8), ("one", 3), ("  spaced   out  words ", 6), ("x y z w", 3)]
    out.append(task("Write `wrap_text(text, width)` that greedily wraps `text` (split on any whitespace, words joined by single spaces) into "
                    "a list of lines each at most `width` characters. A word longer than width gets its own line, unbroken. Empty text "
                    "gives []. Complete function in a ```python block.", {"type": "program", "kind": "function", "function": "wrap_text",
                                                                          "cases": _cases_from(wrap_text, ins)}))
    return out


# ------------------------------------------------------------------ 9. code repair
BUG_FIRST_GE = '''def first_ge(a, x):
    """Index of the first element >= x in sorted list a, or len(a) if none."""
    lo, hi = 0, len(a) - 1
    while lo < hi:
        mid = (lo + hi) // 2
        if a[mid] < x:
            lo = mid + 1
        else:
            hi = mid
    return lo
'''


def first_ge(a, x):
    import bisect
    return bisect.bisect_left(a, x)


BUG_MERGE = '''def merge_intervals(iv):
    """Merge overlapping or touching closed intervals; return sorted list of [lo, hi]."""
    out = []
    for lo, hi in iv:
        if out and lo < out[-1][1]:
            out[-1][1] = max(out[-1][1], hi)
        else:
            out.append([lo, hi])
    return out
'''


def merge_intervals(iv):
    out = []
    for lo, hi in sorted(iv):
        if out and lo <= out[-1][1]:
            out[-1][1] = max(out[-1][1], hi)
        else:
            out.append([lo, hi])
    return out


BUG_GROUP = '''def group_runs(xs, acc=[]):
    """Split xs into maximal runs of equal consecutive elements: [1,1,2] -> [[1,1],[2]]."""
    for x in xs:
        if acc and acc[-1][-1] == x:
            acc[-1].append(x)
        else:
            acc.append([x])
    return acc
'''


def group_runs(xs):
    acc = []
    for x in xs:
        if acc and acc[-1][-1] == x:
            acc[-1].append(x)
        else:
            acc.append([x])
    return acc


BUG_TOPK = '''def top_k_frequent(words, k):
    """The k most frequent words; ties broken alphabetically (a before b)."""
    counts = {}
    for w in words:
        counts[w] = counts.get(w, 0) + 1
    ranked = sorted(counts, key=lambda w: counts[w], reverse=True)
    return ranked[:k]
'''


def top_k_frequent(words, k):
    c = {}
    for w in words:
        c[w] = c.get(w, 0) + 1
    return sorted(c, key=lambda w: (-c[w], w))[:k]


def _repair(name, fn, buggy, symptom, inputs, seqs=False):
    cases = [{"id": f"c{i}", "call": repr(tuple(a)), "expected": fn(*[list(x) if isinstance(x, list) else x for x in a])}
             for i, a in enumerate(inputs)]
    return task(f"The following function is reported to be buggy ({symptom}). Fix it and give the complete corrected function in a "
                f"```python block.\n```python\n{buggy}```", {"type": "program", "kind": "function", "function": name, "cases": cases})


def tasks_code_repair():
    rng = R("repair", 0)
    ins = [([1, 2, 2, 2, 3], 2), ([1, 2, 3], 5), ([1, 2, 3], 0), ([], 1), ([4], 4), ([4], 5), ([1, 1, 1, 1], 1), ([1, 3, 5, 7], 4),
           ([1, 3, 5, 7], 7), ([1, 3, 5, 7], 8)]
    ins += [(sorted(rng.randint(0, 20) for _ in range(rng.randint(0, 12))), rng.randint(-1, 21)) for _ in range(20)]
    out = [_repair("first_ge", first_ge, BUG_FIRST_GE, "returns the wrong index for some inputs, e.g. when every element is smaller than x", ins)]
    ins = [([[1, 3], [2, 6], [8, 10], [15, 18]],), ([[1, 4], [4, 5]],), ([],), ([[5, 7], [1, 2]],), ([[1, 10], [2, 3]],), ([[3, 4], [1, 2]],)]
    ins += [([[rng.randint(0, 12), 0] for _ in range(rng.randint(0, 6))],) for _ in range(0)]
    gen = []
    for _ in range(20):
        iv = []
        for _ in range(rng.randint(0, 7)):
            a = rng.randint(0, 25); iv.append([a, a + rng.randint(0, 6)])
        gen.append((iv,))
    out.append(_repair("merge_intervals", merge_intervals, BUG_MERGE, "some inputs produce unmerged or unsorted output", ins + gen))
    ins = [([1, 1, 2],), ([3],), ([],), ([1, 2, 2, 3, 3, 3],), ([5, 5],), ([7, 8, 7],)]
    ins += [([rng.randint(0, 2) for _ in range(rng.randint(0, 8))],) for _ in range(15)]
    out.append(_repair("group_runs", group_runs, BUG_GROUP, "calling it twice in the same program gives surprising results", ins))
    ws = ["a", "b", "a", "c", "b", "a", "d"]
    ins = [(ws, 2), (ws, 1), (ws, 4), (["x", "y"], 2), (["y", "x"], 1), ([], 3), (["b", "a", "c", "c", "b"], 3), (["z", "z", "y", "y", "x"], 2)]
    ins += [([rng.choice("abcdefg") for _ in range(rng.randint(1, 20))], rng.randint(1, 5)) for _ in range(15)]
    out.append(_repair("top_k_frequent", top_k_frequent, BUG_TOPK, "results for tied counts are not always the documented ones", ins))
    return out
