# Test results — actual execution

Host: Linux x86_64, Python 3.13.5, no live Basalt model, no working Docker/Podman daemon, Chromium blocked by environment administrator. No Windows or macOS execution. Commands executed from repo root.

| Run | Tests | Pass | Fail | Error | Skip | Exit |
|---|---:|---:|---:|---:|---:|---:|
| Inherited checkpoint full suite | 118 | 106 | 0 | 0 | 12 | 0 |
| Earlier continuation full suite | 124 | 112 | 0 | 0 | 12 | 0 |
| Focused continuation tests | 10 | 10 | 0 | 0 | 0 | 0 |
| Revised full suite | 128 | 116 | 0 | 0 | 12 | 0 |

Revised full run: `python -m unittest discover -v`, 54.481s. Full raw output `reports/verified-suite.log`, exit status `reports/verified-suite.exit`. Focused tests: `python -m unittest tests.test_continuation -v`. Real local HTTP fixture tests exercise session headers, native diagnostics, dashboard scopes; image fixtures test pixel changes/masks; abrupt child process exits without cleanup and proves SQLite checkpoint recovery. Other inference and some tool tests use scripted models or trusted fixtures. Browser fail-closed test simulates unavailable provider; no actual browser or sandbox containment proof. All logs included for provenance; earlier interrupted/failing runs are historical and not current results.

Skipped: 1 browser render (admin restriction); 1 general strong sandbox requirement; 8 Landlock + namespace tests; 1 Docker/Podman isolation; 1 Windows Job Object. See log for exact names. No skips counted as passes. CI matrix for Windows/macOS/Linux exists but has not run here. No live real-model benchmarks were executed. Acceptance runner help and version command executed, but actual visual task not executed. The acceptance script and documentation were finalized after the full test run; they do not change runtime code paths (except Basalt module docstring). 

## Additional implementation suite

`python -m unittest discover -v`: 138 tests executed, 126 passed, 0 failures, 0 errors, 12 skipped, 57.112 seconds. Raw log: `reports/final-completion.log`. Ten additional tests include local HTTP broker and origin isolation checks, native launch help validation fixture, frozen-plan isolation, hidden operator acceptance, measured VRAM gate, weak shell permission, verifier path rejection, persisted evaluation job with a scripted backend, explicit budget ceilings. These are not live model, Docker or Windows results. `python -m compileall -q harness tests acceptance` and `node --check` of dashboard embedded script both succeeded. Earlier logs are retained as historical evidence; current test result is the 138-test run. No live-model or target-machine acceptance test has been completed.

## Latest runtime regression suite

`python -m unittest discover -v` — 149 tests ran in 58.085 seconds: **137 passed, 0 failures, 0 errors, 12 skipped**, exit 0. See `reports/v030-final-suite.log` and `.exit`. The 11 new tests in `tests/test_completion_v030.py` cover documented HTTP protocol payloads, authorization/redirect refusal, strict grading, independent formal checkers and coverage, linked file rejection, task-scoped persistent session ownership, trace integrity/read-only database access, resource-sampler reporting, model-package fingerprint, role routing and concurrent reservation admission. HTTP and scripted inference/session fixtures do not substitute for actual native engine, browser, Docker or model execution. The complete suite was run against the final runtime; acceptance command-line scripts and documentation were updated afterward. Python compilation, dashboard JS syntax and CLI version/help were checked. No live model or target-platform validation was performed.

The new staged runner was executed with `python -m acceptance.run_suite --config examples/basalt-local.json --out /tmp/basalt-acceptance-de-v030 --stages D,E --timeout 120`. D: four passes, zero skips; E: 26 passes, 11 skips, zero failures/errors. Both commands exited zero. Actual logs and summary are in `reports/acceptance-de/`. D is process/checkpoint recovery, not live model/OS recovery; E is local regression evidence, not proof of the unavailable strong container/Windows enforcement.
