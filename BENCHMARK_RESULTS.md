# Actual benchmark results — v0.3.0 development branch

These are earlier operator-machine measurements, not measurements of the current continuation revision. Windows 11, RTX 5080, Basalt 0.6.2, Qwen4-35B-A3B NVFP4; see reports/v030-completion/environment.md.

## Generation-profile A/B

Source: reports/v030-completion/autotune-ab.json; 30 measured items per arm, seed 2026, both 30/30 correct, zero errors. Default vs tuned median decode tok/s:

| Workload | Default | Tuned |
|---|---:|---:|
| Conversation | 91.3 | 211.3 |
| Long context | 134.5 | 262.3 |
| Prose | 147.5 | 199.0 |
| Structured | 213.5 | 436.6 |
| Tool calling | 131.45 | 271.95 |
| Overall | 138.5 | 270.4 |

Overall median request time: 0.5005 vs 0.3041 s. Long-context median time increased from 2.684 to 2.773 s despite faster decode. Sampled peak VRAM: 12,758 vs 15,219 MB; sampled peak RAM: 53.64 vs 48.29 GB. Identical-output fraction: 83.3%. This is a launch-profile comparison, not evidence of increased reasoning ability, comprehensive tuning or guaranteed reproducibility.

## Context fit

Source: reports/v030-completion/basalt-context-fit.json. Two single retrieval probes, both correct:

| Actual prompt tokens | Total seconds | Prefill tok/s | Peak VRAM MB |
|---:|---:|---:|---:|
| 123,320 | 13.1 | 9,818.8 | 15,194 |
| 229,316 | 25.4 | 9,271.9 | 15,164 |

No full 8K–512K sweep, sustained decode, multi-turn reuse, instruction retention, tool reliability or autonomous long-context agent comparison was executed on a real model in this continuation. The new benchmark paths are fixture-tested, not live results.

## Missing evidence

No comprehensive live raw-vs-full comparison, fixed-compute suite, held-out validation, single-vs-multi-agent comparison, repeated autonomous visual development benchmark, real multi-model scheduling comparison, native NUMA tuning, or full tuning search is established. Native per-token timings and hardware counters are not inferred from elapsed time or transport chunks. See docs/ACCEPTANCE.md for exact commands and coverage.json for individual requirements.
