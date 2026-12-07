"""Proactive, loss-aware context compaction and backend-error recovery.

Order of preference (cheapest and most faithful first), applied only when the predicted prompt would exceed the
effective window (not the configured 512K):
  level 1  deterministic dedup + archive-and-reference of large tool outputs/evidence (exact originals kept)
  level 2  selective retrieval: keep only evidence relevant to the task (ledger unresolved/failures + request),
           replace the rest by one-line stubs that carry an exact-recovery handle
  level 4  last resort: newest large outputs also become head/tail stubs (exact originals stay recoverable)
  level 3  hierarchical summary of the oldest contiguous groups (model summary when available, else a
           deterministic digest); the full original is archived with sha + handle
The TaskLedger (state.py) is never compacted; it is re-injected verbatim every turn.

Every compressed span keeps provenance (item/message ids, sha256, chars, level) in ledger.spans and an exact-recovery
handle usable with the existing tools: artifact_read(id=handle) (sha-verified) or history_get(id=mNN).
Stubs are sticky: an item stubbed once is rendered identically on later turns (byte-stable prefix).
"""
from __future__ import annotations

import dataclasses
import hashlib
import json
import re
import time

from .adapters import BackendError
from .context import ContextManager, Item
from .resources import learn_context_limit

PROTECTED_KINDS = {"system", "contract", "ledger", "request", "state", "facts"}
ARCHIVABLE_KINDS = {"loop", "evidence", "history", "note", "memory", "summary"}
RELEVANCE_KINDS = {"history", "evidence", "memory", "note"}
STUB_RE = re.compile(r"\[\[omitted [^\]]*\]\]")
_MSG_ID = re.compile(r"^m\d+$")


def sha256_text(s: str) -> str:
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


def _content(it: Item) -> str:
    c = it.message.get("content")
    return c if isinstance(c, str) else ""


def _with_content(it: Item, text: str, **kw) -> Item:
    msg = dict(it.message)
    msg["content"] = text
    return dataclasses.replace(it, message=msg, **kw)


def _groups(items: list[Item]) -> list[list[Item]]:
    """Assistant tool-call message + its tool replies are atomic (same rule as ContextManager.assemble)."""
    groups, i = [], 0
    while i < len(items):
        g = [items[i]]
        i += 1
        if g[0].message.get("tool_calls"):
            while i < len(items) and items[i].message.get("role") == "tool":
                g.append(items[i])
                i += 1
        groups.append(g)
    return groups


def recover_span(store, handle: str, task_id: str | None = None, session_id: str | None = None) -> tuple[str, str, bool]:
    """Exact original for a handle: (text, sha256, verified). Handles are artifact ids or message ids (m123).
    For artifacts the stored sha is checked against the bytes; for messages the sha is computed on the stored text."""
    if _MSG_ID.match(handle):
        row = store.message(int(handle[1:]))
        if task_id is not None and session_id is None:
            owner = store.task(task_id)
            if owner is None:
                raise KeyError(f"no task {task_id}")
            session_id = owner["session_id"]
        if row is None or (session_id and row["session_id"] != session_id):
            raise KeyError(f"no message {handle}")
        return row["content"], sha256_text(row["content"]), True
    row = store.artifact(handle)
    if row is None or (task_id is not None and row["task_id"] != task_id):
        raise KeyError(f"no artifact {handle}")
    from .secure_fs import read_bytes
    raw = read_bytes(store.dir / "artifacts", row["path"])
    sha = hashlib.sha256(raw).hexdigest()
    return raw.decode("utf-8", "replace"), sha, sha == row["sha"]


class Compactor:
    def __init__(self, store, counter, embedder=None, summarize=None, *, near=0.6, trigger=0.85, target=0.65,
                 min_archive_chars=3000, stub_head=240, stub_tail=160, protect_tail=4, recover_cap_chars=24000,
                 max_recoveries_per_handle=2):
        self.store, self.counter, self.embedder, self.summarize = store, counter, embedder, summarize
        self.near, self.trigger, self.target = near, trigger, target
        self.min_archive_chars, self.stub_head, self.stub_tail = min_archive_chars, stub_head, stub_tail
        self.protect_tail, self.recover_cap = protect_tail, recover_cap_chars
        self.max_rec = max_recoveries_per_handle
        self.pending: dict[str, list[str]] = {}
        self.stats = {"checks": 0, "exact_counts": 0, "compactions": 0, "recoveries": 0}

    # ------------------------------------------------------------------ measurement
    def _est(self, items: list[Item]) -> int:
        return sum(self.counter.estimate([it.message]) for it in items)

    def needs_compaction(self, items: list[Item], tools, budget: int) -> bool:
        """Cheap path first: a char-based estimate far below budget never triggers an exact (HTTP) count."""
        self.stats["checks"] += 1
        est = self._est(items)
        if est < self.near * budget:
            return False
        self.stats["exact_counts"] += 1
        used, _ = self.counter.count(ContextManager._render(items, []), tools)
        return used > self.trigger * budget

    # ------------------------------------------------------------------ spans
    def _archive(self, task_id: str, it: Item, text: str, level: int, ledger) -> tuple[str, str]:
        sha = sha256_text(text)
        if _MSG_ID.match(it.id or ""):
            handle = it.id            # already durable in the messages table
        else:
            # Identical text in separate items must not overwrite their provenance.
            aid = sha256_text(f"{task_id}:{it.id}:{sha}")[:16]
            handle = self.store.save_artifact_text(task_id or "", text, "span", aid=aid)
        ledger.note_span(handle, [it.id], sha, len(text), level)
        ledger.spans[handle]["kind"] = "stub"
        return handle, sha

    def _stub(self, it: Item, text: str, handle: str, sha: str, level: int) -> Item:
        how = f"history_get(id={handle})" if _MSG_ID.match(handle) else f"artifact_read(id={handle})"
        marker = f"[[omitted id={it.id} handle={handle} sha={sha[:16]} chars={len(text)}; exact original via {how}]]"
        if level >= 2:
            head, tail = text[:80].replace("\n", " "), ""
        else:
            head, tail = text[:self.stub_head], text[-self.stub_tail:] if len(text) > self.stub_head + self.stub_tail else ""
        body = head + ("\n" if head else "") + marker + (("\n" + tail) if tail else "")
        return _with_content(it, body, tokens=0)

    def _reapply(self, items: list[Item], ledger) -> list[Item]:
        """Sticky stubs: re-render previously compacted items identically (same handle/sha) so prefixes stay byte-stable."""
        by_id = {}
        for h, sp in ledger.spans.items():
            if sp.get("kind") == "stub" and len(sp.get("ids", [])) == 1:
                by_id[sp["ids"][0]] = (h, sp)
        out = []
        for it in items:
            hit = by_id.get(it.id)
            text = _content(it)
            if hit and text and not STUB_RE.search(text) and not it.required and it.kind not in PROTECTED_KINDS and sha256_text(text) == hit[1]["sha"]:
                if hit[1].get("duplicate_of"):
                    it = self._duplicate_stub(it, hit[0], hit[1])
                else:
                    it = self._stub(it, text, hit[0], hit[1]["sha"], hit[1]["level"])
            out.append(it)
        return out

    # ------------------------------------------------------------------ references / auto-recovery
    def references(self, text: str, ledger) -> list[str]:
        """Handles of omitted spans that `text` points at (by handle, sha prefix or original item/message id)."""
        text = STUB_RE.sub(" ", text or "")
        if not text or not ledger.spans:
            return []
        found = []
        for h, sp in ledger.spans.items():
            if sp.get("kind") not in ("stub", "summary"):
                continue
            toks = {h, sp["sha"][:16]} | {i for i in sp["ids"] if _MSG_ID.match(i or "") or len(i or "") >= 4}
            if any(re.search(r"(?<![\w-])" + re.escape(t) + r"(?![\w-])", text) for t in toks if t):
                found.append(h)
        return found

    def note_output(self, task_id: str, text: str, ledger) -> list[str]:
        """Call with model output (content/thinking/tool-call args) and verification feedback."""
        hs = [h for h in self.references(text, ledger) if ledger.recovered.get(h, 0) < self.max_rec]
        if hs:
            self.pending.setdefault(task_id, [])
            self.pending[task_id] += [h for h in hs if h not in self.pending[task_id]]
        return hs

    def _recovery_items(self, task_id: str, items: list[Item], ledger, session_id=None, cap_chars: int | None = None) -> list[Item]:
        hs = list(self.pending.pop(task_id, []))
        for it in items:        # references made by visible request/loop/ledger text (e.g. verification failures)
            if it.kind in ("request", "loop", "state", "ledger"):
                for h in self.references(_content(it), ledger):
                    if h not in hs and ledger.recovered.get(h, 0) < self.max_rec:
                        hs.append(h)
        if not hs:
            return items
        visible = {it.id for it in items if not STUB_RE.search(_content(it))}
        extra, budget = [], min(self.recover_cap, cap_chars or self.recover_cap)
        for h in hs:
            ids = ledger.spans[h]["ids"]
            if all(i in visible for i in ids):
                continue   # still present in full
            try:
                text, sha, ok = recover_span(self.store, h, task_id, session_id)
            except (KeyError, OSError, ValueError):
                continue
            if not ok or sha != ledger.spans[h]["sha"]:
                self.store.event(None, task_id, "context_recovery_rejected", {"handle": h, "reason": "integrity mismatch"})
                continue
            if budget <= 0:
                break
            part = text[:budget]
            budget -= len(part)
            note = "" if len(part) == len(text) else f" [first {len(part)} of {len(text)} chars; use artifact_read(id={h}, offset=...) for the rest]"
            extra.append(Item(f"recovered-{h}", "recovered",
                              {"role": "user", "content": f"RECOVERED EVIDENCE (exact original of {', '.join(ids)}; handle={h} sha={sha[:16]} verified={ok}){note}:\n{part}"},
                              required=False, priority=95))
            ledger.recovered[h] = ledger.recovered.get(h, 0) + 1
            self.stats["recoveries"] += 1
            self.store.event(None, task_id, "context_recovery", {"handle": h, "ids": ids, "sha": sha, "verified": ok})
        if not extra:
            return items
        at = max((i for i, it in enumerate(items) if it.kind == "request"), default=len(items))
        return items[:at] + extra + items[at:]

    # ------------------------------------------------------------------ compaction
    def _query(self, items: list[Item], ledger) -> str:
        req = next((_content(it) for it in reversed(items) if it.kind == "request"), "")
        return "\n".join([req, ledger.objective] + ledger.data["unresolved"] + ledger.data["verification_failures"][-6:])[:4000]

    def prepare(self, task_id: str, items: list[Item], tools, window: int, reserve: int, ledger, *,
                force: bool = False, session_id: str | None = None) -> tuple[list[Item], dict]:
        """Return (items, info). Cheap path: nothing but sticky-stub reapplication and pending-recovery injection."""
        info = {"compacted": False, "level": 0, "before": 0, "after": 0, "spans": []}
        items = self._reapply(items, ledger)
        tool_tokens = self.counter.text(json.dumps(tools)) if tools else 0
        budget = max(512, window - reserve - tool_tokens)
        items = self._recovery_items(task_id, items, ledger, session_id, int(0.3 * budget * self.counter.cpt))   # <=30% of the window
        if not (force or self.needs_compaction(items, tools, budget)):
            return items, info
        goal = int(self.target * budget)
        before = self._est(items)
        info.update(before=before, compacted=True)
        for level in (1, 2, 3, 4):
            items = self._level(task_id, items, ledger, level, goal, info)
            info["level"] = level
            est = self._est(items)
            # level 3 (summarization) only when the cheaper levels left us above the trigger, i.e. truly needed
            if est <= goal or (level >= 2 and est <= self.trigger * budget):
                break
        info["after"] = self._est(items)
        self.stats["compactions"] += 1
        self.store.event(None, task_id, "compaction", {k: info[k] for k in ("level", "before", "after", "spans")} | {"window": window, "budget": budget})
        return items, info

    def _tail_ids(self, items: list[Item], n: int) -> set[str]:
        opt = [it for it in items if it.kind not in PROTECTED_KINDS]
        return {it.id for it in opt[-n:]} if n else set()

    def _level(self, task_id, items, ledger, level, goal, info) -> list[Item]:
        if level == 1:
            return self._archive_large(task_id, self._dedup(task_id, items, ledger, info), ledger, 1, goal, info,
                                       self.min_archive_chars, self._tail_ids(items, self.protect_tail))
        if level == 2:
            items = self._archive_large(task_id, items, ledger, 2, goal, info, 800, self._tail_ids(items, 2))
            return self._prune_irrelevant(task_id, items, ledger, goal, info)
        if level == 3:
            return self._summarize(task_id, items, ledger, goal, info)
        # level 4 (last resort): even the newest outputs become head/tail stubs with exact-recovery handles
        return self._archive_large(task_id, items, ledger, 4, goal, info, 800, set())

    def _duplicate_stub(self, it, handle, span):
        how = f"history_get(id={handle})" if _MSG_ID.match(handle) else f"artifact_read(id={handle})"
        return _with_content(it, f"[[omitted id={it.id} duplicate of {span['duplicate_of']}; sha={span['sha'][:16]}; exact original via {how}]]", tokens=0)

    def _dedup(self, task_id, items: list[Item], ledger, info) -> list[Item]:
        seen, out = {}, []
        for it in items:
            text = _content(it)
            if (it.required or it.kind not in ARCHIVABLE_KINDS or len(text) < 200 or STUB_RE.search(text)
                    or any(it.message.get(k) for k in ("tool_calls", "image_refs", "images"))):
                out.append(it)
                continue
            key = (it.message.get("role"), sha256_text(text))
            if key in seen:    # later duplicate -> pointer to the first occurrence (earlier bytes stay unchanged)
                handle, _ = self._archive(task_id, it, text, 1, ledger)
                span = ledger.spans[handle]
                span["duplicate_of"] = seen[key]
                out.append(self._duplicate_stub(it, handle, span))
                info["spans"].append(handle)
            else:
                seen[key] = it.id
                out.append(it)
        return out

    def _archive_large(self, task_id, items, ledger, level, goal, info, min_chars, protect: set) -> list[Item]:
        out = list(items)
        total = self._est(out)
        order = sorted((i for i, it in enumerate(out) if not it.required and it.kind in ARCHIVABLE_KINDS and it.id not in protect
                        and it.kind != "summary"), key=lambda i: i)   # oldest first
        for i in order:
            if total <= goal:
                break
            it, text = out[i], _content(out[i])
            if len(text) < min_chars or STUB_RE.search(text) or it.message.get("tool_calls"):
                continue
            handle, sha = self._archive(task_id, it, text, level, ledger)
            new = self._stub(it, text, handle, sha, level)
            total += self.counter.estimate([new.message]) - self.counter.estimate([it.message])
            out[i] = new
            info["spans"].append(handle)
        return out

    def _dependency_ids(self, items, ledger, tail):
        """Transitive explicit item references from authoritative/recent context."""
        by_id = {it.id: it for it in items if it.id and (len(it.id) >= 4 or _MSG_ID.match(it.id))}
        if not by_id:
            return set()
        pattern = re.compile(r"(?<![\w-])(?:" + "|".join(re.escape(i) for i in sorted(by_id, key=lambda i: (-len(i), i))) + r")(?![\w-])")
        roots = [it for it in items if it.required or it.kind in PROTECTED_KINDS or it.id in tail]
        pending = list(pattern.findall(ledger.render()))
        for root in roots:
            pending.extend(pattern.findall(STUB_RE.sub(" ", _content(root))))
        visited = set()
        while pending:
            key = pending.pop()
            if key in visited:
                continue
            visited.add(key)
            pending.extend(pattern.findall(STUB_RE.sub(" ", _content(by_id[key]))))
        return visited

    def _prune_irrelevant(self, task_id, items, ledger, goal, info) -> list[Item]:
        from .retrieval import rank_texts
        total = self._est(items)
        if total <= goal:
            return items
        tail = self._tail_ids(items, 2)
        dependencies = self._dependency_ids(items, ledger, tail)
        cands = [(i, it) for i, it in enumerate(items) if it.kind in RELEVANCE_KINDS and it.id not in tail and not it.required
                 and not it.message.get("tool_calls") and not STUB_RE.search(_content(it))
                 and it.id not in dependencies]
        if not cands:
            return items
        scores = rank_texts(self._query(items, ledger), [(it.id, _content(it)[:4000]) for _, it in cands], self.embedder)
        out = list(items)
        for i, it in sorted(cands, key=lambda c: (scores.get(c[1].id, 0.0), c[0])):   # least relevant, oldest first
            if total <= goal:
                break
            text = _content(it)
            handle, sha = self._archive(task_id, it, text, 2, ledger)
            new = self._stub(it, text, handle, sha, 2)
            total += self.counter.estimate([new.message]) - self.counter.estimate([it.message])
            out[i] = new
            info["spans"].append(handle)
        return out

    def _summarize(self, task_id, items, ledger, goal, info) -> list[Item]:
        total = self._est(items)
        if total <= goal:
            return items
        tail = self._tail_ids(items, 2)
        run, run_tokens = [], 0
        for g in _groups(items):          # oldest contiguous prunable groups
            if any(it.kind in PROTECTED_KINDS or it.id in tail or it.kind == "summary" or it.required
                   or it.message.get("image_refs") or it.message.get("images") for it in g):
                if run:
                    break
                continue
            run.append(g)
            run_tokens += self._est(g)
            if total - run_tokens <= goal:
                break
        flat = [it for g in run for it in g]
        if len(flat) < 2:
            return items
        original = "\n".join(f"[{it.id}] {it.message.get('role')}: {_content(it) or json.dumps(it.message.get('tool_calls'), default=str)}" for it in flat)
        sha = sha256_text(original)
        handle = self.store.save_artifact_text(task_id or "", original, "span")
        summary = None
        if self.summarize:
            try:
                summary = self.summarize(original)
            except Exception:
                summary = None
        if not summary:
            summary = "\n".join(f"[{it.id}] {it.message.get('role')}: {_content(it)[:80].replace(chr(10), ' ')}" for it in flat)
        ids = [it.id for it in flat]
        ledger.note_span(handle, ids, sha, len(original), 3)
        ledger.spans[handle]["kind"] = "summary"
        text = (f"SUMMARY (lossy) of {len(ids)} earlier items {ids[0]}..{ids[-1]}; exact originals: artifact_read(id={handle}) sha={sha[:16]}\n"
                + summary)
        sit = Item(f"sum-{sha[:10]}", "summary", {"role": "user", "content": text}, required=False, priority=80)
        first = flat[0]
        out, placed, drop = [], False, {id(it) for it in flat}
        for it in items:
            if id(it) in drop:
                if not placed and it is first:
                    out.append(sit)
                    placed = True
                continue
            out.append(it)
        info["spans"].append(handle)
        return out


# ---------------------------------------------------------------------- recovery from backend errors
@dataclasses.dataclass
class RecoveryState:
    kv: int = 0
    overflow: int = 0
    attempts: int = 0
    shrink: float = 1.0
    events: list = dataclasses.field(default_factory=list)


class RecoveryPolicy:
    """kv_exhausted: wait + serialize (the engine keeps the conversation, asking again continues it); if repeated,
    compact and retry. context_overflow: learn the real window, compact once, retry once. Never unbounded."""

    def __init__(self, backoff_s=(1.0, 2.0, 4.0), kv_wait_retries=2, kv_total_retries=4, max_attempts=6):
        self.backoff, self.kv_wait, self.kv_total, self.max_attempts = tuple(backoff_s), kv_wait_retries, kv_total_retries, max_attempts

    def decide(self, e: BackendError, st: RecoveryState, monitor=None) -> tuple[str, float]:
        """-> ('retry'|'compact'|'raise', delay_s). Mutates st (shrink factor, counters, events)."""
        st.attempts += 1
        if st.attempts > self.max_attempts:
            return "raise", 0.0
        if e.kind == "kv_exhausted":
            st.kv += 1
            if st.kv > self.kv_total:
                return "raise", 0.0
            delay = self.backoff[min(st.kv - 1, len(self.backoff) - 1)] if self.backoff else 0.0
            if st.kv <= self.kv_wait:
                st.events.append({"kind": "kv_exhausted", "action": "wait_retry", "delay_s": delay, "n": st.kv})
                return "retry", delay
            st.shrink *= 0.6
            st.events.append({"kind": "kv_exhausted", "action": "compact_retry", "delay_s": delay, "n": st.kv, "shrink": st.shrink})
            return "compact", delay
        if e.kind == "context_overflow":
            st.overflow += 1
            if st.overflow > 1:
                return "raise", 0.0
            learned = learn_context_limit(e.message)
            if learned and monitor is not None:
                monitor.learned_max_context = min(learned, monitor.learned_max_context or learned)
            st.shrink *= 0.7
            st.events.append({"kind": "context_overflow", "action": "compact_retry", "learned_context": learned, "shrink": st.shrink})
            return "compact", 0.0
        return "raise", 0.0
