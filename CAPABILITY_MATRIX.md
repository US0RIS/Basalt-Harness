# Capability matrix — evidence as of continuation pass 4

Status vocabulary: **implemented** (real execution path), **unit-tested** (focused tests), **integration-tested** (components/processes together), **live-model-tested** (real backend/model), **validated on Windows**, **validated on macOS**, **validated on Linux** (only the stated feature/revision and environment), **incomplete**, **unsupported**. A historical pass or a scripted fixture does not validate the complete current release.

| Feature | Implementation / testing | Windows | macOS | Linux | Remaining |
|---|---|---|---|---|---|
| Basalt inference/telemetry | implemented; live-model-tested historically | historical operator live | incomplete | unit-tested / integration-tested fixtures | current live engine and GPU acceptance |
| Ollama and generic APIs | implemented; integration-tested; historical Ollama vision | historical live vision | incomplete | fixtures | specific vendor versions |
| Native isolation | implemented in part; self-test required | AppContainer code, historical provider evidence | incomplete | container/Landlock conditional tests | Restricted Token; experimental VM transports need live self-tests |
| Browser/visual loop | implemented; integration-tested historically | historical headless render and vision sample | incomplete | fixture/pixel tests | live autonomous visual and profiling |
| Context management | implemented; unit-tested; live-model-tested historical retrieval | 123K and 229K retrieval only | incomplete | focused compaction/probe tests | full sweep and cache proof |
| Verification, amendments, search | implemented; unit-tested/integration-tested | historical verifier suite | incomplete | local focused fixtures | real-model effectiveness and independent audit |
| Agents/DAGs/roles | implemented; unit-tested/integration-tested | historical suite | incomplete | focused fixture tests | sustained/live comparisons |
| Durability and recovery | implemented; integration-tested process fixtures | historical checkpoints | prior failing resume cases | focused resume tests | real-model multi-hour and crash recovery |
| Scheduling/telemetry | implemented in part; unit-tested | historical A/B and GPU telemetry | incomplete | focused admission tests | mixed workloads, exact token timing, NUMA |
| Autotuning | implemented in part; historical live-model-tested A/B | historical 30 items per arm | incomplete | helper tests | search and stability across knobs |
| Dashboard/SSE/artifacts | implemented in part; integration-tested | historical browser/API evidence | incomplete | focused API and stream tests | richer controls, browser validation and sustained responsiveness |
| Eval suite / benchmarks | implemented; unit-tested; historical workload A/B | historical speed benchmark | incomplete | focused fixture tests | category comparison and acceptance A–H |
| Packaging/CI | implemented; integration-tested package smoke | full current matrix incomplete | prior full matrix failed | prior Ubuntu quick/package passed | full final release matrix |
| Windows Sandbox/Hyper-V | experimental opt-in transports; fixture tests only | live validation pending | not applicable | not applicable | actual launch/isolation/cleanup tests; process/disk limits and writeback |

For individual statuses and exact evidence paths see reports/v030-completion/coverage.json. Current complete-release status is incomplete. No row represents an unmeasured current platform pass.
