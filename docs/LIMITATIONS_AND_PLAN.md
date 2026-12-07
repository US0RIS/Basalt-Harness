# Remaining defects, limitations and continuation plan

## Not established

- **Measured intelligence gain: partially established.** The completion pass ran live evaluations on the operator machine (Basalt v0.6.2, Qwen4-35B-A3B): see BENCHMARK_RESULTS.md for actual conditions, tasks and numbers. The full condition/repeat program is still outstanding; treat single-run differences as indicative, not conclusive.
- **Windows paths — completion-pass status:**
  - Job Object memory limits: executed (containment test passes on Windows);
  - shell commands: executed live (approval-gated under guarded isolation);
  - `taskkill` tree-kill, `.bat` launchers, Docker volume mounts with drive letters, `signal` handling in `serve`: still not executed here.
- **Docker provider:** written and wired into the self-test, but not run here (no daemon).
- **faster-whisper and ComfyUI tools:** written, not run here.

## Known limitations (by impact)

1. **Verification depends on the planner writing good checks.**
   - Plan validation and mutation testing catch weak or wrong verifiers, but cannot guarantee coverage of the *user's* intent.
   - Open-ended tasks (essays, advice) get only text checks and optional model review, reported as such.
2. **Same-model review.** The default reviewer is Qwen4 itself, so it shares blind spots. Configure `roles.reviewer` with a different model if one fits in memory.
3. **Windows without Docker has no strong sandbox.** The audit-hook guard is best-effort, so code execution asks for approval. AppContainer or restricted-token isolation is not implemented.
4. **Token counting on Ollama is estimated before sending.** Ollama has no tokenize API. The estimate is calibrated after every call; llama.cpp gives exact counts.
5. **Router heuristics are English-centric.** Non-English requests depend more on the model classifier.
6. **Research:**
   - no semantic entailment check between claims and sources, only quote matching;
   - no automatic multi-source corroboration;
   - search needs a configured provider (SearXNG or Brave).
7. **SQLite is single-machine.** Job workers must share one database on one host; there is no multi-machine execution.
8. **No encryption at rest** for `.harness/` (memory, logs, artifacts).
9. **MCP:** stdio transport only. HTTP/SSE transport, resources and prompts are not consumed.
10. **Coding:** no LSP/DAP integration, no git worktrees, no coverage measurement. Patches must be unified diffs.
11. **Requirement changes do not automatically invalidate downstream DAG nodes.**
12. **Benchmark tasks are modest in number** (26 per seed: 8 fixed + 18 seeded generators). Use several seeds and repeats for statistical power.

## Prioritized continuation plan

1. **Measure.** On the RTX 5080:
   ```
   python -m harness eval --repeats 5 --seed 1
   python -m harness eval --repeats 5 --seed 2
   python -m harness bench-context
   ```
   Keep only the features whose paired McNemar comparisons show a benefit; tune profiles from the data.
2. **Strong sandbox on Windows without Docker:** AppContainer/LPAC process creation, or a WSL2 Landlock provider (run the Linux provider inside WSL).
3. **A different-model reviewer and verifier author by default** when a second model fits (e.g. a small coder model), with measured false-accept and false-reject rates of the reviewer.
4. **Entailment checking for citations** (NLI with a small local model) and cross-source contradiction detection.
5. **Exact token counting for Ollama:** load the model's tokenizer via `tokenizers` when available.
6. **Requirement-change propagation:** contract diffs invalidate affected DAG nodes and verifications.
7. **MCP over HTTP; LSP integration; git worktrees** for isolated software tasks.
8. **Encryption at rest** (OS keychain-held key) and retention policies.
9. **Event-triggered jobs** (file watch, webhook) and notifications.
10. **Multimodal tools** (image regions, OCR) once a vision-capable local model is chosen.
