# Plugin development — v0.3.0

Plugins are explicitly trusted Python code loaded into the harness process, not sandboxed model-generated code. Keep interop.enable_plugins false unless you have reviewed every module in the configured directory. Do not load downloads or model-written modules automatically.

## Minimal plugin

See examples/plugins/word_count.py. A module exports a TOOLS list of harness.tools.Tool objects. Each specifies a unique tool name, description, JSON-schema parameters, implementation receiving ToolContext and arguments, and an action classifier. Return ToolResult with status (ok/error), output, optional artifacts and provenance. The context provides the workspace, task/session IDs, data directory and services. Use safe_path for workspace-relative paths and the existing bounded file helpers for file reads. Do not assume safe_path alone constitutes a full race-resistant security boundary.

Classify actual operations accurately: read-only work as read, workspace changes as write/overwrite, external operations as external or the relevant existing permission action. Declare side_effect for non-repeatable operations so journal-based idempotency applies. Validate data; never evaluate input as code, inherit secrets, or bypass the ordinary permission/sandbox path. Tool descriptions and results should distinguish measured facts from claims.

## Enable and test

Merge into a local harness.json: {"interop":{"enable_plugins":true,"plugins_dir":"examples/plugins"}}. Restart the harness; inspect the tool registry before use. Start with a disposable workspace and a test model. Test malformed arguments, denied actions, repeated side effects, cancellation, path confinement and unavailable dependencies. Disable unneeded plugins and keep them outside model-editable workspaces. The harness does not supply a process isolation boundary around arbitrary trusted plugin code.

MCP, OpenAPI and command integrations are separate interop providers. See examples/interop_example.json and the security documentation; do not grant blanket trust to unreviewed providers.
