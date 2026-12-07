"""Model roles. Each role (solver, planner, reviewer, summarizer, classifier) can use its own backend,
model, sampling and thinking setting. Unconfigured roles share the solver's adapter but always get an
independent context."""
from __future__ import annotations

import copy
from dataclasses import fields

from .adapters import Adapter, make_adapter
from .config import Config, Sampling

ROLES = ("solver", "planner", "reviewer", "summarizer", "classifier", "vision", "code", "research", "utility", "verification")

ROLE_DEFAULTS = {
    "planner": {"think": True, "sampling": {"temperature": 0.3, "top_p": 0.9}},
    "reviewer": {"think": True, "sampling": {"temperature": 0.3, "top_p": 0.9}},
    "summarizer": {"think": False, "sampling": {"temperature": 0.2, "top_p": 0.9, "max_output_tokens": 2048}},
    "vision": {"think": False, "sampling": {"temperature": 0.1, "max_output_tokens": 2048}},
    "classifier": {"think": False, "sampling": {"temperature": 0.0, "top_p": 1.0, "max_output_tokens": 512}},
}


class Role:
    def __init__(self, name: str, adapter: Adapter, sampling: Sampling, think: bool, model: str | None):
        self.name, self.adapter, self.sampling, self.think, self.model = name, adapter, sampling, think, model

    @property
    def independent_model(self) -> bool:
        return self.model is not None


def build_roles(cfg: Config, solver_adapter: Adapter) -> dict[str, Role]:
    roles = {"solver": Role("solver", solver_adapter, cfg.sampling, cfg.think, None)}
    for name in ROLES[1:]:
        rc = dict(ROLE_DEFAULTS.get(name, {}))
        user = (cfg.roles or {}).get(name) or {}
        if name in ("vision","code","research","utility","verification") and not user:
            continue
        rc.update({k: v for k, v in user.items() if k != "sampling"})
        samp = copy.deepcopy(cfg.sampling)
        for k, v in {**ROLE_DEFAULTS.get(name, {}).get("sampling", {}), **user.get("sampling", {})}.items():
            if k in {f.name for f in fields(Sampling)}:
                setattr(samp, k, v)
        adapter, model = solver_adapter, None
        if user.get("backend") or user.get("base_url") or any(k in user for k in ("num_ctx","reserve_output","vision","native_tools")) or name == "vision":
            rcfg = copy.deepcopy(cfg)
            rcfg.backend = user.get("backend", cfg.backend)
            rcfg.base_url = user.get("base_url", cfg.base_url)
            rcfg.api_key = user.get("api_key", cfg.api_key)
            rcfg.model = user.get("model", cfg.model)
            if name in ("vision","code","research","utility","verification"):
                rcfg.vision = bool(user.get("vision",False))
            rcfg.num_ctx = int(user.get("num_ctx", cfg.num_ctx))
            rcfg.reserve_output = int(user.get("reserve_output", min(cfg.reserve_output, rcfg.num_ctx // 4)))
            rcfg.native_tools=user.get("native_tools",cfg.native_tools)
            rcfg.basalt={**cfg.basalt,"auto_start":False,**user.get("basalt",{})}
            rcfg.validate()
            adapter = make_adapter(rcfg)
            model = rcfg.model
        elif user.get("model"):
            model = user["model"]
        if name == "reviewer" and cfg.reviewer_model and not model:
            model = cfg.reviewer_model
        roles[name] = Role(name, adapter, samp, bool(rc.get("think", cfg.think)), model)
    return roles
