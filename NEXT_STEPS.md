# Remaining engineering work — v0.3.0

The full original SPECIFICATION.md is the release target. The continuation branch implements additional runtime features and fixes, but is not release-ready. See reports/v030-completion/continuation.md and coverage.json.

1. Resolve outstanding CI errors, including macOS subprocess readiness; run the full Linux/macOS/Windows matrix on the final revision and inspect skips individually.
2. Complete native Windows Sandbox and Hyper-V isolation research and providers where applicable. Require actual isolation self-tests; do not conflate process containment with strong isolation.
3. Exercise managed Basalt launch, crash detection, restart, restoration and native controls on a real engine. Confirm target-machine strong isolation and browser provider availability.
4. Run the full original evaluation matrix, repeated fixed/unrestricted compute comparisons and real 8K–512K context sweep. New benchmark-workloads, bench-agent and bench-context --agent commands provide additional measurement paths, not results.
5. Run autonomous visual development and renderer statistics/profiling acceptance with a real model and isolated browser.
6. Complete exact engine-side token timing, NUMA tuning where supported and mixed CPU/accelerator workload validation.
7. Close all remaining partial ledger obligations, rerun release packaging/smoke, execute acceptance A–H and obtain independent final audit before release certification.

No acceptance requirement is waived.
