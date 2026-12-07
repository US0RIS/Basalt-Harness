"""HTTP front end (authenticated) so Basalt (or any client) can use the harness without code changes.

Two wire protocols on one port (default 8765):
  OpenAI-style : POST /v1/chat/completions, GET /v1/models      -> base URL http://127.0.0.1:8765/v1
  Ollama-style : POST /api/chat, GET /api/tags, /api/version, /api/show, /api/ps
                                                                -> point an Ollama client at http://127.0.0.1:8765

Models exposed:
  basalt-harness        full harness (adaptive routing, tools, verification)
  basalt-harness-agent  always the plan/execute/verify path
  raw                   passthrough to the backend with no harness (baseline)

Progress (routing, tool calls, verification) streams on the reasoning channel
(`reasoning_content` / Ollama `thinking`); the answer streams as content. On the agentic
path the answer is sent only after verification, by design.
"""
from __future__ import annotations

import collections
import datetime as _dt
import html
import re
import json
import queue
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from . import __version__
from .orchestrator import Harness
from .permissions import ApprovalQueue
from .security import Authenticator, KeyStore

from .routing import MODES

MODELS = ["basalt-harness", "basalt-harness-agent", "raw"] + [f"basalt-harness:{m}" for m in MODES]


def parse_model(name: str) -> tuple[str | None, str | None, bool]:
    """'basalt-harness[:mode][@profile]' -> (mode, profile, raw). Legacy 'basalt-harness-agent' = verify_first."""
    if name == "raw":
        return None, None, True
    if name == "basalt-harness-agent":
        return "verify_first", None, False
    base, _, prof = name.partition("@")
    mode = base.split(":", 1)[1] if ":" in base else None
    return (mode if mode in MODES else None), (prof if prof in ("speed", "balanced", "high", "max") else None), False


def _content_text(c) -> str:
    if isinstance(c, str):
        return c
    if isinstance(c, list):  # OpenAI content parts
        return "\n".join(p.get("text", "") for p in c if isinstance(p, dict) and p.get("type") == "text")
    return ""


# ------------------------------------------------------------------------------ wire formats
class Wire:
    """Streams deltas in either OpenAI SSE or Ollama NDJSON framing."""

    def __init__(self, handler, kind: str, model: str):
        self.h, self.kind, self.model = handler, kind, model
        self.id = f"chatcmpl-{uuid.uuid4().hex[:16]}"
        self.created = int(time.time())

    def start(self):
        self.h.send_response(200)
        self.h.send_header("Content-Type", "text/event-stream" if self.kind == "openai" else "application/x-ndjson")
        self.h.send_header("Cache-Control", "no-cache")
        self.h.send_header("Connection", "close")
        self.h.end_headers()
        self.h.close_connection = True
        if self.kind == "openai":
            self._openai({"role": "assistant"}, None)

    def delta(self, content: str = "", thinking: str = ""):
        if self.kind == "openai":
            d = {}
            if content:
                d["content"] = content
            if thinking:
                d["reasoning_content"] = thinking
            self._openai(d, None)
        else:
            msg = {"role": "assistant", "content": content}
            if thinking:
                msg["thinking"] = thinking
            self._line({"model": self.model, "created_at": _now(), "message": msg, "done": False})

    def finish(self, reason: str = "stop", usage: dict | None = None, extra: dict | None = None):
        usage = usage or {}
        if self.kind == "openai":
            self._openai({}, reason)
            self.h.wfile.write(b"data: [DONE]\n\n")
        else:
            self._line({"model": self.model, "created_at": _now(), "message": {"role": "assistant", "content": ""},
                        "done": True, "done_reason": reason, "prompt_eval_count": usage.get("prompt_tokens", 0),
                        "eval_count": usage.get("completion_tokens", 0), **(extra or {})})
        self.h.wfile.flush()

    def whole(self, text: str, thinking: str = "", reason: str = "stop", usage: dict | None = None,
              extra: dict | None = None):
        usage = usage or {}
        if self.kind == "openai":
            msg = {"role": "assistant", "content": text}
            if thinking:
                msg["reasoning_content"] = thinking
            body = {"id": self.id, "object": "chat.completion", "created": self.created, "model": self.model,
                    "choices": [{"index": 0, "message": msg, "finish_reason": reason}],
                    "usage": {"prompt_tokens": usage.get("prompt_tokens", 0),
                              "completion_tokens": usage.get("completion_tokens", 0)}}
        else:
            msg = {"role": "assistant", "content": text}
            if thinking:
                msg["thinking"] = thinking
            body = {"model": self.model, "created_at": _now(), "message": msg, "done": True, "done_reason": reason,
                    "prompt_eval_count": usage.get("prompt_tokens", 0), "eval_count": usage.get("completion_tokens", 0)}
        if extra:
            body["harness"] = extra
        self.h._json(200, body)

    def _openai(self, delta: dict, finish):
        chunk = {"id": self.id, "object": "chat.completion.chunk", "created": self.created, "model": self.model,
                 "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
        self.h.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode())
        self.h.wfile.flush()

    def _line(self, obj: dict):
        self.h.wfile.write((json.dumps(obj) + "\n").encode())
        self.h.wfile.flush()


def _now() -> str:
    return _dt.datetime.now(_dt.timezone.utc).isoformat().replace("+00:00", "Z")


# ------------------------------------------------------------------------------ server
from .dashboard_api import GET_RX as _DASH_GET, POST_RX as _DASH_POST, APPROVALS_RX as _DASH_APPROVALS

ROUTES = [
    # (method, regex, scope)
    ("GET", _DASH_APPROVALS, "approve"),
    ("GET", _DASH_GET, "read"),
    ("POST", _DASH_POST, "admin"),
    ("GET", r"/health|/|/dashboard", None),
    ("GET", r"/v1/models|/models|/api/tags|/api/version|/api/ps", "inference"),
    ("POST", r"/v1/chat/completions|/chat/completions|/api/chat|/api/show", "inference"),
    ("GET", r"/status|/v1/tasks|/v1/tasks/\w+|/v1/tasks/\w+/timeline|/v1/events|/v1/hardware|/v1/sandbox|/v1/jobs|"
            r"/v1/jobs/\w+", "read"),
    ("GET", r"/v1/tasks/\w+/snapshot|/v1/artifacts/\w+/(image|text)|/v1/backend/telemetry|/v1/workspace|/v1/workspace/file|/v1/tasks/\w+/(changes|visual-compare)", "read"),
    ("GET", r"/v1/evaluations|/v1/evaluations/\w+", "read"),
    ("GET", r"/v1/agents|/v1/agents/\w+|/v1/agents/\w+/messages|/v1/board", "read"),
    ("POST", r"/v1/agents|/v1/agents/\w+/(pause|resume|cancel|terminate|message)", "admin"),
    ("POST", r"/v1/evaluations|/v1/evaluations/\w+/cancel", "admin"),
    ("GET", r"/approvals|/v1/approvals", "approve"),
    ("POST", r"/v1/approvals/\w+/(approve|deny)", "approve"),
    ("POST", r"/approvals/\w+/(approve|deny)", "approve"),
    ("GET", r"/v1/audit|/v1/memory", "admin"),
    ("POST", r"/v1/jobs|/v1/jobs/\w+/(pause|resume|cancel|restart)|/v1/tasks/\w+/(cancel|resume)|"
             r"/v1/jobs/\w+/retry-node|/v1/tasks/\w+/(amend-plan|budget)|/v1/memory/\d+/(approve|reject|delete)", "admin"),
]


from . import durable_http as _durable_http   # noqa: E402
ROUTES.extend(_durable_http.ROUTES)


def route_scope(method: str, path: str) -> tuple[bool, str | None]:
    for m, rx, scope in ROUTES:
        if m == method and re.fullmatch(rx, path):
            return True, scope
    return False, None


class HarnessServer:
    def __init__(self, harness: Harness, approvals: ApprovalQueue, keys: KeyStore | None = None):
        self.h = harness
        self.approvals = approvals
        a = harness.cfg.auth
        self.keys = keys or KeyStore(harness.cfg.data_path / "api_keys.json")
        self.auth = Authenticator(self.keys, a.get("mode", "required"), a.get("rate_per_min", 120), a.get("burst", 30))
        self.inference_slots = threading.BoundedSemaphore(int(a.get("max_concurrent_inference", 2)))
        self.max_body = int(a.get("max_body_bytes", 8_000_000))
        self.httpd = None
        from .dashboard_evals import EvaluationManager
        self.evaluations=EvaluationManager(harness)

    def jobs(self):
        from .jobs import JobRunner
        if self.h.jobs is None:
            self.h.jobs = JobRunner(self.h)
            self.h.jobs.start()
        return self.h.jobs

    def serve(self, host: str, port: int):
        srv = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, fmt, *args):
                pass

            def _json(self, code: int, obj):
                body = json.dumps(obj, default=str).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _html(self, code: int, text: str, dashboard=False):
                body = text.encode()
                self.send_response(code)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; connect-src 'self'; img-src data:; base-uri 'none'; frame-ancestors 'none'" if dashboard else "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Referrer-Policy", "no-referrer")
                self.end_headers()
                self.wfile.write(body)

            def _body(self):
                n = int(self.headers.get("Content-Length", "0") or 0)
                if n < 0: raise ValueError("negative content length")
                if n > srv.max_body:
                    raise ValueError(f"body too large ({n} > {srv.max_body} bytes)")
                return json.loads(self.rfile.read(n) or b"{}")

            def _gate(self, method: str):
                u = urlparse(self.path)
                known, scope = route_scope(method, u.path.rstrip("/") or "/")
                if not known:
                    self._json(404, {"error": {"message": "not found"}})
                    return None
                if scope is None:
                    return u
                q = parse_qs(u.query)
                if scope == "approve" and u.path.startswith("/approvals") and q.get("token", [""])[0] == srv.approvals.token:
                    return u
                dec = srv.auth.check(scope, self.headers, self.client_address[0], method)
                if not dec.ok:
                    srv.h.store.audit(dec.principal, f"http:{method} {u.path}", scope, "denied", dec.reason)
                    self._json(dec.status, {"error": {"message": dec.reason, "type": "auth"}})
                    return None
                if scope in ("admin", "approve"):
                    srv.h.store.audit(dec.principal, f"http:{method} {u.path}", scope, "allowed")
                self.principal = dec.principal
                return u

            def do_GET(self):
                u = self._gate("GET")
                if u is None:
                    return
                q = parse_qs(u.query)
                path = u.path.rstrip("/") or "/"
                h = srv.h
                if path in ("/v1/models", "/models"):
                    return self._json(200, {"object": "list", "data": [
                        {"id": m, "object": "model", "owned_by": "basalt-harness"} for m in MODELS]})
                if path == "/api/version":
                    return self._json(200, {"version": "0.0.0-basalt-harness-" + __version__})
                if path == "/api/tags":
                    return self._json(200, {"models": [{"name": m, "model": m, "modified_at": _now(), "size": 0,
                                                        "details": {"family": "harness"}} for m in MODELS]})
                if path == "/api/ps":
                    return self._json(200, {"models": h.adapter.loaded_models()})
                if path == "/dashboard":
                    from pathlib import Path
                    return self._html(200, Path(__file__).with_name('dashboard.html').read_text(encoding='utf-8'), dashboard=True)
                if path.startswith("/v1/dashboard/"):
                    from .dashboard_api import handle_get
                    return handle_get(srv, self, path, q)
                if _durable_http.handle(srv, self, "GET", path, q, {}):
                    return
                if path == "/v1/evaluations":return self._json(200,{"evaluations":srv.evaluations.list()})
                m=re.fullmatch(r"/v1/evaluations/(\w+)",path)
                if m:
                    row=srv.evaluations.get(m.group(1));return self._json(200 if row else 404,row or {"error":"not found"})
                if path == "/v1/workspace":
                    from .dashboard_workspace import list_workspace
                    return self._json(200,list_workspace(h.cfg.workspace_path))
                if path == "/v1/workspace/file":
                    from .dashboard_workspace import read_workspace
                    from .tools import ArgError
                    try:return self._json(200,read_workspace(h.cfg.workspace_path,q.get('path',[''])[0]))
                    except (OSError,ValueError,ArgError):return self._json(404,{'error':'workspace file unavailable'})
                m=re.fullmatch(r"/v1/artifacts/(\w+)/text",path)
                if m:
                    from .dashboard_workspace import read_artifact
                    try:return self._json(200,read_artifact(h.store,h.cfg.workspace_path,m.group(1)))
                    except (OSError,ValueError):return self._json(404,{'error':'artifact unavailable'})
                m=re.fullmatch(r"/v1/tasks/(\w+)/changes",path)
                if m:
                    rows=h.store.task_tool_calls(m.group(1))
                    return self._json(200,{'changes':[{'tool':r['tool'],'status':r['status'],'output':r['output'][:20000]} for r in rows if r['tool'] in ('fs_write','apply_patch','run_tests','shell')]})
                m=re.fullmatch(r"/v1/tasks/(\w+)/visual-compare",path)
                if m:
                    import base64
                    from .visual import read_screenshot,compare_png
                    try:
                        a=read_screenshot(h.store,m.group(1),q.get('before',[''])[0]);b=read_screenshot(h.store,m.group(1),q.get('after',[''])[0])
                        metrics,diff=compare_png(a,b,tolerance=int(q.get('tolerance',['0'])[0]))
                        return self._json(200,{'metrics':metrics,'diff':base64.b64encode(diff).decode('ascii') if diff else None})
                    except (OSError,ValueError,ImportError):return self._json(400,{'error':'incompatible, unavailable or invalid task screenshots'})
                if path == "/v1/backend/telemetry":
                    return self._json(200, h.adapter.telemetry() if hasattr(h.adapter,'telemetry') else {"available":False})
                if path == "/v1/approvals":
                    return self._json(200, {"approvals":[{"id":r.id,"summary":r.summary()} for r in srv.approvals.list()]})
                m = re.fullmatch(r"/v1/tasks/(\w+)/snapshot",path)
                if m:
                    tid=m.group(1)
                    return self._json(200,{"events":h.store.events_since(max(0,int(q.get('after',['0'])[0])),tid,250),"artifacts":[{"id":r['id'],"size":r['size'],"image":str(r['path']).endswith('.png')} for r in h.store.task_artifacts(tid)]})
                m = re.fullmatch(r"/v1/artifacts/(\w+)/image",path)
                if m:
                    import base64
                    from .visual import read_screenshot
                    r=h.store.artifact(m.group(1))
                    if not r: return self._json(404,{"error":"artifact not found"})
                    try: data=read_screenshot(h.store,r['task_id'],r['id'])
                    except (ValueError,OSError): return self._json(404,{"error":"image unavailable"})
                    return self._json(200,{"data":base64.b64encode(data).decode('ascii')})
                if path in ("/", "/health"):
                    return self._json(200, {"ok": True, "version": __version__})
                if path == "/status":
                    return self._json(200, {"version": __version__, "config": h.cfg.to_dict(),
                                            "backend": h.caps.to_dict() if h.caps else None, "native_tools": h.native_tools,
                                            "loaded": h.adapter.loaded_models(), "sandbox": h.sandbox.describe(),
                                            "running_tasks": list(h.running), "interop_notes": h.interop_notes,
                                            "recent_runs": [dict(r) for r in h.store.last_runs(5)],
                                            "pending_approvals": len(srv.approvals.list()),
                                            "schema_version": h.store.schema_version()})
                if path == "/v1/tasks":
                    return self._json(200, {"tasks": [dict(r) for r in h.store.recent_tasks(int(q.get("n", ["50"])[0]))]})
                m = re.fullmatch(r"/v1/tasks/(\w+)(/timeline)?", path)
                if m:
                    row = h.store.task(m.group(1))
                    if not row:
                        return self._json(404, {"error": {"message": "no such task"}})
                    if m.group(2):
                        return self._json(200, {"task": m.group(1), "events": h.store.events_since(0, m.group(1), 5000),
                                                "runs": [dict(r) for r in h.store.last_runs(task_id=m.group(1))],
                                                "tool_calls": [dict(r) for r in h.store.task_tool_calls(m.group(1))]})
                    cp = h.store.latest_checkpoint(m.group(1))
                    return self._json(200, {"task": dict(row), "running": m.group(1) in h.running,
                                            "checkpoint": {"seq": cp["seq"], "phase": cp["state"].get("phase")} if cp else None})
                if path == "/v1/events":
                    return srv.stream_events(self, int(q.get("after", ["0"])[0]), q.get("task", [None])[0])
                if path == "/v1/hardware":
                    from .hardware import detect, sample
                    return self._json(200, {"hardware": detect(), "sample": sample()})
                if path == "/v1/sandbox":
                    return self._json(200, h.sandbox.describe())
                if path == "/v1/jobs":
                    return self._json(200, {"jobs": srv.jobs().list()})
                m = re.fullmatch(r"/v1/jobs/(\w+)", path)
                if m:
                    j = srv.jobs().job(m.group(1))
                    return self._json(200 if j else 404, j or {"error": {"message": "no such job"}})
                if path == "/v1/agents" or path == "/v1/board" or path.startswith("/v1/agents/"):
                    return srv.agents_get(self, path, q)
                if path == "/v1/audit":
                    return self._json(200, {"audit": h.store.audit_log(int(q.get("n", ["100"])[0]))})
                if path == "/v1/memory":
                    return self._json(200, {"memory": [dict(r) | {"embedding": None} for r in h.store.memory_list()]})
                if path == "/approvals":
                    return self._html(200, srv.approvals_page())
                return self._json(404, {"error": {"message": "not found"}})

            def do_POST(self):
                u = self._gate("POST")
                if u is None:
                    return
                path = u.path.rstrip("/")
                h = srv.h
                try:
                    body = self._body() if not path.startswith("/approvals/") else {}
                except (ValueError, json.JSONDecodeError) as e:
                    return self._json(413 if "too large" in str(e) else 400, {"error": {"message": str(e)}})
                if _durable_http.handle(srv, self, "POST", path, parse_qs(u.query), body):
                    return
                m = re.fullmatch(r"/v1/approvals/(\w+)/(approve|deny)",path)
                if m:
                    ok=srv.approvals.decide(m.group(1),m.group(2)=='approve')
                    return self._json(200 if ok else 409,{"ok":ok})
                m = re.fullmatch(r"/approvals/(\w+)/(approve|deny)", path)
                if m:
                    srv.approvals.decide(m.group(1), m.group(2) == "approve")
                    tok = parse_qs(u.query).get("token", [""])[0]
                    self.send_response(303)
                    self.send_header("Location", "/approvals" + (f"?token={tok}" if tok else ""))
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return None
                if path == "/api/show":
                    return self._json(200, {"capabilities": ["completion", "thinking"], "details": {"family": "harness"},
                                            "model_info": {"general.architecture": "harness",
                                                           "harness.context_length": h.cfg.num_ctx},
                                            "modelfile": f"# {body.get('model', '')} served by basalt-harness {__version__}"})
                if path.startswith("/v1/dashboard/"):
                    from .dashboard_api import handle_post
                    return handle_post(srv, self, path, body)
                if path == "/v1/agents" or path.startswith("/v1/agents/"):
                    return srv.agents_post(self, path, body)
                if path == "/v1/evaluations":
                    try:return self._json(201,{"id":srv.evaluations.start(body)})
                    except (ValueError,TypeError):return self._json(400,{"error":"invalid evaluation configuration or active evaluation"})
                m=re.fullmatch(r"/v1/evaluations/(\w+)/cancel",path)
                if m:
                    ok=srv.evaluations.cancel(m.group(1));return self._json(200 if ok else 409,{"ok":ok})
                if path == "/v1/jobs":
                    if not body.get("request"):
                        return self._json(400, {"error": {"message": "request is required"}})
                    try:
                        jid = (srv.jobs().submit_dag(body["request"]) if body.get("kind") == "dag" else
                               srv.jobs().submit(body["request"], mode=body.get("mode"), profile=body.get("profile"),
                                                 schedule=body.get("schedule"), run_at=body.get("run_at"),
                                                 max_attempts=int(body.get("max_attempts", 3))))
                    except ValueError as e:
                        return self._json(400, {"error": {"message": str(e)}})
                    return self._json(201, {"job": jid})
                m = re.fullmatch(r"/v1/jobs/(\w+)/retry-node", path)
                if m:
                    node = body.get("node")
                    if not isinstance(node, str) or not node or len(node) > 200:
                        return self._json(400, {"error": {"message": "valid node id required"}})
                    ok = srv.jobs().retry_node(m.group(1), node)
                    return self._json(200 if ok else 409, {"ok": ok})
                m = re.fullmatch(r"/v1/jobs/(\w+)/(pause|resume|cancel|restart)", path)
                if m:
                    ok = getattr(srv.jobs(), m.group(2))(m.group(1))
                    return self._json(200 if ok else 409, {"ok": ok})
                m = re.fullmatch(r"/v1/tasks/(\w+)/budget", path)
                if m:
                    from .budget_control import update
                    try:
                        result = update(h,m.group(1),body,self.principal)
                    except KeyError:
                        return self._json(404,{"error":{"message":"no such task"}})
                    except ValueError as e:
                        return self._json(409,{"error":{"message":str(e)}})
                    return self._json(200,result)
                m = re.fullmatch(r"/v1/tasks/(\w+)/amend-plan", path)
                if m:
                    from .operator_plan import amend_task_plan
                    try:
                        plan = amend_task_plan(h, m.group(1), body, self.principal)
                    except KeyError:
                        return self._json(404, {"error": {"message": "no such task"}})
                    except ValueError as e:
                        return self._json(409, {"error": {"message": str(e)}})
                    return self._json(200, {"plan_id": plan["_id"], "amendments": plan["_amendments"]})
                m = re.fullmatch(r"/v1/tasks/(\w+)/(cancel|resume)", path)
                if m:
                    if m.group(2) == "cancel":
                        ev = h.running.get(m.group(1))
                        if ev:
                            ev.set()
                        return self._json(200 if ev else 409, {"ok": bool(ev)})
                    threading.Thread(target=lambda: h.resume(m.group(1)), daemon=True).start()
                    return self._json(202, {"ok": True, "resuming": m.group(1)})
                m = re.fullmatch(r"/v1/memory/(\d+)/(approve|reject|delete)", path)
                if m:
                    mid = int(m.group(1))
                    ok = h.store.memory_delete(mid) if m.group(2) == "delete" else \
                        h.store.memory_set_status(mid, "active" if m.group(2) == "approve" else "rejected")
                    return self._json(200 if ok else 404, {"ok": ok})
                # ---- chat endpoints
                wire_kind = "ollama" if path == "/api/chat" else "openai"
                msgs = body.get("messages") or []
                if not msgs or msgs[-1].get("role") != "user":
                    return self._json(400, {"error": {"message": "last message must be a user message"}})
                model = body.get("model") or "basalt-harness"
                mode, profile, raw = parse_model(model)
                stream = bool(body.get("stream", wire_kind == "ollama"))
                if not srv.inference_slots.acquire(blocking=False):
                    return self._json(429, {"error": {"message": "too many concurrent requests; retry shortly"}})
                try:
                    wire = Wire(self, wire_kind, model)
                    if raw:
                        return srv.passthrough(wire, msgs, stream)
                    srv.run_harness(wire, msgs, stream, mode, profile)
                finally:
                    srv.inference_slots.release()

        httpd = ThreadingHTTPServer((host, port), Handler)
        httpd.daemon_threads = True
        self.httpd = httpd
        return httpd

    def agents_get(self, handler, path: str, q: dict):
        from .agents.model import AgentError
        rt = self.h.agents
        if path == "/v1/board":
            root = q.get("root", [""])[0]
            if not root:
                return handler._json(400, {"error": {"message": "root is required"}})
            return handler._json(200, {"root": root, "items": rt.board.list(root)})
        if path == "/v1/agents":
            root = q.get("root", [""])[0]
            if root:
                recs = rt.a.list(root=root)
                body = {"agents": [rt.summary(r) for r in recs], "tree": rt.tree(root)}
            else:
                body = {"agents": [rt.summary(r) for r in rt.a.list(limit=500)], "roots": [r.id for r in rt.roots()]}
            return handler._json(200, body)
        m = re.fullmatch(r"/v1/agents/(\w+)(/messages)?", path)
        rec = rt.a.get(m.group(1)) if m else None
        if rec is None:
            return handler._json(404, {"error": {"message": "no such agent"}})
        if m.group(2):
            return handler._json(200, {"messages": rt.msg.thread(rec.id)})
        d = rt.summary(rec, with_result=True)
        d.update(instructions=rec.instructions, objective=rec.objective, tools=rec.tools, policy=rec.policy,
                 artifacts=rt.a.artifacts(agent_id=rec.id), children=[c.id for c in rt.a.children(rec.id)],
                 messages=len(rt.msg.thread(rec.id)))
        return handler._json(200, d)

    def agents_post(self, handler, path: str, body: dict):
        from .agents.model import AgentBudget, AgentError, AgentSpec, BUDGET_KEYS
        rt = self.h.agents
        try:
            if path == "/v1/agents":
                if not body.get("objective"):
                    return handler._json(400, {"error": {"message": "objective is required"}})
                b = body.get("budget") or {}
                spec = AgentSpec(objective=str(body["objective"]), instructions=str(body.get("instructions", "")),
                                 parent_id=body.get("parent_id"), name=str(body.get("name", "")),
                                 model_role=str(body.get("model_role", "solver")), model=body.get("model"),
                                 tools=body.get("tools"), budget=AgentBudget(**{k: b[k] for k in BUDGET_KEYS if k in b}) if b else None,
                                 workspace=body.get("workspace"), mode=body.get("mode", "background"),
                                 capabilities=list(body.get("capabilities") or []), policy=dict(body.get("policy") or {}),
                                 task_mode=body.get("task_mode", "tools"), criteria=list(body.get("criteria") or []),
                                 profile=body.get("profile"))
                aid = rt.spawn(spec, actor="api")
                return handler._json(201, {"id": aid, "agent": rt.summary(rt.record(aid))})
            m = re.fullmatch(r"/v1/agents/(\w+)/(pause|resume|cancel|terminate|message)", path)
            rt.record(m.group(1))
            act = m.group(2)
            if act == "message":
                ids = rt.send("user", m.group(1), str(body.get("content", "")), body.get("kind", "instruction"))
                return handler._json(200, {"delivered": ids})
            affected = getattr(rt, act)(m.group(1))
            return handler._json(200, {"ok": True, "agents": affected})
        except AgentError as e:
            return handler._json(409, {"error": {"message": str(e)}})
        except (TypeError, ValueError) as e:
            return handler._json(400, {"error": {"message": str(e)}})

    def shutdown(self):
        """Graceful: stop accepting, cancel running tasks (they are checkpointed), stop workers, close the store."""
        if self.httpd:
            self.httpd.shutdown()
            self.httpd.server_close()
        self.evaluations.close()
        self.h.close()

    # ------------------------------------------------------------------ events (SSE)
    def stream_events(self, handler, after: int, task: str | None):
        """SSE with ids, Last-Event-ID replay from the store, batched token deltas, bounded per-client queues and
        slow-client disconnect carrying a resumable cursor (see harness/streaming.py)."""
        from . import streaming as sm
        hub = self.h.stream_hub
        conf = hub.s
        cursor = sm.last_event_id(handler.headers, parse_qs(urlparse(handler.path).query)) or after
        dumps = lambda o: json.dumps(o, default=str)  # noqa: E731
        sub = hub.subscribe(task, conf.get("max_queue"))     # subscribe BEFORE replay so nothing falls between them
        handler.send_response(200)
        handler.send_header("Content-Type", "text/event-stream")
        handler.send_header("Cache-Control", "no-cache")
        handler.send_header("Connection", "close")
        handler.send_header("X-Accel-Buffering", "no")
        handler.end_headers()
        handler.close_connection = True
        try:
            handler.connection.settimeout(float(conf.get("write_timeout_s", 10.0)))
        except OSError:
            pass
        last = cursor
        seen: collections.deque = collections.deque(maxlen=4096)
        seen_set: set = set()

        def mark(i):
            if len(seen) == seen.maxlen:
                seen_set.discard(seen[0])
            seen.append(i)
            seen_set.add(i)
        try:
            handler.wfile.write(f"retry: 1000\n: connected, resuming after id {cursor}\n\n".encode())
            page = int(conf.get("replay_page", 500))
            while True:
                recs = self.h.store.events_since(last, task, page)
                for rec in recs:
                    handler.wfile.write(sm.sse_state(rec, dumps))
                    mark(rec["id"])
                    last = rec["id"]
                handler.wfile.flush()
                if len(recs) < page:
                    break
            replay_end = last
            while True:
                item = sub.get(float(conf.get("heartbeat_s", 15.0)))
                if item is None:
                    handler.wfile.write(b": keepalive\n\n")
                elif item[0] == "state":
                    rec = item[1]
                    if rec["id"] <= replay_end or rec["id"] in seen_set:
                        continue
                    handler.wfile.write(sm.sse_state(rec, dumps))
                    mark(rec["id"])
                    last = max(last, rec["id"])
                elif item[0] == "delta":
                    handler.wfile.write(sm.sse_delta(item[1], dumps))
                elif item[0] == "slow":
                    msg = dumps({"resume_from": last, "reason": "client too slow; reconnect with Last-Event-ID"})
                    handler.wfile.write(f"event: slow_client\ndata: {msg}\n\n".encode())
                    handler.wfile.flush()
                    break
                else:
                    break
                handler.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError, OSError):
            pass
        finally:
            hub.unsubscribe(sub)

    # ------------------------------------------------------------------ harness path
    def run_harness(self, wire: Wire, msgs: list[dict], stream: bool, mode: str | None, profile: str | None):
        app_instr = "\n\n".join(_content_text(m.get("content")) for m in msgs if m.get("role") == "system")
        hist = [{"role": m["role"], "content": _content_text(m.get("content"))}
                for m in msgs[:-1] if m.get("role") in ("user", "assistant")]
        user_text = _content_text(msgs[-1].get("content"))
        sid = self.h.store.new_session("http")
        cancel = threading.Event()
        events: queue.Queue = queue.Queue()
        result: dict = {}
        dev = self.h.cfg.developer_mode

        def worker():
            try:
                result["out"] = self.h.ask(sid, user_text, on_event=lambda k, d: events.put((k, d)), cancel=cancel,
                                           app_instructions=app_instr, history=hist, mode=mode, profile=profile)
            except Exception as e:  # surfaced to the client, never swallowed
                result["error"] = f"{type(e).__name__}: {e}"
            finally:
                events.put(("__done__", None))

        threading.Thread(target=worker, daemon=True).start()
        footer = self.h.cfg.show_verification_footer

        if not stream:
            progress = []
            while True:
                kind, data = events.get()
                if kind == "__done__":
                    break
                line = _progress_line(kind, data, self.approvals.token, self.h.cfg.server_port, dev)
                if line:
                    progress.append(line)
            if "error" in result:
                return wire.h._json(500, {"error": {"message": result["error"]}})
            out = result["out"]
            return wire.whole(out.render(footer), thinking="".join(progress),
                              usage={"prompt_tokens": out.metrics.get("prompt_tokens", 0),
                                     "completion_tokens": out.metrics.get("completion_tokens", 0)},
                              extra={"status": out.status, "task_id": out.task_id, "route": out.route, "mode": out.mode,
                                     "profile": out.profile, "verification_status": out.verification_status,
                                     "verification": out.report.to_dict() if out.report else None, "job_id": out.job_id})

        streamed_direct = False
        try:
            wire.start()
            while True:
                kind, data = events.get()
                if kind == "__done__":
                    break
                if kind == "token":
                    streamed_direct = True
                    wire.delta(content=data["text"])
                elif kind == "thinking":
                    wire.delta(thinking=data["text"])
                else:
                    line = _progress_line(kind, data, self.approvals.token, self.h.cfg.server_port, dev)
                    if line:
                        wire.delta(thinking=line)
            if "error" in result:
                wire.delta(content=f"\n\n[harness error] {result['error']}")
                return wire.finish("stop")
            out = result["out"]
            text = out.render(footer)
            if streamed_direct and text.startswith(out.answer):
                text = text[len(out.answer):]
            for i in range(0, len(text), 400):
                wire.delta(content=text[i:i + 400])
            wire.finish("stop", {"prompt_tokens": out.metrics.get("prompt_tokens", 0),
                                 "completion_tokens": out.metrics.get("completion_tokens", 0)})
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            cancel.set()   # client went away: stop generation and tools

    # ------------------------------------------------------------------ raw passthrough (baseline)
    def passthrough(self, wire: Wire, msgs: list[dict], stream: bool):
        clean = [{"role": m["role"], "content": _content_text(m.get("content"))} for m in msgs
                 if m.get("role") in ("system", "user", "assistant")]
        cancel = threading.Event()
        try:
            if not stream:
                res = self.h.inference_gate.chat(self.h.adapter, clean, cancel=cancel, role="solver", owner="passthrough")
                return wire.whole(res.content, res.thinking, res.finish_reason,
                                  {"prompt_tokens": res.prompt_tokens, "completion_tokens": res.completion_tokens})
            wire.start()

            def on_token(ch, piece):
                try:
                    wire.delta(content=piece) if ch == "content" else wire.delta(thinking=piece)
                except OSError:
                    cancel.set()

            res = self.h.inference_gate.chat(self.h.adapter, clean, cancel=cancel, role="solver", owner="passthrough", on_token=on_token)
            wire.finish(res.finish_reason or "stop", {"prompt_tokens": res.prompt_tokens,
                                                      "completion_tokens": res.completion_tokens})
        except OSError:
            cancel.set()
        except Exception as e:
            try:
                wire.h._json(502, {"error": {"message": str(e)}})
            except OSError:
                pass

    # ------------------------------------------------------------------ approvals page
    def approvals_page(self) -> str:
        tok = self.approvals.token
        rows = []
        for r in self.approvals.list():
            rows.append(f"""<div class=card><pre>{html.escape(r.summary())}</pre>
<form method=post action="/approvals/{r.id}/approve?token={tok}" style="display:inline"><button class=ok>Approve</button></form>
<form method=post action="/approvals/{r.id}/deny?token={tok}" style="display:inline"><button class=no>Deny</button></form></div>""")
        body = "\n".join(rows) or "<p>No pending approvals. This page refreshes every 3 seconds.</p>"
        return f"""<!doctype html><html><head><meta charset=utf-8><meta http-equiv=refresh content=3>
<title>Harness approvals</title><style>body{{font:14px system-ui;background:#111;color:#ddd;max-width:900px;margin:2em auto}}
.card{{background:#1c1c1c;border:1px solid #333;padding:1em;margin:1em 0;border-radius:6px}}pre{{white-space:pre-wrap}}
button{{padding:.5em 1.2em;margin-right:.5em;border:0;border-radius:4px;cursor:pointer}}.ok{{background:#2a7}}.no{{background:#a33;color:#fff}}</style>
</head><body><h2>Pending approvals</h2>{body}</body></html>"""


def _progress_line(kind: str, data: dict, token: str, port: int, dev: bool = False) -> str:
    if kind == "route":
        return (f"[route] mode={data.get('mode', data.get('kind'))} profile={data.get('profile', '-')} "
                f"difficulty={data.get('difficulty', '-')} ({data.get('task_kind')}: {data['reason']})\n")
    if kind == "plan":
        v = data.get("validation") or {}
        return (f"[plan] verifiers frozen before solving: {', '.join(data.get('checks') or []) or 'none'}"
                + (f" (self-validated: {v.get('valid_checks')} valid)" if v else "") + "\n")
    if kind == "strategy":
        return f"[strategy] switching to {data['strategy']} (signals: {', '.join(data.get('signals', []))})\n"
    if kind == "candidates":
        return f"[candidates] {data['n']} independent attempts; chose #{data['chosen']} ({data['statuses']})\n"
    if kind == "subtask":
        return f"[subtask] {data['node']}: {data.get('title', '')}\n"
    if kind == "resumed":
        return f"[resumed] from checkpoint {data['checkpoint']}\n"
    if kind == "metrics" and dev:
        return (f"[metrics] {data.get('purpose')}/{data.get('role')} prompt={data.get('prompt_tokens')} "
                f"gen={data.get('completion_tokens')} ttft={data.get('ttft_s')} ctx={data.get('context_used')}/"
                f"{data.get('context_budget')}\n")
    if kind == "contract":
        n = len(data.get("acceptance_tests") or [])
        return f"[contract] {str(data.get('objective', ''))[:160]} ({n} acceptance test(s))\n"
    if kind == "tool_start":
        args = json.dumps(data.get("arguments") or {})
        return f"[tool] {data['name']} {args[:200]}{'…' if len(args) > 200 else ''}\n"
    if kind == "tool_end":
        return f"[tool] {data['name']} → {data['status']}\n"
    if kind == "verify":
        c = data["counts"]
        return (f"[verify] candidate v{data['candidate_version']}: {data.get('label', '')} — {c['pass']} pass, "
                f"{c['fail']} fail, {c['unverifiable']} unverifiable\n")
    if kind == "repair":
        return f"[repair] round {data['round']}: {len(data['failures'])} failure(s) sent back to the model\n"
    if kind == "approval_needed":
        return (f"[approval needed] {data['name']} ({data['action_class']}"
                + (f"; {data['isolation']}" if data.get("isolation") else "")
                + f"). Approve at http://127.0.0.1:{port}/approvals?token={token}\n")
    if kind == "warning":
        return f"[warning] {data['text']}\n"
    if kind in ("context", "context_overflow", "kv_exhausted"):
        return f"[context] {len(data['dropped'])} item(s) omitted to fit budget\n"
    return ""
