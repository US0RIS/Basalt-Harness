# Offline visual development

Install Docker Desktop and start its Linux-container engine. Build the trusted image before running (requires internet for setup):

```
docker build -f Dockerfile.browser -t basalt-browser:1.51.0 .
docker pull python:3.12-slim
```

Set `web.enable_browser=true`, `web.browser_provider="docker"`, `web.browser_image="basalt-browser:1.51.0"`. Set top-level `vision=true` only if the selected backend/model supports native image payloads. Alternatively configure `roles.vision` with `backend`, `base_url`, `model`, `vision:true`, `num_ctx`, and `reserve_output`. The solver receives a specialist description rather than directly seeing images if it lacks vision. This path is not live-tested.

For an offline static project, use `browser_render` with `project` relative to workspace, `entry` (default index.html), `screenshot:true`, `profile:true` and optionally actions/viewport/accessibility. Project must be a dedicated subdirectory; resources must be project-local. A network-disabled worker serves them via synthetic origin. Use `visual_crop` and `visual_compare` by recorded screenshot IDs for iteration. A fresh context is created by default. Use `session_action:"start", session:"NAME"` to retain an isolated context; later use `session_action:"continue", session:"NAME"` with actions, and `session_action:"close"` to release it. Do not change origin/project/server in a continuation. Sessions are task-scoped, bounded and closed on task completion. They do not survive runtime crashes. On Docker failure this path denies rather than running on the host. The optional `browser_provider=host` is explicitly weaker and should be used only with trusted content. Public URL rendering defaults to the same network-disabled container and bounded pinned HTTP broker; the explicitly configured host provider remains weak. Use `server_argv` and `server_port` only for a project-local application inside the isolated container. Multiple tabs and persistent task-scoped sessions are supported. Actual container and Chromium execution remains unvalidated here.

Example specialist configuration (replace model/endpoint with confirmed compatible values):

```json
{"roles":{"vision":{"backend":"openai","base_url":"http://127.0.0.1:8001/v1","model":"ACTUAL_VISION_MODEL","vision":true,"num_ctx":16384,"reserve_output":2048}}}
```

## The closed visual loop (create, launch, render, inspect, interact, diagnose, edit, re-render, verify)

| Stage | Component |
|---|---|
| launch | `harness/devserver.py` `DevServer`: free-port allocation, static loopback server confined to one directory, or the project's own command (argv, no shell; needs explicit `allow_command`) with `HOST`/`PORT`, readiness polling, bounded logs, process-tree teardown. In the container provider the worker's `server_argv` does this inside the networkless container. |
| render | Container provider (default): `browser_render` with `session_action` for a persistent per-task context. Host provider (only with `web.enable_browser=true` and `web.browser_provider="host"`): `visual_app` (`harness/visual_session.py`), origin-confined, persistent per task, multiple tabs, viewport sweeps (`viewports:["mobile","tablet","desktop"]`). |
| inspect | Screenshots are artifacts of kind `browser_screenshot`; the orchestrator attaches them as native image parts (`image_refs` -> base64 in the request body; verified for OpenAI-compatible and Ollama in `tests/test_visual_loop.py`). Without vision on the solver, `roles.vision` produces a labelled specialist description. |
| interact | click, dblclick, type, fill, press, key_down/key_up/hold_key, scroll, hover, drag (selector or coordinates), select, wait_for (selector/text/function/frames/ms), evaluate, navigate, reload, tabs, viewport. |
| diagnose | `harness/page_diag.js` (layout overflow, clipping, overlapping controls, tiny/low-contrast text, broken images, axe-style rules: lang, title, alt, labels, names, duplicate ids, heading order, landmarks, target size, zoom); console errors, uncaught exceptions, failed/4xx/5xx requests, blocked requests, dialogs, crashes; ARIA tree; `harness/webgl_probe.js` (draw calls, triangles, live/created GL objects, per-frame stats, context loss, `renderer.info` of Three.js when reachable, canvas inventory) and independent blank-canvas detection from composited pixels (`harness/imgcore.py`). |
| profile | `profile_ms` / `perf_ms`: FPS and frame-time p50/p95/p99, dropped frames, long tasks and blocking time, JS heap, load/FCP, resources, layout shift, Chromium CDP script/layout/task time. |
| regress | `baseline:{name,accept,tolerance,masks,region}` stores per-viewport goldens; pixel diff plus SSIM (Pillow if present, pure-python fallback), change bbox, diff image and an HTML report. A difference is reported, never auto-failed: compare against the intended change. |
| judge | `visual_judge` tool / `harness/visual_eval.judge`: separate role and fresh context; sees only the task objective (read from the task record) and the screenshots; rubric JSON, scored 0-5. Model judgement, never proof. |
| verify | `visual_render` provider (auto-added when `browser_render`/`visual_app` were used): fails without a real render, when files were written after the last render, or on gated runtime/network/render findings. a11y/layout findings are reported but gated only if the plan lists them in `gate`. |

Live check: `python -m acceptance.visual_live` (needs Ollama with a vision model such as `qwen3-vl:8b-instruct`) writes `reports/v030-completion/visual-live.json`. Basalt's own engine accepts images only when launched with `--vision`; set `vision:true` for that role.

Limits: page-reported counters (WebGL, perf) can be spoofed by hostile pages and are labelled page telemetry; pixel-based blank detection and screenshots are harness-measured. WebGL in the container depends on the image's SwiftShader support (not exercised here: Docker unavailable); the same worker code was exercised on host Chromium.

