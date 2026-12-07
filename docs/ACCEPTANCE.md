# Reproducible acceptance procedures

Run in the extracted repository. Copy `examples/basalt-local.json` to `harness.json` and replace URL/model ID with values actually advertised by the engine. Set verified context and output reserve. Use a disposable workspace, trusted container images and no credentials in source files. `python -m harness --config harness.json basalt-inspect` records installed version/help; `probe` and `sandbox` record capabilities. For Docker/vision setup see VISUAL.md.

A. Reasoning / H. Objective preservation:
```
python -m harness --config harness.json eval --conditions raw,prompt,tools,tools_verify,full,full_no_review,full_no_repair,full_fixed_profile --repeats 3 --seed 2026 --out evals/unrestricted
python -m harness --config harness.json eval --conditions raw,prompt,tools,tools_verify,full --repeats 3 --seed 2026 --compute-tokens 8192 --out evals/fixed
```
Inspect per-task correctness and constraints, not just aggregate. Same model/quantization must be independently confirmed. No held-out comprehensive suite yet.

B. Visual development:
```
python -m acceptance.visual_demo --config harness.json --out evals/visual-castle
```
Requires live model and offline browser container. Runner creates a new disposable workspace and state directory, allows edits there but denies unsafe execution and external actions. It exports trace, screenshots and run data. A write between successful renders is evidence of iteration, not proof of a good castle or verified correction. Offline project needs local Three.js assets; supply the library in the project through an authorized workflow if unavailable. No live acceptance run performed here.

C. Context:
```
python -m harness --config harness.json bench-context --lengths 8192,16384,32768,65536,131072,262144,524288 --out evals/context
```
Requested sizes are estimates; skip those exceeding usable capacity; actual token counts and native telemetry govern conclusions. Follow-up cache timing is measured only if backend available.

D. Recovery and E. Security:
```
python -m unittest tests.test_continuation.RecoveryAndAdmission tests.test_sandbox_security tests.test_v030 -v
```
For live recovery, interrupt a running `run` after a checkpoint and then `python -m harness --config harness.json tasks` followed by `python -m harness --config harness.json resume TASK_ID`. Confirm work and constraints persist. Do not equate skipped security tests with passed.

F. Optimization:
```
python -m harness tune baseline.json candidate.json --out evals/tune --profile balanced
```
Use operator-verified configs with identical local model package hashes, quantization and sampling. For external servers without accessible packages, `--allow-unverified-identity` explicitly marks that comparison unverified. Unknown/behavior-changing option differences require `--allow-behavior-changes`. The command does not invent engine flags or apply a winning setting. No live optimization result here.

G. Simple task:
```
python -m harness --config harness.json run "Hello" --json
```
Verify a direct route and no reviewer/tool invocation in stored trace.

Dashboard: `python -m harness --config harness.json keys create --scopes read,inference,admin,approve`, then `python -m harness --config harness.json serve`. Open http://127.0.0.1:8765/dashboard and enter the key. Do not expose this service publicly without reviewing SECURITY.md.

Run the staged acceptance procedures with one command:

```
python -m acceptance.run_suite --config harness.json --out evals/acceptance --tuning-configs baseline.json candidate.json --visual-assets path/to/trusted/local-assets
```

Select `--stages D,E` for local recovery and security regressions. Each stage records actual execution or a blocker, not automatic semantic success. Local assets are copied into a disposable workspace; no network dependency install is implicit. For trace metadata export use `python -m harness --config harness.json trace export TASK_ID --out trace.jsonl`; validate/replay with `python -m harness trace replay trace.jsonl`. `--include-content` is an explicit privacy-sensitive opt-in.


## Category-complete evaluation and context/workload benchmarks (0.3.0)

Use the same advertised model and quantization for each arm, and a fresh output directory. Save the model/engine identity with the result. The held-out split is opt-in; do not tune against it.

```sh
python -m harness --config harness.json evals list
python -m harness --config harness.json evals run --conditions raw,prompt,tools,tools_verify,full,multi_agent --arms unrestricted,fixed --compute-tokens 8192 --trials 3 --seed 2026 --splits dev --parallel 1 --out evals/category-comparison
python -m harness --config harness.json evals report --out evals/category-comparison
python -m harness --config harness.json evals verify --out evals/category-comparison
python -m harness --config harness.json bench-workloads --repeats 3 --seed 2026 --out evals/workloads
python -m harness --config harness.json bench-agent --repeats 3 --seed 2026 --out evals/agent-workloads
python -m harness --config harness.json bench-context --lengths 8192,16384,32768,65536,131072,262144,524288 --depths 0.1,0.5,0.9 --out evals/context-raw
python -m harness --config harness.json bench-context --agent --lengths 8192,16384,32768,65536,131072,262144,524288 --depths 0.1,0.5,0.9 --out evals/context-agent
```

The context target is requested, not actual measured tokens; use observed token counts and unsupported-capacity rows. The tool probe requires a correct calculator invocation and result, not merely a lucky answer. The instruction-retention probe enforces the requested output format. Unsupported graders and unavailable native telemetry must remain unavailable rather than become fabricated zeroes or passes. Run the documented acceptance demos in addition to these commands.

## Managed configuration search and experimental Windows transports

```sh
python -m harness --config harness.json tune-search --profile balanced --max-trials 16 --rounds 2 --confirmation-runs 2 --out evals/tune-search
```

The search launches managed instances sequentially; it requires a locally verified engine/model and free resources. An optional --space JSON object maps advertised option names to approved value lists. Behavior-changing flags are excluded by default. A recommendation requires paired fresh confirmation and no regression on previously correct matched tasks. Recommendations are not automatically applied. Record actual trial failures, resource measurements and candidate identity; do not infer the optimum from the bounded search. For experimental Windows Sandbox/Hyper-V transport prerequisites and explicit live smoke commands, see [WINDOWS_VM_TRANSPORTS.md](WINDOWS_VM_TRANSPORTS.md).
