# Security model and limits

The operator, configuration, inference engine, sandbox images and explicitly installed extensions are trusted. Model output, external data and generated programs are untrusted. Keep credentials outside the workspace, project and mounted directories. This development checkpoint is not suitable for unattended adversarial execution.

Evaluation requires a self-tested Docker/Podman provider, no network, fresh scratch workspace, read-only root, dropped capabilities, resource ceilings and single-process grading. Reference expected values are compared in the host. An unavailable grader is never a successful result. Per-trial databases and workspaces are separate, weak execution and extensions disabled. Candidate and output emitter still share the interpreter; this is not a proof of semantic independence. Real container containment is untested here. Generated verification requires a verified strong provider; its process restrictions and test independence are not exhaustive.

Frozen plan IDs are task-scoped and plan replacement rejected. Optional operator-authored acceptance manifests are protected outside the workspace and checks use host-side expected values. Hidden inputs/expected values are not returned by context_read; the user or authenticated operator remains trusted. A model-authored plan is not equivalent to independently authored acceptance criteria. Filesystem checks reject many paths, links and special files; they do not eliminate all TOCTOU races. Workspace and harness state cannot overlap. Read-only git is still host execution, requiring weak-execution authorization. Configured CLI/MCP/Python plugins remain trusted operator code, not sandboxed.

Default browser provider is a network-disabled Docker/Podman worker, no writable host project mount, bounded CPU/memory/processes, self-test required. Public HTTP(S) is routed through a bounded GET/HEAD broker, pinned DNS/IP connections, private/metadata denial, stripped credentials, and validated redirects/subresources. Explicit allowlisted private literal IP or localhost access is limited to the initially authorized origin. Offline previews and container-local app server use no host egress; server launch requires execution permission. Service workers, downloads and WebSockets are restricted. No browser container execution was verified on this host. The explicit host browser fallback is weaker and not safe for untrusted content. Browser/kernel/container vulnerabilities and incomplete containment probes remain relevant.

Windows Job Objects are resource containment, not native security isolation; native Windows restricted-token/AppContainer/ACL/Hyper-V work is incomplete. Landlock without namespace coverage is not strong; restricted Python and deny lists are not security boundaries. Weak shell and other weak execution require separate authorization under default policy. Disabling approvals or changing policy can weaken protection. Dashboard endpoints enforce API key scopes; unauthenticated dashboard shell contains no task data. Do not expose the service publicly without additional controls. No production security certification, penetration testing or comprehensive audit of dependencies, extension paths, filesystem races, browser compromise or host runtime has occurred.

Additional enforcement: bounded handle-based ordinary file reads and replacements reject hardlinks, symlinks and Windows reparse points; POSIX writes use retained parent directory handles. The Windows handle check is defense in depth, not a hostile-race-proof sandbox. Backend redirects are refused, response JSON is bounded, native server state controls are loopback/operator-only, and task-scoped persistent browser sessions cannot be attached from another task. The host trace export defaults to metadata and avoids checkpoint state or hidden expected answers; opt-in content export can contain private material and redaction is not complete anonymization. The checksum chain detects accidental modifications but is not a signed authenticity proof.

## Execution isolation providers (v0.3.0 completion)

`harness.sandbox.detect_capabilities()` returns, per provider, `filesystem / network / process / resources / secrets`
as `enforced` (kernel/container-enforced AND proven by a self-test on this host), `contained` (best-effort, not a
security boundary) or `unavailable`, each with evidence. Resource containment (Job Object, rlimit, cgroup) is
reported separately from security isolation.

* `docker` - read-only root, tmpfs scratch, `--cap-drop ALL`, no-new-privileges, non-root, pids/memory/cpu limits,
  `--network none`, only the scratch dir and a read-only workspace are mounted (a data dir nested in the workspace is
  masked by a tmpfs). The self-test probes absolute guest paths (a Windows host path is only a relative file name
  inside a Linux guest, which is why the original probe was meaningless).
* `appcontainer` (Windows) - AppContainer token with zero capabilities inside a Job Object (kill-on-close, process,
  memory, CPU-time caps, UI restrictions). ACL grants go to the container SID only, are recorded in
  `<data>/sandbox/_acl_ledger.json` and revoked by `provider.teardown()`. The interpreter install dir receives a
  read+execute grant. Sendto() on UDP succeeds inside the container but the datagram is dropped; the self-test proves
  non-delivery to a control-verified listener. Windows deny ACEs are ignored for AppContainer SIDs (verified), so
  data-dir hiding is done by not granting.
* `wsl` (Windows host) - Landlock + user/net/pid namespaces inside the distro. Landlock rules never match files on
  `/mnt/<drive>` (9p), so the workspace is staged into a private WSL-native copy (read-only; writable workspaces are
  refused) and scratch files are copied back (regular files only). Windows interop is proven unreachable.
* `restricted` / `native` - never strong. `SandboxManager.run()` refuses (sandbox_error) unless strong isolation is
  verified, or `authorized_weak=True` is passed by the approval path; `require_strong=True` forbids weak execution.

Known remaining risks: enabled plugins and operator-defined CLI/MCP tools run in-process/unsandboxed (approval-gated);
`visual_app` command mode starts a host process (now `exec_unsandboxed`, env scrubbed); harness.evals grading only
accepts the docker provider.
