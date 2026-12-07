# Installation

## Windows 11 (primary target: RTX 5080, 16 GB VRAM, 64 GB RAM)

1. **Python 3.10+** from python.org. Tick "Add to PATH".
2. **Backend.** Install Ollama and pull your Qwen4 build, e.g. `ollama pull qwen4:35b-a3b`. Use the exact tag you have.
   - A 512K context only works if the server allows it. Set `OLLAMA_CONTEXT_LENGTH`, or rely on the harness, which sends `num_ctx` on every request.
   - Consider `OLLAMA_KV_CACHE_TYPE=q8_0` and `OLLAMA_FLASH_ATTENTION=1` to roughly halve KV-cache memory.
3. **Unzip** the harness anywhere, e.g. `C:\basalt-harness`.
4. **Run `install.bat`.** It installs the optional extras (psutil, sympy, pypdf, docx, xlsx, YAML, Playwright + Chromium), creates `harness.json`, and runs the sandbox self-test.
5. **Edit `harness.json`:**
   - `model`: your exact tag.
   - `num_ctx`: start at 131072. Run `python -m harness bench-context` before raising it. On 16 GB VRAM, a 512K KV cache spills into RAM and prefill becomes slow. On engines with a shared KV pool (Basalt), large `num_ctx` reserves per-conversation capacity — see the native Basalt section below if the engine reports KV-pool exhaustion.
   - Sandbox: install **Docker Desktop** (WSL2 backend) and run `docker pull python:3.12-slim` to get a strong sandbox on Windows. Without Docker, code execution asks for approval every time, because only the best-effort guard is available.
6. **Run `probe.bat`.** It checks the backend, capabilities, sandbox self-test, hardware, KV-cache estimate and speed.
7. **Run `serve.bat`.** The first run prints an API key **once**; copy it.
8. **Point Basalt at the harness:**
   - **OpenAI-style provider:** base URL `http://127.0.0.1:8765/v1`, API key = the printed key, model `basalt-harness` (or `basalt-harness:research`, `…@max`, and so on).
   - **Ollama-style provider that cannot send keys:** set `"auth": {"mode": "local-trusted"}` in `harness.json`, then use `http://127.0.0.1:8765`. Admin and approval endpoints still require a key.

Other Windows notes:
- **Ctrl+C:** in `serve.bat`, Ctrl+C cancels running tasks (they are checkpointed) and shuts down cleanly. In `chat.bat`, Ctrl+C cancels only the current turn.
- **Resuming:** after a crash, run `python -m harness tasks` and look for `[resumable]`, then `python -m harness resume <id>`.

**Windows code paths — completion-pass status (executed on the operator machine, Windows + Python 3.14):**
- the Job Object limits: executed (memory-limit containment test passes);
- `taskkill /T` process-tree kill: implemented; exercised indirectly by sandbox timeouts;
- shell commands: executed live (approval-gated under guarded isolation);
- the full test suite: 149 tests, 0 failures, 10 environment-limited skips (see TEST_RESULTS.md);
- the `.bat` launchers and Docker volume paths with drive letters: still not executed here (no Docker daemon; launchers are thin wrappers).

Report problems with `python -m harness sandbox` output attached.

## Native Basalt engine backend

With `backend: "basalt"` the harness talks to the Basalt engine's OpenAI-compatible server:

1. `base_url` must include the `/v1` prefix, e.g. `http://127.0.0.1:8080/v1`. The engine also answers diagnostics on root paths (`/health`, `/metrics`, `/slots`, `/props`, `/v1/status`).
2. `model` must be the exact advertised ID (check with `probe` or `GET /v1/models`); no aliases are assumed.
3. Set `basalt.engine_dir`/`basalt.models_dir` to the installation. `basalt-inspect` then records the installed version/help and discovers the server flags; `basalt serve` needs a Python interpreter that can import `jinja2` — discovery tries `basalt.python`, `engine/.venv`, a sibling `.venv` of the engine directory, then PATH, verifying each by importing jinja2. Set `basalt.python` to override.
4. Externally managed servers are never terminated by the harness. For a managed server set `basalt.auto_start` plus `basalt.model_path` (or `config_path`); launch arguments are built only from flags the installed help advertises.
5. `num_ctx` is declared per request. On engines with a shared KV pool, many parked conversations at large `num_ctx` can exhaust pool capacity; the engine then answers with an explicit continuation error and the task's checkpoint allows `resume`. If you see that, lower `num_ctx` (observed live: 131072 exhausted the pool beside parked conversations; 65536 ran clean).

## Linux

Run `./harness.sh probe`. On Linux 5.13+ with unprivileged user namespaces, the Landlock provider is selected and self-tested automatically, with no Docker needed. Check it with `./harness.sh sandbox`.

On distributions that restrict unprivileged user namespaces (some Ubuntu AppArmor profiles), either enable them or install Docker.

## macOS

- **Sandbox:** there is no Landlock on macOS. Use Docker Desktop for a strong sandbox, or accept `restricted` (guard plus rlimits, approval required for code execution).
- **Backend:** Ollama with Metal, or an MLX server exposing an OpenAI-compatible API with `backend: "openai"`.

## Other backends

Set `"backend": "openai"` and `"base_url"`:

| Server | Example `base_url` |
|---|---|
| llama.cpp | `http://127.0.0.1:8080/v1` (gives exact token counts) |
| vLLM | `http://127.0.0.1:8000/v1` |
| SGLang | `http://127.0.0.1:30000/v1` |
| LM Studio | `http://127.0.0.1:1234/v1` |
| TabbyAPI (ExLlama) | `http://127.0.0.1:5000/v1` |

The flavor is detected automatically and shown by `probe`.

## Verifying the installation

```
python -m unittest discover -s tests -v
```

The suite runs against built-in fake backends, so no model is needed. Tests that need Docker or Windows are skipped and say why.

## Single-command setup, diagnostics and reproducible installs (v0.3.0)

- **Setup:** `install.bat` (Windows) or `./install.sh` (Linux/macOS) creates `.venv`, installs the package (`pip install -e .`, entry point `basalt-harness`), installs the pinned optional dependencies from `requirements.lock` (`--minimal` skips them, `--no-browser` skips Chromium), creates `harness.json` from `harness.example.json`, validates it and runs diagnostics. Python 3.11 or newer is required; the core uses only the standard library.
- **Diagnostics:** `python -m harness doctor [--offline] [--self-test] [--json]` reports python, optional dependencies, the sandbox capability table, backend reachability and model discovery, Basalt install discovery, browser/playwright, docker and WSL. Each check is `pass`, `warn` or `fail` with a remedy; only `fail` gives a non-zero exit. `--offline` never contacts the backend/docker/WSL; `--self-test` runs the isolation self-tests (otherwise sandbox guarantees are shown as unverified).
- **Config schema versions:** `harness.json` carries `"schema_version"` (current: 2). A file without it is a v0.2.0 config: it still loads (migrated in memory) and `python -m harness config migrate --write` rewrites it, keeping a `.bak` copy. Unknown top-level keys are moved to `_legacy_unknown_keys` rather than dropped. `python -m harness config check` validates a file.
- **Migrating from v0.2.0:** run `python -m harness config migrate` (dry run prints the notes), then `config migrate --write`, then `python -m harness doctor`. The new sections (`basalt`, `durability`, `agents`) take their defaults; set `backend` to `basalt` only when pointing at the native Basalt engine.
- **Reproducible installation:** `requirements.lock` pins the exact versions exercised on the audited machine (CPython 3.14, Windows). CI installs from it on Windows/macOS/Linux x Python 3.11/3.12/3.13. For hash-verified installs, generate per-platform hashes on the target machine and install with `--require-hashes`:

  ```
  python -m pip install pip-tools
  pip-compile --generate-hashes --allow-unsafe --output-file requirements.hashes.txt requirements-optional.txt
  python -m pip install --require-hashes -r requirements.hashes.txt
  ```

- **Release tooling (maintainers):** `python -m harness.release coverage-init | coverage-check | run-suite | validate [--strict] | package | smoke dist/basalt-harness-0.3.0.zip`. `validate` evaluates the data-driven gate table `harness/release/gates.json` against raw evidence and exits non-zero while any mandatory gate fails.
