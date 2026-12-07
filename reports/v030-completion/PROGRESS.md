# v0.3.0 completion pass — resumable progress log

Started 2026-12-06. Repo put under git (baseline commit 529cfe1). Original spec preserved as SPECIFICATION.original.md; §21 expansion appended to SPECIFICATION.md.

## Environment facts (see environment.md)
- Docker Desktop 4.87 running (Linux engine, nvidia runtime). WSL2 Ubuntu running. Not elevated.
- Basalt server on :8080 NOT running at start (stopped, not unavailable). Ollama 0.40.21 on :11434 with qwen3-vl:8b (vision), qwen3:8b, qwen3.8:27b, etc.
- RTX 5080 16 GB, ~1.5 GB used at start.

## Baseline
- reports/v030-completion/baseline-suite.log: 149 tests, 1 failure (test_docker_isolation: write_outside allowed — real provider defect now visible because Docker exists), 9 skips.

## Workstreams
| ID | Owner | Scope | Status |
|---|---|---|---|
| R1 | haiku | requirements.json granular ledger (819 items §0–20; §21 being appended) | done |
| R2 | haiku | repo-index.md (dead code, stubs) | done |
| R3 | sonnet | basalt-capabilities.md (real engine API) | done |
| R4 | haiku | environment.md | done |
| W1a | sonnet, worktree | harness/agents runtime (docs/design/SUBAGENTS.md) | running |
| W1b | sonnet, worktree | harness/agents/workspace.py isolation+merge | MERGED e7b1511 (symlink tests unverified: no symlink privilege) |
| W2 | sonnet, worktree | security: docker fix, AppContainer, browser container, regression tests | running |
| W3 | sonnet, worktree | Basalt lifecycle/adapter/autotune; owns GPU; leaves managed server on :8080 | running |
| W4 | sonnet, worktree | visual dev loop, vision transport (castle demo run later by principal) | running |
| W5 | sonnet, worktree | eval program infra (live runs scheduled by principal) | running |
| W6 | — | dashboard | after W1a |
| W7 | sonnet, worktree | KV-aware scheduler + context compaction + KV recovery | running |
| W9 | sonnet, worktree | verification §7, loop detection §8.3, progress §9.2, objective preservation | running |
| W8 | — | release validator, packaging, docs | last |

## Key Basalt facts (basalt-capabilities.md)
- Engine default --max-context 8192 (harness assumed 524288!); slots via --max-running (default 64 costs ~3.9GiB VRAM); vision needs --vision; KV-pool exhaustion = HTTP 500 'the KV pool had no room...'; no cancel endpoint (client disconnect).

## Session 1 stop point (usage limit) — RESUME HERE
Merged to master: W1b workspace (e7b1511), W4 visual loop (bbb4c0a), W7 scheduler/context/compaction (+ server.py kind fix).
Stopped mid-work (partial, possibly UNCOMMITTED files remain in their worktrees under .claude/worktrees/):
- W1a subagent runtime: worktree agent-a68418f0e803de0e8
- W2 security/isolation: agent-ac9d7e6c87d4ac5f9
- W3 Basalt backend: agent-ae415960390e013af (may have started a basalt process — check `Get-Process basalt*`, and data dir ownership record before killing; only kill harness-started PIDs)
- W5 eval infra: agent-a5c9d40569ba9d746
- W9 verification: agent-aafa6ee6ac39cd5ab
Next: inspect each worktree (`git -C <wt> status`, `git log`), commit partial work, re-dispatch remaining scope, merge.
Notes: W4 visual container path untested under Docker (Docker IS available); visual_app command mode runs unsandboxed host process (must be gated/containerized). W7: orchestrator must call ledger.add for mid-loop decisions; compaction only for primary role.
Then: W6 dashboard, W10 durable jobs/observability, live evals, castle demo (B), acceptance A–H, release validator, packaging, fresh-agent audit.

## Session 2
- Resumed W1a, W2, W5, W9 via SendMessage; launched W10 (durable execution/observability/streaming).
- MERGED W3 Basalt backend. Managed server running: basalt.exe serve --max-context 262144 --max-running 4 --vision dynamic on :8080 (server PID 38288, supervisor 17836 runs from worktree agent-ae415960390e013af — DO NOT delete that worktree until relaunching from master). Ownership record copied to .harness/basalt-managed.json. Stop: `python -m harness.basalt_backend down --config examples/basalt-local.json`.
- Host RAM is the tight resource (~54/61.6 GB used with server up): do not run parallel heavy workloads (docker browser + evals) concurrently.
- A/B: --max-running 1 ~2x decode vs engine defaults (64 slots), accuracy equal (screening, 3 reps).

## Session 2 (cont.)
- MERGED: W5 evals (104 tasks/26 cats), W1a agents runtime (+ my fix: integrate_agent policy gate & taint propagation), W9 verification/adaptive (+ per-task workspace fixes), W2 security (docker/appcontainer/wsl strong, browser container).
- Fixed: EOL-independent eval manifest hashing; agent board release ordering race.
- LIVE smoke: chat route 1 call (4s); verified math task correct 1188 w/ mutation-tested deterministic verification (69s); multi-agent software task running (reports/v030-completion/live/).
- Running: W10 durable/observability/streaming; W6 dashboard; W11 integration gaps (ablation flags, visual grade_app, eval grading on any strong provider, ledger decisions, coordinator nested leads/replicas, gate on all inference call sites).
- Remaining after those: live eval program (A/C/G/H/MA, ablations, fixed vs unrestricted, held-out), castle demo B, context benchmark 8K–256K, live crash recovery D, packaging/release validator, docs, fresh-agent audit.

## Session 3 — live debugging of multi-agent path
- MERGED W10 durable (full suite green after merge: reports/v030-completion/merge-durable-suite.log).
- Live multi-agent runs 1–2 (reports/v030-completion/live/smoke-multiagent*.log, ma2-trace.txt) exposed REAL defects, fixed with regression tests (tests/test_live_regressions.py, test_agents self-reported-done test):
  1. Qwen XML tool-call markup leak (`</parameter;`) into empty arg values → repair_tool_arguments at execute_tool.
  2. File A→B→A oscillation undetected → StagnationDetector.file_state → "oscillation".
  3. Identical submit_solution resubmission → finalize pressure.
  4. Worker self-marked board item done then failed → dependents dispatched without its work → coordinator gates on completed+landed.
  5. Program non-zero exits counted as tool failure → python_exec dropped → program_failure excluded.
  6. Sandbox cwd confusion → python_exec puts workspace on sys.path (traceback lines corrected).
- Running: live multi-agent run 3; agents: dashboard (resumed), integration gaps (resumed), release engineering.
- Dev tools: tools/lf_merge.py (CRLF-safe 3-way), tools/agent_trace.py (per-agent trace).
- MERGED W6 dashboard, W11 integration gaps, W8 release tooling (python -m harness.release validate: 7/17 gates at merge time).
- Live run 3: scaffold+tokenize completed; stats workers failed because fs_read taints the task and taint escalated sandboxed python_exec to ask (denied under --yes-no-approvals) and workers looped submit_solution. FIXED: TAINT_ESCALATED_CLASSES excludes verified-strong "exec"; finalize after 3 submissions.
- Running: live run 4 (ma4), requirement audit by 4 Sonnet auditors -> reports/v030-completion/audit/coverage-*.json (merge into coverage.json).
- Remaining evidence for gates: e (A-H json), f (subagents/comparison.json), g (live-eval/manifest.json), h (dashboard PNGs+log), i (crash recovery live), j (package smoke re-run), k (final audit), l (docs).
- Audits done: S0-S3 (138 impl/20 partial/4 not), S4-S6 (153/62/5), S7-S12 (141/63/7) in reports/v030-completion/audit/. S13-S21 pending.
- Dispatched worktree workstreams (brief: reports/v030-completion/workstreams/BRIEF.md): A visual gaps, B context gaps, C telemetry/hardware probes, D routing/scheduler (main orchestrator editor), E backends/tuner/benchmark workloads, F Windows isolation (restricted token, Windows Sandbox, Hyper-V detection). Merge each, rerun suite, update coverage.
