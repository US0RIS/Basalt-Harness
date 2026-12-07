# HTTP API — Basalt Harness 0.2.0

The server starts with `python -m harness serve` (default `127.0.0.1:8765`).

**Authentication:** send `Authorization: Bearer <key>` (or `X-API-Key`). Each route needs a scope:

| Scope | Covers |
|---|---|
| — | `/health` only |
| `inference` | chat and model endpoints |
| `read` | status, tasks, events, hardware, sandbox, jobs (GET) |
| `approve` | approvals (or the page token) |
| `admin` | audit, memory, job/task control |

Keys are managed with `python -m harness keys create --scopes inference,read --label basalt`.

## Chat (inference)

| Method | Path | Notes |
|---|---|---|
| POST | `/v1/chat/completions` | OpenAI format. `stream` defaults to false. The non-stream response adds a `harness` object: status, task_id, mode, profile, verification_status, verification, job_id. |
| POST | `/api/chat` | Ollama format, NDJSON. `stream` defaults to true. |
| GET | `/v1/models`, `/api/tags` | Lists the models below. |
| GET | `/api/version`, `/api/ps`; POST `/api/show` | Ollama compatibility. |

### Model names

| Name | Behaviour |
|---|---|
| `basalt-harness` | Adaptive routing. |
| `basalt-harness:<mode>` | Forces a mode: `chat`, `standard`, `tools`, `verify_first`, `research`, `software`, `autonomous`, `multi_agent` or `workflow`. |
| `basalt-harness:<mode>@<profile>` or `basalt-harness@<profile>` | Also forces a profile: `speed`, `balanced`, `high` or `max`. |
| `basalt-harness-agent` | Legacy alias for `verify_first`. |
| `raw` | Passthrough to the backend, no harness. |

### Streaming

Progress lines arrive on the reasoning channel (`reasoning_content`, or `message.thinking` on the Ollama wire):

```
[route] mode=verify_first profile=high difficulty=0.62 (math: mechanically checkable answer exists)
[plan] verifiers frozen before solving: decision_tree (self-validated: 1 valid)
[tool] submit_solution {...}
[verify] candidate v1: Verification failed — 0 pass, 2 fail, 0 unverifiable
[repair] round 1: 2 failure(s) sent back to the model
[strategy] switching to reframe (signals: no_progress)
[approval needed] shell (shell). Approve at http://127.0.0.1:8765/approvals?token=…
```

On the chat route, the answer streams as it is generated. On the agentic routes it arrives **after** verification, followed by a footer that gives the verification status and lists failing checks.

## Observability (read)

| Method | Path | Returns |
|---|---|---|
| GET | `/status` | Version, config (secrets masked), backend capabilities, sandbox, running tasks, recent runs, schema version. |
| GET | `/v1/tasks?n=50` | Recent tasks: status, verification_status, mode. |
| GET | `/v1/tasks/{id}` | Task row, whether it is running, latest checkpoint. |
| GET | `/v1/tasks/{id}/timeline` | Chronological events, model runs (tokens, TTFT, prefill/decode tok/s, thinking chars) and tool calls (isolation level, status, exit code). |
| GET | `/v1/events?after=<id>&task=<id>` | **Server-Sent Events.** Replays from `after`, then streams live. Event types include route, contract, plan, tool_start/end, verify, repair, strategy, candidates, approval_needed, resumed, task_finished, job_*, dag_extended, summary, warning. Keepalive every 15 s. |
| GET | `/v1/hardware` | Detected hardware plus one telemetry sample. Unavailable sensors are reported as such, never guessed. |
| GET | `/v1/sandbox` | Selected provider, isolation properties, self-test observations. |
| GET | `/v1/jobs`, `/v1/jobs/{id}` | Jobs, and DAG nodes with status and origin. |

## Control (admin)

| Method | Path | Body / effect |
|---|---|---|
| POST | `/v1/jobs` | `{"request": "...", "kind": "task"\|"dag", "mode": ..., "profile": ..., "schedule": {"every_s": 3600} \| {"daily_at": "07:00"}, "run_at": epoch, "max_attempts": 3}` → `{"job": id}` |
| POST | `/v1/jobs/{id}/pause\|resume\|cancel\|restart` | |
| POST | `/v1/tasks/{id}/cancel` | Cancels a running task. It stays checkpointed. |
| POST | `/v1/tasks/{id}/resume` | Resumes from the last checkpoint, in the background. |
| GET | `/v1/audit?n=100` | Security-sensitive actions and denied requests. |
| GET | `/v1/memory`; POST `/v1/memory/{id}/approve\|reject\|delete` | |

## Approvals

| Method | Path | |
|---|---|---|
| GET | `/approvals?token=<printed token>` | HTML page that refreshes every 3 s. |
| POST | `/approvals/{id}/approve\|deny?token=…` | |

## Errors

| Code | Meaning |
|---|---|
| 401 | Missing or invalid key |
| 403 | Missing scope, browser origin, or non-loopback Host in local-trusted mode |
| 404 | Unknown route |
| 413 | Body too large |
| 415 | Non-JSON POST in local-trusted mode |
| 429 | Rate limit, or concurrent inference limit |
| 500 | Harness error, with a message |
| 502 | Backend error in `raw` mode |
