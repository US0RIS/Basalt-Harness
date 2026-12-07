"""Per-trial resource telemetry: GPU (nvidia-smi via harness.hardware.sample), system RAM and this process' RSS.

Peaks are SAMPLED lower bounds over the trial window (plus one sample at start and end), GPU time is an estimate (integral
of sampled utilisation), and anything the host cannot measure is reported as None, never guessed."""
from __future__ import annotations

import os
import threading
import time
from typing import Callable


def _default_sampler() -> dict:
    from ..hardware import sample
    return sample()


def _proc_rss_mb() -> float | None:
    try:
        import psutil
        p = psutil.Process(os.getpid())
        total = p.memory_info().rss
        for c in p.children(recursive=True):
            try:
                total += c.memory_info().rss
            except Exception:
                pass
        return total / 2**20
    except Exception:
        return None


class TrialMonitor:
    def __init__(self, interval: float = 2.0, sampler: Callable[[], dict] | None = None,
                 proc_sampler: Callable[[], float | None] | None = None):
        self.interval = max(0.05, float(interval))
        self.sampler = sampler or _default_sampler
        self.proc_sampler = proc_sampler or _proc_rss_mb
        self.samples: list[dict] = []
        self.rss: list[float] = []
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.error: str | None = None

    def _take(self):
        t = time.monotonic()
        try:
            s = self.sampler()
            s["_t"] = t
            self.samples.append(s)
        except Exception as e:
            self.error = f"{type(e).__name__}: {e}"
        r = self.proc_sampler()
        if r is not None:
            self.rss.append(r)

    def __enter__(self):
        self.t0 = time.monotonic()
        self._take()

        def loop():
            while not self._stop.wait(self.interval):
                self._take()
        self._thread = threading.Thread(target=loop, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *a):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=10)
        self._take()
        self.t1 = time.monotonic()

    def summary(self) -> dict:
        vram, util, ram, gpu_s = [], [], [], 0.0
        prev = None
        for s in self.samples:
            gs = [g for g in s.get("gpus", []) if isinstance(g, dict)]
            if gs:
                v = [g["vram_used_mb"] for g in gs if isinstance(g.get("vram_used_mb"), (int, float))]
                u = [g["util_pct"] for g in gs if isinstance(g.get("util_pct"), (int, float))]
                if v:
                    vram.append(sum(v))
                if u:
                    util.append(max(u))
                    if prev is not None:
                        gpu_s += (s["_t"] - prev[0]) * (prev[1] + max(u)) / 200.0   # trapezoid, pct -> fraction
                    prev = (s["_t"], max(u))
            if isinstance(s.get("ram_used_gb"), (int, float)):
                ram.append(s["ram_used_gb"])
        return {"samples": len(self.samples), "peak_vram_mb": max(vram) if vram else None,
                "peak_gpu_util_pct": max(util) if util else None,
                "gpu_time_s_est": round(gpu_s, 3) if util and len(util) > 1 else None,
                "peak_system_ram_gb": max(ram) if ram else None,
                "peak_process_rss_mb": round(max(self.rss), 1) if self.rss else None,
                "telemetry_error": self.error,
                "telemetry_note": "sampled lower-bound peaks; GPU time estimated from sampled utilisation; whole-system scope"}
