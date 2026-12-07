# Experimental Windows VM transports

Two opt-in providers have been implemented. Neither is auto-selected, neither is a strong-isolation provider, and neither is eligible for automatic verification/evaluation grading. Both require explicit weak-execution authorization. An unavailable pinned provider returns an error; it never falls back to native execution.

## Windows Sandbox
Requires Windows 11 24H2+ with the Windows Sandbox optional feature and `wsb.exe`, plus a separate trusted local Windows Python distribution containing python.exe. Set the following **operator-controlled** config values:

```json
{"sandbox":{"provider":"windows_sandbox","windows_sandbox_enabled":true,"windows_sandbox_python_dir":"C:\\BasaltGuestPython"}}
```

The provider stages bounded regular-file snapshots of the workspace and Python runtime, excluding the private harness data directory. It requests disabled network, GPU and host redirection and Protected Client, then uses a unique session ID. It exposes only the staged inputs and a dedicated writable output directory; output is untrusted and read after targeted session stop. No workspace writeback, extra mounts, host execution fallback or strong claim. Guest-side output capture bounds normal output but the writable share is not an enforced host disk quota. The current CLI does not provide process I/O; a fixed guest runner bridges that gap. Guest System context is inside the VM, not on the host. The CLI/feature, actual mapping and stop semantics must be validated on the target Windows release.

## Hyper-V Windows containers
Requires a local Docker engine in Windows-container mode, Hyper-V enabled, and a trusted preinstalled Windows image with Python on PATH and ContainerUser support. Configure:

```json
{"sandbox":{"provider":"hyperv","hyperv_enabled":true,"hyperv_image":"operator-reviewed-local-image:tag"}}
```

Uses the local named pipe, resolves the local image ID, creates a uniquely named stopped container with explicit Hyper-V isolation, no network, no pull, memory budget, non-administrator user and a single read-only staging mount. Inspects the effective configuration before starting; a different isolation/network/mount/user fails closed. Output is streamed with caps; removal targets only the created container. No switch of container mode, enabling features, service restart, download, existing-VM modification or writable workspace. Unsupported engine options fail closed. Process/disk quotas and real isolation guarantees are not established.

## Operator smoke
On a prepared Windows system, run the benign fixture (each invocation starts two disposable sessions; no model-generated code):

```powershell
python -m acceptance.windows_vm_transports --config harness.json --provider windows_sandbox --execute --out reports/windows-sandbox-smoke.json
python -m acceptance.windows_vm_transports --config harness.json --provider hyperv --execute --out reports/hyperv-smoke.json
```

A passing smoke only establishes that the transport ran the fixture. Fixture-based CI tests cover argument construction, configuration rejection, staging bounds, result reading and lifecycle; they do not prove real isolation. Independently test host-secret denial, filesystem write confinement, network blocking, process and memory limits, cancellation and cleanup before considering promotion. Until then both remain limited and must not grade untrusted generated programs. Inspect preserved staging paths after cleanup failures. No Windows feature is enabled automatically.

Implementation references: [Windows Sandbox CLI](https://learn.microsoft.com/en-us/windows/security/application-security/application-isolation/windows-sandbox/windows-sandbox-cli), [Windows Sandbox configuration](https://learn.microsoft.com/en-us/windows/security/application-security/application-isolation/windows-sandbox/windows-sandbox-configure-using-wsb-file), [Windows container isolation modes](https://learn.microsoft.com/en-us/virtualization/windowscontainers/manage-containers/hyperv-container), [Docker run reference](https://docs.docker.com/reference/cli/docker/container/run/).
