# Basalt Harness 0.3.0 — development release

A local-first, verification-first runtime around **Qwen4 35B A3B** (or any local model). It sits between Basalt and the inference backend.

```
Basalt ──► harness :8765 (OpenAI + Ollama protocols, authenticated) ──► Ollama / llama.cpp / vLLM / … ──► model
           route → budget → contract → frozen verifiers → sandboxed tools → verify → repair/strategy → render
```

The core is Python standard library only. The optional extras are listed in `requirements-optional.txt`.

- **Setup:** `docs/INSTALL.md` (Windows first).
- **How it works:** `docs/ARCHITECTURE.md`.
- **API:** `docs/API.md`.
- **Security and threat model:** `docs/SECURITY.md`.
- **What is and isn't implemented:** `SPEC_COVERAGE.md`.
- **Known gaps and next steps:** `docs/LIMITATIONS_AND_PLAN.md`.
- **Actual test output:** `TEST_RESULTS.md`.

> **Development checkpoint:** live-model accuracy, native Basalt performance and full security validation are unproven. See [TEST_RESULTS.md](TEST_RESULTS.md), [CAPABILITY_MATRIX.md](CAPABILITY_MATRIX.md), [SECURITY.md](SECURITY.md), and [KNOWN_LIMITATIONS.md](KNOWN_LIMITATIONS.md). Historical docs may describe v0.2.0 behavior.

For the dedicated Basalt adapter, copy `examples/basalt-local.json` to `harness.json`, set the exact model ID and actual server URL, then run `python -m harness --config harness.json probe`. Native Basalt flags are not assumed. Browser and vision are opt-in; see the new root reports. Back up existing state before upgrading.

## Quick start (Windows)

1. Run `install.bat`, then edit `harness.json`. Set `model` to your exact tag and choose a `num_ctx` your hardware can hold.
2. Run `probe.bat`. It checks the backend, capabilities, sandbox self-test, hardware, KV-cache estimate and speed.
3. Run `serve.bat`. Copy the API key it prints once.
4. In Basalt, set the base URL to `http://127.0.0.1:8765/v1`, the API key to that key, and the model to `basalt-harness`.
   - For Ollama-protocol clients that can't send keys, set `"auth": {"mode": "local-trusted"}` and use `http://127.0.0.1:8765`.

For a strong code sandbox on Windows, install Docker Desktop and run `docker pull python:3.12-slim`. Without it, every code execution asks for your approval.

## What it does with a request

| Mode | Chosen for | Behaviour |
|---|---|---|
| `chat` | greetings, small talk | streamed, no tools |
| `standard` | writing, explanation | one reasoned generation + text checks (review on high/max) |
| `tools` | files, execution, simple calculation | tool loop |
| `verify_first` | anything with a checkable answer (math, puzzles, constraints, algorithms) | frozen verification plan → structured solution → executed verification → repair |
| `research` | needs sources | web/doc tools, evidence ids, quote-checked citations |
| `software` | repository work | repo map, symbols, read-before-write, patches, tests, test-weakening guard |
| `autonomous` | long-running or recurring | durable background job (task graph) |
| `multi_agent` | big decomposable work | foreground task graph across model roles |
| `workflow` | your JSON workflows | each step is a full harness turn |

Routing is a hybrid: deterministic features decide most requests, and a cheap model classification is used only when they are inconclusive. You can always override it:
- in chat: `/mode research …`, `/profile max …`, `/direct`, `/agent`;
- in the model name: `basalt-harness:software@high`.

## Effort profiles

`speed`, `balanced`, `high` and `max` scale iterations, repairs, candidates, mutation tests and thinking, and are further scaled by estimated difficulty. Measured progress earns extra repair rounds.

When the harness detects stagnation (repeated calls, unchanged failures, oscillating values, repetitive reasoning), it changes strategy instead of asking for more of the same: reframe → fresh restart → independent candidates ranked by verification → stop.

## Verification (the core)

1. **Plan first.** Before the model solves anything, a planner role writes verification from the task contract alone:
   - exact recomputation;
   - exhaustive decision-tree simulation;
   - constraint search;
   - Dijkstra;
   - schedule checks;
   - hidden unit tests;
   - property and differential tests;
   - SymPy;
   - JSON Schema;
   - acceptance predicates, or a custom verifier.
2. **Self-validation.** The plan is checked against known-good and known-bad examples, then hashed and frozen. The solver never sees it and cannot change it.
3. **Sandboxed execution.** Model-written verifier code runs in the sandbox, never in the harness.
4. **Mutation testing.** After a pass, mutated solutions must be rejected; otherwise the verifier is "too weak to count as proof".
5. **Rendering from verified state.** The final answer is checked against the submitted structure, and the harness renders the validated structure itself.

| Status | Meaning |
|---|---|
| Deterministically verified | All objective checks passed, mutation-tested |
| Partially verified | Some hard checks passed; objective not fully covered |
| Independently reviewed | Model judgement only — labelled, never called proof |
| Supported by external evidence | Quotes matched retrieved sources |
| Unverified | Nothing applicable was checked |
| Verification failed | Reported with the concrete failing cases |
| Verification unavailable | A planned verifier could not run |

The Qwen4 counterfeit-coin failure is a regression test:
- **The error:** after a right-heavy first weighing, the tree's second-weighing branches were reversed, while the prose claimed all 24 states were verified.
- **What the generic engine catches:**
  - the 5 failing states;
  - the contradictions between the table and the tree;
  - the overclaim.
- **What happens next:** the harness hands those failures back for repair and accepts only the corrected tree.

## Security in one paragraph

Isolation is measured, not assumed. A provider counts as a sandbox only after its self-test shows that reading outside, writing outside and network access are all blocked:
- **Linux:** Landlock + network/PID namespaces;
- **any OS with a daemon:** Docker/Podman.

Untrusted content escalates side effects to approval. Every endpoint needs a scoped key: `local-trusted` mode exists for keyless clients, and admin and approval endpoints still need a key there. Secrets are redacted everywhere they could be stored or shown. Details: `docs/SECURITY.md`.

## CLI

```
python -m harness probe | sandbox | hw | extensions | version
python -m harness chat [--show-thinking]
python -m harness run "task" [--mode M] [--profile P] [--json]
python -m harness serve [--host H --port P] [--no-workers]
python -m harness resume <task_id>        # continue an interrupted task from its checkpoint
python -m harness tasks
python -m harness jobs submit|list|show|pause|resume|cancel|restart|worker [--dag] [--every S] [--daily HH:MM]
python -m harness keys create|list|revoke [--scopes inference,read,approve,admin]
python -m harness memory list|add|approve|reject|delete|export [--store S] [--key K]
python -m harness session fork <session_id> [--at m42]
python -m harness ingest <path> ; python -m harness search "query"
python -m harness eval [--conditions raw,prompt,tools,tools_verify,full] [--repeats N] [--seed S]
python -m harness bench-context [--lengths …] [--kinds needle,multi_needle,superseded,distributed,aggregate]
python -m unittest discover -s tests -v
```

## Configuration

Copy `harness.example.json` to `harness.json`; every key in it shows its default. Main groups:

| Group | Keys |
|---|---|
| Backend | `backend`, `base_url`, `model`, `num_ctx`, `reserve_output`, `sampling` |
| Behaviour | `profile`, `router_model_classifier`, `roles` (per-role backend/model/sampling), `reviewer` |
| Safety | `policy` (allow/ask/deny per action class), `taint_escalation`, `sandbox` (provider, docker image, memory, processes), `auth` (mode, rate, body size, concurrency, allow_remote) |
| Capabilities | `web` (search provider, allow_hosts), `embeddings`, `interop` (MCP servers, OpenAPI, CLI tools, plugins), `jobs`, `workflows_dir`, `developer_mode` |
| Basalt | `basalt.engine_dir`, `basalt.models_dir`, `basalt.auto_start`, `basalt.launch_argv`, `basalt.python` (interpreter for the engine's `serve/` package; empty = discovered empirically and verified by importing jinja2), `basalt.model_path`/`basalt.config_path` + `basalt.engine_options` for managed launches |

An interop example is in `examples/interop_example.json`. Example workflow: `workflows/research_report.json`. Example plugin: `examples/plugins/word_count.py`.

Bump `harness.__version__` (and `PROMPT_VERSION` when prompts change) on every revision.

### Revised v0.3.0 execution paths

- Start authenticated service and visit `/dashboard` for live task/job controls, approvals, artifacts and telemetry.
- Inspect the installed Basalt engine with `python -m harness --config harness.json basalt-inspect`; native diagnostics and session affinity are supported subject to installed version. The report includes the discovered `serve` Python interpreter (`serve_python`): `basalt serve` needs an interpreter that can import jinja2, which is not always the default `python3`. Set `basalt.python` to override discovery. Point `base_url` at the server's OpenAI-compatible prefix (for example `http://127.0.0.1:8080/v1`); the engine also answers diagnostics on root paths (`/health`, `/metrics`, `/slots`, `/props`, `/v1/status`).
- See [visual setup](docs/VISUAL.md), [acceptance procedures](docs/ACCEPTANCE.md), [original specification coverage](REQUIREMENTS_LEDGER.md) and [known limitations](KNOWN_LIMITATIONS.md). Root reports supersede older documentation. The original definition of success remains unproven; no claim of production readiness or full specification completion.

### Additional v0.3.0 interfaces

```
python -m harness --config harness.json basalt-inspect
python -m harness --config harness.json basalt-control load --authorize --target-model MODEL_ID
python -m harness --config harness.json trace export TASK_ID --out trace.jsonl
python -m harness trace replay trace.jsonl
python -m acceptance.run_suite --config harness.json --out evals/acceptance
```

Native controls require explicit operator authorization and a loopback server. `answer-now` is a native reasoning-shortening request, not cancellation. Configure optional `roles.code`, `roles.research`, `roles.utility`, and `roles.verification` like existing roles; these route real generation calls. Optional `scheduling.roles.<role>.reserve_ram_mb` and `reserve_vram_mb` conservatively reserve admission capacity; they do not allocate device memory. Trace export excludes content by default. See the current root reports for exact gaps and validation status.
