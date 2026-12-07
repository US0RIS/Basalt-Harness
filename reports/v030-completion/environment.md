# Environment inventory (read-only), 2026-12-06

## OS / hardware
- OS: Windows 11 Pro, build 26300 (10.0.26300)
- CPU: AMD Ryzen 9 9950X3D, 16 cores / 32 logical
- RAM: 61.6 GB total, 39.6 GB free
- Disk C: 1.31 TB used, 638.3 GiB free
- Shell is NOT elevated (Administrator = False)

## GPU (nvidia-smi)
- Driver: 610.88 (KMD), CUDA UMD 13.3
- GPU 0: NVIDIA GeForce RTX 5080, WDDM, 1568 MiB / 16303 MiB used, 0% util, 32 W
- Running GPU processes are all graphics (C+G) apps: game renderer, Explorer, Edge WebView2, Opera, Spotify, Steam, Docker Desktop UI, etc. No compute (C) process holding VRAM.

## Python
- `python --version`: 3.14.5 (first on PATH, WindowsApps shim); `where python` also lists 3.12 and 3.14 installs under %LOCALAPPDATA%\Programs\Python and %LOCALAPPDATA%\Python\bin
- C:\Basalt\.venv\Scripts\python.exe: Python 3.12.10
- Base-env pip list: ~130 packages, includes playwright 1.60.0, selenium 4.44.0, faster-whisper, onnxruntime, opencv-python, pypdf, numpy 2.4.6, pydantic 2.13.5, fastapi, uvicorn. (`jarvis-for-mrb` is an editable install from C:\Users\emmet\Jarvis-for-MRB.)
- C:\Basalt\.venv pip list (minimal): anyio, click, filelock, fsspec, h11, hf-xet, httpcore2, httpx2, huggingface_hub, Jinja2, numpy 2.5.3, packaging, pillow, psutil, pypdf 7.0.1, PyYAML, regex, tqdm, truststore, typing_extensions, etc. No playwright, no selenium.

## Browsers
- Playwright is installed in the base env only (1.60.0), not in C:\Basalt\.venv.
- %LOCALAPPDATA%\ms-playwright exists with chromium-1223, chromium-1234, chromium-1248, their headless_shell variants, ffmpeg-1011/1013, winldd-1007.
- Installed: Google Chrome (C:\Program Files\Google\Chrome), Microsoft Edge (C:\Program Files (x86)\Microsoft\Edge). Opera is also present (per process list).

## Node
- node v24.19.0, npm 11.17.0

## Docker (Docker Desktop 4.87.0)
- Client 29.7.2 (windows/amd64); Server 29.7.2 (linux/amd64), context desktop-linux
- OSType: linux. Runtimes: io.containerd.runc.v2, nvidia, runc (default runc). Kernel is WSL2 6.18.
- Containers: 0 running/stopped (`docker ps -a` empty)
- Images (5): ganler/evalplus:v0.3.1, livecodebench-pro-judge:latest, python:3.12-alpine, python:3.12-slim, pytorch/pytorch:2.9.0-cuda12.8-cudnn9-runtime
- alpine:latest is NOT present locally, so the `docker run --rm --network none alpine:latest true` test was not run (per instructions).

## WSL
- Distros: Ubuntu (Running, WSL 2, default), docker-desktop (Running, WSL 2)
- Ubuntu: Linux VENGEANCE 6.18.33.2-microsoft-standard-WSL2 x86_64; nproc = 32; memory 30 GiB total, 28 GiB free; python3 at /usr/bin/python3

## Ollama
- Version: 0.40.21 (running as `ollama.exe serve`, PID 35796)
- Models (`/api/tags`): qwen3.5:0.8b, qwen3-vl:8b-instruct, moondream:latest, nomic-embed-text:latest, qwen3:8b, qwen3.8:27b (~17.7 GB, Q4_K_M)
- Loaded (`/api/ps`): none

## Listeners / processes
- Nothing listening on 127.0.0.1:8080 (Get-NetTCPConnection shows no LISTEN on port 8080)
- No process with "basalt" in its command line. Processes matching "serve": ollama.exe serve, opencode.exe serve (npm @opencode/cli), docker-agent.exe serve api (Docker Desktop). No basalt serve process running.

## Isolation features
- Windows Sandbox: WindowsSandbox.exe not present in System32, so the feature is likely not installed. Feature state could not be confirmed.
- Hyper-V / VirtualMachinePlatform / WSL optional-feature state: could not query (Get-WindowsOptionalFeature requires elevation). Indirect evidence: vmcompute.exe is present, Docker Desktop runs a WSL2 kernel, and WSL distros are running, so virtualization is active.
- Shell is not elevated, so feature state queries failed.

## Not done / limits
- No services were started or stopped, nothing was installed, and no files were modified apart from this report.
- The alpine `docker run` check was skipped because the image is not present locally.
