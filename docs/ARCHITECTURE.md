# Architecture — Basalt Harness 0.2.0

```
Basalt ──HTTP──► server.py (auth · rate limit · OpenAI + Ollama wire · SSE events · jobs/tasks API)
                     │
CLI ────────────────►│
                     ▼
              orchestrator.Harness.ask()
   ┌─────────────────┼──────────────────────────────────────────────────────────┐
   │ routing.HybridRouter ── features → (model classifier if unsure) → mode      │
   │ budget.AdaptiveBudget ── profile × difficulty, progress rewards             │
   │                                                                             │
   │ chat/standard ──► single generation (+ text checks, optional review)        │
   │ tools/verify_first/research/software ──► _agentic():                        │
   │    contract (planner role) → frozen verification plan (planner role,        │
   │    validated on its own examples, hashed) → loop:                           │
   │       context.assemble (pinned facts, working state, ranked history,        │
   │       summaries) → solver role → tools (sandboxed, approved, audited)       │
   │       → candidate → VerificationEngine.verify → repair / strategy switch    │
   │       → checkpoint                                                          │
   │ autonomous/multi_agent ──► jobs.JobRunner (DAG, queue, leases, retries)     │
   │ workflow ──► JSON workflow steps, each a full ask()                         │
   └─────────────────────────────────────────────────────────────────────────────┘
        │                │                    │                     │
   adapters.py      sandbox.py           store.py (SQLite WAL,   retrieval.py / web.py /
   (Ollama, OpenAI- (docker, landlock,   migrations, events,     interop.py / coding.py /
   compatible,      restricted, native;  checkpoints, jobs,      extensions.py
   capabilities)    self-tested)         audit, memory, docs)
```

## Modules

| Module | Responsibility |
|---|---|
| `routing.py` | Deterministic features (constraints, verifiability, risk, tools, follow-up, ambiguity) decide the mode. A cheap model classification runs only below a confidence threshold. User overrides (`/mode`, `/profile`, model-name suffixes) always win. |
| `budget.py` | Effort profiles (speed, balanced, high, max) scaled by difficulty. A `StagnationDetector` emits signals: repeated calls, failing tools, no progress, stagnation, oscillation, repetitive reasoning, excessive reconsideration, circular output. Strategy order: reframe → fresh restart → diverse candidates → stop. |
| `roles.py` | Solver, planner, reviewer, summarizer and classifier. Each can have its own backend, model, sampling and thinking setting. Every role gets an independent context. |
| `state.py` | `TaskState`, the single authoritative structured state: contract, plan, variables, assumptions, solution, candidates, files read and written, loop. Serialized into every checkpoint. |
| `verification/` | `base.py`: checks, the seven statuses, aggregation. `providers.py`: 18 providers (executed and deterministic). `engine.py`: plan validation, verification, mutation testing, rendering from validated state. |
| `sandbox.py` | Execution providers plus a self-test that measures each provider's claims. |
| `tools.py` | Typed registry, schema validation, prechecks, built-in tools. |
| `interop.py` | MCP stdio client, OpenAPI tools, CLI tools, plugins, per-request tool selection. |
| `retrieval.py` | Chunking with offsets, embedders (hashing, Ollama, OpenAI), hybrid search, relevance ranking. |
| `web.py` | SSRF-guarded HTTP, extraction, search providers, credibility hints, injection flags. |
| `coding.py` | Repo map, symbols, read-only git, unified-diff patching, test/lint/build detection, test-weakening measurement. |
| `jobs.py` | Durable queue (leases, heartbeats, backoff), schedules, DAG execution, dynamic subtasks, crash recovery. |
| `store.py` | Schema migrations (`PRAGMA user_version`), quarantine of corrupt DBs, redacted event log with live listeners, all durable records. |
| `security.py` | Key store, authenticator, rate limiter, redactor. |
| `hardware.py` | Hardware detection, telemetry samples, KV-cache estimate. |
| `extensions.py` | P2 tools (browser, documents, speech, ComfyUI) and an honest status catalog. |
| `evals.py` | Five-condition paired benchmark, seeded generators, McNemar test, long-context probes. |

## The verify-first flow

1. **Contract.** The planner role compiles the objective, constraints and acceptance tests.
2. **Plan.** The planner role, seeing **only the contract**, writes the verification plan:
   - a solution schema and instructions for the solver;
   - checks: provider + spec, possibly including code;
   - positive and negative example solutions.
3. **Plan validation.** Each check is run against the examples:
   - a check that rejects a known-correct example is dropped;
   - every negative example must be rejected by at least one check.

   On failure the planner gets one retry with the problems listed. The plan is then hashed and frozen.
4. **Solving.** The solver sees the solution *format*, never the checks. It submits a structured solution with `submit_solution` and gives a prose answer.
5. **Verification:**
   - text checks: claims, artifacts, code syntax, arithmetic, grounding, test integrity, citations;
   - plan checks, with model-written code run in the sandbox;
   - a prose-vs-solution consistency check;
   - optional blind review;
   - an overclaim check.
6. **Mutation test.** When a check that covers the objective passes, mutated solutions must be rejected. Otherwise the check is "too weak to count as proof" and the status is downgraded to partially verified.
7. **Repair or strategy switch.** Concrete failures go back to the solver. The frozen plan is re-read and its hash checked every time.
8. **Rendering.** The harness renders the validated structure itself (decision tree, path, schedule, assignment) and appends it to the answer.

## Statuses

| Status | Meaning |
|---|---|
| `deterministically_verified` | Every objective-covering check passed (deterministic or executed), mutation-tested, with nothing unresolved. |
| `partially_verified` | Some hard checks passed, but the objective is not fully covered or a verifier was weak. |
| `independently_reviewed` | Only model review passed. Labelled as judgement, not proof. |
| `supported_by_evidence` | Citation quotes matched retrieved sources. |
| `unverified` | Nothing applicable was checked. |
| `verification_failed` | A check failed and the failure was not repaired. |
| `verification_unavailable` | A verifier was planned but could not run. |

Task status is derived from these:

| Task status | When |
|---|---|
| `completed` | deterministically verified, or supported by evidence |
| `completed_unverified` | any other non-failed status |
| `failed_verification` | verification failed |

The remaining statuses are `partial`, `cancelled`, `needs_input`, `error` and `queued`.

## Durability

- **Task checkpoints:** a checkpoint is written after every tool iteration and repair. It holds the loop messages, state and budget. `resume()` restores them, checks written files for external changes, and continues.
- **Crash recovery:**
  - a task that was `running` becomes `interrupted` on the next start;
  - tool calls that were still `started` become `ambiguous`, so they are never repeated;
  - expired job leases go back to the queue.
- **Jobs:** `queued → running → succeeded | failed | cancelled | paused`, with retries and exponential backoff. A recurring job re-queues with its next run time.
- **DAG nodes** become `blocked` when a dependency fails. A node left `running` resumes from its task checkpoint.
