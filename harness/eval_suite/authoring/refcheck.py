"""Build-time (trusted, host-side) evaluation of reference repository solutions. Used only by the authoring tool to
compute and cross-check expected values; never used to grade model output."""
from __future__ import annotations

import sys
import types


def _load(files: dict, prelude: str):
    saved = {}
    ns: dict = {}
    mods = {}
    for name, src in files.items():
        if name.endswith(".py"):
            m = types.ModuleType(name[:-3])
            saved[name[:-3]] = sys.modules.get(name[:-3])
            sys.modules[name[:-3]] = m
            exec(compile(src, name, "exec"), m.__dict__)
            mods[name[:-3]] = m
    ns.update(mods)
    ns.update(__builtins__ if isinstance(__builtins__, dict) else {})
    exec(prelude, ns)
    return ns, saved


def host_eval(files: dict, prelude: str, call: str):
    ns, saved = _load(files, prelude)
    try:
        return eval(call, ns)[0]
    finally:
        for k, v in saved.items():
            if v is None:
                sys.modules.pop(k, None)
            else:
                sys.modules[k] = v
