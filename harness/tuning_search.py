"""Bounded managed-engine search; recommendations are never applied automatically.

Coordinates come from an explicit operator-approved search space. Each candidate
uses the same model package, matched deterministic workloads, and independent
server launches. Screening is followed by fresh, repeated confirmation.
"""
from __future__ import annotations

import copy
import hashlib
import json
import math
import random
import statistics
import time
from pathlib import Path

from .autotune import PROFILES, classify_option, identity, _wait_ram
from .bench import WORKLOADS, build_items, run_items, summarize
from .hardware import ResourceMonitor, ram_bytes

# These are candidates, not assumptions about supported values. The installed
# engine's flag inventory and real startup are the authority.
DEFAULT_SPACE = {
    "max-running": [1, 2, 4], "spec": [0, 4, 8],
    "prompt-cache": [2, 6, 12], "conversation-cache-mib": [1024, 4096],
    "vram-reserve-mib": [512, 1024], "pool-workers": [2, 4, 8],
    "suffix-draft": [0, 4], "checkpoint-pool-mib": [1024, 4096],
}
RESERVED = {"host", "bind", "address", "port", "model", "config", "python"}


def filter_space(space, flags, *, allow_behavior_changes=False):
    if not isinstance(space, dict) or len(space) > 64:
        raise ValueError("search space must be an object with at most 64 coordinates")
    accepted, skipped = {}, []
    for key, values in space.items():
        if not isinstance(key, str) or key.startswith("--") or key in RESERVED:
            raise ValueError(f"invalid or reserved search coordinate: {key}")
        label = classify_option(key)
        if "--" + key not in flags or label == "unclassified" or (label == "behavior-changing" and not allow_behavior_changes):
            skipped.append({"option": key, "reason": "not advertised or not authorized", "classification": label})
            continue
        if not isinstance(values, list) or not 1 <= len(values) <= 32 or any(
            not isinstance(v, (str, int, float, bool)) or isinstance(v, float) and not math.isfinite(v)
            or isinstance(v, str) and (len(v) > 256 or v.startswith("--")) for v in values
        ):
            raise ValueError(f"invalid candidate values: {key}")
        accepted[key] = list(dict.fromkeys(values))
    return accepted, skipped


def _key(options):
    return json.dumps(options, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _rows(entry):
    return entry.get("rows") or []


def _quality(entry, reference):
    """Compare matched trials individually, not just aggregate accuracy.

    A baseline-unavailable workload stays an explicit blocker; a candidate
    cannot gain rank by silently dropping a difficult or unsupported workload.
    """
    if entry.get("error") or entry.get("startup_failures") or entry.get("stop_error"):
        return False, "launch, execution or cleanup was not stable"
    rows = _rows(entry)
    keys = [(r.get("kind"), r.get("id"), r.get("rep")) for r in rows]
    if not rows or len(set(keys)) != len(rows):
        return False, "empty or duplicate benchmark rows"
    if any(r.get("correct") is None or r.get("error") or r.get("finish_reason") in ("length", "cancelled") for r in rows):
        return False, "unavailable, failed or incomplete workload"
    if any(not isinstance(r.get("seconds"), (int, float)) or not math.isfinite(r["seconds"]) or r["seconds"] <= 0 for r in rows):
        return False, "missing or invalid timing"
    if reference is not None:
        base = {(r["kind"], r["id"], r["rep"]): r for r in _rows(reference)}
        if set(keys) != set(base):
            return False, "unmatched workload rows"
        if any(base[k]["correct"] is True and r["correct"] is not True for k, r in zip(keys, rows)):
            return False, "a baseline-correct task regressed"
    return True, "matched tasks passed stability and non-regression screen"


def objective(entry, profile):
    rows = _rows(entry)
    latency = statistics.median(r["seconds"] for r in rows)
    def med(key, items=rows):
        vals = [r[key] for r in items if isinstance(r.get(key), (int, float)) and math.isfinite(r[key]) and r[key] > 0]
        return statistics.median(vals) if vals else None
    if profile == "responsiveness":
        return med("ttft_s")
    if profile == "generation":
        v = med("decode_tps")
        return -v if v is not None else None
    if profile == "memory":
        ram = entry.get("resources", {}).get("sampled_peak_ram_gb")
        gpu = [g.get("sampled_peak_vram_mb") for g in entry.get("resources", {}).get("gpus", [])]
        # Unified memory systems must not double count memory.
        return ram if isinstance(ram, (int,float)) and math.isfinite(ram) and ram > 0 else None
    if profile in ("coding", "context"):
        kind = "coding" if profile == "coding" else "long_context"
        group = [r for r in rows if r["kind"] == kind]
        return statistics.median(r["seconds"] for r in group) if group else None
    if profile == "reasoning":
        group = [r for r in rows if r["kind"] == "mathematics"]
        return -sum(r["correct"] is True for r in group) / len(group) if group else None
    return latency


def search(base, space, evaluate, *, profile="balanced", max_trials=16, rounds=2,
           confirmation_runs=2, seed=2026, log=lambda *a: None, record=lambda *a: None):
    """evaluate(options, seed, repeats) -> entry; every call spends one launch budget.

    Reserve the confirmation budget before exploring. A winner must beat the
    fresh baseline on every confirmation run. No launch is retried invisibly.
    """
    if profile not in PROFILES or not 1 <= rounds <= 20 or not 2 <= confirmation_runs <= 10:
        raise ValueError("invalid profile, rounds or confirmation_runs")
    if not 1 + 2 * confirmation_runs <= max_trials <= 1000:
        raise ValueError("trial budget must include baseline and paired confirmation launches")
    entries, screened = [], {}
    def trial(opts, trial_seed, phase, reference=None):
        if len(entries) >= max_trials:
            raise RuntimeError("trial budget exhausted")
        try:
            entry = evaluate(dict(opts), trial_seed, 1)
            if not isinstance(entry, dict):
                raise TypeError("candidate evaluator did not return an object")
        except Exception as exc:
            entry = {"error": f"{type(exc).__name__}: {exc}"[:500]}
        eligible, reason = _quality(entry, reference)
        metric = objective(entry, profile) if eligible else None
        if eligible and metric is None:
            eligible, reason = False, "profile metric unavailable"
        row = {"trial": len(entries)+1, "phase": phase, "seed": trial_seed,
               "options": dict(opts), "eligible": eligible, "reason": reason,
               "objective": metric, "evidence": entry}
        entries.append(row)
        record(row)
        log(f"{phase} launch {len(entries)}/{max_trials}: {reason}; objective={metric}")
        return row
    baseline = trial(base, seed, "baseline")
    if not baseline["eligible"]:
        return {"status":"baseline_unavailable","recommendation":None,"trials":entries}
    incumbent = baseline
    screened[_key(base)] = baseline
    screening_cap = max_trials - 2 * confirmation_runs
    for round_ in range(rounds):
        old = _key(incumbent["options"])
        coordinates = list(space)
        random.Random(seed+round_).shuffle(coordinates)
        for coordinate in coordinates:
            options = dict(incumbent["options"])
            for value in space[coordinate]:
                if len(entries) >= screening_cap:
                    break
                proposal = {**options, coordinate:value}
                k = _key(proposal)
                if k not in screened:
                    screened[k] = trial(proposal, seed, "screen", baseline["evidence"])
                row = screened[k]
                if row["eligible"] and row["objective"] < incumbent["objective"]:
                    incumbent = row
            if len(entries) >= screening_cap:
                break
        if _key(incumbent["options"]) == old or len(entries) >= screening_cap:
            break
    if incumbent is baseline:
        return {"status":"no_screened_improvement","recommendation":None,"trials":entries}
    comparisons = []
    for i in range(confirmation_runs):
        s = seed + 100_000 + i
        # Counterbalance launch order. Candidate validation always uses the
        # matched baseline, regardless of which was measured first.
        if i % 2:
            c = trial(incumbent["options"], s, "confirm_candidate")
            b = trial(base, s, "confirm_baseline")
        else:
            b = trial(base, s, "confirm_baseline")
            c = trial(incumbent["options"], s, "confirm_candidate", b["evidence"])
        ok, why = _quality(c["evidence"], b["evidence"]) if b["eligible"] else (False, "fresh baseline failed")
        win = bool(ok and c["eligible"] and c["objective"] < b["objective"])
        comparisons.append({"seed":s,"baseline_trial":b["trial"],"candidate_trial":c["trial"],
                            "baseline_objective":b["objective"],"candidate_objective":c["objective"],
                            "confirmed":win,"reason":why if not ok else "strict improvement" if win else "no strict improvement"})
    passed = all(r["confirmed"] for r in comparisons)
    return {"status":"confirmed_screening_improvement" if passed else "confirmation_failed",
            "recommendation":dict(incumbent["options"]) if passed else None,
            "screened_winner":incumbent["options"],"comparisons":comparisons,"trials":entries}


def run_search(cfg, out, *, space=None, profile="balanced", max_trials=16, rounds=2,
               confirmation_runs=2, seed=2026, workloads=None, long_chars=70000,
               allow_behavior_changes=False, log=print):
    from .basalt_backend import BasaltAdapter
    if cfg.backend != "basalt" or not cfg.basalt.get("model_path") or cfg.basalt.get("config_path") or cfg.basalt.get("launch_argv"):
        raise ValueError("search requires native managed Basalt with an explicit local model_path and no launch_argv/config_path")
    if not 1 <= long_chars <= 4_000_000:
        raise ValueError("invalid long_chars")
    selected = tuple(workloads or WORKLOADS)
    if not selected or any(k not in WORKLOADS for k in selected):
        raise ValueError("unknown benchmark workload")
    if profile in ("coding","context","reasoning") and {"coding":"coding","context":"long_context","reasoning":"mathematics"}[profile] not in selected:
        raise ValueError("selected profile requires its corresponding workload")
    model_identity = identity(cfg, {})
    if not model_identity["local_package_sha256"]:
        raise ValueError("model package identity must be locally verifiable")
    adapter = BasaltAdapter(cfg)
    info = adapter.inspect_installation()
    flags = set(info.get("flags", []))
    coordinates, skipped = filter_space(DEFAULT_SPACE if space is None else space, flags, allow_behavior_changes=allow_behavior_changes)
    base = {str(k).removeprefix("--"):v for k,v in cfg.basalt.get("engine_options",{}).items()}
    base.setdefault("max-context",cfg.num_ctx)
    if any(k in RESERVED for k in base):
        raise ValueError("reserved baseline options")
    # Capacity/feature changes are allowed only if the same benchmark still
    # executes fully. Keep a fixed model and sampling configuration.
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    journal = out / "search_trials.jsonl"
    if journal.exists() or (out/"summary.json").exists():
        raise ValueError("use a fresh search directory")
    manifest = {"profile":profile,"seed":seed,"model":model_identity,"space":coordinates,"skipped":skipped,
                "baseline":base,"max_trials":max_trials,"rounds":rounds,"confirmation_runs":confirmation_runs,
                "workloads":selected,"long_chars":long_chars,"behavior_changes_authorized":allow_behavior_changes}
    (out/"manifest.json").write_text(json.dumps(manifest,indent=2),encoding="utf-8")
    free_before = ram_bytes()[1] or 0
    def evaluate(options, trial_seed, repeats):
        if identity(cfg,{})["local_package_sha256"] != model_identity["local_package_sha256"]:
            raise RuntimeError("model package changed during search")
        c = copy.deepcopy(cfg)
        c.basalt["engine_options"] = options
        c.basalt["auto_start"] = True
        ad = BasaltAdapter(c)
        argv = ad.native_launch_argv(inspection=info)
        ms = ad._make_managed(argv)
        entry = {"options":options,"argv":argv}
        try:
            _wait_ram(free_before, log)
            start = time.monotonic()
            ms.start()
            entry["startup_s"] = time.monotonic()-start
            ad._managed = ms
            caps = ad.probe()
            if not caps.reachable or not caps.model_present:
                raise RuntimeError("managed model not available")
            entry["server_version"] = caps.version
            ad.chat([{"role":"user","content":"Reply ready."}],max_tokens=16,think=False)
            with ResourceMonitor(1.0) as monitor:
                entry["rows"] = run_items(ad,build_items(trial_seed,long_chars,which=selected),repeats=repeats,log=log)
            entry["resources"] = monitor.summary()
            entry["summary"] = summarize(entry["rows"])
        except Exception as exc:
            entry["error"] = f"{type(exc).__name__}: {exc}"[:500]
        finally:
            try:
                entry["stop"] = ms.stop()
            except Exception as exc:
                entry["stop_error"] = str(exc)[:500]
            ad._managed = None
        return entry
    def record(row):
        with journal.open("a",encoding="utf-8") as f:
            f.write(json.dumps(row,default=str)+"\n")
    result = search(base,coordinates,evaluate,profile=profile,max_trials=max_trials,rounds=rounds,
                    confirmation_runs=confirmation_runs,seed=seed,log=log,record=record)
    result["manifest"] = manifest
    result["note"] = "Matched small-sample screening; not a guarantee of general quality, optimality or long-term stability. No configuration was applied."
    (out/"summary.json").write_text(json.dumps(result,indent=2,default=str),encoding="utf-8")
    return result
