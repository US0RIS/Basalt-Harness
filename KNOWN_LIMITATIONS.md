# Known limitations — v0.3.0 specification not complete

The original specification and acceptance gates remain in force. The current branch is a development PR, not a release certification.

- Historical operator-machine evidence exists on Windows/RTX 5080/Basalt 0.6.2. Docker Desktop was reachable during the environment inventory and native AppContainer code exists; neither fact proves all strong-isolation paths on every platform. Restricted Token investigation remains incomplete. Experimental Windows Sandbox and Hyper-V container transports exist, but real Windows launch, isolation tests, process/disk limits and writeback remain incomplete; neither transport is automatically selected or eligible for strong grading. Do not execute model-authored verification in-process when the required isolation is unavailable.
- Managed-engine lifecycle is exercised by process fixtures; real managed-engine crash/recovery and sustained GPU workloads still need current-revision evidence. External engines are not terminated by the harness.
- Transport chunk intervals are not individual token latency. Missing native counters, GPU bandwidth and NUMA tuning measurements remain unavailable. A bounded managed tuning search with matched confirmation exists; live stability/quality validation across launch knobs remains open.
- Two historical live context-fit samples are not a reliable 512K guarantee. Full raw/agent sweep, instruction retention, actual tool reliability, measured prefix reuse and long-term context behavior remain open.
- Real-model comparative reasoning, autonomous visual development, multi-agent benefit, multi-hour autonomous jobs and acceptance A–H are not established. Fixture results do not demonstrate model intelligence gains.
- Visual support includes image validation/tiling, browser observations and deterministic checks, but complete real-model visual feedback and performance optimization remain open. Model-specific image accounting, general camera/lighting/artifact verification and full IDE/live-preview functionality are incomplete.
- Dashboard and role routing are implemented in part. Revision-checked running task budget edits and structured browser/test/profile evidence are implemented; browser-level integration on the final revision, general standalone retry and evaluation trend views remain open.
- Backend compatibility beyond the verified Basalt/Ollama paths is not exhaustively live-tested; a negotiated generic API fallback is not a vendor guarantee.
- The earlier macOS subprocess and durability failures were resolved on 69b329a3 (all three macOS jobs passed 638 tests, 29 skipped per job). Full final Windows/macOS/Linux matrix and individual skip analysis remain open.
- Trusted plugins execute in the harness process. Do not assume arbitrary plugins, model-authored commands or external applications are sandboxed. Independent security review and the final release validator remain required.

See TEST_RESULTS.md, BENCHMARK_RESULTS.md, NEXT_STEPS.md and the per-requirement coverage.json for evidence and remaining work.
