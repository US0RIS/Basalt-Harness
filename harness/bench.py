"""Representative inference workloads with deterministic answer checks (speed AND quality).

Eight workload classes: conversation, prose, structured output, long-context prefill, tool calling, mathematics, coding, multimodal.
Every item has an independent check so a configuration that is faster but wrong is visible.
Pure Python: no model needed to build items or run checks (see tests); `run_items` needs an adapter.
"""
from __future__ import annotations

import hashlib
import json
import random
import re
import statistics
import time

from .adapters import GenResult, request_session
from .config import Sampling

WORKLOADS = ("conversation", "prose", "structured", "long_context", "tool_calling", "mathematics", "coding", "multimodal")

_WORDS = ("amber basalt cedar delta ember fjord glacier harbor indigo juniper kelp lantern meadow nectar obsidian pine quartz "
          "ridge saffron tundra umber valley willow xenon yarrow zenith").split()


def _filler(rng: random.Random, chars: int) -> str:
    out, n = [], 0
    while n < chars:
        s = " ".join(rng.choice(_WORDS) for _ in range(rng.randint(8, 16))).capitalize() + f" near site {rng.randint(100, 999)}."
        out.append(s)
        n += len(s) + 1
    return " ".join(out)


def _words(text: str) -> int:
    return len(re.findall(r"\b\w+\b", text))


def build_items(seed: int = 2026, long_chars: int = 90_000, which=WORKLOADS) -> list[dict]:
    """Deterministic item list. `check(content, result) -> bool`."""
    rng = random.Random(seed)
    items: list[dict] = []

    def add(kind, id_, messages, check, **kw):
        if kind in which:
            items.append({"kind": kind, "id": id_, "messages": messages, "check": check, **kw})

    add("conversation", "conv-capital", [{"role": "user", "content": "What is the capital of Australia? Answer with one word."}],
        lambda c, r: "canberra" in c.lower(), max_tokens=60)
    add("conversation", "conv-arith", [{"role": "user", "content": "Compute 17 * 23. Reply with only the number."}],
        lambda c, r: "391" in c, max_tokens=60)
    add("conversation", "conv-memory", [{"role": "user", "content": "My name is Priya and I like chess."},
                                         {"role": "assistant", "content": "Nice to meet you, Priya."},
                                         {"role": "user", "content": "What is my name? Answer with one word."}],
        lambda c, r: "priya" in c.lower(), max_tokens=60)
    add("prose", "prose-lighthouse", [{"role": "user", "content": "Write about 250 words describing a lighthouse keeper's morning, as flowing prose with no bullet points."}],
        lambda c, r: 150 <= _words(c) <= 450 and "light" in c.lower() and not re.search(r"^\s*([-*•]|\d+\.)\s", c, re.M), max_tokens=700)
    people = [("Maria Gonzalez", 34, "Lisbon"), ("Chen Wei", 52, "Osaka")]
    schema = {"type": "object", "properties": {"name": {"type": "string"}, "age": {"type": "integer"}, "city": {"type": "string"}},
              "required": ["name", "age", "city"], "additionalProperties": False}
    for i, (n, a, c) in enumerate(people):
        def chk(content, r, n=n, a=a, c=c):
            try:
                d = json.loads(content)
            except ValueError:
                return False
            return d == {"name": n, "age": a, "city": c}
        add("structured", f"struct-person-{i}", [{"role": "user", "content": f"Extract the person as JSON. Text: {n}, {a} years old, lives in {c}."}],
            chk, max_tokens=120, json_schema=schema)
    nums = [rng.randint(10, 99) for _ in range(6)]
    schema2 = {"type": "object", "properties": {"values": {"type": "array", "items": {"type": "integer"}}, "total": {"type": "integer"}},
               "required": ["values", "total"], "additionalProperties": False}
    def chk2(content, r, nums=nums):
        try:
            d = json.loads(content)
        except ValueError:
            return False
        return d.get("values") == nums and d.get("total") == sum(nums)
    add("structured", "struct-numbers", [{"role": "user", "content": f"Copy these numbers exactly as given, keeping their original order (do not sort), and give their sum as JSON (values, total): {', '.join(map(str, nums))}"}],
        chk2, max_tokens=160, json_schema=schema2)
    # long context: unique needle + unique prefix so no prefix cache can serve it across configurations
    code = f"{rng.choice(_WORDS)}-{rng.randint(1000, 9999)}"
    body = _filler(rng, long_chars)
    pos = int(len(body) * 0.6)
    body = body[:pos] + f" IMPORTANT FACT: the vault passphrase is {code}. " + body[pos:]
    add("long_context", "long-needle", [{"role": "user", "content": f"Document id {rng.randint(10**6, 10**7)}.\n\n{body}\n\nQuestion: what is the vault passphrase? Reply with the passphrase only."}],
        lambda c, r, code=code: code in c, max_tokens=40)
    tools = [{"type": "function", "function": {"name": "get_weather", "description": "Current weather for a city",
              "parameters": {"type": "object", "properties": {"city": {"type": "string"}, "unit": {"type": "string", "enum": ["celsius", "fahrenheit"]}},
                             "required": ["city", "unit"]}}},
             {"type": "function", "function": {"name": "add", "description": "Add two integers",
              "parameters": {"type": "object", "properties": {"a": {"type": "integer"}, "b": {"type": "integer"}}, "required": ["a", "b"]}}}]
    def tool_check(name, pred):
        def f(c, r):
            calls = getattr(r, "tool_calls", None) or []
            return len(calls) >= 1 and calls[0].name == name and calls[0].arguments is not None and pred(calls[0].arguments)
        return f
    add("tool_calling", "tool-weather", [{"role": "user", "content": "What is the weather in Oslo right now, in celsius? Use the tool."}],
        tool_check("get_weather", lambda a: str(a.get("city", "")).lower() == "oslo" and str(a.get("unit", "")).lower() == "celsius"),
        max_tokens=200, tools=tools)
    add("tool_calling", "tool-add", [{"role": "user", "content": "Use the tool to add 1234 and 5678."}],
        tool_check("add", lambda a: a.get("a") == 1234 and a.get("b") == 5678), max_tokens=200, tools=tools)
    from .bench_workloads import evaluation_items, image_item
    items.extend(evaluation_items(which))
    if "multimodal" in which:
        items.append(image_item(seed))
    return items


def run_items(adapter, items, *, repeats=1, sampling=None, think=False, log=None, rep_offset=0, provider=None) -> list[dict]:
    """Run items against an adapter. Rows carry speed, quality (`correct`) and native telemetry labelled by source."""
    from .basalt_backend import timings_summary
    from .bench_workloads import grade_item, grading_provider
    if provider is None and any(it.get("needs_grader") for it in items):
        try:
            provider = grading_provider(adapter)
        except Exception:
            provider = None
    s = sampling or Sampling(temperature=0.0, top_p=1.0, top_k=1, seed=0, max_output_tokens=1024)
    rows = []
    for rep in range(rep_offset, rep_offset + repeats):
        for it in items:
            why = None
            if it.get("needs_vision") and not adapter.supports_vision():
                why = "backend/model does not advertise vision"
            if it.get("needs_grader") and provider is None:
                why = "no independently self-tested code-grading sandbox"
            if why:
                rows.append({"kind": it["kind"], "id": it["id"], "rep": rep, "correct": None,
                             "grading_status": "unavailable", "detail": why})
                if log:
                    log(f"  {it['id']}#{rep}: unavailable: {why}")
                continue
            t0 = time.perf_counter()
            tok = request_session.set(f"bench-{it['id']}-{rep}")
            try:
                r: GenResult = adapter.chat(it["messages"], tools=it.get("tools"), sampling=s, think=think,
                                            json_schema=it.get("json_schema"), max_tokens=it.get("max_tokens"))
                inference_s = time.perf_counter() - t0
                ok, grade = grade_item(it, r.content, r, provider)
                ts = timings_summary(r.native_metrics)
                row = {"kind": it["kind"], "id": it["id"], "rep": rep, "correct": ok, "seconds": inference_s, "grading_seconds": time.perf_counter() - t0 - inference_s,
                       "grading_status": grade.get("status", "graded"), "grade": grade,
                       "ttft_s": r.ttft_s, "prompt_tokens": r.prompt_tokens, "completion_tokens": r.completion_tokens,
                       "prefill_tps": r.prefill_tps, "decode_tps": r.decode_tps, "finish_reason": r.finish_reason,
                       "output_sha256": hashlib.sha256((r.content + json.dumps([(t.name, t.arguments) for t in r.tool_calls], sort_keys=True, default=str)).encode()).hexdigest()[:16],
                       "output_preview": (r.content or json.dumps([(t.name, t.arguments) for t in r.tool_calls], default=str))[:160],
                       "telemetry": {k: v for k, v in ts.items() if k in ("draft_acceptance_rate", "avg_accepted_length", "cache_n", "draft_n", "draft_n_accepted", "prefix_cache_hit_ratio")}}
            except Exception as e:     # a failed request is a data point, not a crash
                row = {"kind": it["kind"], "id": it["id"], "rep": rep, "correct": None, "seconds": time.perf_counter() - t0, "grading_status": "execution_error", "error": str(e)[:300]}
            finally:
                request_session.reset(tok)
            rows.append(row)
            if log:
                log(f"  {it['id']}#{rep}: correct={row['correct']} {row['seconds']:.1f}s decode_tps={row.get('decode_tps')}")
    return rows


def summarize(rows: list[dict]) -> dict:
    """Per-kind and overall speed/quality. Exclude unsupported tasks from the accuracy denominator; count execution errors as failures."""
    from .measurement import workload_throughput
    def agg(rs):
        ok = [r for r in rs if r.get("correct") is not None]
        eligible = [r for r in rs if r.get("grading_status") != "unavailable"]
        med = lambda k: (statistics.median(v) if (v := [r[k] for r in ok if isinstance(r.get(k), (int, float))]) else None)
        return {"n": len(rs), "accuracy": (sum(1 for r in eligible if r.get("correct")) / len(eligible)) if eligible else None,
                "graded": len(ok), "unavailable": len(rs) - len(eligible),
                "median_seconds": med("seconds"), "median_ttft_s": med("ttft_s"), "median_decode_tps": med("decode_tps"),
                "median_prefill_tps": med("prefill_tps"), "errors": sum(1 for r in eligible if r.get("correct") is None),
                "throughput": workload_throughput(rs)}
    kinds = sorted({r["kind"] for r in rows})
    return {"overall": agg(rows), "by_kind": {k: agg([r for r in rows if r["kind"] == k]) for k in kinds}}
