"""Aggregation and reporting. Every table keeps denominators and intervals; dev and held-out splits and the two compute
arms are never pooled; there is deliberately no single aggregate score."""
from __future__ import annotations

import csv
import json
from pathlib import Path

from .. import stats

NESTED = ("requirements", "constraints", "tool_status_counts", "telemetry", "grade_detail")


def _div(a, b):
    return a / b if b else None


def aggregate(rows: list[dict]) -> dict:
    graded = [r for r in rows if r.get("correct") is not None]
    n, k = len(graded), sum(1 for r in graded if r["correct"])
    wrong = [r for r in graded if not r["correct"]]
    out: dict = {"trials": len(rows), "graded": n, "ungraded": len(rows) - n, "correct": k,
                 "accuracy": _div(k, n), "accuracy_ci95": stats.wilson(k, n) if n else None}
    by_task: dict = {}
    for r in graded:
        by_task.setdefault(r["task_id"], []).append(1.0 if r["correct"] else 0.0)
    task_means = [sum(v) / len(v) for v in by_task.values()]
    out["accuracy_task_clustered_ci95"] = stats.bootstrap_ci(task_means) if task_means else None
    partial = [r["partial"] for r in rows if r.get("partial") is not None]
    ptask: dict = {}
    for r in rows:
        if r.get("partial") is not None:
            ptask.setdefault(r["task_id"], []).append(r["partial"])
    out["partial_completion"] = stats.mean(partial)
    out["partial_completion_ci95"] = stats.bootstrap_ci([sum(v) / len(v) for v in ptask.values()]) if ptask else None
    rp = sum(r.get("req_passed") or 0 for r in rows)
    rt = sum(r.get("req_total") or 0 for r in rows)
    out["requirement_satisfaction"] = _div(rp, rt)
    out["requirements"] = {"passed": rp, "total": rt}
    cons = [r for r in rows if r.get("constraints_total")]
    out["constraint_violations_per_trial"] = stats.mean([r["constraint_violations"] for r in cons])
    out["trials_with_any_violation"] = {"k": sum(1 for r in cons if r["constraint_violations"]), "n": len(cons)}
    pres = [r for r in graded if r.get("silent_drop") is not None]
    out["silent_constraint_drop"] = {"k": sum(1 for r in pres if r["silent_drop"]), "n": len(pres)}
    fs = sum(1 for r in graded if r.get("false_success"))
    out["false_success"] = {"k": fs, "n_graded": n, "rate": _div(fs, n), "given_wrong": _div(fs, len(wrong)),
                            "ci95": stats.wilson(fs, n) if n else None}
    accepted = [r for r in graded if r.get("claimed_verified")]
    iva = sum(1 for r in accepted if not r["correct"])
    out["incorrect_verifier_acceptance"] = {"k": iva, "n_accepted": len(accepted), "rate": _div(iva, len(accepted))}
    right = [r for r in graded if r["correct"]]
    car = sum(1 for r in right if r.get("verifier_rejected"))
    out["correct_answer_rejection"] = {"k": car, "n_correct": len(right), "rate": _div(car, len(right))}
    rep = [r for r in graded if (r.get("repairs") or 0) > 0]
    out["repair_success"] = {"k": sum(1 for r in rep if r["correct"]), "n": len(rep),
                             "rate": _div(sum(1 for r in rep if r["correct"]), len(rep))}
    calls = sum(r.get("tool_calls_total") or 0 for r in rows)
    ok = sum(r.get("tool_calls_ok") or 0 for r in rows)
    out["tool_call_success"] = {"k": ok, "n": calls, "rate": _div(ok, calls)}
    gen = [r.get("generated_tokens") or 0 for r in rows]
    inp = [r.get("input_tokens") or 0 for r in rows]
    reason = [r["reasoning_tokens"] for r in rows if r.get("reasoning_tokens") is not None]
    out["tokens"] = {"generated_total": sum(gen), "input_total": sum(inp), "generated_mean": stats.mean(gen),
                     "input_mean": stats.mean(inp), "reasoning_total_observed": sum(reason) if reason else None,
                     "reasoning_observed_in_trials": len(reason),
                     "usage_complete_fraction": _div(sum(1 for r in rows if r.get("usage_complete")), len(rows))}
    out["inference_requests_mean"] = stats.mean([r.get("inference_requests") or 0 for r in rows])
    out["tool_calls_mean"] = stats.mean([r.get("tool_calls_total") or 0 for r in rows])
    secs = [r["wall_s"] for r in rows if r.get("wall_s") is not None]
    out["wall_s"] = {"mean": stats.mean(secs), "total": sum(secs),
                     "ci95": stats.bootstrap_ci(secs) if len(secs) > 1 else None}
    g = [r["telemetry"].get("gpu_time_s_est") for r in rows if r.get("telemetry")]
    g = [x for x in g if x is not None]
    out["gpu_time_s_est_total"] = sum(g) if g else None

    def peak(key):
        v = [r["telemetry"].get(key) for r in rows if r.get("telemetry")]
        v = [x for x in v if x is not None]
        return max(v) if v else None
    out["peak_vram_mb"] = peak("peak_vram_mb")
    out["peak_system_ram_gb"] = peak("peak_system_ram_gb")
    out["peak_process_rss_mb"] = peak("peak_process_rss_mb")
    gen_graded = sum(r.get("generated_tokens") or 0 for r in graded)
    out["accuracy_per_1k_generated_tokens"] = _div(k, gen_graded / 1000) if gen_graded else None
    sec_graded = sum(r.get("wall_s") or 0 for r in graded)
    out["accuracy_per_second"] = _div(k, sec_graded)
    out["grading_status_counts"] = {s: sum(1 for r in rows if r.get("grading_status") == s)
                                    for s in sorted({r.get("grading_status") for r in rows})}
    out["compute_budget_violations"] = sum(1 for r in rows if r.get("compute_budget_exceeded"))
    out["ablation_unenforced"] = sorted({f for r in rows for f in (r.get("unenforced_flags") or [])})
    return out


def compare(rows: list[dict], base: str, other: str) -> dict:
    def index(c):
        return {(r["task_id"], r["trial"]): r for r in rows if r["condition"] == c and r.get("correct") is not None}
    a, b = index(base), index(other)
    keys = sorted(set(a) & set(b))
    res = stats.paired_binary([bool(a[x]["correct"]) for x in keys], [bool(b[x]["correct"]) for x in keys])
    tasks = sorted({t for t, _ in keys})

    def tm(idx, t):
        v = [1.0 if idx[x]["correct"] else 0.0 for x in keys if x[0] == t]
        return sum(v) / len(v)
    res["accuracy_diff_task_clustered"] = stats.paired_bootstrap_diff([tm(a, t) for t in tasks], [tm(b, t) for t in tasks]) if tasks else None
    ga = sum(a[x].get("generated_tokens") or 0 for x in keys)
    gb = sum(b[x].get("generated_tokens") or 0 for x in keys)
    res["generated_token_ratio"] = _div(gb, ga)
    sa = sum(a[x].get("wall_s") or 0 for x in keys)
    sb = sum(b[x].get("wall_s") or 0 for x in keys)
    res["wall_time_ratio"] = _div(sb, sa)
    res["baseline"], res["condition"] = base, other
    return res


def build_summary(rows: list[dict], manifest: dict, baseline: str = "raw") -> dict:
    groups: dict = {}
    for r in rows:
        groups.setdefault((r["split"], r["arm"]), []).append(r)
    conds = list(manifest.get("conditions", sorted({r["condition"] for r in rows})))
    summary = {"manifest": manifest, "groups": {}, "note": "No single aggregate score is produced; dev and heldout are never pooled."}
    for (split, arm), grp in sorted(groups.items()):
        key = f"{split}/{arm}"
        present = [c for c in conds if any(r["condition"] == c for r in grp)]
        cats = sorted({r["category"] for r in grp})
        entry = {"by_condition": {c: aggregate([r for r in grp if r["condition"] == c]) for c in present},
                 "by_category": {cat: {c: aggregate([r for r in grp if r["condition"] == c and r["category"] == cat])
                                       for c in present} for cat in cats}}
        base = baseline if baseline in present else (present[0] if present else None)
        entry["paired_vs_baseline"] = {c: compare(grp, base, c) for c in present if c != base} if base else {}
        entry["baseline"] = base
        summary["groups"][key] = entry
    return summary


def _pct(x):
    return "n/a" if x is None else f"{100 * x:.0f}%"


def _ci(ci):
    return "n/a" if not ci else f"{100 * ci[0]:.0f}-{100 * ci[1]:.0f}%"


def _f(x, d=1):
    return "n/a" if x is None else f"{x:,.{d}f}"


def _frac(d):
    return f"{d['k']}/{d.get('n', d.get('n_graded', d.get('n_accepted', d.get('n_correct', 0))))}"


def render_markdown(summary: dict) -> str:
    m = summary["manifest"]
    L = ["# Evaluation report", "",
         f"Run `{m.get('run_id', '?')}` | model `{m.get('model_id', '?')}` | backend `{m.get('backend', '?')}` {m.get('engine_version', '')} | "
         f"harness {m.get('harness_version', '?')} | prompts `{m.get('prompt_version', '?')}` | suite v{m.get('suite_version', '?')} "
         f"`{m.get('suite_fingerprint', '?')}`", "",
         f"Sampling: {json.dumps(m.get('sampling', {}))} | context {m.get('effective_context', '?')} | seed {m.get('seed', '?')} | "
         f"trials per task {m.get('trials', '?')} | fixed-compute budget {m.get('compute_tokens', 'n/a')} generated tokens", "",
         "> Dev and held-out results, and the fixed-compute and unrestricted arms, are reported separately. There is no single aggregate score; "
         "every rate carries its denominator. Intervals: Wilson (proportions), percentile bootstrap (means, resampling tasks).", ""]
    if m.get("skipped_tasks"):
        L += ["Skipped tasks (not run, so no GPU time wasted):", ""] + [f"- `{k}`: {v}" for k, v in m["skipped_tasks"].items()] + [""]
    for key, g in summary["groups"].items():
        L += [f"## {key}", "", "### Per condition", "",
              "| condition | graded/trials | accuracy | 95% CI | partial | req. satisfaction | violations/trial | silent drops | false-success | "
              "incorrect verifier accept | correct rejected | repair success | tool-call success |", "|" + "---|" * 13]
        for c, a in g["by_condition"].items():
            flag = " (ablation NOT ENFORCED)" if a["ablation_unenforced"] else ""
            L.append(f"| {c}{flag} | {a['graded']}/{a['trials']} | {_pct(a['accuracy'])} | {_ci(a['accuracy_ci95'])} | {_pct(a['partial_completion'])} | "
                     f"{_pct(a['requirement_satisfaction'])} | {_f(a['constraint_violations_per_trial'], 2)} | {_frac(a['silent_constraint_drop'])} | "
                     f"{_frac(a['false_success'])} ({_pct(a['false_success']['rate'])}) | {_frac(a['incorrect_verifier_acceptance'])} | "
                     f"{_frac(a['correct_answer_rejection'])} | {_frac(a['repair_success'])} | {_frac(a['tool_call_success'])} |")
        L += ["", "### Cost and resources", "",
              "| condition | input tok/trial | generated tok/trial | reasoning tok (observed) | requests/trial | tool calls/trial | wall s/trial | "
              "GPU s (est. total) | peak VRAM MB | peak RAM GB | peak proc RSS MB | acc per 1k gen tok | acc per second | usage complete |", "|" + "---|" * 14]
        for c, a in g["by_condition"].items():
            t = a["tokens"]
            L.append(f"| {c} | {_f(t['input_mean'], 0)} | {_f(t['generated_mean'], 0)} | {_f(t['reasoning_total_observed'], 0)} ({t['reasoning_observed_in_trials']} trials) | "
                     f"{_f(a['inference_requests_mean'], 1)} | {_f(a['tool_calls_mean'], 1)} | {_f(a['wall_s']['mean'], 1)} | {_f(a['gpu_time_s_est_total'], 1)} | "
                     f"{_f(a['peak_vram_mb'], 0)} | {_f(a['peak_system_ram_gb'], 1)} | {_f(a['peak_process_rss_mb'], 0)} | "
                     f"{_f(a['accuracy_per_1k_generated_tokens'], 3)} | {_f(a['accuracy_per_second'], 4)} | {_pct(t['usage_complete_fraction'])} |")
        conds = list(g["by_condition"])
        L += ["", "### Per category (correct/graded)", "", "| category | " + " | ".join(conds) + " |", "|" + "---|" * (len(conds) + 1)]
        for cat, cells in g["by_category"].items():
            L.append(f"| {cat} | " + " | ".join(f"{cells[c]['correct']}/{cells[c]['graded']}" + ("" if not cells[c]["ungraded"] else f" (+{cells[c]['ungraded']} ungraded)")
                                                  for c in conds) + " |")
        if g["paired_vs_baseline"]:
            L += ["", f"### Paired against `{g['baseline']}` (same task and trial; exact McNemar)", "",
                  "| condition | pairs | better | worse | p | accuracy diff (task-clustered, 95% CI) | generated-token ratio | wall-time ratio |", "|" + "---|" * 8]
            for c, p in g["paired_vs_baseline"].items():
                d = p["accuracy_diff_task_clustered"]
                dd = "n/a" if not d else f"{100 * d['mean_diff']:+.1f} pp [{100 * d['ci'][0]:+.1f}, {100 * d['ci'][1]:+.1f}]"
                L.append(f"| {c} | {p['pairs']} | {p['better']} | {p['worse']} | {p['p']:.3f} | {dd} | {_f(p['generated_token_ratio'], 2)} | {_f(p['wall_time_ratio'], 2)} |")
        L.append("")
    L += ["Grading-status counts and the full raw per-trial records (answers, per-requirement and per-constraint results, telemetry) are in "
          "`results.jsonl`; flat metrics in `results.csv`; everything in this report in `summary.json`.", ""]
    return "\n".join(L)


def flatten(row: dict) -> dict:
    return {k: (json.dumps(v, default=str, sort_keys=True) if k in NESTED or isinstance(v, (dict, list)) else v) for k, v in row.items()
            if k not in ("answer",)}


def write_outputs(out_dir: Path, rows: list[dict], manifest: dict, baseline: str = "raw") -> dict:
    summary = build_summary(rows, manifest, baseline)
    (out_dir / "summary.json").write_text(json.dumps(summary, indent=2, default=str), encoding="utf-8")
    (out_dir / "report.md").write_text(render_markdown(summary), encoding="utf-8")
    flat = [flatten(r) for r in rows]
    fields = sorted({k for r in flat for k in r})
    with open(out_dir / "results.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        w.writerows(flat)
    return summary


def load_rows(out_dir: Path) -> list[dict]:
    p = Path(out_dir) / "results.jsonl"
    rows = []
    if p.exists():
        for line in p.read_text(encoding="utf-8").splitlines():
            if line.strip():
                try:
                    rows.append(json.loads(line))
                except ValueError:
                    continue            # a torn final line from an interrupted run is ignored, not fatal
    return rows
