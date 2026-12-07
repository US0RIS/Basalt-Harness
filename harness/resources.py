"""Measured-resource sensing for admission and context sizing.

Facts only: a snapshot comes from Adapter.resource_snapshot() (may be missing/None, individual keys may be None).
Nothing here guesses capacity; when sensors are absent callers fall back to the configured conservative concurrency.
Snapshot keys: kv_total_tokens, kv_free_tokens, slots_total, slots_busy, max_context, vram_used_mb, vram_total_mb, source, ts.
"""
from __future__ import annotations

import re
import threading
import time

SIGNALS = ("ok", "throttle", "compact", "refuse")
_RANK = {s: i for i, s in enumerate(SIGNALS)}

DEFAULT_PRESSURE = {
    # fraction of the KV pool that is free: advice only (the engine parks idle conversations itself, so refusing on a
    # low free fraction would deadlock; refuse is therefore off unless configured)
    "kv_free_frac": {"throttle": 0.25, "compact": 0.10, "refuse": 0.0},
    # absolute free MiB; only evaluated when a threshold is configured (0/absent = off)
    "ram_free_mb": {"throttle": 0, "compact": 0, "refuse": 0},
    "vram_free_mb": {"throttle": 0, "compact": 0, "refuse": 0},
}


def _num(v):
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def merge_pressure(cfg: dict | None) -> dict:
    out = {k: dict(v) for k, v in DEFAULT_PRESSURE.items()}
    for k, v in (cfg or {}).items():
        if k in out and isinstance(v, dict):
            out[k].update({a: b for a, b in v.items() if a in out[k]})
    return out


def assess_pressure(snap: dict | None, thresholds: dict, ram_free_mb: float | None = None) -> tuple[str, list[str]]:
    """Return (signal, reasons). Signals: ok < throttle (concurrency 1) < compact (caller shrinks context) < refuse."""
    worst, reasons = "ok", []

    def hit(level: str, why: str):
        nonlocal worst
        reasons.append(f"{level}: {why}")
        if _RANK[level] > _RANK[worst]:
            worst = level

    def below(value, table, fmt):
        for level in ("refuse", "compact", "throttle"):   # strongest first
            t = _num(table.get(level))
            if t and value < t:
                hit(level, fmt.format(v=value, t=t))
                return

    snap = snap or {}
    total, free = _num(snap.get("kv_total_tokens")), _num(snap.get("kv_free_tokens"))
    if total and free is not None:
        below(free / total, thresholds["kv_free_frac"], "kv free fraction {v:.3f} < {t}")
    vt, vu = _num(snap.get("vram_total_mb")), _num(snap.get("vram_used_mb"))
    if vt is not None and vu is not None:
        below(vt - vu, thresholds["vram_free_mb"], "vram free {v:.0f} MiB < {t}")
    if ram_free_mb is not None:
        below(ram_free_mb, thresholds["ram_free_mb"], "ram free {v:.0f} MiB < {t}")
    return worst, reasons


_CTX_RE = re.compile(r"context\s*\((\d{3,9})\)")


def learn_context_limit(message: str) -> int | None:
    """The engine states its real window in the 400 text: '...exceeds the context (8192)...'."""
    m = _CTX_RE.search(message or "")
    return int(m.group(1)) if m else None


class ResourceMonitor:
    """Cached view of the engine's resources. TTL is short; release of a request invalidates it."""

    def __init__(self, provider=None, ttl_s: float = 2.0, clock=time.monotonic):
        self.provider, self.ttl, self.clock = provider, float(ttl_s), clock
        self._snap, self._at, self._lock = None, -1e18, threading.Lock()
        self.learned_max_context: int | None = None
        self.errors = 0

    def bind(self, adapter) -> None:
        fn = getattr(adapter, "resource_snapshot", None)
        self.provider = fn if callable(fn) else None
        self.invalidate()

    def invalidate(self) -> None:
        with self._lock:
            self._at = -1e18

    def snapshot(self, force: bool = False) -> dict | None:
        if self.provider is None:
            return None
        with self._lock:
            if not force and self.clock() - self._at < self.ttl:
                return self._snap
        try:
            snap = self.provider()
        except Exception:  # a sensor failure must never break inference
            snap, self.errors = None, self.errors + 1
        with self._lock:
            self._snap, self._at = (dict(snap) if isinstance(snap, dict) else None), self.clock()
            return self._snap

    def age(self) -> float | None:
        return None if self._snap is None else round(self.clock() - self._at, 3)

    def max_context(self, snap: dict | None = None) -> int | None:
        snap = snap if snap is not None else self._snap
        vals = [int(v) for v in (_num((snap or {}).get("max_context")), self.learned_max_context) if v]
        return min(vals) if vals else None

    def effective_context(self, configured: int) -> int:
        """min(harness num_ctx, engine max_context): the window we may actually fill."""
        eng = self.max_context(self.snapshot())
        return min(int(configured), eng) if eng else int(configured)

    def window_known(self) -> bool:
        return self.max_context(self.snapshot()) is not None
