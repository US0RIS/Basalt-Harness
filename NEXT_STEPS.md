# Remaining engineering work

Ordered by value, based on what the completion pass actually verified on the operator machine (Windows, RTX 5080, Basalt v0.6.2, Qwen4-35B-A3B):

1. **Strong isolation on this host.** Start a Docker/Podman daemon (or implement a verified native Windows isolation provider) so container isolation, the networkless browser worker, strong verification and isolated evaluation grading can actually run. Everything currently fails closed correctly, but stays unexercised end to end.
2. **Live managed-engine lifecycle.** The harness validated against the operator-started server; next, exercise `auto_start`/managed launch, crash detection and restart of a harness-owned engine, and the authorized native controls (sleep/wake/VRAM/answer-now) against the installed engine.
3. **Full evaluation program.** The completion pass ran reduced live conditions (see BENCHMARK_RESULTS.md). Run the full condition set with repeats, fixed-compute and unrestricted-compute arms, the context benchmark across 8K–512K, and tuning comparisons with operator-verified configs; publish all raw evidence.
4. **Autonomous visual development end to end.** Acceptance B (visual castle-style task) needs the offline browser container plus a live model; then complete perceptual regression, renderer-statistics profiling and the iterate-until-verified loop demonstration.
5. **Native Windows isolation research.** Restricted-token/AppContainer/ACL/Hyper-V providers, or an explicit verified VM/container requirement, so Windows can offer more than Job Object containment.
6. **Remaining platform matrix.** macOS validation and actual CI runs on all three platforms; lock dependencies reproducibly.
7. **Dashboard depth.** Live browser validation of the dashboard UI itself, streaming reconnect/backpressure under load, and the workspace IDE features beyond current previews.

Do not certify release completion until the original ledger (REQUIREMENTS_LEDGER.md) is closed for the items above.