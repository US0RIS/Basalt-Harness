# Shared brief for implementation workstreams (v0.3.0 completion)
Repo: this git repo (you are in an isolated worktree). Python stdlib-first package `harness/`. Tests: `python -m unittest tests.<module>`.
Authoritative scope: SPECIFICATION.md (requirement ids in reports/v030-completion/requirements.json; audit records in
reports/v030-completion/audit/coverage-*.json explain each gap).

Rules:
- Implement real functionality wired into production execution paths (CLI/server/orchestrator/eval runner). No stubs,
  no interfaces-only, no doc-only "implementations". Never invent Basalt engine flags/endpoints/telemetry: the engine's
  real surface is in reports/v030-completion/basalt-capabilities.md.
- Do not weaken existing tests or reduce scope. Add focused tests for every change (real Chromium/sandbox where the
  feature is real; scripted adapters only for orchestration logic).
- Do NOT use the GPU/live Basalt model (127.0.0.1:8080) or stop any server; live runs are coordinated by the lead.
  Do not touch Ollama.
- Keep files LF. Before finishing: merge latest master into your branch (`git merge master`; resolve with
  `python tools/lf_merge.py <file>` for EOL-only conflicts), run your new tests plus the modules you touched, commit.
- Report: changed files, exact test results (counts), what remains unfinished and why (be explicit), and per-requirement
  id what you implemented (file:symbol + test name) so the lead can update the coverage ledger.
