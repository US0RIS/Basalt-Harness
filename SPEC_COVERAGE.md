# Spec coverage — Basalt Harness 0.2.0

This file maps every item of the *Ideal LLM Harness — expanded specification* (§3–§39) to its current state.

| Mark | Meaning |
|---|---|
| ✅ | Implemented, and exercised by the automated tests on the build machine. |
| 🟡 | Partially implemented. The note says what is missing. |
| 🧪 | Implemented, but **not exercised here**, because the dependency, OS or service is absent. These are **unverified**. |
| 🔌 | Interface or extension point only. The capability itself is not implemented. |
| ❌ | Not implemented. |

Documentation, placeholders and empty abstractions are never counted as ✅.

Build machine: Linux 6.18 (Landlock ABI 7, unprivileged user/net/pid namespaces). Docker client was present but no daemon was running. No GPU. No real LLM: every model interaction was tested against scripted and fake backends. See `TEST_RESULTS.md`.

## §3 System prompt and instruction architecture

| Item | State | Notes |
|---|---|---|
| Instruction hierarchy | ✅ | `prompts.SYSTEM_CORE`. Basalt's system prompt is layered in as lower-priority "application instructions". |
| Accurate identity, tools, capabilities | ✅ | Per-call tool list, date, and measured sandbox label. |
| Objective preservation, assumptions, truthful reporting | ✅ | Task contract, pinned constraints, claim checks. |
| Evidence for claims; inference vs observation | 🟡 | Research mode requires citations; quote matching is ✅. General entailment checking is ❌. |
| Clarify only when blocked | ✅ | Contract `blocking_questions` → `needs_input`. |
| Never claim a tool ran / file exists / test passed / verified | ✅ | `check_claims`, `claim:overclaim`, artifact hash checks. |
| Task-specific prompt modules | ✅ | Per task kind (code, math, research, writing, planning) and per mode (verify_first, research, software, tools). |
| Versioned prompts; regression tests | 🟡 | `PROMPT_VERSION` is recorded per run. Prompt regression tests are not automated against a real model. |
| Per-model chat-template validation | ❌ | Delegated to the backend's template. |
| Separate internal work from final prose | ✅ | Thinking is separated. Final prose is checked against the structured solution. |
| Automatic prompt-variant evaluation | ❌ | The eval harness exists; no optimizer loop. |

## §4 Intent, planning, orchestration

| Item | State | Notes |
|---|---|---|
| Structured task contract | ✅ | `compile_contract` (planner role, schema-constrained, with fallback). |
| Route simple vs complex | ✅ | Hybrid router (`routing.py`): features, then a model classifier when uncertain, then overrides. Nine modes. |
| Task graph with dependencies | ✅ | `jobs.py`: DAG with cycle detection, parallel ready nodes, blocked propagation. |
| Track requirement changes | 🟡 | Pinned session facts (newest wins, superseded kept and flagged). Downstream work is not invalidated automatically. |
| Bounded repair loops | ✅ | `AdaptiveBudget`. |
| Cancellation, timeouts, partial completion | ✅ | Cancel propagates to HTTP streams and to sandbox process trees. `partial` lists unmet criteria. |
| Dynamic replanning on observed results | 🟡 | Strategy switching (reframe, fresh restart, diverse candidates) and dynamic DAG subtasks. No general replanner. |
| Parallel subtasks with controlled contention | ✅ | Bounded `ThreadPoolExecutor` per DAG; an inference concurrency limit on the server. |
| Alternative candidates + evidence-based selection | ✅ | Best-of-N ranked deterministically by verification. Self-consistency vote is a tie-break only. |
| Checkpoints, restart/resume after failure | ✅ | A checkpoint after every iteration, `resume()`, stale-file detection, lease recovery for jobs. |
| Hierarchical agents, specialist routing, plan search | 🟡 | Roles per model plus `multi_agent` mode. No search over candidate plans. |

## §5 Reasoning and verification

| Item | State | Notes |
|---|---|---|
| Formal constraints in authoritative structured state | ✅ | `TaskState`, `submit_solution`, `update_state`, frozen plan. |
| Calculators, exact arithmetic, symbolic algebra, graph search, solvers | ✅ | Exact rational calculator, SymPy provider (when installed), Dijkstra, exhaustive constraint search. |
| Verify the actual deliverable | ✅ | The answer text, the submitted structure, and files on disk (by hash). |
| Schemas, ranges, invariants, cross-references | 🟡 | JSON Schema, consistency between table/tree/prose, arithmetic. No units or dimensional analysis. |
| Executable tests for executable deliverables | ✅ | `code_tests`, `property_based`, `differential`, and `run_tests` in the sandbox. |
| Report failed checks and untested claims | ✅ | Seven machine-readable statuses; footer; `verifications` table. |
| Independent reviewer, rationale withheld | ✅ | Blind review that must name defects. Can run on a separate model or backend. Labelled when it is the same model. |
| Adversarial counterexamples, boundary and property testing | ✅ | Property and differential providers return counterexamples. |
| Mutation testing of verifier strength | ✅ | Mutants of the solution must be rejected. A weak verifier is downgraded from "proof". |
| Claim-level evidence checks; contradictions across tables/prose/code | ✅ | Citation quotes; tree-vs-table contradictions; prose-vs-solution check. |
| Scientific analysis checks (confounders, power…) | ❌ | Only covered by the eval family on causal reasoning. |
| Feed concrete failures back; rerun after repairs | ✅ | |
| Formal proof assistants, SMT/SAT, proof certificates | ❌ | |
| Counterfeit-coin regression (observed Qwen4 error) | ✅ | Detected by the generic `decision_tree` provider: the 5 failing states, the table/tree contradictions and the overclaim. A repair is required. End-to-end test included. |

## §6 Tool runtime and execution

| Item | State | Notes |
|---|---|---|
| Typed registry, schemas, argument validation | ✅ | Plus prechecks that run before approval. |
| Python, calculator, filesystem, terminal, search | ✅ | |
| Sandboxed execution | ✅ / 🧪 | Landlock + net/pid namespaces, self-tested ✅. Docker/Podman provider 🧪 (no daemon here). Windows Job Object 🧪. Audit-hook guard ✅ (labelled not-a-boundary). |
| Capture stdout, stderr, exit, timeouts, artifacts, provenance | ✅ | The isolation level is recorded per call. |
| Distinguish failure / empty / partial / success | ✅ | |
| Approval gates for destructive or external actions | ✅ | Policy classes, taint escalation, web approvals page, audit log. |
| Idempotency keys; never repeat ambiguous side effects | ✅ | Checked before prechecks and approval. |
| Browser, web, APIs, DBs, Git, documents, MCP | 🟡 | Web ✅, browser ✅ (Playwright), OpenAPI ✅, MCP ✅, read-only Git ✅, documents ✅. Database connectors ❌. |
| Streaming tool results, async jobs, bounded parallelism | 🟡 | Async jobs ✅. Tool output is not streamed. |
| Output size limits + artifact references | ✅ | |
| Dry runs, diffs, rollback, transactional updates | ✅ | Patch dry-run precheck, diffs, backups, `rollback_file`, all-or-nothing patches. |
| Model-generated reusable tools | ❌ | Verifier code is model-generated but sandboxed; it is not registered as a tool. |

## §7 Context engineering and 512K

| Item | State | Notes |
|---|---|---|
| Count tokens with the real tokenizer and template | 🟡 | Exact on llama.cpp (`/apply-template` + `/tokenize`). Ollama gives a calibrated estimate before sending and the exact count after. |
| Configured vs effective capacity; truncation detection | ✅ | |
| Preserve objective, constraints, recent turns, provenance | ✅ | Required items, pinned facts, working state. |
| Never silently drop | ✅ | Overflow raises an error; omissions are announced with retrieval pointers. |
| Hierarchical assembly | ✅ | |
| Relevance ranking, deduplication | ✅ | Lexical + embedding relevance per history item; adjacent duplicates removed. |
| Loss-aware compaction with links | ✅ | Map-reduce summaries cached per covered set; originals available via `history_get`. |
| Long-document chunking with offsets | ✅ | |
| Snapshots, branching, reusable prefixes | 🟡 | Snapshots (developer mode) ✅, session fork ✅. Prefix reuse depends on the backend. |
| Stale or superseded fact detection | ✅ | Session facts; keyed memory supersession; stale files on resume. |
| Long-context tests (needles, contradictions, synthesis) | ✅ code / 🧪 results | Five probe kinds in `bench-context`. No real-model results yet. |

## §8 Memory and knowledge

| Item | State | Notes |
|---|---|---|
| Separate ephemeral, task, persistent and external stores | ✅ | Seven typed memory stores plus messages, tasks, documents. |
| User-controlled retention, inspection, deletion, export | ✅ | CLI and API. |
| Provenance, timestamps, confidence, sensitivity | ✅ | |
| No promotion of model assertions to memory | ✅ | `memory_propose` stays pending until the user approves it. |
| Hybrid lexical + vector retrieval, filters, reranking | 🟡 | BM25 (FTS5) + cosine with RRF, path filters and thresholds ✅. Cross-encoder reranker ❌. |
| Project isolation, consolidation, freshness | 🟡 | Scope field and supersession. No automatic consolidation. |

## §9 Inference integration and performance

| Item | State | Notes |
|---|---|---|
| Adapter interface + capability negotiation | ✅ | Ollama; OpenAI-compatible with flavor detection (llama.cpp, vLLM, SGLang, TGI, LM Studio, TabbyAPI). |
| Loading, tokenizer, stop sequences, templates | 🟡 | Delegated to the backend. |
| Sampling, limits, seeds, reasoning budgets | ✅ | Per-role sampling and thinking. |
| Detect malformed output, OOM, incomplete output | ✅ | |
| Measure prefill/decode, TTFT, latency, VRAM, RAM | ✅ | Per run; VRAM via `/api/ps`; RAM/CPU via psutil; GPU via nvidia-smi when present. |
| Prefix/KV cache control, quantization, offload | 🔌 | Exposed only as backend settings. The harness does not control kernels. |
| Adaptive reasoning effort; escalation policy | ✅ | Profiles × difficulty; roles can point at stronger models. |
| Speculative decoding, continuous batching… | ❌ | Backend features; out of the middleware's control. |

## §10 Coding and artifacts

| Item | State | Notes |
|---|---|---|
| Inspect before edits | ✅ | Read-before-write is enforced in code. |
| Preserve user changes; diffs; isolated workspaces | 🟡 | Backups, diffs, transactional patches. No git worktrees. |
| Run builds, linters, tests; report exact results | ✅ | `run_tests` and `lint` through the sandbox. |
| Validate generated files exist and parse | ✅ | |
| Prevent test deletion or weakening | ✅ | Test and assert counts; edits that weaken tests need separate approval; checked again at verification. |
| Static analysis, security scanning, coverage | 🟡 | Uses ruff, flake8, pyflakes, eslint or clippy if installed. No SAST or coverage integration. |
| Document, spreadsheet, presentation, PDF generation | 🟡 | md, html, csv, json, docx, xlsx ✅. pptx and pdf ❌. |

## §11 Research and grounding

| Item | State | Notes |
|---|---|---|
| Distinguish user facts, evidence, model knowledge, speculation | ✅ | Research mode prompt plus evidence ids. |
| Real citations with ids, dates, passages | ✅ | `[E…]` evidence with stored text, URL and retrieval time. |
| Citations support claims; no fabrication | 🟡 | Fabricated ids and unmatched quotes are detected ✅. Semantic entailment ❌. |
| Corroboration, primary-source preference, freshness | 🟡 | Domain-tier hints and published dates. No automatic cross-source comparison. |
| Prompt-injection detection in retrieved content | ✅ | Flags, untrusted wrapping, taint escalation. |

## §12 Autonomy

| Item | State | Notes |
|---|---|---|
| Explicit objective, scope, budget per run | ✅ | |
| Durable job state, cancel, intervention | ✅ | |
| No claims of fake background activity | ✅ | Background work exists only as real queued jobs. |
| Workers, schedules, resumable checkpoints | ✅ | Interval and daily schedules. Event triggers (file, webhook) ❌. |
| Evidence-based progress (no fake %) | ✅ | Node counts by status only. |
| Notifications | ❌ | The SSE event stream only. |
| Pause/resume, stale jobs, bounded retries | ✅ | |
| Multi-agent with isolated workspaces | 🟡 | DAG of role-based agents. Shared workspace. |

## §13 Security

| Item | State | Notes |
|---|---|---|
| Least privilege, default deny | ✅ | |
| Secrets out of prompts and logs | ✅ | Redactor on events, tool args and outputs, model-visible tool text, exported config. |
| Path traversal, injection, SSRF | ✅ | |
| Approvals enforced outside the model; read/write distinction | ✅ | |
| Audit of sensitive actions | ✅ | `audit` table; `/v1/audit`. |
| Encryption at rest, retention | ❌ | |
| Threat model, adversarial tests | ✅ | `docs/SECURITY.md`; escape-attempt tests. |
| Containers / VMs / signed packages | 🧪 / ❌ | Docker provider 🧪. Signing ❌. |

## §14 UI and observability

| Item | State | Notes |
|---|---|---|
| Streaming, errors, stop | ✅ | Client disconnect cancels the task. |
| Show model, backend, context, settings, tools | ✅ | `/status`, `probe`. |
| Planned / running / done / failed / awaiting-approval | ✅ | Events and the approvals page. |
| Timeline with tool calls, verification, artifacts | ✅ | `/v1/tasks/{id}/timeline`. |
| Dashboard | ❌ | JSON endpoints only. Basalt is the UI. |
| Branching, search, export, replay | 🟡 | Fork ✅, timeline ✅. Replay ❌. |

## §15 Evaluation

| Item | State | Notes |
|---|---|---|
| Versioned held-out suite with ground truth | ✅ | Eight fixed tasks plus nine seeded generator families. Answers kept out of prompts. |
| Identical weights across baseline / prompt / tools / full | ✅ | Five conditions. |
| Record prompt, model, quantization, context, seeds | ✅ | `manifest.json`. |
| Correctness, constraint adherence, false success, latency, resources | ✅ | |
| Repeated trials, intervals, paired tests | ✅ | Wilson intervals; exact McNemar test. |
| Verifier false positive / negative rates | 🟡 | Plan validation plus mutation kill rate per run. No aggregate report. |
| Ablations | ✅ | The conditions *are* ablations. |
| **Actual Qwen4 results** | 🧪 | **Not run. No model backend was available.** |

## §16–§18 Data model, loop, order

| Item | State | Notes |
|---|---|---|
| Durable records (task, step, tool, evidence, candidate, verification, memory, run) | ✅ | Plus checkpoints, jobs, DAG nodes, audit, verifiers, documents. |
| Append-only events + transactional state | ✅ | SQLite WAL with migrations; corrupt databases are quarantined. |
| Verification bound to candidate version | ✅ | |
| Reference execution loop | ✅ | |

## Part II (§21–§39), summarised

| § | State | What exists |
|---|---|---|
| 21 Universal model compatibility | 🟡 | Ollama ✅. Any OpenAI-compatible server ✅, with flavor detection. MLX, Transformers, ONNX and TensorRT-LLM only through their OpenAI-compatible servers 🧪. In-process adapters ❌. Model manifests, download and conversion ❌. |
| 22 Hardware / OS | 🟡 | Hardware detection: NVIDIA, AMD, Apple, Intel, CPU ✅. KV-cache estimate ✅. Windows launchers 🧪. Distributed or multi-node ❌. |
| 23 Advanced decoding | ❌ | Backend concerns; sampling controls exposed. |
| 24 Formal methods | 🟡 | Typed decision-tree/graph/schedule/CSP representations ✅. SymPy ✅. Lean, Coq, Z3, OR-Tools ❌. |
| 25 Agent OS / workflows | 🟡 | Durable queue, DAGs, schedules, JSON workflows, approvals inbox ✅. Webhook/file triggers, agent marketplace ❌. |
| 26 Computer use | 🟡 | Headless browser render ✅. Desktop control 🔌. |
| 27 Tool interoperability | ✅ | MCP stdio client, OpenAPI, CLI tools, plugins, tool search and selection. MCP over HTTP transport ❌. |
| 28 Multimodal | 🔌 | Image passthrough to Ollama only. Speech-to-text 🧪. Image generation via ComfyUI 🧪. |
| 29 Knowledge ingestion | 🟡 | Text, code, md, html, pdf, docx ingestion; FTS5 + vectors; offsets ✅. Folder watching ❌. |
| 30 Extreme context | 🟡 | Probes ✅, summaries ✅. Token-level inspector: snapshots only. |
| 31 Software engineering | 🟡 | Repo map, symbols, read-only git, patch, tests, lint ✅. LSP/DAP, IDE plugins, CI ❌. |
| 32 Data science / research | 🟡 | Python sandbox, data reconciliation verifier, web search ✅. Literature APIs ❌. |
| 33 Productivity integrations | 🔌 | Via MCP or OpenAPI only. |
| 34 Artifacts | 🟡 | doc_create. pptx/pdf ❌. |
| 35 UI | ❌ | Basalt is the UI. The harness exposes the API and events. |
| 36 Enterprise security / ops | 🟡 | Keys, scopes, rate limits, audit, migrations, recovery ✅. SSO, RBAC tenants, OpenTelemetry ❌. |
| 37 Self-improvement | ❌ | |
| 38 Benchmark infrastructure | ✅ code / 🧪 results | |
| 39 Moonshots | ❌ | |

Machine-readable extension status: `python -m harness extensions`.
