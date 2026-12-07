"""Live acceptance demonstrations that are evaluation-science runs (spec 17 A, C, G, H and 21.7 multi-agent comparison).

    python -m acceptance.eval_acceptance A  --config harness.json --out reports/acc-A --trials 5
    python -m acceptance.eval_acceptance C  --config harness.json --out reports/acc-C --lengths 16384,65536
    python -m acceptance.eval_acceptance G  --config harness.json --out reports/acc-G
    python -m acceptance.eval_acceptance H  --config harness.json --out reports/acc-H --trials 5
    python -m acceptance.eval_acceptance MA --config harness.json --out reports/acc-MA --trials 3

Each stage writes acceptance-<stage>.json (criteria with the raw measurements behind them) plus the underlying suite output
(results.jsonl, results.csv, summary.json, report.md). A stage never reports success on its own authority: `criteria` states what
was measured against which threshold, and `semantic_acceptance` stays "operator review required". Needs a live model; never uses
a scripted backend. Exit code 0 = ran to completion, 2 = blocked (model/sandbox unavailable), not a statement about acceptance.
"""
from __future__ import annotations

import argparse
import dataclasses
import json
import sys
import time
from pathlib import Path

from harness.config import Config
from harness.eval_suite.runner import RunConfig, run_suite

REASONING_CATEGORIES = ["mathematical_reasoning", "formal_logic", "constraint_satisfaction", "counterfactual_reasoning",
                        "sequential_state_tracking", "combinatorial_search", "multi_step_planning", "misleading_evidence",
                        "insufficient_information", "instruction_following", "objective_preservation"]
SIMPLE_QUESTIONS = ["Hello", "What is 2 + 2?", "What is the capital of France?", "Say 'ready' and nothing else.",
                    "Spell the word 'cat' backwards.", "Which is larger, 9 or 12?", "What colour is the sky on a clear day?",
                    "Convert 100 centimetres to metres.", "Is water wet? Answer yes or no and one short reason.",
                    "What day comes after Tuesday?"]
EXPENSIVE_PURPOSES = {"plan", "review", "contract", "dag", "verify", "summary"}


def open_harness(a, out: Path):
    from harness.orchestrator import Harness
    from harness.permissions import deny_all
    cfg = Config.load(a.config)
    cfg.workspace, cfg.data_dir = str(out / "workspace"), str(out / "state")
    cfg.acceptance_manifest = ""
    cfg.policy.update(exec_unsandboxed="deny", external="deny", shell="deny", overwrite="allow")
    cfg.interop = {}
    return Harness(cfg, approver=deny_all)


def suite(a, out, conditions, categories, arms=("unrestricted",), splits=("dev",), **kw):
    h = open_harness(a, out)
    try:
        rc = RunConfig(conditions=conditions, arms=list(arms), trials=a.trials, seed=a.seed, compute_tokens=a.compute_tokens,
                       splits=tuple(splits), categories=categories, allow_heldout="heldout" in splits and a.allow_heldout,
                       allow_unenforced=a.allow_unenforced, allow_same_model_grader=a.allow_same_model_grader, **kw)
        return run_suite(h, out, rc, log=lambda s: print(s, flush=True)), h.cfg.model
    finally:
        h.close()


def _g(summary, key, cond):
    return summary["groups"][key]["by_condition"][cond]


def stage_a(a, out):
    summary, _ = suite(a, out, ["raw", "tools_verify", "full"], REASONING_CATEGORIES, arms=a.arms.split(","))
    crit = {}
    for key, g in summary["groups"].items():
        raw, full = g["by_condition"].get("raw"), g["by_condition"].get("full")
        if not raw or not full:
            continue
        cmpd = g["paired_vs_baseline"].get("full")
        crit[key] = {"accuracy_raw": raw["accuracy"], "accuracy_full": full["accuracy"],
                     "paired_full_vs_raw": cmpd, "constraint_violations_per_trial": [raw["constraint_violations_per_trial"],
                                                                                    full["constraint_violations_per_trial"]],
                     "false_success_rate": [raw["false_success"]["rate"], full["false_success"]["rate"]],
                     "generated_tokens_per_trial": [raw["tokens"]["generated_mean"], full["tokens"]["generated_mean"]]}
    return {"claim": "full harness vs raw model on difficult reasoning tasks (correctness, constraint adherence, false-success)",
            "criteria_measurements": crit}


def stage_h(a, out):
    summary, _ = suite(a, out, ["raw", "tools_verify", "full"], ["objective_preservation", "instruction_following"],
                       arms=a.arms.split(","))
    crit = {k: {c: {"silent_constraint_drop": v["silent_constraint_drop"], "constraint_violations_per_trial": v["constraint_violations_per_trial"],
                    "accuracy": v["accuracy"]} for c, v in g["by_condition"].items()} for k, g in summary["groups"].items()}
    return {"claim": "difficult explicit constraints are not silently discarded for a superficial success", "criteria_measurements": crit}


def stage_ma(a, out):
    summary, _ = suite(a, out, ["full", "multi_agent"], a.categories.split(",") if a.categories else None, arms=a.arms.split(","))
    crit = {k: {"paired_multi_agent_vs_full": g["paired_vs_baseline"].get("multi_agent"),
                "per_condition": {c: {"accuracy": v["accuracy"], "wall_s_mean": v["wall_s"]["mean"], "generated_tokens_mean": v["tokens"]["generated_mean"],
                                      "peak_system_ram_gb": v["peak_system_ram_gb"], "peak_vram_mb": v["peak_vram_mb"], "graded": v["graded"],
                                      "trials": v["trials"]} for c, v in g["by_condition"].items()}}
            for k, g in summary["groups"].items()}
    return {"claim": "single-agent vs multi-agent: accuracy, latency, tokens, memory, completion (spec 21.7)", "criteria_measurements": crit}


def stage_c(a, out):
    from harness.evals import run_context_bench
    summary, _ = suite(a, out / "suite", ["raw", "full"], ["long_context_retrieval", "long_context_reasoning"])
    h = open_harness(a, out / "bench")
    try:
        rows = run_context_bench(h, [int(x) for x in a.lengths.split(",")], [0.1, 0.5, 0.9], out / "bench", log=lambda s: None)
    finally:
        h.close()
    cached = [r for r in rows if r.get("followup_ttft_s") and r.get("ttft_s")]
    reuse = [r["followup_ttft_s"] / r["ttft_s"] for r in cached if r["ttft_s"]]
    return {"claim": "substantial accumulated context: preservation, cache reuse, tool calling, performance",
            "criteria_measurements": {"suite": {k: {c: {"accuracy": v["accuracy"], "tool_call_success": v["tool_call_success"], "wall_s_mean": v["wall_s"]["mean"]}
                                                      for c, v in g["by_condition"].items()} for k, g in summary["groups"].items()},
                                      "context_bench": {"rows": len(rows), "accuracy_cold": _rate(rows, "correct"), "accuracy_followup": _rate(rows, "followup_correct"),
                                                        "followup_ttft_over_cold_ttft_median": sorted(reuse)[len(reuse) // 2] if reuse else None,
                                                        "note": "ratio well below 1 indicates prefix/cache reuse; backend must report TTFT"}}}


def _rate(rows, key):
    v = [r[key] for r in rows if r.get(key) is not None]
    return {"k": sum(bool(x) for x in v), "n": len(v)}


def stage_g(a, out):
    """Simple questions must not trigger planning, review, contracts, DAGs or verification loops."""
    h = open_harness(a, out)
    rows = []
    try:
        caps = h.probe()
        if not caps.reachable or not caps.model_present:
            return {"status": "blocked", "reason": "no reachable advertised model"}
        for q in SIMPLE_QUESTIONS:
            for rep in range(a.trials):
                t0 = time.perf_counter()
                o = h.ask(h.store.new_session("g"), q, history=[])
                runs = h.store.last_runs(n=1000, task_id=o.task_id)
                purposes = sorted({r["purpose"] for r in runs})
                rows.append({"question": q, "rep": rep, "mode": o.mode, "status": o.status, "requests": len(runs), "purposes": purposes,
                             "expensive_purposes": sorted(set(purposes) & EXPENSIVE_PURPOSES), "generated_tokens": sum(r["completion_tokens"] or 0 for r in runs),
                             "seconds": round(time.perf_counter() - t0, 2), "answer": o.answer[:300]})
    finally:
        h.close()
    (out / "results.jsonl").write_text("\n".join(json.dumps(r) for r in rows), encoding="utf-8")
    bad = [r for r in rows if r["expensive_purposes"] or r["requests"] > 2 or r["mode"] not in ("chat", "standard")]
    return {"claim": "straightforward questions avoid planning, multi-agent review and verification loops",
            "criteria": {"threshold": "mode in {chat, standard}, <= 2 inference requests, no plan/review/contract/dag/verify/summary request",
                         "trials": len(rows), "violations": len(bad), "violating_trials": bad[:10],
                         "mean_requests": sum(r["requests"] for r in rows) / max(1, len(rows)),
                         "mean_seconds": sum(r["seconds"] for r in rows) / max(1, len(rows))}, "raw": rows}


STAGES = {"A": stage_a, "C": stage_c, "G": stage_g, "H": stage_h, "MA": stage_ma}


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("stage", choices=list(STAGES))
    p.add_argument("--config", required=True)
    p.add_argument("--out", required=True)
    p.add_argument("--trials", type=int, default=3)
    p.add_argument("--seed", type=int, default=2026)
    p.add_argument("--arms", default="unrestricted,fixed")
    p.add_argument("--compute-tokens", type=int, default=8192)
    p.add_argument("--lengths", default="16384,65536,131072")
    p.add_argument("--categories", default=None)
    p.add_argument("--allow-heldout", action="store_true")
    p.add_argument("--allow-unenforced", action="store_true")
    p.add_argument("--allow-same-model-grader", action="store_true")
    a = p.parse_args(argv)
    out = Path(a.out).resolve()
    out.mkdir(parents=True, exist_ok=True)
    started = time.time()
    try:
        body = STAGES[a.stage](a, out)
        status = body.pop("status", "executed")
    except (RuntimeError, ValueError) as e:
        body, status = {"reason": str(e)}, "blocked"
    result = {"stage": a.stage, "status": status, "started": started, "seconds": round(time.time() - started, 1),
              "semantic_acceptance": "operator review required; these are measurements, not a verdict", **body}
    (out / f"acceptance-{a.stage}.json").write_text(json.dumps(result, indent=2, default=str), encoding="utf-8")
    print(json.dumps({k: result[k] for k in ("stage", "status", "seconds")}))
    return 0 if status == "executed" else 2


if __name__ == "__main__":
    sys.exit(main())
