# v0.3.0 continuation — implementation and validation status

Work is on `complete-v0.3.0`, draft PR #1. Main is unchanged. The original specification remains the acceptance target. This is not a release certification.

## Implemented in continuation
- Cross-platform trusted-root path handling, packaging glob compatibility, resolver-independent numeric hostname rejection, dashboard draft preservation and localhost readiness-probe changes.
- Ubuntu 24.04 browser and isolation CI setup, limited-vs-strong Landlock tests.
- Candidate verification refuses in-process fallback, terminates hung candidates, bounds transport queues and distinguishes incomplete proof.
- Independent mathematics and executable-code workload grading, deterministic image workload, repeated autonomous development benchmark, agent context benchmark.
- Actual PCIe link/throughput queries, NUMA topology discovery, scheduler load-cost observations and tool resource admission.
- Browser-side computed color and spacing assertions across browser providers.

## Evidence actually observed
- Nine focused platform regression tests passed in a local reconstruction from the prior clean archive, with platform fixes applied. This is not a checkout of the final GitHub branch.
- Focused candidate spawn-denial, hung-candidate, property and proof tests passed in the local reconstruction; a wider subset was interrupted by the execution timeout. Do not count that subset as a passing suite.
- GitHub Actions 47734363872 on b0beccd exposed real Linux/macOS failures.
- GitHub Actions 47736327377, macOS Python 3.11, job 146357116299: 592 tests, 5 errors, 28 skipped. Four subprocess localhost readiness timeouts and a path-alias regression test remained. The latter test now uses the canonical target path. The subprocess timeouts remain unresolved.
- The subsequent Linux runner/browser changes and implementation commits require fresh CI results. No live GPU, full-system acceptance, or sustained-agent measurements were obtained during this continuation.

## Remaining
The canonical coverage ledger records implementation advances conservatively as partial. Windows Sandbox and Hyper-V isolation providers remain unimplemented; no untested provider is represented as strong. Exact per-token latency is not inferred from transport chunks, and NUMA discovery is not a demonstrated NUMA tuning implementation. Live evaluation, release packaging smoke, full context sweep, real-model autonomous visual development, managed-engine crash recovery, all acceptance gates, and independent final audit remain open.

## Continuation pass 3 (2026-12-06)

Six implementation commits:
- `c800a553`: required context protection, independently recoverable duplicate spans, hash-checked recovery and transitive evidence dependencies.
- `428ff798`: durable code-change ledger with full diff artifacts and before/after hashes, including transactional patch rollback state.
- `d6c50b3`: model-free exact arithmetic, validated dependency-ordered planning, specialist role selection evidence and bounded evidence retrieval / reasoning adaptation.
- `707cd280`: explicit native-schema rejection fallback with honest enforcement metadata.
- `3752bf4b`: DAG dependency propagation, dashboard graph and targeted admin-only failed-node retry.
- `dacff023`: resource-bounded exact calculator, including intermediate bounds and local Decimal context.

Local targeted regression groups: 24 coding/context/recovery tests, 10 adaptive allocation/execution tests, 7 schema/adapter tests, 3 task-graph tests, and 5 calculator tests (7 adaptive tests re-run). All passed in a local reconstruction of the clean archive with relevant changes; this is not a checkout of the complete branch. Relevant committed source and test blob hashes were checked against local files where identical; orchestrator, adapters and dashboard include other earlier branch edits. Dashboard script syntax checked with Node; no local Playwright Chromium installation for a browser interaction run.

GitHub Actions was restored by the operator. Run 47744081415 passed its quick and packaging jobs before it was superseded by newer pushes; full matrix not established. Latest full-branch results pending. No live local-model acceptance or target Windows isolation tests were performed.

Coverage before: {"partial":220,"not_applicable":18,"implemented":613,"not_implemented":2}.
Coverage after: {"partial":209,"not_applicable":18,"implemented":624,"not_implemented":2}.
Eleven implementation requirements closed on focused tests and code inspection, five advanced but retained as partial. Completion still requires remaining implementation and validation; no spec requirement removed or waived.


## Continuation pass 4 (2026-12-06)

- 7212b258: additive revision-checked admin verification amendments and durable completion records; 5 focused tests passed.
- 2ed712bb: cancellation before admission no longer reserves side-effect idempotency; 3 durability tests passed.
- e7de8690: verifier-ranked bounded tree search; 2 focused tests passed.
- 53ee398a: instruction retention and actual tool-call benchmarks; 3 new focused tests passed plus existing context smoke.
- ac0a6627: DNS-independent loopback fixtures, readiness diagnostics and child pipe teardown; 7 lifecycle/security tests passed locally, 5 dev-server tests repeated with ResourceWarning treated as error.

These local runs used a reconstructed archive with relevant patches, not a full final branch checkout. CI run 47745298595 on 1bfb0f0 passed package smoke and all 43 quick tests. macOS 3.11: 629 tests, 2 failures, 4 errors, 29 skips. The failures are addressed or investigated as above; no final matrix pass asserted. Historical live operator benchmarks are now accurately summarized in root docs, and API/plugin/evaluation docs updated.

Coverage before: {"partial":209,"not_applicable":18,"implemented":624,"not_implemented":2}.
Coverage after: {"partial":186,"not_applicable":18,"implemented":647,"not_implemented":2}.
Documentation deliverables closed where updated; runtime closures based on focused tests, not real-model acceptance. Windows Sandbox/Hyper-V, full live context sweep and acceptance, final cross-platform validation and other incomplete requirements remain.
