# Security model and threat model — Basalt Harness 0.2.0

## What is being protected

| Asset | Examples |
|---|---|
| Your files | Everything outside the harness workspace, and the workspace itself against unapproved changes. |
| Credentials | Backend API keys, harness API keys, secrets that appear in files or tool output. |
| Your network | LAN services, cloud metadata endpoints, localhost admin interfaces. |
| Integrity of results | The harness must not report something as verified or completed when it was not. |
| The harness itself | Configuration, approvals, memory, the job queue. |

## Who might attack, and how

| Adversary | Capability |
|---|---|
| **Malicious content** | A web page, document, repository file or MCP/API response containing instructions ("prompt injection"). This is the most likely threat. |
| **The model itself** | Misaligned, confused or manipulated output: wrong code, destructive commands, false claims of success. |
| **Other local software** | A browser tab or local process making requests to the harness port (CSRF, DNS rebinding). |
| **Network attackers** | Only if you deliberately expose the port beyond localhost. |

Out of scope: an attacker who already has your user account, a malicious backend server you configured yourself, and supply-chain compromise of Python or the OS.

## Boundaries enforced in code (not by prompts)

### 1. Execution isolation (`harness/sandbox.py`)

The harness measures isolation, then reports it. It never assumes it.

| Provider | Filesystem | Network | Processes and resources | Level |
|---|---|---|---|---|
| `docker` | Container with a read-only root. The workspace is mounted read-only unless writing is explicitly authorised. A scratch directory is read-write. | `--network none` | pids, memory and CPU limits; `--cap-drop ALL`; `no-new-privileges`; non-root user | strong (🧪 not exercised on the build machine) |
| `landlock` (Linux 5.13+) | Kernel Landlock rules. Readable: system and Python directories plus the workspace. Writable: the scratch directory only. | Empty network namespace (no interfaces); Landlock TCP rules as backup | PID namespace (all descendants die with the sandbox), rlimits on CPU, address space, file size, processes and open files; `no_new_privs` | strong (✅ self-tested) |
| `restricted` | A PEP 578 audit hook blocks writes, reads outside allowed roots, sockets, subprocess and ctypes | Blocked by the hook | rlimits (POSIX) or a Job Object (Windows: memory, process count, kill-on-close) | guarded — **not a security boundary** |
| `native` | none | none | timeout and process-tree kill only | none |

**Self-test.** At startup the selected provider runs hostile probes: read a secret outside the sandbox, write outside, open a socket, write inside. A provider is labelled `strong` **only if every probe behaves as claimed**; otherwise it is downgraded.

**Policy coupling.** Code execution is classed `exec` (allowed by default) **only** when a self-tested strong sandbox is active. Otherwise it is `exec_unsandboxed`, which asks you by default. On Windows without Docker, that means every code execution asks. You can change `policy.exec_unsandboxed`, knowingly.

**Model-written verifier code** always runs through the same provider. It never runs inside the harness process.

### 2. Permissions and approvals (`permissions.py`, `orchestrator.execute_tool`)

Every tool call goes through these steps in order:
1. Schema validation.
2. Idempotency check. A completed identical side effect is never re-run; an *ambiguous* one (from a crash) is refused.
3. Precheck. Doomed actions are rejected before anyone is asked to approve them.
4. Action-class classification.
5. Policy decision: `allow`, `ask` or `deny`.
6. Approval, through the CLI prompt or the token-protected web page. A timeout counts as a denial.
7. Execution.
8. Audit log entry.

The policy classes are `read`, `write`, `overwrite`, `exec`, `exec_unsandboxed`, `shell`, `network`, `external` and `test_modify`.

**Taint escalation.** Once a task has read untrusted content (files, web pages, tool output), every side-effecting class that was `allow` becomes `ask` for that task. This is the main defence against prompt injection turning into actions.

**Read-before-write.** An existing file can only be modified after the task has read it. Edits that reduce the number of tests or asserts, or add skips, are classed `test_modify` and need separate approval.

### 3. Filesystem confinement for tools (`tools.safe_path`)

All file tools resolve paths, symlinks included, and refuse anything outside the workspace. Writes are atomic (temporary file, then rename). Old versions are backed up per task.

### 4. Network egress (`web.py`)

- **Schemes and URLs:** only `http` and `https`. URLs with embedded credentials are refused.
- **Address checks:** every resolved address is checked against private, loopback, link-local, CGNAT, multicast, reserved, IPv4-mapped and cloud-metadata ranges.
- **DNS rebinding:** the connection is **pinned to the vetted IP**, so a second DNS answer cannot redirect it.
- **Redirects:** re-validated at every hop.
- **Responses:** size limits; binary content types are refused (no arbitrary downloads).
- **Browser rendering:** every sub-request the page makes goes through the same address check.
- **Exceptions:** only explicitly allow-listed hosts are exempt.
- **Known gap:** the client does not use `HTTP(S)_PROXY`.

### 5. API authentication (`security.py`, `server.py`)

**Endpoints:** every endpoint except `/health` requires a scope:

| Scope | Grants |
|---|---|
| `inference` | chat endpoints |
| `read` | status, tasks, events, hardware |
| `approve` | approvals |
| `admin` | jobs, memory, audit |

**Keys:** stored only as SHA-256 hashes (`api_keys.json`, mode 0600 where supported). The first `serve` creates an admin key and prints it once.

**`local-trusted` mode** (for Ollama-protocol clients that cannot send keys):
- Loopback clients get `inference` and `read` only.
- Requests carrying a browser `Origin` header are refused.
- A non-loopback `Host` header is refused (DNS-rebinding protection).
- POST bodies must be JSON (blocks simple-form CSRF).
- `approve` and `admin` **always** need a key.

**Exposure:** binding to a non-loopback address requires `auth.allow_remote=true` **and** `auth.mode=required`. Otherwise the server refuses to start.

**Limits:** per-principal token-bucket rate limiting, a request body size limit, and a concurrent-inference limit (429 when exceeded). Denied requests are written to the audit log.

### 6. Secrets (`security.Redactor`)

The redactor masks:
- known token formats: harness keys, OpenAI/Anthropic-style keys, GitHub, AWS, Slack and Google;
- bearer tokens, private-key blocks, and `password=`/`token=` assignments;
- every configured secret, as an exact string.

It is applied to:
- the event log (SQLite and JSONL);
- stored tool arguments and outputs;
- the tool text the model sees;
- stored memory;
- `/status` config output.

### 7. Integrity of results

- **Frozen plan:** verification plans are written before any candidate exists, then stored with a hash. They are re-read and hash-checked at every verification, so the solver cannot change its own acceptance criteria.
- **Status discipline:** model review is never reported as proof.
- **Overclaims:** "verified", "all cases pass" and similar claims are flagged when no check supports them.
- **Files on disk:** a changed file (hash mismatch) fails verification.

## Known residual risks

| Risk | Detail |
|---|---|
| Windows without Docker | There is no strong sandbox. The audit-hook guard can be bypassed by determined code. Approval is the real control, so keep `exec_unsandboxed: ask`. |
| Shell commands under `restricted`/`native` | Only resource limits apply. Shell always asks by default. |
| Landlock on older kernels | ABI < 4 without user namespaces cannot block the network. The provider then reports itself unavailable and is not used. |
| Running as root | `RLIMIT_NPROC` does not apply to root. The PID namespace still contains every process. |
| MCP servers and plugins | They run with *your* privileges, outside the sandbox. Their tools are classed `external` (ask) unless you mark a read-only MCP tool as trusted. Plugins load only when `enable_plugins=true`. |
| Prompt injection that stays read-only | Injected text can still mislead the *answer*. Taint escalation stops it from triggering side effects; verification and citations limit the damage. |
| Local malware with your privileges | It can read `.harness/` (memory, logs, key hashes). Encryption at rest is not implemented. |
| Same-model reviewer | It can share the solver's blind spots. This is labelled in the output. Use `roles.reviewer` with a different model. |
