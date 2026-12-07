# Test results — v0.3.0 development branch

Test commands are run from the repository root. Do not confuse fixture-based verification with actual model inference or independent sandbox containment.

| Evidence / environment | Tests | Pass | Fail | Error | Skip |
|---|---:|---:|---:|---:|---:|
| Earlier Windows operator pass, merge-gaps-suite.log | 547 | 532 | 0 | 0 | 15 |
| GitHub Actions 47745298595, Ubuntu 24.04 Python 3.12 quick job | 43 | 43 | 0 | 0 | 0 |
| Same run, macOS Python 3.11 | 629 | 594 | 2 | 4 | 29 |
| Local reconstructed source, operator-plan and evolution tests | 5 | 5 | 0 | 0 | 0 |
| Local reconstructed source, checkpoint/resume | 3 | 3 | 0 | 0 | 0 |
| Local reconstructed source, search | 2 | 2 | 0 | 0 | 0 |
| Local reconstructed source, context probes | 3 | 3 | 0 | 0 | 0 |
| Local reconstructed source, lifecycle/command isolation | 7 | 7 | 0 | 0 | 0 |

The prior Ubuntu quick and package-smoke jobs passed in GitHub Actions run 47745298595. The macOS failures comprised four subprocess readiness timeouts plus two cancellation timing regressions. The latter were addressed by commit 2ed712bb; loopback fixture initialization and process pipe teardown were addressed by ac0a6627. Local lifecycle tests passed after the changes, but macOS retesting is required. Other matrix jobs in that run were superseded by later pushes.

Commands for reproducing the targeted groups:
```sh
python -m unittest tests.test_operator_plan_completion tests.test_verification_v030.TestPlanEvolution -v
python -m unittest tests.test_orchestration_durability.TestCheckpointResume -v
python -m unittest tests.test_search_reasoning tests.test_context_probes -v
python -m unittest tests.test_basalt_backend.ManagedLifecycle tests.test_visual_loop.DevServerLifecycle tests.test_security_paths.TestVisualAppCommandGate -v
python -m unittest discover -v
```

The local reconstruction is Linux/Python 3.13, derived from the earlier clean archive and patched for the relevant code; it is not an exact complete branch checkout. Latest full matrix results, per-platform skip analysis, actual target GPU/provider tests, independent security review and live acceptance remain open. Historical logs are under reports/v030-completion/; the current continuation record identifies changes and evidence by revision. CI runs: https://github.com/US0RIS/Basalt-Harness/actions/runs/47745298595 .
