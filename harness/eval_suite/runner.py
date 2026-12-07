"""Suite runner: conditions x arms x trials over the task suite, serialized by default, resumable, fully recorded.

Per trial a fresh workspace, database and session are used (as in evals.run_eval); expected answers never enter a
model-visible directory or prompt; code is graded only through harness.sandbox with a strongly isolated provider
(fail closed). Every trial is appended to results.jsonl as one raw record, keyed for resumption.
"""
from __future__ import annotations

import concurrent.futures
import copy
import hashlib
import json
import os
import random
import sys
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from .. import PROMPT_VERSION, __version__
from . import (SUITE_VERSION, CATEGORIES, load_tasks, render_prompt, suite_fingerprint)
from . import conditions as C
from . import graders
from .graders import Grade, GradeContext
from .report import load_rows, write_outputs
from .telemetry import TrialMonitor

SUCCESS_STATUSES = ("completed", "stop")
VERIFIED = "deterministically_verified"
REJECTED = "verification_failed"
EXEC_ERROR_STATUSES = ("execution_error", "cancelled")


@dataclass
class RunConfig:
    conditions: list = field(default_factory=lambda: list(C.BASE_CONDITIONS))
    arms: list = field(default_factory=lambda: ["unrestricted"])
    trials: int = 1
    seed: int = 2026
    compute_tokens: int = 8192                 # fixed-compute arm: generated tokens per task per condition
    splits: tuple = ("dev",)
    categories: list | None = None
    ids: list | None = None
    max_tasks: int | None = None
    parallel: int = 1                          # the GPU is shared: serialized unless explicitly raised
    resume: bool = True
    retry_errors: bool = False
    allow_heldout: bool = False
    allow_unenforced: bool = False
    allow_same_model_grader: bool = False
    run_ungradable: bool = False
    monitor_interval: float = 2.0
    baseline: str = "raw"


def trial_key(task_id, cond, arm, trial) -> str:
    return f"{task_id}|{cond}|{arm}|{trial}"


def validate_run_config(rc: RunConfig) -> None:
    bad = [c for c in rc.conditions if c not in C.CONDITIONS]
    if bad:
        raise ValueError(f"unknown conditions {bad}; valid: {list(C.CONDITIONS)}")
    if not rc.conditions or len(set(rc.conditions)) != len(rc.conditions):
        raise ValueError("conditions must be unique and non-empty")
    badarm = [a for a in rc.arms if a not in C.ARMS]
    if badarm or not rc.arms or len(set(rc.arms)) != len(rc.arms):
        raise ValueError(f"arms must be unique and from {C.ARMS}")
    if rc.trials < 1 or not 1 <= rc.parallel <= 8:
        raise ValueError("trials >= 1 and 1 <= parallel <= 8 required")
    if "fixed" in rc.arms and rc.compute_tokens < 1:
        raise ValueError("compute_tokens must be positive for the fixed-compute arm")


def build_grader_model(h, allow_same_model: bool):
    """The rubric grader runs under its own role: cfg.roles['grader'] (own model/endpoint) if configured. Using the solver's
    model as its own grader is non-independent and only done when explicitly allowed (and recorded)."""
    spec = (h.cfg.roles or {}).get("grader") or {}
    adapter = None
    sampling = copy.deepcopy(h.cfg.sampling)
    sampling.temperature, sampling.max_output_tokens = 0.0, 1024
    kind = "independent"
    if spec.get("model") or spec.get("base_url") or spec.get("backend"):
        from ..adapters import make_adapter
        rcfg = copy.deepcopy(h.cfg)
        rcfg.backend = spec.get("backend", h.cfg.backend)
        rcfg.base_url = spec.get("base_url", h.cfg.base_url)
        rcfg.model = spec.get("model", h.cfg.model)
        rcfg.api_key = spec.get("api_key", h.cfg.api_key)
        adapter = make_adapter(rcfg)
    elif allow_same_model:
        adapter, kind = h.adapter, "same_model_not_independent"
    else:
        return None, None

    def call(prompt: str) -> str:
        res = h.inference_gate.chat(adapter, [{"role": "system", "content": "You are a strict, literal grader. Output only JSON."},
                                              {"role": "user", "content": prompt}], role="reviewer", owner="eval-rubric",
                                    sampling=sampling, think=False, max_tokens=1024)
        return res.content
    return call, kind


def default_visual(h=None):
    try:
        from .. import visual_eval  # type: ignore
        if h is not None and hasattr(visual_eval, "bind_grader"):
            return visual_eval.bind_grader(h)          # config-selected browser provider + optional vision judge
        return getattr(visual_eval, "grade_app", None) or getattr(visual_eval, "evaluate", None)
    except ImportError:
        return None


def plan_skips(tasks, provider_ok: bool, grader_ok: bool, visual_ok: bool, run_ungradable: bool) -> tuple[list, dict]:
    keep, skipped = [], {}
    for t in tasks:
        g = t["grader"]
        reason = None
        if g["type"] == "program" and not provider_ok:
            reason = "code grading needs a verified sandbox with filesystem/network/process/secrets enforced (fail closed)"
        elif g["type"] == "rubric" and not grader_ok:
            reason = "rubric grading needs a separate grader model role (roles.grader)"
        elif g["type"] == "visual" and not visual_ok:
            reason = "harness.visual_eval not available; only static partial credit possible"
        if reason and not run_ungradable:
            skipped[t["id"]] = reason
        else:
            keep.append(t)
    return keep, skipped


def fingerprint_of(manifest: dict) -> str:
    keys = ("model_id", "backend", "engine_version", "sampling", "effective_context", "seed", "harness_version", "prompt_version",
            "suite_version", "suite_fingerprint")
    return hashlib.sha256(json.dumps({k: manifest.get(k) for k in keys}, sort_keys=True, default=str).encode()).hexdigest()[:16]


def run_suite(h, out_dir, rc: RunConfig, *, log=print, cancel: threading.Event | None = None, grader_model=None, visual=None,
              monitor_sampler=None, proc_sampler=None) -> dict:
    cancel = cancel or threading.Event()
    validate_run_config(rc)
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    tasks = load_tasks(rc.splits, rc.categories, rc.ids, allow_heldout=rc.allow_heldout,
                       access_log=out_dir / "heldout_access.jsonl")
    suite_fp = suite_fingerprint(load_tasks(rc.splits, None, None, allow_heldout=rc.allow_heldout, verify=False))
    if rc.max_tasks:
        tasks = tasks[:rc.max_tasks]
    if not tasks:
        raise ValueError("no tasks selected")
    # --- conditions that cannot honestly be run
    unenforced = {c: C.unenforced_flags(c) for c in rc.conditions if C.unenforced_flags(c)}
    if unenforced and not rc.allow_unenforced:
        raise ValueError("ablation flags not honoured by the orchestrator (the condition would silently equal `full`): "
                         f"{unenforced}. Implement the flags or pass allow_unenforced to label the rows.")
    if "multi_agent" in rc.conditions and not hasattr(h, "_multi_agent"):
        raise ValueError("multi_agent condition requested but this harness has no multi-agent runtime")
    caps = h.probe()
    if not caps.reachable or not caps.model_present:
        raise RuntimeError("evaluation requires a reachable advertised model")
    if h.cfg.reviewer_model and h.cfg.reviewer_model != h.cfg.model:
        raise ValueError("paired evaluation requires the same reviewer model ID")
    for name, role in h.cfg.roles.items():
        if name != "grader" and any(role.get(k) and role[k] != getattr(h.cfg, k) for k in ("model", "backend", "base_url")):
            raise ValueError(f"paired evaluation requires the same model/endpoint for role {name}")
    # --- graders / capabilities
    provider = None
    try:
        from ..sandbox import select_grading_provider
        provider = select_grading_provider(h.sandbox)
    except Exception:
        provider = None
    grader_kind = None
    if grader_model is None:
        grader_model, grader_kind = build_grader_model(h, rc.allow_same_model_grader)
    else:
        grader_kind = "injected"
    visual = visual or default_visual(h)
    tasks, skipped = plan_skips(tasks, provider is not None, grader_model is not None, visual is not None, rc.run_ungradable)
    if not tasks:
        raise ValueError(f"every selected task is ungradable here: {skipped}")
    # --- manifest
    manifest = {
        "run_id": uuid.uuid4().hex[:12], "started": time.time(), "harness_version": __version__, "prompt_version": PROMPT_VERSION,
        "suite_version": SUITE_VERSION, "suite_fingerprint": suite_fp, "splits": list(rc.splits),
        "categories": rc.categories, "task_count": len(tasks), "model_id": caps.model, "advertised_models": list(caps.models or []),
        "backend": caps.backend, "engine_version": caps.version, "model_context_length": caps.model_context_length,
        "effective_context": getattr(h.ctx, "num_ctx", None), "configured_context": h.cfg.num_ctx, "reserve_output": h.cfg.reserve_output,
        "sampling": h.cfg.sampling.__dict__ if hasattr(h.cfg.sampling, "__dict__") else dict(h.cfg.sampling), "seed": rc.seed,
        "seed_policy": "trial seed = seed + trial index, identical across conditions; backend support for seeds is not assumed",
        "trials": rc.trials, "conditions": rc.conditions, "arms": rc.arms, "compute_tokens": rc.compute_tokens if "fixed" in rc.arms else None,
        "fixed_compute_policy": "equal generated-token budget per task per condition (ComputeLimit); trials with missing usage are ungraded",
        "parallel": rc.parallel, "condition_specs": {c: C.CONDITIONS[c] for c in rc.conditions},
        "unenforced_ablations": unenforced, "sandbox": h.sandbox.describe() if hasattr(h.sandbox, "describe") else None,
        "code_grading_available": provider is not None, "grader_model": grader_kind, "visual_verifier": visual is not None,
        "skipped_tasks": skipped, "python": sys.version.split()[0], "baseline": rc.baseline,
        "trial_isolation": "fresh workspace, database and session per trial; external/weak execution denied",
    }
    manifest["fingerprint"] = fingerprint_of(manifest)
    mp = out_dir / "manifest.json"
    results = out_dir / "results.jsonl"
    done: dict = {}
    if mp.exists() and results.exists() and rc.resume:
        old = json.loads(mp.read_text(encoding="utf-8"))
        if old.get("fingerprint") != manifest["fingerprint"]:
            raise ValueError("cannot resume: model/sampling/context/suite/seed/versions differ from the original run "
                             f"({old.get('fingerprint')} != {manifest['fingerprint']}); use a new output directory")
        manifest["run_id"], manifest["started"] = old.get("run_id", manifest["run_id"]), old.get("started", manifest["started"])
        for r in load_rows(out_dir):
            if r.get("arm") == "fixed" and r.get("compute_budget") not in (None, rc.compute_tokens):
                raise ValueError("cannot resume: fixed-compute budget differs from the original run")
            if rc.retry_errors and r.get("grading_status") in ("execution_error", "cancelled"):
                continue
            done[r["trial_key"]] = r
    elif results.exists() and not rc.resume:
        raise ValueError("output directory already has results; enable resume or choose a new directory")
    mp.write_text(json.dumps({**manifest, "status": "running"}, indent=2, default=str), encoding="utf-8")

    # --- plan: trial-major, conditions shuffled per (task, trial) with a seeded RNG
    plan = []
    for trial in range(rc.trials):
        for t in tasks:
            for arm in rc.arms:
                order = list(rc.conditions)
                random.Random(f"{rc.seed}:{trial}:{t['id']}:{arm}").shuffle(order)
                for pos, cond in enumerate(order):
                    k = trial_key(t["id"], cond, arm, trial)
                    if k not in done:
                        plan.append((t, cond, arm, trial, pos, k))
    log(f"{len(plan)} trials to run ({len(done)} already complete)")
    lock = threading.Lock()
    gctx_base = dict(provider=provider, grader_model=grader_model, visual=visual)
    rows_new: list = []

    def work(item):
        if cancel.is_set():
            return None
        t, cond, arm, trial, pos, k = item
        row = execute_trial(h, caps, t, cond, arm, trial, rc, cancel, gctx_base, monitor_sampler, proc_sampler)
        row.update(trial_key=k, condition_position=pos, run_id=manifest["run_id"])
        with lock:
            with open(results, "a", encoding="utf-8") as f:
                f.write(json.dumps(row, default=str) + "\n")
            rows_new.append(row)
            log(f"{t['id']:<38} {cond:<20} {arm:<12} t{trial} "
                f"{'UNGRADED' if row['correct'] is None else 'PASS' if row['correct'] else 'FAIL'} {row['wall_s']:.1f}s")
        return row
    if rc.parallel == 1:
        for item in plan:
            if cancel.is_set():
                break
            work(item)
    else:
        with concurrent.futures.ThreadPoolExecutor(max_workers=rc.parallel) as ex:
            list(ex.map(work, plan))
    manifest["finished"] = time.time()
    manifest["status"] = "cancelled" if cancel.is_set() else "completed"
    mp.write_text(json.dumps(manifest, indent=2, default=str), encoding="utf-8")
    rows = load_rows(out_dir)
    return write_outputs(out_dir, rows, manifest, rc.baseline)


# ------------------------------------------------------------------------------ one trial
def execute_trial(h, caps, task, cond, arm, trial, rc: RunConfig, cancel, gctx_base, monitor_sampler=None, proc_sampler=None) -> dict:
    from ..compute import ComputeLimit, active_limit
    from ..orchestrator import Harness
    from ..permissions import deny_all
    from ..secure_fs import replace_bytes
    prompt = render_prompt(task)
    seed = rc.seed + trial
    row = {"task_id": task["id"], "category": task["category"], "split": task["split"], "condition": cond, "arm": arm, "trial": trial,
           "seed": seed, "suite_version": SUITE_VERSION, "prompt_sha256": hashlib.sha256(prompt.encode()).hexdigest(),
           "correct": None, "grading_status": "execution_error", "status": "", "verification_status": None, "repairs": 0,
           "unenforced_flags": C.unenforced_flags(cond)}
    limit = ComputeLimit(rc.compute_tokens) if arm == "fixed" else None
    token = active_limit.set(limit)
    answer, res, out = "", None, None
    t0 = time.perf_counter()
    monitor = TrialMonitor(rc.monitor_interval, monitor_sampler, proc_sampler)
    try:
        with monitor, tempfile.TemporaryDirectory(prefix="basalt-eval-trial-") as scratch:
            cfg = copy.deepcopy(h.cfg)
            cfg.workspace, cfg.data_dir = str(Path(scratch) / "workspace"), str(Path(scratch) / "state")
            cfg.acceptance_manifest = ""
            cfg.interop = {"max_tools_per_request": h.cfg.interop.get("max_tools_per_request", 16)}
            cfg.policy = {**cfg.policy, "exec_unsandboxed": "deny", "external": "deny", "shell": "deny", "overwrite": "allow", "network": "deny"}
            cfg.web = {**cfg.web, "enable_browser": False, "allow_hosts": []}
            cfg.basalt = {**cfg.basalt, "auto_start": False}
            cfg.sampling.seed = seed
            trial_h = Harness(cfg, adapter=h.adapter, approver=deny_all)
            try:
                for name, contents in (task.get("workspace_files") or {}).items():
                    replace_bytes(cfg.workspace_path, name, contents.encode("utf-8"), create=True)
                trial_h.caps, trial_h.native_tools = caps, h.native_tools
                if caps.model_context_length:
                    trial_h.ctx.num_ctx = min(cfg.num_ctx, caps.model_context_length)
                trial_h.sandbox, trial_h.inference_gate = h.sandbox, h.inference_gate
                answer, res, out = _generate(trial_h, cond, prompt, task, cancel, limit, cfg, row)
                if cancel.is_set() or row["status"] in EXEC_ERROR_STATUSES:
                    row["grading_status"] = "cancelled" if cancel.is_set() else "execution_error"
                else:
                    ctx = GradeContext(workspace=cfg.workspace_path, condition=cond, **gctx_base)
                    g = graders.grade(task, answer, ctx)
                    _apply_grade(row, g)
                _collect_usage(trial_h, row, out, res, limit)
            finally:
                trial_h.close(preserve_adapter=h.adapter)
    except Exception as e:
        row.update(correct=None, grading_status="execution_error", error=f"{type(e).__name__}: {e}")
    finally:
        active_limit.reset(token)
    row["wall_s"] = round(time.perf_counter() - t0, 3)
    row["telemetry"] = monitor.summary()
    _finalize(row, answer, limit, rc)
    return row


def _generate(trial_h, cond, prompt, task, cancel, limit, cfg, row):
    spec = C.CONDITIONS[cond]
    if spec is None:                                   # raw: no system prompt, no tools
        from ..adapters import request_session
        cap = limit.limit(cfg.sampling.max_output_tokens) if limit else None
        st = request_session.set("eval-raw-" + uuid.uuid4().hex)
        try:
            res = trial_h.inference_gate.chat(trial_h.adapter, [{"role": "user", "content": prompt}], cancel=cancel, role="solver",
                                              owner="eval-raw", sampling=cfg.sampling, max_tokens=cap)
        finally:
            request_session.reset(st)
        if limit:
            limit.observe(res, cap)
        row.update(status=res.finish_reason, mode="raw", thinking_chars=len(res.thinking or ""))
        row["reasoning_tokens"] = (res.native_metrics or {}).get("reasoning_tokens")
        return res.content, res, None
    sid = trial_h.store.new_session(f"eval-{task['id']}-{cond}")
    out = trial_h.ask(sid, prompt, mode=spec["mode"], profile=spec["profile"], flags=dict(spec["flags"]), history=[], cancel=cancel)
    m = out.metrics or {}
    row.update(status=out.status, verification_status=out.verification_status, mode=out.mode, profile=out.profile,
               repairs=(m.get("budget") or {}).get("repairs", 0) or 0, thinking_chars=m.get("thinking_chars", 0) or 0,
               reasoning_tokens=m.get("reasoning_tokens"))
    if spec.get("expect_mode") and out.mode != spec["expect_mode"]:
        row.update(status="error", error=f"condition {cond} expected mode {spec['expect_mode']} but ran {out.mode!r}")
    return out.answer, None, out


def _apply_grade(row: dict, g: Grade) -> None:
    row.update(correct=g.correct, grading_status=g.status, requirements=g.requirements, constraints=g.constraints,
               grade_detail=g.detail, partial=g.partial, silent_drop=g.silent_drop,
               req_total=len(g.requirements), req_passed=sum(bool(v) for v in g.requirements.values()),
               constraints_total=len(g.constraints), constraint_violations=sum(1 for v in g.constraints.values() if not v))


def _collect_usage(trial_h, row, out, res, limit) -> None:
    if res is not None:                                 # raw: one request
        row.update(input_tokens=res.prompt_tokens or 0, generated_tokens=res.completion_tokens or 0, inference_requests=1,
                   usage_complete=res.prompt_tokens is not None and res.completion_tokens is not None,
                   tool_calls_total=0, tool_calls_ok=0, tool_status_counts={})
        return
    runs = trial_h.store.last_runs(n=100000)
    row.update(input_tokens=sum(r["prompt_tokens"] or 0 for r in runs), generated_tokens=sum(r["completion_tokens"] or 0 for r in runs),
               inference_requests=len(runs), usage_complete=bool(runs) and all(
                   r["prompt_tokens"] is not None and r["completion_tokens"] is not None for r in runs))
    calls = trial_h.store.task_tool_calls(out.task_id) if out is not None and out.task_id else []
    counts: dict = {}
    for c in calls:
        counts[c["status"]] = counts.get(c["status"], 0) + 1
    row.update(tool_calls_total=len(calls), tool_calls_ok=counts.get("ok", 0), tool_status_counts=counts)


def _finalize(row: dict, answer: str, limit, rc: RunConfig) -> None:
    if limit is not None:
        row.update(compute_budget=limit.maximum, compute_used=limit.used, compute_input=limit.input_tokens,
                   compute_requests=limit.requests, compute_usage_complete=limit.complete,
                   compute_budget_exceeded=limit.used > limit.maximum)
        if not limit.complete and row.get("correct") is not None:
            row.update(correct=None, grading_status="usage_unavailable")
    c = row.get("correct")
    row["claimed_success"] = row.get("status") in SUCCESS_STATUSES
    row["claimed_verified"] = row.get("verification_status") == VERIFIED
    row["verifier_rejected"] = row.get("verification_status") == REJECTED
    row["false_success"] = c is False and row["claimed_success"]
    row["false_verified"] = c is False and row["claimed_verified"]
    row["answer"] = answer
    row["answer_tail"] = answer[-1500:]
    row.setdefault("generated_tokens", 0)
    row.setdefault("input_tokens", 0)
    if row.get("partial") is None and c is not None:
        row["partial"] = 1.0 if c else 0.0
