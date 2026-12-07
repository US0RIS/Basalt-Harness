"""Versioned configuration schema and migration from v0.2.0 (SPEC section 16).

Schema versions:
  1  v0.2.0 (no ``schema_version`` key present).
  2  v0.3.0 (this release): adds ``schema_version`` plus the ``basalt``, ``durability``, ``agents`` sections and the
     ``backend: "basalt"`` value. All additions are optional, so a v1 file is still loadable; migration makes the
     upgrade explicit, preserves unknown keys instead of failing, and records what changed.
"""
from __future__ import annotations

import copy
import dataclasses
import json
import shutil
import time
from pathlib import Path

CONFIG_SCHEMA_VERSION = 2
LEGACY_SCHEMA_VERSION = 1

# Sections introduced after v0.2.0; absent in a legacy file, so their defaults apply.
NEW_IN_V2 = ("basalt", "durability", "agents")


class ConfigSchemaError(ValueError):
    pass


def detect_version(data: dict) -> int:
    v = data.get("schema_version")
    if v is None:
        return LEGACY_SCHEMA_VERSION
    if isinstance(v, bool) or not isinstance(v, int) or v < 1:
        raise ConfigSchemaError(f"schema_version must be a positive integer, got {v!r}")
    return v


def _known_keys() -> set[str]:
    from .config import Config
    return {f.name for f in dataclasses.fields(Config)}


def migrate_config(data: dict) -> tuple[dict, list[str]]:
    """Return (upgraded copy, notes). Never mutates the input; never drops user data."""
    if not isinstance(data, dict):
        raise ConfigSchemaError("configuration root must be a JSON object")
    version = detect_version(data)
    if version > CONFIG_SCHEMA_VERSION:
        raise ConfigSchemaError(
            f"config schema_version {version} is newer than this harness supports ({CONFIG_SCHEMA_VERSION}); "
            "upgrade the harness or remove the key")
    out = copy.deepcopy(data)
    notes: list[str] = []
    if version == CONFIG_SCHEMA_VERSION:
        return out, notes
    if version == 1:
        notes.append(f"schema_version missing: treated as v0.2.0 (schema 1); upgraded to schema {CONFIG_SCHEMA_VERSION}")
        known = _known_keys()
        unknown = {k: out.pop(k) for k in list(out) if not k.startswith("_") and k not in known}
        if unknown:
            out["_legacy_unknown_keys"] = unknown
            notes.append("unknown top-level keys moved to '_legacy_unknown_keys' (ignored at load; review and "
                         f"delete or re-home): {', '.join(sorted(unknown))}")
        added = [s for s in NEW_IN_V2 if s not in out]
        if added:
            notes.append("new v0.3.0 sections not present, defaults apply: " + ", ".join(added))
        if out.get("backend") == "openai" and ":8080" in str(out.get("base_url", "")):
            notes.append("backend 'openai' on port 8080: if this is the native Basalt engine, set backend to 'basalt' "
                         "for lifecycle, KV-cache and diagnostics integration (not changed automatically)")
        sb = out.get("sandbox")
        if isinstance(sb, dict) and sb.get("provider") == "native":
            notes.append("sandbox.provider 'native' provides no isolation; code execution requires approval (exec_unsandboxed)")
        version = 2
    out["schema_version"] = version
    return out, notes


def migrate_file(path: str | Path, write: bool = False) -> dict:
    p = Path(path)
    data = json.loads(p.read_text(encoding="utf-8"))
    before = detect_version(data)
    new, notes = migrate_config(data)
    result = {"path": str(p), "from_version": before, "to_version": new["schema_version"], "notes": notes,
              "changed": new != data, "written": False, "backup": None}
    if write and result["changed"]:
        backup = p.with_name(p.name + f".v{before}.{time.strftime('%Y%m%d%H%M%S')}.bak")
        shutil.copy2(p, backup)
        p.write_text(json.dumps(new, indent=2) + "\n", encoding="utf-8")
        result.update(written=True, backup=str(backup))
    return result


def cmd_config(args) -> int:
    path = args.file or "harness.json"
    if not Path(path).exists():
        print(f"no config at {path}; copy harness.example.json to harness.json")
        return 1
    if args.action == "check":
        from .config import Config
        try:
            cfg = Config.load(path)
        except Exception as e:  # noqa: BLE001 - user-facing validation message
            print(f"INVALID: {e}")
            return 1
        print(f"OK (schema {CONFIG_SCHEMA_VERSION})")
        for n in getattr(cfg, "migration_notes", []):
            print("  note:", n)
        return 0
    res = migrate_file(path, write=(args.action == "migrate" and args.write))
    print(json.dumps(res, indent=2))
    return 0
