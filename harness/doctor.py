"""Automated environment diagnostics: ``python -m harness doctor [--offline] [--self-test] [--json]``.

Every check yields {id, status: pass|warn|fail, detail, remedy}. Exit code is 1 only when a check *fails*
(something required is broken); warnings (optional capability missing) never fail the command.
"""
from __future__ import annotations

import importlib
import importlib.util
import json
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from pathlib import Path

from . import __version__

OPTIONAL_DEPS = [  # (import name, pip name, capability)
    ("psutil", "psutil", "CPU/RAM telemetry"),
    ("sympy", "sympy", "symbolic-math verifier"),
    ("pypdf", "pypdf", "PDF ingestion"),
    ("docx", "python-docx", ".docx ingestion/creation"),
    ("openpyxl", "openpyxl", ".xlsx creation"),
    ("yaml", "pyyaml", "YAML OpenAPI specs"),
    ("playwright", "playwright", "browser_render / visual loop"),
    ("z3", "z3-solver", "bounded SMT verification"),
    ("PIL", "Pillow", "visual regression, crop/resize"),
]


def _c(id_, status, detail, remedy=""):
    return {"id": id_, "status": status, "detail": detail, "remedy": remedy if status != "pass" else ""}


def check_python():
    v = sys.version_info
    if v < (3, 11):
        return _c("python", "fail", f"Python {platform.python_version()} (< 3.11)", "Install Python 3.11 or newer from python.org.")
    return _c("python", "pass", f"Python {platform.python_version()} on {platform.system()} {platform.machine()}; harness {__version__}")


def check_optional_deps():
    out = []
    for mod, pip, cap in OPTIONAL_DEPS:
        try:
            present = importlib.util.find_spec(mod) is not None
        except (ImportError, ValueError):
            present = False
        out.append(_c(f"dep:{mod}", "pass" if present else "warn",
                      f"{pip} {'installed' if present else 'missing'} ({cap})",
                      f"pip install {pip}   (or: pip install -r requirements.lock)"))
    return out


def check_config(config_path):
    p = Path(config_path or os.environ.get("HARNESS_CONFIG", "harness.json"))
    if not p.exists():
        return None, _c("config", "warn", f"{p} not found; built-in defaults in use",
                        "Copy harness.example.json to harness.json and edit model/backend (install.bat / install.sh do this).")
    from .config import Config
    from .config_migrate import CONFIG_SCHEMA_VERSION, detect_version
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
        ver = detect_version(raw)
        cfg = Config.load(p)
    except Exception as e:  # noqa: BLE001 - diagnostics must not raise
        return None, _c("config", "fail", f"{p}: {e}", "Fix the reported key or restore harness.example.json.")
    if ver < CONFIG_SCHEMA_VERSION:
        return cfg, _c("config", "warn", f"{p} is schema {ver} (v0.2.0 layout); loaded via in-memory migration",
                       f"python -m harness config migrate --file {p} --write")
    return cfg, _c("config", "pass", f"{p} valid, schema {ver}, backend {cfg.backend}, model {cfg.model}")


def check_sandbox(cfg, self_test):
    from .sandbox import detect_capabilities
    data = Path(cfg.data_path if cfg else tempfile.mkdtemp(prefix="doctor-"))
    try:
        caps = detect_capabilities(data, (cfg.sandbox if cfg else {}), run_self_test=self_test)
    except Exception as e:  # noqa: BLE001
        return [_c("sandbox", "fail", f"capability detection raised: {e}", "Run python -m harness sandbox and report the output.")]
    out, strong = [], []
    for name, c in caps.items():
        g = c.get("guarantees", {})
        row = ", ".join(f"{k}={v.get('status')}" for k, v in g.items())
        if c.get("available") and c.get("security_isolation"):
            strong.append(name)
        out.append(_c(f"sandbox:{name}", "pass" if c.get("available") else "warn",
                      f"{'available' if c.get('available') else 'unavailable'} level={c.get('level')} [{row}]"
                      + ("" if self_test else " (unverified; use --self-test)"),
                      "Optional. Docker Desktop / Landlock (Linux 5.13+) give strong isolation; see docs/INSTALL.md."))
    out.append(_c("sandbox:strong", "pass" if strong else "warn",
                  "verified strong isolation: " + (", ".join(strong) if strong else "none" + ("" if self_test else " (self-test not run)")),
                  "Without strong isolation, code execution asks for approval each time. Install Docker or run with --self-test."))
    return out


def _http_json(url, headers=None, timeout=3.0):
    req = urllib.request.Request(url, headers=headers or {})
    with urllib.request.urlopen(req, timeout=timeout) as r:  # noqa: S310 - operator-configured local URL
        return json.loads(r.read().decode("utf-8", "replace"))


def check_backend(cfg, offline):
    if cfg is None:
        from .config import Config
        cfg = Config()
    if offline:
        return [_c("backend", "warn", f"skipped (--offline); configured {cfg.backend} at {cfg.base_url}", "Re-run without --offline.")]
    base = cfg.base_url.rstrip("/")
    hdr = {"Authorization": f"Bearer {cfg.api_key}"} if cfg.api_key else {}
    url = base + ("/api/tags" if cfg.backend == "ollama" else ("/models" if base.endswith("/v1") else "/v1/models"))
    try:
        data = _http_json(url, hdr)
    except (urllib.error.URLError, OSError, ValueError) as e:
        return [_c("backend", "warn", f"{cfg.backend} not reachable at {base}: {getattr(e, 'reason', e)}",
                   "Start the backend (Ollama: `ollama serve`; Basalt: start the engine server) or fix base_url in harness.json."),
                _c("model", "warn", "model discovery skipped: backend unreachable", "")]
    ids = ([m.get("name") or m.get("model") for m in data.get("models", [])] if cfg.backend == "ollama"
           else [m.get("id") for m in data.get("data", [])])
    ids = [i for i in ids if i]
    out = [_c("backend", "pass", f"{cfg.backend} reachable at {base}; {len(ids)} model(s) advertised")]
    if cfg.model in ids:
        out.append(_c("model", "pass", f"configured model {cfg.model!r} is advertised"))
    else:
        out.append(_c("model", "warn", f"configured model {cfg.model!r} not advertised; available: {', '.join(ids[:8]) or 'none'}",
                      "Set `model` in harness.json to an exact advertised id."))
    return out


def check_basalt(cfg):
    engine = Path((cfg.basalt.get("engine_dir") if cfg else None) or r"C:\Basalt\engine")
    models = Path((cfg.basalt.get("models_dir") if cfg else None) or r"C:\Basalt\models")
    if engine.is_dir():
        n = len(list(models.glob("*.basalt"))) if models.is_dir() else 0
        return _c("basalt_install", "pass", f"engine dir {engine}; {n} .basalt model package(s) in {models}")
    return _c("basalt_install", "warn", f"no Basalt engine at {engine}",
              "Only needed for backend=basalt with auto_start. Set basalt.engine_dir / basalt.models_dir, or use Ollama/openai.")


def check_browser():
    if importlib.util.find_spec("playwright") is None:
        return _c("browser", "warn", "playwright not installed", "pip install playwright && python -m playwright install chromium")
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            exe = pw.chromium.executable_path
        if exe and Path(exe).exists():
            return _c("browser", "pass", f"playwright + chromium at {exe}")
        return _c("browser", "warn", "playwright installed but chromium missing", "python -m playwright install chromium")
    except Exception as e:  # noqa: BLE001
        return _c("browser", "warn", f"playwright present but not usable: {e}", "python -m playwright install chromium")


def _run(argv, timeout=8):
    try:
        r = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
        return r.returncode, (r.stdout or "") + (r.stderr or "")
    except (OSError, subprocess.TimeoutExpired) as e:
        return None, str(e)


def check_docker_wsl(offline):
    out = []
    exe = shutil.which("docker")
    if not exe:
        out.append(_c("docker", "warn", "docker CLI not found", "Install Docker Desktop for strong sandboxing and the offline browser worker."))
    elif offline:
        out.append(_c("docker", "warn", f"docker CLI at {exe}; daemon not probed (--offline)", ""))
    else:
        rc, text = _run([exe, "info", "--format", "{{.ServerVersion}}"])
        out.append(_c("docker", "pass" if rc == 0 else "warn", f"docker daemon {'v' + text.strip() if rc == 0 else 'not responding'}",
                      "Start Docker Desktop / the docker daemon."))
    if platform.system() == "Windows":
        w = shutil.which("wsl")
        if not w:
            out.append(_c("wsl", "warn", "wsl.exe not found", "Optional: `wsl --install` for the WSL isolation provider."))
        elif offline:
            out.append(_c("wsl", "warn", "wsl.exe present; distros not probed (--offline)", ""))
        else:
            rc, text = _run([w, "-l", "-q"])
            names = [t.strip("\x00 \r") for t in text.splitlines() if t.strip("\x00 \r")]
            out.append(_c("wsl", "pass" if rc == 0 and names else "warn", f"WSL distros: {', '.join(names) or 'none'}", "Install a distro: wsl --install -d Ubuntu"))
    return out


def check_data_dir(cfg):
    d = Path(cfg.data_dir if cfg else "./.harness").expanduser()
    try:
        d.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=d):
            pass
        return _c("data_dir", "pass", f"{d.resolve()} writable")
    except OSError as e:
        return _c("data_dir", "fail", f"{d}: {e}", "Set data_dir to a writable location.")


def run_checks(config_path=None, offline=False, self_test=False):
    results = [check_python()]
    cfg, cres = check_config(config_path)
    results += [cres, check_data_dir(cfg)]
    results += check_optional_deps()
    results += check_sandbox(cfg, self_test)
    results += check_backend(cfg, offline)
    results.append(check_basalt(cfg))
    results.append(check_browser())
    results += check_docker_wsl(offline)
    return results


def cmd_doctor(args) -> int:
    results = run_checks(getattr(args, "config", None), args.offline, args.self_test)
    summary = {s: sum(1 for r in results if r["status"] == s) for s in ("pass", "warn", "fail")}
    if args.json:
        print(json.dumps({"harness_version": __version__, "summary": summary, "checks": results}, indent=2))
    else:
        mark = {"pass": "PASS", "warn": "WARN", "fail": "FAIL"}
        for r in results:
            print(f"[{mark[r['status']]}] {r['id']}: {r['detail']}")
            if r["remedy"]:
                print(f"       fix: {r['remedy']}")
        print(f"\n{summary['pass']} pass, {summary['warn']} warn, {summary['fail']} fail")
    return 1 if summary["fail"] else 0
