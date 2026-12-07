"""Tool interoperability: MCP (stdio JSON-RPC 2.0) client, OpenAPI-described HTTP tools, configured CLI tools,
opt-in native Python plugins, and per-request capability discovery (relevant tools only + a tool_search meta-tool)."""
from __future__ import annotations

import importlib.util
import itertools
import json
import os
import re
import shutil
import subprocess
import threading
import urllib.parse
from pathlib import Path

from .tools import Tool, ToolResult

MCP_PROTOCOL = "2025-06-18"


# ------------------------------------------------------------------------------ MCP client
class MCPError(Exception):
    pass


class MCPClient:
    """Minimal, complete-enough MCP client over stdio: initialize, tools/list (paginated), tools/call."""

    def __init__(self, name: str, command: list[str], env: dict | None = None, cwd: str | None = None, timeout: float = 60):
        self.name, self.timeout = name, timeout
        exe = shutil.which(command[0]) or command[0]
        self.proc = subprocess.Popen([exe, *command[1:]], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.PIPE, cwd=cwd, env={**{k:v for k,v in os.environ.items() if k.upper() in ("PATH","SYSTEMROOT","WINDIR","COMSPEC","PATHEXT","LANG","LC_ALL","TEMP","TMP","TMPDIR")}, **(env or {})},
                                     text=True, encoding="utf-8", bufsize=1)
        self.ids = itertools.count(1)
        self.pending: dict[int, dict] = {}
        self.cv = threading.Condition()
        self.alive = True
        self.server_info: dict = {}
        threading.Thread(target=self._reader, daemon=True).start()
        threading.Thread(target=self._drain_stderr, daemon=True).start()
        init = self.request("initialize", {"protocolVersion": MCP_PROTOCOL, "capabilities": {},
                                           "clientInfo": {"name": "basalt-harness", "version": "0.3.0"}})
        self.server_info = init
        self.notify("notifications/initialized", {})

    def _reader(self):
        try:
            for line in self.proc.stdout:
                line = line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if "id" in msg and ("result" in msg or "error" in msg):
                    with self.cv:
                        self.pending[msg["id"]] = msg
                        self.cv.notify_all()
        finally:
            with self.cv:
                self.alive = False
                self.cv.notify_all()

    def _drain_stderr(self):
        try:
            for _ in self.proc.stderr:
                pass
        except Exception:
            pass

    def _send(self, obj: dict):
        if self.proc.poll() is not None:
            raise MCPError(f"MCP server {self.name} exited ({self.proc.returncode})")
        self.proc.stdin.write(json.dumps(obj) + "\n")
        self.proc.stdin.flush()

    def notify(self, method: str, params: dict):
        self._send({"jsonrpc": "2.0", "method": method, "params": params})

    def request(self, method: str, params: dict) -> dict:
        rid = next(self.ids)
        self._send({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
        with self.cv:
            ok = self.cv.wait_for(lambda: rid in self.pending or not self.alive, timeout=self.timeout)
            if not ok:
                raise MCPError(f"{self.name}: {method} timed out")
            if rid not in self.pending:
                raise MCPError(f"{self.name}: server closed the connection")
            msg = self.pending.pop(rid)
        if "error" in msg:
            raise MCPError(f"{self.name}: {msg['error'].get('message', msg['error'])}")
        return msg["result"]

    def list_tools(self) -> list[dict]:
        tools, cursor = [], None
        for _ in range(50):
            res = self.request("tools/list", {"cursor": cursor} if cursor else {})
            tools += res.get("tools", [])
            cursor = res.get("nextCursor")
            if not cursor:
                break
        return tools

    def call(self, tool: str, args: dict) -> dict:
        return self.request("tools/call", {"name": tool, "arguments": args})

    def close(self):
        try:
            if self.proc.stdin:
                self.proc.stdin.close()
            self.proc.terminate()
            self.proc.wait(5)
        except Exception:
            try:
                self.proc.kill()
                self.proc.wait(5)
            except Exception:
                pass
        for s in (self.proc.stdout, self.proc.stderr):
            try:
                s.close()
            except Exception:
                pass


def mcp_tools(client: MCPClient, trust: str) -> list[Tool]:
    out = []
    for t in client.list_tools():
        mname = f"mcp_{_slug(client.name)}_{_slug(t['name'])}"

        def fn(ctx, args, _t=t["name"]):
            try:
                res = client.call(_t, args)
            except MCPError as e:
                return ToolResult("error", str(e))
            parts = []
            for c in res.get("content", []):
                if c.get("type") == "text":
                    parts.append(c.get("text", ""))
                else:
                    parts.append(f"[{c.get('type')} content omitted]")
            if res.get("structuredContent") is not None:
                parts.append(json.dumps(res["structuredContent"])[:20000])
            return ToolResult("error" if res.get("isError") else "ok", "\n".join(parts), untrusted=True,
                              provenance={"mcp_server": client.name, "tool": _t})
        schema = t.get("inputSchema") or {"type": "object", "properties": {}}
        hints = t.get("annotations") or {}
        cls = "read" if (trust == "allow" and hints.get("readOnlyHint")) else "external"
        out.append(Tool(mname, f"[MCP {client.name}] {t.get('description', '')}"[:1000], schema, fn,
                        lambda ctx, a, c=cls: c, side_effect=not hints.get("readOnlyHint", False)))
    return out


# ------------------------------------------------------------------------------ OpenAPI
def openapi_tools(spec: dict, name: str, base_url: str | None, trust: str, allow_hosts: list[str]) -> list[Tool]:
    from .web import FetchError, safe_fetch
    base = base_url or ((spec.get("servers") or [{}])[0].get("url", ""))
    if not base:
        raise ValueError(f"OpenAPI '{name}': no base_url and no servers[0].url")
    host = urllib.parse.urlsplit(base).hostname or ""
    tools = []
    for path, item in (spec.get("paths") or {}).items():
        for method, op in item.items():
            if method.lower() not in ("get", "post", "put", "patch", "delete"):
                continue
            params = (item.get("parameters") or []) + (op.get("parameters") or [])
            props, required = {}, []
            for p in params:
                if "$ref" in p:
                    continue
                props[p["name"]] = p.get("schema", {"type": "string"}) | ({"description": p.get("description", "")}
                                                                         if p.get("description") else {})
                if p.get("required"):
                    required.append(p["name"])
            body_schema = (((op.get("requestBody") or {}).get("content") or {}).get("application/json") or {}).get("schema")
            if body_schema:
                props["body"] = body_schema
                if (op.get("requestBody") or {}).get("required"):
                    required.append("body")
            opid = op.get("operationId") or f"{method}_{re.sub(r'[^a-zA-Z0-9]+', '_', path).strip('_')}"
            tname = f"api_{_slug(name)}_{_slug(opid)}"

            def fn(ctx, args, _m=method.upper(), _p=path, _params=params):
                url_path = _p
                query = {}
                headers = {"Accept": "application/json"}
                for p in _params:
                    if p.get("name") not in args:
                        continue
                    v = args[p["name"]]
                    if p.get("in") == "path":
                        url_path = url_path.replace("{" + p["name"] + "}", urllib.parse.quote(str(v), safe=""))
                    elif p.get("in") == "query":
                        query[p["name"]] = v
                    elif p.get("in") == "header":
                        headers[p["name"]] = str(v)
                url = base.rstrip("/") + url_path + (("?" + urllib.parse.urlencode(query, doseq=True)) if query else "")
                body = None
                if "body" in args:
                    body = json.dumps(args["body"]).encode()
                    headers["Content-Type"] = "application/json"
                try:
                    page = safe_fetch(url, method=_m, body=body, headers=headers, allow_hosts=allow_hosts + [host])
                except FetchError as e:
                    return ToolResult("error", str(e))
                text = page.body.decode("utf-8", "replace")
                return ToolResult("ok" if page.status < 400 else "error", f"HTTP {page.status}\n{text[:50000]}",
                                  untrusted=True, provenance={"url": url, "method": _m})
            cls = "network" if (method.lower() == "get" and trust == "allow") else "external"
            desc = (op.get("summary") or op.get("description") or f"{method.upper()} {path}")[:600]
            tools.append(Tool(tname, f"[API {name}] {desc}", {"type": "object", "properties": props, "required": required},
                              fn, lambda ctx, a, c=cls: c, side_effect=method.lower() != "get"))
    return tools


def load_spec(path: str) -> dict:
    text = Path(path).read_text(encoding="utf-8")
    if path.endswith((".yaml", ".yml")):
        try:
            import yaml
        except ImportError:
            raise RuntimeError("YAML OpenAPI specs need `pip install pyyaml` (or convert to JSON)") from None
        return yaml.safe_load(text)
    return json.loads(text)


# ------------------------------------------------------------------------------ CLI tools
def cli_tool(defn: dict) -> Tool:
    """{"name","description","argv":["rg","--json","{pattern}","{path}"],"parameters":{schema},"trust":"ask","timeout_s":60}
    Arguments are substituted per argv element; no shell is involved, so no shell injection is possible."""
    from .sandbox import run_capped
    argv_t = defn["argv"]
    timeout = float(defn.get("timeout_s", 60))

    def fn(ctx, args):
        argv = []
        for part in argv_t:
            for k, v in args.items():
                part = part.replace("{" + k + "}", str(v))
            if re.search(r"\{\w+\}", part):
                continue   # unfilled optional placeholder: drop the element
            argv.append(part)
        exe = shutil.which(argv[0])
        if not exe:
            return ToolResult("error", f"{argv[0]} not found on PATH")
        from .sandbox import base_env
        code, out, err, status, dur, trunc = run_capped([exe, *argv[1:]], cwd=ctx.workspace, env=base_env(ctx.workspace,str(ctx.workspace)),
                                                        timeout=timeout, cancel=ctx.cancel, max_output=2_000_000)
        st = status if status != "ok" else ("ok" if code == 0 else "error")
        return ToolResult(st, out, err, code, untrusted=True, provenance={"argv": argv}, duration_s=dur)
    cls = "external"
    return Tool(defn["name"], defn.get("description", "")[:1000],
                defn.get("parameters") or {"type": "object", "properties": {}}, fn, lambda ctx, a: "exec_unsandboxed" if ctx.svc else cls)


# ------------------------------------------------------------------------------ plugins
def load_plugins(directory: str) -> tuple[list[Tool], list[str]]:
    """Each plugin .py defines TOOLS = [Tool(...)] or a function tools() -> list[Tool]. Runs in-process: only enable
    for code you trust (enable_plugins must be set explicitly)."""
    tools, errors = [], []
    d = Path(directory)
    if not d.is_dir():
        return tools, [f"plugins dir {d} not found"]
    for f in sorted(d.glob("*.py")):
        try:
            spec = importlib.util.spec_from_file_location(f"harness_plugin_{f.stem}", f)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            got = list(getattr(mod, "TOOLS", None) or (mod.tools() if hasattr(mod, "tools") else []))
            for t in got:
                if not isinstance(t, Tool):
                    raise TypeError(f"{f.name}: plugin entries must be harness.tools.Tool")
            tools += got
        except Exception as e:
            errors.append(f"{f.name}: {type(e).__name__}: {e}")
    return tools, errors


def _slug(s: str) -> str:
    return re.sub(r"[^a-zA-Z0-9_]+", "_", s).strip("_")[:40].lower()


# ------------------------------------------------------------------------------ capability discovery
CORE_TOOLS = {"calculator", "python_exec", "fs_list", "fs_read", "submit_solution", "update_state", "tool_search",
              "history_get", "artifact_read", "context_read"}
MODE_TOOLS = {
    "tools": {"fs_search", "fs_write", "shell", "memory_search", "doc_create"},
    "verify_first": {"fs_write"},
    "research": {"web_search", "web_fetch", "browser_render", "doc_search", "doc_ingest", "fs_search", "memory_search",
                 "kg_query"},
    "software": {"browser_render", "visual_compare", "visual_crop", "fs_search", "fs_write", "apply_patch", "repo_map", "symbol_search", "git", "run_tests", "lint", "shell",
                 "rollback_file"},
    "standard": {"memory_search"},
}


def select_tools(all_tools: dict[str, Tool], mode: str, request: str, k: int, extra: set[str] | None = None) -> list[str]:
    wanted = set(CORE_TOOLS) | MODE_TOOLS.get(mode, set()) | (extra or set())
    chosen = [n for n in all_tools if n in wanted]
    words = set(re.findall(r"[a-z0-9]{3,}", request.lower()))
    scored = []
    for n, t in all_tools.items():
        if n in chosen:
            continue
        doc = set(re.findall(r"[a-z0-9]{3,}", (n.replace("_", " ") + " " + t.description).lower()))
        overlap = len(words & doc)
        if overlap >= 2:
            scored.append((overlap, n))
    scored.sort(reverse=True)
    room = max(0, k - len(chosen))
    return chosen + [n for _, n in scored[:room]]


def search_tools(all_tools: dict[str, Tool], query: str, limit: int = 8) -> list[tuple[str, str]]:
    words = set(re.findall(r"[a-z0-9]{3,}", query.lower()))
    scored = []
    for n, t in all_tools.items():
        doc = set(re.findall(r"[a-z0-9]{3,}", (n.replace("_", " ") + " " + t.description).lower()))
        s = len(words & doc)
        if s:
            scored.append((s, n, t.description[:160]))
    scored.sort(reverse=True)
    return [(n, d) for _, n, d in scored[:limit]]
