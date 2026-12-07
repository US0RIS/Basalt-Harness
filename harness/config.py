"""Configuration: JSON file + environment overrides. No hidden defaults elsewhere."""
from __future__ import annotations

import dataclasses
import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


@dataclass
class Sampling:
    # Qwen-family recommended starting points for thinking mode. Qwen4's official
    # recommendations may differ; override in harness.json once published/measured.
    temperature: float = 0.6
    top_p: float = 0.95
    top_k: int = 20
    min_p: float = 0.0
    repeat_penalty: float = 1.0
    seed: int | None = None
    max_output_tokens: int = 16384


@dataclass
class Budgets:
    max_iterations: int = 14          # model generations per task
    max_tool_calls: int = 30
    max_repairs: int = 2              # verification-driven repair rounds
    max_generated_tokens: int = 120_000
    wall_clock_s: float = 1800.0
    tool_timeout_s: float = 120.0
    tool_output_chars: int = 20_000   # larger outputs become artifacts


@dataclass
class Config:
    schema_version: int = 2                       # config_migrate.py; v0.2.0 files lack it and are migrated on load
    backend: str = "ollama"                       # "ollama" | "openai"
    base_url: str = "http://127.0.0.1:11434"      # openai: e.g. http://127.0.0.1:8080/v1
    api_key: str = ""
    model: str = "qwen4:35b-a3b"
    num_ctx: int = 524_288                        # configured window (not proof of reliable use)
    reserve_output: int = 16_384                  # tokens held back for generation
    think: bool = True
    vision: bool = False                         # explicit operator confirmation of model/backend image support
    image_token_reserve: int = 4096               # conservative estimate per image; model-specific
    native_tools: str = "auto"                    # auto | on | off (off = text <tool_call> protocol)
    request_timeout_s: float = 900.0
    workspace: str = "./workspace"
    data_dir: str = "./.harness"
    # Policy per action class: allow | ask | deny
    policy: dict = field(default_factory=lambda: {
        "read": "allow",
        "write": "allow",            # creating new files inside the workspace
        "overwrite": "ask",          # replacing/appending/patching existing files
        "exec": "allow",             # code execution when a self-tested STRONG sandbox is active
        "exec_unsandboxed": "ask",   # code execution when only guarded/limited/no isolation exists
        "shell": "ask",
        "network": "allow",          # read-only web fetch/search through the SSRF-guarded client
        "external": "ask",           # MCP/OpenAPI/plugin/CLI tools and anything with outside side effects
        "test_modify": "ask",        # edits that reduce tests/asserts
    })
    taint_escalation: bool = True                 # after reading untrusted content, allow->ask for side effects
    reviewer: bool = True
    reviewer_model: str = ""                      # empty = same model (shares blind spots; see README)
    reviewer_think: bool = True
    show_verification_footer: bool = True
    history_required_turns: int = 2               # most recent user/assistant pairs that may never be dropped
    server_host: str = "127.0.0.1"
    server_port: int = 8765
    approval_timeout_s: float = 300.0
    profile: str = "auto"                         # auto | speed | balanced | high | max
    router_model_classifier: bool = True          # cheap model call only when heuristics are inconclusive
    developer_mode: bool = False                  # verbose diagnostics in progress streams
    roles: dict = field(default_factory=dict)     # per-role backend/model/sampling overrides (see README)
    sandbox: dict = field(default_factory=lambda: {
        "provider": "auto",                       # auto | docker | landlock | appcontainer | wsl | restricted | native
        "docker_image": "python:3.12-slim", "docker_cpus": 2,
        "memory_mb": 4096, "max_processes": 64, "verifier_timeout_s": 60,
        "self_test": True,
    })
    auth: dict = field(default_factory=lambda: {
        "mode": "required",                       # required | local-trusted
        "rate_per_min": 120, "burst": 30, "max_body_bytes": 8_000_000, "max_concurrent_inference": 2,
        "allow_remote": False,                    # binding a non-loopback address also requires this
    })
    web: dict = field(default_factory=lambda: {
        "search_provider": "none",                # none | searxng | brave
        "searxng_url": "http://127.0.0.1:8888", "brave_api_key": "",
        "allow_hosts": [],                        # exempt from the private-address block (e.g. a local wiki)
        "max_bytes": 5_000_000, "timeout_s": 20,
        "enable_browser": False, "browser_provider": "docker", "browser_image":"basalt-browser:1.51.0",
    })
    basalt: dict = field(default_factory=lambda: {"engine_dir": r"C:\Basalt\engine", "models_dir": r"C:\Basalt\models",
                                                    "auto_start": False, "launch_argv": [], "startup_timeout_s": 300, "native_diagnostics": True, "session_affinity": True,
                                                    "engine_options": {}, "health_interval_s": 5, "max_restarts": 3, "restart_backoff_s": [2, 5, 15]})
    embeddings: dict = field(default_factory=lambda: {
        "provider": "hashing",                    # hashing (local, no model) | ollama | openai | none
        "model": "nomic-embed-text", "base_url": "", "dims": 512,
    })
    interop: dict = field(default_factory=lambda: {
        "mcp_servers": {},                        # name -> {"command": [...], "env": {}, "trust": "ask"|"allow"}
        "openapi": [],                            # [{"name","spec_path","base_url","trust"}]
        "cli_tools": [],                          # [{"name","description","argv":[..."{arg}"],"parameters":{schema}}]
        "plugins_dir": "", "enable_plugins": False,
        "max_tools_per_request": 16,
    })
    acceptance_manifest: str = ""  # optional trusted JSON outside workspace; exact request hash -> checks
    scheduling: dict = field(default_factory=lambda: {"queue_timeout_s":900,"min_free_ram_mb":0})
    jobs: dict = field(default_factory=lambda: {"workers": 1, "lease_s": 300, "poll_s": 1.0})
    # Durable execution / streaming / observability knobs (SPEC 9, 13, 14); every key optional, defaults in harness/durable.py
    # {"backend_wait": {...}, "snapshots": {...}, "progress": {...}, "failures": {...},
    #  "streaming": {"flush_ms": 50, "max_queue": 2000, "heartbeat_s": 15, "write_timeout_s": 10},
    #  "retention": {"max_age_days": 0, "max_total_mb": 0, "max_log_mb": 64, "interval_s": 3600}}
    durability: dict = field(default_factory=dict)
    agents: dict = field(default_factory=lambda: {
        "enabled": True, "max_depth": 3, "max_children": 6, "max_total": 24, "max_running": 4,
        "default_budget": {"tokens": 60000, "wall_s": 1800, "tool_calls": 40, "inferences": 30},
        "autonomous_delegation": True, "verify_results": True, "workspace": "isolated",
        "delegation_min_difficulty": 0.3, "auto_recover": False,
    })
    workflows_dir: str = "./workflows"
    sampling: Sampling = field(default_factory=Sampling)
    budgets: Budgets = field(default_factory=Budgets)

    # ---------------------------------------------------------------- loading
    @classmethod
    def load(cls, path: str | os.PathLike | None = None) -> "Config":
        cfg = cls()
        p = Path(path) if path else Path(os.environ.get("HARNESS_CONFIG", "harness.json"))
        if p.exists():
            data = json.loads(p.read_text(encoding="utf-8"))
            from .config_migrate import migrate_config
            data, notes = migrate_config(data)
            cfg = _merge(cfg, data)
            cfg.migration_notes = notes
        env = {
            "HARNESS_BACKEND": "backend", "HARNESS_BASE_URL": "base_url", "HARNESS_MODEL": "model",
            "HARNESS_API_KEY": "api_key", "HARNESS_WORKSPACE": "workspace", "HARNESS_DATA_DIR": "data_dir",
        }
        for k, attr in env.items():
            if os.environ.get(k):
                setattr(cfg, attr, os.environ[k])
        if os.environ.get("HARNESS_NUM_CTX"):
            cfg.num_ctx = int(os.environ["HARNESS_NUM_CTX"])
        cfg.validate()
        return cfg

    def validate(self) -> None:
        if self.backend not in ("ollama", "openai", "basalt"):
            raise ValueError(f"backend must be 'ollama', 'openai' or 'basalt', got {self.backend!r}")
        if self.image_token_reserve <= 0:
            raise ValueError("image_token_reserve must be positive")
        if self.reserve_output >= self.num_ctx:
            raise ValueError("reserve_output must be smaller than num_ctx")
        for k, v in self.policy.items():
            if v not in ("allow", "ask", "deny"):
                raise ValueError(f"policy[{k}] must be allow|ask|deny")
        if self.native_tools not in ("auto", "on", "off"):
            raise ValueError("native_tools must be auto|on|off")
        if self.profile not in ("auto", "speed", "balanced", "high", "max"):
            raise ValueError("profile must be auto|speed|balanced|high|max")
        if self.sandbox.get("provider") not in ("auto", "docker", "landlock", "appcontainer", "wsl", "restricted", "native", "windows_sandbox", "hyperv"):
            raise ValueError("sandbox.provider must be auto|docker|landlock|appcontainer|wsl|restricted|native|windows_sandbox|hyperv")
        a = self.agents
        for k in ("max_depth", "max_children", "max_total", "max_running"):
            if int(a.get(k, 1)) < 0:
                raise ValueError(f"agents.{k} must be >= 0")
        if a.get("workspace", "isolated") not in ("isolated", "shared"):
            raise ValueError("agents.workspace must be isolated|shared")
        if self.auth.get("mode") not in ("required", "local-trusted"):
            raise ValueError("auth.mode must be required|local-trusted")

    def to_dict(self) -> dict:
        d = dataclasses.asdict(self)
        if d.get("api_key"):
            d["api_key"] = "***"
        if d.get("web", {}).get("brave_api_key"):
            d["web"]["brave_api_key"] = "***"
        for r in (d.get("roles") or {}).values():
            if isinstance(r, dict) and r.get("api_key"):
                r["api_key"] = "***"
        # Environment maps and arbitrary configured command arguments may contain secrets.
        for server in (d.get("interop",{}).get("mcp_servers",{}) or {}).values():
            if isinstance(server,dict) and server.get("env"): server["env"] = {k:"***" for k in server["env"]}
        return d

    def secrets(self) -> list[str]:
        out = [self.api_key, self.web.get("brave_api_key", "")]
        out += [r.get("api_key", "") for r in (self.roles or {}).values() if isinstance(r, dict)]
        for server in (self.interop.get("mcp_servers",{}) or {}).values():
            if isinstance(server,dict): out.extend(str(v) for v in (server.get("env") or {}).values() if v)
        return [s for s in out if s]

    @property
    def workspace_path(self) -> Path:
        p = Path(self.workspace).expanduser().resolve()
        p.mkdir(parents=True, exist_ok=True)
        return p

    @property
    def data_path(self) -> Path:
        p = Path(self.data_dir).expanduser().resolve()
        p.mkdir(parents=True, exist_ok=True)
        return p


def _merge(cfg: Any, data: dict) -> Any:
    for k, v in data.items():
        if k.startswith("_"):
            continue  # comments
        if isinstance(cfg, dict):
            cfg[k] = v
            continue
        if not hasattr(cfg, k):
            raise ValueError(f"unknown config key: {k}")
        cur = getattr(cfg, k)
        if dataclasses.is_dataclass(cur) and isinstance(v, dict):
            _merge(cur, v)
        elif isinstance(cur, dict) and isinstance(v, dict):
            cur.update({kk: vv for kk, vv in v.items() if not str(kk).startswith("_")})
        else:
            setattr(cfg, k, v)
    return cfg
