# Basalt Harness v0.3.0 — Implementation, Integration, Optimization, and Validation

Continue developing the existing Basalt Harness v0.2.0 repository into an exceptionally capable, general-purpose local AI agent runtime. This is an implementation assignment, not a request for an architectural proposal, roadmap, mockup, or description of hypothetical functionality.

Inspect the entire existing repository before making changes. Understand its architecture, implementation decisions, tests, documentation, limitations, and partially implemented features. Preserve existing working functionality and backward compatibility wherever reasonably possible.

The overarching objective is to extract the maximum practical intelligence, reliability, autonomy, and computational efficiency from local language models, particularly Qwen4-35B-A3B running through Basalt.

The harness must make the underlying model measurably more capable, rather than merely surrounding it with additional abstractions, prompts, and unnecessary inference calls.

## 1. Non-negotiable engineering principles

- Implement actual working functionality. Do not substitute interfaces, placeholders, mock implementations, or documentation for functional systems.
- Do not silently simplify, narrow, reinterpret, or abandon the original objective to make implementation easier.
- Optimize the implementation method, not the user's objective.
- Preserve all explicit requirements and constraints throughout autonomous execution.
- Never report a feature as complete unless its relevant execution path has been implemented and tested.
- Distinguish between implemented, unit-tested, integration-tested, live-model-tested, and production-validated functionality.
- Do not fabricate benchmark results, successful tool executions, test results, compatibility claims, or performance improvements.
- Do not use model-generated assertions as substitutes for independently observable evidence.
- Prefer measurable improvements over architectural complexity.
- Avoid excessive abstraction, unnecessary dependencies, duplicated infrastructure, and speculative features that do not integrate with the actual execution path.
- Preserve model intelligence when optimizing inference. Any optimization that changes model behavior must be explicitly identified and independently configurable.
- Continue working autonomously through implementation, testing, debugging, and repair rather than stopping after generating a plan.
- If an objective cannot be completed, report precisely what remains incomplete and why. Partial success against the actual objective is preferable to apparent success against a reduced objective.

## 2. Audit and repair the existing implementation

Perform a comprehensive audit of v0.2.0 before adding substantial new functionality.

Investigate and correct the following previously identified deficiencies.

### 2.1 Evaluation sandbox bypass

The `_pytests()` implementation in `harness/evals.py` has been identified as executing model-generated Python through `subprocess.run()` outside the normal sandbox infrastructure.

Python's isolated mode is not a security boundary.

Correct this comprehensively:

- Route all evaluation execution through the same enforceable sandbox providers used for ordinary agent execution.
- Apply filesystem, process, network, resource, and execution-time restrictions.
- Prevent evaluation code from accessing credentials, environment secrets, unrelated user files, host configuration, and privileged resources.
- Prevent unapproved subprocess creation and network communication.
- Audit every other execution path for equivalent bypasses.
- Ensure generated tests, verification programs, plugins, browser scripts, build commands, and imported code cannot bypass the configured security policy.
- Fail closed when the requested isolation guarantees cannot be provided.
- Add regression tests that attempt to violate each security boundary.

Do not claim that a Python subprocess, working-directory restriction, environment-variable filter, or command denylist constitutes strong isolation.

### 2.2 Incomplete visual feedback loop

The existing Playwright integration can capture screenshots, but screenshot artifacts are not consistently delivered to the model as actual multimodal input.

Implement a complete end-to-end visual perception and debugging pipeline.

The model must be able to:

1. Create or modify an application.
2. Start the application.
3. Open it in a browser.
4. Inspect its rendered appearance.
5. Receive screenshots as native visual inputs.
6. Identify visual and functional defects.
7. Interact with the application.
8. Modify its implementation.
9. Render the updated application.
10. Verify that the changes resolved the identified defects.
11. Repeat autonomously until the objective is satisfied or a legitimate stopping condition is reached.

A screenshot path, filename, OCR transcription, DOM dump, or textual description is not equivalent to delivering the image to a vision-capable model.

### 2.3 Browser security

Audit the browser networking implementation, particularly the potential DNS-rebinding vulnerability caused by validating a hostname's resolved address without guaranteeing that Chromium subsequently connects to the validated address.

Implement enforceable network isolation using appropriate browser, proxy, container, or operating-system mechanisms.

Address:

- DNS rebinding.
- Redirect chains.
- Private and loopback network access.
- Cloud metadata endpoints.
- IPv4 and IPv6 address representations.
- WebSockets.
- Browser subresources.
- Service workers.
- Downloads.
- Local file access.
- Browser extensions.
- Cross-origin requests.
- Credential leakage.
- Untrusted webpage instructions and prompt injection.

Provide a separate, explicitly authorized mechanism for inspecting applications hosted locally by the agent.

### 2.4 Native Windows isolation

The harness must support Windows as a first-class platform.

The current restricted execution provider must not be represented as strong Windows isolation if it cannot enforce that guarantee.

Investigate and implement appropriate combinations of:

- Windows Job Objects.
- Restricted access tokens.
- AppContainer or equivalent isolation mechanisms.
- Filesystem ACL restrictions.
- Process-tree containment.
- Network isolation.
- Windows Sandbox where applicable.
- Docker Desktop.
- WSL2-backed execution.
- Hyper-V-backed isolation where available.

Distinguish resource containment from actual security isolation.

Provide a capability-detection system that determines which guarantees the current environment can enforce.

If strong isolation is unavailable, require explicit authorization for unsafe execution rather than silently weakening the security policy.

### 2.5 Existing test reliability

The previous release reported 112 passing tests and two skipped tests, but an independent test execution encountered failures, errors, and additional skips.

Investigate all discrepancies.

- Run the complete existing test suite.
- Identify platform-specific failures.
- Correct brittle assumptions.
- Remove inappropriate dependence on machine-specific paths.
- Make temporary resources deterministic and properly isolated.
- Correct dependency declarations.
- Distinguish missing optional dependencies from actual implementation failures.
- Ensure that tests do not pass merely because the relevant functionality was mocked away.
- Add reproducible Windows, macOS, and Linux CI configurations.
- Document every remaining failure or skip.

Do not modify tests merely to make them pass. Preserve their intended assertions.

## 3. Dedicated native Basalt integration

Implement a first-class Basalt backend rather than treating Basalt exclusively as a generic OpenAI-compatible server.

The primary development machine has the following configuration:

- Windows 11.
- NVIDIA RTX 5080 with 16 GB VRAM.
- AMD Ryzen 9 9950X3D, 16 physical cores.
- 64 GB system RAM.
- PCIe 5.0 ×8 GPU connection.
- Approximately 69.4 GB/s measured RAM read bandwidth.
- Approximately 28.9 GB/s measured host-to-GPU bandwidth.
- CUDA 13.4.
- Native Blackwell SM 120 Basalt build.
- Qwen4-35B-A3B NVFP4 model.
- Model package at `C:\Basalt\models\Qwen4-35B-A3B-NVFP4.basalt`.
- Basalt repository at `C:\Basalt\engine`.
- Basalt executables at `C:\Basalt\engine\bin`.
- Python environment at `C:\Basalt\.venv`.

Previously observed short-context Basalt benchmark results:

- Conversation: 273.2 tokens/second.
- Prose: 245.8 tokens/second.
- Structured output: 667.7 tokens/second.
- Model initialization: approximately 11 seconds.

These are reference measurements supplied by the operator, not results generated by the harness. Do not assume they generalize to long-context workloads.

### 3.1 Backend capabilities

Inspect the actual installed Basalt version, executable help, API behavior, source code, and documentation before implementing integration.

Do not invent unsupported command-line flags, endpoints, telemetry fields, or configuration options.

Support available capabilities including:

- Model discovery.
- Server lifecycle management.
- Native model loading.
- Streaming generation.
- Native token counting.
- Chat-template handling.
- Structured outputs.
- Tool calling.
- Multimodal requests.
- Reasoning-channel handling.
- Generation cancellation.
- Session identification.
- Context-cache reuse.
- Prefix caching.
- Context capacity detection.
- Speculative decoding configuration.
- Expert-cache configuration.
- Resident expert storage.
- SSD-backed n-gram embeddings.
- GPU and CPU resource allocation.
- Quantized KV caches.
- Inference telemetry.
- Graceful shutdown and recovery.

Where a capability is unavailable through the public API, investigate supported alternatives or implement an explicitly optional integration layer. Do not misrepresent unsupported functionality.

### 3.2 Backend lifecycle management

The harness should be able to:

- Connect to an existing Basalt server.
- Detect compatible local installations.
- Start a server when authorized.
- Select a compatible model.
- Validate configuration before launch.
- Detect occupied ports.
- Monitor server health.
- Detect crashes and out-of-memory conditions.
- Restart failed inference processes.
- Resume interrupted agent jobs.
- Preserve session and cache state where supported.
- Avoid terminating inference processes it does not own without authorization.

Provide a clear distinction between managed and externally managed inference servers.

### 3.3 Performance telemetry

Collect actual available measurements for:

- Prompt processing speed.
- Decode speed.
- Time to first token.
- Inter-token latency.
- Speculative acceptance rate.
- Average accepted draft length.
- Context length.
- Cache utilization.
- Cache hits and misses.
- Expert-cache behavior.
- GPU utilization.
- VRAM allocation.
- System RAM allocation.
- CPU utilization.
- PCIe transfer activity where measurable.
- Tool execution time.
- Queue latency.
- End-to-end task latency.

Distinguish directly measured values from estimates.

Expose telemetry through the API, logs, evaluation framework, and dashboard.

## 4. Cache-aware context architecture

Context management must become a core performance feature rather than a basic truncation mechanism.

The harness should be capable of managing tasks with hundreds of thousands of tokens of accumulated working context while avoiding unnecessary repeated prefill.

Implement:

- Stable system-prompt prefixes.
- Stable tool definitions.
- Cache-aware message construction.
- Persistent session identifiers.
- Incremental context updates.
- Prefix reuse across compatible requests.
- Native tokenizer-based accounting.
- Context-budget prediction before inference.
- Structured task-state preservation.
- Hierarchical conversation compression.
- Selective tool-output compression.
- Artifact references instead of repeated full artifact insertion.
- Retrieval of omitted context on demand.
- Context deduplication.
- Dependency-aware context selection.
- Explicit preservation of unresolved requirements.
- Context provenance and source tracking.

Do not rewrite the entire conversation on every iteration when an incremental update is sufficient.

### 4.1 Loss-aware compression

Compression must not silently discard:

- User requirements.
- Exact constraints.
- Prior decisions.
- Unresolved questions.
- Verification failures.
- Relevant code changes.
- Important numerical values.
- Security restrictions.
- Tool results necessary for correctness.
- Previously rejected approaches and the reasons for rejecting them.

Maintain a durable canonical task state outside the transient model context.

Implement mechanisms for detecting when compressed context has become insufficient and retrieving the original evidence.

### 4.2 Context benchmarking

Measure actual behavior at:

- 8K.
- 16K.
- 32K.
- 64K.
- 128K.
- 256K.
- 512K, where supported.

For each context size, measure:

- Initial prefill.
- Incremental prefill.
- Sustained decode speed.
- Memory consumption.
- Cache reuse.
- Retrieval accuracy.
- Instruction retention.
- Long-range reasoning accuracy.
- Tool-call reliability.
- End-to-end agent performance.

Do not equate a configured maximum context window with demonstrated usable context capacity.

## 5. Complete autonomous visual development environment

Implement a development environment capable of reproducing and exceeding sophisticated autonomous coding demonstrations.

A representative acceptance task is:

> Create a fully rendered, highly detailed medieval castle environment using Three.js, built entirely from voxel-style geometry.

The user should be able to provide this single instruction and allow the agent to work autonomously.

The agent should independently create the project, launch it, inspect its visual appearance, identify deficiencies, modify it, test it, and continue improving it.

Do not hardcode this specific task. Build general-purpose infrastructure capable of handling comparable tasks.

### 5.1 Browser capabilities

Implement robust support for:

- Browser navigation.
- Screenshots.
- Full-page screenshots.
- Element screenshots.
- Viewport configuration.
- DOM inspection.
- Accessibility-tree inspection.
- Console logs.
- JavaScript errors.
- Network requests.
- Browser performance metrics.
- Mouse movement.
- Clicking.
- Dragging.
- Scrolling.
- Keyboard input.
- Form interaction.
- Canvas inspection.
- WebGL inspection where feasible.
- Responsive layout testing.
- Multiple tabs.
- Browser session persistence.
- Browser state reset.
- Visual comparison across revisions.

### 5.2 Multimodal transport

Implement reliable multimodal message construction for supported backends.

Include:

- Native image payloads.
- Image MIME-type validation.
- Screenshot encoding.
- Image resizing.
- Image tiling.
- Cropping.
- Region-of-interest selection.
- Multiple-image comparison.
- Image-token budgeting.
- Image deduplication.
- Screenshot provenance.
- Backend capability negotiation.

Avoid unnecessarily degrading screenshots when fine visual details are relevant.

If the primary model lacks vision, support an optional vision-specialist model. Clearly distinguish specialist-generated descriptions from direct visual perception by the primary model.

### 5.3 Visual verification

The agent must evaluate rendered applications using actual observable criteria.

Support checks for:

- Broken layouts.
- Clipping.
- Overlapping elements.
- Unreadable text.
- Missing assets.
- Incorrect colors.
- Inconsistent spacing.
- Broken interactions.
- Incorrect camera positioning.
- Poor lighting.
- Rendering artifacts.
- Animation defects.
- Responsive design failures.
- Accessibility problems.
- Console errors.
- Unexpected network failures.

Use deterministic checks where possible and visual-model evaluation where necessary.

### 5.4 Application performance profiling

Implement instrumentation for:

- Frame rate.
- Frame-time distributions.
- Draw calls.
- Triangle counts.
- Geometry counts.
- Texture counts.
- JavaScript execution time.
- Main-thread blocking.
- Memory usage.
- Initial load time.
- Resource loading.
- Long tasks.
- Rendering performance.

For Three.js applications, integrate renderer statistics where available.

The agent should be able to identify performance problems, make targeted optimizations, and verify that performance improved without compromising the intended result.

### 5.5 Visual regression testing

Support:

- Screenshot baselines.
- Before-and-after comparisons.
- Pixel differences.
- Perceptual similarity.
- Region-specific comparisons.
- Configurable tolerance.
- Dynamic-region masking.
- Cross-viewport comparisons.
- Human-reviewable visual reports.

Do not automatically treat every visual difference as a regression. Evaluate differences against the intended change.

## 6. Real-model evaluation and intelligence measurement

The most important unresolved question is whether the harness actually improves the capabilities of the underlying model.

Implement a rigorous empirical evaluation framework that uses real language models, not merely scripted backends.

Preserve the existing evaluation conditions:

- `raw`
- `prompt`
- `tools`
- `tools_verify`
- `full`

Extend them with controlled ablations for individual components.

### 6.1 Evaluation categories

Include diverse tasks covering:

- Mathematical reasoning.
- Formal logic.
- Constraint satisfaction.
- Counterfactual reasoning.
- Sequential state tracking.
- Combinatorial search.
- Algorithm design.
- Code generation.
- Code repair.
- Repository-level software engineering.
- Visual reasoning.
- Autonomous application development.
- Research synthesis.
- Factual accuracy.
- Instruction following.
- Long-context retrieval.
- Long-context reasoning.
- Tool selection.
- Tool-call correctness.
- Multi-step planning.
- Error recovery.
- Ambiguous task interpretation.
- Resistance to misleading evidence.
- Recognition of insufficient information.
- Security-policy adherence.
- Objective preservation.

Include the previously encountered counterfeit-coin decision-tree failure as a regression task, but do not overfit the system to that example.

### 6.2 Experimental controls

For fair comparisons:

- Use identical underlying model weights.
- Use identical quantization.
- Use comparable sampling settings.
- Control random seeds where supported.
- Record context limits.
- Record backend versions.
- Record harness versions.
- Separate development tasks from held-out evaluation tasks.
- Avoid leaking expected answers into solver prompts.
- Prevent verification infrastructure from accidentally exposing solutions.
- Run multiple trials where practical.
- Report uncertainty and confidence intervals where statistically appropriate.

Evaluate both fixed-compute and unrestricted-compute conditions.

A system that improves accuracy by consuming ten times as many tokens may still be useful, but that tradeoff must be quantified.

### 6.3 Required metrics

Measure:

- Final task accuracy.
- Partial task completion.
- Requirement satisfaction.
- Constraint violations.
- False-success rate.
- Incorrect verifier acceptance.
- Correct-answer rejection.
- Repair success rate.
- Tool-call success rate.
- Total generated tokens.
- Total input tokens.
- Reasoning tokens where observable.
- Inference requests.
- Tool calls.
- Wall-clock completion time.
- GPU time where measurable.
- Peak memory consumption.
- Accuracy per generated token.
- Accuracy per second.
- Cost per successful task where applicable.

Do not reduce performance to a single aggregate score without retaining the underlying measurements.

### 6.4 Live evaluation execution

If a compatible real-model backend is accessible, execute the evaluation suite.

If the current development environment cannot access the operator's local Basalt server, implement the complete runnable evaluation infrastructure and provide exact commands for executing it on the operator's machine.

Do not fabricate live-model results.

Produce machine-readable JSON and CSV outputs, along with human-readable comparison reports.

## 7. Improve verification architecture

Preserve and strengthen the existing verification providers.

Verification must be independent of the solver wherever feasible.

Implement:

- Frozen verification plans.
- Requirement-to-verifier traceability.
- Verifier coverage measurement.
- Independent reference implementations.
- Mutation testing.
- Property-based testing.
- Differential testing.
- Exhaustive enumeration for bounded problems.
- Symbolic verification.
- Constraint solvers.
- Numerical tolerance handling.
- Metamorphic testing.
- Adversarial test generation.
- Counterexample extraction.
- Verification reproducibility.

### 7.1 Prevent verification gaming

The solver must not be able to:

- Rewrite its own acceptance criteria.
- Remove failing tests.
- Modify protected reference implementations.
- Suppress verification failures.
- Replace difficult requirements with easier ones.
- Claim completion because a superficial check passed.
- Treat a successful process exit code as proof of semantic correctness.

Allow verification plans to evolve only through an explicit, auditable process that preserves the original objective.

### 7.2 Calibrated verification outcomes

Support at least:

- Verified.
- Partially verified.
- Failed verification.
- Inconclusive.
- Unverifiable with available evidence.
- Verification infrastructure failure.

Do not collapse inconclusive results into successful results.

## 8. Compute-efficient orchestration

The harness must not indiscriminately apply maximum reasoning, planning, review, and verification to every request.

Implement adaptive orchestration based on task complexity, uncertainty, risk, available resources, and expected value of additional computation.

### 8.1 Adaptive execution modes

Support efficient routing among:

- Direct response.
- Lightweight reasoning.
- Tool-assisted response.
- Structured planning.
- Deterministic verification.
- Search-based reasoning.
- Multi-candidate generation.
- Independent review.
- Iterative repair.
- Autonomous development.
- Long-running research.

Simple requests should incur minimal harness overhead.

Complex tasks should receive sufficient computation without arbitrary premature termination.

### 8.2 Dynamic computation allocation

Implement mechanisms to determine:

- Whether additional reasoning is likely to help.
- Whether a deterministic tool can replace model reasoning.
- Whether a second candidate is worthwhile.
- Whether an independent reviewer is necessary.
- Whether a failed approach should be repaired or abandoned.
- Whether more evidence is needed.
- Whether the current task is making meaningful progress.
- Whether the agent is trapped in repetitive reasoning.

Avoid repeated model calls that merely restate previous conclusions.

### 8.3 Reasoning-loop detection

Detect and respond to:

- Repeated arguments.
- Repeated failed tool calls.
- Repeated identical code changes.
- Circular planning.
- Oscillation between incompatible solutions.
- Excessive deliberation without action.
- Repeatedly rediscovering previously established facts.
- Repeatedly revising already correct work.
- Premature confidence after superficial verification.

When detected, change the execution strategy rather than merely instructing the model to try harder.

### 8.4 Scheduling

Implement resource-aware scheduling that considers:

- Available VRAM.
- Available system RAM.
- Context-cache residency.
- Model loading costs.
- Concurrent requests.
- Tool execution dependencies.
- CPU-bound versus GPU-bound operations.
- Expected inference duration.
- Background jobs.
- User priorities.

Avoid loading multiple large models simultaneously when sequential execution would be more efficient.

## 9. Long-running autonomous execution

The harness must support autonomous tasks lasting minutes, hours, or longer without requiring continuous user intervention.

Implement durable execution state that survives:

- Application restarts.
- Model-server crashes.
- Tool failures.
- Network interruptions.
- Temporary resource exhaustion.
- Operating-system restarts where practical.
- User-initiated pauses.

### 9.1 Durable task state

Persist:

- Original objective.
- Explicit requirements.
- Current plan.
- Completed work.
- Pending work.
- Failed approaches.
- Verification results.
- Artifacts.
- Relevant conversation state.
- Tool history.
- Resource usage.
- Checkpoints.
- Dependencies.
- Outstanding blockers.

Ensure checkpoint writes are atomic and recoverable.

### 9.2 Progress measurement

Measure actual progress toward the user's objective.

Do not use generated token count, elapsed time, or number of tool calls as substitutes for task completion.

Implement:

- Requirement completion tracking.
- Evidence-backed milestone completion.
- Dependency graphs.
- Progress stagnation detection.
- Objective coverage.
- Remaining-work estimation.
- Explicit stopping conditions.
- Resumable partial completion.

### 9.3 Autonomous error recovery

Support:

- Retrying transient failures.
- Exponential backoff.
- Alternative tool selection.
- Alternative reasoning strategies.
- Rollback of defective changes.
- Recovery from corrupted artifacts.
- Recovery from invalid model output.
- Recovery from interrupted inference.
- Recovery from context exhaustion.
- Recovery from unavailable dependencies.

Avoid endless retries of deterministic failures.

## 10. Multi-model orchestration

Implement genuinely useful multi-model cooperation without assuming that additional models automatically improve results.

Support independently configurable roles including:

- Primary solver.
- Planner.
- Reviewer.
- Vision specialist.
- Code specialist.
- Research specialist.
- Fast utility model.
- Verification assistant.
- Context-compression model.

Allow a single model to perform all roles when additional models are unavailable.

Support model-specific capabilities, context limits, prompt formats, tool schemas, and resource requirements.

Investigate:

- Independent candidate generation.
- Cross-model critique.
- Model disagreement detection.
- Evidence-based arbitration.
- Specialist routing.
- Sequential model loading.
- Remote and local model combinations.
- Budget-aware fallback.

Do not use majority voting as a substitute for verification when objective correctness can be established independently.

## 11. Expand backend interoperability

Maintain first-class support for Basalt while ensuring the harness is not permanently tied to a single inference engine.

Support or strengthen compatibility with:

- Basalt.
- llama.cpp.
- Ollama.
- oMLX.
- MLX-based servers.
- LM Studio.
- vLLM.
- SGLang.
- ExLlama-based servers.
- OpenAI-compatible APIs.
- Other relevant local inference backends.

Support Windows, macOS, and Linux.

Implement capability negotiation instead of assuming every backend supports every feature.

Provide clear fallbacks for:

- Missing vision.
- Missing tool calling.
- Missing structured output.
- Missing token-counting APIs.
- Missing speculative decoding.
- Missing cache controls.
- Missing streaming telemetry.

The operator also has a 24 GB M5 MacBook Air. Optimize portability to this environment without weakening the primary RTX 5080 configuration.

## 12. Inference autotuning

Implement an optional, reproducible autotuning subsystem.

Its objective is to find the fastest stable configuration for the actual model, hardware, inference engine, and workload.

Where supported by the backend, investigate:

- Speculative decoding strategy.
- Speculation window size.
- Adaptive draft lengths.
- Expert-cache allocation.
- Expert-cache adaptation frequency.
- Expert replacement policy.
- Resident expert storage.
- GPU memory reserve.
- KV-cache precision.
- Context capacity.
- Prefill batch size.
- CPU worker count.
- CPU affinity.
- NUMA behavior where applicable.
- CPU/GPU workload distribution.
- SSD-backed embedding behavior.
- Concurrent request limits.
- Prompt-cache reuse.

Use actual supported parameters discovered from the backend.

Do not blindly perform a combinatorial search over every setting.

Implement staged tuning, early elimination of inferior configurations, reproducible workloads, and resource-aware search.

### 12.1 Optimization objectives

Provide separate optimization profiles for:

- Maximum interactive responsiveness.
- Maximum sustained generation speed.
- Maximum autonomous coding throughput.
- Maximum usable context.
- Minimum memory consumption.
- Maximum reasoning quality.
- Balanced general-purpose operation.

Evaluate quality alongside speed.

Lossy expert-routing shortcuts, relaxed speculative verification, or other behavior-changing optimizations must be disabled by default and clearly labeled.

### 12.2 Benchmark realism

Benchmark more than short repetitive generation.

Include:

- Natural conversation.
- Mathematical reasoning.
- Complex code generation.
- Structured output.
- Long-context reasoning.
- Tool-heavy workflows.
- Multimodal requests.
- Sustained autonomous development.

Report peak speed separately from sustained speed and end-to-end task throughput.

## 13. Interactive dashboard

Build a functional, polished dashboard for monitoring and controlling the harness.

Do not implement decorative controls that lack working backend behavior.

The dashboard should provide:

### Live execution

- Current objective.
- Active task.
- Execution mode.
- Task dependencies.
- Current model.
- Streaming output.
- Observable reasoning summaries where available.
- Active tool calls.
- Tool results.
- Verification outcomes.
- Errors.
- Repair attempts.
- Current artifacts.

### Inference monitoring

- Decode speed.
- Prefill speed.
- Time to first token.
- Context utilization.
- Token consumption.
- Cache utilization.
- Speculative acceptance.
- GPU utilization.
- VRAM usage.
- RAM usage.
- CPU utilization.
- Inference request history.

### Task management

- Start.
- Pause.
- Resume.
- Cancel.
- Retry.
- Inspect checkpoints.
- Review task history.
- Adjust permitted execution budgets.
- Approve sensitive operations.
- Inspect pending dependencies.
- Export results.

### Development workspace

- File explorer.
- Artifact previews.
- Code diffs.
- Browser previews.
- Screenshots.
- Visual comparisons.
- Console logs.
- Test results.
- Performance profiles.

### Evaluation workspace

- Benchmark execution.
- Raw versus harness-assisted comparisons.
- Ablation results.
- Accuracy distributions.
- Token-efficiency comparisons.
- Latency comparisons.
- Regression history.
- Exportable reports.

The interface should remain responsive during long-running jobs and high-throughput streaming.

Implement backpressure, event batching, reconnection, and efficient state synchronization.

## 14. Observability and reproducibility

Implement structured logging and tracing across the entire system.

Every task should have a traceable execution history.

Record:

- Task identifiers.
- Session identifiers.
- Model identifiers.
- Backend versions.
- Harness versions.
- Configuration snapshots.
- Prompt versions.
- Tool calls.
- Tool outputs.
- Verification results.
- Timing information.
- Resource measurements.
- Errors.
- Recovery actions.
- Artifact changes.
- Completion decisions.

Support replay where technically possible.

Distinguish deterministic replay of recorded tool results from actual re-execution.

Provide privacy-conscious logging, configurable retention, credential redaction, and appropriate access controls.

## 15. Security hardening

Perform a comprehensive security review of the complete system, not only the previously identified issues.

Address:

- Prompt injection.
- Tool-output injection.
- Malicious repositories.
- Malicious dependencies.
- Untrusted plugins.
- Command injection.
- Path traversal.
- Symbolic-link and junction escapes.
- Archive extraction attacks.
- Race conditions.
- Credential exposure.
- Unauthorized filesystem access.
- Unauthorized network access.
- Resource exhaustion.
- Process escape.
- Persistence abuse.
- Browser compromise.
- API authentication.
- Cross-origin access.
- Unauthorized task execution.

Implement explicit trust boundaries between user instructions, system policy, model output, external content, tool results, and executable artifacts.

External content must be treated as data rather than authoritative instructions.

Ensure permissions are enforced by the execution infrastructure rather than merely described in the system prompt.

Add security regression tests for all corrected vulnerabilities.

## 16. Developer experience and packaging

Make the project straightforward to install, configure, operate, and extend.

Provide:

- Reproducible dependency installation.
- Versioned configuration schemas.
- Configuration validation.
- Sensible defaults.
- Platform-specific installation instructions.
- Automated environment diagnostics.
- Clear error messages.
- Optional dependency detection.
- Backend discovery.
- Model discovery.
- Example configurations.
- CLI help.
- API documentation.
- Plugin development documentation.
- Migration instructions from v0.2.0.

Where appropriate, provide a single-command setup process.

Avoid requiring the user to manually coordinate numerous unrelated processes.

## 17. Required acceptance demonstrations

Implement automated or reproducible demonstrations for the following scenarios.

### A. Reasoning improvement

Run a representative set of difficult reasoning problems with the raw model and the complete harness.

Measure whether the harness improves correctness, constraint adherence, and false-success rates.

### B. Autonomous visual application development

Provide a single high-level application-development objective.

The agent must independently create the application, run it, visually inspect it, repair defects, test functionality, and produce a working artifact.

Record the actual execution trace.

### C. Long-context operation

Execute a task with substantial accumulated context.

Demonstrate cache reuse, context preservation, reliable tool calling, and acceptable performance.

### D. Crash recovery

Interrupt an active agent job.

Restart the relevant processes and demonstrate that the job resumes without losing its objective, completed work, or critical state.

### E. Security enforcement

Attempt unauthorized filesystem access, network access, subprocess creation, and other policy violations from multiple execution paths.

Demonstrate that the configured security boundaries actually prevent the prohibited actions.

### F. Performance optimization

Compare the default inference configuration against an autotuned configuration using representative workloads.

Report actual speed, memory, and quality measurements.

### G. Efficient simple-task handling

Demonstrate that straightforward questions do not trigger unnecessary planning, multi-agent review, or expensive verification loops.

### H. Objective preservation

Provide tasks with multiple explicit constraints, including constraints that make the task difficult.

Demonstrate that the agent does not silently discard difficult requirements to obtain a superficial success.

## 18. Implementation order

Use the following priorities unless repository inspection reveals a compelling dependency that requires a different sequence.

**Priority 0 — Correctness and security**

- Fix evaluation sandbox bypasses.
- Audit execution paths.
- Repair existing test failures.
- Correct browser security deficiencies.
- Establish enforceable Windows isolation guarantees.

**Priority 1 — Native inference and perception**

- Dedicated Basalt backend.
- Complete multimodal transport.
- Autonomous browser interaction.
- Screenshot-based visual debugging.
- Cache-aware context management.
- Inference telemetry.

**Priority 2 — Demonstrable intelligence improvements**

- Real-model evaluation.
- Controlled ablations.
- Stronger verification.
- Adaptive computation allocation.
- Reasoning-loop detection.
- Objective-preservation testing.

**Priority 3 — Durable autonomous operation**

- Long-running execution.
- Checkpoint recovery.
- Resource-aware scheduling.
- Multi-model orchestration.
- Application performance profiling.

**Priority 4 — Optimization and usability**

- Inference autotuning.
- Functional interactive dashboard.
- Expanded backend interoperability.
- Packaging.
- Documentation.
- Cross-platform validation.

Do not stop after completing the first priority. Continue through the remaining priorities as far as the available execution environment permits.

## 19. Final deliverables

Produce an updated, complete repository containing the actual implementation.

Include:

- All updated source code.
- New modules.
- Regression tests.
- Integration tests.
- Security tests.
- Live-model evaluation infrastructure.
- Benchmark workloads.
- Example configurations.
- Updated documentation.
- Installation instructions.
- Migration instructions.
- Reproducible execution commands.
- Machine-readable evaluation outputs where actual evaluations were performed.
- A versioned release archive.

Create the following reports:

### `CHANGELOG.md`

Document substantive changes from v0.2.0.

### `ARCHITECTURE.md`

Describe the actual implemented architecture, data flow, execution boundaries, and integration points.

### `TEST_RESULTS.md`

Report actual test commands, environments, pass counts, failure counts, skips, and unresolved issues.

### `BENCHMARK_RESULTS.md`

Report actual benchmark results where available. Clearly identify benchmarks that could not be executed.

### `SECURITY.md`

Document the threat model, enforced security boundaries, known limitations, and remaining vulnerabilities.

### `CAPABILITY_MATRIX.md`

For every major feature, identify whether it is:

- Implemented.
- Unit-tested.
- Integration-tested.
- Live-model-tested.
- Validated on Windows.
- Validated on macOS.
- Validated on Linux.
- Incomplete.
- Unsupported.

### `KNOWN_LIMITATIONS.md`

Explicitly disclose remaining deficiencies, environmental blockers, unsupported configurations, and architectural compromises.

### `NEXT_STEPS.md`

Identify the most valuable remaining engineering work based on actual implementation and evaluation findings.

## 20. Definition of success

Success is not the number of files created, lines of code written, features listed, or tests that pass against mocked components.

Success means that the harness demonstrably enables the same underlying language model to complete more difficult tasks, produce more reliable results, maintain its objectives over longer execution periods, use tools more effectively, and operate more efficiently than it could without the harness.

The intended result is a serious, extensible local AI runtime capable of supporting sophisticated autonomous software development, visual debugging, research, mathematical reasoning, verification, and general-purpose problem solving.

The harness should ultimately approach the practical capabilities of advanced commercial agent systems while retaining local execution, backend flexibility, transparency, reproducibility, and user control.

Be exceptionally ambitious, but remain empirically honest.

Begin by auditing the existing repository. Then implement, integrate, execute, test, diagnose, repair, and repeat. Do not return a proposal in place of completed engineering work.
## 21. Expansion (mandatory): first-class dynamic subagents

This section was added during the v0.3.0 completion pass. It is mandatory and is in addition to every
requirement above. The unmodified original scope is preserved in `SPECIFICATION.original.md`.

The harness must support general-purpose dynamic subagent spawning comparable to advanced commercial coding
agents and multi-agent systems. Predefined planner, reviewer and specialist model roles do not satisfy this
requirement.

### 21.1 Agent lifecycle and identity

- Autonomous subagent creation, configuration, execution and termination.
- Independent objectives, context windows, instructions and memory for each agent.
- Dynamically generated specialized agents.
- Configurable model selection for each agent.
- Parallel, sequential, asynchronous and background execution.
- Recursive delegation with configurable depth and breadth limits.
- Parent-child agent relationships.
- Agent pause, resume, cancellation and termination.
- Persistent checkpoints and crash recovery.

### 21.2 Coordination

- Inter-agent messaging and communication.
- Shared task boards and dependency graphs.
- Task assignment, reassignment and work stealing where appropriate.
- Agent discovery and capability registration.
- Agents must be able to delegate work autonomously when doing so is beneficial, without requiring the user to
  manually define every worker.
- Support both heterogeneous model teams and multiple independent agents using the same underlying model.

### 21.3 Isolation, artifacts and integration

- Independent tool permissions and security policies per agent.
- Isolated filesystems or Git worktrees per agent.
- Shared artifacts with provenance.
- Conflict detection and controlled integration of changes.

### 21.4 Resources

- Independent token, time, memory and computation budgets per agent.
- Configurable limits preventing uncontrolled recursion, resource exhaustion and runaway delegation.
- Where possible, share loaded model weights across agents while maintaining independent contexts. Do not load
  duplicate copies of large models unnecessarily.
- Resource-aware scheduling that considers actual KV-cache availability, GPU memory, system memory, model
  residency, task dependencies and inference-engine capabilities.
- Parallel agent execution must not imply unrestricted simultaneous inference. Support queued or interleaved
  execution when physical resources cannot accommodate concurrent contexts.

### 21.5 Results and verification

- Agent result aggregation and independent verification.
- Detection of disagreement and evidence-based arbitration.

### 21.6 Observability

- Dashboard visualization of agent hierarchies, activity, resource consumption and results.

### 21.7 Validation

- Real integration tests demonstrating a parent agent decomposing a nontrivial task, spawning workers,
  receiving their results, resolving integration issues, and independently verifying the final outcome.
- Compare single-agent and multi-agent execution on representative tasks. Measure accuracy, latency, token
  consumption, memory usage and completion rates.

### 21.8 Additional completion-pass requirements (resource failure mode)

A configured 512K context does not guarantee sufficient physical KV-cache capacity. Concurrent evaluation and
development requests previously caused severe throughput degradation, cache exhaustion, repeated prefill and
stalled execution. The harness must implement proactive resource admission, cache-aware scheduling,
memory-pressure detection, context compaction before physical exhaustion, inference serialization where
necessary, and recovery from KV-pool errors — while preferring deterministic or selective retrieval over
expensive compaction when sufficient, and preserving objectives, unresolved requirements, decisions, failed
approaches and verification evidence across compression and recovery.

### 21.9 Release gate

An executable release validator must fail if any mandatory implementation gate remains unsatisfied.
