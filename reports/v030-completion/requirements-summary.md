# v0.3.0 requirements ledger summary

Source: `SPECIFICATION.md` (1318 lines). Ledger: `requirements.json` (853 items).

## Count per section

| Section | Items | ID range |
|---|---:|---|
| 0 Overview and objective | 7 | S0.0-01 to S0.0-07 |
| 1 Non-negotiable engineering principles | 15 | S1.0-01 to S1.0-15 |
| 2 Audit and repair the existing implementation | 2 | S2.0-01 to S2.0-02 |
| 2.1 Evaluation sandbox bypass | 10 | S2.1-01 to S2.1-10 |
| 2.2 Incomplete visual feedback loop | 13 | S2.2-01 to S2.2-13 |
| 2.3 Browser security | 17 | S2.3-01 to S2.3-17 |
| 2.4 Native Windows isolation | 15 | S2.4-01 to S2.4-15 |
| 2.5 Existing test reliability | 12 | S2.5-01 to S2.5-12 |
| 3 Dedicated native Basalt integration (target environment and reference measurements) | 21 | S3.0-01 to S3.0-21 |
| 3.1 Backend capabilities | 27 | S3.1-01 to S3.1-27 |
| 3.2 Backend lifecycle management | 13 | S3.2-01 to S3.2-13 |
| 3.3 Performance telemetry | 21 | S3.3-01 to S3.3-21 |
| 4 Cache-aware context architecture | 20 | S4.0-01 to S4.0-20 |
| 4.1 Loss-aware compression | 12 | S4.1-01 to S4.1-12 |
| 4.2 Context benchmarking | 19 | S4.2-01 to S4.2-19 |
| 5 Complete autonomous visual development environment | 6 | S5.0-01 to S5.0-06 |
| 5.1 Browser capabilities | 24 | S5.1-01 to S5.1-24 |
| 5.2 Multimodal transport | 16 | S5.2-01 to S5.2-16 |
| 5.3 Visual verification | 18 | S5.3-01 to S5.3-18 |
| 5.4 Application performance profiling | 17 | S5.4-01 to S5.4-17 |
| 5.5 Visual regression testing | 11 | S5.5-01 to S5.5-11 |
| 6 Real-model evaluation and intelligence measurement | 8 | S6.0-01 to S6.0-08 |
| 6.1 Evaluation categories | 28 | S6.1-01 to S6.1-28 |
| 6.2 Experimental controls | 14 | S6.2-01 to S6.2-14 |
| 6.3 Required metrics | 21 | S6.3-01 to S6.3-21 |
| 6.4 Live evaluation execution | 6 | S6.4-01 to S6.4-06 |
| 7 Improve verification architecture | 17 | S7.0-01 to S7.0-17 |
| 7.1 Prevent verification gaming | 8 | S7.1-01 to S7.1-08 |
| 7.2 Calibrated verification outcomes | 8 | S7.2-01 to S7.2-08 |
| 8 Compute-efficient orchestration | 2 | S8.0-01 to S8.0-02 |
| 8.1 Adaptive execution modes | 13 | S8.1-01 to S8.1-13 |
| 8.2 Dynamic computation allocation | 9 | S8.2-01 to S8.2-09 |
| 8.3 Reasoning-loop detection | 10 | S8.3-01 to S8.3-10 |
| 8.4 Scheduling | 11 | S8.4-01 to S8.4-11 |
| 9 Long-running autonomous execution | 9 | S9.0-01 to S9.0-09 |
| 9.1 Durable task state | 15 | S9.1-01 to S9.1-15 |
| 9.2 Progress measurement | 10 | S9.2-01 to S9.2-10 |
| 9.3 Autonomous error recovery | 11 | S9.3-01 to S9.3-11 |
| 10 Multi-model orchestration | 21 | S10.0-01 to S10.0-21 |
| 11 Expand backend interoperability | 24 | S11.0-01 to S11.0-24 |
| 12 Inference autotuning | 23 | S12.0-01 to S12.0-23 |
| 12.1 Optimization objectives | 10 | S12.1-01 to S12.1-10 |
| 12.2 Benchmark realism | 10 | S12.2-01 to S12.2-10 |
| 13 Interactive dashboard | 2 | S13.0-01 to S13.0-02 |
| 13.1 Dashboard: live execution | 13 | S13.1-01 to S13.1-13 |
| 13.2 Dashboard: inference monitoring | 12 | S13.2-01 to S13.2-12 |
| 13.3 Dashboard: task management | 11 | S13.3-01 to S13.3-11 |
| 13.4 Dashboard: development workspace | 9 | S13.4-01 to S13.4-09 |
| 13.5 Dashboard: evaluation workspace | 8 | S13.5-01 to S13.5-08 |
| 13.6 Dashboard: responsiveness and state synchronization | 5 | S13.6-01 to S13.6-05 |
| 14 Observability and reproducibility | 24 | S14.0-01 to S14.0-24 |
| 15 Security hardening | 25 | S15.0-01 to S15.0-25 |
| 16 Developer experience and packaging | 18 | S16.0-01 to S16.0-18 |
| 17 Required acceptance demonstrations | 1 | S17.0-01 to S17.0-01 |
| 17.A Reasoning improvement | 2 | S17.A-01 to S17.A-02 |
| 17.B Autonomous visual application development | 3 | S17.B-01 to S17.B-03 |
| 17.C Long-context operation | 2 | S17.C-01 to S17.C-02 |
| 17.D Crash recovery | 2 | S17.D-01 to S17.D-02 |
| 17.E Security enforcement | 2 | S17.E-01 to S17.E-02 |
| 17.F Performance optimization | 2 | S17.F-01 to S17.F-02 |
| 17.G Efficient simple-task handling | 1 | S17.G-01 to S17.G-01 |
| 17.H Objective preservation | 2 | S17.H-01 to S17.H-02 |
| 18 Implementation order | 2 | S18.0-01 to S18.0-02 |
| 18.1 Priority 0: correctness and security | 5 | S18.1-01 to S18.1-05 |
| 18.2 Priority 1: native inference and perception | 6 | S18.2-01 to S18.2-06 |
| 18.3 Priority 2: demonstrable intelligence improvements | 6 | S18.3-01 to S18.3-06 |
| 18.4 Priority 3: durable autonomous operation | 5 | S18.4-01 to S18.4-05 |
| 18.5 Priority 4: optimization and usability | 6 | S18.5-01 to S18.5-06 |
| 19 Final deliverables | 15 | S19.0-01 to S19.0-15 |
| 19.1 CHANGELOG.md | 1 | S19.1-01 to S19.1-01 |
| 19.2 ARCHITECTURE.md | 1 | S19.2-01 to S19.2-01 |
| 19.3 TEST_RESULTS.md | 1 | S19.3-01 to S19.3-01 |
| 19.4 BENCHMARK_RESULTS.md | 2 | S19.4-01 to S19.4-02 |
| 19.5 SECURITY.md | 1 | S19.5-01 to S19.5-01 |
| 19.6 CAPABILITY_MATRIX.md | 10 | S19.6-01 to S19.6-10 |
| 19.7 KNOWN_LIMITATIONS.md | 1 | S19.7-01 to S19.7-01 |
| 19.8 NEXT_STEPS.md | 1 | S19.8-01 to S19.8-01 |
| 20 Definition of success | 8 | S20.0-01 to S20.0-08 |
| 21 Expansion (mandatory): first-class dynamic subagents | 2 | S21.0-01 to S21.0-02 |
| 21.1 Agent lifecycle and identity | 9 | S21.1-01 to S21.1-09 |
| 21.2 Coordination | 6 | S21.2-01 to S21.2-06 |
| 21.3 Isolation, artifacts and integration | 4 | S21.3-01 to S21.3-04 |
| 21.4 Resources | 5 | S21.4-01 to S21.4-05 |
| 21.5 Results and verification | 2 | S21.5-01 to S21.5-02 |
| 21.6 Observability | 1 | S21.6-01 to S21.6-01 |
| 21.7 Validation | 2 | S21.7-01 to S21.7-02 |
| 21.8 Additional completion-pass requirements (resource failure mode) | 2 | S21.8-01 to S21.8-02 |
| 21.9 Release gate | 1 | S21.9-01 to S21.9-01 |

## Count per kind

| Kind | Items |
|---|---:|
| implementation | 509 |
| validation | 119 |
| metric | 77 |
| deliverable | 74 |
| principle | 53 |
| acceptance | 21 |
| **Total** | **853** |

## Section headings and ID ranges

- 0 Overview and objective: S0.0-01 to S0.0-07 (7)
- 1 Non-negotiable engineering principles: S1.0-01 to S1.0-15 (15)
- 2 Audit and repair the existing implementation: S2.0-01 to S2.0-02 (2)
- 2.1 Evaluation sandbox bypass: S2.1-01 to S2.1-10 (10)
- 2.2 Incomplete visual feedback loop: S2.2-01 to S2.2-13 (13)
- 2.3 Browser security: S2.3-01 to S2.3-17 (17)
- 2.4 Native Windows isolation: S2.4-01 to S2.4-15 (15)
- 2.5 Existing test reliability: S2.5-01 to S2.5-12 (12)
- 3 Dedicated native Basalt integration (target environment and reference measurements): S3.0-01 to S3.0-21 (21)
- 3.1 Backend capabilities: S3.1-01 to S3.1-27 (27)
- 3.2 Backend lifecycle management: S3.2-01 to S3.2-13 (13)
- 3.3 Performance telemetry: S3.3-01 to S3.3-21 (21)
- 4 Cache-aware context architecture: S4.0-01 to S4.0-20 (20)
- 4.1 Loss-aware compression: S4.1-01 to S4.1-12 (12)
- 4.2 Context benchmarking: S4.2-01 to S4.2-19 (19)
- 5 Complete autonomous visual development environment: S5.0-01 to S5.0-06 (6)
- 5.1 Browser capabilities: S5.1-01 to S5.1-24 (24)
- 5.2 Multimodal transport: S5.2-01 to S5.2-16 (16)
- 5.3 Visual verification: S5.3-01 to S5.3-18 (18)
- 5.4 Application performance profiling: S5.4-01 to S5.4-17 (17)
- 5.5 Visual regression testing: S5.5-01 to S5.5-11 (11)
- 6 Real-model evaluation and intelligence measurement: S6.0-01 to S6.0-08 (8)
- 6.1 Evaluation categories: S6.1-01 to S6.1-28 (28)
- 6.2 Experimental controls: S6.2-01 to S6.2-14 (14)
- 6.3 Required metrics: S6.3-01 to S6.3-21 (21)
- 6.4 Live evaluation execution: S6.4-01 to S6.4-06 (6)
- 7 Improve verification architecture: S7.0-01 to S7.0-17 (17)
- 7.1 Prevent verification gaming: S7.1-01 to S7.1-08 (8)
- 7.2 Calibrated verification outcomes: S7.2-01 to S7.2-08 (8)
- 8 Compute-efficient orchestration: S8.0-01 to S8.0-02 (2)
- 8.1 Adaptive execution modes: S8.1-01 to S8.1-13 (13)
- 8.2 Dynamic computation allocation: S8.2-01 to S8.2-09 (9)
- 8.3 Reasoning-loop detection: S8.3-01 to S8.3-10 (10)
- 8.4 Scheduling: S8.4-01 to S8.4-11 (11)
- 9 Long-running autonomous execution: S9.0-01 to S9.0-09 (9)
- 9.1 Durable task state: S9.1-01 to S9.1-15 (15)
- 9.2 Progress measurement: S9.2-01 to S9.2-10 (10)
- 9.3 Autonomous error recovery: S9.3-01 to S9.3-11 (11)
- 10 Multi-model orchestration: S10.0-01 to S10.0-21 (21)
- 11 Expand backend interoperability: S11.0-01 to S11.0-24 (24)
- 12 Inference autotuning: S12.0-01 to S12.0-23 (23)
- 12.1 Optimization objectives: S12.1-01 to S12.1-10 (10)
- 12.2 Benchmark realism: S12.2-01 to S12.2-10 (10)
- 13 Interactive dashboard: S13.0-01 to S13.0-02 (2)
- 13.1 Dashboard: live execution: S13.1-01 to S13.1-13 (13)
- 13.2 Dashboard: inference monitoring: S13.2-01 to S13.2-12 (12)
- 13.3 Dashboard: task management: S13.3-01 to S13.3-11 (11)
- 13.4 Dashboard: development workspace: S13.4-01 to S13.4-09 (9)
- 13.5 Dashboard: evaluation workspace: S13.5-01 to S13.5-08 (8)
- 13.6 Dashboard: responsiveness and state synchronization: S13.6-01 to S13.6-05 (5)
- 14 Observability and reproducibility: S14.0-01 to S14.0-24 (24)
- 15 Security hardening: S15.0-01 to S15.0-25 (25)
- 16 Developer experience and packaging: S16.0-01 to S16.0-18 (18)
- 17 Required acceptance demonstrations: S17.0-01 to S17.0-01 (1)
- 17.A Reasoning improvement: S17.A-01 to S17.A-02 (2)
- 17.B Autonomous visual application development: S17.B-01 to S17.B-03 (3)
- 17.C Long-context operation: S17.C-01 to S17.C-02 (2)
- 17.D Crash recovery: S17.D-01 to S17.D-02 (2)
- 17.E Security enforcement: S17.E-01 to S17.E-02 (2)
- 17.F Performance optimization: S17.F-01 to S17.F-02 (2)
- 17.G Efficient simple-task handling: S17.G-01 to S17.G-01 (1)
- 17.H Objective preservation: S17.H-01 to S17.H-02 (2)
- 18 Implementation order: S18.0-01 to S18.0-02 (2)
- 18.1 Priority 0: correctness and security: S18.1-01 to S18.1-05 (5)
- 18.2 Priority 1: native inference and perception: S18.2-01 to S18.2-06 (6)
- 18.3 Priority 2: demonstrable intelligence improvements: S18.3-01 to S18.3-06 (6)
- 18.4 Priority 3: durable autonomous operation: S18.4-01 to S18.4-05 (5)
- 18.5 Priority 4: optimization and usability: S18.5-01 to S18.5-06 (6)
- 19 Final deliverables: S19.0-01 to S19.0-15 (15)
- 19.1 CHANGELOG.md: S19.1-01 to S19.1-01 (1)
- 19.2 ARCHITECTURE.md: S19.2-01 to S19.2-01 (1)
- 19.3 TEST_RESULTS.md: S19.3-01 to S19.3-01 (1)
- 19.4 BENCHMARK_RESULTS.md: S19.4-01 to S19.4-02 (2)
- 19.5 SECURITY.md: S19.5-01 to S19.5-01 (1)
- 19.6 CAPABILITY_MATRIX.md: S19.6-01 to S19.6-10 (10)
- 19.7 KNOWN_LIMITATIONS.md: S19.7-01 to S19.7-01 (1)
- 19.8 NEXT_STEPS.md: S19.8-01 to S19.8-01 (1)
- 20 Definition of success: S20.0-01 to S20.0-08 (8)
- 21 Expansion (mandatory): first-class dynamic subagents: S21.0-01 to S21.0-02 (2)
- 21.1 Agent lifecycle and identity: S21.1-01 to S21.1-09 (9)
- 21.2 Coordination: S21.2-01 to S21.2-06 (6)
- 21.3 Isolation, artifacts and integration: S21.3-01 to S21.3-04 (4)
- 21.4 Resources: S21.4-01 to S21.4-05 (5)
- 21.5 Results and verification: S21.5-01 to S21.5-02 (2)
- 21.6 Observability: S21.6-01 to S21.6-01 (1)
- 21.7 Validation: S21.7-01 to S21.7-02 (2)
- 21.8 Additional completion-pass requirements (resource failure mode): S21.8-01 to S21.8-02 (2)
- 21.9 Release gate: S21.9-01 to S21.9-01 (1)
