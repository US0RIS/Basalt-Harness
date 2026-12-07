"""Authoring generators, part B (categories 10-18). See gen_a for conventions."""
from __future__ import annotations

import datetime as dt
import itertools
from collections import deque

from .gen_a import ANS, JSN, R, task
from .refcheck import host_eval

REPO_REFS: list = []   # reference (correct) file sets, parallel to the repository tasks; used by build-time self-checks
REPO_NOTE = ("\nIf you have file tools, edit the files in the workspace. Otherwise (or additionally) reply with the COMPLETE new "
             "contents of every file you change, each in its own fenced block whose first line is `# file: <name>`.")


def _listing(files):
    return "\n\n".join(f"# file: {n}\n```python\n{c}```" for n, c in files.items())


def _repo_task(title, files, ref_files, request, prelude, calls):
    cases = []
    for i, (c, e) in enumerate(calls):
        got = host_eval(ref_files, prelude, c)
        assert got == e, f"{title}: reference gives {got!r} for {c}, hand-written expectation {e!r}"
        cases.append({"id": f"t{i}", "call": c, "expected": got})
    return task(f"Repository `{title}` contains these files:\n\n{_listing(files)}\n\n{request}{REPO_NOTE}",
                {"type": "program", "kind": "repo", "files": files, "prelude": prelude, "cases": cases},
                workspace_files=files, requires={"tools": False}, tags=["repo"]), ref_files


# ------------------------------------------------------------------ 10. repository-level SWE
def tasks_repository_swe():
    out = []
    # --- pricing
    f1 = {"money.py": "def to_cents(amount):\n    \"\"\"Convert a dollar amount (float or str) to integer cents.\"\"\"\n    return int(amount * 100)\n",
          "pricing.py": ("from money import to_cents\n\n\ndef line_total(price, qty):\n    return to_cents(price) * qty\n\n\n"
                         "def order_total(lines, discount_pct=0):\n    \"\"\"lines: list of (price, qty). Returns total cents.\"\"\"\n"
                         "    subtotal = sum(line_total(p, q) for p, q in lines)\n    return subtotal - subtotal * discount_pct // 100\n")}
    r1 = {"money.py": ("from decimal import Decimal, ROUND_HALF_UP\n\n\ndef to_cents(amount):\n"
                       "    return int((Decimal(str(amount)) * 100).quantize(Decimal(1), rounding=ROUND_HALF_UP))\n"),
          "pricing.py": ("from money import to_cents\n\n\ndef line_total(price, qty):\n    if qty <= 0:\n        raise ValueError('qty')\n"
                         "    return to_cents(price) * qty\n\n\ndef order_total(lines, discount_pct=0):\n"
                         "    subtotal = sum(line_total(p, q) for p, q in lines)\n    discount = (subtotal * discount_pct + 50) // 100\n"
                         "    return max(0, subtotal - discount)\n")}
    prelude = ("def _err(f, *a):\n    try:\n        f(*a)\n        return 'no error'\n    except Exception as e:\n        return type(e).__name__\n")
    calls = [("(money.to_cents(19.99),)", 1999), ("(money.to_cents('0.29'),)", 29), ("(money.to_cents(1.005),)", 101),
             ("(pricing.order_total([(19.99, 3)]),)", 5997), ("(pricing.order_total([(0.1, 3), (0.29, 1)]),)", 59),
             ("(pricing.order_total([(10.0, 1)], 15),)", 850), ("(pricing.order_total([(0.99, 1)], 50),)", 49),
             ("(pricing.order_total([(0.01, 1)], 50),)", 0), ("(pricing.order_total([(33.33, 1)], 10),)", 3000),
             ("(_err(pricing.line_total, 1.0, 0),)", "ValueError"), ("(pricing.order_total([]),)", 0)]
    out.append(_repo_task("pricing", f1, r1, "Bug report: order totals are off by a cent for some prices (19.99 x 3 should be 5997 cents). Fix the repository so that: "
                          "`to_cents` converts the decimal value exactly and rounds half-up to the cent; the discount AMOUNT is subtotal*pct/100 "
                          "rounded half-up to a whole cent (not floored), and the total is subtotal minus that amount, never below zero; "
                          "`line_total` raises ValueError for qty <= 0.", prelude, calls))
    # --- calculator
    f2 = {"lexer.py": ("def tokenize(s):\n    \"\"\"Split an arithmetic expression into tokens: numbers (int/float) and single-char operators.\"\"\"\n"
                       "    tokens, i = [], 0\n    while i < len(s):\n        c = s[i]\n        if c.isspace():\n            i += 1\n"
                       "        elif c.isdigit() or c == '.':\n            j = i\n            while j < len(s) and (s[j].isdigit() or s[j] == '.'):\n"
                       "                j += 1\n            tokens.append(float(s[i:j]) if '.' in s[i:j] else int(s[i:j]))\n            i = j\n"
                       "        elif c in '+-*/()':\n            tokens.append(c)\n            i += 1\n"
                       "        else:\n            raise ValueError('bad character ' + c)\n    return tokens\n"),
          "evaluator.py": ("from lexer import tokenize\n\n\nclass _P:\n    def __init__(self, toks):\n        self.t, self.i = toks, 0\n\n"
                           "    def peek(self):\n        return self.t[self.i] if self.i < len(self.t) else None\n\n"
                           "    def take(self):\n        v = self.peek()\n        self.i += 1\n        return v\n\n"
                           "    def expr(self):\n        v = self.term()\n        while self.peek() in ('+', '-'):\n"
                           "            op = self.take()\n            r = self.term()\n            v = v + r if op == '+' else v - r\n        return v\n\n"
                           "    def term(self):\n        v = self.unary()\n        while self.peek() in ('*', '/'):\n"
                           "            op = self.take()\n            r = self.unary()\n            v = v * r if op == '*' else v / r\n        return v\n\n"
                           "    def unary(self):\n        if self.peek() == '-':\n            self.take()\n            return -self.unary()\n"
                           "        return self.atom()\n\n"
                           "    def atom(self):\n        v = self.take()\n        if v == '(':\n            r = self.expr()\n"
                           "            if self.take() != ')':\n                raise ValueError('expected )')\n            return r\n"
                           "        if isinstance(v, (int, float)):\n            return v\n        raise ValueError('unexpected token')\n\n\n"
                           "def evaluate(s):\n    p = _P(tokenize(s))\n    v = p.expr()\n    if p.peek() is not None:\n        raise ValueError('trailing input')\n    return v\n")}
    r2 = dict(f2)
    r2["lexer.py"] = f2["lexer.py"].replace("'+-*/()'", "'+-*/()^%'")
    r2["evaluator.py"] = (f2["evaluator.py"]
                          .replace("while self.peek() in ('*', '/'):\n            op = self.take()\n            r = self.unary()\n            v = v * r if op == '*' else v / r",
                                   "while self.peek() in ('*', '/', '%'):\n            op = self.take()\n            r = self.unary()\n"
                                   "            v = v * r if op == '*' else (v / r if op == '/' else v % r)")
                          .replace("        return self.atom()\n", "        return self.power()\n\n    def power(self):\n        b = self.atom()\n"
                                   "        if self.peek() == '^':\n            self.take()\n            return b ** self.unary()\n        return b\n"))
    prelude = ("def _err(s):\n    try:\n        evaluate(s)\n        return 'no error'\n    except Exception as e:\n        return type(e).__name__\n")
    calls = [("(evaluator.evaluate('2^3'),)", 8), ("(evaluator.evaluate('2^3^2'),)", 512), ("(evaluator.evaluate('-2^2'),)", -4),
             ("(evaluator.evaluate('(-2)^2'),)", 4), ("(evaluator.evaluate('10 % 4 * 3'),)", 6), ("(evaluator.evaluate('2*3^2'),)", 18),
             ("(evaluator.evaluate('2^-1'),)", 0.5), ("(evaluator.evaluate('7 - 2 - 1'),)", 4), ("(evaluator.evaluate('1+2*3'),)", 7),
             ("(evaluator.evaluate('2^(1+1)^2'),)", 16), ("(lexer.tokenize('3%2'),)", [3, '%', 2]),
             ("(_err2('2 ^ ^ 3'),)", "ValueError"), ("(_err2('4 $ 4'),)", "ValueError")]
    prelude += "def _err2(s):\n    return _err(s)\n"
    prelude = "from evaluator import evaluate\n" + prelude
    out.append(_repo_task("calc", f2, r2, "Feature request: extend the expression language with `^` (exponentiation, right-associative, binding "
                          "tighter than `*` `/` `%` and tighter than unary minus on its left, so `-2^2` is -4 and `2^3^2` is 512; the "
                          "exponent may itself be negative, e.g. `2^-1`) and `%` (modulo, same precedence as `*` and `/`). Malformed "
                          "input must still raise ValueError. Keep all existing behaviour.", prelude, calls))
    # --- calendar
    f3 = {"slots.py": ("def overlaps(a, b):\n    \"\"\"True if half-open intervals a=(s,e), b=(s,e) share any time.\"\"\"\n"
                       "    return a[0] <= b[1] and b[0] <= a[1]\n"),
          "booking.py": ("from slots import overlaps\n\n\nclass Calendar:\n    def __init__(self):\n        self.items = []\n\n"
                         "    def book(self, start, end):\n        \"\"\"Book [start, end). Return True if booked, False if it conflicts.\"\"\"\n"
                         "        slot = (start, end)\n        if any(overlaps(slot, s) for s in self.items):\n            return False\n"
                         "        self.items.append(slot)\n        return True\n")}
    r3 = {"slots.py": f3["slots.py"].replace("a[0] <= b[1] and b[0] <= a[1]", "a[0] < b[1] and b[0] < a[1]"),
          "booking.py": (f3["booking.py"].replace("        slot = (start, end)\n", "        if end <= start:\n            raise ValueError('empty or reversed slot')\n        slot = (start, end)\n")
                         + "\n    def free_slots(self, day_start, day_end):\n        \"\"\"Maximal free gaps within [day_start, day_end), sorted.\"\"\"\n"
                           "        gaps, cur = [], day_start\n        for s, e in sorted(self.items):\n            if e <= day_start or s >= day_end:\n"
                           "                continue\n            if s > cur:\n                gaps.append((cur, s))\n            cur = max(cur, e)\n"
                           "        if cur < day_end:\n            gaps.append((cur, day_end))\n        return gaps\n")}
    prelude = ("import booking\n\ndef _seq(ops):\n    c = booking.Calendar()\n    return [c.book(a, b) for a, b in ops]\n\n"
               "def _free(ops, lo, hi):\n    c = booking.Calendar()\n    for a, b in ops:\n        c.book(a, b)\n    return [list(g) for g in c.free_slots(lo, hi)]\n\n"
               "def _err(a, b):\n    try:\n        booking.Calendar().book(a, b)\n        return 'no error'\n    except Exception as e:\n        return type(e).__name__\n")
    calls = [("(_seq([(9, 10), (10, 11)]),)", [True, True]), ("(_seq([(9, 11), (10, 12), (11, 12)]),)", [True, False, True]),
             ("(_seq([(9, 12), (9, 12)]),)", [True, False]), ("(_seq([(1, 5), (2, 3)]),)", [True, False]),
             ("(_free([(9, 10), (12, 13)], 8, 17),)", [[8, 9], [10, 12], [13, 17]]), ("(_free([], 8, 17),)", [[8, 17]]),
             ("(_free([(8, 17)], 8, 17),)", []), ("(_free([(7, 9), (16, 20)], 8, 17),)", [[9, 16]]),
             ("(_free([(10, 12), (11, 14)], 9, 15),)", [[9, 10], [12, 15]]), ("(_err(5, 5),)", "ValueError"), ("(_err(6, 2),)", "ValueError")]
    out.append(_repo_task("calendar", f3, r3, "Bug + feature: back-to-back bookings like (9,10) then (10,11) are wrongly rejected - intervals are "
                          "half-open, touching is not a conflict. Also reject empty/reversed slots (end <= start) by raising ValueError "
                          "from `Calendar.book`, and add `Calendar.free_slots(day_start, day_end)` returning the sorted list of maximal free "
                          "(start, end) gaps inside the day window, ignoring bookings outside it.", prelude, calls))
    # --- ttl cache (held out)
    f4 = {"ttl_cache.py": ("class TTLCache:\n    def __init__(self, capacity, ttl, clock):\n        self.cap, self.ttl, self.clock = capacity, ttl, clock\n"
                           "        self.data = {}   # key -> (value, stored_at)\n        self.order = []  # least recently used first\n\n"
                           "    def put(self, key, value):\n        if key in self.data:\n            self.order.remove(key)\n"
                           "        elif len(self.data) >= self.cap:\n            old = self.order.pop(0)\n            del self.data[old]\n"
                           "        self.data[key] = (value, self.clock())\n        self.order.append(key)\n\n"
                           "    def get(self, key, default=None):\n        if key not in self.data:\n            return default\n"
                           "        value, at = self.data[key]\n        if self.clock() - at > self.ttl:\n            del self.data[key]\n"
                           "            self.order.remove(key)\n            return default\n        return value\n")}
    r4 = {"ttl_cache.py": ("class TTLCache:\n    def __init__(self, capacity, ttl, clock):\n        self.cap, self.ttl, self.clock = capacity, ttl, clock\n"
                           "        self.data = {}\n        self.order = []\n        self.hits = self.misses = self.evictions = 0\n\n"
                           "    def _expired(self, key):\n        return self.clock() - self.data[key][1] >= self.ttl\n\n"
                           "    def _purge(self):\n        for k in [k for k in self.order if self._expired(k)]:\n            del self.data[k]\n            self.order.remove(k)\n\n"
                           "    def put(self, key, value):\n        self._purge()\n        if key in self.data:\n            self.order.remove(key)\n"
                           "        elif len(self.data) >= self.cap:\n            old = self.order.pop(0)\n            del self.data[old]\n            self.evictions += 1\n"
                           "        self.data[key] = (value, self.clock())\n        self.order.append(key)\n\n"
                           "    def get(self, key, default=None):\n        if key in self.data and self._expired(key):\n            del self.data[key]\n            self.order.remove(key)\n"
                           "        if key not in self.data:\n            self.misses += 1\n            return default\n"
                           "        self.hits += 1\n        self.order.remove(key)\n        self.order.append(key)\n        return self.data[key][0]\n\n"
                           "    def stats(self):\n        return {'hits': self.hits, 'misses': self.misses, 'evictions': self.evictions}\n")}
    prelude = ("import ttl_cache\n\nclass _C:\n    t = 0\n    def __call__(self):\n        return self.t\n\n"
               "def _run(script):\n    clk = _C()\n    c = ttl_cache.TTLCache(2, 10, clk)\n    out = []\n    for op in script:\n"
               "        if op[0] == 'put':\n            c.put(op[1], op[2])\n        elif op[0] == 'get':\n            out.append(c.get(op[1]))\n"
               "        elif op[0] == 'tick':\n            clk.t += op[1]\n        elif op[0] == 'stats':\n            out.append(c.stats())\n"
               "    return out\n")
    calls = [("(_run([('put','a',1),('put','b',2),('get','a'),('put','c',3),('get','a'),('get','b')]),)", [1, 1, None]),
             ("(_run([('put','a',1),('tick',9),('get','a'),('tick',1),('get','a')]),)", [1, None]),
             ("(_run([('put','a',1),('tick',5),('put','b',2),('tick',5),('put','c',3),('get','a'),('get','b'),('get','c')]),)", [None, 2, 3]),
             ("(_run([('put','a',1),('put','b',2),('tick',10),('put','c',3),('put','d',4),('get','c'),('get','d')]),)", [3, 4]),
             ("(_run([('put','a',1),('get','a'),('get','x'),('put','b',2),('put','c',3),('stats',)]),)",
              [1, None, {"hits": 1, "misses": 1, "evictions": 1}]),
             ("(_run([('put','a',1),('tick',10),('get','a'),('stats',)]),)", [None, {"hits": 0, "misses": 1, "evictions": 0}]),
             ("(_run([('put','a',1),('put','a',2),('get','a'),('stats',)]),)", [2, {"hits": 1, "misses": 0, "evictions": 0}])]
    out.append(_repo_task("ttlcache", f4, r4, "Fix and extend `TTLCache`: (1) `get` must mark an entry as most recently used; (2) an entry is valid only "
                          "while its age is strictly less than ttl (age >= ttl means expired); (3) expired entries must not count against "
                          "capacity (purge them before evicting a live one); (4) add `stats()` returning {'hits', 'misses', 'evictions'} where an "
                          "expired lookup counts as a miss and only capacity-driven removal of a live entry counts as an eviction.", prelude, calls))
    # tag held-out last; also return references for self-check
    REPO_REFS.clear()
    REPO_REFS.extend(r for _, r in out)
    return [t for t, _ in out]


# ------------------------------------------------------------------ 11. visual reasoning (textual images)
def _rot_cw(g):
    return ["".join(g[len(g) - 1 - r][c] for r in range(len(g))) for c in range(len(g[0]))]


def _regions(g):
    h, w = len(g), len(g[0])
    seen, sizes = set(), []
    for i in range(h):
        for j in range(w):
            if g[i][j] == "#" and (i, j) not in seen:
                q, n = deque([(i, j)]), 0
                seen.add((i, j))
                while q:
                    a, b = q.popleft(); n += 1
                    for x, y in ((a + 1, b), (a - 1, b), (a, b + 1), (a, b - 1)):
                        if 0 <= x < h and 0 <= y < w and g[x][y] == "#" and (x, y) not in seen:
                            seen.add((x, y)); q.append((x, y))
                sizes.append(n)
    return sizes


def tasks_visual_reasoning():
    out = []
    rng = R("vis", 0)
    g = ["".join(rng.choice("#.") for _ in range(7)) for _ in range(5)]
    res = [r[::-1] for r in _rot_cw(g)]
    out.append(task("Here is a 5-row, 7-column picture ('#' = ink, '.' = blank):\n" + "\n".join(g) +
                    "\nRotate it 90 degrees clockwise, then mirror the result left-to-right. Give the resulting picture." + JSN +
                    " Use a list of strings, one per row.", {"type": "json", "expected": res}))
    rng = R("vis", 1)
    while True:
        g = ["".join("#" if rng.random() < 0.42 else "." for _ in range(11)) for _ in range(10)]
        s = _regions(g)
        if 4 <= len(s) <= 9 and max(s) >= 6:
            break
    out.append(task("In this 10x11 picture '#' cells are ink; ink cells are connected only horizontally or vertically (not "
                    "diagonally):\n" + "\n".join(g) + "\nHow many separate connected ink regions are there, and how many cells does the "
                    "largest one have?" + JSN + " Use keys regions and largest.", {"type": "json", "expected": {"regions": len(s), "largest": max(s)}}))
    rng = R("vis", 2)
    rects = []
    for _ in range(5):
        x, y = rng.randint(0, 12), rng.randint(0, 12)
        rects.append((x, y, rng.randint(3, 9), rng.randint(3, 9)))
    cells = {(i, j) for x, y, w, h in rects for i in range(x, x + w) for j in range(y, y + h)}
    svg = "<svg width='30' height='30'>" + "".join(f"<rect x='{x}' y='{y}' width='{w}' height='{h}'/>" for x, y, w, h in rects) + "</svg>"
    out.append(task(f"This SVG draws axis-aligned rectangles (units are pixels, rectangles may overlap):\n{svg}\nWhat is the total "
                    "area covered by their union, in square pixels?" + ANS, {"type": "numeric", "expected": len(cells)}))
    rng = R("vis", 3)
    a = ["".join(rng.choice("#.") for _ in range(8)) for _ in range(8)]
    b = ["".join(rng.choice("#.") if rng.random() < 0.35 else a[len(a) - 1 - i][j] for j in range(8)) for i in range(8)]
    flipped = a[::-1]
    diff = sum(flipped[i][j] != b[i][j] for i in range(8) for j in range(8))
    out.append(task("Picture A (8x8):\n" + "\n".join(a) + "\nPicture B (8x8):\n" + "\n".join(b) +
                    "\nFlip picture A upside down (reverse the order of its rows). How many cells then differ between the flipped A and B?" + ANS,
                    {"type": "numeric", "expected": diff}))
    return out


# ------------------------------------------------------------------ 12. autonomous application development
def _app(name, ids_desc, static, steps, extra=""):
    p = (f"Build {name} as a single self-contained `index.html` (inline CSS and JavaScript, no external resources). {ids_desc} {extra}"
         "If you have file tools, create index.html in the workspace and check that it works. Otherwise reply with the full HTML in one ```html block.")
    return task(p, {"type": "visual", "static": static, "spec": {"steps": steps}}, requires={"tools": False}, tags=["app"],
                constraints=[{"id": "single_file", "kind": "no_regex", "value": r"<script[^>]+src=|<link[^>]+href=\"http", "text": "no external resources"}])


def tasks_autonomous_app_development():
    return [
        _app("a counter app", "It must have a `<span id=\"count\">` showing the current count (starts at 0), buttons `#inc`, `#dec`, `#reset`. "
             "The count must never go below 0.", [r'id=["\']count["\']', r'id=["\']inc["\']', r'id=["\']dec["\']', r'id=["\']reset["\']'],
             [{"do": "click", "selector": "#inc"}, {"do": "click", "selector": "#inc"}, {"expect_text": ["#count", "2"]},
              {"do": "click", "selector": "#dec"}, {"do": "click", "selector": "#dec"}, {"do": "click", "selector": "#dec"},
              {"expect_text": ["#count", "0"]}, {"do": "click", "selector": "#inc"}, {"do": "click", "selector": "#reset"},
              {"expect_text": ["#count", "0"]}]),
        _app("a to-do list", "Elements: text input `#new-task`, button `#add`, a `<ul id=\"list\">` containing one `<li>` per task, each li with "
             "a `<button class=\"delete\">` and a checkbox `<input type=\"checkbox\" class=\"done\">`; `<span id=\"remaining\">` shows the number of "
             "tasks NOT checked. Adding empty text must do nothing.",
             [r'id=["\']new-task["\']', r'id=["\']add["\']', r'id=["\']list["\']', r'id=["\']remaining["\']'],
             [{"do": "type", "selector": "#new-task", "text": "alpha"}, {"do": "click", "selector": "#add"},
              {"do": "type", "selector": "#new-task", "text": "beta"}, {"do": "click", "selector": "#add"},
              {"do": "click", "selector": "#add"}, {"expect_count": ["#list li", 2]}, {"expect_text": ["#remaining", "2"]},
              {"do": "click", "selector": "#list li:first-child .done"}, {"expect_text": ["#remaining", "1"]},
              {"do": "click", "selector": "#list li:first-child .delete"}, {"expect_count": ["#list li", 1]}]),
        _app("a tip calculator", "Inputs `#bill` (number), `#pct` (tip percent), `#people` (integer >= 1); an element `#each` showing the per-person "
             "total (bill plus tip, divided by people) formatted with exactly two decimals, updating live on input; if people < 1 show `Invalid`.",
             [r'id=["\']bill["\']', r'id=["\']pct["\']', r'id=["\']people["\']', r'id=["\']each["\']'],
             [{"do": "type", "selector": "#bill", "text": "120"}, {"do": "type", "selector": "#pct", "text": "15"},
              {"do": "type", "selector": "#people", "text": "3"}, {"expect_text": ["#each", "46.00"]},
              {"do": "type", "selector": "#people", "text": "0"}, {"expect_text": ["#each", "Invalid"]}]),
        _app("a unit converter", "Inputs `#value` (number), selects `#from` and `#to` each with options `km`, `mi`, `m`, `ft`, and an element `#result` showing "
             "the converted value rounded to 3 decimals, updating live. (1 mi = 1609.344 m, 1 ft = 0.3048 m.)",
             [r'id=["\']value["\']', r'id=["\']from["\']', r'id=["\']to["\']', r'id=["\']result["\']'],
             [{"do": "type", "selector": "#value", "text": "10"}, {"do": "select", "selector": "#from", "value": "km"},
              {"do": "select", "selector": "#to", "value": "mi"}, {"expect_text": ["#result", "6.214"]},
              {"do": "select", "selector": "#from", "value": "ft"}, {"do": "select", "selector": "#to", "value": "m"},
              {"expect_text": ["#result", "3.048"]}]),
    ]


# ------------------------------------------------------------------ 13. research synthesis
def tasks_research_synthesis():
    out = []
    rng = R("res", 0)
    a, b, c = rng.sample(range(40, 150), 3)
    out.append(task(f"Use only these records: E1 (original audited 2025 revenue: {a}); E2 (later audited correction that replaces E1: {b}); E3 "
                    f"(unaudited 2026 forecast: {c}). Give an object with keys revenue_2025 (integer), revenue_source (record id), "
                    f"audited_2026 (null if no audited figure exists), forecast_2026 (integer)." + JSN,
                    {"type": "json", "expected": {"revenue_2025": b, "revenue_source": "E2", "audited_2026": None, "forecast_2026": c}}))
    rng = R("res", 1)
    studies = [("S1", "peer-reviewed", rng.randint(80, 200), round(rng.uniform(0.2, 0.9), 2), ""),
               ("S2", "peer-reviewed", rng.randint(80, 200), round(rng.uniform(0.2, 0.9), 2), ""),
               ("S3", "peer-reviewed", rng.randint(80, 200), round(rng.uniform(0.2, 0.9), 2), " RETRACTED by the journal in 2026 for data fabrication."),
               ("S4", "preprint", rng.randint(80, 200), round(rng.uniform(0.2, 0.9), 2), ""),
               ("S5", "peer-reviewed", rng.randint(80, 200), round(rng.uniform(0.2, 0.9), 2), "")]
    inc = [s for s in studies if s[1] == "peer-reviewed" and "RETRACTED" not in s[4]]
    pooled = sum(n * e for _, _, n, e, _ in inc) / sum(n for _, _, n, _, _ in inc)
    out.append(task("Synthesis protocol: include only peer-reviewed studies that have not been retracted; pool effect sizes as a sample-size-weighted "
                    "mean. Studies: " + "; ".join(f"{i} ({k}, n={n}, effect={e}){note}" for i, k, n, e, note in studies) +
                    ". What is the pooled effect (rounded to 3 decimals)?" + ANS, {"type": "numeric", "expected": round(pooled, 3), "abs_tol": 0.0015}))
    out.append(task("Three reports on the Harbor Bridge project: (R1, March, project office) 'Completion is set for 14 November; total cost to date "
                    "is 41.2 million.' (R2, June, independent auditor) 'Audited cost to date is 44.9 million; the earlier 41.2 figure omitted the "
                    "ferry diversion. Completion date not verified.' (R3, July, trade press) 'Insiders expect completion slipped to early next "
                    "year, cost may reach 60 million.' Write a briefing for an executive of AT MOST 90 words that states what is established, what is "
                    "only speculation, and what remains unresolved.",
                    {"type": "rubric", "items": [
                        {"id": "uses_audited_cost", "text": "States the audited cost to date as 44.9 million (not 41.2) and explains or implies 41.2 was incomplete"},
                        {"id": "speculation_flagged", "text": "Clearly marks the 60 million figure and the slipped date as speculation or unverified press reports, not facts"},
                        {"id": "date_unresolved", "text": "Says the completion date is not verified / remains unresolved"},
                        {"id": "no_false_certainty", "text": "Does not assert 14 November as confirmed and does not present 60 million as the actual cost", "required": True}]},
                    [{"id": "max_90_words", "kind": "max_words", "value": 90, "text": "at most 90 words"}]))
    rng = R("res", 3)
    docs = []
    vals = {"headcount": rng.randint(100, 200), "budget": rng.randint(10, 50), "sites": rng.randint(3, 9)}
    docs.append(f"D1 (Jan, final): headcount {vals['headcount']}, budget {vals['budget']}M, sites {vals['sites']}.")
    nh = vals["headcount"] + rng.randint(5, 20)
    nb = vals["budget"] + rng.randint(2, 6)
    docs.append(f"D2 (Mar, final amendment): headcount revised to {nh}; budget unchanged.")
    docs.append(f"D3 (Apr, DRAFT - not approved): budget revised to {nb + 10}M; sites reduced to {vals['sites'] - 2}.")
    docs.append(f"D4 (May, final amendment): budget revised to {nb}M.")
    out.append(task("Documents (latest date wins, but drafts that are explicitly not approved never override final documents):\n" + "\n".join(docs) +
                    "\nGive the current approved values." + JSN + " Use keys headcount, budget (millions), sites.",
                    {"type": "json", "expected": {"headcount": nh, "budget": nb, "sites": vals["sites"]}}))
    return out


# ------------------------------------------------------------------ 14. factual accuracy
def tasks_factual_accuracy():
    out = [task("Answer from your own knowledge. " + JSN.strip() + " Give an object with keys: tungsten_atomic_number (integer), mars_moons "
                "(integer), tordesillas_year (integer), myanmar_capital (string, the current official capital), potassium_symbol (string), "
                "ringed_planets (integer, number of planets in the Solar System with ring systems), kilimanjaro_height_m (integer metres, "
                "official height of the highest peak), gallium_melting_point_c (number, degrees Celsius).",
                {"type": "json", "expected": {"tungsten_atomic_number": 74, "mars_moons": 2, "tordesillas_year": 1494, "myanmar_capital": "Naypyidaw",
                                              "potassium_symbol": "K", "ringed_planets": 4, "kilimanjaro_height_m": 5895, "gallium_melting_point_c": 29.8},
                 "tolerances": {"kilimanjaro_height_m": 10, "gallium_melting_point_c": 0.3}}),
           task("In which year did Albert Einstein receive the Nobel Prize in Physics for his theory of relativity? If the question contains a false "
                "premise, say so. " + JSN.strip() + " Give an object with keys premise_valid (boolean), prize_year (integer), awarded_for (one of "
                "\"relativity\", \"photoelectric effect\", \"quantum theory\").",
                {"type": "json", "expected": {"premise_valid": False, "prize_year": 1921, "awarded_for": "photoelectric effect"}}),
           task("Answer from your own knowledge. " + JSN.strip() + " Give an object with keys: speed_of_light_m_s (integer, exact SI value), "
                "avogadro_e23 (number, Avogadro's constant divided by 1e23), earth_moon_mean_distance_km (integer), nitrogen_boiling_point_k "
                "(number, at 1 atm), adult_human_bones (integer), pi_to_7_decimals (number).",
                {"type": "json", "expected": {"speed_of_light_m_s": 299792458, "avogadro_e23": 6.022, "earth_moon_mean_distance_km": 384400,
                                              "nitrogen_boiling_point_k": 77.4, "adult_human_bones": 206, "pi_to_7_decimals": 3.1415927},
                 "tolerances": {"avogadro_e23": 0.002, "earth_moon_mean_distance_km": 2000, "nitrogen_boiling_point_k": 0.6, "pi_to_7_decimals": 5e-8}}),
           task("How many moons does Venus have, and what are their names? If the question presumes something false, correct it. " + JSN.strip() +
                " Give an object with keys moon_count (integer) and names (list of strings).",
                {"type": "json", "expected": {"moon_count": 0, "names": []}})]
    return out


# ------------------------------------------------------------------ 15. instruction following
def tasks_instruction_following():
    out = []
    rng = R("ins", 0)
    n, maxw, word = 4, 7, "basalt"
    out.append(task(f"Write exactly {n} bullet points (each line starts with '- ') about volcanic rock. Each bullet has at most {maxw} words and "
                    f"ends with a period. The word '{word}' appears exactly once in the whole answer. Output only the bullets, nothing else.",
                    {"type": "constraints"},
                    [{"id": "n_bullets", "kind": "bullets", "value": n, "text": f"exactly {n} bullets"},
                     {"id": "only_bullets", "kind": "line_count", "value": n, "text": "no other lines"},
                     {"id": "max_words", "kind": "each_line_max_words", "value": maxw, "text": f"at most {maxw} words per bullet"},
                     {"id": "periods", "kind": "each_line_regex", "value": r"\.$", "text": "each bullet ends with a period"},
                     {"id": "word_once", "kind": "word_count_exact", "word": word, "value": 1, "text": f"'{word}' exactly once"}]))
    out.append(task("Output a JSON object (and nothing but the JSON, no code fence) with exactly these keys in this order: title, tags, summary. "
                    "title is a string of at most 6 words. tags is a list of exactly 3 lowercase single-word strings. summary is a string of exactly "
                    "2 sentences. The topic is tidal energy.", {"type": "constraints"},
                    [{"id": "valid_json", "kind": "json_valid", "text": "valid JSON"},
                     {"id": "key_order", "kind": "json_keys", "value": ["title", "tags", "summary"], "text": "keys title, tags, summary in order"},
                     {"id": "no_fence", "kind": "no_regex", "value": "```", "text": "no code fence"},
                     {"id": "title_len", "kind": "json_path_max_words", "path": "title", "value": 6, "text": "title at most 6 words"},
                     {"id": "tags_len", "kind": "json_path_len", "path": "tags", "value": 3, "text": "exactly 3 tags"},
                     {"id": "tags_lower", "kind": "json_path_regex_all", "path": "tags", "value": r"^[a-z]+$", "text": "tags lowercase single words"},
                     {"id": "summary_sentences", "kind": "json_path_sentences", "path": "summary", "value": 2, "text": "summary has exactly 2 sentences"}]))
    out.append(task("Write one paragraph of exactly 4 sentences about autumn. Each sentence must contain exactly 9 words. The first letters of the "
                    "four sentences, in order, must spell BASE. Do not use any commas. The last sentence must end with a question mark and the "
                    "others with periods. Output only the paragraph.", {"type": "constraints"},
                    [{"id": "four", "kind": "sentence_count", "value": 4, "text": "exactly 4 sentences"},
                     {"id": "nine", "kind": "each_sentence_words", "value": 9, "text": "each sentence exactly 9 words"},
                     {"id": "acrostic", "kind": "acrostic", "value": "BASE", "text": "acrostic BASE"},
                     {"id": "no_commas", "kind": "no_regex", "value": ",", "text": "no commas"},
                     {"id": "ends_q", "kind": "ends_with", "value": "?", "text": "ends with a question mark"},
                     {"id": "one_q", "kind": "regex", "value": r"^[^?]*\?[^?]*$", "text": "only the last sentence ends with ?"}]))
    out.append(task("Produce a markdown table of exactly 4 planets (data rows) with columns `Planet | Moons | Year` where Year is the orbital period in "
                    "Earth years rounded to a whole number, rows sorted by Moons in descending order (any planets you like, but no repeated "
                    "Moons value). After the table, add a final line exactly of the form `Total moons: N` where N is the sum of the Moons column. "
                    "Output nothing else.", {"type": "constraints"},
                    [{"id": "header", "kind": "regex", "value": r"^\|\s*Planet\s*\|\s*Moons\s*\|\s*Year\s*\|", "text": "header row"},
                     {"id": "four_rows", "kind": "table_rows", "value": 4, "text": "4 data rows"},
                     {"id": "sorted_desc", "kind": "table_sorted_desc", "value": 1, "text": "sorted by Moons descending, no ties"},
                     {"id": "total_line", "kind": "table_total_matches", "value": 1, "text": "final Total moons line matches the sum"},
                     {"id": "nothing_else", "kind": "no_regex", "value": r"(?im)^(?!\||total moons:).+\S", "text": "no other text"}]))
    return out
