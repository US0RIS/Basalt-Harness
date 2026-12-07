# Harness-managed Basalt server (left running)

Launched with the harness's own managed-launch code: `python -m harness.basalt_backend up --config examples/basalt-local.json --authorize`
(detached supervisor -> `ManagedServer.start()` -> health monitor with auto-restart). Stop with `python -m harness.basalt_backend down --config examples/basalt-local.json`
(POST /v1/unload, then terminate the verified process tree; only PIDs whose start time matches the ownership record are signalled).

Command (from `basalt.exe --list-flags` + `serve --help`, validated before launch):

    C:\Basalt\engine\bin\basalt.exe serve --python C:\Basalt\.venv\Scripts\python.exe --model C:\Basalt\models\Qwen4-35B-A3B-NVFP4.basalt --host 127.0.0.1 --max-context 262144 --max-running 4 --port 8080 --vision dynamic

- OpenAI base: http://127.0.0.1:8080/v1, model id `Qwen4-35B-A3B`, /props reports n_ctx 262144, vision true, total_slots 4.
- PIDs: server root (basalt.exe CLI) 38288, supervisor (python) 17836; engine process in tree 41716 (tree 38288/26432/11292/12364/41716).
  Ownership record: `<worktree>\.harness\basalt-managed.json`; event log `basalt-events.jsonl`; server log `basalt-server.log`.
- Measured at rest (nvidia-smi / psutil): VRAM 15186 MiB of 16303 MiB used (whole GPU, includes ~1.3-1.5 GB of other apps);
  server process tree RSS 29.7 GiB; system RAM used 54.0 of 61.6 GiB.
- KV pool (/v1/status.context.elastic_kv_ceiling): 478,464 tokens across 4 slots.

## Context fit evidence (reports/v030-completion/basalt-context-fit.json)
`--max-context 262144` loaded and served real prompts: a 123,320-token needle prompt answered correctly (13.1 s, 9.8k tok/s prefill, VRAM 15.2 GB),
then a 229,316-token prompt answered correctly (25.4 s, 9.3k tok/s, peak KV held 352,650 tokens, VRAM unchanged 15,164 MiB; RAM used rose 49.9 -> 54.9 GB).
A prompt of 262,553 tokens was refused by the engine with its documented 400 (never truncated), now classified `context_overflow`.
Caveat: VRAM headroom is ~1.1 GB; the engine log warns the expert cache shrinks to keep the reserve. Host RAM is the tighter resource (a second candidate
launched right after another failed once with "RAM ran out loading"; the A/B runner now waits for RAM to recover and retries once).
