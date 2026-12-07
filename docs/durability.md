# Durable execution, recovery and observability (SPEC 9, 13, 14, 17D)

## Resume after a restart (application or OS)
* `python -m harness jobs worker` (and `serve`) run recovery on start: jobs whose worker process is gone (dead pid or expired
  lease) are requeued and continue **the same task** from its newest *verified* checkpoint. Tool calls that already completed are
  never re-executed (idempotency keys); an identical call re-issued by the model is answered from the recorded result.
* `python -m harness jobs recover [--force]` does the same on demand and lists interrupted tasks that have no job
  (`python -m harness resume <task>`).
* `python -m harness jobs register-startup` **prints** (never executes) a Windows `schtasks /Create ... /SC ONLOGON` command, or a
  systemd user unit elsewhere, that starts `jobs worker` at logon so work resumes after an OS restart.

## Checkpoints
Written in one SQLite transaction with a SHA-256 over the state; verified on read. A corrupt newest checkpoint falls back to the
previous one (`checkpoint_corrupt` event + audit row). Every checkpoint carries `state["durable"]`: objective, requirements, plan,
completed/pending work, failed approaches, verification results, artifacts, conversation state, tool history, resource usage,
dependencies, blockers (`GET /v1/tasks/<id>/checkpoints`).

## Survival behaviour
| Condition | Behaviour |
| --- | --- |
| model server down / timeout | job/task enters `waiting_backend`, polls health with exponential backoff, continues automatically (`durability.backend_wait`) |
| `oom` | bounded backoff and retry (`resource_retries`), then the error surfaces |
| user pause | parks at the next checkpoint (state persisted); `resume` continues in place, or from the checkpoint after a restart |
| deterministic tool failure | same call + same normalised error twice: not run a third time; repeated blocked retries stop the task with a reason |
| invalid model output | bounded re-ask (contract), malformed tool calls stop after 5 in a row |
| defective change | `python -m harness rollback <task> [--to N]` / `POST /v1/tasks/<id>/rollback` restores workspace files snapshotted before each side-effecting call |

## Progress (evidence, not tokens)
`GET /v1/tasks/<id>/progress`, `GET /v1/jobs/<id>/progress`: units are requirements (passed in the latest verification coverage),
milestones and task-graph nodes, each with its evidence. No new evidence for `durability.progress.stagnation_checkpoints`
checkpoints -> a strategy-change prompt; `stop_after_checkpoints` -> explicit stop with a reason (resumable).

## Streaming
`GET /v1/events[?task=..]` is SSE with `id:` = store event id, `Last-Event-ID` replay from the store, server-side batching of token
deltas (`streaming.flush_ms`), bounded per-client queues (`max_queue`), and a `slow_client` event carrying `resume_from` before the
slow client is disconnected. State events are never dropped.

## Observability
Per-call RAM/CPU/GPU attribution in `runs.settings.native_metrics.harness_resources` (each value `measured`/`estimated`/`unavailable`),
`GET /v1/tasks/<id>/manifest` reproducibility manifest, `data/logs/harness.jsonl` structured log, trace export includes manifest,
file pre-images and progress. Retention: `durability.retention = {max_age_days, content_max_age_days, max_total_mb, max_log_mb,
interval_s}`; apply with `python -m harness retention [--dry-run]` (also scheduled by the job runner). Resumable tasks are never deleted.

## Acceptance D
`python -m acceptance.crash_recovery` (scripted fake, CI) or `python -m acceptance.crash_recovery --live --config harness.json
--timeout 1800 --kill-wait 900` (real backend). Hard-kills a process mid-job, restarts, and verifies same task, same objective,
no re-executed tool calls, unchanged files. Exit 0 pass / 1 fail / 3 inconclusive.
