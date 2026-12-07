"""Token accounting and budgeted context assembly.

Rules enforced here:
- Required items (policy, task contract, current request, most recent exchange) are never dropped.
  If they don't fit, ContextOverflow is raised; nothing is truncated silently.
- Optional items are dropped lowest-priority/oldest first, and every drop is reported and
  announced to the model with a retrieval pointer (history_get / artifact_read).
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field

from .adapters import Adapter

PER_MESSAGE_OVERHEAD = 6   # role markers / separators in ChatML-style templates


class ContextOverflow(Exception):
    def __init__(self, required_tokens: int, budget: int, breakdown: dict):
        super().__init__(f"required context ({required_tokens} tokens) exceeds budget ({budget}); breakdown={breakdown}")
        self.required_tokens, self.budget, self.breakdown = required_tokens, budget, breakdown


class TokenCounter:
    """Exact when the backend exposes template+tokenizer; otherwise a calibrated estimate.

    Calibration: after each request we compare our char-based estimate with the backend's
    exact prompt_eval_count and update chars/token with an EMA.
    """

    def __init__(self, adapter: Adapter, chars_per_token: float = 3.4):
        self.adapter = adapter
        self.cpt = chars_per_token
        self.samples = 0

    @staticmethod
    def _chars(messages: list[dict], tools: list[dict] | None) -> int:
        n = 0
        for m in messages:
            content = m.get("content") or ""
            n += len(content) if isinstance(content, str) else len(json.dumps(content, default=str))
            for tc in m.get("tool_calls") or []:
                n += len(tc.name) + len(json.dumps(tc.arguments or {})) if hasattr(tc, "name") else len(json.dumps(tc, default=str))
        if tools:
            n += len(json.dumps(tools))
        return n

    def estimate(self, messages: list[dict], tools: list[dict] | None = None) -> int:
        images = sum(len(m.get("image_refs", m.get("images", []))) for m in messages)
        return int(self._chars(messages, tools) / self.cpt) + PER_MESSAGE_OVERHEAD * len(messages) + images * getattr(self.adapter.config, "image_token_reserve", 4096)

    def text(self, s: str) -> int:
        return int(len(s) / self.cpt) + 1

    def count(self, messages: list[dict], tools: list[dict] | None = None) -> tuple[int, bool]:
        exact = None if any(m.get("image_refs") or m.get("images") for m in messages) else self.adapter.count_tokens(messages, tools)
        if exact is not None:
            return exact, True
        return self.estimate(messages, tools), False

    def observe(self, messages: list[dict], tools: list[dict] | None, actual_prompt_tokens: int | None) -> None:
        if any(m.get("image_refs") or m.get("images") for m in messages) or not actual_prompt_tokens or actual_prompt_tokens < 64:
            return
        chars = self._chars(messages, tools)
        body_tokens = actual_prompt_tokens - PER_MESSAGE_OVERHEAD * len(messages)
        if body_tokens <= 0:
            return
        observed = chars / body_tokens
        if not (1.0 < observed < 8.0):
            return  # implausible; likely truncation — handled by truncation_suspected
        alpha = 0.5 if self.samples < 3 else 0.2
        self.cpt = (1 - alpha) * self.cpt + alpha * observed
        self.samples += 1

    def truncation_suspected(self, estimated: int, actual: int | None, num_ctx: int) -> str | None:
        if actual is None:
            return None
        if actual >= num_ctx - 8:
            return f"prompt filled the entire window ({actual}/{num_ctx}); the backend may have truncated it"
        if self.samples >= 3 and estimated > 2000 and actual < 0.55 * estimated:
            return f"backend saw {actual} prompt tokens but ~{estimated} were sent; content may have been dropped"
        return None


@dataclass
class Item:
    id: str
    kind: str                 # system | contract | memory | history | request | loop | evidence | note
    message: dict
    required: bool = False
    priority: int = 50        # higher = keep longer
    order: int = 0
    tokens: int = 0


@dataclass
class ContextReport:
    budget: int
    used: int
    exact: bool
    included: list[str] = field(default_factory=list)
    dropped: list[tuple[str, str, int]] = field(default_factory=list)   # (id, kind, tokens)

    def to_dict(self) -> dict:
        return {"budget": self.budget, "used": self.used, "exact": self.exact,
                "included": len(self.included), "dropped": self.dropped}


class ContextManager:
    def __init__(self, counter: TokenCounter, num_ctx: int, reserve_output: int):
        self.counter = counter
        self.num_ctx = num_ctx
        self.reserve_output = reserve_output

    def window_and_reserve(self, effective: int | None = None, shrink: float = 1.0) -> tuple[int, int]:
        """The window we may actually fill: min(configured num_ctx, engine-reported effective context) * shrink.
        When the window is below num_ctx the output reserve is capped so it cannot swallow a small engine window."""
        w = max(512, int(min(self.num_ctx, effective or self.num_ctx) * shrink))
        r = self.reserve_output if w >= self.num_ctx else min(self.reserve_output, max(256, w // 4))
        return w, r

    def budget(self, tools: list[dict] | None, window: int | None = None, reserve: int | None = None) -> int:
        tool_tokens = self.counter.text(json.dumps(tools)) if tools else 0
        return (window or self.num_ctx) - (self.reserve_output if reserve is None else reserve) - tool_tokens

    def assemble(self, items: list[Item], tools: list[dict] | None = None,
                 _attempt: int = 0, *, window: int | None = None, reserve: int | None = None) -> tuple[list[dict], ContextReport]:
        """window/reserve override num_ctx/reserve_output (proactive sizing to the engine's real window)."""
        budget = (window or self.num_ctx) - (self.reserve_output if reserve is None else reserve)
        available = self.budget(tools, window, reserve)
        for i, it in enumerate(items):
            it.order = i
            it.tokens = self.counter.estimate([it.message])
        # Keep complete assistant/tool exchanges atomic. Dropping only the assistant or only
        # one tool response creates invalid native tool history and corrupts reasoning.
        groups = []
        i = 0
        while i < len(items):
            group = [items[i]]
            i += 1
            if group[0].message.get("tool_calls"):
                while i < len(items) and items[i].message.get("role") == "tool":
                    group.append(items[i]); i += 1
            groups.append(group)
        required = [it for g in groups if any(x.required for x in g) for it in g]
        req_tokens = sum(it.tokens for it in required)
        if req_tokens > available:
            breakdown = {}
            for it in required:
                breakdown[it.kind] = breakdown.get(it.kind, 0) + it.tokens
            raise ContextOverflow(req_tokens, available, breakdown)
        remaining = available - req_tokens - 200
        chosen = set(id(it) for it in required)
        optional = sorted((g for g in groups if not any(it.required for it in g)),
                          key=lambda g: (-max(it.priority for it in g), -g[-1].order))
        dropped = []
        for group in optional:
            cost = sum(it.tokens for it in group)
            if cost <= remaining:
                chosen.update(id(it) for it in group)
                remaining -= cost
            else:
                dropped.extend(group)
        kept = [it for it in items if id(it) in chosen]
        messages = self._render(kept, dropped)
        used, exact = self.counter.count(messages, tools)
        report = ContextReport(budget=budget, used=used, exact=exact, included=[it.id for it in kept],
                               dropped=[(it.id, it.kind, it.tokens) for it in dropped])
        if used > budget:
            # Estimate was optimistic; the exact count says it doesn't fit. Tighten and retry.
            if _attempt >= 3:
                raise ContextOverflow(used, budget, {"exact_total": used})
            self.counter.cpt *= budget / used * 0.97
            return self.assemble(items, tools, _attempt=_attempt + 1, window=window, reserve=reserve)
        return messages, report

    @staticmethod
    def _render(kept: list[Item], dropped: list[Item]) -> list[dict]:
        """Merge all system-kind items into ONE leading system message (Qwen templates expect that)."""
        system_parts = [it.message["content"] for it in kept if it.message["role"] == "system"]
        if dropped:
            by_kind: dict[str, list[str]] = {}
            for it in dropped:
                by_kind.setdefault(it.kind, []).append(it.id)
            lines = [f"- {k}: {len(v)} item(s) omitted ({', '.join(v[:12])}{'…' if len(v) > 12 else ''})"
                     for k, v in by_kind.items()]
            note = ("CONTEXT NOTE (from the harness): some earlier material was omitted to fit the "
                                "context budget. It is not lost: use history_get(id) for messages (ids like m123) "
                                "context_read(id) for checkpoint items, and artifact_read(id) for tool outputs.\n" + "\n".join(lines))
        else:
            note = None
        out = []
        if system_parts:
            out.append({"role": "system", "content": "\n\n".join(system_parts)})
        # Keep latest request/exchange as the final turn. Omission notices are data, not mutable system prefixes.
        non_system=[it for it in kept if it.message["role"] != "system"]
        if note:
            boundary=next((i for i,it in enumerate(non_system) if it.kind=="request"),len(non_system))
            out.extend(it.message for it in non_system[:boundary])
            out.append({"role":"user","content":note})
            out.extend(it.message for it in non_system[boundary:])
        else:
            out.extend(it.message for it in non_system)
        return out
