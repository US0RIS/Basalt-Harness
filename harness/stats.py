"""Small, dependency-free statistics for evaluation reports.

Wilson intervals for proportions, percentile-bootstrap intervals for means and
differences (seeded, so reports are reproducible), exact McNemar for paired
binary outcomes. Nothing here collapses results into a single score.
"""
from __future__ import annotations

import math
import random
from typing import Callable, Sequence


def wilson(k: int, n: int, z: float = 1.96) -> tuple[float, float]:
    """Wilson score interval for a binomial proportion."""
    if n <= 0:
        return (0.0, 0.0)
    p = k / n
    den = 1 + z * z / n
    c = (p + z * z / (2 * n)) / den
    h = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / den
    return (max(0.0, c - h), min(1.0, c + h))


def mcnemar_exact(b: int, c: int) -> float:
    """Two-sided exact McNemar p-value from discordant counts b and c (binomial sign test, p=0.5)."""
    n = b + c
    if n == 0:
        return 1.0
    k = min(b, c)
    p = sum(math.comb(n, i) for i in range(k + 1)) / 2 ** n
    return min(1.0, 2 * p)


def mean(xs: Sequence[float]) -> float | None:
    xs = [x for x in xs if x is not None]
    return sum(xs) / len(xs) if xs else None


def quantile(xs: Sequence[float], q: float) -> float:
    """Linear-interpolation quantile (numpy's default convention)."""
    s = sorted(xs)
    if not s:
        raise ValueError("empty sample")
    pos = (len(s) - 1) * q
    lo, hi = math.floor(pos), math.ceil(pos)
    return s[lo] + (s[hi] - s[lo]) * (pos - lo)


def bootstrap_ci(xs: Sequence[float], stat: Callable[[Sequence[float]], float] = lambda v: sum(v) / len(v),
                 *, n_boot: int = 2000, alpha: float = 0.05, seed: int = 12345) -> tuple[float, float] | None:
    """Percentile bootstrap CI of `stat` over the resampled observations."""
    xs = [x for x in xs if x is not None]
    if not xs:
        return None
    if len(xs) == 1:
        return (xs[0], xs[0])
    rng = random.Random(seed)
    n = len(xs)
    vals = [stat([xs[rng.randrange(n)] for _ in range(n)]) for _ in range(n_boot)]
    return (quantile(vals, alpha / 2), quantile(vals, 1 - alpha / 2))


def paired_bootstrap_diff(a: Sequence[float], b: Sequence[float], *, n_boot: int = 2000, alpha: float = 0.05,
                          seed: int = 12345) -> dict | None:
    """Bootstrap CI of mean(b - a) for paired observations (resamples pairs; pass per-task values to cluster)."""
    if len(a) != len(b):
        raise ValueError("paired samples must have equal length")
    d = [y - x for x, y in zip(a, b) if x is not None and y is not None]
    if not d:
        return None
    return {"n": len(d), "mean_diff": sum(d) / len(d), "ci": bootstrap_ci(d, n_boot=n_boot, alpha=alpha, seed=seed)}


def unpaired_bootstrap_diff(a: Sequence[float], b: Sequence[float], *, n_boot: int = 2000, alpha: float = 0.05,
                            seed: int = 12345) -> dict | None:
    """Bootstrap CI of mean(b) - mean(a) for independent samples."""
    a = [x for x in a if x is not None]
    b = [x for x in b if x is not None]
    if not a or not b:
        return None
    rng = random.Random(seed)
    vals = []
    for _ in range(n_boot):
        ra = [a[rng.randrange(len(a))] for _ in a]
        rb = [b[rng.randrange(len(b))] for _ in b]
        vals.append(sum(rb) / len(rb) - sum(ra) / len(ra))
    return {"n_a": len(a), "n_b": len(b), "mean_diff": sum(b) / len(b) - sum(a) / len(a),
            "ci": (quantile(vals, alpha / 2), quantile(vals, 1 - alpha / 2))}


def paired_binary(a: Sequence[bool], b: Sequence[bool]) -> dict:
    """Paired comparison of two conditions on the same items: counts and exact McNemar p-value.
    `better` = b right while a wrong; `worse` = a right while b wrong."""
    if len(a) != len(b):
        raise ValueError("paired samples must have equal length")
    better = sum(1 for x, y in zip(a, b) if y and not x)
    worse = sum(1 for x, y in zip(a, b) if x and not y)
    return {"pairs": len(a), "better": better, "worse": worse,
            "both_right": sum(1 for x, y in zip(a, b) if x and y),
            "both_wrong": sum(1 for x, y in zip(a, b) if not x and not y), "p": mcnemar_exact(worse, better)}
