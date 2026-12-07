# Release validation

Generated 2026-12-06T19:08:53Z at git head `0d21eb0ea039`; strict=False.

**Release ready: NO** (7/17 gates pass; blocking failures: a_requirements_audited, e_acceptance_A_to_H, f_dynamic_subagents, g_live_model_evals, h_dashboard, i_crash_recovery_live, j_package_smoke, k_independent_audit, l_documents)

| Gate | Mandatory | Status | Title |
|---|---|---|---|
| a_requirements_audited | yes | FAIL | Every requirement audited; none unaudited/not_implemented/partial among implementation, acceptance and validation items |
| b_coverage_references | yes | PASS | Every referenced implementation symbol, test and evidence path exists |
| c_regression_suite | yes | PASS | Full regression suite log: fresh, 0 failures, 0 errors |
| d_security_suites | yes | PASS | Security suites passed (sandbox, paths, browser) |
| e_acceptance_A_to_H | yes | FAIL | Acceptance demonstrations A-H: raw measurements exist and meet their evidence criteria |
| f_dynamic_subagents | yes | FAIL | Dynamic-subagent acceptance (21.7): integration run and single- vs multi-agent comparison with metrics |
| g_live_model_evals | yes | FAIL | Live-model evaluation results from a real backend model id (not scripted) |
| h_dashboard | yes | FAIL | Dashboard evidence: screenshots and passing test log |
| i_crash_recovery_live | yes | FAIL | Crash recovery demonstrated with a live model |
| j_package_smoke | yes | FAIL | Package smoke test: fresh venv install of the release zip, CLI + diagnostics + unit subset |
| k_independent_audit | yes | FAIL | Independent final audit present with no open blocking findings |
| l_documents | yes | FAIL | Required deliverable documents exist and are updated; NEXT_STEPS defers no mandatory item |
| m_no_secrets | yes | PASS | No credentials in the release tree |
| n_version_consistent | yes | PASS | Version 0.3.0 consistent across harness, pyproject and CHANGELOG |
| x_dependency_lock | advisory | PASS | Dependency lock file present and fully pinned |
| y_ci_matrix | advisory | PASS | CI matrix covers Windows/macOS/Linux x 3.11/3.12/3.13 and uploads logs |
| z_cross_platform_runs | advisory | FAIL | Archived CI logs from Windows, macOS and Linux runs |

## a_requirements_audited - FAIL

- **coverage.json vs requirements.json**
  - 853 problem(s) over 853 requirements
  - S0.0-01: status 'unaudited' (not audited)
  - S0.0-02: status 'unaudited' (not audited)
  - S0.0-03: status 'unaudited' (not audited)
  - S0.0-04: status 'unaudited' (not audited)
  - S0.0-05: status 'unaudited' (not audited)
  - S0.0-06: status 'unaudited' (not audited)
  - S0.0-07: status 'unaudited' (not audited)
  - S1.0-01: status 'unaudited' (not audited)
  - S1.0-02: status 'unaudited' (not audited)
  - S1.0-03: status 'unaudited' (not audited)
  - S1.0-04: status 'unaudited' (not audited)
  - S1.0-05: status 'unaudited' (not audited)
  - S1.0-06: status 'unaudited' (not audited)
  - S1.0-07: status 'unaudited' (not audited)
  - S1.0-08: status 'unaudited' (not audited)
  - S1.0-09: status 'unaudited' (not audited)
  - S1.0-10: status 'unaudited' (not audited)
  - S1.0-11: status 'unaudited' (not audited)
  - S1.0-12: status 'unaudited' (not audited)
  - S1.0-13: status 'unaudited' (not audited)
  - S1.0-14: status 'unaudited' (not audited)
  - S1.0-15: status 'unaudited' (not audited)
  - S2.0-01: status 'unaudited' (not audited)
  - S2.0-02: status 'unaudited' (not audited)

## e_acceptance_A_to_H - FAIL

- **A reasoning improvement (raw vs full harness, paired, CIs reported)**
  - missing evidence file reports/v030-completion/release/acceptance/A-reasoning.json
- **B autonomous visual application development**
  - missing evidence file reports/v030-completion/release/acceptance/B-visual-app.json
- **C long-context operation**
  - missing evidence file reports/v030-completion/release/acceptance/C-long-context.json
- **D crash recovery**
  - missing evidence file reports/v030-completion/release/acceptance/D-crash-recovery.json
- **E security enforcement (multiple execution paths)**
  - missing evidence file reports/v030-completion/release/acceptance/E-security.json
- **F performance optimization (default vs autotuned)**
  - missing evidence file reports/v030-completion/release/acceptance/F-performance.json
- **G efficient simple-task handling**
  - missing evidence file reports/v030-completion/release/acceptance/G-simple-tasks.json
- **H objective preservation**
  - missing evidence file reports/v030-completion/release/acceptance/H-objective-preservation.json

## f_dynamic_subagents - FAIL

- **subagent integration + comparison**
  - missing evidence file reports/v030-completion/release/subagents/comparison.json

## g_live_model_evals - FAIL

- **live eval manifest**
  - missing evidence file reports/v030-completion/release/live-eval/manifest.json

## h_dashboard - FAIL

- **dashboard screenshots**
  - 0 valid file(s) match reports/v030-completion/release/dashboard/*.png; need 5
- **dashboard test log**
  - missing log reports/v030-completion/release/dashboard/dashboard-tests.log

## i_crash_recovery_live - FAIL

- **D with live model**
  - missing evidence file reports/v030-completion/release/acceptance/D-crash-recovery.json

## j_package_smoke - FAIL

- **smoke zip == dist zip**
  - missing dist/basalt-harness-0.3.0.zip.sha256

## k_independent_audit - FAIL

- **audit report**
  - 0 valid file(s) match reports/v030-completion/final-audit.md; need 1
- **audit findings**
  - missing evidence file reports/v030-completion/final-audit.json

## l_documents - FAIL

- **documents**
  - CHANGELOG.md: unchanged since baseline commit 529cfe1
  - CHANGELOG.md: contains stale phrase 'not a production-ready release'
  - CHANGELOG.md: contains stale phrase 'partial implementation of the v0.3.0'
  - ARCHITECTURE.md: unchanged since baseline commit 529cfe1
  - TEST_RESULTS.md: does not mention version 0.3.0
  - TEST_RESULTS.md: unchanged since baseline commit 529cfe1
  - BENCHMARK_RESULTS.md: does not mention version 0.3.0
  - BENCHMARK_RESULTS.md: unchanged since baseline commit 529cfe1
  - CAPABILITY_MATRIX.md: does not mention version 0.3.0
  - CAPABILITY_MATRIX.md: unchanged since baseline commit 529cfe1
  - KNOWN_LIMITATIONS.md: does not mention version 0.3.0
  - KNOWN_LIMITATIONS.md: unchanged since baseline commit 529cfe1
  - NEXT_STEPS.md: does not mention version 0.3.0
  - NEXT_STEPS.md: unchanged since baseline commit 529cfe1
  - README.md: contains stale phrase 'Development checkpoint'
- **NEXT_STEPS.md**
  - contains stale phrase 'Remaining engineering work'
  - contains stale phrase 'Do not certify release completion'

## z_cross_platform_runs - FAIL

- **linux**
  - missing log reports/v030-completion/release/ci/linux.log
- **macos**
  - missing log reports/v030-completion/release/ci/macos.log
- **windows**
  - missing log reports/v030-completion/release/ci/windows.log
