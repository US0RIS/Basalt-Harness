# 0.3.0 — development release

## Completion and continuation passes (December 6, 2026)

- Added persistent subagent runtime, shared board, role-specific models and dependency-aware job DAGs; targeted failed-node retry preserves successful branches.
- Extended durable checkpoints, recovery, idempotent side effects, explicit completion decisions and operator-only verification-plan amendments.
- Added adaptive planning, model-free bounded arithmetic, verifier-guided tree search, evidence-directed repair and loss-aware context compaction.
- Expanded dashboard APIs and views, image evidence tooling, visual assertions, independent workload grading, agent/context benchmarks, PCIe and NUMA discovery.
- Native AppContainer and Linux/Docker providers require observed self-test evidence; unsupported Windows Sandbox/Hyper-V configurations remain open.
- Cross-platform path fixes and CI packaging/quick regression jobs. Full final platform matrix and live-model acceptance are not certified.

See reports/v030-completion/continuation.md for revision-specific evidence. Earlier development history follows.


This is a partial implementation of the v0.3.0 specification, not a production-ready release. Existing v0.2.0 modules are retained. The following changes are substantive:

- Evaluation: remove unrestricted inline Python grading; isolate individual function cases in a self-tested Docker/Podman container with empty workspace and single-process limit; compare expected values on the host. Export CSV and JSON in addition to JSONL and Markdown. Separate unavailable scores from wrong answers.
- Verification: require self-tested strong isolation for model-authored Python; retain invalid/unavailable checks in frozen plans, require a clean non-truncated executed result. Test-only trusted fixtures exercise verifier algorithms and orchestration separately from isolation.
- Isolation: reject strong claims without full namespace coverage and self-testing; verify TCP and UDP probes and that explicit probe environment is present; strip ambient environment from shell subprocesses. Restricted Python guard additionally checks cached-module imports. Windows Job Objects remain resource containment, not strong isolation.
- Browser: opt-in rendering, pinned GET/HEAD transport, bounded responses, fresh browser context, service-worker/WebSocket blocking, no ambient browser credentials, limited interaction and screenshot options. No OS-level browser sandbox established.
- Vision: persistent screenshot references, task/path/hash checks, PNG header and size checks, actual OpenAI-compatible image URL payloads, image-token estimates and artifact-backed message construction.
- Context: group parallel tool transactions, avoid budget double counting, move mutable working state after stable prefix; image-aware accounting. No measured cache reuse.
- Basalt: separate adapter identity, installation/package inventory, explicit operator-supplied launch argv, health and ownership-aware process management using standard OpenAI-compatible transport. Native API and tuning not validated.
- Add regression tests and a cross-platform CI definition (not run here).

## Continuation of v0.3.0

- Documented Basalt native health, metrics, slots and X-Session-Id support; actual HTTP fixture tests, installation inspection, cached-token and timing telemetry. Generation remains on the documented chat interface.
- Offline static project preview with a network-disabled Docker worker, read-only project mount, self-test gate and no host fallback. Explicit weak host mode remains available for trusted content. Browser profiling, actions, accessibility, screenshot crop/resize and masked pixel-difference comparison.
- Optional independent vision specialist receives screenshot bytes when solver vision is unavailable; specialist report is labeled as untrusted and indirect. Both role-specific token budgets and actual provider capability remain important.
- Exact checkpoint item retrieval and session-scoped artifact reading with digest validation; native session affinity, cold/follow-up context measurement, extra controlled ablations and measured generated-token budget enforcement.
- Bounded cancellation-aware inference admission and optional free-RAM floor. Staged quality-gated tuning across operator-supplied configs. No automatic application of results.
- Authenticated browser dashboard for task, job, artifact, approval and telemetry APIs; bounded polling and batched output events.
- Abrupt child-process recovery test, real HTTP fixture tests, stronger public-address rejection and visual image tests. Acceptance runner exports live visual task trace and screenshots for independent review.

## Additional implementation and hardening

- Fix task-scoped frozen-plan identifiers and reject plan replacement. Freeze optional operator-authored criteria outside the workspace before inference; keep expected values out of model-visible context. Independent function cases use the isolated evaluator; finite coverage is reported explicitly.
- Preserve original objectives before the first solver/planner call, resume from recorded phase, preserve recorded budget ceilings, and retain failed/unavailable checks. Enforce per-task generation ceilings across model roles and record logical identical-prefix message counts separately from native cache metrics.
- Require explicit weak-execution permission for host git and shell paths; harden artifact discovery against links and special files, bound reads on verifier paths, and prevent workspace/state overlap. Restricted Windows Job Object code uses explicit native handle signatures; no native security claim.
- Run public or local-preview browsing through a network-disabled container by default. Public HTTP uses a bounded, pinned host broker with no ambient credentials; local application launch is inside that container. Browser sessions support multiple tabs within a call, but are not retained across calls. Container/browser paths remain target-unvalidated.
- Inspect native installed Basalt help and construct managed launch arguments only from advertised options, with operator-supplied model package or config. Generate conservative one-factor tuning candidates. No native executable was available here.
- Separate evaluation trial state/workspaces, use a matched requested seed and shared inference admission, distinguish infrastructure failures from incorrect answers, support cancellation, and add authenticated persisted evaluation jobs and report views. Extend benchmark generators and report compute/accuracy metrics.
- Add measured RAM/VRAM admission floors and role priority; no GPU placement claim. Add bounded dashboard workspace and artifact text previews, recorded change inspection, and actual evaluation controls.

## Further v0.3.0 implementation

- Documented Basalt `--model` and `--config` launch, native properties, exact template/tokenization, advertised context/vision/tool capabilities, operator-authorized residency and VRAM controls; block redirects and bound JSON.
- Persistent task-scoped browser containers, local application lifetime, navigation/tab/DOM checks, bounded broker lifetime; direct screenshots and independent specialist routing.
- Handle-based bounded workspace/artifact reads, linked-file rejection and full-path rollback identities.
- Strict typed JSON and hidden host-side test cases, seeded repository repair and evidence/planning/algorithm tasks, isolated per-condition runs, missing usage/grades and paired summaries.
- Declarative CNF and integer-linear verification, requirement-to-check coverage and unavailable outcomes for nonexecuted/empty/unproven checks.
- Configured code/research/utility/verification specialists, conservative admission reservations, optional sampled resource peaks and quality-gated profile tuning with package identity validation.
- Read-only recorded trace export/replay, dashboard visual comparisons and staged acceptance runner.

These changes are validated by the local suite and fixtures as reported in TEST_RESULTS.md. Live model, target platform and container results remain unavailable.

## Completion pass (Windows + live Basalt engine)

This pass was executed on the operator machine described by the specification: Windows, RTX 5080 (16 GB), Ryzen 9 9950X3D, 64 GB RAM, Basalt engine v0.6.2 at `C:\Basalt\engine`, model package `Qwen4-35B-A3B-NVFP4.basalt`, with the engine's OpenAI-compatible server already running on loopback (externally managed; the harness never terminates a process it does not own).

- Windows portability fixes (spec 2.5): every harness text-file write/read now passes an explicit UTF-8 encoding (evals.py summary/manifest/answers/context-bench outputs, security.py key store, sandbox.py config files, cli.py context-bench read, extensions.py workflow read). Previously these used the locale encoding and crashed with `UnicodeEncodeError` on cp1252 hosts when writing reports containing non-ASCII characters.
- Patch application is now line-ending aware (spec 2.5): `apply_hunks` matches LF-normalized diff context against CRLF or LF files and restores the file's dominant ending, so `apply_patch` works on Windows-authored files without corrupting their line endings.
- Optional-dependency handling in tests (spec 2.5): the document-creation test skips per format when `python-docx`/`openpyxl` are absent instead of failing; assertions are unchanged when the dependency is present.
- Basalt integration fix (spec 3.1): `basalt serve` requires a Python interpreter that can import jinja2 (the engine's own help defaults to `engine/.venv` or `python3`, neither guaranteed). The adapter now discovers a working interpreter empirically (`basalt.python` setting → `engine/.venv` → sibling `.venv` of the engine directory → harness interpreter → PATH, each verified by actually importing jinja2), uses it for `serve --help` flag discovery, and passes `--python` to managed launches only when the installed help advertises the flag. Without this, `basalt-inspect` reported zero server flags and managed launch/candidates could not work on real installations.
- Live verification (spec 3, 6.4, 17): against the running v0.6.2 engine with Qwen4-35B-A3B: probe (native tokenizer, vision, tool capabilities, telemetry), direct-route simple task with zero tool/reviewer events (acceptance G), checkpoint resume after a real backend KV-pool OOM (acceptance D evidence), full software task with enforced read-before-write, approval-gated weak-isolation shell, 11-check verification and blind review, dashboard HTTP integration with key enforcement, trace export/replay with checksum chain, live evaluation runs and context benchmarks (see BENCHMARK_RESULTS.md and TEST_RESULTS.md for actual numbers).
- Full test suite re-run on Windows/Python 3.14: 149 tests, 0 failures, 0 errors, 10 environment-limited skips (8 Linux Landlock, 1 Docker daemon absent, 1 strong-sandbox-requiring exec test). Acceptance stages D and E pass via the staged runner.
