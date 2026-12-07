"""Scripted adapter and fake HTTP backends for tests (no real model needed)."""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from harness.adapters import Adapter, Capabilities, GenResult, ToolCall, _finish


class ScriptedAdapter(Adapter):
    """Returns queued responses. Each item: str (content) or dict(content=, tool_calls=[(name, args)])
    or a callable(messages, kwargs) -> same. Purpose-specific queues: 'contract', 'review'."""
    name = "scripted"

    def __init__(self, config, solve=None, contract=None, review=None, tools=True, plan=None, classify=None, dag=None,
                 summary=None):
        super().__init__(config)
        self.queues = {"solve": list(solve or []), "contract": list(contract or []), "review": list(review or []),
                       "plan": list(plan or []), "classify": list(classify or []), "dag": list(dag or []),
                       "summary": list(summary or [])}
        self.lock = __import__("threading").Lock()
        self.calls = []
        self._tools = tools

    def probe(self):
        self.caps = Capabilities(reachable=True, backend="scripted", model="m", model_present=True, tools=self._tools,
                                 thinking=True)
        return self.caps

    def chat(self, messages, *, tools=None, sampling=None, think=None, json_schema=None, on_token=None,
             cancel=None, model=None, max_tokens=None):
        sys_text = messages[0]["content"] if messages and messages[0]["role"] == "system" else ""
        if "structured task contract" in sys_text:
            purpose = "contract"
        elif "independent reviewer" in sys_text:
            purpose = "review"
        elif "You design VERIFICATION" in sys_text:
            purpose = "plan"
        elif "Classify the user's request" in sys_text:
            purpose = "classify"
        elif "Decompose the objective" in sys_text:
            purpose = "dag"
        elif "Summarize this earlier conversation" in sys_text:
            purpose = "summary"
        else:
            purpose = "solve"
        with self.lock:
            self.calls.append({"purpose": purpose, "messages": messages, "tools": tools, "sampling": sampling,
                               "think": think})
            q = self.queues[purpose]
            item = q.pop(0) if q else None
        if item is not None:
            pass
        elif purpose == "plan":
            item = json.dumps({"solution_schema": {}, "solution_instructions": "", "checks": [], "notes": "nothing to check"})
        elif purpose == "classify":
            item = "not json"
        elif purpose == "dag":
            item = json.dumps({"nodes": []})
        elif purpose == "summary":
            item = "summary of earlier turns"
        if item is not None:
            pass
        elif purpose == "contract":
            item = json.dumps({"objective": "do it", "deliverables": [], "hard_constraints": [], "acceptance_tests": [],
                               "assumptions": [], "task_kind": "math", "complexity": "standard", "output_format": "text"})
        elif purpose == "review":
            item = json.dumps({"criteria": [], "defects": []})
        else:
            item = "done"
        if callable(item):
            item = item(messages, {"tools": tools})
        res = GenResult(model="m", finish_reason="stop", prompt_tokens=100, completion_tokens=20, ttft_s=0.01, total_s=0.02)
        if isinstance(item, str):
            content = item
        else:
            content = item.get("content", "")
            for i, (name, args) in enumerate(item.get("tool_calls", [])):
                res.tool_calls.append(ToolCall(id=f"c{len(self.calls)}_{i}", name=name, arguments=args))
            res.finish_reason = item.get("finish_reason", "stop")
        if on_token:
            on_token("content", content)
        _finish(res, content, "", bool(tools))
        return res


class _Fake(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    script: list = []
    requests: list = []

    def log_message(self, *a):
        pass

    def _send(self, code, obj=None, lines=None, sse=False):
        self.send_response(code)
        if lines is not None:
            body = "".join(lines).encode()
            self.send_header("Content-Type", "text/event-stream" if sse else "application/x-ndjson")
        else:
            body = json.dumps(obj).encode()
            self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class FakeOllama(_Fake):
    def do_GET(self):
        if self.path == "/api/version":
            return self._send(200, {"version": "0.99.0"})
        if self.path == "/api/tags":
            return self._send(200, {"models": [{"name": "qwen4:35b-a3b"}]})
        if self.path == "/api/ps":
            return self._send(200, {"models": [{"name": "qwen4:35b-a3b", "size": 100, "size_vram": 60}]})
        self._send(404, {"error": "nf"})

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        type(self).requests.append((self.path, body))
        if self.path == "/api/show":
            return self._send(200, {"capabilities": ["completion", "tools", "thinking"],
                                    "model_info": {"qwen4moe.context_length": 262144}})
        if self.path == "/api/chat":
            kind = type(self).script.pop(0) if type(self).script else "text"
            lines = []
            if kind == "oom":
                return self._send(500, {"error": "CUDA error: out of memory"})
            if kind == "text":
                lines.append(json.dumps({"message": {"role": "assistant", "thinking": "hmm "}, "done": False}) + "\n")
                for w in ["The ", "answer ", "is ", "42."]:
                    lines.append(json.dumps({"message": {"role": "assistant", "content": w}, "done": False}) + "\n")
            elif kind == "tool":
                lines.append(json.dumps({"message": {"role": "assistant", "content": "", "tool_calls": [
                    {"function": {"name": "calculator", "arguments": {"expression": "6*7"}}}]}, "done": False}) + "\n")
            elif kind == "texttool":
                lines.append(json.dumps({"message": {"role": "assistant", "content":
                    '<think>plan</think>Let me compute.\n<tool_call>\n{"name": "calculator", "arguments": {"expression": "2+2"}}\n</tool_call>'},
                    "done": False}) + "\n")
            elif kind == "truncated":
                lines.append(json.dumps({"message": {"role": "assistant", "content": "partial"}, "done": False}) + "\n")
                return self._send(200, lines=lines)
            lines.append(json.dumps({"message": {"role": "assistant", "content": ""}, "done": True, "done_reason": "stop",
                                     "prompt_eval_count": 120, "prompt_eval_duration": 60_000_000, "eval_count": 8,
                                     "eval_duration": 100_000_000}) + "\n")
            return self._send(200, lines=lines)
        self._send(404, {"error": "nf"})


class FakeOpenAI(_Fake):
    def do_GET(self):
        if self.path == "/v1/models":
            return self._send(200, {"data": [{"id": "qwen4"}]})
        self._send(404, {"error": "nf"})

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        type(self).requests.append((self.path, body))
        if self.path == "/v1/chat/completions":
            def ev(o):
                return f"data: {json.dumps(o)}\n\n"
            lines = [ev({"choices": [{"index": 0, "delta": {"reasoning_content": "think"}}]}),
                     ev({"choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "id": "x1", "function": {"name": "calc", "arguments": '{"expr'}}]}}]}),
                     ev({"choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "function": {"arguments": 'ession": "1+1"}'}}]}}]}),
                     ev({"choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]}),
                     ev({"choices": [], "usage": {"prompt_tokens": 50, "completion_tokens": 9}}),
                     "data: [DONE]\n\n"]
            return self._send(200, lines=lines, sse=True)
        self._send(404, {"error": "nf"})


def start(handler_cls):
    srv = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}"


from harness.orchestrator import Harness

class TrustedFixtureHarness(Harness):
    """Only for fixed in-repository verifier code, not model outputs or isolation tests."""
    def engine(self, state):
        from harness.sandbox import NativeProvider, ExecSpec
        import tempfile
        from pathlib import Path
        engine = super().engine(state)
        def execute(program, timeout):
            with tempfile.TemporaryDirectory() as d:
                return NativeProvider(self.cfg.data_path, {}).run(ExecSpec("python", program, Path(d), self.cfg.workspace_path, timeout_s=timeout))
        engine.execute = execute
        return engine
