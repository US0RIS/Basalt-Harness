"""Event distribution for the dashboard/SSE (SPEC 13: batching, backpressure, reconnection, state sync).

Two classes of event:
  * STATE events  - rows of the store `events` table. They carry the store's monotonically increasing id, are replayed from
                    the store on reconnect (Last-Event-ID) and are NEVER dropped or coalesced.
  * DELTA events  - high-frequency, ephemeral token/thinking text. They have no id. They are batched server-side (one
                    flush per `flush_ms` regardless of token rate) and, under backpressure, coalesced then dropped
                    (counted in `dropped`). Their durable counterpart is the persisted `output_batch`/`final` state events.

Each client has a bounded queue. If the queue cannot absorb a state event the client is "slow": it is told the cursor it can
resume from (`slow_client` with `resume_from`) and disconnected; reconnecting with that id replays everything it missed.
"""
from __future__ import annotations

import collections
import threading
import time

DEFAULTS = {"flush_ms": 50, "max_queue": 2000, "max_delta_chars": 16384, "heartbeat_s": 15.0, "write_timeout_s": 10.0, "replay_page": 500}


def settings(cfg) -> dict:
    d = dict(DEFAULTS)
    d.update((getattr(cfg, "durability", None) or {}).get("streaming") or {})
    return d


class Subscriber:
    def __init__(self, task: str | None, max_queue: int, max_delta_chars: int = 16384):
        self.task = task
        self.max = max(2, int(max_queue))
        self.max_delta_chars = max(1, int(max_delta_chars))
        self.q: collections.deque = collections.deque()
        self.cond = threading.Condition()
        self.closed = False
        self.slow = False
        self.dropped_deltas = 0
        self.coalesced = 0
        self.last_state_id = 0

    # -- producers
    def push_state(self, rec: dict) -> None:
        with self.cond:
            if self.closed or self.slow:
                return
            if len(self.q) >= self.max:
                # Make room by discarding droppable deltas first; a state event is never discarded.
                for i in range(len(self.q) - 1, -1, -1):
                    if self.q[i][0] == "delta":
                        del self.q[i]
                        self.dropped_deltas += 1
                        if len(self.q) < self.max:
                            break
                if len(self.q) >= self.max:
                    self.slow = True
                    self.cond.notify_all()
                    return
            self.q.append(("state", rec))
            self.cond.notify()

    def push_delta(self, rec: dict) -> None:
        with self.cond:
            if self.closed or self.slow:
                return
            # A bounded item count alone is insufficient: an indefinitely coalesced
            # token stream otherwise grows one queued string without limit.
            rec = dict(rec)
            if len(rec["text"]) > self.max_delta_chars:
                rec["text"] = rec["text"][:self.max_delta_chars]
                self.dropped_deltas += 1
            if self.q and self.q[-1][0] == "delta" and self.q[-1][1]["task"] == rec["task"] and self.q[-1][1]["kind"] == rec["kind"]:
                last = self.q[-1][1]
                if len(last["text"]) + len(rec["text"]) <= self.max_delta_chars:
                    last["text"] += rec["text"]
                    last["chunks"] += rec["chunks"]
                    last["dropped"] = last.get("dropped", 0) + rec.get("dropped", 0)
                    self.coalesced += 1
                    return
            if len(self.q) >= self.max:
                self.dropped_deltas += 1       # deltas never displace queued state; the newest delta is the one lost
                return
            self.q.append(("delta", dict(rec)))
            self.cond.notify()

    # -- consumer
    def get(self, timeout: float):
        with self.cond:
            if not self.q and not self.slow and not self.closed:
                self.cond.wait(timeout)
            if self.slow and not self.q:
                return ("slow", None)
            if self.q:
                item = self.q.popleft()
                if item[0] == "delta" and self.dropped_deltas:
                    item[1]["dropped"] = item[1].get("dropped", 0) + self.dropped_deltas
                    self.dropped_deltas = 0
                return item
            return ("closed", None) if self.closed else None

    def close(self) -> None:
        with self.cond:
            self.closed = True
            self.cond.notify_all()


class EventHub:
    def __init__(self, store, cfg=None):
        self.store = store
        self.s = settings(cfg)
        self.subs: list[Subscriber] = []
        self.lock = threading.Lock()
        self.pending: dict[tuple, dict] = {}
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.stats = {"deltas_in": 0, "batches_out": 0}
        store.listeners.append(self._on_state)

    # -- wiring
    def close(self) -> None:
        self._stop.set()
        try:
            self.store.listeners.remove(self._on_state)
        except ValueError:
            pass
        for s in list(self.subs):
            s.close()

    def subscribe(self, task: str | None = None, max_queue: int | None = None) -> Subscriber:
        sub = Subscriber(task, max_queue or self.s["max_queue"], self.s["max_delta_chars"])
        with self.lock:
            self.subs.append(sub)
        return sub

    def unsubscribe(self, sub: Subscriber) -> None:
        with self.lock:
            if sub in self.subs:
                self.subs.remove(sub)
        sub.close()

    # -- state events (from the store listener)
    def _on_state(self, rec: dict) -> None:
        self._flush_task(rec.get("task"))        # keep deltas ordered before the state event that follows them
        with self.lock:
            subs = list(self.subs)
        for s in subs:
            if s.task is None or s.task == rec.get("task"):
                s.push_state(rec)

    # -- delta events (token stream)
    def delta(self, task: str | None, kind: str, text: str) -> None:
        if not text:
            return
        self.stats["deltas_in"] += 1
        with self.lock:
            p = self.pending.setdefault((task, kind), {"task": task, "kind": kind, "text": "", "chunks": 0})
            limit = max(1, int(self.s["max_delta_chars"]))
            room = max(0, limit - len(p["text"]))
            p["text"] += text[:room]
            if len(text) > room:
                p["dropped"] = p.get("dropped", 0) + 1
            p["chunks"] += 1
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(target=self._flusher, daemon=True, name="stream-flush")
                self._thread.start()

    def _flusher(self) -> None:
        interval = max(0.005, self.s["flush_ms"] / 1000.0)
        while not self._stop.wait(interval):
            self.flush()

    def flush(self) -> None:
        self._flush_task(None, all_tasks=True)

    def _flush_task(self, task, all_tasks: bool = False) -> None:
        with self.lock:
            keys = [k for k in self.pending if all_tasks or k[0] == task]
            batches = [self.pending.pop(k) for k in keys]
            subs = list(self.subs)
        for b in batches:
            self.stats["batches_out"] += 1
            for s in subs:
                if s.task is None or s.task == b["task"]:
                    s.push_delta(b)


# ------------------------------------------------------------------------------ SSE framing
def sse_state(rec: dict, dumps) -> bytes:
    return f"id: {rec['id']}\nevent: {rec['kind']}\ndata: {dumps(rec)}\n\n".encode()


def sse_delta(d: dict, dumps) -> bytes:
    body = {k: d[k] for k in ("task", "kind", "text", "chunks") if k in d}
    if d.get("dropped"):
        body["dropped"] = d["dropped"]
    return f"event: delta\ndata: {dumps(body)}\n\n".encode()


def last_event_id(headers, query: dict) -> int:
    """Last-Event-ID header wins (browsers set it on automatic reconnect); ?after= is the explicit/manual form."""
    raw = None
    try:
        raw = headers.get("Last-Event-ID")
    except Exception:
        pass
    if raw in (None, ""):
        raw = (query.get("after") or ["0"])[0]
    try:
        return max(0, int(raw))
    except (TypeError, ValueError):
        return 0
