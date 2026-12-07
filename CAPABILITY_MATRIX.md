# Capability matrix: actual validation status

I = implemented on a real execution path, T = local unit/fixture integration test, L = live real-model or actual isolated execution. All Windows/macOS validation outstanding; Linux test results in TEST_RESULTS.md. A fixture is not a real inference engine or security boundary.

| Capability | State | Evidence / gap |
|---|---|---|
| Evaluation sandbox bypass | I/T | Fail-closed fixture, no live Docker |
| Verification plan/protected checks | I/T, partial | Task-scoped plan freeze, operator hidden acceptance, CNF and integer-linear providers and requirement coverage; natural-language fidelity not proven |
| Linux / Docker isolation | I/T conditional | Actual strong execution skipped here |
| Native Windows security | Partial | Job Objects only containment; Docker path unvalidated |
| Network pinned browser HTTP | I, partial | DNS/address tests; live browser blocked; networkless container/broker implemented, target unvalidated |
| Offline container visual preview | I/T partial | Denial and resource-confinement tests; render not demonstrated |
| Native image input and artifacts | I/T | Actual image payload/tamper tests; no live model |
| Specialist vision | I, unvalidated | Configured routing; live multimodal path untested |
| Crop, resize, pixel diffs and masking | I/T | Pixel-level fixture passed; no perceptual baseline corpus |
| Browser interactions, persistent sessions and profiling | I/T partial | Task ownership/capacity fixture, actual render unavailable; page-reported metrics not independent |
| Basalt health/metrics/slots/session header | I/T | Actual HTTP fixture; installed build not accessible |
| Basalt launch/ownership/inventory | I/T partial | Inventory and advertised flag validation tests; no native process integration |
| Native tokenizer/template, operator native controls | I/T | Documented HTTP fixture; live engine unavailable |
| Engine-specific cache, speculative/expert tuning | Partial | Help-gated launch, operator configs, conservative profiles and package hashes; no real tuning |
| Context stable prefix, retrieve omitted items | I/T partial | Context tests; no long-context live accuracy or cache evidence |
| Fixed compute + five conditions and ablations | I/T partial | Accounting tests; no real model |
| Adaptive orchestration / stagnation | I/T existing | Scripted regression; no live improvement |
| Durable state | I/T | Actual abrupt process exit checkpoint recovery; full live job recovery not demonstrated |
| Bounded scheduling | I/T partial | Cancellation, VRAM admission and concurrent declared reservation tests; GPU placement unsupported |
| Multi-model roles | I partial | Code/research/utility/verification and vision specialists; utility fixture, no live cooperation results |
| Autotuning | I/T partial | Profile scoring and local package fingerprint tested; no real trials, operator supplies configs |
| Dashboard | I/T partial | Authenticated HTTP endpoints tested; workspace, evaluation jobs and task-scoped visual comparison APIs implemented; browser UI and advanced IDE unvalidated/incomplete |
| Backend interoperability | Partial | Ollama/OpenAI adapters, Basalt adapter, no exhaustive backend/version tests |
| Cross-platform packaging/CI | I partial | CI definition present; no actual Windows/macOS CI results |
| Recorded trace export/replay | I/T | Transactional read-only export, checksum chain, private metadata default; no tool re-execution |
| Sampled resource monitoring | I/T | Bounded sampler tested with fixture; no target GPU metrics |
| Acceptance A–H | Partial | Runnable staged suite plus selected regression evidence; live demonstrations incomplete |
