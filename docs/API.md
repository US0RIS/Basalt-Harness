# HTTP API — Basalt Harness 0.3.0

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

## Agents, evaluations and dashboard

| Method | Path | Scope / behavior |
|---|---|---|
| GET | `/v1/agents?root=<id>`, `/v1/agents/{id}`, `/v1/agents/{id}/messages` | read; tree, status, instructions, artifacts and thread |
| GET | `/v1/board?root=<id>` | read; shared task board |
| POST | `/v1/agents` | admin; objective required, optional instructions, parent_id, model_role, model, tools, budget, workspace, mode, task_mode, policy, criteria, profile |
| POST | `/v1/agents/{id}/pause\|resume\|cancel\|terminate\|message` | admin; message accepts content and kind |
| GET | `/v1/evaluations`, `/v1/evaluations/{id}` | read; evaluation job list/detail |
| POST | `/v1/evaluations`, `/v1/evaluations/{id}/cancel` | admin; launch/cancel |
| GET | `/dashboard` | UI shell; data still requires appropriate scopes |
| GET | `/v1/dashboard/overview\|inference\|sandbox\|checkpoints\|evals\|visual\|visual/image\|agents/conflicts` | read; dashboard data |
| GET | `/v1/dashboard/tasks/{id}`, `/v1/dashboard/evals/{id}`, `/v1/dashboard/agents/{id}/diff` | read; detailed execution, evidence and changes |
| POST | `/v1/dashboard/agents/{id}/integrate` | admin; workspace integration |
| GET | `/v1/dashboard/approvals`, `/v1/approvals` | approve |
| POST | `/v1/approvals/{id}/approve\|deny` | approve |
| GET | `/v1/workspace`, `/v1/workspace/file?path=<relative>` | read; confined workspace inspection |
| GET | `/v1/tasks/{id}/snapshot\|changes\|visual-compare` | read; events/artifacts, code changes, task-scoped image comparison |
| GET | `/v1/artifacts/{id}/text\|image`, `/v1/backend/telemetry` | read; artifact data and available engine metrics |

## Durability and verification evolution

| Method | Path | Scope / body |
|---|---|---|
| GET | `/v1/tasks/{id}/checkpoints\|progress\|manifest`, `/v1/jobs/{id}/progress` | read; recovery and evidence-backed progress |
| POST | `/v1/tasks/{id}/rollback` | admin; {"to_checkpoint": 3} |
| POST | `/v1/jobs/recover` | admin; recover orphan jobs |
| POST | `/v1/retention` | admin; {"dry_run": true} |
| POST | `/v1/jobs/{id}/retry-node` | admin; {"node": "<failed node id>"}; leaves successful branches intact |
| POST | `/v1/tasks/{id}/amend-plan` | admin; {"expected_plan_id":"...","reason":"...","add_checks":[...]} |

Plan amendments are additive, revision-checked and restricted to idle resumable standalone tasks. Invalid additions, stale revisions and unsafe objective changes are rejected; the original plan stays frozen. New checks must validate against the original positive and negative examples. Completion decisions are persisted in the task result and event stream. SSE clients can use Last-Event-ID to resume a disconnected stream; token deltas are batched and queues bounded.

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
