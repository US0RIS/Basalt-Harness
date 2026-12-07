"""End-to-end context workload: full harness, fresh session, measured token usage."""
from __future__ import annotations

import hashlib
import json
import random
import time
from pathlib import Path

from .evals import CONTEXT_KINDS, make_probe, make_tool_probe, tool_probe_matches


def run_agent_context_bench(h, lengths, depths, out_dir, *, kinds=None, log=print, mode="verify_first"):
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    journal = out_dir / "agent_context_trials.jsonl"
    if journal.exists():
        raise ValueError("choose a fresh benchmark output directory")
    kinds = kinds or CONTEXT_KINDS
    if any(l < 512 for l in lengths) or any(not 0 <= d <= 1 for d in depths) or any(k not in CONTEXT_KINDS for k in kinds):
        raise ValueError("length must be >=512; depths must be within [0,1]")
    caps = h.probe()
    if not caps.reachable or not caps.model_present:
        raise RuntimeError("benchmark requires a reachable advertised model")
    rows = []
    def record(row):
        rows.append(row)
        with journal.open("a", encoding="utf-8") as f:
            f.write(json.dumps(row, default=str) + "\n")
        log(json.dumps({k: v for k, v in row.items() if k != "calls"}, default=str))
    for length in lengths:
        for kind in kinds:
            for depth in depths:
                base = {"target_tokens": length, "kind": kind, "depth": depth, "model": caps.model,
                        "requested_mode": mode, "effective_context": h.ctx.num_ctx}
                if length > h.ctx.num_ctx - h.cfg.reserve_output:
                    record({**base, "correct": None, "status": "unsupported_capacity"})
                    continue
                rng = random.Random(int(hashlib.sha256(f"{length}|{kind}|{depth}".encode()).hexdigest()[:12], 16))
                tool_args = None
                chars = int((length - 300) * h.counter.cpt)
                if kind == "tool_reliability":
                    prompt, tool_args, truth = make_tool_probe(rng, chars, depth)
                    check = lambda a: a.strip() == truth
                else:
                    prompt, check, truth = make_probe(kind, rng, chars, depth)
                input_tokens, exact = h.counter.count([{"role": "user", "content": prompt}])
                start = time.perf_counter()
                sid = h.store.new_session(f"context benchmark {length} {kind}")
                try:
                    result = h.ask(sid, prompt, mode=mode, history=[])
                    calls = [dict(r) for r in h.store.last_runs(task_id=result.task_id)]
                    actual = [r["prompt_tokens"] for r in calls if r.get("prompt_tokens") is not None]
                    generated = [r["completion_tokens"] for r in calls if r.get("completion_tokens") is not None]
                    tools = h.store.task_tool_calls(result.task_id)
                    correct = bool(check(result.answer)) if result.answer else False
                    tool_correct = None
                    if tool_args is not None:
                        calculator_calls = [r for r in tools if r["tool"] == "calculator"]
                        tool_correct = (len(calculator_calls) == 1 and calculator_calls[0]["status"] == "ok"
                                        and tool_probe_matches("calculator", json.loads(calculator_calls[0]["args"]), tool_args))
                        correct = correct and tool_correct
                    record({**base, "task_id": result.task_id, "session_id": sid, "status": result.status,
                            "mode": result.mode, "truth": truth, "correct": correct,
                            "tool_call_correct": tool_correct, "expected_tool_args": tool_args,
                            "answer_preview": result.answer[:250], "input_tokens": input_tokens, "input_tokens_exact": exact,
                            "max_observed_prompt_tokens": max(actual, default=None),
                            "observed_prompt_tokens": sum(actual) if actual else None,
                            "generated_tokens": sum(generated) if len(generated)==len(calls) and calls else None,
                            "inference_calls": len(calls), "tool_calls": len(tools),
                            "verification": result.verification_outcome, "wall_s": time.perf_counter()-start,
                            "calls": calls})
                except Exception as e:
                    record({**base, "status": "execution_error", "correct": None, "error": str(e)[:500],
                            "input_tokens": input_tokens, "input_tokens_exact": exact,
                            "wall_s": time.perf_counter()-start, "session_id": sid})
    (out_dir / "agent_context_bench.json").write_text(json.dumps(rows, indent=2, default=str), encoding="utf-8")
    lines = ["| Target | Kind | Depth | Input tokens | Max observed prompt | Correct | Status | Wall s |",
             "|---:|---|---:|---:|---:|---|---|---:|"]
    for r in rows:
        lines.append(f"| {r['target_tokens']} | {r['kind']} | {r['depth']} | {r.get('input_tokens','-')} | "
                     f"{r.get('max_observed_prompt_tokens','-')} | {r['correct']} | {r['status']} | {r.get('wall_s',0):.2f} |")
    (out_dir / "agent_context_bench.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return rows
