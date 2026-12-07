# Basalt Harness 0.3.0 - Repository Index

Repository root: `C:\Users\emmet\Downloads\basalt-harness-0.3.0-implementation\basalt-harness`
All paths below are relative to that root. Line numbers refer to the files as they exist on disk.
Method: AST parse of every `harness/**/*.py` (import graph, definitions, pass-only bodies), plus
regex/grep over `harness/`, `acceptance/`, `tests/`, `examples/`, `workflows/` and docs for reference
counts. Dispatch tables and decorator registrations were read by hand to confirm wiring.

---

## 1. Module inventory

Scope: 51 `.py` files in `harness/` (incl. `_guard.py`, `_landlock_launcher.py`, `browser_worker.py`), 5 in
`harness/verification/`, plus the non-Python asset `harness/dashboard.html` (served by `server.py` at `/dashboard`).
"Imported by" lists harness modules only (tests and acceptance scripts are noted separately).
Edges via `from . import` / lazy in-function imports are included. `verification/` intra-package edges are included.

### Top level

**`__init__.py`** - Package marker. Defines `__version__ = "0.3.0"` (line 5) and `PROMPT_VERSION` (line 7).
Imported by: cli, orchestrator, server, evals, trace (for the version constants).

**`__main__.py`** - `python -m harness` entry; calls `cli.main`. Imports: cli. Imported by: none (entry point).

**`_guard.py`** - Child-side Python audit-hook guard (PEP 578), run as `python -I _guard.py CONFIG SCRIPT` by `sandbox.py:280`. Functions: `_within` (35), `_hook` (43), `_guarded_import` (72). Imports: stdlib only. Imported by: none (launched as a script).

**`_landlock_launcher.py`** - Child-side Linux Landlock/rlimit launcher, run by `sandbox.py:378`. Classes/functions: `PathBeneath` (30, ctypes struct), `die` (35), `main` (41). Imports: stdlib (ctypes, resource). Imported by: none (script).

**`acceptance.py`** - Operator-authored, frozen acceptance manifests keyed by objective hash; evaluated outside the solver context. `select` (16) chooses applicable criteria; `check_all` (37) runs them. Imports: eval_tasks, evals, secure_fs, tools, verification.base. Imported by: orchestrator (lines 242, 987).

**`adapters.py`** - Model-backend abstraction and HTTP clients for Ollama and OpenAI-compatible servers, including streaming, tool-call parsing and error classification. `BackendError` (30), `ToolCall` (40), `GenResult` (49), `Capabilities` (75), `split_think` (102), `parse_text_tool_calls` (115), `Adapter` (227, abstract base with `NotImplementedError` at 235/241), `OllamaAdapter` (255), `OpenAICompatAdapter` (440), `make_adapter` (649). Imports: config; lazy basalt_backend (651). Imported by: autotune, basalt_backend, compute, context, evals, orchestrator, roles, scheduler, state.

**`autotune.py`** - Staged, quality-gated comparison of caller-supplied configurations; no automatic deployment. `score` (18), `launch_options` (65), `tune` (73). Imports: adapters, config, evals, hardware. Imported by: cli.

**`basalt_backend.py`** - Lifecycle wrapper and native diagnostics for the Basalt inference engine (OpenAI-compatible chat API). `BasaltAdapter` (20). Imports: adapters. Imported by: adapters (lazy, line 651), cli.

**`browser_broker.py`** - Host-side mediator for the networkless browser: bounded GET/HEAD protocol with per-request validation. `origin` (16), `Broker` (22). Imports: browser_transport. Imported by: browser_container.

**`browser_container.py`** - Docker/Podman-hosted networkless Chromium session manager, with a line-delimited broker channel. `BrowserChannel` (14), `_pipe` (99), `BrowserSessions` (105), `render_container` (144). Imports: browser_broker, sandbox, tools, vision, web. Imported by: extensions, orchestrator.

**`browser_transport.py`** - Read-only pinned-address HTTP(S) fetch used for brokered browser requests. `fetch_resource` (11). Imports: web. Imported by: browser_broker, extensions.

**`browser_worker.py`** - Script run inside the browser container (`browser_container.py:20` reads it as source); Playwright worker communicating over stdin/stdout. `rpc` (11), `local_server` (20), `main` (41). Imports: playwright (module-level, unguarded - only executes inside the worker). Imported by: none (launched as a script).

**`budget.py`** - Effort profiles, adaptive per-task budgets and stagnation detection. `AdaptiveBudget` (28), `Signal` (79), `StagnationDetector` (85), `next_strategy` (157). Imports: stdlib. Imported by: orchestrator.

**`calculator.py`** - Exact rational arithmetic via whitelisted AST walker (no `eval`). `CalcError` (14), `_Eval` (65), `evaluate` (187). Imports: stdlib. Imported by: tools.

**`cli.py`** - argparse command-line interface; subcommand table in section 2. `main` (522), `cmd_*` functions (41-510), `Printer` (80), `_run_turn` (136), `_harness` (36). Imports: config at top level; orchestrator, server, store, jobs, sandbox, security, trace, etc. lazily inside functions. Imported by: `__main__`.

**`coding.py`** - Software-engineering support: repo indexing, symbol search, read-only git, transactional unified-diff apply with rollback, test/lint/build detection, test-weakening measurement. `iter_files` (34), `repo_map` (87), `symbol_search` (110), `detect_tests` (152), `git` (186), `weakening` (231), `PatchError` (240), `parse_patch` (247), `apply_hunks` (283). Imports: sandbox, secure_fs. Imported by: cli, dashboard_workspace, tools.

**`coin.py`** - Counterfeit-coin decision-tree validator/renderer used by eval generators. `validate_tree` (13), `render_tree` (68), `reference_tree` (98). Imports: stdlib. Imported by: evals.

**`compute.py`** - Request-scoped measured output-token budget (`ComputeLimit`, line 7; module-level `active_limit` ContextVar at line 27). Imports: adapters. Imported by: evals, orchestrator.

**`config.py`** - JSON config plus environment overrides. `Sampling` (13), `Budgets` (26), `Config` (37), `_merge` (187). Imports: stdlib. Imported by: adapters, autotune, cli, orchestrator, roles.

**`context.py`** - Token counting and budgeted context assembly; required items are never silently dropped. `ContextOverflow` (19), `TokenCounter` (25), `Item` (87), `ContextReport` (98), `ContextManager` (110). Imports: adapters. Imported by: jobs, orchestrator.

**`dashboard_evals.py`** - Authenticated evaluation job manager (one active experiment, persisted results). `EvaluationManager` (7). Imports: evals. Imported by: server.

**`dashboard_workspace.py`** - Bounded, read-only views of workspace files and recorded artifacts for the dashboard. `list_workspace` (10), `read_workspace` (21), `read_artifact` (29). Imports: coding, secure_fs, tools. Imported by: server.

**`eval_tasks.py`** - Seeded holdout-style task generators with host-side reference answers. `strict_json` (12), `same_json` (23), `json_task` (31), `gen_evidence` (38), `gen_ambiguity` (43), `gen_algorithm` (48), `gen_repository` (54), `gen_plan` (75). Imports: secure_fs; evals (lazy, line 63). Imported by: acceptance, evals.

**`evals.py`** - Benchmark harness: paired comparison of raw vs harness conditions on the same weights; context benchmark; statistics. `EvaluationUnavailable` (44), `fixed_tasks` (267), `gen_*` generators (77-371, listed in `GENERATORS`), `build_tasks` (386), `wilson` (392), `mcnemar_exact` (402), `run_eval` (413), `summarize` (573), `make_probe` (651), `run_context_bench` (689). Imports: adapters, coin, compute, eval_tasks, hardware, permissions, sandbox, secure_fs; orchestrator (lazy, line 461). Imported by: acceptance, autotune, cli, dashboard_evals, eval_tasks.

**`extensions.py`** - P2 extension tools (browser render, doc create, transcribe, ComfyUI, visual compare/crop) with an honest status catalog. `t_browser_render` (24), `t_doc_create` (184), `t_transcribe` (245), `t_comfyui` (258), `t_visual_compare` (280), `t_visual_crop` (293), `extension_tools` (303), `CATALOG` (336), `status` (360). Imports: browser_container, browser_transport, store, tools, visual, web (+ lazy optional libs, section 5). Imported by: cli, orchestrator.

**`hardware.py`** - Hardware detection, telemetry sampling and profile advice; unmeasurable fields reported as None. `ram_bytes` (27), `gpus` (62), `cpu` (86), `detect` (104), `suggest_profile` (115), `kv_cache_estimate` (138), `sample` (163), `ResourceMonitor` (183). Imports: stdlib (psutil optional, lines 29, 167). Imported by: autotune, cli, evals, scheduler, server.

**`interop.py`** - Tool interoperability: MCP stdio JSON-RPC client, OpenAPI tools, configured CLI tools, native plugins, per-request tool selection and search. `MCPError` (22), `MCPClient` (26), `mcp_tools` (128), `openapi_tools` (157), `load_spec` (218), `cli_tool` (230), `load_plugins` (259), `select_tools` (299), `search_tools` (316). Imports: sandbox, tools, web. Imported by: orchestrator, tools.

**`jobs.py`** - Durable SQLite job queue with leases, retries, schedules, and DAG task graphs with cycle detection. `CycleError` (33), `validate_dag` (37), `plan_dag` (64), `next_run` (83), `load_workflow` (97), `JobRunner` (113). Imports: context; orchestrator (lazy, line 65 for `_parse_json`). Imported by: cli, orchestrator, server.

**`orchestrator.py`** - The core task runtime (1,354 lines): routing, contract, planning, agentic tool loop, verification, repair, checkpoint/resume, multi-agent/workflow dispatch. `Outcome` (50), `Services` (92), `Harness` (105), `ask` (215), `_dispatch` (277), `_generate` (448), `_chat` (554), `_standard` (561), `compile_contract` (606), `make_plan` (642), `engine` (685), `_agentic` (704), `_solve_until_candidate` (848), `_verify_candidate` (967), `_review` (1005), `_diverse_candidates` (1038), `_finish` (1082), `_checkpoint` (1101), `resume` (1107), `_autonomous` (1170), `_multi_agent` (1180), `_workflow` (1190), `execute_tool` (1214), `_parse_json` (1314), `_extract_solution` (1331). Imports: 27 harness modules (see call chain, section 2). Imported by: cli, evals, jobs, server.

**`permissions.py`** - Policy engine and approval gates (allow/ask/deny per action class), HTTP approval queue, CLI approver. `ApprovalRequest` (15), `deny_all` (34), `cli_approver` (38), `ApprovalQueue` (47), `Policy` (77). Imports: stdlib. Imported by: cli, evals, orchestrator, server.

**`prompts.py`** - Versioned prompt text (`contract_block` at 143, `text_tool_protocol` at 148). Imports: stdlib. Imported by: orchestrator.

**`retrieval.py`** - Document ingestion, chunking, embeddings (hashing or HTTP), and hybrid FTS5 + cosine retrieval with RRF. `Embedder` (21), `HashingEmbedder` (29), `HTTPEmbedder` (54), `make_embedder` (74), `pack` (85), `unpack` (89), `cosine` (97), `chunk_text` (107), `extract_text` (134), `Retriever` (163), `rank_texts` (218). Imports: store, web (+ lazy pypdf, python-docx). Imported by: cli, orchestrator, tools.

**`roles.py`** - Per-role model configuration (solver, planner, reviewer, summarizer, classifier, ...). `Role` (23), `build_roles` (32). Imports: adapters, config. Imported by: orchestrator.

**`router.py`** - Legacy regex router: `Route` (26), `classify_kind` (32, used), `route` (39, see section 3). Imports: stdlib. Imported by: routing (only `KIND_PATTERNS`, `classify_kind`).

**`routing.py`** - Hybrid task router (deterministic features first, optional model classifier), explicit override parsing, mode selection. `Decision` (57), `features` (75), `heuristic` (99), `parse_override` (134), `HybridRouter` (157), `default_profile` (192), `describe` (206, unused). Imports: router. Imported by: orchestrator, server (`MODES`).

**`sandbox.py`** - Execution providers with measured isolation levels: native, restricted, Linux Landlock, Docker/Podman, Windows job object. `kill_tree` (120), `ExecSpec` (56), `ExecResult` (82), `run_capped` (134), `base_env` (186), `python_read_roots` (195), `Provider` (206, abstract `run` at 217/218), `NativeProvider` (227), `RestrictedProvider` (248), `LandlockProvider` (312), `DockerProvider` (397), `_WinJob` (504), `self_test` (597), `SandboxManager` (624). Imports: stdlib only. Imported by: browser_container, cli, coding, evals, interop, orchestrator, tools.

**`scheduler.py`** - Cancelable, priority-aware inference admission gate with RAM/VRAM guards. `InferenceGate` (11). Imports: adapters, hardware. Imported by: orchestrator.

**`secure_fs.py`** - Bounded, no-follow file reads and atomic replacement for host-side operations (POSIX and Windows variants). `read_bytes` (84), `replace_bytes` (101), plus internal helpers (19-68). Imports: stdlib (msvcrt/ctypes on Windows, lines 69-70). Imported by: acceptance, coding, dashboard_workspace, eval_tasks, evals, orchestrator, tools, verification.providers, verify, vision, visual.

**`security.py`** - API keys, scopes, rate limiting, loopback/Host checks, and secret redaction. `KeyStore` (33), `TokenBucket` (91), `AuthDecision` (111), `is_loopback` (119), `Authenticator` (129), `Redactor` (168). Imports: stdlib. Imported by: cli, orchestrator, server, trace.

**`server.py`** - Authenticated HTTP front end (OpenAI- and Ollama-style chat, plus task/job/approval/evaluation/dashboard endpoints); routes in section 2. `parse_model` (40), `Wire` (60), `ROUTES` (140), `route_scope` (159), `HarnessServer` (166), `_progress_line` (602). Imports: dashboard_evals, dashboard_workspace, hardware, jobs, orchestrator, permissions, routing, security, tools, visual (lazy in handlers). Imported by: cli.

**`state.py`** - Authoritative per-task structured state persisted in checkpoints. `TaskState` (13), `serialize_message` (76), `deserialize_message` (83). Imports: adapters. Imported by: orchestrator.

**`store.py`** - SQLite (WAL) authoritative store: migrations, recovery, append-only event log mirrored to JSONL, redaction, memory, tasks, checkpoints. `sha256` (73), `Store` (79), `re_words` (652). Imports: stdlib. Imported by: cli, extensions, orchestrator, retrieval, tools, verify.

**`tools.py`** - Typed tool registry (`build_registry`, line 789), argument validation, and the built-in tool implementations `t_*` (lines 168-695). `ToolResult` (31), `ArgError` (63), `Tool` (68), `ToolContext` (83), `validate` (95), `safe_path` (130), `build_registry` (789). Imports: calculator, coding, interop, retrieval, sandbox, secure_fs, store, web; verification.providers (lazy, 517). Imported by: acceptance, browser_container, dashboard_workspace, extensions, interop, orchestrator, server, verification.providers.

**`trace.py`** - Read-only trace export and replay (metadata-only by default; replay never executes tools). `export_trace` (31), `replay_trace` (58). Imports: security. Imported by: cli.

**`verify.py`** - Deterministic checks on the actual candidate answer (claims, artifacts, code blocks, arithmetic, format, grounding) plus evidence summary. `check_claims` (44), `check_artifacts` (85), `check_code_blocks` (150), `check_arithmetic` (181), `check_format` (218), `check_grounding` (235), `deterministic_checks` (260, unused), `evidence_summary` (266). Imports: secure_fs, store, verification.base. Imported by: orchestrator, verification.engine.

**`vision.py`** - Screenshot references persisted in checkpoints; validated PNG info; bytes sent only to vision-enabled backends. `png_info` (12), `screenshot_ref` (21), `hydrate` (34). Imports: secure_fs. Imported by: browser_container, orchestrator, visual.

**`visual.py`** - Offline workspace preview resource, PNG comparison and transform (PIL optional). `preview_resource` (14), `compare_png` (34), `read_screenshot` (56), `transform_png` (67). Imports: secure_fs, vision; PIL (lazy). Imported by: extensions, server.

**`web.py`** - SSRF-guarded HTTP client (resolve-once, pinned connections), HTML/PDF extraction, search providers, credibility and injection-flag heuristics. `check_address` (39), `resolve_safe` (54), `safe_fetch` (110), `html_to_text` (218), `extract` (229), `injection_flags` (257), `credibility` (267), `SearchProvider` (279), `SearxSearch` (286), `BraveSearch` (302), `make_search` (316). Imports: stdlib only (pypdf lazy). Imported by: browser_container, browser_transport, extensions, interop, orchestrator, retrieval, tools.

### `harness/verification/`

**`verification/__init__.py`** - One-line docstring only. No imports.

**`verification/base.py`** - Verification primitives: `Check` (35), `Report` (51), `VerifyContext` (117), `overclaims` (136), `jnorm` (141). Imports: stdlib. Imported by: acceptance, orchestrator, verify, verification.engine, verification.formal, verification.providers.

**`verification/engine.py`** - Verification engine: plan (from contract only) -> validate verifier -> solve -> verify -> mutation test -> aggregate. `requirements` (61), `mutate` (71), `VerificationEngine` (164; `plan`, `verify` at 227), `render_solution` (333), `jsonable` (364, unused). Imports: verify, verification.base, verification.providers. Imported by: orchestrator.

**`verification/formal.py`** - Declarative bounded verifiers (Boolean CNF, integer linear constraints; optional z3). `InvalidSpec` (11), `require` (14), `BooleanCNF` (19, registered), `LinearInteger` (54, registered). Imports: verification.base, verification.providers. Imported by: verification.providers (line 919, to register these providers).

**`verification/providers.py`** - Provider registry and deterministic/executed providers. `Provider` (26), `REGISTRY` (37), `register` (40), `catalog` (45), `build_program` (107), `run_program` (115), `ExecutedProvider` (133), ~17 `@register`ed providers (ExactAnswer 175 ... ProseConsistency 888), `_dijkstra` (644), `_schedule_lower_bound` (722), `JsonSchemaProvider` (742), `validate_schema` (755), `jnorm_safe` (912, unused). Imports: verification.base; lazy tools and secure_fs (394, 398); `formal` (919). Imported by: orchestrator (1332), tools (517), verification.engine, verification.formal.

---

## 2. Production entry points

### 2a. CLI (`harness/cli.py`)

Entry: `python -m harness` -> `harness/__main__.py` -> `cli.main` (cli.py:522). Dispatch table is at cli.py:605-608.
`version` is handled inline (cli.py:600-602) and is not in the dispatch dict.

| Subcommand | Function (cli.py) |
|---|---|
| `probe` | `cmd_probe` (41) |
| `chat` | `cmd_chat` (169) |
| `run` | `cmd_run` (223) |
| `resume` | `cmd_resume` (240) |
| `serve` | `cmd_serve` (250) |
| `keys` | `cmd_keys` (306) |
| `memory` | `cmd_memory` (320) |
| `tasks` | `cmd_tasks` (345) |
| `jobs` | `cmd_jobs` (358) |
| `sandbox` | `cmd_sandbox` (393) |
| `hw` | `cmd_hw` (399) |
| `extensions` | `cmd_extensions` (404) |
| `session` | `cmd_session` (410) |
| `ingest` | `cmd_ingest` (421) |
| `search` | `cmd_search` (438) |
| `eval` | `cmd_eval` (447) |
| `bench-context` | `cmd_bench_context` (460) |
| `tune` | `cmd_tune` (473) |
| `basalt-inspect` | `cmd_basalt_inspect` (478) |
| `basalt-candidates` | `cmd_basalt_candidates` (485) |
| `basalt-control` | `cmd_basalt_control` (500) |
| `trace` | `cmd_trace` (510) |
| `version` | inline (cli.py:600-602) |

### 2b. HTTP routes (`harness/server.py`)

Route allow-list and scopes: `ROUTES` (server.py:140-156), enforced by `route_scope` (159) inside `Handler._gate` (~line 215).
Handlers: `do_GET` (server.py:241), `do_POST` (server.py:353). Unknown paths return 404 (`_gate`).

| Method | Path (regex as in ROUTES) | Scope | Handler location |
|---|---|---|---|
| GET | `/`, `/health` | none | do_GET 308 |
| GET | `/dashboard` | none | do_GET 258 (serves `dashboard.html`) |
| GET | `/v1/models`, `/models` | inference | do_GET 248 |
| GET | `/api/version` | inference | do_GET 251 |
| GET | `/api/tags` | inference | do_GET 253 |
| GET | `/api/ps` | inference | do_GET 256 |
| GET | `/status` | read | do_GET 310 |
| GET | `/v1/tasks` | read | do_GET 318 |
| GET | `/v1/tasks/{id}`, `/v1/tasks/{id}/timeline` | read | do_GET 320 |
| GET | `/v1/tasks/{id}/snapshot` | read | do_GET 295 |
| GET | `/v1/tasks/{id}/changes` | read | do_GET 278 |
| GET | `/v1/tasks/{id}/visual-compare` | read | do_GET 282 |
| GET | `/v1/events` | read | do_GET 332 |
| GET | `/v1/hardware` | read | do_GET 334 |
| GET | `/v1/sandbox` | read | do_GET 337 |
| GET | `/v1/jobs`, `/v1/jobs/{id}` | read | do_GET 339, 341 |
| GET | `/v1/evaluations`, `/v1/evaluations/{id}` | read | do_GET 261, 262 |
| GET | `/v1/workspace`, `/v1/workspace/file` | read | do_GET 265, 268 |
| GET | `/v1/artifacts/{id}/text` | read | do_GET 273 |
| GET | `/v1/artifacts/{id}/image` | read | do_GET 299 |
| GET | `/v1/backend/telemetry` | read | do_GET 291 |
| GET | `/v1/approvals`, `/approvals` | approve | do_GET 293, 349 |
| GET | `/v1/audit` | admin | do_GET 345 |
| GET | `/v1/memory` | admin | do_GET 347 |
| POST | `/v1/chat/completions`, `/chat/completions` (OpenAI wire), `/api/chat` (Ollama wire) | inference | do_POST 416-432 -> `run_harness` (485) or `passthrough` (558) for `model=raw` |
| POST | `/api/show` | inference | do_POST 376 |
| POST | `/v1/evaluations` | admin | do_POST 381 |
| POST | `/v1/evaluations/{id}/cancel` | admin | do_POST 384 |
| POST | `/v1/jobs` | admin | do_POST 387 |
| POST | `/v1/jobs/{id}/(pause\|resume\|cancel\|restart)` | admin | do_POST 398 |
| POST | `/v1/tasks/{id}/cancel`, `/v1/tasks/{id}/resume` | admin | do_POST 402 |
| POST | `/v1/memory/{id}/(approve\|reject\|delete)` | admin | do_POST 411 |
| POST | `/v1/approvals/{id}/(approve\|deny)`, `/approvals/{id}/(approve\|deny)` | approve | do_POST 363, 367 |

Auth: `Authenticator.check` (security.py:~140). Mode `required` by default (config `auth.mode`). Loopback without key allowed for some scopes (security.py:163).

### 2c. Main task-execution path (`harness/orchestrator.py`)

Call chain for `python -m harness run "<task>"` (the HTTP `/v1/chat/completions` path is the same from `Harness.ask` onward, via server.py:498):

1. `cli.main` (cli.py:522) -> `cmd_run` (223) -> `_harness` (36) -> `Harness.__init__` (orchestrator.py:106):
   `make_adapter` (adapters.py:649) for the backend; `SandboxManager` (sandbox.py:624) at orchestrator.py:124; `HybridRouter` (routing.py:157) at :128; roles via `build_roles` (roles.py:32); `_load_interop` (orchestrator.py:174) loads MCP/OpenAPI/CLI/plugin tools (interop.py) and `extensions.extension_tools` (orchestrator.py:118).
2. `_run_turn` (cli.py:136) runs `Harness.ask` (orchestrator.py:215) on a worker thread (cli.py:142).
3. `ask`: `parse_override` (routing.py:134) -> `HybridRouter.decide` (routing.py:163) -> `default_profile` (routing.py:192) -> `AdaptiveBudget` (budget.py:28) -> `store.create_task` -> `TaskState` (state.py:13) -> optional `acceptance.select` (acceptance.py:16) -> `_checkpoint` (orchestrator.py:1101) -> `_dispatch` (277).
4. `_dispatch` by mode:
   - `chat` -> `_chat` (554) -> `_generate` (448)
   - `standard` -> `_standard` (561) -> `_generate`
   - `autonomous` -> `_autonomous` (1170) -> `JobRunner.submit_dag` (jobs.py)
   - `multi_agent` -> `_multi_agent` (1180) -> `plan_dag` / `JobRunner.run_dag` (jobs.py)
   - `workflow` -> `_workflow` (1190) -> `load_workflow` (jobs.py:97), then recursive `ask` per step
   - default (`tools`, `verify_first`, `research`, `software`) -> `_agentic` (704)
5. `_agentic`: `compile_contract` (606, `_generate` role=planner) -> `make_plan` (642; `VerificationEngine.plan`, verification/engine.py) -> loop:
   - `_solve_until_candidate` (848) -> `_generate` (873) -> `_generate` calls `r.adapter.chat` (orchestrator.py:512) -> `OllamaAdapter.chat` (adapters.py:340) or `OpenAICompatAdapter.chat` (adapters.py:553) -> model inference over HTTP.
   - Each tool call -> `execute_tool` (1214): schema validation (`tools.validate`), idempotency lookup, `Policy.decide` (orchestrator.py:~1266, permissions.py:77), approval (`approver`, orchestrator.py:~1281; CLI `cli_approver` permissions.py:38, HTTP `ApprovalQueue` permissions.py:47) -> `tool.fn(tctx, args)` (orchestrator.py:1298) -> `t_*` in tools.py (registry at tools.py:789) -> execution via `SandboxManager` / `Provider.run` (sandbox.py:217 ff.) for exec tools, `secure_fs` for file tools, `web.safe_fetch` for network tools.
   - Candidate answer -> `_verify_candidate` (967): `store.add_candidate`, `VerificationEngine.verify` (verification/engine.py:227) which runs `verify.check_*` (verify.py), REGISTRY providers (verification/providers.py), mutation testing; optional model reviewer `_review` (1005, role=reviewer); optional operator acceptance `acceptance.check_all` (acceptance.py:37, orchestrator.py:987).
   - Then `_finish` (1082) sets status (`completed`, `completed_unverified`, `failed_verification`) or `_diverse_candidates` (1038) / repair loop continues.
6. `_checkpoint` (1101) -> `store.checkpoint` (store.py:342) at each loop iteration (orchestrator.py:735, 799, 823, 937, 945). `resume` (1107) reloads the latest checkpoint; entered from `cmd_resume` (cli.py:240) and `POST /v1/tasks/{id}/resume` (server.py:402-405).
7. `_finalize` (267): `store.add_message`, `store.finish_task`, `final` event; `Outcome.render` (orchestrator.py:65) prints the answer.

Subprocess entry points (not imports): `_guard.py` (sandbox.py:280), `_landlock_launcher.py` (sandbox.py:378), `browser_worker.py` (browser_container.py:20).

---

## 3. Disconnected code

Method: for every top-level public `def`/`class` in `harness/`, counted textual references in `harness/`, `acceptance/`,
`tests/`, `examples/`, `workflows/` and docs, excluding the definition line. Then each hit was checked for whether
the referencing site is itself live. Name-based grep under-reports decorator- or dict-wired code, so those were
checked by hand.

### 3a. No references at all (only the definition, or an `__all__` string)

| Location | Name | Notes |
|---|---|---|
| harness/verify.py:260 | `deterministic_checks` | Referenced only in `__all__` (verify.py:22). The engine calls the individual `check_*` functions directly (verification/engine.py:230-233). Dead aggregate. |
| harness/verification/engine.py:364 | `jsonable` | Zero references. |
| harness/verification/providers.py:912 | `jnorm_safe` | Zero references. |
| harness/routing.py:206 | `describe` | Zero references (other `describe` hits are `SandboxManager.describe()`). |

### 3b. Referenced only from tests (no production caller)

| Location | Name | Notes |
|---|---|---|
| harness/router.py:39 | `route` (and its `Route` dataclass, :26) | Only callers: tests/test_harness.py:21, 83-87. Production uses `router.classify_kind` (via routing.py:21, 79) and `KIND_PATTERNS`. `route()` is a superseded duplicate of `routing.heuristic` (routing.py:99). |

### 3c. Referenced only inside their own module (wired indirectly, not dead)

These are reachable, but a naive per-name grep would flag them. Each is wired through a dispatch table, decorator, or in-module caller:

- `cmd_*` (cli.py:41-510): via dispatch dict cli.py:605-608.
- `t_*` (tools.py:168-695; extensions.py:24-293): via `build_registry` (tools.py:789-867) and `extension_tools` (extensions.py:303-358).
- `gen_*` (evals.py:77-371): via `GENERATORS` (evals.py ~380) used by `build_tasks` (evals.py:386).
- Verification providers (verification/providers.py:174-888; formal.py:18, 53): via `@register` decorator, read through `REGISTRY`. Their class names appear nowhere else.
- Tests-only-referenced in tests but used in-module (test references and an in-module caller): `split_think`, `parse_text_tool_calls`, `OllamaAdapter` (used by `make_adapter`, adapters.py:649-653), `launch_options` (autotune.py:79, 86), `wilson`, `mcnemar_exact` (used by `summarize`/`run_eval`, evals.py:582, 616), `CycleError`, `validate_dag`, `next_run` (jobs.py), `HashingEmbedder`, `chunk_text` (retrieval.py), `RestrictedProvider`, `LandlockProvider` (sandbox.py:626), `check_address` (web.py:74).
- Other in-module-only helpers (e.g., `kill_tree`, `python_read_roots`, `symbols_for`, `python_symbols`, `detect_build`, `test_profile`, `suggest_profile`, `ContextReport`, `last_int`, `exact_integer`, `Signal`, `Printer`, `BrowserChannel`, `rpc`, `local_server`, `Outcome`, `Embedder`, `HTTPEmbedder`, `pack`, `TokenBucket`, `AuthDecision`, `parse_model`, `Wire`, `route_scope`, `re_words`, `PathBeneath`, `die`, `MCPError`, `SearchProvider`, `SearxSearch`, `BraveSearch`): all live through a caller in their own file that is reachable from `cli.main` or `server.Handler`.

### 3d. Unreachable from the package

- `acceptance/run_suite.py`, `acceptance/visual_demo.py`: not imported by `harness/` or `tests/`; run as `python -m acceptance.*` per docs/ACCEPTANCE.md. CI (`.github/workflows/ci.yml`) runs only `python -m unittest discover`.
- `workflows/`, `examples/`: data/example files, not referenced from code except through `jobs.load_workflow` on user-supplied names.

### 3e. Self-declared interface-only capabilities (no code)

`harness/extensions.py:345-353` (`CATALOG`) declares these as "interface-only" or "not implemented" with no implementing code (implementation column is `-`): desktop computer control (347), speech synthesis (348), compressed knowledge library (350), automated scientific experimentation (351), fine-tuning / adapters / distillation (352), prompt optimization (353). `multi-machine execution` (346) is listed as interface-only (job queue is single-machine SQLite).

---

## 4. TODO / FIXME / XXX / NotImplementedError / placeholder / stub / pass-only bodies

**TODO / FIXME / XXX / HACK / stub:** none in `harness/` or `acceptance/` (case-insensitive word search). The only textual hit is a prompt string, `harness/prompts.py:31` ("Never leave placeholders or TODO stubs in delivered code"), which is model instruction text, not a marker.

**NotImplementedError (all are abstract interface methods, not stubs):**
- `harness/adapters.py:235` - `Adapter.probe` (`# pragma: no cover - interface`)
- `harness/adapters.py:241` - `Adapter.chat`
- `harness/sandbox.py:218` - `Provider.run`
- `harness/verification/providers.py:34` - `Provider.run`

**"not implemented" / "interface-only" (declared, not code):** `harness/extensions.py:6` (legend), `harness/extensions.py:347-353` (see 3e).

**"placeholder" (non-stub uses):** `harness/interop.py:243` (comment: unfilled optional placeholder dropped), `harness/dashboard.html:3` (HTML input placeholder text).

**Pass-only function bodies (AST-verified):**
- `harness/server.py:192-193` - `Handler.log_message` (intentionally silences HTTP access logs; not a stub).

**Pass-only exception classes (not functions; not stubs):**
- `harness/calculator.py:14-15` (`CalcError`), `harness/coding.py:240-241` (`PatchError`), `harness/jobs.py:33-34` (`CycleError`), `harness/interop.py:22-23` (`MCPError` - has a `class` line but `pass` at 23), `harness/tools.py:63-64` (`ArgError`), `harness/verification/formal.py:11` (`InvalidSpec(ValueError):pass`).

**Other `pass` statements:** about 40 `pass` lines sit inside `except` blocks (swallowed errors; e.g., adapters.py:207, 412, 479, 626; sandbox.py:112-131, 173, 467, 493; store.py:212, 556; server.py:193, 457, 477, 482, 584). These are error-suppression sites, not unfinished code.

**Other stub-like items:** `harness/sandbox.py:508` says the Windows Job Object provider (`_WinJob`) is "Not exercised on the Linux CI". `harness/extensions.py` statuses: `browser_render`, `transcribe`, `comfyui_generate` are self-labelled "functional-unverified" (faster-whisper, ComfyUI and Chromium paths are not exercised by the build machine).

---

## 5. External dependencies

### Stdlib (used throughout; core runs on stdlib only per `requirements-optional.txt` header)

`argparse, array, ast, base64, builtins, collections, concurrent.futures, contextlib, contextvars, copy, csv, ctypes, dataclasses, datetime, decimal, difflib, fnmatch, fractions, gzip, hashlib, heapq, hmac, html, http.server, importlib, io, ipaddress, itertools, json, math, mimetypes, msvcrt (Windows only), os, pathlib, platform, queue, random, re, resource (POSIX only), runpy, secrets, select, shutil, signal, site, socket, sqlite3, ssl, stat, statistics, struct, subprocess, sys, tempfile, textwrap, threading, time, tokenize, tomllib (3.11+; guarded at verify.py:135 with a 3.10 fallback), typing, urllib, uuid`.

### Third-party (all optional, all guarded or lazily imported)

| Package (import name) | Where | Guard |
|---|---|---|
| `psutil` | hardware.py:29, 167 | `try/except` inside `ram_bytes`/`sample`; falls back to OS calls or reports None |
| `sympy` | verification/providers.py:519-523 | Imported inside a string-embedded program body run by the sandbox, not by the harness directly; `try/except ImportError` reports "unavailable" |
| `z3` (z3-solver) | verification/formal.py:91-92 | `try/except ImportError` returns `unavailable` |
| `pypdf` | retrieval.py:138; web.py:235 | Inside `try` blocks |
| `docx` (python-docx) | retrieval.py:152 (guarded); extensions.py:210 and ~223 (`doc_create`) | retrieval guarded; doc_create's imports sit inside the `try` at extensions.py:193 |
| `openpyxl` | extensions.py:224 (inside `doc_create`) | Same `try` as docx |
| `yaml` (PyYAML) | interop.py:222 | `try` block |
| `playwright` | browser_worker.py:7 (unguarded module level, but only runs as a subprocess); extensions.py:66 (inside `try`) | Worker isolation; tool-side import in `try` |
| `PIL` (Pillow) | visual.py:35, 68 (function-level, unguarded); extensions.py:309 gates registration with `_has("PIL")` | Callers handle `ImportError` (server.py visual-compare handler catches ImportError) |
| `faster_whisper` | extensions.py:248 (inside `try`); registration gated by `_has` at extensions.py:321 | Guarded |

Requirements file: `requirements-optional.txt` lists psutil, sympy, pypdf, python-docx, openpyxl, pyyaml, playwright, z3-solver, Pillow; faster-whisper is commented out. CI installs these and runs `python -m playwright install chromium` (`.github/workflows/ci.yml:17-18`).

No required third-party packages exist: every top-level import in the core path is stdlib.

---

## Summary of key findings

1. Every `harness/` module is reachable from `cli.main` through imports; the real question is function-level wiring. Only four public functions are truly unreferenced: `verify.deterministic_checks`, `verification/engine.jsonable`, `verification/providers.jnorm_safe`, `routing.describe`.
2. `router.route()`/`Route` (router.py:26, 39) are test-only; production routing is `routing.HybridRouter`.
3. `acceptance/run_suite.py` and `acceptance/visual_demo.py` are not imported by the package or tests; they are run manually.
4. The extension catalog (`extensions.py:345-353`) lists six or more capabilities as "interface-only / not implemented" with no code behind them.
5. No TODO/FIXME/XXX markers exist in `harness/` or `acceptance/`.
6. Only one pass-only function body (`server.py:192`, intentional log suppression). Abstract `NotImplementedError` sites are at `adapters.py:235/241`, `sandbox.py:218`, `verification/providers.py:34`.
7. The optional-dependency story is clean: all third-party imports are guarded; the core is stdlib-only.
8. Verification providers are registered by decorator (`@register`), so name-based grep under-counts them; they are live via `REGISTRY`.
9. `_WinJob` (sandbox.py:504) is self-declared as not exercised on the Linux CI.
10. Browser, PDF/docx/xlsx, transcription and ComfyUI paths are labelled "functional-unverified" in code; their live paths have no test coverage on the build machine.
